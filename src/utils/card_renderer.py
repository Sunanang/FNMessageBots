"""把巡检数据画成一张 PNG 卡片（企业微信图片消息用）。

设计约束（来自真机验证）：
- 聊天窗口里图片只有约 360px 宽，所以按 1080 画、字号 ≥34px，缩下去才认得出；
- 只用圆角矩形 + 纯色 + 文字，不用阴影/渐变/半透明 —— Pillow 画这些又丑又大；
- 中文字体随包分发（Noto Sans SC 子集，OFL 许可），系统没有字体也不会变豆腐块；
- 任何一步失败都返回 None，让调用方退回纯文字推送，绝不让配图把通知搞丢。
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # Pillow 是可选依赖：装不上就整体降级
    from PIL import Image, ImageDraw, ImageFont

    _PIL_AVAILABLE = True
except Exception:  # pragma: no cover - 只有缺依赖时才走到
    Image = ImageDraw = ImageFont = None  # type: ignore[assignment]
    _PIL_AVAILABLE = False

CARD_W = 1080
MAX_PNG_BYTES = 300 * 1024

# 配色（与站点/配置页同一套观感）
INK = "#14171c"
INK2 = "#4a5058"
INK3 = "#7a818a"
LINE = "#e3e6ea"
CELL = "#f6f7f9"
BRAND = "#23a696"
OK_BG, OK_FG = "#dcfce7", "#15803d"
WARN_BG, WARN_FG = "#fef3c7", "#b45309"
BAD_BG, BAD_FG = "#fee2e2", "#b91c1c"

_FONT_CACHE: Dict[int, Any] = {}


class CardRenderUnavailable(RuntimeError):
    """Pillow 或字体缺失，无法出图。"""


def font_path() -> Optional[Path]:
    """字体位置：环境变量 > 代码目录 assets/fonts > 常见备用路径。"""
    env = os.environ.get("FNMB_CARD_FONT")
    if env and Path(env).is_file():
        return Path(env)
    here = Path(__file__).resolve()
    for base in (here.parents[1], here.parents[2], Path.cwd()):
        candidate = base / "assets" / "fonts" / "NotoSansSC-Subset-Regular.ttf"
        if candidate.is_file():
            return candidate
    return None


def _font(size: int):
    if not _PIL_AVAILABLE:
        raise CardRenderUnavailable("未安装 Pillow")
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    path = font_path()
    if path is None:
        raise CardRenderUnavailable("找不到内置中文字体")
    f = ImageFont.truetype(str(path), size)
    _FONT_CACHE[size] = f
    return f


def available() -> bool:
    """能否出图（Pillow + 字体都在）。"""
    if not _PIL_AVAILABLE:
        return False
    try:
        _font(20)
    except Exception:
        return False
    return True


def _level_color(pct: float) -> Tuple[str, str]:
    if pct >= 90:
        return BAD_BG, BAD_FG
    if pct >= 75:
        return WARN_BG, WARN_FG
    return OK_BG, OK_FG


def _text_w(d, text: str, font) -> float:
    box = d.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def _cell(d, x: int, y: int, w: int, h: int, label: str, value: str, unit: str,
          pct: Optional[float]) -> None:
    d.rounded_rectangle((x, y, x + w, y + h), radius=18, fill=CELL)
    d.text((x + 26, y + 20), label, font=_font(26), fill=INK3)
    vf = _font(72)
    value = str(value)
    d.text((x + 26, y + 58), value, font=vf, fill=INK)
    if unit:
        vx = x + 26 + _text_w(d, value, vf) + 6
        d.text((vx, y + 58 + 34), unit, font=_font(28), fill=INK3)
    if pct is None:      # 拿不到总量/百分比时宁可不画条，也不编数据
        return
    bar_y = y + h - 32
    d.rounded_rectangle((x + 26, bar_y, x + w - 26, bar_y + 12), radius=6, fill=LINE)
    pct = max(0.0, min(100.0, float(pct)))
    inner = int((w - 52) * pct / 100)
    if inner > 12:
        color = BAD_FG if pct >= 90 else (WARN_FG if pct >= 75 else BRAND)
        d.rounded_rectangle((x + 26, bar_y, x + 26 + inner, bar_y + 12), radius=6, fill=color)


def render_patrol_card(data: Dict[str, Any]) -> Optional[bytes]:
    """画巡检卡；返回 PNG 字节，失败返回 None（调用方据此退回文字）。"""
    if not available():
        return None
    try:
        hostname = str(data.get("hostname") or "NAS")
        title = f"{hostname} 今日体检"
        cpu = data.get("cpu")
        mem = data.get("mem")
        temp = data.get("temp")
        volumes: List[Dict[str, Any]] = list(data.get("volumes") or [])
        cells: List[Tuple[str, str, str, Optional[float]]] = []
        if cpu is not None:
            cells.append(("CPU", f"{float(cpu):.0f}", "%", float(cpu)))
        if mem is not None:
            cells.append(("内存", f"{float(mem):.0f}", "%", float(mem)))
        if temp is not None:
            cells.append(("温度", f"{float(temp):.0f}", "°C", min(100.0, float(temp))))
        for vol in volumes[:2]:
            pct = vol.get("pct")
            pct = None if pct is None else float(pct)
            cells.append((str(vol.get("name") or "存储"), f"{pct:.0f}", "%", pct if pct is not None else 0.0))
        free_gb = data.get("disk_free_gb")
        if free_gb is not None:
            cells.append(("磁盘余量", f"{float(free_gb):.0f}", "GB", None))
        if not cells:
            return None
        cells = cells[:4]

        # 画布高度随内容走：头部 + 单元格行数 + 说明 + 页脚
        rows = (len(cells) + 1) // 2
        cell_h = 186
        h = 166 + rows * cell_h + 22 * (rows - 1) + 150
        img = Image.new("RGB", (CARD_W, h), "#ffffff")
        d = ImageDraw.Draw(img)

        # 头部：方形头像 + 两行标题 + 右上角状态徽章
        d.rounded_rectangle((46, 44, 122, 120), radius=18, fill=INK)
        d.text((84, 82), "牛", font=_font(38), fill="#ffffff", anchor="mm")
        d.text((140, 50), "飞牛NAS · 健康巡检", font=_font(26), fill=INK3)
        d.text((140, 82), title, font=_font(50), fill=INK)

        worst = max((pct for _, _, _, pct in cells if pct is not None), default=0.0)
        badge_text = "正常" if worst < 75 else ("注意" if worst < 90 else "告急")
        b_bg, b_fg = _level_color(worst)
        bf = _font(28)
        bw = _text_w(d, badge_text, bf)
        bx1, by1 = CARD_W - 46, 44 + 46 + 24
        bx0 = bx1 - bw - 52
        d.rounded_rectangle((bx0, 44, bx1, by1), radius=(by1 - 44) // 2, fill=b_bg)
        d.text(((bx0 + bx1) / 2, (44 + by1) / 2), badge_text, font=bf, fill=b_fg, anchor="mm")

        # 数字块
        cell_w = (CARD_W - 46 * 2 - 22) // 2
        for idx, (label, value, unit, pct) in enumerate(cells):
            r, c = divmod(idx, 2)
            x = 46 + c * (cell_w + 22)
            y = 166 + r * (cell_h + 22)
            _cell(d, x, y, cell_w, cell_h, label, value, unit, pct)

        # 说明行 + 页脚
        note_y = 166 + rows * cell_h + 22 * (rows - 1) + 26
        note = str(data.get("note") or "")
        if note:
            d.text((46, note_y), note, font=_font(30), fill="#2a2f36")
        d.line((46, note_y + 52, CARD_W - 46, note_y + 52), fill=LINE, width=1)
        foot_y = note_y + 66
        d.text((46, foot_y), str(data.get("collected_at") or ""), font=_font(24), fill="#9aa1aa")
        version = str(data.get("version") or "")
        if version:
            d.text((CARD_W - 46, foot_y), f"v{version.lstrip('v')}", font=_font(24), fill="#9aa1aa", anchor="ra")

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        png = buf.getvalue()
        if len(png) > MAX_PNG_BYTES:  # 企微限制 2MB，这里主动留足余量
            buf = io.BytesIO()
            img.convert("P", palette=Image.ADAPTIVE, colors=64).save(buf, format="PNG", optimize=True)
            png = buf.getvalue()
        return png
    except Exception:
        return None
