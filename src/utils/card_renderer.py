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


def render_patrol_card(data: Dict[str, Any]) -> Optional[bytes]:
    """画巡检卡；返回 PNG 字节，失败返回 None（调用方据此退回文字）。"""
    if not available():
        return None
    try:
        hostname = str(data.get("hostname") or "NAS")
        title = f"{hostname} 今日体检"
        cells: List[Tuple[str, str, str, Optional[float]]] = []
        if data.get("cpu") is not None:
            cells.append(("CPU", f"{float(data['cpu']):.0f}", "%", float(data["cpu"])))
        if data.get("mem") is not None:
            cells.append(("内存", f"{float(data['mem']):.0f}", "%", float(data["mem"])))
        if data.get("temp") is not None:
            cells.append(("温度", f"{float(data['temp']):.0f}", "°C", min(100.0, float(data["temp"]))))
        for vol in list(data.get("volumes") or [])[:2]:
            pct = vol.get("pct")
            pct = None if pct is None else float(pct)
            cells.append((str(vol.get("name") or "存储"), f"{(pct or 0):.0f}", "%", pct))
        if data.get("disk_free_gb") is not None:
            cells.append(("磁盘余量", f"{float(data['disk_free_gb']):.0f}", "GB", None))
        if not cells:
            return None
        cells = cells[:4]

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

        cell_w = (CARD_W - 46 * 2 - 22) // 2
        for idx, (label, value, unit, pct) in enumerate(cells):
            r, c = divmod(idx, 2)
            _cell(d, 46 + c * (cell_w + 22), 166 + r * (cell_h + 22), cell_w, cell_h,
                  label, value, unit, pct)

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

        return _finish(img)
    except Exception:
        return None


# ---------- 全量版巡检卡（设计版 · v2） ----------
#
# 设计规则（照着改，不要随手加）：
# - 间距只有 8 / 16 / 24 / 32 四档；圆角三档：大块 20、面板 16、芯片 12
# - 只有一处彩色强调：指标块的进度条。其余全是中性灰，异常才上琥珀/红
# - 分区标题 = 小号灰标签 + 一条向右延伸的发丝线（不用色块、不用图标）
# - 每个分区只有一个视觉重量：数字块 > 面板 > 芯片 > 横条

PAD = 46          # 卡片左右外边距
GAP = 24          # 两列之间
ROW_GAP = 16      # 同一分区内的行间距
SEC_GAP = 40      # 分区之间的间距
PANEL_PAD = 24    # 面板内左右留白
PANEL_H = 104     # 面板高：上下各 16 + 标签行 30 + 间隔 6 + 数值行 36
CHIP_H = 94       # 磁盘芯片高：上 14 + 名称 36 + 数值 28 + 下 16

_UPS_STATUS_CN = {
    "OL": "市电供电", "OB": "电池供电", "OB LB": "电池供电（低电量）",
    "LB": "电池低电量", "CHRG": "充电中", "DISCHRG": "放电中", "ALARM": "告警",
}


def _panel(draw, x, y, w, h, label: str, value: str, accent: str = INK) -> None:
    """系统/网络格子：上留白 16 → 标签 → 间隔 6 → 数值 → 下留白 16。"""
    draw.rounded_rectangle((x, y, x + w, y + h), radius=16, fill=CELL)
    draw.text((x + PANEL_PAD, y + 16), label, font=_font(22), fill=INK3)
    text = value if len(value) <= 17 else value[:16] + "…"
    draw.text((x + PANEL_PAD, y + 52), text, font=_font(28), fill=accent)


def _section(draw, y: int, title: str, extra: str = "") -> int:
    """分区标题：小灰标签 + 发丝线，安静不抢戏。"""
    tf = _font(23)
    draw.text((PAD, y), title, font=tf, fill=INK3)
    tw = _text_w(draw, title, tf)
    line_x0 = PAD + tw + 16
    line_x1 = CARD_W - PAD - (_text_w(draw, extra, _font(23)) + 16 if extra else 0)
    if line_x1 > line_x0:
        draw.line((line_x0, y + 16, line_x1, y + 16), fill=LINE, width=1)
    if extra:
        draw.text((CARD_W - PAD, y), extra, font=_font(23), fill=INK3, anchor="ra")
    return y + 44


def _chip(draw, x: int, y: int, w: int, h: int, name: str, meta: str, hot: bool) -> None:
    """磁盘芯片：名字 + 容量/温度。偏热只染文字，不加描边（描边太吵）。"""
    draw.rounded_rectangle((x, y, x + w, y + h), radius=12, fill=CELL)
    draw.text((x + PANEL_PAD, y + 16), name, font=_font(26), fill=INK)
    draw.text((x + PANEL_PAD, y + 16 + 34), meta, font=_font(22), fill=WARN_FG if hot else INK3)


def render_patrol_card_full(payload: Dict[str, Any], *, collected_at: str = "", version: str = "") -> Optional[bytes]:
    """全量巡检卡：头部含系统版本与运行时长，正文分指标 / 系统网络 / 磁盘 / UPS 四段。"""
    if not available():
        return None
    try:
        p = dict(payload or {})

        def have(key: str) -> bool:
            return p.get(key) not in (None, "", "--", "—")

        # 指标块
        cells: List[Tuple[str, str, str, Optional[float]]] = []
        if have("cpu_percent"):
            cells.append(("CPU", f"{float(p['cpu_percent']):.0f}", "%", float(p["cpu_percent"])))
        if have("mem_percent"):
            cells.append(("内存", f"{float(p['mem_percent']):.0f}", "%", float(p["mem_percent"])))
        if have("cpu_temp_c"):
            cells.append(("CPU 温度", f"{float(p['cpu_temp_c']):.0f}", "°C", min(100.0, float(p["cpu_temp_c"]))))
        if have("disk_free_gb"):
            free = float(p["disk_free_gb"])
            cells.append(("磁盘余量", f"{free / 1024:.1f}" if free >= 1024 else f"{free:.0f}",
                          "TB" if free >= 1024 else "GB", None))
        cells = cells[:4]

        # 系统与网络：版本与运行时长必须是正式一格，不能塞进小字副标题（用户会看不到）
        pairs: List[Tuple[str, str]] = []
        if have("fnos_version"):
            pairs.append(("飞牛系统", str(p["fnos_version"])))
        if have("uptime_text"):
            raw_up = str(p["uptime_text"])
            match_up = re.match(r"^(\d+)天(\d+)时(\d+)分", raw_up)
            if match_up:
                days, hours, mins = (int(x) for x in match_up.groups())
                friendly = f"{days} 天 {hours} 小时" if days else f"{hours} 小时 {mins} 分"
                raw_up = friendly
            pairs.append(("运行时长", raw_up))
        if have("lan_ip"):
            pairs.append(("局域网 IP", str(p["lan_ip"])))
        if have("wan_ip"):
            pairs.append(("公网 IP", str(p["wan_ip"])))
        if have("startup_time"):
            pairs.append(("最近启动", str(p["startup_time"])))
        # has_update 可能是 True/False，也可能是采集层返回的说明字符串（如「不检查」）；
        # 只有明确的布尔值才画这一行，字符串一律不猜。
        if isinstance(p.get("has_update"), bool):
            if p.get("has_update"):
                latest = str(p.get("update_latest") or "").strip()
                pairs.append(("系统更新", f"有新版 {latest}" if latest else "有可用更新"))
            else:
                pairs.append(("系统更新", "已是最新"))
        pair_rows = (len(pairs) + 1) // 2

        # 磁盘
        disks = [d for d in (p.get("disks") or []) if isinstance(d, dict)]
        chips: List[Tuple[str, str, bool]] = []
        for disk in disks[:6]:
            name = str(disk.get("name") or disk.get("dev") or disk.get("device") or "盘")
            bits: List[str] = []
            for key in ("size", "capacity"):
                if disk.get(key):
                    bits.append(str(disk[key]))
                    break
            temp = disk.get("temp_c")
            hot = False
            if temp not in (None, "", "--"):
                bits.append(f"{temp}°C")
                try:
                    hot = float(temp) >= 50
                except (TypeError, ValueError):
                    hot = False
            chips.append((name, " · ".join(bits) or "—", hot))
        if len(disks) > 6:
            chips.append((f"另有 {len(disks) - 6} 块", "未展开", False))
        chip_rows = (len(chips) + 1) // 2

        # UPS
        ups = p.get("ups") if isinstance(p.get("ups"), dict) else {}
        ups_left = ""
        ups_right = ""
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

        # 画布高度
        cell_rows = (len(cells) + 1) // 2 if cells else 0
        probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        cell_h = cell_height(probe)
        chip_h = PANEL_PAD * 2 + _text_height(probe, 26) + 6 + _text_height(probe, 22)
        body = 0
        if cell_rows:
            body += cell_rows * cell_h + (cell_rows - 1) * GAP + 32
        if pairs:
            body += 44 + pair_rows * PANEL_H + (pair_rows - 1) * ROW_GAP + SEC_GAP
        if chips:
            body += 44 + chip_rows * chip_h + (chip_rows - 1) * ROW_GAP + SEC_GAP
        if ups_left:
            body += 44 + 88 + SEC_GAP
        header_h = 176
        h = header_h + body + 88
        img = Image.new("RGB", (CARD_W, h), "#ffffff")
        d = ImageDraw.Draw(img)

        # 头部
        hostname = str(p.get("hostname") or "NAS")
        worst = max((pct for _, _, _, pct in cells if pct is not None), default=0.0)
        badge_text = "正常" if worst < 75 else ("注意" if worst < 90 else "告急")
        b_bg, b_fg = _level_color(worst)
        d.rounded_rectangle((PAD, 40, PAD + 72, 112), radius=18, fill=INK)
        d.text((PAD + 36, 76), "牛", font=_font(36), fill="#ffffff", anchor="mm")
        d.text((PAD + 92, 38), "飞牛NAS · 健康巡检", font=_font(23), fill=INK3)
        d.text((PAD + 92, 66), hostname, font=_font(44), fill=INK)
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
                _cell(d, PAD + c * (cell_w + GAP), y + r * (cell_h + GAP), cell_w, cell_h,
                      label, value, unit, pct)
            y += cell_rows * cell_h + (cell_rows - 1) * GAP + 32

        if pairs:
            y = _section(d, y, "系统与网络")
            cell_w = (CARD_W - PAD * 2 - GAP) // 2
            full_w = CARD_W - PAD * 2
            odd = len(pairs) % 2 == 1
            for idx, (label, value) in enumerate(pairs):
                r, c = divmod(idx, 2)
                accent = WARN_FG if (label == "系统更新" and p.get("has_update") is True) else INK
                is_last_solo = odd and idx == len(pairs) - 1
                _panel(d, PAD + c * (cell_w + GAP), y + r * (PANEL_H + ROW_GAP),
                       full_w if is_last_solo else cell_w, PANEL_H, label, value, accent)
            y += pair_rows * PANEL_H + (pair_rows - 1) * ROW_GAP + SEC_GAP

        if chips:
            y = _section(d, y, "磁盘", f"共 {len(disks)} 块" if disks else "")
            chip_w = (CARD_W - PAD * 2 - GAP) // 2
            for idx, (name, meta, hot) in enumerate(chips):
                r, c = divmod(idx, 2)
                _chip(d, PAD + c * (chip_w + GAP), y + r * (chip_h + ROW_GAP), chip_w, chip_h, name, meta, hot)
            y += chip_rows * chip_h + (chip_rows - 1) * ROW_GAP + SEC_GAP

        if ups_left:
            y = _section(d, y, "UPS")
            d.rounded_rectangle((PAD, y, CARD_W - PAD, y + 86), radius=16, fill=CELL)
            d.text((PAD + 20, y + 12), ups_left, font=_font(26), fill=INK)
            if ups_right:
                right = ups_right if len(ups_right) <= 26 else ups_right[:25] + "…"
                d.text((CARD_W - PAD - 20, y + 16), right, font=_font(23), fill=INK3, anchor="ra")
            if battery_pct is not None:
                bar_y = y + 58
                d.rounded_rectangle((PAD + 20, bar_y, CARD_W - PAD - 20, bar_y + 10), radius=5, fill=LINE)
                inner = int((CARD_W - PAD * 2 - 40) * max(0.0, min(100.0, battery_pct)) / 100)
                if inner > 10:
                    color = BAD_FG if battery_pct <= 20 else (WARN_FG if battery_pct <= 50 else BRAND)
                    d.rounded_rectangle((PAD + 20, bar_y, PAD + 20 + inner, bar_y + 10), radius=5, fill=color)
            y += 92 + 32

        # 页脚
        d.line((PAD, y, CARD_W - PAD, y), fill=LINE, width=1)
        miss = p.get("missing_fields") or []
        left = collected_at
        if miss:
            left = f"{collected_at} · 未采集 {len(miss)} 项"
        d.text((PAD, y + 18), left, font=_font(22), fill="#9aa1aa")
        v = str(version or "")
        if v:
            d.text((CARD_W - PAD, y + 18), f"v{v.lstrip('v')}", font=_font(22), fill="#9aa1aa", anchor="ra")
        return _finish(img)
    except Exception:
        return None
