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

# 容器退出码的常见含义：看到 137 就知道是 OOM，不用再去查
_EXIT_CODE_HINT = {
    1: "应用自身报错退出",
    137: "内存不足，被系统 OOM 杀掉",
    139: "段错误崩溃（SIGSEGV）",
    143: "收到 SIGTERM 被终止",
    255: "运行环境异常退出",
}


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


# ---------- 通用零件 ----------

def _header(d, glyph: str, glyph_bg: str, biz: str, title: str,
            badge: Optional[str] = None, badge_bg: str = OK_BG, badge_fg: str = OK_FG) -> None:
    d.rounded_rectangle((46, 44, 122, 120), radius=18, fill=glyph_bg)
    if glyph in ("✕", "X"):
        # 叉号用两条线画：中文字体不一定含 ✕ 字形，画线永远不会有豆腐块
        d.line((68, 66, 100, 98), fill="#ffffff", width=7)
        d.line((100, 66, 68, 98), fill="#ffffff", width=7)
    else:
        d.text((84, 82), glyph, font=_font(38), fill="#ffffff", anchor="mm")
    title_font = _font(46 if len(title) > 14 else 50)
    d.text((140, 50), biz, font=_font(26), fill=INK3)
    d.text((140, 82), title, font=title_font, fill=INK)
    if badge:
        bf = _font(28)
        bw = _text_w(d, badge, bf)
        bx1, by1 = CARD_W - 46, 44 + 46 + 24
        bx0 = bx1 - bw - 52
        d.rounded_rectangle((bx0, 44, bx1, by1), radius=(by1 - 44) // 2, fill=badge_bg)
        d.text(((bx0 + bx1) / 2, (44 + by1) / 2), badge, font=bf, fill=badge_fg, anchor="mm")


def _rows(d, y: int, rows: List[Tuple[str, str, str]], *, dot_colors: Optional[List[str]] = None) -> int:
    """三列文字行：左标签 / 中值 / 右注（右注可为空）。返回下一行 y。"""
    for idx, (label, value, note) in enumerate(rows):
        if dot_colors:
            d.ellipse((46, y + 16, 58, y + 28), fill=dot_colors[idx])
            lx = 72
        else:
            lx = 46
        d.text((lx, y + 6), label, font=_font(30), fill=INK2)
        d.text((lx + 150, y + 6), value, font=_font(30), fill=INK)
        if note:
            d.text((CARD_W - 46, y + 6), note, font=_font(28), fill=INK3, anchor="ra")
        y += 62
    return y


def _log_block(d, y: int, lines: List[str]) -> int:
    if not lines:
        return y
    lf = _font(26)
    pad = 20
    line_h = 42
    h = pad * 2 + line_h * len(lines)
    d.rounded_rectangle((46, y, CARD_W - 46, y + h), radius=14, fill="#14171c")
    for i, line in enumerate(lines):
        text = line if len(line) <= 46 else line[:45] + "…"
        d.text((46 + pad, y + pad + i * line_h), text, font=lf, fill="#e6e9ee")
    return y + h


def _footer(d, y: int, note: str, version: str) -> None:
    d.line((46, y, CARD_W - 46, y), fill=LINE, width=1)
    if note:
        d.text((46, y + 16), note, font=_font(24), fill="#9aa1aa")
    if version:
        d.text((CARD_W - 46, y + 16), f"v{version.lstrip('v')}", font=_font(24), fill="#9aa1aa", anchor="ra")


def _finish(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    png = buf.getvalue()
    if len(png) > MAX_PNG_BYTES:
        buf = io.BytesIO()
        img.convert("P", palette=Image.ADAPTIVE, colors=64).save(buf, format="PNG", optimize=True)
        png = buf.getvalue()
    return png


# ---------- 容器崩溃 ----------

def render_crash_card(data: Dict[str, Any]) -> Optional[bytes]:
    """容器/应用崩溃：名字 + 退出码 + 关键信息 + 最后两行日志。"""
    if not available():
        return None
    try:
        name = str(data.get("name") or "未知容器")
        exit_code = data.get("exit_code")
        rows: List[Tuple[str, str, str]] = []
        if data.get("image"):
            rows.append(("镜像", str(data["image"])[:44], ""))
        if data.get("action"):
            rows.append(("原因", str(data["action"]), ""))
        try:
            hint_code = _EXIT_CODE_HINT.get(int(exit_code)) if exit_code not in (None, "") else None
        except (TypeError, ValueError):
            hint_code = None
        if hint_code and hint_code != str(data.get("action") or ""):
            rows.append(("解读", hint_code, ""))
        if data.get("uptime"):
            rows.append(("已运行", str(data["uptime"]), ""))
        if data.get("restart"):
            rows.append(("重启", str(data["restart"]), ""))
        log_lines = [str(x) for x in (data.get("log_lines") or [])][:3]
        hint = str(data.get("hint") or "")
        need = 166 + 62 * max(1, len(rows)) + (40 + 42 * len(log_lines) if log_lines else 0) + 96
        img = Image.new("RGB", (CARD_W, need), "#ffffff")
        d = ImageDraw.Draw(img)
        badge = f"Exit {exit_code}" if exit_code not in (None, "") else "已退出"
        _header(d, "✕", BAD_FG, "飞牛NAS · 容器", f"{name} 已退出", badge, BAD_BG, BAD_FG)
        y = _rows(d, 166, rows or [("状态", "已退出", "")])
        y = _log_block(d, y + 8, log_lines)
        _footer(d, y + 40, hint, str(data.get("version") or ""))
        return _finish(img)
    except Exception:
        return None


# ---------- 存储告警 ----------

def render_storage_card(data: Dict[str, Any]) -> Optional[bytes]:
    """存储异常：哪个卷、哪块盘掉了、容量还剩多少。拿不到的字段留空不编。"""
    if not available():
        return None
    try:
        title = str(data.get("title") or "存储空间异常")
        disks: List[Dict[str, Any]] = list(data.get("disks") or [])[:4]
        rows: List[Tuple[str, str, str]] = []
        colors: List[str] = []
        for disk in disks:
            state = str(disk.get("state") or "")
            bad = any(k in state for k in ("离线", "异常", "缺失", "降级", "损坏"))
            rows.append((str(disk.get("name") or "盘"), str(disk.get("size") or ""), state))
            colors.append(BAD_FG if bad else (OK_FG if state else INK3))
        used_pct = data.get("used_pct")
        note = str(data.get("note") or "")
        advice = str(data.get("advice") or "")
        h = 166 + 62 * max(1, len(rows)) + (72 if used_pct is not None else 0) + 96
        img = Image.new("RGB", (CARD_W, h), "#ffffff")
        d = ImageDraw.Draw(img)
        severity = str(data.get("severity") or "bad")
        badge_text, b_bg, b_fg = {
            "bad": ("需要处理", BAD_BG, BAD_FG),
            "warn": ("注意", WARN_BG, WARN_FG),
        }.get(severity, ("注意", WARN_BG, WARN_FG))
        _header(d, "!", BAD_FG if severity == "bad" else WARN_FG, "飞牛NAS · 存储", title, badge_text, b_bg, b_fg)
        y = _rows(d, 166, rows or [("状态", "异常", "")], dot_colors=colors or None)
        if used_pct is not None:
            pct = max(0.0, min(100.0, float(used_pct)))
            d.rounded_rectangle((46, y + 8, CARD_W - 46, y + 22), radius=7, fill=LINE)
            inner = int((CARD_W - 92) * pct / 100)
            if inner > 14:
                d.rounded_rectangle((46, y + 8, 46 + inner, y + 22), radius=7,
                                    fill=BAD_FG if pct >= 90 else BRAND)
            d.text((46, y + 32), f"已用 {pct:.0f}%", font=_font(26), fill=INK3)
            y += 72
        _footer(d, y + 40, advice or note, str(data.get("version") or ""))
        return _finish(img)
    except Exception:
        return None


# ---------- 影视入库 ----------

def render_media_card(data: Dict[str, Any]) -> Optional[bytes]:
    """影视入库汇总：两个数字 + 片名列表（有海报时再做海报墙）。"""
    if not available():
        return None
    try:
        added = data.get("added")
        scraped = data.get("scraped")
        titles = [str(t) for t in (data.get("titles") or [])][:5]
        total_title = str(data.get("title") or "本轮影视汇总")
        cells: List[Tuple[str, str, str, Optional[float]]] = []
        if added is not None:
            cells.append(("入库", str(int(added)), "部", None))
        if scraped is not None:
            cells.append(("刮削完成", str(int(scraped)), "部", None))
        rows: List[Tuple[str, str, str]] = [(t, "", "") for t in titles]
        need = 166 + (186 + 22 if cells else 0) + 62 * max(1, len(rows)) + 96
        img = Image.new("RGB", (CARD_W, need + 20), "#ffffff")
        d = ImageDraw.Draw(img)
        _header(d, "影", "#2f6f8f", "飞牛影视 · 本轮汇总", total_title, "已入库", OK_BG, OK_FG)
        y = 166
        if cells:
            cell_w = (CARD_W - 46 * 2 - 22) // 2
            for idx, (label, value, unit, _) in enumerate(cells[:2]):
                _cell(d, 46 + idx * (cell_w + 22), y, cell_w, 186, label, value, unit, None)
            y += 186 + 22
        if rows:
            for title, _, _ in rows:
                d.text((46, y + 6), f"· {title}", font=_font(30), fill=INK2)
                y += 52
        _footer(d, y + 30, str(data.get("note") or ""), str(data.get("version") or ""))
        return _finish(img)
    except Exception:
        return None


def render_event_card(event_type: str, event_data: Dict[str, Any], *, version: str = "") -> Optional[bytes]:
    """按事件类型把 event_data 适配成对应的卡片；不认识的事件返回 None。"""
    et = str(event_type or "")
    data = dict(event_data or {})
    data.setdefault("version", version)
    # 只有「真异常」才配崩溃卡：正常 stop 不该报成崩溃
    if et in ("DOCKER_CONTAINER_DIE", "DOCKER_CONTAINER_OOM", "DOCKER_CONTAINER_KILL") or et in (
        "APP_CRASH", "APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION"
    ):
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        name = (data.get("container_name") or data.get("name") or inner.get("DISPLAY_NAME")
                or inner.get("APP_NAME") or "未知容器")
        exit_code = data.get("exit_code") or data.get("docker_exit_code")
        log_lines = data.get("log_lines") or data.get("recent_logs") or []
        if isinstance(log_lines, str):
            log_lines = [log_lines]
        action_alias = {
            "DOCKER_CONTAINER_OOM": "容器发生 OOM",
            "DOCKER_CONTAINER_KILL": "收到 kill 信号",
            "DOCKER_CONTAINER_DIE": "进程退出",
        }.get(et, "")
        return render_crash_card({
            "name": name, "exit_code": exit_code,
            "action": action_alias,
            "image": data.get("container_image") or data.get("image"),
            "restart": data.get("restart_count"),
            "log_lines": log_lines,
            "hint": data.get("message") or inner.get("message") or "",
            "version": data.get("version"),
        })
    if et in ("CPU_USAGE_ALARM", "MEMORY_USAGE_ALARM", "CPU_TEMPERATURE_ALARM",
              "CPU_USAGE_RESTORED", "MEMORY_USAGE_RESTORED"):
        meta = _RESOURCE_META.get(et)
        if meta is None:
            meta = (_RESOURCE_META[et.replace("_RESTORED", "_ALARM")][0], "%", 90)
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        value = data.get("value") or data.get("current") or inner.get("VALUE") or inner.get("value")
        threshold = data.get("threshold") or inner.get("THRESHOLD")
        return render_resource_card({
            "metric": meta[0], "unit": meta[1], "value": value, "threshold": threshold,
            "restored": et.endswith("_RESTORED"),
            "note": data.get("message") or "",
            "version": data.get("version"),
        })
    if et in ("LoginSucc", "LoginSucc2FA1", "LoginFail", "SSH_LOGIN_SUCCESS",
              "SSH_AUTH_FAILED", "SSH_INVALID_USER"):
        ok = et in ("LoginSucc", "LoginSucc2FA1", "SSH_LOGIN_SUCCESS")
        titles = {
            "LoginSucc": "网页登录成功", "LoginSucc2FA1": "网页登录成功（二次验证）",
            "LoginFail": "网页登录失败", "SSH_LOGIN_SUCCESS": "SSH 登录成功",
            "SSH_AUTH_FAILED": "SSH 认证失败", "SSH_INVALID_USER": "SSH 未知用户尝试",
        }
        return render_security_card({
            "title": titles.get(et, "账户事件"), "success": ok,
            "user": data.get("user") or data.get("username"),
            "ip": data.get("IP") or data.get("ip"),
            "method": data.get("auth_type") or data.get("method"),
            "note": data.get("message") or "",
            "version": data.get("version"),
        })
    if et in ("STORAGE_DEGRADED", "StorageBroken", "STORAGE_BROKEN"):
        return render_storage_card({
            "title": data.get("message") or data.get("title") or "存储空间异常",
            "disks": data.get("disks") or [],
            "used_pct": data.get("used_pct"),
            "advice": data.get("advice") or "",
            "version": data.get("version"),
        })
    if et in ("MEDIA_LIBRARY_SUMMARY", "TRIM_RESOURCE_ADDED", "TRIM_SCRAPE_SUCCESS"):
        titles = data.get("titles") or []
        if not titles and data.get("title"):
            titles = [data["title"]]
        by_type = data.get("by_type") if isinstance(data.get("by_type"), dict) else {}
        return render_media_card({
            "title": data.get("message") or "本轮影视汇总",
            "added": data.get("added", by_type.get("TRIM_RESOURCE_ADDED")),
            "scraped": data.get("scraped", by_type.get("TRIM_SCRAPE_SUCCESS")),
            "titles": titles,
            "version": data.get("version"),
        })
    return None


# ---------- 登录 / SSH 安全 ----------

def render_security_card(data: Dict[str, Any]) -> Optional[bytes]:
    """登录/SSH 事件：谁、从哪来、用什事方式、结果。失败用红卡，成功用绿卡。"""
    if not available():
        return None
    try:
        ok = bool(data.get("success"))
        title = str(data.get("title") or ("登录成功" if ok else "登录失败"))
        rows: List[Tuple[str, str, str]] = []
        if data.get("user"):
            rows.append(("用户", str(data["user"]), ""))
        if data.get("ip"):
            rows.append(("来源 IP", str(data["ip"]), ""))
        if data.get("method"):
            rows.append(("方式", str(data["method"]), ""))
        if data.get("target"):
            rows.append(("目标", str(data["target"]), ""))
        h = 166 + 62 * max(1, len(rows)) + 96
        img = Image.new("RGB", (CARD_W, h), "#ffffff")
        d = ImageDraw.Draw(img)
        _header(d, "锁", OK_FG if ok else BAD_FG, "飞牛NAS · 账户安全", title,
                "成功" if ok else "失败", OK_BG if ok else BAD_BG, OK_FG if ok else BAD_FG)
        y = _rows(d, 166, rows or [("结果", "成功" if ok else "失败", "")])
        _footer(d, y + 40, str(data.get("note") or ""), str(data.get("version") or ""))
        return _finish(img)
    except Exception:
        return None


# ---------- CPU / 内存 / 温度告警 ----------

_RESOURCE_META = {
    "CPU_USAGE_ALARM": ("CPU 使用率", "%", 90),
    "MEMORY_USAGE_ALARM": ("内存使用率", "%", 90),
    "CPU_TEMPERATURE_ALARM": ("CPU 温度", "°C", 85),
}


def render_resource_card(data: Dict[str, Any]) -> Optional[bytes]:
    """资源告警：当前值 vs 阈值，一眼看超了多少。"""
    if not available():
        return None
    try:
        metric = str(data.get("metric") or "CPU 使用率")
        unit = str(data.get("unit") or "%")
        value = data.get("value")
        threshold = data.get("threshold")
        restored = bool(data.get("restored"))
        h = 166 + 200 + 62 * 2 + 96
        img = Image.new("RGB", (CARD_W, h), "#ffffff")
        d = ImageDraw.Draw(img)
        title = f"{metric} 已恢复" if restored else f"{metric} 过高"
        badge = "已恢复" if restored else "超过阈值"
        _header(d, "!" if not restored else "✓", OK_FG if restored else WARN_FG,
                "飞牛NAS · 资源", title, badge, OK_BG if restored else WARN_BG,
                OK_FG if restored else WARN_FG)
        pct = 0.0
        try:
            pct = float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            pct = 0.0
        cell_w = (CARD_W - 46 * 2 - 22) // 2
        if value is not None:
            _cell(d, 46, 166, cell_w, 186, "当前", f"{pct:.0f}", unit, pct if unit == "%" else None)
        if threshold is not None:
            _cell(d, 46 + cell_w + 22, 166, cell_w, 186, "阈值", str(threshold), unit, None)
        y = 166 + 186 + 26
        rows: List[Tuple[str, str, str]] = []
        if data.get("duration"):
            rows.append(("持续", str(data["duration"]), ""))
        if data.get("note"):
            rows.append(("说明", str(data["note"])[:34], ""))
        y = _rows(d, y, rows or [("处理", "已自动恢复" if restored else "建议检查负载", "")])
        _footer(d, y + 40, "", str(data.get("version") or ""))
        return _finish(img)
    except Exception:
        return None
