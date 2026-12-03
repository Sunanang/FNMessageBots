"""把巡检数据画成一张 PNG 卡片（企业微信图片消息用）。

设计约束（来自真机验证）：
- 聊天窗口里图片只有约 360px 宽，所以按 1080 画、字号 ≥34px，缩下去才认得出；
- 只用圆角矩形 + 纯色 + 文字，不用阴影/渐变/半透明 —— Pillow 画这些又丑又大；
- 中文字体随包分发（Noto Sans SC 子集，OFL 许可），系统没有字体也不会变豆腐块；
- 任何一步失败都返回 None，让调用方退回纯文字推送，绝不让配图把通知搞丢。

只做「每天一条的巡检面板」：逐事件配图（容器崩溃/登录/资源告警等）会刷屏，
单事件用文字已经够用，图片的价值在汇总与对比。
"""

from __future__ import annotations

import io
import os
import re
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

INK = "#14171c"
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
    """字体位置：环境变量 > 代码目录 assets/fonts。"""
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
    face = ImageFont.truetype(str(path), size)
    _FONT_CACHE[size] = face
    return face


def available() -> bool:
    """能否出图（Pillow + 字体都在）。"""
    if not _PIL_AVAILABLE:
        return False
    try:
        _font(20)
    except Exception:
        return False
    return True


def _text_w(draw, text: str, font) -> float:
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def _level_color(pct: float) -> Tuple[str, str]:
    if pct >= 90:
        return BAD_BG, BAD_FG
    if pct >= 75:
        return WARN_BG, WARN_FG
    return OK_BG, OK_FG


CELL_PAD = 24          # 指标块内上下左右留白（与面板保持一致）
CELL_LABEL_SIZE = 24
CELL_VALUE_SIZE = 66
CELL_BAR_H = 12
GAP_LABEL_VALUE = 8    # 标签 → 数字
GAP_VALUE_BAR = 20     # 数字 → 进度条


def _text_height(draw, size: int, sample: str = "Ag0") -> int:
    box = draw.textbbox((0, 0), sample, font=_font(size))
    return box[3] - box[1]


def cell_height(draw) -> int:
    """按真实字高算指标块高度：上留白 + 标签 + 间隔 + 数字 + 间隔 + 条 + 下留白。"""
    return (CELL_PAD * 2 + _text_height(draw, CELL_LABEL_SIZE)
            + GAP_LABEL_VALUE + _text_height(draw, CELL_VALUE_SIZE)
            + GAP_VALUE_BAR + CELL_BAR_H)


def _cell(draw, x: int, y: int, w: int, h: int, label: str, value: str, unit: str,
          pct: Optional[float]) -> None:
    draw.rounded_rectangle((x, y, x + w, y + h), radius=20, fill=CELL)
    label_h = _text_height(draw, CELL_LABEL_SIZE)
    value_h = _text_height(draw, CELL_VALUE_SIZE)
    draw.text((x + CELL_PAD, y + CELL_PAD), label, font=_font(CELL_LABEL_SIZE), fill=INK3)
    vf = _font(CELL_VALUE_SIZE)
    value = str(value)
    value_y = y + CELL_PAD + label_h + GAP_LABEL_VALUE
    draw.text((x + CELL_PAD, value_y), value, font=vf, fill=INK)
    if unit:
        vx = x + CELL_PAD + _text_w(draw, value, vf) + 8
        draw.text((vx, value_y + value_h - _text_height(draw, 28) - 6),
                  unit, font=_font(28), fill=INK3)
    if pct is None:      # 拿不到总量/百分比时宁可不画条，也不编数据
        return
    bar_y = y + h - CELL_PAD - CELL_BAR_H
    draw.rounded_rectangle((x + 26, bar_y, x + w - 26, bar_y + 12), radius=6, fill=LINE)
    pct = max(0.0, min(100.0, float(pct)))
    inner = int((w - 52) * pct / 100)
    if inner > 12:
        color = BAD_FG if pct >= 90 else (WARN_FG if pct >= 75 else BRAND)
        draw.rounded_rectangle((x + 26, bar_y, x + 26 + inner, bar_y + 12), radius=6, fill=color)


def _finish(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    png = buf.getvalue()
    if len(png) > MAX_PNG_BYTES:  # 企微限制 2MB，这里主动留足余量
        buf = io.BytesIO()
        img.convert("P", palette=Image.ADAPTIVE, colors=64).save(buf, format="PNG", optimize=True)
        png = buf.getvalue()
    return png


# ---------- 主题 ----------
#
# 两套配色，同一套栅格。深色不是把浅色反过来：
# 深色用「近黑底 + 半透明感的浮层 + 一条品牌渐变条」承载画面，彩色只给进度条与状态，
# 其余用 6 级灰阶，避免满屏发光（那是最典型的 AI 味）。

LIGHT = {
    "bg": ("#ffffff", "#ffffff"),
    "strip": None,
    "panel": "#f6f7f9",
    "panel_line": None,
    "ink": "#14171c",
    "ink2": "#2a2f36",
    "ink3": "#7a818a",
    "faint": "#9aa1aa",
    "line": "#e3e6ea",
    "track": "#e3e6ea",
    "accent": "#23a696",
    "avatar": "#14171c",
    "avatar_fg": "#ffffff",
    "ok_bg": "#dcfce7", "ok_fg": "#15803d",
    "warn_bg": "#fef3c7", "warn_fg": "#b45309",
    "bad_bg": "#fee2e2", "bad_fg": "#b91c1c",
    "glow": None,
}

DARK = {
    "bg": ("#0a0c10", "#151a21"),
    "strip": ("#2dd4bf", "#0ea5a6"),
    "panel": "#161b22",
    "panel_line": "#242c36",
    "ink": "#f2f5f7",
    "ink2": "#d5dbe2",
    "ink3": "#8b95a1",
    "faint": "#5f6a76",
    "line": "#242c36",
    "track": "#232b34",
    "accent": "#2dd4bf",
    "avatar": "#1c232b",
    "avatar_fg": "#2dd4bf",
    "ok_bg": "#0f2a22", "ok_fg": "#34d399",
    "warn_bg": "#2c2110", "warn_fg": "#f0b429",
    "bad_bg": "#2c1416", "bad_fg": "#f87171",
    "glow": (45, 212, 191),
}

THEMES = {"light": LIGHT, "dark": DARK}


def palette(theme: str = "light") -> Dict[str, Any]:
    return THEMES.get((theme or "light").lower(), LIGHT)


def _bg_image(w: int, h: int, pal: Dict[str, Any]):
    """深色底做垂直渐变（近黑→略亮），浅色底是纯白。"""
    if pal["bg"][0] == pal["bg"][1]:
        return Image.new("RGB", (w, h), pal["bg"][0])
    top = tuple(int(pal["bg"][0][i:i + 2], 16) for i in (1, 3, 5))
    bottom = tuple(int(pal["bg"][1][i:i + 2], 16) for i in (1, 3, 5))
    img = Image.new("RGB", (w, h), top)
    draw = ImageDraw.Draw(img)
    for row in range(h):
        t = row / max(1, h - 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        draw.line((0, row, w, row), fill=color)
    return img


def _accent_glow(size, boxes, pal) -> Optional[Any]:
    """把所有强调色元素画到一层再模糊，作为底光——只给进度条与顶部条用。"""
    if not pal.get("glow"):
        return None
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    layer_draw = ImageDraw.Draw(layer)
    for box, radius in boxes:
        layer_draw.rounded_rectangle(box, radius=radius, fill=pal["glow"] + (110,))
    from PIL import ImageFilter

    return layer.filter(ImageFilter.GaussianBlur(14))


# ---------- 栅格（两套主题共用） ----------

PAD = 46          # 卡片左右外边距
GAP = 24          # 两列之间
ROW_GAP = 16      # 同一分区内的行间距
SEC_GAP = 40      # 分区之间的间距
PANEL_PAD = 24    # 面板内左右留白
PANEL_H = 104     # 面板高：上下各 16 + 标签行 30 + 间隔 6 + 数值行 36
CHIP_H = 94       # 磁盘芯片高

CELL_PAD = 24
CELL_LABEL_SIZE = 24
CELL_VALUE_SIZE = 66
CELL_BAR_H = 12
GAP_LABEL_VALUE = 8
GAP_VALUE_BAR = 20

_UPS_STATUS_CN = {
    "OL": "市电供电", "OB": "电池供电", "OB LB": "电池供电（低电量）",
    "LB": "电池低电量", "CHRG": "充电中", "DISCHRG": "放电中", "ALARM": "告警",
}


def _text_height(draw, size: int, sample: str = "Ag0") -> int:
    box = draw.textbbox((0, 0), sample, font=_font(size))
    return box[3] - box[1]


def _fmt_capacity(gb: float) -> str:
    """1024 以上按 TB 显示，保留一位小数。"""
    try:
        value = float(gb)
    except (TypeError, ValueError):
        return "—"
    if value >= 1024:
        return f"{value / 1024:.1f} TB"
    return f"{value:.0f} GB"


def _level(pal, pct: float):
    if pct >= 90:
        return pal["bad_bg"], pal["bad_fg"]
    if pct >= 75:
        return pal["warn_bg"], pal["warn_fg"]
    return pal["ok_bg"], pal["ok_fg"]


def _bar_color(pal, pct: float):
    if pct >= 90:
        return pal["bad_fg"]
    if pct >= 75:
        return pal["warn_fg"]
    return pal["accent"]


def _cell(draw, pal, x, y, w, h, label, value, unit, pct) -> None:
    draw.rounded_rectangle((x, y, x + w, y + h), radius=20, fill=pal["panel"],
                           outline=pal["panel_line"], width=2 if pal["panel_line"] else 0)
    label_h = _text_height(draw, CELL_LABEL_SIZE)
    value_h = _text_height(draw, CELL_VALUE_SIZE)
    draw.text((x + CELL_PAD, y + CELL_PAD), label, font=_font(CELL_LABEL_SIZE), fill=pal["ink3"])
    vf = _font(CELL_VALUE_SIZE)
    value = str(value)
    value_y = y + CELL_PAD + label_h + GAP_LABEL_VALUE
    draw.text((x + CELL_PAD, value_y), value, font=vf, fill=pal["ink"])
    if unit:
        vx = x + CELL_PAD + _text_w(draw, value, vf) + 8
        draw.text((vx, value_y + value_h - _text_height(draw, 28) - 6),
                  unit, font=_font(28), fill=pal["ink3"])
    if pct is None:
        return
    bar_y = y + h - CELL_PAD - CELL_BAR_H
    draw.rounded_rectangle((x + CELL_PAD, bar_y, x + w - CELL_PAD, bar_y + CELL_BAR_H),
                           radius=6, fill=pal["track"])
    pct = max(0.0, min(100.0, float(pct)))
    inner = int((w - CELL_PAD * 2) * pct / 100)
    if inner > 12:
        draw.rounded_rectangle((x + CELL_PAD, bar_y, x + CELL_PAD + inner, bar_y + CELL_BAR_H),
                               radius=6, fill=_bar_color(pal, pct))


def _panel(draw, pal, x, y, w, h, label: str, value: str, accent: str) -> None:
    draw.rounded_rectangle((x, y, x + w, y + h), radius=16, fill=pal["panel"],
                           outline=pal["panel_line"], width=2 if pal["panel_line"] else 0)
    draw.text((x + PANEL_PAD, y + 16), label, font=_font(22), fill=pal["ink3"])
    text = value if len(value) <= 17 else value[:16] + "…"
    draw.text((x + PANEL_PAD, y + 52), text, font=_font(28), fill=accent)


def _section(draw, pal, y: int, title: str, extra: str = "") -> int:
    tf = _font(23)
    draw.text((PAD, y), title, font=tf, fill=pal["ink3"])
    tw = _text_w(draw, title, tf)
    line_x0 = PAD + tw + 16
    line_x1 = CARD_W - PAD - (_text_w(draw, extra, _font(23)) + 16 if extra else 0)
    if line_x1 > line_x0:
        draw.line((line_x0, y + 16, line_x1, y + 16), fill=pal["line"], width=1)
    if extra:
        draw.text((CARD_W - PAD, y), extra, font=_font(23), fill=pal["ink3"], anchor="ra")
    return y + 44


def _chip(draw, pal, x, y, w, h, name: str, meta: str, hot: bool) -> None:
    draw.rounded_rectangle((x, y, x + w, y + h), radius=12, fill=pal["panel"],
                           outline=pal["panel_line"], width=2 if pal["panel_line"] else 0)
    draw.text((x + PANEL_PAD, y + 16), name, font=_font(26), fill=pal["ink"])
    draw.text((x + PANEL_PAD, y + 50), meta, font=_font(22),
              fill=pal["warn_fg"] if hot else pal["ink3"])


def _disk_card(draw, pal, x, y, w, h, item: Dict[str, Any]) -> None:
    """一块盘一张卡：盘名·卷名 / 容量·温度 / 卷使用率进度条 + 余量。"""
    draw.rounded_rectangle((x, y, x + w, y + h), radius=16, fill=pal["panel"],
                           outline=pal["panel_line"], width=2 if pal["panel_line"] else 0)
    name = str(item.get("name") or "盘")
    vol = item.get("vol") or None
    draw.text((x + PANEL_PAD, y + 16), name, font=_font(28), fill=pal["ink"])
    if vol:
        vol_name = str(vol.get("name") or "")
        draw.text((x + w - PANEL_PAD, y + 20), vol_name, font=_font(22), fill=pal["ink3"], anchor="ra")
    size = str(item.get("size") or "")
    temp = item.get("temp")
    if size:
        draw.text((x + PANEL_PAD, y + 56), size, font=_font(24), fill=pal["ink3"])
    if temp not in (None, "", "--"):
        hot = bool(item.get("hot"))
        draw.text((x + w - PANEL_PAD, y + 56), f"{temp}°C", font=_font(24),
               fill=pal["warn_fg"] if hot else pal["ink3"], anchor="ra")
    if not vol:
        return
    used_pct = max(0.0, min(100.0, float(vol.get("used_pct") or 0)))
    bar_y = y + h - 56
    bar_x0, bar_x1 = x + PANEL_PAD, x + w - PANEL_PAD
    draw.rounded_rectangle((bar_x0, bar_y, bar_x1, bar_y + CELL_BAR_H), radius=6, fill=pal["track"])
    inner = int((bar_x1 - bar_x0) * used_pct / 100)
    if inner > 12:
        draw.rounded_rectangle((bar_x0, bar_y, bar_x0 + inner, bar_y + CELL_BAR_H), radius=6,
                            fill=_bar_color(pal, used_pct))
    # 文案与进度条同一维度：已用百分比 · 已用容量 / 总容量（不再出现"余"字）
    total_gb = float(vol.get("total_gb") or 0)
    free_gb = float(vol.get("free_gb") or 0)
    used_gb = total_gb - free_gb if total_gb > 0 else 0.0
    if used_gb < 0:
        used_gb = 0.0
    text = (f"已用 {used_pct:.0f}% · {_fmt_capacity(used_gb)}"
            f" / 共 {_fmt_capacity(total_gb)}")
    draw.text((x + PANEL_PAD, y + h - 38), text, font=_font(21), fill=pal["ink3"])


def render_patrol_card_full(payload: Dict[str, Any], *, collected_at: str = "", version: str = "",
                            theme: str = "light") -> Optional[bytes]:
    """全量巡检卡；theme 支持 light / dark。缺的字段整块不画，绝不编数据。"""
    if not available():
        return None
    try:
        pal = palette(theme)
        p = dict(payload or {})

        def have(key: str) -> bool:
            return p.get(key) not in (None, "", "--", "—")

        volumes = [v for v in (p.get("volumes") or []) if isinstance(v, dict)][:6]

        cells: List[Tuple[str, str, str, Optional[float]]] = []
        if have("cpu_percent"):
            cells.append(("CPU", f"{float(p['cpu_percent']):.0f}", "%", float(p["cpu_percent"])))
        if have("mem_percent"):
            cells.append(("内存", f"{float(p['mem_percent']):.0f}", "%", float(p["mem_percent"])))
        if have("cpu_temp_c"):
            cells.append(("CPU 温度", f"{float(p['cpu_temp_c']):.0f}", "°C", min(100.0, float(p["cpu_temp_c"]))))
        if volumes:
            total_gb = sum(float(v.get("total_gb") or 0) for v in volumes)
            free_gb = sum(float(v.get("free_gb") or 0) for v in volumes)
            if total_gb > 0:
                used_pct = max(0.0, min(100.0, (1 - free_gb / total_gb) * 100))
                # 四块统一成"使用率"维度：数值、进度条、颜色阈值三者同义
                cells.append(("空间已用", f"{used_pct:.0f}", "%", used_pct))
        elif have("disk_free_gb"):
            free = float(p["disk_free_gb"])
            cells.append(("磁盘余量", f"{free / 1024:.1f}" if free >= 1024 else f"{free:.0f}",
                          "TB" if free >= 1024 else "GB", None))
        cells = cells[:4]

        # 面板顺序：系统版本 / 系统更新 → 局域网 / 公网 → 最近启动 / 运行时长
        pairs: List[Tuple[str, str]] = []
        if have("fnos_version"):
            pairs.append(("系统版本", str(p["fnos_version"])))
        if isinstance(p.get("has_update"), bool):
            if p.get("has_update"):
                latest = str(p.get("update_latest") or "").strip()
                pairs.append(("系统更新", f"有新版 {latest}" if latest else "有可用更新"))
            else:
                pairs.append(("系统更新", "已是最新"))
        if have("lan_ip"):
            pairs.append(("局域网 IP", str(p["lan_ip"])))
        if have("wan_ip"):
            pairs.append(("公网 IP", str(p["wan_ip"])))
        if have("startup_time"):
            pairs.append(("最近启动", str(p["startup_time"])))
        if have("uptime_text"):
            raw_up = str(p["uptime_text"])
            m = re.match(r"^(\d+)天(\d+)时(\d+)分", raw_up)
            if m:
                days, hours, mins = (int(x) for x in m.groups())
                raw_up = f"{days} 天 {hours} 小时" if days else f"{hours} 小时 {mins} 分"
            pairs.append(("运行时长", raw_up))
        pair_rows = (len(pairs) + 1) // 2

        # 盘 ↔ 卷 对应：卷里带 disk 字段（由 lsblk 解析），对应上的盘卡里画卷的使用率
        vol_by_disk: Dict[str, Dict[str, Any]] = {}
        for vol in volumes:
            key = str(vol.get("disk") or "").strip()
            if key:
                vol_by_disk[key] = vol
        attached = {id(v) for v in vol_by_disk.values()}

        disks = [d for d in (p.get("disks") or []) if isinstance(d, dict)]
        disk_items: List[Dict[str, Any]] = []
        for disk in disks[:6]:
            name = str(disk.get("name") or disk.get("dev") or disk.get("device") or "盘")
            size = ""
            for key in ("size", "capacity"):
                if disk.get(key):
                    size = str(disk[key])
                    break
            temp = disk.get("temp_c")
            hot = False
            try:
                hot = float(temp) >= 50 if temp not in (None, "", "--") else False
            except (TypeError, ValueError):
                hot = False
            disk_items.append({"name": name, "size": size, "temp": temp, "hot": hot,
                               "vol": vol_by_disk.get(name)})
        if len(disks) > 6:
            disk_items.append({"name": f"另有 {len(disks) - 6} 块", "size": "", "temp": None,
                               "hot": False, "vol": None})
        loose_vols = [v for v in volumes if id(v) not in attached]

        ups = p.get("ups") if isinstance(p.get("ups"), dict) else {}
        ups_left = ups_right = ""
        battery_pct: Optional[float] = None
        if ups.get("present"):
            raw_status = str(ups.get("status") or "").strip()
            ups_left = _UPS_STATUS_CN.get(raw_status.upper(), raw_status) or "已接入"
            tail: List[str] = []
            for key in ("battery", "battery_charge"):
                if ups.get(key):
                    tail.append(str(ups[key]))
                    try:
                        battery_pct = float(str(ups[key]).rstrip("%"))
                    except (TypeError, ValueError):
                        battery_pct = None
                    break
            for key in ("runtime", "battery_runtime"):
                if ups.get(key):
                    tail.append(f"续航 {ups[key]}")
                    break
            if ups.get("load"):
                tail.append(f"负载 {ups['load']}")
            ups_right = " · ".join(tail)

        probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        cell_h = (CELL_PAD * 2 + _text_height(probe, CELL_LABEL_SIZE) + GAP_LABEL_VALUE
                  + _text_height(probe, CELL_VALUE_SIZE) + GAP_VALUE_BAR + CELL_BAR_H)
        disk_card_h = (24 + _text_height(probe, 28) + 6 + _text_height(probe, 24)
                       + 16 + CELL_BAR_H + 8 + _text_height(probe, 21) + 22)
        vol_row_h = _text_height(probe, 28) + 10 + CELL_BAR_H + 26
        cell_rows = (len(cells) + 1) // 2 if cells else 0
        disk_rows = (len(disk_items) + 1) // 2 if disk_items else 0

        body = 0
        if cell_rows:
            body += cell_rows * cell_h + (cell_rows - 1) * GAP + 32
        if pairs:
            body += 44 + pair_rows * PANEL_H + (pair_rows - 1) * ROW_GAP + SEC_GAP
        if disk_items or loose_vols:
            body += 44
            if disk_rows:
                body += disk_rows * disk_card_h + (disk_rows - 1) * ROW_GAP
            if loose_vols:
                if disk_rows:
                    body += 12
                body += len(loose_vols) * vol_row_h
            body += SEC_GAP
        if ups_left:
            body += 44 + 88 + SEC_GAP
        header_h = 176
        h = header_h + body + 88

        img = _bg_image(CARD_W, h, pal)
        d = ImageDraw.Draw(img)

        if pal.get("strip"):
            steps = CARD_W
            c1 = tuple(int(pal["strip"][0][i:i + 2], 16) for i in (1, 3, 5))
            c2 = tuple(int(pal["strip"][1][i:i + 2], 16) for i in (1, 3, 5))
            for x in range(steps):
                t = x / max(1, steps - 1)
                d.line((x, 0, x, 5), fill=tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3)))

        hostname = str(p.get("hostname") or "NAS")
        worst = max((pct for _, _, _, pct in cells if pct is not None), default=0.0)
        badge_text = "正常" if worst < 75 else ("注意" if worst < 90 else "告急")
        b_bg, b_fg = _level(pal, worst)

        d.rounded_rectangle((PAD, 40, PAD + 72, 112), radius=18, fill=pal["avatar"])
        d.text((PAD + 36, 76), "牛", font=_font(36), fill=pal["avatar_fg"], anchor="mm")
        d.text((PAD + 92, 38), "日志推送 · 健康巡检", font=_font(23), fill=pal["ink3"])
        d.text((PAD + 92, 66), hostname, font=_font(44), fill=pal["ink"])
        bf = _font(26)
        bw = _text_w(d, badge_text, bf)
        bx1 = CARD_W - PAD
        bx0 = bx1 - bw - 44
        d.rounded_rectangle((bx0, 40, bx1, 100), radius=30, fill=b_bg)
        d.text(((bx0 + bx1) / 2, 70), badge_text, font=bf, fill=b_fg, anchor="mm")

        y = header_h
        if cells:
            cell_w = (CARD_W - PAD * 2 - GAP) // 2
            for idx, (label, value, unit, pct) in enumerate(cells):
                r, c = divmod(idx, 2)
                _cell(d, pal, PAD + c * (cell_w + GAP), y + r * (cell_h + GAP), cell_w, cell_h,
                      label, value, unit, pct)
            y += cell_rows * cell_h + (cell_rows - 1) * GAP + 32

        if pairs:
            y = _section(d, pal, y, "系统与网络")
            cell_w = (CARD_W - PAD * 2 - GAP) // 2
            full_w = CARD_W - PAD * 2
            odd = len(pairs) % 2 == 1
            for idx, (label, value) in enumerate(pairs):
                r, c = divmod(idx, 2)
                accent = pal["ink"]
                if label == "系统更新" and p.get("has_update") is True:
                    accent = pal["warn_fg"]
                solo = odd and idx == len(pairs) - 1
                _panel(d, pal, PAD + c * (cell_w + GAP), y + r * (PANEL_H + ROW_GAP),
                       full_w if solo else cell_w, PANEL_H, label, value, accent)
            y += pair_rows * PANEL_H + (pair_rows - 1) * ROW_GAP + SEC_GAP

        if disk_items or loose_vols:
            bits = []
            if disks:
                bits.append(f"{len(disks)} 块盘")
            if volumes:
                bits.append(f"{len(volumes)} 个空间")
            y = _section(d, pal, y, "存储", " · ".join(bits))
            if disk_items:
                card_w = (CARD_W - PAD * 2 - GAP) // 2
                for idx, item in enumerate(disk_items):
                    r, c = divmod(idx, 2)
                    _disk_card(d, pal, PAD + c * (card_w + GAP), y + r * (disk_card_h + ROW_GAP),
                               card_w, disk_card_h, item)
                y += disk_rows * disk_card_h + (disk_rows - 1) * ROW_GAP
            if loose_vols:
                if disk_items:
                    y += 12
                bar_w = CARD_W - PAD * 2
                for vol in loose_vols:
                    used_pct = max(0.0, min(100.0, float(vol.get("used_pct") or 0)))
                    right = (f"{used_pct:.0f}% · 余 {_fmt_capacity(vol.get('free_gb'))}"
                             f" / 共 {_fmt_capacity(vol.get('total_gb'))}")
                    d.text((PAD, y), str(vol.get("name") or "存储"), font=_font(28), fill=pal["ink"])
                    d.text((CARD_W - PAD, y + 2), right, font=_font(24), fill=pal["ink3"], anchor="ra")
                    bar_y = y + 40
                    d.rounded_rectangle((PAD, bar_y, PAD + bar_w, bar_y + CELL_BAR_H), radius=6,
                                        fill=pal["track"])
                    inner = int(bar_w * used_pct / 100)
                    if inner > 12:
                        d.rounded_rectangle((PAD, bar_y, PAD + inner, bar_y + CELL_BAR_H),
                                            radius=6, fill=_bar_color(pal, used_pct))
                    y += vol_row_h
            y += SEC_GAP

        if ups_left:
            y = _section(d, pal, y, "UPS")
            d.rounded_rectangle((PAD, y, CARD_W - PAD, y + 88), radius=16, fill=pal["panel"],
                                outline=pal["panel_line"], width=2 if pal["panel_line"] else 0)
            d.text((PAD + PANEL_PAD, y + 14), ups_left, font=_font(26), fill=pal["ink"])
            if ups_right:
                right = ups_right if len(ups_right) <= 26 else ups_right[:25] + "…"
                d.text((CARD_W - PAD - PANEL_PAD, y + 18), right,
                       font=_font(23), fill=pal["ink3"], anchor="ra")
            # 电量条按电池惯例画「剩余」，文案里已写明是「电量」；与空间类"已用"区分
            if battery_pct is not None:
                bar_y = y + 60
                d.rounded_rectangle((PAD + PANEL_PAD, bar_y, CARD_W - PAD - PANEL_PAD, bar_y + 10),
                                    radius=5, fill=pal["track"])
                inner = int((CARD_W - PAD * 2 - PANEL_PAD * 2) * max(0.0, min(100.0, battery_pct)) / 100)
                if inner > 10:
                    color = (pal["bad_fg"] if battery_pct <= 20
                             else (pal["warn_fg"] if battery_pct <= 50 else pal["accent"]))
                    d.rounded_rectangle((PAD + PANEL_PAD, bar_y, PAD + PANEL_PAD + inner, bar_y + 10),
                                        radius=5, fill=color)
            y += 88 + SEC_GAP

        d.line((PAD, y, CARD_W - PAD, y), fill=pal["line"], width=1)
        miss = p.get("missing_fields") or []
        left = collected_at
        if miss:
            left = f"{collected_at} · 未采集 {len(miss)} 项"
        d.text((PAD, y + 18), left, font=_font(22), fill=pal["faint"])
        v = str(version or "")
        if v:
            d.text((CARD_W - PAD, y + 18), f"v{v.lstrip('v')}", font=_font(22),
                   fill=pal["faint"], anchor="ra")

        if pal.get("glow") and cells:
            boxes = []
            cell_w = (CARD_W - PAD * 2 - GAP) // 2
            for idx, (_, _, _, pct) in enumerate(cells):
                if pct is None:
                    continue
                r, c = divmod(idx, 2)
                bx = PAD + c * (cell_w + GAP)
                by = header_h + r * (cell_h + GAP) + cell_h - CELL_PAD - CELL_BAR_H
                inner = int((cell_w - CELL_PAD * 2) * max(0.0, min(100.0, float(pct))) / 100)
                if inner > 12:
                    boxes.append(((bx + CELL_PAD, by, bx + CELL_PAD + inner, by + CELL_BAR_H), 6))
            if boxes:
                glow = _accent_glow(img.size, boxes, pal)
                if glow is not None:
                    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")

        return _finish(img)
    except Exception:
        return None
