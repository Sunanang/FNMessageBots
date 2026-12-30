from __future__ import annotations

import json
import os
import re
import secrets
import socket
import sys
import threading
from functools import wraps
from pathlib import Path
from utils.value_parser import as_bool

# 直接运行本文件时（python src/web/ui_app.py），把 src 加入 path 以便导入 notifier 等
if __name__ == "__main__":
    _repo = Path(__file__).resolve().parent.parent.parent
    _src = _repo / "src"
    if _src.exists() and str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from flask import Flask, jsonify, request, render_template, send_from_directory, abort, redirect, url_for, g

from notifier.channel_params import parse_feishu_template, validate_channel_json
from notifier.multi_platform_notifier import MultiPlatformNotifier
from web.access_guard import LoginRateLimiter
from web.access_guard import SetupCodeStore
from web.access_guard import StripGatewayHeadersMiddleware
from web.access_guard import gateway_identity as _gateway_identity_from_environ
from web.access_guard import client_address
from web.server_lifecycle import UIServerSupervisor
from web.auth_service import PASSWORD_MIN_LENGTH
from web.auth_service import apply_new_password as _apply_new_password
from web.auth_service import get_password_config as _get_password_config
from web.auth_service import has_password_set as _has_password_set_fn
from web.auth_service import normalize_password as _normalize_password
from web.auth_service import password_matches as _password_matches
from web.api_helpers import build_notifier_from_raw as _build_notifier_from_raw
from web.api_helpers import parse_success_filter as _parse_success_filter
from web.app_paths import BASE_DIR
from web.app_paths import ASSETS_DIR
from utils.secret_redact import redact_json, redact_secrets
from utils.message_template import (
    TITLE_SOFT_WARN_CHARS,
    build_context,
    builtin_template,
    family_id_for_event,
    is_template_allowed,
    normalize_message_templates,
    now_iso,
    render_message,
    sample_event_data,
    template_status_for_event,
    ui_catalog_meta,
)
from utils.startup_quiet import MAX_SECONDS as STARTUP_QUIET_MAX_SECONDS
from utils.startup_quiet import MIN_SECONDS as STARTUP_QUIET_MIN_SECONDS
from utils.startup_quiet import clamp_seconds as clamp_startup_quiet_seconds
from web.app_paths import CONFIG_FILE
from web.app_paths import ICON_FILE
from web.app_paths import SUPPORT_QR_DIR
from web.app_paths import SUPPORT_QR_FILENAMES
from web.config_store import channels_from_raw as _channels_from_raw
from web.config_store import config_load_error as _config_load_error
from web.config_store import load_raw_config as _load_raw_config_from_file
from web.config_store import mask_channels as _mask_channels
from web.config_store import restore_masked_channels as _restore_masked_channels

# 运行中的主监控应用，供「立即巡检」等接口使用
_runtime_monitor_app = None


def set_runtime_monitor_app(app) -> None:
    global _runtime_monitor_app
    _runtime_monitor_app = app


def get_runtime_monitor_app():
    return _runtime_monitor_app
from web.config_store import normalize_push_channels as _normalize_push_channels
from web.config_store import save_raw_config as _save_raw_config_to_file
from web.config_store import sync_channel_flat_keys as _sync_channel_flat_keys
from web.config_store import title_prefix_from_dict as _title_prefix_from_dict
from web.event_catalog import APP_LIFECYCLE_EVENTS
from web.event_catalog import DEFAULT_SELECTED_EVENTS
from web.event_catalog import EVENT_IDS_HIDDEN_IN_UI
from web.event_catalog import OLD_DEFAULT_SELECTED_EVENTS_WITH_EXTRA
from web.event_catalog import build_events_for_ui
from config_db_paths import apply_discovered_db_paths
from web.push_history_service import get_record as get_push_history_record
from web.push_history_service import get_stats as get_push_history_stats
from web.push_history_service import list_records as list_push_history_records
from web.session_service import create_session as _create_session
from web.session_service import touch_session as _touch_session
from web.session_service import session_remaining_seconds as _session_remaining_seconds
from web.session_service import delete_session as _delete_session
from web.session_service import delete_all_sessions as _delete_all_sessions
from web.access_diagnostics import collect_access_warnings as _collect_external_db_access_warnings
from web.access_diagnostics import warning_messages
from web.ui_preferences import load_preferences, save_theme
from utils.app_info import get_app_version

# 配置页密码：会话空闲超时（秒），超时后需重新输入密码
SESSION_IDLE_SECONDS = 15 * 60
AUTH_COOKIE_NAME = "fnmb_session"
AUTH_SESSION_HEADER = "X-Fnmb-Session"
_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_config_lock = threading.RLock()


def _config_transaction(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _config_lock:
            return fn(*args, **kwargs)
    return wrapped


def _auth_cookie_path() -> str:
    return (request.script_root or "").rstrip("/") + "/"


def _session_cookie_secure() -> bool:
    """HTTPS 反代场景：设置 SESSION_COOKIE_SECURE=1/true 或为 Cookie 加 Secure。"""
    v = (os.environ.get("SESSION_COOKIE_SECURE") or "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return (os.environ.get("HTTPS") or "").strip() == "1"


def _auth_cookie_kwargs() -> dict:
    return {
        "max_age": SESSION_IDLE_SECONDS,
        "httponly": True,
        "samesite": "Lax",
        "path": _auth_cookie_path(),
        "secure": _session_cookie_secure(),
    }


def _auth_session_payload(message: str, session_id: str) -> dict:
    """登录/设密成功后把会话字段一并返回，避免手机端再等一次 status 才跳转。"""
    return {
        "ok": True,
        "message": message,
        "authenticated": True,
        "need_login": False,
        "need_setup": False,
        "password_enabled": _password_enabled(),
        "idle_seconds": SESSION_IDLE_SECONDS,
        "remaining_seconds": float(SESSION_IDLE_SECONDS),
        # 网关/WebView 可能吃掉 Set-Cookie；前端用 sessionStorage + 请求头续上会话。
        "session_token": session_id,
    }


def _has_password_set() -> bool:
    return _has_password_set_fn(_load_raw_config)


def _password_enabled() -> bool:
    """默认验证密码；仅显式配置关闭时免登录，配置损坏时保持验证。"""
    if _current_config_load_error():
        return True
    return as_bool(_load_raw_config().get("web_password_enabled"), True)


def _get_session_id_from_cookie() -> str:
    """兼容旧名：Cookie 或 X-Fnmb-Session 中的有效会话。"""
    candidates = []
    header = (request.headers.get(AUTH_SESSION_HEADER) or "").strip()
    if header:
        candidates.append(header)
    # 浏览器可能同时持有旧根路径和网关路径的同名 Cookie；按服务端作用域选有效会话。
    candidates.extend(request.cookies.getlist(AUTH_COOKIE_NAME))
    for sid in candidates:
        if sid and _session_remaining_seconds(sid, SESSION_IDLE_SECONDS, scope=_auth_cookie_path()) > 0:
            return sid
    return ""


_setup_codes = SetupCodeStore(CONFIG_FILE.parent / ".setup_code")
_login_limiter = LoginRateLimiter()


def _gateway_identity():
    return _gateway_identity_from_environ(request.environ)


def _is_authenticated() -> bool:
    """密码开关对两版均生效；网关非管理员始终拒绝访问。"""
    gw = _gateway_identity()
    if gw is not None and not gw["is_admin"]:
        return False
    if not _password_enabled():
        return True
    return _session_remaining_seconds(_get_session_id_from_cookie(), SESSION_IDLE_SECONDS, scope=_auth_cookie_path()) > 0


def _setup_requires_code() -> bool:
    """仅可信网关管理员免初始化码；TCP 包括回环和反代均需要码。"""
    gw = _gateway_identity()
    if gw is not None and gw["is_admin"]:
        return False
    return True


def _client_key() -> str:
    gw = _gateway_identity()
    return f"gateway:{gw['uid']}" if gw is not None else client_address(request.environ)


# 安装向导 / Docker 预置密码可能残留在进程环境；读完后立刻清掉，避免被本机其它进程读到。
_SENSITIVE_ENV_KEYS = (
    "wizard_web_password",
    "wizard_web_password_confirm",
    "FNMB_WEB_PASSWORD",
    "FNMB_PW",
    "FNMB_PW2",
)


def scrub_sensitive_env(*, keep_fnmb_web_password: bool = False) -> None:
    """清除进程环境中的明文密码类变量（不影响已写入 config 的哈希）。"""
    for key in _SENSITIVE_ENV_KEYS:
        if keep_fnmb_web_password and key == "FNMB_WEB_PASSWORD":
            continue
        if key in os.environ:
            os.environ.pop(key, None)


@_config_transaction
def _apply_initial_password_from_env() -> None:
    """FNMB_WEB_PASSWORD：未设密码时用作初始密码（手装 Docker 可在 compose 中预置）。"""
    if _current_config_load_error():
        return
    pw = _normalize_password(os.getenv("FNMB_WEB_PASSWORD") or "")
    if not pw or _has_password_set():
        return
    if len(pw) < PASSWORD_MIN_LENGTH:
        print(f"FNMB_WEB_PASSWORD 长度不足 {PASSWORD_MIN_LENGTH} 位，已忽略")
        return
    try:
        _save_raw_config(_apply_new_password(_load_raw_config(), pw))
        print("已根据 FNMB_WEB_PASSWORD 设置 Web 访问密码")
    except Exception as e:
        print(f"根据 FNMB_WEB_PASSWORD 设置密码失败：{e}")


def _load_raw_config() -> dict:
    raw = _load_raw_config_from_file(CONFIG_FILE)
    merged, _ = apply_discovered_db_paths(raw)
    return merged


def _save_raw_config(data: dict) -> None:
    _save_raw_config_to_file(CONFIG_FILE, data)


def _current_config_load_error() -> str:
    return _config_load_error(CONFIG_FILE)


def _config_load_error_payload(err: str) -> dict:
    return {
        "ok": False,
        "config_error": True,
        "message": "配置文件读取失败，请修复 config.json 后重试。",
        "detail": err,
    }


def _events_catalog_bundle():
    """重建配置页事件分类（含 VM 事件发现）；每次 API 请求调用，避免 Flask 启动时缓存旧列表。"""
    raw = _load_raw_config()
    return build_events_for_ui(
        logger_db_path=(raw.get("logger_db_path") or "").strip(),
        backup_db_path=(raw.get("backup_db_path") or "").strip(),
        trim_media_db_path=(raw.get("trim_media_db_path") or "").strip(),
        trim_activity_db_path=(raw.get("trim_activity_db_path") or "").strip(),
        photo_db_path=(raw.get("photo_db_path") or "").strip(),
        scheduler_db_path=(raw.get("scheduler_db_path") or "").strip(),
        music_db_path=(raw.get("music_db_path") or "").strip(),
        titles=MultiPlatformNotifier.EVENT_TITLES,
        notes=MultiPlatformNotifier.EVENT_NOTES,
    )


def create_app(on_config_saved=None) -> Flask:
    """创建 Flask 应用。on_config_saved: 保存配置成功后的回调（用于热加载，无需重启）。"""
    app = Flask(__name__, template_folder=str(_TEMPLATE_DIR))
    _sk = os.environ.get("FLASK_SECRET_KEY") or os.environ.get("SECRET_KEY")
    app.secret_key = _sk if (_sk and _sk.strip()) else secrets.token_hex(32)
    icon_ver = str(int(ICON_FILE.stat().st_mtime)) if ICON_FILE.exists() else ""
    # 页面均位于根路径下一级，统一用相对地址，兼容统一网关的 /app/<appname>/ 前缀
    icon_url = f"assets/icons/app-icon.png?v={icon_ver}" if icon_ver else ""
    favicon_url = f"favicon.ico?v={icon_ver}" if icon_ver else ""
    _apply_initial_password_from_env()
    # 配置损坏时密码写不进去，保留 FNMB_WEB_PASSWORD 供修好后重试 create_app
    scrub_sensitive_env(keep_fnmb_web_password=bool(_current_config_load_error()))
    if not _has_password_set():
        _setup_codes.ensure()
    assets_dir = ASSETS_DIR

    @app.get("/assets/<path:filename>")
    def serve_assets(filename: str):
        """提供项目 assets 目录下的静态文件。"""
        if not assets_dir.exists():
            abort(404)
        return send_from_directory(str(assets_dir), filename)

    @app.get("/favicon.ico")
    def favicon():
        """浏览器 favicon；复用 app-icon.png，避免 404。"""
        if ICON_FILE.exists():
            return send_from_directory(str(ICON_FILE.parent), ICON_FILE.name)
        abort(404)

    @app.get("/robots.txt")
    def robots_txt():
        return "User-agent: *\nDisallow: /\n", 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.after_request
    def _no_index(resp):
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")
        if request.path == "/" or request.path.startswith("/api/") or resp.mimetype == "text/html":
            resp.headers["Cache-Control"] = "no-store"
        if getattr(g, "refresh_auth_cookie", False) and _password_enabled() and _is_authenticated():
            resp.set_cookie(AUTH_COOKIE_NAME, _get_session_id_from_cookie(), **_auth_cookie_kwargs())
        return resp

    CHANNEL_OPTIONS = [
        {"id": "wechat", "name": "企业微信"},
        {"id": "dingtalk", "name": "钉钉"},
        {"id": "feishu", "name": "飞书"},
        {"id": "bark", "name": "Bark"},
        {"id": "pushplus", "name": "PushPlus"},
        {"id": "magic_push", "name": "魔法推送"},
        {"id": "smtp", "name": "SMTP邮件"},
        {"id": "wecom_app", "name": "企业微信应用"},
        {"id": "webhook", "name": "通用Webhook"},
        {"id": "meow", "name": "MeoW"},
    ]

    # 默认拒绝：只有以下路径无需登录；"/" 仅返回页面骨架，数据全部走需鉴权的接口
    PUBLIC_PATHS = {
        "/",
        "/healthz",
        "/favicon.ico",
        "/robots.txt",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/set-password",
        "/api/auth/logout",
        "/session-guard.js",
        "/theme.js",
        "/app-dialog.js",
    }
    PUBLIC_PREFIXES = ("/assets/",)

    def _home_url() -> str:
        return (request.script_root or "") + "/"

    @app.before_request
    def _require_auth():
        gw = _gateway_identity()
        if gw is not None and not gw["is_admin"]:
            msg = "仅 NAS 管理员可访问日志推送配置。"
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "message": msg}), 403
            return msg, 403, {"Content-Type": "text/plain; charset=utf-8"}
        # 写接口只接受 JSON，避免跨站表单以 text/plain 绕过预检
        if request.method == "POST" and not request.is_json:
            return jsonify({"ok": False, "message": "请求须为 application/json。"}), 415
        if request.method == "POST" and not isinstance(request.get_json(silent=True), dict):
            return jsonify({"ok": False, "message": "请求内容必须为 JSON 对象。"}), 400
        path = request.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return None
        config_error = _current_config_load_error()
        if config_error:
            return jsonify(_config_load_error_payload(config_error)), 500
        if _is_authenticated():
            # 写操作代表用户交互；统计、配置读取和身份轮询均不续期。
            if request.method == "POST" and _password_enabled() and not _touch_session(_get_session_id_from_cookie(), SESSION_IDLE_SECONDS, scope=_auth_cookie_path()):
                return jsonify({"ok": False, "message": "会话已过期，请重新输入密码。"}), 401
            if request.method == "POST":
                g.refresh_auth_cookie = True
            return None
        if path.startswith("/api/"):
            return jsonify({
                "ok": False,
                "need_setup": not _has_password_set(),
                "message": "未登录或会话已过期，请重新输入密码。",
            }), 401
        if path.startswith("/support/img/"):
            abort(403)
        return redirect(_home_url())

    @app.get("/healthz")
    def healthz():
        """仅确认 HTTP 服务可响应，不读取配置或访问 NAS 数据源。"""
        return jsonify({"ok": True, "service": "fn-message-bots"})

    @app.context_processor
    def theme_context():
        try:
            theme = load_preferences(CONFIG_FILE.with_name("ui_preferences.json")).get("theme", "")
        except (OSError, ValueError):
            theme = ""
        return {"saved_theme": theme if theme in ("light", "dark") else ""}

    @app.get("/theme.js")
    def theme_js():
        return send_from_directory(str(Path(__file__).resolve().parent / "static"), "theme.js")

    @app.post("/api/ui-preferences")
    @_config_transaction
    def set_ui_preferences():
        theme = request.get_json().get("theme")
        if theme not in ("light", "dark"):
            return jsonify({"ok": False, "message": "主题必须为 light 或 dark。"}), 400
        try:
            save_theme(CONFIG_FILE.with_name("ui_preferences.json"), theme)
        except (OSError, ValueError) as exc:
            return jsonify({"ok": False, "message": f"主题保存失败：{exc}"}), 500
        return jsonify({"ok": True, "theme": theme})

    @app.get("/api/auth/status")
    def auth_status():
        """无需登录即可访问。返回是否需要设置密码、是否需要登录、是否已认证。"""
        config_error = _current_config_load_error()
        if config_error:
            return jsonify(_config_load_error_payload(config_error)), 500
        has_pw = _has_password_set()
        authenticated = _is_authenticated()
        need_setup = not has_pw and not authenticated
        setup_requires_code = need_setup and _setup_requires_code()
        if setup_requires_code:
            _setup_codes.ensure()
        return jsonify({
            "ok": True,
            "need_setup": need_setup,
            "setup_requires_code": setup_requires_code,
            "need_login": has_pw and not authenticated,
            "authenticated": authenticated,
            "via_gateway": _gateway_identity() is not None,
            "password_min_length": PASSWORD_MIN_LENGTH,
            "password_enabled": _password_enabled(),
            "idle_seconds": SESSION_IDLE_SECONDS,
            "remaining_seconds": (_session_remaining_seconds(_get_session_id_from_cookie(), SESSION_IDLE_SECONDS, scope=_auth_cookie_path())
                                  if _password_enabled() else None),
        })

    @app.post("/api/auth/activity")
    def auth_activity():
        """前端仅在真实用户交互后调用；鉴权钩子已刷新活跃时间。"""
        return jsonify({"ok": True, "authenticated": True, "idle_seconds": SESSION_IDLE_SECONDS,
                        "password_enabled": _password_enabled(),
                        "remaining_seconds": _session_remaining_seconds(_get_session_id_from_cookie(), SESSION_IDLE_SECONDS, scope=_auth_cookie_path())})

    @app.post("/api/auth/logout")
    def auth_logout():
        _delete_session(_get_session_id_from_cookie(), scope=_auth_cookie_path())
        resp = jsonify({"ok": True})
        resp.delete_cookie(AUTH_COOKIE_NAME, path=_auth_cookie_path(), secure=_session_cookie_secure(), httponly=True, samesite="Lax")
        return resp

    @app.get("/session-guard.js")
    def session_guard_js():
        return send_from_directory(str(_TEMPLATE_DIR.parent / "static"), "session-guard.js")

    @app.get("/app-dialog.js")
    def app_dialog_js():
        return send_from_directory(str(_TEMPLATE_DIR.parent / "static"), "app-dialog.js")

    @app.post("/api/auth/set-password")
    @_config_transaction
    def auth_set_password():
        """首次设置密码：可信网关管理员可直接设置，TCP 来源须提供初始化码。"""
        config_error = _current_config_load_error()
        if config_error:
            return jsonify(_config_load_error_payload(config_error)), 500
        if _has_password_set():
            return jsonify({"ok": False, "message": "已设置过密码，请使用登录。"}), 400
        key = _client_key()
        wait = _login_limiter.retry_after(key)
        if wait:
            return jsonify({"ok": False, "message": f"尝试次数过多，请 {wait} 秒后再试。"}), 429
        payload = request.get_json(silent=True) or {}
        if _setup_requires_code():
            if not _setup_codes.verify(str(payload.get("setup_code") or "")):
                _login_limiter.record_failure(key)
                return jsonify({
                    "ok": False,
                    "message": "初始化码错误。请在应用运行日志或配置目录的 .setup_code 文件中查看。",
                }), 403
        p1 = _normalize_password(payload.get("password") or "")
        p2 = _normalize_password(payload.get("password_confirm") or "")
        if not p1:
            return jsonify({"ok": False, "message": "请输入密码。"}), 400
        if len(p1) < PASSWORD_MIN_LENGTH:
            return jsonify({"ok": False, "message": f"密码长度至少 {PASSWORD_MIN_LENGTH} 位。"}), 400
        if p1 != p2:
            return jsonify({"ok": False, "message": "两次输入的密码不一致。"}), 400
        try:
            _save_raw_config(_apply_new_password(_load_raw_config(), p1))
        except Exception as e:
            return jsonify({"ok": False, "message": f"保存失败：{e}"}), 500
        _setup_codes.clear()
        _login_limiter.reset(key)
        _delete_session(_get_session_id_from_cookie(), scope=_auth_cookie_path())
        session_id = _create_session(SESSION_IDLE_SECONDS, scope=_auth_cookie_path())
        resp = jsonify(_auth_session_payload("密码设置成功。", session_id))
        resp.set_cookie(AUTH_COOKIE_NAME, session_id, **_auth_cookie_kwargs())
        return resp

    @app.post("/api/auth/login")
    def auth_login():
        """使用密码登录（按来源 IP 限制连续失败次数）。"""
        config_error = _current_config_load_error()
        if config_error:
            return jsonify(_config_load_error_payload(config_error)), 500
        if not _has_password_set():
            return jsonify({"ok": False, "message": "尚未设置密码。"}), 400
        key = _client_key()
        wait = _login_limiter.retry_after(key)
        if wait:
            return jsonify({"ok": False, "message": f"密码错误次数过多，请 {wait} 秒后再试。"}), 429
        payload = request.get_json(silent=True) or {}
        password = payload.get("password")
        if not isinstance(password, str) or not _normalize_password(password):
            return jsonify({"ok": False, "message": "请输入密码。"}), 400
        raw = _load_raw_config()
        salt, stored_hash = _get_password_config(raw)
        if not salt or not stored_hash:
            return jsonify({"ok": False, "message": "密码配置无效，请重新设置密码。"}), 400
        if not _password_matches(password, salt, stored_hash):
            _login_limiter.record_failure(key)
            return jsonify({"ok": False, "message": "密码错误。"}), 401
        _login_limiter.reset(key)
        _delete_session(_get_session_id_from_cookie(), scope=_auth_cookie_path())
        session_id = _create_session(SESSION_IDLE_SECONDS, scope=_auth_cookie_path())
        resp = jsonify(_auth_session_payload("登录成功。", session_id))
        resp.set_cookie(AUTH_COOKIE_NAME, session_id, **_auth_cookie_kwargs())
        return resp

    @app.get("/api/config")
    def get_config():
        raw = _load_raw_config()

        # 兼容旧版默认事件：仅在返回数据中迁移，用户保存时再写入，GET 不回写配置
        raw_events = raw.get("monitor_events")
        if isinstance(raw_events, list):
            raw_set = set(raw_events)
            new_default_set = set(DEFAULT_SELECTED_EVENTS)
            # 仅当配置恰好为「旧版默认（含启动失败/UPS 开关）」时迁移为新默认；不迁移「全选」（= 新默认+生命周期+额外），否则会覆盖用户的全选
            old_default_with_extra = new_default_set | OLD_DEFAULT_SELECTED_EVENTS_WITH_EXTRA
            old_full_default = new_default_set | APP_LIFECYCLE_EVENTS
            if raw_set == old_default_with_extra:
                raw["monitor_events"] = DEFAULT_SELECTED_EVENTS
                monitor_events = DEFAULT_SELECTED_EVENTS
            elif raw_set == old_full_default:
                filtered = [e for e in raw_events if e not in APP_LIFECYCLE_EVENTS]
                raw["monitor_events"] = filtered
                monitor_events = filtered
            else:
                monitor_events = raw_events
        else:
            monitor_events = DEFAULT_SELECTED_EVENTS

        # 与保存接口一致：剔除已下线的事件 ID（如历史配置中的 LISTEN_PORT_INBOUND），避免前端勾选状态与可选列表不一致
        events_by_category, third_party_events_by_category, valid_event_ids, _ = _events_catalog_bundle()
        if isinstance(monitor_events, list):
            monitor_events = [e for e in monitor_events if e in valid_event_ids]
        if not monitor_events:
            monitor_events = list(DEFAULT_SELECTED_EVENTS)

        channels = _mask_channels(_channels_from_raw(raw))

        try:
            from utils.cron_util import resolve_nas_patrol_cron

            _cron = resolve_nas_patrol_cron(
                raw.get("nas_patrol_cron", ""),
                raw.get("nas_patrol_interval_minutes", 720),
            )
        except Exception:
            _cron = "0 12 * * *"

        try:
            _ssh_remind = max(0, min(int(raw.get("ssh_open_remind_minutes", 30)), 10080))
        except (TypeError, ValueError):
            _ssh_remind = 30
        # 旧版用分钟>0 开关：未迁移时把 SSH_OPEN_TIMEOUT 并入勾选展示（与 Config 运行时一致）
        if not as_bool(raw.get("ssh_open_timeout_by_event"), False):
            monitor_events = list(monitor_events or [])
            if _ssh_remind > 0:
                if "SSH_OPEN_TIMEOUT" not in monitor_events and "SSH_OPEN_TIMEOUT" in valid_event_ids:
                    monitor_events.append("SSH_OPEN_TIMEOUT")
            else:
                monitor_events = [e for e in monitor_events if e != "SSH_OPEN_TIMEOUT"]
                _ssh_remind = 30
        elif _ssh_remind < 1:
            _ssh_remind = 30

        data = {
            "title": "FnMessageBot",
            "subtitle": "飞牛日志消息推送机器人",
            "version": get_app_version(),
            "web_password_enabled": _password_enabled(),
            "events_by_category": events_by_category,
            "third_party_events_by_category": third_party_events_by_category,
            "selected_events": monitor_events,
            "channels": channels,
            "title_prefix": _title_prefix_from_dict(raw),
            "bark_icon": (raw.get("bark_icon") or "").strip(),
            "feishu_payload_template": raw.get("feishu_payload_template", ""),
            "log_retention_days": int(raw.get("log_retention_days", raw.get("max_log_age", 7))),
            "logger_poll_interval": int(raw.get("logger_poll_interval", 3)),
            "dnd_enabled": as_bool(raw.get("dnd_enabled", False), False),
            "dnd_start_time": (raw.get("dnd_start_time") or "22:00").strip(),
            "dnd_end_time": (raw.get("dnd_end_time") or "07:00").strip(),
            "card_image_enabled": as_bool(raw.get("card_image_enabled", False), False),
            "startup_quiet_enabled": as_bool(raw.get("startup_quiet_enabled", False), False),
            "startup_quiet_seconds": clamp_startup_quiet_seconds(raw.get("startup_quiet_seconds", 180)),
            "startup_quiet_keep_urgent": as_bool(raw.get("startup_quiet_keep_urgent", True), True),
            "startup_quiet_only_after_boot": as_bool(raw.get("startup_quiet_only_after_boot", True), True),
            "poll_batch_summary_enabled": as_bool(raw.get("poll_batch_summary_enabled", False), False),
            "minimal_push_enabled": as_bool(raw.get("minimal_push_enabled", False), False),
            "ssh_ignore_loopback": as_bool(raw.get("ssh_ignore_loopback", False), False),
            "ssh_ignore_lan": as_bool(raw.get("ssh_ignore_lan", False), False),
            "ssh_open_remind_minutes": _ssh_remind,
            "nas_patrol_enabled": as_bool(raw.get("nas_patrol_enabled", False), False),
            "nas_patrol_cron": _cron,
            "channel_options": CHANNEL_OPTIONS,
            "message_templates": normalize_message_templates(raw.get("message_templates")),
            "message_template_meta": ui_catalog_meta(),
        }
        # 保存后刷新表单无需重复探测设备，保留保存响应中的检查结果。
        db_access_warnings = (_collect_external_db_access_warnings(raw, monitor_events)
                              if request.args.get("check_access") != "0" else [])
        return jsonify({"ok": True, "data": data, "warnings": warning_messages(db_access_warnings), "warning_details": db_access_warnings})

    @app.post("/api/save-config")
    @_config_transaction
    def save_config():
        payload = request.get_json(silent=True) or {}

        events = payload.get("events") or []
        channels = payload.get("channels") or []
        if not isinstance(events, list) or any(not isinstance(item, str) for item in events):
            return jsonify({"ok": False, "message": "事件列表必须为字符串数组。"}), 400
        if not isinstance(channels, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("type"), str)
            or not isinstance(item.get("url"), str) for item in channels
        ):
            return jsonify({"ok": False, "message": "推送渠道必须为包含类型和地址的对象数组。"}), 400
        for key in ("dnd_start_time", "dnd_end_time", "nas_patrol_cron", "bark_icon"):
            if key in payload and not isinstance(payload[key], str):
                return jsonify({"ok": False, "message": f"{key} 必须为字符串。"}), 400

        _, _, valid_event_ids, _ = _events_catalog_bundle()
        events = payload.get("events") or []
        # 只保留后端认可的事件 ID，避免写入非法值导致热加载或重启异常
        events = [e for e in events if e in valid_event_ids]
        channels = payload.get("channels") or []
        channels = _normalize_push_channels(channels)
        channels, restore_err = _restore_masked_channels(channels, _channels_from_raw(_load_raw_config()))
        if restore_err:
            return jsonify({"ok": False, "message": restore_err}), 400
        log_retention_days = payload.get("log_retention_days", 7)
        logger_poll_interval = payload.get("logger_poll_interval", 3)
        dnd_enabled = as_bool(payload.get("dnd_enabled", False), False)
        dnd_start_time = (payload.get("dnd_start_time") or "22:00").strip()
        dnd_end_time = (payload.get("dnd_end_time") or "07:00").strip()
        poll_batch_summary_enabled = as_bool(payload.get("poll_batch_summary_enabled", False), False)
        card_image_enabled = as_bool(payload.get("card_image_enabled", False), False)
        startup_quiet_enabled = as_bool(payload.get("startup_quiet_enabled", False), False)
        raw_quiet_seconds = payload.get("startup_quiet_seconds", 180)
        try:
            startup_quiet_seconds = int(raw_quiet_seconds)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "启动静默期时长必须为 30–1800 的整数秒。"}), 400
        if startup_quiet_seconds < STARTUP_QUIET_MIN_SECONDS or startup_quiet_seconds > STARTUP_QUIET_MAX_SECONDS:
            return jsonify({"ok": False, "message": "启动静默期时长必须为 30–1800 秒。"}), 400
        startup_quiet_keep_urgent = as_bool(payload.get("startup_quiet_keep_urgent", True), True)
        startup_quiet_only_after_boot = as_bool(payload.get("startup_quiet_only_after_boot", True), True)
        minimal_push_enabled = as_bool(payload.get("minimal_push_enabled", False), False)
        ssh_ignore_loopback = as_bool(payload.get("ssh_ignore_loopback", False), False)
        ssh_ignore_lan = as_bool(payload.get("ssh_ignore_lan", False), False)
        try:
            ssh_open_remind_minutes = max(1, min(int(payload.get("ssh_open_remind_minutes", 30) or 30), 10080))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "SSH 开启超时分钟数必须为 1–10080 的整数。"}), 400
        nas_patrol_enabled = as_bool(payload.get("nas_patrol_enabled", False), False)
        nas_patrol_cron = (payload.get("nas_patrol_cron") or "").strip()
        title_prefix = _title_prefix_from_dict(payload)
        if title_prefix and len(title_prefix) > 20:
            return jsonify({"ok": False, "message": "标题前缀过长（最多 20 个字符）。"}), 400
        bark_icon = (payload.get("bark_icon") or "").strip()
        # message_templates：缺省则保留原配置；显式传入则规范化（非法结构丢弃后仍可存）
        if "message_templates" in payload:
            if payload.get("message_templates") is not None and not isinstance(payload.get("message_templates"), dict):
                return jsonify({"ok": False, "message": "message_templates 必须为对象。"}), 400
            message_templates = normalize_message_templates(payload.get("message_templates"))
        else:
            message_templates = None

        if dnd_enabled:
            if not dnd_start_time or not dnd_end_time:
                return jsonify({"ok": False, "message": "开启勿扰模式时请填写开始时间和结束时间。"}), 400
            if not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", dnd_start_time):
                return jsonify({"ok": False, "message": "勿扰开始时间格式不正确，请使用 HH:MM（如 22:00）。"}), 400
            if not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", dnd_end_time):
                return jsonify({"ok": False, "message": "勿扰结束时间格式不正确，请使用 HH:MM（如 07:00）。"}), 400

        if nas_patrol_enabled or nas_patrol_cron:
            try:
                from utils.cron_util import validate_cron_expr

                nas_patrol_cron = validate_cron_expr(nas_patrol_cron or "0 12 * * *")
            except ValueError as e:
                return jsonify({"ok": False, "message": str(e)}), 400
        else:
            nas_patrol_cron = (nas_patrol_cron or "0 12 * * *").strip() or "0 12 * * *"

        # 不允许选择内部保留事件
        if EVENT_IDS_HIDDEN_IN_UI & set(events):
            return jsonify({"ok": False, "message": "包含不可选的事件类型，请刷新页面重试。"}), 400

        # 基本校验
        if not events:
            return jsonify({"ok": False, "message": "请至少选择一个事件类型。"}), 400

        if not channels:
            return jsonify({"ok": False, "message": "请至少配置一个推送渠道。"}), 400
        if not any(bool(ch.get("enabled")) for ch in channels):
            return jsonify({"ok": False, "message": "请至少配置一个推送渠道。"}), 400

        known_types = {opt["id"] for opt in CHANNEL_OPTIONS}
        for ch in channels:
            ch_type = ch.get("type")
            url = (ch.get("url") or "").strip()
            if ch_type not in known_types:
                return jsonify({"ok": False, "message": "存在未知的推送渠道类型。"}), 400
            if not url:
                return jsonify({"ok": False, "message": "推送渠道地址不能为空。"}), 400
            if ch_type in ("wecom_app", "webhook", "meow"):
                parts = []
                for part in (p.strip() for p in url.split("|") if p.strip()):
                    err = validate_channel_json(ch_type, part)
                    if err:
                        return jsonify({"ok": False, "message": err}), 400
                    # 多条配置以 | 拼接，JSON 字符串内的 | 转义保存
                    parts.append(json.dumps(json.loads(part), ensure_ascii=False).replace("|", "\\u007c"))
                ch["url"] = "|".join(parts)
            elif ch_type == "pushplus":
                try:
                    obj = json.loads(url)
                    if not isinstance(obj, dict) or "token" not in obj:
                        return jsonify({"ok": False, "message": "PushPlus 参数必须是包含 token 的 JSON 对象。"}), 400
                except json.JSONDecodeError as e:
                    return jsonify({"ok": False, "message": f"PushPlus 参数不是合法 JSON：{e}"}), 400
            elif ch_type == "magic_push":
                try:
                    obj = json.loads(url)
                    if not isinstance(obj, dict):
                        return jsonify({"ok": False, "message": "魔法推送配置须为 JSON 对象。"}), 400
                    base = (obj.get("base_url") or "").strip()
                    token = (obj.get("token") or "").strip()
                    if not base or not token:
                        return jsonify({"ok": False, "message": "魔法推送须填写基础 URL 与 Token。"}), 400
                    if not base.startswith("http"):
                        return jsonify({"ok": False, "message": "魔法推送基础 URL 须为 http(s) 地址。"}), 400
                except json.JSONDecodeError as e:
                    return jsonify({"ok": False, "message": f"魔法推送配置不是合法 JSON：{e}"}), 400
            elif ch_type == "smtp":
                try:
                    obj = json.loads(url)
                    if not isinstance(obj, dict):
                        return jsonify({"ok": False, "message": "SMTP 配置须为 JSON 对象。"}), 400
                    server = (obj.get("server") or "").strip()
                    username = (obj.get("username") or "").strip()
                    password = obj.get("password") or ""
                    to_raw = (obj.get("to") or "").strip()
                    if not server or not username or not password or not to_raw:
                        return jsonify({"ok": False, "message": "SMTP 须填写服务器、用户名、密码和收件人地址。"}), 400
                    try:
                        int(obj.get("port", 465))
                    except (TypeError, ValueError):
                        return jsonify({"ok": False, "message": "SMTP 端口必须是整数。"}), 400
                except json.JSONDecodeError as e:
                    return jsonify({"ok": False, "message": f"SMTP 配置不是合法 JSON：{e}"}), 400
            elif not url.startswith("http"):
                return (
                    jsonify({"ok": False, "message": f"推送地址格式不正确：{url}"}),
                    400,
                )

        if log_retention_days is None:
            log_retention_days = 7
        if logger_poll_interval is None:
            logger_poll_interval = 3
        try:
            log_retention_days = int(log_retention_days)
            logger_poll_interval = int(logger_poll_interval)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "日志缓存天数和轮询时间必须是整数。"}), 400

        if log_retention_days <= 0:
            return jsonify({"ok": False, "message": "日志缓存天数必须大于 0。"}), 400
        if logger_poll_interval <= 0:
            return jsonify({"ok": False, "message": "数据库轮询时间必须大于 0 秒。"}), 400

        # 完整列表写入 push_channels；扁平字段仅同步已开启渠道（供通知器推送）
        flat_keys = _sync_channel_flat_keys(channels)

        raw = _load_raw_config()
        if "feishu_payload_template" in payload:
            template = payload["feishu_payload_template"]
            _, err = parse_feishu_template(template)
            if err:
                return jsonify({"ok": False, "message": err}), 400
            raw["feishu_payload_template"] = template.strip()
        previous_password_enabled = _password_enabled()
        password_enabled = payload.get("web_password_enabled", previous_password_enabled)
        if not isinstance(password_enabled, bool):
            return jsonify({"ok": False, "message": "访问密码开关必须为布尔值。"}), 400
        raw.update(
            {
                **flat_keys,
                "push_channels": channels,
                "monitor_events": events,
                "log_retention_days": log_retention_days,
                "logger_poll_interval": logger_poll_interval,
                "dnd_enabled": dnd_enabled,
                "dnd_start_time": dnd_start_time,
                "dnd_end_time": dnd_end_time,
                "poll_batch_summary_enabled": poll_batch_summary_enabled,
                "card_image_enabled": card_image_enabled,
                "startup_quiet_enabled": startup_quiet_enabled,
                "startup_quiet_seconds": startup_quiet_seconds,
                "startup_quiet_keep_urgent": startup_quiet_keep_urgent,
                "startup_quiet_only_after_boot": startup_quiet_only_after_boot,
                "minimal_push_enabled": minimal_push_enabled,
                "ssh_ignore_loopback": ssh_ignore_loopback,
                "ssh_ignore_lan": ssh_ignore_lan,
                "ssh_open_remind_minutes": ssh_open_remind_minutes,
                "ssh_open_timeout_by_event": True,
                "nas_patrol_enabled": nas_patrol_enabled,
                "nas_patrol_cron": nas_patrol_cron,
                "title_prefix": title_prefix,
                "bark_icon": bark_icon,
                "web_password_enabled": password_enabled,
            }
        )
        if message_templates is not None:
            raw["message_templates"] = message_templates

        try:
            _save_raw_config(raw)
        except Exception as e:
            return jsonify({"ok": False, "message": f"配置写入失败（{e}），请检查 config 目录是否可写。"}), 500

        if password_enabled != previous_password_enabled:
            _delete_all_sessions()
            g.refresh_auth_cookie = False

        db_access_warnings = _collect_external_db_access_warnings(raw, events)
        if callable(on_config_saved):
            try:
                on_config_saved()
            except Exception as e:
                return jsonify({
                    "ok": True,
                    "message": f"配置已保存，但热加载失败（{e}），请停止并重新启动应用后生效。",
                    "warnings": warning_messages(db_access_warnings), "warning_details": db_access_warnings,
                }), 200

        return jsonify({
            "ok": True,
            "message": "配置已保存，以下数据源仍需处理。" if db_access_warnings else "配置已保存，监控已热加载生效。",
            "warnings": warning_messages(db_access_warnings), "warning_details": db_access_warnings,
        })

    @app.post("/api/message-template/preview")
    def message_template_preview():
        """抽屉实时预览：用样例数据渲染草稿或已存模板。"""
        payload = request.get_json(silent=True) or {}
        event_type = str(payload.get("event_type") or "").strip()
        if not event_type:
            return jsonify({"ok": False, "message": "缺少 event_type。"}), 400
        if not is_template_allowed(event_type):
            return jsonify({"ok": False, "message": "该事件不支持自定义模板。"}), 400
        raw = _load_raw_config()
        prefix = _title_prefix_from_dict(raw)
        official_title = MultiPlatformNotifier.EVENT_TITLES.get(
            event_type, f"📋 飞牛NAS-系统事件: {event_type}"
        )
        official_note = MultiPlatformNotifier.EVENT_NOTES.get(event_type, "") or ""
        sample = sample_event_data(event_type)
        ts = "2026-11-23 12:00:00"
        title_override = payload.get("title")
        body_override = payload.get("body")
        has_draft = "title" in payload or "body" in payload
        rendered = render_message(
            event_type,
            sample,
            timestamp=ts,
            prefix=prefix,
            templates=normalize_message_templates(raw.get("message_templates")),
            official_title=official_title,
            official_note=official_note,
            # None 与空串同义：与试发接口一致，避免把 JSON null 渲染成字面量 "None"
            title_override=str(title_override or "") if has_draft else None,
            body_override=str(body_override or "") if has_draft else None,
        )
        if rendered is None:
            # 无自定义时预览官方默认模板文案（抽屉预填）
            fid = family_id_for_event(event_type) or ""
            def_title, def_body = builtin_template(fid)
            rendered = render_message(
                event_type,
                sample,
                timestamp=ts,
                prefix=prefix,
                official_title=official_title,
                official_note=official_note,
                title_override=def_title,
                body_override=def_body,
            )
        if rendered is None:
            return jsonify({"ok": False, "message": "预览渲染失败。"}), 400
        scope, title, body = rendered
        warnings = []
        if len(title) > TITLE_SOFT_WARN_CHARS:
            warnings.append(f"标题约 {len(title)} 字，部分渠道可能截断（建议 ≤{TITLE_SOFT_WARN_CHARS}）。")
        # 返回渲染上下文（含别名规范化后的 ip/threshold 等），供芯片灰显判断
        sample_vars = build_context(
            event_type,
            sample,
            prefix=prefix,
            timestamp=ts,
            official_title=official_title,
            official_note=official_note,
        )
        return jsonify({
            "ok": True,
            "data": {
                "scope": scope,
                "title": title,
                "body": body,
                "sample_vars": sample_vars,
                "warnings": warnings,
                "status": template_status_for_event(
                    event_type, normalize_message_templates(raw.get("message_templates"))
                ),
            },
        })

    @app.post("/api/message-template/test")
    def message_template_test():
        """用草稿或已存模板构造样例事件并试发到已配置渠道。"""
        notifier = None
        try:
            payload = request.get_json(silent=True) or {}
            event_type = str(payload.get("event_type") or "").strip()
            if not event_type:
                return jsonify({"ok": False, "message": "缺少 event_type。"}), 400
            if not is_template_allowed(event_type):
                return jsonify({"ok": False, "message": "该事件不支持自定义模板。"}), 400
            raw = _load_raw_config()
            if as_bool(raw.get("minimal_push_enabled"), False) and not as_bool(
                raw.get("poll_batch_summary_enabled"), False
            ):
                return jsonify({
                    "ok": False,
                    "message": "当前已开启极简推送，自定义模板不会生效；请先关闭极简后再试发。",
                }), 400
            templates = normalize_message_templates(raw.get("message_templates"))
            scope = str(payload.get("scope") or "event").strip()
            if "title" in payload or "body" in payload:
                entry = {
                    "title": str(payload.get("title") or ""),
                    "body": str(payload.get("body") or ""),
                    "updated_at": now_iso(),
                }
                if not entry["title"].strip() and not entry["body"].strip():
                    return jsonify({"ok": False, "message": "标题与正文不能同时为空。"}), 400
                if scope == "family":
                    fid = family_id_for_event(event_type)
                    if not fid:
                        return jsonify({"ok": False, "message": "无法解析事件族。"}), 400
                    templates["families"][fid] = entry
                    # 试发时去掉该事件覆盖，确保能看到族模板效果
                    templates["events"].pop(event_type, None)
                else:
                    templates["events"][event_type] = entry
            raw_for_send = dict(raw)
            raw_for_send["message_templates"] = templates
            # 试发时关闭极简，确保走模板路径
            raw_for_send["minimal_push_enabled"] = False
            notifier = _build_notifier_from_raw(raw_for_send)
            sample = sample_event_data(event_type)
            sample["_template_test"] = secrets.token_hex(6)
            ts = now_iso().replace("T", " ").replace("Z", "")
            ok, channel_results = notifier.send_notification(
                event_type, sample, "", ts
            )
            channel_results = redact_json(channel_results) if isinstance(channel_results, list) else []
            if ok:
                failures = [
                    f"{cr.get('channel') or '渠道'}: {cr.get('error') or '发送失败'}"
                    for cr in channel_results
                    if isinstance(cr, dict) and (cr.get("error") or not cr.get("success"))
                ]
                partial = bool(failures)
                message = (
                    "试发部分成功。" + "；".join(failures)
                    if partial
                    else "试发已发送，请检查各渠道是否收到样例消息。"
                )
                return jsonify({
                    "ok": True,
                    "partial": partial,
                    "message": redact_secrets(message),
                    "channel_results": channel_results or [],
                })
            fail_bits = []
            for cr in channel_results or []:
                if not isinstance(cr, dict):
                    continue
                name = str(cr.get("channel") or "渠道")
                err = cr.get("error")
                if err:
                    fail_bits.append(f"{name}: {err}")
                elif not cr.get("success"):
                    fail_bits.append(f"{name}: 发送失败")
            detail = "；".join(fail_bits) if fail_bits else "请检查渠道配置"
            return jsonify({
                "ok": False,
                "message": redact_secrets(f"试发失败。{detail}"),
                "channel_results": channel_results or [],
            }), 500
        except Exception as e:
            return jsonify({"ok": False, "message": redact_secrets(f"试发异常：{e}")}), 500
        finally:
            if notifier is not None:
                try:
                    notifier.close()
                except Exception:
                    app.logger.warning("关闭模板试发通知器失败", exc_info=True)

    @app.post("/api/test")
    def test_push():
        notifier = None
        try:
            payload = request.get_json(silent=True) or {}
            content = (payload.get("content") or "").strip()
            if not content:
                return jsonify({"ok": False, "message": "请输入要测试的内容。"}), 400

            raw = _load_raw_config()
            notifier = _build_notifier_from_raw(raw)

            out = notifier.send_system_notification(
                "TEST_PUSH",
                content,
                {
                    "hostname": socket.gethostname(),
                    "version": get_app_version(),
                },
            )
            ok = out.get("success", False) if isinstance(out, dict) else bool(out)
            channel_results = out.get("channel_results") if isinstance(out, dict) else None
            channel_results = redact_json(channel_results) if isinstance(channel_results, list) else []
            if ok:
                fail_count = out.get("fail_count", 0) if isinstance(out, dict) else 0
                failures = [f"{cr.get('channel') or '渠道'}: {cr.get('error') or '发送失败'}"
                            for cr in channel_results if isinstance(cr, dict) and (cr.get("error") or not cr.get("success"))]
                partial = bool(fail_count or failures)
                message = ("测试消息部分发送成功，部分目标失败。" + "；".join(failures)
                           if partial else "测试消息已发送，请检查各渠道是否收到。")
                return jsonify({
                    "ok": True,
                    "partial": partial,
                    "message": redact_secrets(message),
                    "channel_results": channel_results or [],
                })
            # 拼出各渠道失败原因，便于排查魔法推送等自建服务
            fail_bits = []
            if isinstance(channel_results, list):
                for cr in channel_results:
                    if not isinstance(cr, dict):
                        continue
                    name = str(cr.get("channel") or "渠道")
                    err = cr.get("error")
                    if err:
                        fail_bits.append(f"{name}: {err}")
                    elif not cr.get("success"):
                        fail_bits.append(f"{name}: 发送失败")
            detail = "；".join(fail_bits) if fail_bits else "请检查配置"
            return jsonify({
                "ok": False,
                "message": redact_secrets(f"所有渠道发送失败。{detail}"),
                "channel_results": channel_results or [],
            }), 500
        except Exception as e:
            return jsonify({"ok": False, "message": redact_secrets(f"测试发送异常：{e}")}), 500
        finally:
            if notifier is not None:
                try:
                    notifier.close()
                except Exception:
                    app.logger.warning("关闭测试推送通知器失败", exc_info=True)

    @app.post("/api/nas-patrol/run")
    def run_nas_patrol():
        """立即执行一次 NAS 巡检推送（不等待 Cron）。"""
        try:
            runtime = get_runtime_monitor_app()
            if runtime is None:
                return jsonify({
                    "ok": False,
                    "message": "监控进程未就绪（请确认以完整服务启动，而非仅 UI）。",
                }), 503
            from monitor.nas_patrol import run_nas_patrol_now

            ok, message = run_nas_patrol_now(runtime)
            if ok:
                raw = _load_raw_config()
                access_warnings = _collect_external_db_access_warnings(
                    raw, raw.get("monitor_events") or [], include_patrol=True)
                return jsonify({"ok": True, "message": message,
                                "warnings": warning_messages(access_warnings), "warning_details": access_warnings})
            # 未配置渠道 / 运行时未就绪属于可预期的配置问题，用 400；真实推送失败仍用 500
            text = str(message or "")
            status = 400 if (
                text.startswith("未配置")
                or text.startswith("运行时未就绪")
                or "请先保存" in text
            ) else 500
            return jsonify({"ok": False, "message": message}), status
        except Exception as e:
            return jsonify({"ok": False, "message": f"巡检执行异常：{e}"}), 500

    @app.get("/api/push-stats")
    def get_push_stats():
        """推送数据汇总：总条数/成功/失败，当日条数/成功/失败（基于 SQLite push_history）。"""
        try:
            stats = get_push_history_stats(_load_raw_config)
            return jsonify({
                "ok": True,
                "data": stats,
            })
        except Exception:
            return jsonify({
                "ok": True,
                "data": {
                    "total": {"total": 0, "success": 0, "fail": 0},
                    "today": {"total": 0, "success": 0, "fail": 0},
                },
            })

    @app.get("/api/push-history")
    def get_push_history():
        """推送记录列表：分页，可选按成功/失败筛选。"""
        try:
            limit = min(100, max(1, request.args.get("limit", 50, type=int)))
            offset = max(0, request.args.get("offset", 0, type=int))
            success_filter = _parse_success_filter(request.args.get("success"))
            rows = list_push_history_records(
                _load_raw_config,
                limit=limit,
                offset=offset,
                success_filter=success_filter,
            )
            return jsonify({"ok": True, "data": rows})
        except Exception as e:
            return jsonify({"ok": False, "message": str(e)}), 500

    @app.get("/api/push-history/<int:record_id>")
    def get_push_history_detail(record_id):
        """单条推送记录详情。"""
        try:
            row = get_push_history_record(_load_raw_config, record_id)
            if row is None:
                return jsonify({"ok": False, "message": "记录不存在"}), 404
            return jsonify({"ok": True, "data": row})
        except Exception as e:
            return jsonify({"ok": False, "message": str(e)}), 500

    @app.get("/history")
    def history_page():
        """推送记录二级页：列表 + 筛选 + 加载更多 + 查看详情。"""
        return render_template("history.html", favicon_url=favicon_url)

    @app.get("/support/img/<path:name>")
    def support_qr(name: str):
        """支持作者页收款码（仅允许白名单文件名）。"""
        safe = Path(name).name
        if safe not in SUPPORT_QR_FILENAMES:
            abort(404)
        if not SUPPORT_QR_DIR.is_dir():
            abort(404)
        target = SUPPORT_QR_DIR / safe
        if not target.is_file():
            abort(404)
        return send_from_directory(str(SUPPORT_QR_DIR), safe)

    @app.get("/support")
    def support_page():
        """支持作者：展示 README 中与捐赠说明一致的收款二维码。"""
        wechat_src = (
            url_for("support_qr", name="wechat_pay.jpg")
            if SUPPORT_QR_DIR.is_dir() and (SUPPORT_QR_DIR / "wechat_pay.jpg").is_file()
            else ""
        )
        ali_src = (
            url_for("support_qr", name="ali_pay.jpg")
            if SUPPORT_QR_DIR.is_dir() and (SUPPORT_QR_DIR / "ali_pay.jpg").is_file()
            else ""
        )
        return render_template(
            "support.html",
            favicon_url=favicon_url,
            wechat_src=wechat_src,
            ali_src=ali_src,
        )

    @app.get("/faq")
    def faq_page():
        """常见问题页。"""
        return render_template("faq.html", favicon_url=favicon_url)

    @app.get("/")
    def index():
        """重新打开或刷新时复用未过期的会话，不恢复已过期会话。"""
        if _touch_session(_get_session_id_from_cookie(), SESSION_IDLE_SECONDS, scope=_auth_cookie_path()):
            g.refresh_auth_cookie = True
        return render_template(
            "index.html",
            icon_url=icon_url,
            favicon_url=favicon_url,
        )


    return app


def start_ui_server_in_background(on_config_saved=None) -> UIServerSupervisor:
    """启动并持续维护配置 UI 服务。on_config_saved 用于保存配置后的热加载。

    - 统一网关：设置 FNMB_GATEWAY_SOCKET 时监听该 Unix Socket（FPK），前缀取 FNMB_GATEWAY_PREFIX；
      此时不再开 TCP 入口，用户无需填写端口。
    - TCP（Docker 等无网关场景）：UI_HOST（默认 0.0.0.0）/ UI_PORT（默认 18080）；剥离客户端自带的 X-Trim-* 头。
    """
    socket_path = (os.getenv("FNMB_GATEWAY_SOCKET") or "").strip()
    host = (os.getenv("UI_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    tcp_port = "" if socket_path else os.getenv("UI_PORT", "18080")
    return UIServerSupervisor(
        lambda: create_app(on_config_saved=on_config_saved),
        host, tcp_port,
        socket_path,
        (os.getenv("FNMB_GATEWAY_PREFIX") or "").strip(),
    ).start()


if __name__ == "__main__":
    # 本地调试：只启动 UI，不启动监控（无需配置 Webhook 即可打开页面）
    repo_root = Path(__file__).resolve().parent.parent.parent
    os.chdir(repo_root)
    app = create_app()
    app.wsgi_app = StripGatewayHeadersMiddleware(app.wsgi_app)
    port = int(os.getenv("UI_PORT", "18080"))
    print(f"配置 UI: http://127.0.0.1:{port}")
    app.run(host="127.0.0.1", port=port, debug=True)
