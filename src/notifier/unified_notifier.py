"""
统一通知器
根据配置决定使用企业微信webhook、钉钉或飞书进行消息推送
支持勿扰模式：时段内缓冲事件，结束后汇总为一条推送
"""

import json
import copy
import hashlib
import logging
import os
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional, Set, Tuple

from config import TITLE_PREFIX_DEFAULT
from utils.logtime_display import get_logtime_display_offset_seconds
from utils.notification_outbox import NotificationOutbox, OutboxWriteError, RETRY_SECONDS
from utils.startup_quiet import SUMMARY_EVENT_TYPES, StartupQuietWindow, event_amount
from .multi_platform_notifier import DOCKER_CONTAINER_EVENT_TYPES, MultiPlatformNotifier
from monitor.db_log_poller import DB_EVENT_ID_TO_PROJECT
from monitor.sqlite_uri import connect_readonly_with_fallback


def _truncate_channel_results_for_storage(channel_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """截断每条渠道的 response 便于入库，避免 detail 超长。"""
    out = []
    for cr in channel_results:
        c = dict(cr)
        r = c.get("response")
        if r is not None and isinstance(r, dict):
            s = json.dumps(r, ensure_ascii=False)
            if len(s) > 500:
                c["response"] = {"_preview": s[:500] + "…"}
        out.append(c)
    return out


def _failure_summary_from_channel_results(channel_results: List[Dict[str, Any]]) -> str:
    """从各渠道结果拼一段可读失败原因，写入 push_history.detail。"""
    parts: List[str] = []
    for cr in channel_results or []:
        if cr.get("success"):
            continue
        ch = str(cr.get("channel") or "?")
        err = (cr.get("error") or "").strip()
        parts.append(f"{ch}: {err}" if err else f"{ch}: 发送失败")
    return "; ".join(parts)[:800] if parts else ""


def _channel_results_skipped(channel_results: List[Dict[str, Any]]) -> str:
    for cr in channel_results or []:
        skipped = str(cr.get("skipped") or "").strip()
        if skipped:
            return skipped
    return ""


def _event_summary(event_type: str, event_data: Dict[str, Any]) -> str:
    """从 event_data 生成一条简短摘要，用于推送记录列表展示。"""
    data = event_data.get("data") if isinstance(event_data.get("data"), dict) else {}
    parts = []
    if event_type in ('AddUser', 'DelUser'):
        if event_data.get('target_user'):
            parts.append(f"目标用户: {event_data['target_user']}")
        if event_data.get('target_uid') not in (None, ''):
            parts.append(f"目标用户 UID: {event_data['target_uid']}")
    if event_data.get("user") or event_data.get("IP"):
        parts.append(f"{event_data.get('user', '')}@{event_data.get('IP', '')}".strip("@"))
    if data.get("DISPLAY_NAME") or data.get("APP_NAME"):
        parts.append(data.get("DISPLAY_NAME") or data.get("APP_NAME", ""))
    if event_data.get("name"):
        parts.append(event_data.get("name", ""))
    if event_data.get("message"):
        msg = (event_data.get("message") or "")[:80]
        if msg:
            parts.append(msg)
    if not parts:
        parts.append(event_type)
    return " | ".join(str(p).strip() for p in parts if p)[:200]


@dataclass
class NotificationResult:
    """通知发送结果"""
    success: bool
    method: str  # 'wechat', 'dingtalk', 'feishu', 'multiple', 'none'
    details: Dict[str, Any] = None


class UnifiedNotifier:
    """统一通知器，支持多平台推送"""
    # 轻量缓冲仅覆盖“不在 logger_data.db3 log 表里”的事件，避免与 DB 汇总重复计数。
    DND_LIGHT_BUFFER_EVENT_TYPES: frozenset[str] = frozenset({
        "BACKUP_TASK_SUCCESS",
        "BACKUP_TASK_FAILED",
        "BACKUP_TASK_PARTIAL_SUCCESS",
        "TRIM_RESOURCE_ADDED",
        "TRIM_SCRAPE_SUCCESS",
        "PHOTO_SHARE_CREATED",
        "PHOTO_SHARE_EXPIRED",
        "PHOTO_DEVICE_REGISTERED",
        "FACE_RECOGNITION_UPDATED",
        "MUSIC_TRACK_ADDED",
        "MUSIC_TRACK_REMOVED",
        "MUSIC_LIBRARY_SUMMARY",
        "MUSIC_FAVORITED",
        "MUSIC_PLAYLIST_TRACK_ADDED",
        "WAN_IP_CHANGED",
        # SSH 现主要来自 journal，不在 logger_data.db3
        "SSH_LOGIN_SUCCESS",
        "SSH_AUTH_FAILED",
        "SSH_INVALID_USER",
        "SSH_DISCONNECTED",
        "SSH_ENABLED",
        "SSH_DISABLED",
        "SSH_OPEN_TIMEOUT",
    })
    # 外部库轮询事件（不在 logger_data.db3）；主日志事件由 _query_dnd_events_summary 统计，勿重复计入。
    DND_EXTERNAL_POLLER_EVENT_TYPES: frozenset[str] = (
        DND_LIGHT_BUFFER_EVENT_TYPES
        | frozenset(DOCKER_CONTAINER_EVENT_TYPES)
        | frozenset({
            "MEDIA_LOGIN_SUCC",
            "MEDIA_LOGOUT",
            "SCHEDULER_TASK_SUCCESS",
            "SCHEDULER_TASK_FAILED",
            "SCHEDULER_TASK_CONDITION_FAILED",
        })
    )
    DND_MAIN_LOG_SOURCES: frozenset[str] = frozenset({"db", "logger_db"})
    DND_SOURCE_REQUIRED_EVENT_TYPES: frozenset[str] = frozenset({
        "MEDIA_LOGIN_SUCC",
        "MEDIA_LOGOUT",
    })

    def __init__(self, config):
        """
        初始化统一通知器
        
        Args:
            config: 配置对象
        """
        self.config = config
        self.logger = logging.getLogger(__name__)
        # 记录最近一次已发送的勿扰汇总时段结束时间（ISO 字符串），避免重复发送
        self._last_dnd_summary_end: str = ""
        self._last_dnd_enabled = bool(getattr(config, "dnd_enabled", False))
        self._last_dnd_start_time = str(getattr(config, "dnd_start_time", "22:00") or "22:00")
        self._last_dnd_end_time = str(getattr(config, "dnd_end_time", "07:00") or "07:00")
        self._dnd_light_buffer_counts: Dict[str, int] = {}
        self._dnd_light_buffer_lock = threading.Lock()
        self._dnd_delivery_lock = threading.RLock()
        self._dnd_outbox: Optional[NotificationOutbox] = None
        self._dnd_memory_state: Dict[str, Any] = {}
        self._startup_quiet = self._build_startup_quiet_window()
        self._load_last_dnd_summary_end()
        dnd_state = self._read_dnd_state()
        self._sync_dnd_counts(dnd_state)
        if not self._last_dnd_enabled and (dnd_state.get("periods") or dnd_state.get("receipts")):
            # 配置写入关闭后、热加载清理前崩溃，也须在下次启动取消旧状态。
            self._clear_dnd_light_buffer("启动时勿扰已关闭")

        # 根据配置初始化多平台通知器
        self.multi_platform_notifier = MultiPlatformNotifier(
            wechat_webhook_url=config.wechat_webhook_url,
            dingtalk_webhook_url=config.dingtalk_webhook_url,
            feishu_webhook_url=config.feishu_webhook_url,
            feishu_payload_template=getattr(config, "feishu_payload_template", ""),
            bark_url=config.bark_url,
            bark_icon=getattr(config, "bark_icon", "") or "",
            pushplus_params=config.pushplus_params,
            magic_push_params=getattr(config, "magic_push_params", "") or "",
            smtp_params=getattr(config, "smtp_params", "") or "",
            wecom_app_params=getattr(config, "wecom_app_params", "") or "",
            webhook_params=getattr(config, "webhook_params", "") or "",
            meow_params=getattr(config, "meow_params", "") or "",
            title_prefix=getattr(config, "title_prefix", TITLE_PREFIX_DEFAULT),
            minimal_push_enabled=bool(getattr(config, "minimal_push_enabled", False)),
            poll_batch_summary_enabled=bool(getattr(config, "poll_batch_summary_enabled", False)),
            message_templates=getattr(config, "message_templates", None),
            user_lookup_db_path=getattr(config, "trim_media_db_path", "") or "",
            activity_user_lookup_db_path=getattr(config, "trim_activity_db_path", "") or "",
            logger_user_lookup_db_path=getattr(config, "logger_db_path", "") or "",
            dedup_window=config.dedup_window,
            pool_size=config.http_pool_size,
            retries=config.http_retry_count,
            timeout=config.http_timeout
        )
        self.logger.debug("多平台通知器已初始化")

    def reload_config(self):
        """按当前 self.config 重新创建多平台通知器（保存配置后热加载用）。"""
        old = self.multi_platform_notifier
        # 先停旧器再创建新器，避免磁盘合并定时器双跑
        if old:
            try:
                old.close()
            except Exception as e:
                self.logger.warning("关闭旧通知器失败: %s", e)
        self.multi_platform_notifier = MultiPlatformNotifier(
            wechat_webhook_url=self.config.wechat_webhook_url,
            dingtalk_webhook_url=self.config.dingtalk_webhook_url,
            feishu_webhook_url=self.config.feishu_webhook_url,
            feishu_payload_template=getattr(self.config, "feishu_payload_template", ""),
            bark_url=self.config.bark_url,
            bark_icon=getattr(self.config, "bark_icon", "") or "",
            pushplus_params=self.config.pushplus_params,
            magic_push_params=getattr(self.config, "magic_push_params", "") or "",
            smtp_params=getattr(self.config, "smtp_params", "") or "",
            wecom_app_params=getattr(self.config, "wecom_app_params", "") or "",
            webhook_params=getattr(self.config, "webhook_params", "") or "",
            meow_params=getattr(self.config, "meow_params", "") or "",
            title_prefix=getattr(self.config, "title_prefix", TITLE_PREFIX_DEFAULT),
            minimal_push_enabled=bool(getattr(self.config, "minimal_push_enabled", False)),
            poll_batch_summary_enabled=bool(getattr(self.config, "poll_batch_summary_enabled", False)),
            message_templates=getattr(self.config, "message_templates", None),
            user_lookup_db_path=getattr(self.config, "trim_media_db_path", "") or "",
            activity_user_lookup_db_path=getattr(self.config, "trim_activity_db_path", "") or "",
            logger_user_lookup_db_path=getattr(self.config, "logger_db_path", "") or "",
            dedup_window=self.config.dedup_window,
            pool_size=self.config.http_pool_size,
            retries=self.config.http_retry_count,
            timeout=self.config.http_timeout,
        )
        self.logger.info("多平台通知器已热加载配置")
        window = getattr(self, "_startup_quiet", None)
        if window is None:
            self._startup_quiet = self._build_startup_quiet_window()
        else:
            self._configure_startup_quiet(window)
        self._load_last_dnd_summary_end()
        self._handle_dnd_config_transition_after_reload()

    def _build_startup_quiet_window(self) -> StartupQuietWindow:
        """按当前配置创建启动静默期窗口（状态落盘在 cursor_dir）。"""
        cursor_dir = str(getattr(self.config, "cursor_dir", "") or "").strip() or "./data/cursor"
        window = StartupQuietWindow(cursor_dir, logger=self.logger)
        self._configure_startup_quiet(window)
        return window

    def _configure_startup_quiet(self, window: StartupQuietWindow) -> None:
        was_enabled = bool(window.enabled)
        window.configure(
            enabled=bool(getattr(self.config, "startup_quiet_enabled", False)),
            seconds=getattr(self.config, "startup_quiet_seconds", 180),
            keep_urgent=bool(getattr(self.config, "startup_quiet_keep_urgent", True)),
            only_after_boot=bool(getattr(self.config, "startup_quiet_only_after_boot", True)),
        )
        # 热加载关闭静默期：立刻补发已折叠计数，避免永远留在磁盘里
        if was_enabled and not window.enabled:
            self.flush_startup_quiet_if_needed(force=True)

    @staticmethod
    def _startup_quiet_event_count(event_type: str, event_data: Dict[str, Any]) -> int:
        """汇总类事件按自带条数折叠（count / total / items / by_type），其余算一条。"""
        return event_amount(event_type, event_data)

    def flush_startup_quiet_if_needed(self, *, force: bool = False) -> None:
        """静默期结束后补一条「折叠 N 条」汇总；仅推送成功后才清空计数。"""
        window = getattr(self, "_startup_quiet", None)
        if window is None:
            return
        if not force and not window.enabled:
            return
        try:
            summary = window.peek_summary(force=force)
        except Exception as e:
            self.logger.warning("启动静默期汇总生成失败: %s", e)
            return
        if not summary:
            return
        try:
            out = self.multi_platform_notifier.send_system_notification(
                "STARTUP_QUIET_SUMMARY", summary, {"hostname": "", "version": ""}
            )
        except Exception as e:
            self.logger.warning("启动静默期汇总推送失败: %s", e)
            return
        success = out.get("success", False) if isinstance(out, dict) else bool(out)
        if not success:
            channel_results = out.get("channel_results") if isinstance(out, dict) else []
            self._record_system_notification_failure(
                "STARTUP_QUIET_SUMMARY", summary, {"hostname": "", "version": ""},
                channel_results if isinstance(channel_results, list) else [],
            )
            return
        try:
            window.confirm_summary()
        except Exception as e:
            self.logger.warning("启动静默期汇总确认落盘失败: %s", e)
            return
        self.logger.info("启动静默期汇总已发送：%s", summary)

    def _handle_dnd_config_transition_after_reload(self) -> None:
        """
        处理勿扰配置变更的边界行为：
        - 从关闭切到开启时，不应立刻补发“历史已结束时段”的汇总；
        - 开启状态下修改时段时，同样不补发旧时段汇总。
        """
        curr_enabled = bool(getattr(self.config, "dnd_enabled", False))
        curr_start = str(getattr(self.config, "dnd_start_time", "22:00") or "22:00")
        curr_end = str(getattr(self.config, "dnd_end_time", "07:00") or "07:00")

        enabled_just_now = (not self._last_dnd_enabled) and curr_enabled
        disabled_just_now = self._last_dnd_enabled and (not curr_enabled)
        window_changed_while_enabled = self._last_dnd_enabled and curr_enabled and (
            curr_start != self._last_dnd_start_time or curr_end != self._last_dnd_end_time
        )
        if disabled_just_now:
            self._clear_dnd_light_buffer("关闭勿扰")
            self.logger.info("勿扰配置变更：已关闭勿扰，本轮及后续将不再进行勿扰汇总检查")
        if enabled_just_now or window_changed_while_enabled:
            start_dt, end_dt = self._calc_latest_dnd_period()
            if end_dt is not None:
                self._save_last_dnd_summary_end(end_dt.isoformat())
                self.logger.info("勿扰配置变更：已对齐勿扰汇总游标至 %s，避免立即补发历史汇总", end_dt.isoformat())

        self._last_dnd_enabled = curr_enabled
        self._last_dnd_start_time = curr_start
        self._last_dnd_end_time = curr_end

    def _dnd_summary_cursor_file(self) -> Optional[Path]:
        """勿扰汇总游标文件路径（持久化最近汇总结束点，避免重启后重复推送）。"""
        cursor_dir = (getattr(self.config, "cursor_dir", "") or "").strip()
        if not cursor_dir:
            return None
        p = Path(cursor_dir)
        if not p.is_absolute():
            p = Path.cwd() / p
        try:
            p.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.logger.debug("创建 cursor_dir 失败，跳过勿扰游标持久化: %s", e)
            return None
        return p / "dnd_summary_cursor.txt"

    def _load_last_dnd_summary_end(self) -> None:
        stored = self._read_dnd_state()
        self._last_dnd_summary_end = str(stored.get("cursor") or "")
        fp = self._dnd_summary_cursor_file()
        if not fp or not fp.exists():
            return
        try:
            raw = fp.read_text(encoding="utf-8").strip()
            if raw:
                self._last_dnd_summary_end = max(self._last_dnd_summary_end, raw)
        except Exception as e:
            self.logger.debug("读取勿扰游标失败: %s", e)

    def _save_last_dnd_summary_end(self, end_key: str) -> None:
        def save(state):
            state["cursor"] = max(str(state.get("cursor") or ""), end_key)
        self._update_dnd_state(save)
        self._last_dnd_summary_end = max(self._last_dnd_summary_end, end_key)
        fp = self._dnd_summary_cursor_file()
        if not fp:
            return
        try:
            fp.write_text(end_key, encoding="utf-8")
        except Exception as e:
            self.logger.debug("写入勿扰游标失败: %s", e)

    def _dnd_minutes_since_midnight(self, time_str: str) -> int:
        """将 HH:MM 转为当日 0 点起的分钟数。"""
        try:
            parts = time_str.strip().split(":")
            h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
            return max(0, min(24 * 60 - 1, h * 60 + m))
        except (ValueError, IndexError):
            return 0

    def _in_dnd_window(self) -> bool:
        """当前时间是否在勿扰时段内（与 Cron 一致，使用系统本地时区）。"""
        enabled = getattr(self.config, "dnd_enabled", False)
        if not enabled:
            return False
        start_s = getattr(self.config, "dnd_start_time", "22:00") or "22:00"
        end_s = getattr(self.config, "dnd_end_time", "07:00") or "07:00"
        now = datetime.now()
        current = now.hour * 60 + now.minute
        start_m = self._dnd_minutes_since_midnight(start_s)
        end_m = self._dnd_minutes_since_midnight(end_s)
        if end_m <= start_m:
            return current >= start_m or current < end_m
        return start_m <= current < end_m

    def _normalize_db_event_type(
        self,
        db_event_id: str,
        uname: str,
        service_id: str = "",
        category: str = "",
        parameter: str = "",
    ) -> str:
        """将数据库 eventId 归一化为项目内 event_type（与轮询器一致）。"""
        et = DB_EVENT_ID_TO_PROJECT.get(db_event_id, db_event_id)
        if db_event_id == "SshdLoginAuthFail" and (uname or "").strip().lower() == "invalid":
            return "SSH_INVALID_USER"
        if et in ("LoginSucc", "Logout") and bool(getattr(self.config, "media_lib_logger_enabled", False)):
            patterns = [
                str(p).strip().lower()
                for p in (getattr(self.config, "media_lib_service_patterns", []) or [])
                if str(p).strip()
            ]
            if patterns:
                hay = f"{service_id or ''}\t{category or ''}\t{parameter or ''}".lower()
                if any(p in hay for p in patterns):
                    return "MEDIA_LOGIN_SUCC" if et == "LoginSucc" else "MEDIA_LOGOUT"
        return et

    def _calc_latest_dnd_period(self) -> Tuple[Optional[datetime], Optional[datetime]]:
        """
        计算“最近一个已结束的勿扰时段”时间窗（系统本地时区）。
        返回 (start_dt, end_dt)。若当前在勿扰时段内或无法确定，返回 (None, None)。
        """
        if not getattr(self.config, "dnd_enabled", False):
            return None, None
        start_s = getattr(self.config, "dnd_start_time", "22:00") or "22:00"
        end_s = getattr(self.config, "dnd_end_time", "07:00") or "07:00"
        now = datetime.now()
        start_m = self._dnd_minutes_since_midnight(start_s)
        end_m = self._dnd_minutes_since_midnight(end_s)
        current_m = now.hour * 60 + now.minute
        cross_day = end_m <= start_m

        # 当前仍在勿扰时段，不生成汇总
        if self._in_dnd_window():
            return None, None

        if cross_day:
            # 跨天：仅在 end~start 这个“白天窗口”允许汇总（典型 07:00~22:00）
            if not (end_m <= current_m < start_m):
                return None, None
            end_dt = now.replace(hour=end_m // 60, minute=end_m % 60, second=0, microsecond=0)
            start_dt = (end_dt - timedelta(days=1)).replace(hour=start_m // 60, minute=start_m % 60)
            return start_dt, end_dt

        # 非跨天：选择最近一个已结束的时段
        if current_m < start_m:
            end_dt = (now - timedelta(days=1)).replace(hour=end_m // 60, minute=end_m % 60, second=0, microsecond=0)
            start_dt = end_dt.replace(hour=start_m // 60, minute=start_m % 60)
        else:
            end_dt = now.replace(hour=end_m // 60, minute=end_m % 60, second=0, microsecond=0)
            start_dt = now.replace(hour=start_m // 60, minute=start_m % 60, second=0, microsecond=0)
            if current_m < end_m:
                return None, None
        return start_dt, end_dt

    def _query_dnd_events_summary(self, start_dt: datetime, end_dt: datetime) -> Dict[str, int]:
        """按勿扰时段从 logger_data.db3 查询并统计事件数（仅统计 monitor_events 内事件）。"""
        db_path = getattr(self.config, "logger_db_path", "") or ""
        if not db_path or not os.path.exists(db_path):
            return {}
        offset = get_logtime_display_offset_seconds()
        start_ts = int(start_dt.timestamp()) - offset
        end_ts = int(end_dt.timestamp()) - offset
        monitor_set = set(getattr(self.config, "monitor_events", []) or [])
        if not monitor_set:
            return {}

        by_type: Dict[str, int] = defaultdict(int)
        conn = connect_readonly_with_fallback(db_path, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT eventId, uname, serviceId, category, parameter FROM log "
                "WHERE logtime >= ? AND logtime < ? ORDER BY id ASC",
                (start_ts, end_ts),
            )
            for row in cur.fetchall():
                et = self._normalize_db_event_type(
                    str(row["eventId"] or ""),
                    str(row["uname"] or ""),
                    str(row["serviceId"] or ""),
                    str(row["category"] or ""),
                    str(row["parameter"] or ""),
                )
                if et in monitor_set:
                    by_type[et] += 1
        finally:
            conn.close()
        return dict(by_type)

    def _build_dnd_summary_from_db(self, start_dt: datetime, end_dt: datetime, by_type: Dict[str, int]) -> str:
        """基于数据库统计结果生成勿扰汇总文案。"""
        titles = MultiPlatformNotifier.EVENT_TITLES
        lines = [f"【勿扰时段汇总】{start_dt.strftime('%H:%M')} - {end_dt.strftime('%H:%M')}",
                 f"时段：{start_dt.strftime('%Y-%m-%d %H:%M')} 至 {end_dt.strftime('%Y-%m-%d %H:%M')}"]
        for event_type in sorted(by_type.keys()):
            count = by_type[event_type]
            label = titles.get(event_type, event_type)
            if "飞牛NAS-" in label:
                label = label.split("飞牛NAS-", 1)[-1].strip()
            label = self.multi_platform_notifier._strip_body_emojis(str(label)).strip()
            lines.append(f"· {label} {count} 次")
        self.logger.info("勿扰结束，发送汇总消息（共 %s 条事件）", sum(by_type.values()))
        return "\n".join(lines)

    def _dnd_store(self) -> Optional[NotificationOutbox]:
        cursor_dir = str(getattr(self.config, "cursor_dir", "") or "").strip()
        if not cursor_dir:
            return None
        store = getattr(self, "_dnd_outbox", None)
        if store is None:
            try:
                store = NotificationOutbox(cursor_dir)
            except (OSError, sqlite3.Error) as exc:
                raise OutboxWriteError("勿扰待发数据库不可用") from exc
            self._dnd_outbox = store
        return store

    def _read_dnd_state(self) -> Dict[str, Any]:
        store = self._dnd_store()
        try:
            return store.dnd_state() if store else copy.deepcopy(getattr(self, "_dnd_memory_state", {}))
        except (OSError, sqlite3.Error) as exc:
            raise OutboxWriteError("勿扰待发状态不可读") from exc

    def _update_dnd_state(self, update):
        store = self._dnd_store()
        if store:
            try:
                return store.update_dnd(update)
            except (OSError, sqlite3.Error) as exc:
                raise OutboxWriteError("勿扰状态未能持久化") from exc
        state = self._read_dnd_state()
        result = update(state)
        self._dnd_memory_state = state
        return result

    def _sync_dnd_counts(self, state: Dict[str, Any]) -> None:
        counts: Dict[str, int] = defaultdict(int)
        for period in state.get("periods", {}).values():
            for source in (period.get("counts", {}), period.get("job", {}).get("external_counts", {})):
                for event_type, count in source.items():
                    counts[event_type] += int(count)
        self._dnd_light_buffer_counts = dict(counts)

    def _current_dnd_period(self) -> Tuple[datetime, datetime]:
        now = datetime.now()
        start_m = self._dnd_minutes_since_midnight(getattr(self.config, "dnd_start_time", "22:00"))
        end_m = self._dnd_minutes_since_midnight(getattr(self.config, "dnd_end_time", "07:00"))
        start = now.replace(hour=start_m // 60, minute=start_m % 60, second=0, microsecond=0)
        if end_m <= start_m and now.hour * 60 + now.minute < end_m:
            start -= timedelta(days=1)
        end = start.replace(hour=end_m // 60, minute=end_m % 60)
        if end_m <= start_m:
            end += timedelta(days=1)
        return start, end

    def _buffer_dnd_counts(self, counts: Dict[str, int], event_data: Dict[str, Any], event_type: str) -> None:
        if not counts:
            return
        start, end = self._current_dnd_period()
        fingerprint = self._dnd_fingerprint(event_type, event_data)

        def add(state):
            period = state.setdefault("periods", {}).setdefault(end.isoformat(), {
                "start": start.isoformat(), "end": end.isoformat(), "counts": {}, "seen": {},
            })
            seen = period.setdefault("seen", {})
            if fingerprint and fingerprint in seen:
                return
            for et, count in counts.items():
                period["counts"][et] = int(period["counts"].get(et, 0)) + count
            if fingerprint:
                seen[fingerprint] = True
                # 交接已提交但上游删队列失败时，重启或跨越勿扰边界也不能再发一次。
                receipts = state.setdefault("receipts", {})
                now = time.time()
                receipts[fingerprint] = now
                state["receipts"] = {key: ts for key, ts in receipts.items() if now - ts < 7 * 86400}

        with self._dnd_light_buffer_lock:
            # 写入失败会向调用方传播，不能确认 dnd_skipped 后让上游删除待发批次。
            self._update_dnd_state(add)
            self._sync_dnd_counts(self._read_dnd_state())

    @staticmethod
    def _dnd_fingerprint(event_type: str, event_data: Dict[str, Any]) -> str:
        key = event_data.get("batch_id") or event_data.get("_source_key") or event_data.get("_source_cursor")
        return hashlib.sha256(f"{event_type}:{event_data.get('_source', '')}:{key}".encode()).hexdigest() if key else ""

    def _is_external_dnd_event(self, event_type: str, event_data: Optional[Dict[str, Any]] = None) -> bool:
        et = str(event_type or "").strip()
        if not et or et not in self.DND_EXTERNAL_POLLER_EVENT_TYPES:
            return False
        if not self._dnd_event_in_monitor_set(et):
            return False
        data = event_data if isinstance(event_data, dict) else {}
        source = str(data.get("_source") or "").strip()
        if source in self.DND_MAIN_LOG_SOURCES:
            return False
        if source:
            return True
        return et not in self.DND_SOURCE_REQUIRED_EVENT_TYPES

    def _buffer_event_for_dnd_if_needed(self, event_type: str, event_data: Optional[Dict[str, Any]] = None) -> None:
        """勿扰时段内轻量缓存非主日志库事件计数。"""
        et = str(event_type or "").strip()
        if not self._is_external_dnd_event(et, event_data):
            return
        self._buffer_dnd_counts({et: 1}, event_data or {}, et)

    def _dnd_event_in_monitor_set(self, event_type: str) -> bool:
        monitor_set = set(getattr(self.config, "monitor_events", []) or [])
        return not monitor_set or event_type in monitor_set

    def _buffer_dnd_poll_batch_summary(self, event_data: Dict[str, Any], event_type: str = "POLL_BATCH_SUMMARY") -> None:
        """轮询批量汇总在勿扰内被拦截时，仅把外部来源事件计入轻量缓冲。"""
        counts: Dict[str, int] = defaultdict(int)
        grouped_raw = event_data.get("grouped_events")
        if isinstance(grouped_raw, dict):
            for et, rows in grouped_raw.items():
                et_s = str(et or "").strip()
                if not et_s or et_s == "POLL_BATCH_SUMMARY" or not isinstance(rows, list):
                    continue
                for row in rows:
                    row_data = row.get("event_data") if isinstance(row, dict) else {}
                    if self._is_external_dnd_event(et_s, row_data if isinstance(row_data, dict) else None):
                        counts[et_s] += 1
        if isinstance(grouped_raw, dict):
            self._buffer_dnd_counts(dict(counts), event_data, event_type)
            # 有明细时只按来源分类；全为主日志时不能再用 by_type 兜底重复计数。
            return

        by_type_raw = event_data.get("by_type")
        if not isinstance(by_type_raw, dict):
            return
        for et, cnt in by_type_raw.items():
            et_s = str(et or "").strip()
            if not et_s or et_s == "POLL_BATCH_SUMMARY" or not self._is_external_dnd_event(et_s, None):
                continue
            try:
                n = int(cnt)
            except (TypeError, ValueError):
                continue
            if n > 0:
                counts[et_s] = n
        self._buffer_dnd_counts(dict(counts), event_data, event_type)

    def _clear_dnd_light_buffer(self, reason: str) -> None:
        with self._dnd_delivery_lock, self._dnd_light_buffer_lock:
            had_items = bool(self._dnd_light_buffer_counts)
            def clear(state):
                state["periods"] = {}
                # 计数已取消，回执也必须同时失效，让未确认的上游队列重新真实投递。
                state["receipts"] = {}
            self._update_dnd_state(clear)
            self._sync_dnd_counts(self._read_dnd_state())
        if had_items:
            self.logger.info("勿扰轻量缓冲已清空（原因：%s）", reason)

    def flush_dnd_buffer_if_needed(self) -> None:
        """结束后的批次先落盘，再发送；失败保留原批次，每 60 秒最多重试一次。"""
        if not getattr(self.config, "dnd_enabled", False) or self._in_dnd_window():
            return
        with self._dnd_delivery_lock:
            self._flush_dnd_once()

    def _flush_dnd_once(self) -> None:
        state = self._read_dnd_state()
        cursor = max(self._last_dnd_summary_end, str(state.get("cursor") or ""))
        start_dt, end_dt = self._calc_latest_dnd_period()
        if start_dt is not None and end_dt is not None and end_dt.isoformat() > cursor:
            latest_start, latest_end = start_dt.isoformat(), end_dt.isoformat()
            def ensure_period(saved):
                saved.setdefault("periods", {}).setdefault(latest_end, {
                    "start": latest_start, "end": latest_end, "counts": {}, "seen": {},
                })
            self._update_dnd_state(ensure_period)
        state = self._read_dnd_state()
        now = time.time()
        due = sorted(key for key in state.get("periods", {}) if datetime.fromisoformat(key).timestamp() <= now)
        if not due:
            return
        end_key = due[0]
        period = state["periods"][end_key]
        job = period.get("job")
        if not job:
            start_dt, end_dt = datetime.fromisoformat(period["start"]), datetime.fromisoformat(period["end"])
            by_type = self._query_dnd_events_summary(start_dt, end_dt) if end_key > cursor else {}

            def prepare(saved):
                current = saved["periods"][end_key]
                external = {et: n for et, n in current["counts"].items() if self._dnd_event_in_monitor_set(et)}
                combined = dict(by_type)
                for et, n in external.items():
                    combined[et] = int(combined.get(et, 0)) + n
                current["counts"] = {}
                if not combined:
                    del saved["periods"][end_key]
                    saved["cursor"] = max(str(saved.get("cursor") or ""), end_key)
                    return None
                current["job"] = {
                    "message": self._build_dnd_summary_from_db(start_dt, end_dt, combined),
                    "external_counts": external, "by_type": combined,
                }
                return copy.deepcopy(current["job"])

            job = self._update_dnd_state(prepare)
            self._sync_dnd_counts(self._read_dnd_state())
        if not job:
            self._last_dnd_summary_end = max(cursor, end_key)
            return
        if "last_attempt" in job and 0 <= now - job["last_attempt"] < RETRY_SECONDS:
            return
        def attempted(saved):
            saved["periods"][end_key]["job"]["last_attempt"] = now
        self._update_dnd_state(attempted)
        summary = job["message"]
        try:
            out = self.multi_platform_notifier.send_system_notification(
                "DND_SUMMARY",
                summary,
                {"hostname": "", "version": ""},
            )
        except Exception as e:
            self.logger.warning("勿扰汇总推送失败: %s", e)
            self._record_system_notification_failure(
                "DND_SUMMARY",
                summary,
                {"hostname": "", "version": ""},
                [],
                failure_summary=f"发送异常: {e}",
            )
            return

        success = out.get("success", False) if isinstance(out, dict) else bool(out)
        sc = out.get("success_count", 0) if isinstance(out, dict) else 0
        fc = out.get("fail_count", 0) if isinstance(out, dict) else 0
        channel_results = out.get("channel_results") if isinstance(out, dict) else []
        skipped = out.get("skipped") if isinstance(out, dict) else None
        if not success and skipped != "duplicate":
            self._record_system_notification_failure(
                "DND_SUMMARY",
                summary,
                {"hostname": "", "version": ""},
                channel_results if isinstance(channel_results, list) else [],
            )
            return

        def complete(saved):
            current = saved["periods"][end_key]
            current.pop("job", None)
            if not current["counts"]:
                del saved["periods"][end_key]
            saved["cursor"] = max(str(saved.get("cursor") or ""), end_key)
        # 发送期间新到的计数仍留在独立 counts 中，确认本批次不会清除它们。
        self._update_dnd_state(complete)
        self._sync_dnd_counts(self._read_dnd_state())
        self._save_last_dnd_summary_end(end_key)

        # 勿扰汇总不参与推送汇总统计，仅事件推送（send_notification）统计
        # 额外发送一条状态消息：该消息失败不影响汇总游标
        result_msg = f"本次汇总推送：成功 {sc} 个渠道，失败 {fc} 个渠道"
        try:
            status_out = self.multi_platform_notifier.send_system_notification(
                "DND_SUMMARY",
                result_msg,
                {"hostname": "", "version": ""},
            )
            status_success = status_out.get("success", False) if isinstance(status_out, dict) else bool(status_out)
            status_skipped = status_out.get("skipped") if isinstance(status_out, dict) else None
            status_channel_results = status_out.get("channel_results") if isinstance(status_out, dict) else []
            if not status_success and status_skipped != "duplicate":
                self._record_system_notification_failure(
                    "DND_SUMMARY",
                    result_msg,
                    {"hostname": "", "version": ""},
                    status_channel_results if isinstance(status_channel_results, list) else [],
                )
        except Exception as e:
            self.logger.warning("勿扰汇总状态消息发送失败: %s", e)
            self._record_system_notification_failure(
                "DND_SUMMARY",
                result_msg,
                {"hostname": "", "version": ""},
                [],
                failure_summary=f"发送异常: {e}",
            )

    def _record_system_notification_failure(
        self,
        event_type: str,
        message: str,
        additional_info: Optional[Dict[str, Any]] = None,
        channel_results: Optional[List[Dict[str, Any]]] = None,
        *,
        failure_summary: str = "",
    ) -> None:
        """系统通知失败时写入项目推送历史；仅记录，不触发重试。"""
        try:
            from utils.push_history import add_record as add_push_history
            channel_results_list = channel_results if isinstance(channel_results, list) else []
            summary = ((message or "").replace("\n", " ")).strip()[:500] or event_type
            detail_sys: Dict[str, Any] = {
                "kind": "system_notification",
                "event_type": event_type,
                "channel_results": _truncate_channel_results_for_storage(channel_results_list),
            }
            if additional_info:
                detail_sys["additional_info"] = {
                    k: additional_info.get(k)
                    for k in ("hostname", "version")
                    if additional_info.get(k) is not None
                }
            fs = (failure_summary or "").strip() or _failure_summary_from_channel_results(channel_results_list)
            if fs:
                detail_sys["failure_summary"] = fs
            else:
                detail_sys["failure_summary"] = "未配置任何推送渠道或全部渠道发送失败"
            add_push_history(
                success=False,
                event_type=event_type,
                summary=summary,
                detail=detail_sys,
            )
        except Exception:
            pass

    def send_notification(self, 
                         event_type: str,
                         event_data: Dict[str, Any],
                         raw_log: str,
                         timestamp: str) -> NotificationResult:
        """
        发送通知
        
        Args:
            event_type: 事件类型
            event_data: 事件数据
            raw_log: 原始日志
            timestamp: 时间戳
            
        Returns:
            通知发送结果
        """
        # 启动静默期：窗口内只记录不推送（安全类事件按白名单放行），窗口结束后由
        # flush_startup_quiet_if_needed 补一条汇总。
        window = getattr(self, "_startup_quiet", None)
        if window is not None and window.should_suppress(
            event_type, count=self._startup_quiet_event_count(event_type, event_data)
        ):
            return NotificationResult(
                success=True,
                method="startup_quiet_skipped",
                details={"event_type": event_type, "startup_quiet": True},
            )
        fingerprint = self._dnd_fingerprint(event_type, event_data)
        if fingerprint and getattr(self.config, "dnd_enabled", False):
            accepted_at = self._read_dnd_state().get("receipts", {}).get(fingerprint)
            if accepted_at is not None and 0 <= time.time() - accepted_at < 7 * 86400:
                return NotificationResult(True, "dnd_already_buffered", {"event_type": event_type})
        if self._in_dnd_window() and event_type != "NAS_PATROL_REPORT":
            # 勿扰时段内：logger_data.db3 事件靠 DB 汇总；外部库走轻量缓冲；批量汇总需展开 by_type。
            if str(event_type) in ("POLL_BATCH_SUMMARY", "MEDIA_LIBRARY_SUMMARY", "MUSIC_LIBRARY_SUMMARY"):
                self._buffer_dnd_poll_batch_summary(event_data, event_type)
            else:
                self._buffer_event_for_dnd_if_needed(str(event_type), event_data)
            return NotificationResult(
                success=True,
                method="dnd_skipped",
                details={"event_type": event_type, "dnd_skipped": True},
            )
        # 通过多平台通知器发送
        success, channel_results = self.multi_platform_notifier.send_notification(
            event_type, event_data, raw_log, timestamp
        )
        skipped = _channel_results_skipped(channel_results)
        if skipped == "duplicate":
            return NotificationResult(
                success=True,
                method="duplicate_skipped",
                details={"event_type": event_type, "skipped": skipped},
            )
        try:
            from utils.push_stats import record as record_push
            record_push(success)
        except Exception:
            pass
        try:
            from utils.push_history import add_record as add_push_history
            # 摘要改为“实际推送文案预览”（去掉表情/emoji）
            summary = self.multi_platform_notifier.build_history_summary(
                event_type=event_type,
                event_data=event_data,
                raw_log=raw_log,
                timestamp=timestamp,
            ) or _event_summary(event_type, event_data)
            detail = {
                "event_type": event_type,
                "timestamp": timestamp,
                "event_data": event_data,
                "channel_results": _truncate_channel_results_for_storage(channel_results),
            }
            if not success:
                fs = _failure_summary_from_channel_results(channel_results)
                if fs:
                    detail["failure_summary"] = fs
                elif not channel_results:
                    detail["failure_summary"] = "未配置推送渠道"
            if event_type == "POLL_BATCH_SUMMARY":
                by_type = event_data.get("by_type") if isinstance(event_data.get("by_type"), dict) else {}
                render_meta = event_data.get("batch_render_meta") if isinstance(event_data.get("batch_render_meta"), dict) else {}
                grouped = event_data.get("grouped_events") if isinstance(event_data.get("grouped_events"), dict) else {}
                grouped_preview = {}
                for et, rows in grouped.items():
                    if not isinstance(rows, list):
                        continue
                    preview_rows = []
                    for r in rows[:3]:
                        if not isinstance(r, dict):
                            continue
                        preview_rows.append({
                            "timestamp": r.get("timestamp"),
                            "event_data": r.get("event_data") if isinstance(r.get("event_data"), dict) else {},
                        })
                    grouped_preview[str(et)] = preview_rows
                detail.update({
                    "batch_total": int(event_data.get("count") or 0),
                    "batch_type_count": len(by_type),
                    "batch_render_meta": render_meta,
                    "grouped_events_preview": grouped_preview,
                })
                # 汇总事件不在 push_history 中保存全量 grouped_events，避免 detail 过大
                detail["event_data"] = {
                    "count": int(event_data.get("count") or 0),
                    "by_type": by_type,
                    "items": event_data.get("items") if isinstance(event_data.get("items"), list) else [],
                }
            add_push_history(success=success, event_type=event_type, summary=summary, detail=detail)
        except Exception:
            pass
        # 确定实际使用的方法（检查哪些平台真正发送了）
        active_platforms = []
        if self.config.wechat_webhook_url:
            active_platforms.append('wechat')
        if self.config.dingtalk_webhook_url:
            active_platforms.append('dingtalk')
        if self.config.feishu_webhook_url:
            active_platforms.append('feishu')
        if self.config.bark_url:
            active_platforms.append('bark')
        if self.config.pushplus_params:
            active_platforms.append('pushplus')
        if getattr(self.config, "magic_push_params", ""):
            active_platforms.append('magic_push')
        if getattr(self.config, "smtp_params", ""):
            active_platforms.append('smtp')
        if getattr(self.config, "wecom_app_params", ""):
            active_platforms.append('wecom_app')
        if getattr(self.config, "webhook_params", ""):
            active_platforms.append('webhook')
        if getattr(self.config, "meow_params", ""):
            active_platforms.append('meow')
        
        if len(active_platforms) == 0:
            method = 'none'
        elif len(active_platforms) == 1:
            method = active_platforms[0]
        else:
            method = 'multiple'
        
        return NotificationResult(
            success=success,
            method=method,
            details={
                'platforms': active_platforms,
                'event_type': event_type
            }
        )
    
    def send_system_notification(self, 
                                event_type: str, 
                                message: str, 
                                additional_info: Dict[str, Any] = None) -> NotificationResult:
        """
        发送系统事件通知
        
        Args:
            event_type: 事件类型
            message: 消息内容
            additional_info: 额外信息
            
        Returns:
            通知发送结果
        """
        if self._in_dnd_window():
            return NotificationResult(
                success=True,
                method="dnd_skipped",
                details={"event_type": event_type, "message": message[:50]},
            )
        # 通过多平台通知器发送系统通知（返回 dict: success, success_count, fail_count）
        out = self.multi_platform_notifier.send_system_notification(
            event_type, message, additional_info
        )
        success = out.get("success", False) if isinstance(out, dict) else bool(out)
        channel_results = out.get("channel_results") if isinstance(out, dict) else []
        skipped = out.get("skipped") if isinstance(out, dict) else None
        # 系统通知失败时写入 push_history（与事件推送同一库），便于 Web「推送记录」查看原因；不去重跳过入库以免刷屏
        if not success and skipped != "duplicate":
            self._record_system_notification_failure(
                event_type,
                message,
                additional_info,
                channel_results if isinstance(channel_results, list) else [],
            )
        # 系统通知（APP_START/APP_STOP/勿扰汇总等）不参与推送汇总统计，仅事件推送（send_notification）统计

        # 确定实际使用的方法（检查哪些平台真正发送了）
        active_platforms = []
        if self.config.wechat_webhook_url:
            active_platforms.append('wechat')
        if self.config.dingtalk_webhook_url:
            active_platforms.append('dingtalk')
        if self.config.feishu_webhook_url:
            active_platforms.append('feishu')
        if self.config.bark_url:
            active_platforms.append('bark')
        if self.config.pushplus_params:
            active_platforms.append('pushplus')
        if getattr(self.config, "magic_push_params", ""):
            active_platforms.append('magic_push')
        if getattr(self.config, "smtp_params", ""):
            active_platforms.append('smtp')
        if getattr(self.config, "wecom_app_params", ""):
            active_platforms.append('wecom_app')
        if getattr(self.config, "webhook_params", ""):
            active_platforms.append('webhook')
        if getattr(self.config, "meow_params", ""):
            active_platforms.append('meow')
        
        if len(active_platforms) == 0:
            method = 'none'
        elif len(active_platforms) == 1:
            method = active_platforms[0]
        else:
            method = 'multiple'
        
        return NotificationResult(
            success=success,
            method=method,
            details={
                'platforms': active_platforms,
                'event_type': event_type,
                'message': message
            }
        )
    
    def send_patrol_card_image(self, payload: Dict[str, Any], timestamp: str = "") -> bool:
        """把巡检结果画成图片推送（企微机器人 / 企微应用 / SMTP）。成功时调用方应跳过文字；失败返回 False 以便回退。"""
        if not getattr(self.config, "card_image_enabled", False):
            return False
        mp = self.multi_platform_notifier
        if mp is None or not mp.has_image_channels():
            return False
        # 启动静默期内不发图，交给文字路径做 should_suppress 计数，避免漏折又刷图
        window = getattr(self, "_startup_quiet", None)
        if window is not None and getattr(window, "enabled", False) and window.in_window():
            self.logger.debug("启动静默期内跳过巡检配图，回退文字路径")
            return False
        try:
            from utils import card_renderer
            from utils.app_info import get_app_version

            version = get_app_version()
            # 配图风格跟主页顶部那个浅色/深色切换保持一致（值存在 ui_preferences.json）
            try:
                from web.ui_preferences import current_theme

                theme = current_theme()
            except Exception:
                theme = "light"
            png = card_renderer.render_patrol_card_full(
                payload, collected_at=timestamp or "", version=version, theme=theme
            )
            if not png:
                self.logger.debug("巡检卡片渲染不可用，跳过配图")
                return False
            ok, channel_results = mp.send_patrol_images(png)
            if ok:
                self.logger.info("巡检卡片已发送（%s 字节）", len(png))
                self._record_patrol_card_delivery(payload, timestamp, channel_results)
            else:
                self.logger.warning("巡检卡片发送失败，将回退文字推送")
            return bool(ok)
        except Exception as e:
            self.logger.warning("巡检卡片发送异常: %s", e)
            return False

    def _record_patrol_card_delivery(
        self,
        payload: Dict[str, Any],
        timestamp: str,
        channel_detail: Any,
    ) -> None:
        """配图成功也要进推送统计与历史（纯图路径不走 send_notification）。"""
        try:
            from utils.push_stats import record as record_push

            record_push(True)
        except Exception:
            pass
        try:
            from utils.push_history import add_record as add_push_history

            if isinstance(channel_detail, list):
                channel_results = [c for c in channel_detail if isinstance(c, dict)]
            elif isinstance(channel_detail, dict):
                channel_results = [channel_detail]
            else:
                channel_results = []
            ok_names = [
                str(c.get("channel") or "").strip()
                for c in channel_results
                if c.get("success") and str(c.get("channel") or "").strip()
            ]
            channel_label = "、".join(ok_names) if ok_names else "配图渠道"
            host = str((payload or {}).get("hostname") or "").strip()
            parts = [p for p in ((timestamp or "").strip(), f"巡检配图已推送（{channel_label}）", host) if p]
            summary = " ｜ ".join(parts)[:500]
            event_data = {}
            if isinstance(payload, dict):
                for key in (
                    "hostname",
                    "lan_ip",
                    "wan_ip",
                    "cpu_percent",
                    "mem_percent",
                    "fnos_version",
                ):
                    if payload.get(key) not in (None, ""):
                        event_data[key] = payload.get(key)
            detail = {
                "event_type": "NAS_PATROL_REPORT",
                "timestamp": timestamp,
                "kind": "patrol_card_image",
                "event_data": event_data,
                "channel_results": _truncate_channel_results_for_storage(channel_results),
            }
            add_push_history(
                success=True,
                event_type="NAS_PATROL_REPORT",
                summary=summary,
                detail=detail,
            )
        except Exception:
            pass

    def cleanup_cache(self):
        """清理缓存"""
        if self.multi_platform_notifier:
            self.multi_platform_notifier.cleanup_cache()
    
    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        stats = {
            'has_multi_platform_notifier': self.multi_platform_notifier is not None
        }
        
        if self.multi_platform_notifier:
            stats['multi_platform_notifier'] = self.multi_platform_notifier.get_stats()
        
        return stats

    def get_delivery_health(self) -> Dict[str, Any]:
        """获取通知发送健康状态"""
        if self.multi_platform_notifier:
            return self.multi_platform_notifier.get_delivery_health()
        return {
            'last_attempt_time': None,
            'last_success_time': None,
            'consecutive_failures': 0,
            'first_failure_time': None,
            'total_failures_since_success': 0,
            'active_platforms': {
                'wechat': False,
                'dingtalk': False,
                'feishu': False,
                'bark': False,
                'pushplus': False,
                'magic_push': False,
                'smtp': False,
                'wecom_app': False,
                'webhook': False,
                'meow': False,
            }
        }
    
    def close(self):
        """关闭通知器"""
        if self.multi_platform_notifier:
            self.multi_platform_notifier.close()
        
        self.logger.debug("统一通知器已关闭")
