"""把巡检数据画成一张 PNG 卡片（企微机器人/应用、SMTP 邮件配图用）。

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
    "icon_line": "#d9dee5",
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
    "icon_line": "#39424e",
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


_ICON_CACHE: Dict[int, Any] = {}


def app_icon(size: int):
    """加载应用图标（日志推送的图标），返回 (图像, 圆角遮罩)；找不到返回 None。

    图标本身是「白底圆角 + 深蓝线条 + 铃铛」，所以直接贴上去即可，
    深浅主题下都像一枚真实的应用图标。
    """
    if size in _ICON_CACHE:
        return _ICON_CACHE[size]
    path = None
    here = Path(__file__).resolve()
    for base in (here.parents[1], here.parents[2], Path.cwd()):
        for rel in ("assets/icons/app-icon.png", "assets/icons/icon-256.png"):
            candidate = base / rel
            if candidate.is_file():
                path = candidate
                break
        if path:
            break
    if path is None:
        _ICON_CACHE[size] = None
        return None
    try:
        icon = Image.open(path).convert("RGBA").resize((size, size), Image.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1),
                                               radius=max(6, size // 4), fill=255)
    except Exception:
        _ICON_CACHE[size] = None
        return None
    _ICON_CACHE[size] = (icon, mask)
    return _ICON_CACHE[size]


def _clip(draw, text, font, max_w: float) -> str:
    """按像素宽度截断并加省略号——比按字符数猜更可靠（中文与数字宽度差很多）。"""
    s = str(text)
    if max_w <= 0:
        return ""
    if _text_w(draw, s, font) <= max_w:
        return s
    while s and _text_w(draw, s + "…", font) > max_w:
        s = s[:-1]
    return (s + "…") if s else ""


def _is_missing(value) -> bool:
    """采集层常用 --/— 表示拿不到；不能当成 0。"""
    if value is None:
        return True
    if isinstance(value, str) and value.strip() in {"", "--", "—"}:
        return True
    return False


def _as_float(value, default: float = 0.0) -> float:
    """把可能是数字/字符串/None 的值转成 float；拿不到就返回默认值，绝不抛。"""
    try:
        if _is_missing(value):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _fmt_capacity(gb: float) -> str:
    """1024 以上按 TB 显示，保留一位小数。"""
    try:
        value = float(gb)
    except (TypeError, ValueError):
        return "—"
    if value >= 1024:
        return f"{value / 1024:.1f} TB"
    return f"{value:.0f} GB"


def _capacity_label(*candidates) -> str:
    """按候选顺序取第一个有效容量；哨兵 -- 跳过，避免画成 0 GB。"""
    for raw in candidates:
        if _is_missing(raw):
            continue
        try:
            return _fmt_capacity(float(raw))
        except (TypeError, ValueError):
            text = str(raw).strip()
            if text:
                return text
    return ""


def _ups_display_status(ups: Dict[str, Any]) -> str:
    """UPS 文案：优先中文 power_status，并用 status 原码补上告警等遗漏。"""
    power = str(ups.get("power_status") or "").strip()
    status = str(ups.get("status") or "").strip()
    tokens = {
        t for t in f"{power} {status}".upper().replace("/", " ").replace(",", " ").split() if t
    }
    if power:
        if tokens & {"ALARM"} and "告警" not in power:
            return f"{power}/告警"
        return power
    if status:
        mapped = _UPS_STATUS_CN.get(status.upper())
        if mapped:
            return mapped
        parts: List[str] = []
        if "OB" in tokens:
            parts.append("电池供电")
        if "OL" in tokens:
            parts.append("市电供电")
        if "LB" in tokens:
            parts.append("低电量")
        if "ALARM" in tokens:
            parts.append("告警")
        if "DISCHRG" in tokens and "电池供电" not in parts:
            parts.append("放电中")
        return "/".join(parts) if parts else status
    return "已接入"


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
    value_font = _font(28)
    text = str(value)
    max_w = w - PANEL_PAD * 2
    if _text_w(draw, text, value_font) > max_w:
        while text and _text_w(draw, text + "…", value_font) > max_w:
            text = text[:-1]
        text = text + "…" if text else ""
    draw.text((x + PANEL_PAD, y + 52), text, font=value_font, fill=accent)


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


def _health_style(pal, status) -> Tuple[str, str]:
    """盘健康状态的中文文案与配色；拿不到就如实显示 --。"""
    raw = str(status or "").strip()
    if raw in {"", "--", "—", "-", "N/A", "UNKNOWN", "None", "unknown"}:
        return "--", pal["faint"]
    if raw in {"健康", "PASSED", "OK", "GOOD"}:
        return "健康", pal["ink3"]
    if raw in {"异常", "FAILED", "BAD", "CRITICAL"}:
        return "异常", pal["bad_fg"]
    if raw in {"警告", "WARNING", "WARN"}:
        return "警告", pal["warn_fg"]
    return raw, pal["ink3"]


def _overall_status(pal, cells, disks, ups) -> Tuple[str, str, str]:
    """整体健康判定：指标使用率 + 磁盘 SMART + UPS 供电，任一异常都要抬头。

    返回 (文案, 底色, 字色)。
    """
    worst = max((pct for _, _, _, pct in cells if pct is not None), default=0.0)
    for disk in disks or []:
        text, _ = _health_style(pal, (disk or {}).get("status"))
        if text == "异常":
            worst = max(worst, 95.0)
        elif text == "警告":
            worst = max(worst, 80.0)
    if (ups or {}).get("present"):
        # 生产采集：power_status 中文 + status NUT 原码；两处都要看，避免 OL ALARM
        # 被译成「市电供电」后丢掉 ALARM
        power = str(ups.get("power_status") or "").strip()
        status = str(ups.get("status") or "").strip()
        raw = power or status
        tokens = {
            t for t in f"{power} {status}".upper().replace("/", " ").replace(",", " ").split() if t
        }
        cn = _UPS_STATUS_CN.get(raw.upper(), raw)
        if ("电池供电" in cn or "放电中" in cn or "低电量" in cn or "告警" in cn
                or tokens & {"OB", "DISCHRG", "LB", "ALARM"}):
            worst = max(worst, 85.0)
    badge = "正常" if worst < 75 else ("注意" if worst < 90 else "告急")
    bg, fg = _level(pal, worst)
    return badge, bg, fg


def _health_dot_color(pal, status):
    """状态圆点：健康用强调色（青），其余与文字同色，拿不到就是灰色。"""
    text, color = _health_style(pal, status)
    if text == "健康":
        return pal["accent"]
    return color


def _disk_card(draw, pal, x, y, w, h, item: Dict[str, Any]) -> None:
    """一块盘一张卡：盘名·卷名 / 容量·温度 / 卷使用率进度条 + 余量。"""
    draw.rounded_rectangle((x, y, x + w, y + h), radius=16, fill=pal["panel"],
                           outline=pal["panel_line"], width=2 if pal["panel_line"] else 0)
    name = str(item.get("name") or "盘")
    vol = item.get("vol") or None
    vol_name = str(vol.get("name") or "") if vol else ""
    size = str(item.get("size") or "")
    temp = item.get("temp")
    health_text, health_color = _health_style(pal, item.get("status"))

    # 行1：盘名（左）+ 状态胶囊（右）——「这块盘是谁」与「它好不好」放在一起
    name_font = _font(28)
    badge_font = _font(22)
    health_text = _clip(draw, health_text, badge_font, w // 2)
    badge_w = _text_w(draw, health_text, badge_font)
    dot_r = 5
    state_w = dot_r * 2 + 10 + badge_w
    name_text = _clip(draw, name, name_font, w - PANEL_PAD * 2 - state_w - 16)
    draw.text((x + PANEL_PAD, y + 14), name_text, font=name_font, fill=pal["ink"])

    # 圆点与状态文字都要对齐到「盘名文字的墨迹中心」，而不是笼统的行高一半
    name_ink = draw.textbbox((0, 0), name_text, font=name_font)
    row_cy = y + 14 + (name_ink[1] + name_ink[3]) / 2
    badge_ink = draw.textbbox((0, 0), health_text, font=badge_font)
    badge_y = row_cy - (badge_ink[1] + badge_ink[3]) / 2
    dot_cx = x + w - PANEL_PAD - state_w + dot_r
    draw.ellipse((dot_cx - dot_r, row_cy - dot_r, dot_cx + dot_r, row_cy + dot_r),
                 fill=_health_dot_color(pal, item.get("status")))
    draw.text((dot_cx + dot_r + 10, badge_y), health_text, font=badge_font, fill=health_color)

    # 行2：容量 · 温度（左） / 卷名（右）——都是规格，放一行
    spec = size
    if temp not in (None, "", "--"):
        spec = f"{spec} · {temp}°C" if spec else f"{temp}°C"
    if spec:
        draw.text((x + PANEL_PAD, y + 56), spec, font=_font(24), fill=pal["ink3"])
    if vol_name:
        draw.text((x + w - PANEL_PAD, y + 58), _clip(draw, vol_name, _font(22),
                  w - PANEL_PAD * 2 - (_text_w(draw, spec, _font(24)) + 16)),
                  font=_font(22), fill=pal["ink3"], anchor="ra")
    if not vol:
        return
    used_pct = max(0.0, min(100.0, _as_float(vol.get("used_pct"))))
    bar_y = y + h - 56
    bar_x0, bar_x1 = x + PANEL_PAD, x + w - PANEL_PAD
    draw.rounded_rectangle((bar_x0, bar_y, bar_x1, bar_y + CELL_BAR_H), radius=6, fill=pal["track"])
    inner = int((bar_x1 - bar_x0) * used_pct / 100)
    if inner > 12:
        draw.rounded_rectangle((bar_x0, bar_y, bar_x0 + inner, bar_y + CELL_BAR_H), radius=6,
                            fill=_bar_color(pal, used_pct))
    # 文案与进度条同一维度：已用百分比 · 已用容量 / 总容量（不再出现"余"字）
    total_gb = _as_float(vol.get("total_gb"))
    free_raw = vol.get("free_gb")
    has_free = free_raw not in (None, "")
    free_gb = _as_float(free_raw)
    if total_gb > 0 and has_free:
        used_gb = max(0.0, total_gb - free_gb)
    elif total_gb > 0:
        used_gb = total_gb * used_pct / 100.0   # 没有剩余值时按百分比反推，不要拿总量顶替
    else:
        used_gb = 0.0
    text = (f"已用 {used_pct:.0f}% · {_fmt_capacity(used_gb)}"
            f" / {_fmt_capacity(total_gb)}")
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
        cpu_v = _as_float(p.get("cpu_percent"), -1.0) if have("cpu_percent") else -1.0
        if cpu_v >= 0:
            cells.append(("CPU", f"{cpu_v:.0f}", "%", min(100.0, cpu_v)))
        mem_v = _as_float(p.get("mem_percent"), -1.0) if have("mem_percent") else -1.0
        if mem_v >= 0:
            cells.append(("内存", f"{mem_v:.0f}", "%", min(100.0, mem_v)))
        temp_v = _as_float(p.get("cpu_temp_c"), -1.0) if have("cpu_temp_c") else -1.0
        if temp_v >= 0:
            cells.append(("CPU 温度", f"{temp_v:.0f}", "°C", min(100.0, temp_v)))
        if volumes:
            # 顶部徽章看「最满的卷」，避免大空卷把小满卷稀释成「正常」
            used_pcts: List[float] = []
            for vol in volumes:
                total = vol.get("total_gb")
                free = vol.get("free_gb")
                if not _is_missing(total) and not _is_missing(free):
                    total_gb = _as_float(total)
                    if total_gb > 0:
                        used_pcts.append(max(0.0, min(100.0, (1 - _as_float(free) / total_gb) * 100)))
                        continue
                if not _is_missing(vol.get("used_pct")):
                    used_pcts.append(max(0.0, min(100.0, _as_float(vol.get("used_pct")))))
            if used_pcts:
                used_pct = max(used_pcts)
                cells.append(("空间已用", f"{used_pct:.0f}", "%", used_pct))
        elif disks_raw := [d for d in (p.get("disks") or []) if isinstance(d, dict)]:
            # 旧版 payload 没有 volumes：按盘文件系统算，徽章同样取最满的一块
            used_pcts = []
            for disk in disks_raw:
                total = disk.get("filesystem_size_gb")
                free = disk.get("free_gb")
                if _is_missing(total) or _is_missing(free):
                    continue
                total_gb = _as_float(total)
                if total_gb <= 0:
                    continue
                used_pcts.append(max(0.0, min(100.0, (1 - _as_float(free) / total_gb) * 100)))
            if used_pcts:
                used_pct = max(used_pcts)
                cells.append(("空间已用", f"{used_pct:.0f}", "%", used_pct))
            elif have("disk_free_gb") and not _is_missing(p.get("disk_free_gb")):
                free = _as_float(p.get("disk_free_gb"))
                cells.append(("磁盘余量", f"{free / 1024:.1f}" if free >= 1024 else f"{free:.0f}",
                              "TB" if free >= 1024 else "GB", None))
        elif have("disk_free_gb") and not _is_missing(p.get("disk_free_gb")):
            free = _as_float(p.get("disk_free_gb"))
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
        elif "has_update" in p:
            # 字段存在但不是布尔 = 查过了没查到（断网 / 接口异常），明确写「检查失败」
            pairs.append(("系统更新", "检查失败"))
        # 字段压根不存在（不是巡检采集的 payload）：不画这一行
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

        vols_by_name = {str(v.get("name") or ""): v for v in volumes}
        disks = [d for d in (p.get("disks") or []) if isinstance(d, dict)]
        disk_items: List[Dict[str, Any]] = []
        for disk in disks[:6]:
            # 真实采集里盘名在 device（sda / nvme0n1），name 是「硬盘1」这种人话
            device = str(disk.get("device") or "").strip()
            name = device or str(disk.get("name") or disk.get("dev") or "盘")
            mount = str(disk.get("mount_point") or "").strip()
            # 容量：优先物理容量 size_gb，其次文件系统大小；-- 哨兵不能画成 0 GB
            size = _capacity_label(disk.get("size_gb"), disk.get("filesystem_size_gb"))
            if not size:
                for key in ("size", "capacity"):
                    if disk.get(key) and not _is_missing(disk.get(key)):
                        size = str(disk[key])
                        break
            temp = disk.get("temp_c")
            hot = _as_float(temp, -1.0) >= 50 if not _is_missing(temp) else False
            # 卷：先按 device / 盘名 / 挂载点匹配；都没有就用盘自身的总量与剩余算一条
            vol = vol_by_disk.get(device) or vols_by_name.get(mount)
            if vol is None:
                fs_raw = disk.get("filesystem_size_gb")
                free = disk.get("free_gb")
                if not _is_missing(fs_raw) and not _is_missing(free):
                    fs_size = _as_float(fs_raw)
                    if fs_size > 0:
                        free_gb = _as_float(free)
                        vol = {
                            "name": mount,
                            "total_gb": fs_size,
                            "free_gb": free_gb,
                            "used_pct": max(0.0, min(100.0, (1 - free_gb / fs_size) * 100)),
                        }
            disk_items.append({"name": name, "size": size, "temp": temp, "hot": hot,
                               "status": disk.get("status"), "vol": vol})
        if len(disks) > 6:
            disk_items.append({"name": f"另有 {len(disks) - 6} 块", "size": "", "temp": None,
                               "hot": False, "status": None, "vol": None})
        loose_vols = [v for v in volumes if id(v) not in attached]

        ups = p.get("ups") if isinstance(p.get("ups"), dict) else {}
        ups_left = ups_right = ""
        battery_pct: Optional[float] = None
        if ups.get("present"):
            ups_left = _ups_display_status(ups)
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
        badge_text, b_bg, b_fg = _overall_status(pal, cells, disks, ups)

        icon = app_icon(76)
        if icon is not None:
            img.paste(icon[0], (PAD, 40), icon[1])
            # 图标自带白底，浅色卡片上会糊在一起——沿圆角描一圈细线界定边界
            d.rounded_rectangle((PAD, 40, PAD + 75, 115), radius=19,
                                outline=pal.get("icon_line") or pal["line"], width=2)
        else:
            d.rounded_rectangle((PAD, 40, PAD + 72, 112), radius=18, fill=pal["avatar"])
            d.text((PAD + 36, 76), "牛", font=_font(36), fill=pal["avatar_fg"], anchor="mm")
        d.text((PAD + 92, 38), "日志推送 · 健康巡检", font=_font(23), fill=pal["ink3"])
        bf = _font(26)
        bw = _text_w(d, badge_text, bf)
        # 主机名要避开右侧徽章：可用宽度 = 画布 - 左右留白 - 图标与间距 - 徽章宽 - 余量
        host_max = CARD_W - PAD - (PAD + 92) - (bw + 44) - 24
        d.text((PAD + 92, 66), _clip(d, hostname, _font(44), host_max),
               font=_font(44), fill=pal["ink"])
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
                # 系统更新：有新版、以及检查失败，都用警告色；「已是最新」保持中性
                if label == "系统更新" and (p.get("has_update") is True or value == "检查失败"):
                    accent = pal["warn_fg"]
                _panel(d, pal, PAD + c * (cell_w + GAP), y + r * (PANEL_H + ROW_GAP),
                       cell_w, PANEL_H, label, value, accent)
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
                    used_pct = max(0.0, min(100.0, _as_float(vol.get("used_pct"))))
                    # 与磁盘卡同一口径：已用容量 / 总量（不用「余」「共」）
                    total_gb = _as_float(vol.get("total_gb"))
                    free_raw = vol.get("free_gb")
                    has_free = free_raw not in (None, "")
                    free_gb = _as_float(free_raw)
                    if total_gb > 0 and has_free:
                        used_gb = max(0.0, total_gb - free_gb)
                    elif total_gb > 0:
                        used_gb = total_gb * used_pct / 100.0
                    else:
                        used_gb = 0.0
                    right = (f"已用 {used_pct:.0f}% · {_fmt_capacity(used_gb)}"
                             f" / {_fmt_capacity(total_gb)}")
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
                inner = int((cell_w - CELL_PAD * 2) * max(0.0, min(100.0, _as_float(pct))) / 100)
                if inner > 12:
                    boxes.append(((bx + CELL_PAD, by, bx + CELL_PAD + inner, by + CELL_BAR_H), 6))
            if boxes:
                glow = _accent_glow(img.size, boxes, pal)
                if glow is not None:
                    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")

        return _finish(img)
    except Exception:
        return None
