"""应用版本号：配图、健康检查、Web API 共用同一来源，避免再漂。"""

from __future__ import annotations

from pathlib import Path

# 发版时改这里；tests/test_user_management_events.py 会核对 pyproject / fpk/manifest
APP_VERSION = "2.11.1"


def get_app_version() -> str:
    """优先读 pyproject.toml / fpk/manifest，读不到再回落到 APP_VERSION。"""
    here = Path(__file__).resolve()
    roots = [here.parents[2], here.parents[1], Path.cwd()]
    for root in roots:
        pyproject = root / "pyproject.toml"
        if pyproject.is_file():
            for line in pyproject.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("version") and "=" in s:
                    val = s.split("=", 1)[1].strip().strip("\"'")
                    if val:
                        return val
        manifest = root / "fpk" / "manifest"
        if manifest.is_file():
            for line in manifest.read_text(encoding="utf-8").splitlines():
                if line.lower().startswith("version") and "=" in line:
                    val = line.split("=", 1)[1].strip().strip("\"'")
                    if val:
                        return val
    return APP_VERSION
