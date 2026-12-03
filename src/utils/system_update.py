"""查询飞牛 fnOS 是否有系统更新。

做法（实测于 2026-12）：
- 官方更新清单是一个公开的 GET 接口 https://apiv2-liveupdate.fnnas.com/ ，
  **不需要登录态、不需要请求签名**；响应体是「JSON + 一段二进制签名」，
  用 raw_decode 只取前面的 JSON 即可（我们不装包，所以不校验签名）。
- 清单里 packages 数组中 packageName == "trim" 的那一项就是系统本身，
  其中 version 字段即最新系统版本；拿不到时退回从 url 文件名解析。
- 本地版本读 /usr/trim/etc/version（例如 1.2.1202）。

设计原则：只在配置里显式开启才联网；任何异常都返回 unknown 而不是猜一个结果。
"""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

MANIFEST_URL = "https://apiv2-liveupdate.fnnas.com/"
LOCAL_VERSION_FILE = "/usr/trim/etc/version"
DEFAULT_TIMEOUT = 8.0
SYSTEM_PACKAGE = "trim"

_VERSION_IN_URL = re.compile(r"_(\d+(?:\.\d+){1,3}(?:-\d+)?)_")


def read_local_version(path: str = LOCAL_VERSION_FILE) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip().splitlines()[0].strip()
    except Exception:
        return ""


def version_tuple(value: Any) -> Tuple[int, ...]:
    """把 1.2.1202 / 1.2.1102-alpha 之类切成可比较的数字元组。"""
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(p) for p in parts[:4]) or ()


def parse_manifest(text: str) -> Dict[str, Any]:
    """响应体是 JSON + 二进制签名，只解析前面的 JSON 对象。"""
    raw = (text or "").lstrip()
    if not raw.startswith("{"):
        raise ValueError("清单不是 JSON 对象")
    obj, _ = json.JSONDecoder().raw_decode(raw)
    if not isinstance(obj, dict):
        raise ValueError("清单结构异常")
    return obj


def extract_latest_version(manifest: Dict[str, Any]) -> str:
    packages = manifest.get("packages")
    if isinstance(packages, list):
        for item in packages:
            if not isinstance(item, dict):
                continue
            if str(item.get("packageName") or "").strip() != SYSTEM_PACKAGE:
                continue
            ver = str(item.get("version") or "").strip()
            if ver:
                return ver
            match = _VERSION_IN_URL.search(str(item.get("url") or ""))
            if match:
                return match.group(1)
    return ""


def _fetch(url: str, timeout: float) -> str:
    """直接连官方清单，**不继承宿主机的代理环境变量**。

    飞牛默认给 shell 配了一个 http_proxy（常见是 127.0.0.1:7897），代理没在跑时
    urllib 会直接 Connection refused——必须显式用空 ProxyHandler 绕过。
    """
    req = urllib.request.Request(url, headers={"User-Agent": "FnMessageBot"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:  # noqa: S310 (固定 https 地址)
        return resp.read().decode("utf-8", errors="replace")


def check(url: str = MANIFEST_URL, timeout: float = DEFAULT_TIMEOUT,
          current_version: Optional[str] = None) -> Dict[str, Any]:
    """返回 {status, local, latest, has_update, error}；失败时 status=unknown 且 has_update=None。"""
    local = (current_version or read_local_version()).strip()
    result: Dict[str, Any] = {"status": "unknown", "local": local, "latest": "", "has_update": None, "error": ""}
    if not local:
        result["error"] = "读不到本地系统版本"
        return result
    try:
        manifest = parse_manifest(_fetch(url, timeout))
    except Exception as exc:  # 网络不通、被墙、结构变了——一律不猜
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return result
    latest = extract_latest_version(manifest)
    result["latest"] = latest
    if not latest:
        result["error"] = "清单里没有系统包版本"
        return result
    local_t, latest_t = version_tuple(local), version_tuple(latest)
    if not local_t or not latest_t:
        result["error"] = "版本号无法比较"
        return result
    result["status"] = "ok"
    result["has_update"] = latest_t > local_t
    return result
