"""
飞牛开放 API：读取平台配置（系统版本等）。

后端调用：Unix Socket `/var/run/trim_open_gateway_apiscope.socket`
接口：`trim.system.getPlatformConfig`
认证：环境变量 `TRIM_API_TOKEN`（每次现读，不落盘）
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

DEFAULT_GATEWAY_SOCKET = "/var/run/trim_open_gateway_apiscope.socket"
PLATFORM_CONFIG_REQ = "trim.system.getPlatformConfig"
DEFAULT_APP_NAME = "FnMessageBot"


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_path: str, timeout: float = 3.0):
        super().__init__("localhost", timeout=timeout)
        self._unix_path = unix_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._unix_path)
        self.sock = sock


def _gateway_socket_path() -> str:
    return (os.getenv("TRIM_OPEN_GATEWAY_SOCKET") or DEFAULT_GATEWAY_SOCKET).strip()


def _app_name() -> str:
    return (os.getenv("TRIM_APPNAME") or DEFAULT_APP_NAME).strip() or DEFAULT_APP_NAME


def _is_trimapp_success_code(code: Any) -> bool:
    if code is None:
        return False
    try:
        return int(float(str(code).strip())) == 0
    except (TypeError, ValueError):
        return False


def call_trimapp(
    req: str,
    data: Optional[Dict[str, Any]] = None,
    timeout: float = 3.0,
) -> Optional[Any]:
    """
    调用开放 API 网关 ``/api/v1/trimapp``。
    成功返回响应中的 ``data`` 字段（类型随接口而定）；失败返回 None。
    """
    req = (req or "").strip()
    if not req:
        return None

    token = (os.getenv("TRIM_API_TOKEN") or "").strip()
    if not token:
        return None

    sock_path = _gateway_socket_path()
    if not sock_path or not os.path.exists(sock_path):
        return None

    body = {
        "reqId": str(uuid.uuid4()),
        "req": req,
        "appName": _app_name(),
        "data": data if isinstance(data, dict) else {},
    }
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "Content-Length": str(len(payload)),
    }

    conn: Optional[_UnixHTTPConnection] = None
    try:
        conn = _UnixHTTPConnection(sock_path, timeout=timeout)
        conn.request("POST", "/api/v1/trimapp", body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status != 200:
            logger.debug(
                "trimapp %s HTTP %s: %s",
                req,
                resp.status,
                (raw or "")[:200],
            )
            return None
        obj = json.loads(raw) if raw else {}
        if not isinstance(obj, dict):
            return None
        # 数字 0 / "0" / 0.0 均视为成功，不能用 `or -1` 把 0 当成失败。
        if not _is_trimapp_success_code(obj.get("code")):
            logger.debug(
                "trimapp %s business code=%s msg=%s",
                req,
                obj.get("code"),
                obj.get("msg"),
            )
            return None
        return obj.get("data")
    except Exception as e:
        logger.debug("trimapp %s failed: %s", req, e)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def fetch_platform_config(timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    """
    调用 trim.system.getPlatformConfig。
    成功返回 data 字典（含 systemVersion / systemLanguage）；失败返回 None。
    """
    data = call_trimapp(PLATFORM_CONFIG_REQ, data={}, timeout=timeout)
    return data if isinstance(data, dict) else None


def format_fnos_version_display(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("fnos"):
        return raw[:160]
    return f"FnOS {raw}"[:160]


def resolve_fnos_version_via_api() -> str:
    """
    优先开放 API；其次 TRIM_SYS_VERSION 环境变量。
    拿不到返回空字符串（由调用方决定是否走旧回退）。
    """
    data = fetch_platform_config()
    if data:
        ver = str(data.get("systemVersion") or "").strip()
        if ver:
            return format_fnos_version_display(ver)

    env_ver = (os.getenv("TRIM_SYS_VERSION") or "").strip()
    if env_ver:
        return format_fnos_version_display(env_ver)

    return ""


# ---------------------------------------------------------------------------
# 磁盘健康（走平台开放 API，无需 root、不需要能读 /dev/sdX）
# 对应 CLI：trim-cli storage health <disk>
# ---------------------------------------------------------------------------

DISK_HEALTH_REQ = "stor.diskHealth"


def normalize_disk_name(name: Any) -> str:
    """统一盘名键：去空白、小写、去掉 /dev/ 前缀，避免 API 与巡检对不上。"""
    s = str(name or "").strip().lower()
    if s.startswith("/dev/"):
        s = s[5:]
    return s


def fetch_disk_health(disks: Optional[list] = None, timeout: float = 3.0) -> Dict[str, Dict[str, Any]]:
    """读取平台侧的磁盘健康与温度。

    返回 {盘名小写: {"passed": bool|None, "temp_c": int|None}}；
    拿不到就返回空字典，调用方保持原样，绝不猜。
    """
    result: Dict[str, Dict[str, Any]] = {}

    def _ingest(data: Any) -> int:
        if not data:
            return 0
        rows = data.get("diskHealth") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return 0
        got = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            dev = normalize_disk_name(row.get("disk") or row.get("name") or "")
            if not dev:
                continue
            smart = row.get("smartStatus")
            passed = smart.get("passed") if isinstance(smart, dict) else None
            temp = row.get("temperature")
            result[dev] = {
                "passed": passed if isinstance(passed, bool) else None,
                "temp_c": temp if isinstance(temp, (int, float)) else None,
            }
            got += 1
        return got

    # 官方协议：stor.diskHealth 要 disks 字符串数组（可带 wakeup）；旧版曾用 disk/name，保留兜底
    wanted = set()
    for dev in (disks or []):
        name = normalize_disk_name(dev)
        if not name:
            continue
        wanted.add(name)
        for payload in (
            {"disks": [name], "wakeup": True},
            {"disks": [name]},
            {"disk": name},
            {"name": name},
        ):
            if _ingest(call_trimapp(DISK_HEALTH_REQ, payload, timeout=timeout)):
                break
    # 全空，或只回填了部分盘：再按列表 bulk 查一次，补上漏掉的
    if wanted and (not result or wanted - set(result.keys())):
        bulk = {"disks": sorted(wanted), "wakeup": True}
        if not _ingest(call_trimapp(DISK_HEALTH_REQ, bulk, timeout=timeout)):
            _ingest(call_trimapp(DISK_HEALTH_REQ, {"disks": sorted(wanted)}, timeout=timeout))
    elif not wanted:
        _ingest(call_trimapp(DISK_HEALTH_REQ, {"wakeup": True}, timeout=timeout))
    return result
