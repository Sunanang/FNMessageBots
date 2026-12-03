"""外观偏好独立持久化，不触发监控热加载或覆盖推送配置。"""
import json
from pathlib import Path
from typing import Any, Dict
from web.config_store import save_raw_config


def load_preferences(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("界面偏好文件必须为 JSON 对象")
    return data


def save_theme(path: Path, theme: str) -> None:
    data = load_preferences(path)
    data["theme"] = theme
    save_raw_config(path, data)


def default_path() -> Path:
    """界面偏好文件位置（与 config.json 同目录）。"""
    try:
        from web.app_paths import CONFIG_FILE

        return CONFIG_FILE.with_name("ui_preferences.json")
    except Exception:  # 兜底：单测或非常规启动路径
        return Path("config") / "ui_preferences.json"


def current_theme(path=None) -> str:
    """取当前界面主题（页面顶部那个切换按钮保存的值）；读不到就按浅色。"""
    try:
        data = load_preferences(Path(path) if path else default_path())
        theme = str(data.get("theme") or "").strip().lower()
        return theme if theme in ("light", "dark") else "light"
    except Exception:
        return "light"
