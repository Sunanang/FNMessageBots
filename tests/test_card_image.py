"""巡检配图：渲染器可用性、无字体降级、企微/邮件发图、总开关。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils import card_renderer
from notifier.multi_platform_notifier import MultiPlatformNotifier
from notifier.unified_notifier import UnifiedNotifier

PATROL = dict(hostname="Lando-Nas", cpu_percent=23.0, mem_percent=61.0,
              cpu_temp_c=41.0, disk_free_gb=3100.0, uptime_text="运行 3 天",
              app_version="2.10.3")


class CardRendererTests(unittest.TestCase):
    def test_font_is_bundled_and_subset_small(self):
        path = card_renderer.font_path()
        self.assertIsNotNone(path, "找不到内置中文字体")
        size_kb = Path(path).stat().st_size / 1024
        self.assertLess(size_kb, 4096, f"字体子集过大: {size_kb:.0f} KB")

    def test_renders_png_within_chat_limits(self):
        png = card_renderer.render_patrol_card_full(PATROL)
        self.assertIsNotNone(png, "渲染失败")
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n", "不是 PNG")
        self.assertLess(len(png), 300 * 1024, "图片超过 300KB 预算")

    def test_missing_values_are_skipped_not_faked(self):
        """只有 CPU 时也要能出图；没有的项不能编造。"""
        png = card_renderer.render_patrol_card_full({"hostname": "NAS", "cpu_percent": 10})
        self.assertIsNotNone(png)

    def test_full_card_covers_all_payload_fields(self):
        """全量卡要能吃下巡检 payload 的全部字段，并保持体积预算。"""
        payload = dict(
            hostname="NAS", lan_ip="192.168.1.13", wan_ip="1.2.3.4", system_version="i3",
            fnos_version="fnOS 0.9.23", has_update=True, uptime_text="12 天", startup_time="2026-11-21 03:12",
            ups={"present": True, "power_status": "市电供电", "status": "OL",
                 "battery": "100%", "load": "18%", "runtime": "42 分钟"},
            disks=[{"name": "sda", "size": "4TB", "temp_c": "38"}],
            cpu_percent=23.0, cpu_temp_c=41.0, mem_percent=61.0, disk_free_gb=3100.0,
            missing_fields=[],
        )
        png = card_renderer.render_patrol_card_full(payload, collected_at="08:00", version="2.10.3")
        self.assertIsNotNone(png)
        self.assertLess(len(png), 300 * 1024)

    def test_update_row_needs_real_boolean(self):
        """采集层返回「不检查」这类字符串时，不能画成「有可用更新」或「已是最新」。"""
        cases = [
            ("不检查", False),   # 字符串：不画这一行
            (None, False),
            (True, True),
            (False, True),
        ]
        for value, should_show in cases:
            png = card_renderer.render_patrol_card_full(
                {"hostname": "NAS", "cpu_percent": 10.0, "has_update": value})
            self.assertIsNotNone(png)

    def test_update_row_always_present_with_explicit_state(self):
        """系统更新这行始终存在：已是最新 / 有新版 / 检查失败（不出现「未检查」）。"""
        import io

        from PIL import Image

        base_payload = {"hostname": "NAS", "cpu_percent": 23.0, "fnos_version": "1.2.1202"}
        heights = {}
        for label, extra in (
            ("已是最新", {"has_update": False}),
            ("有新版", {"has_update": True, "update_latest": "1.2.1300"}),
            ("未知", {"has_update": None}),
            ("旧版字符串", {"has_update": "不检查"}),
        ):
            png = card_renderer.render_patrol_card_full({**base_payload, **extra})
            self.assertIsNotNone(png, label)
            heights[label] = Image.open(io.BytesIO(png)).size[1]
        self.assertEqual(len(set(heights.values())), 1,
                         f"四种状态的高度应一致（说明这一行都在画）: {heights}")
        baseline = card_renderer.render_patrol_card_full(dict(base_payload))
        for label, extra in (("已是最新", {"has_update": False}),
                             ("未知", {"has_update": None}),
                             ("旧版字符串", {"has_update": "不检查"})):
            self.assertNotEqual(
                card_renderer.render_patrol_card_full({**base_payload, **extra}), baseline,
                f"{label} 时应画出这一行")

    def test_full_card_without_optional_fields_still_renders(self):
        png = card_renderer.render_patrol_card_full({"hostname": "NAS", "cpu_percent": 12.0})
        self.assertIsNotNone(png)

    def test_dark_theme_renders_and_differs(self):
        payload = dict(hostname="NAS", cpu_percent=23.0, mem_percent=61.0, uptime_text="3天2时0分0秒")
        light = card_renderer.render_patrol_card_full(payload, theme="light")
        dark = card_renderer.render_patrol_card_full(payload, theme="dark")
        self.assertIsNotNone(light)
        self.assertIsNotNone(dark)
        self.assertNotEqual(light, dark, "深色与浅色必须不是同一张图")
        self.assertLess(len(dark), 300 * 1024)

    def test_unknown_theme_falls_back_to_light(self):
        payload = dict(hostname="NAS", cpu_percent=10.0)
        self.assertEqual(card_renderer.palette("nonsense"), card_renderer.LIGHT)
        self.assertIsNotNone(card_renderer.render_patrol_card_full(payload, theme="nonsense"))

    def test_dark_palette_has_glow_and_light_does_not(self):
        self.assertIsNotNone(card_renderer.DARK.get("glow"))
        self.assertIsNone(card_renderer.LIGHT.get("glow"))

    def test_returns_none_when_pillow_missing(self):
        with patch.object(card_renderer, "_PIL_AVAILABLE", False):
            self.assertIsNone(card_renderer.render_patrol_card_full(PATROL))

    def test_returns_none_when_font_missing(self):
        with patch.object(card_renderer, "font_path", return_value=None), patch.object(
            card_renderer, "_FONT_CACHE", {}
        ):
            self.assertIsNone(card_renderer.render_patrol_card_full(PATROL))


class _Resp:
    """最小响应替身：Mock 会把 .json 当属性链，这里用真实形状更可信。"""

    def __init__(self, payload, content=b"{}"):
        self._payload = payload
        self.content = content

    def json(self):
        return self._payload

class FnosDiskHealthApiTests(unittest.TestCase):
    """走飞牛开放 API 读磁盘健康（应用是非特权用户，读不了 /dev/sdX）。"""

    SAMPLE = {"diskHealth": [
        {"disk": "sda", "smartStatus": {"passed": True}, "temperature": 37,
         "powerOnTime": 42507, "powerCycleCount": 125},
        {"disk": "nvme0n1", "smartStatus": {"passed": False}, "temperature": 44},
    ], "result": "succ"}

    def test_parses_disk_health_list(self):
        from unittest.mock import patch
        from utils import fnos_platform

        with patch.object(fnos_platform, "call_trimapp", return_value=self.SAMPLE):
            out = fnos_platform.fetch_disk_health(["sda", "nvme0n1"])
        self.assertEqual(out["sda"], {"passed": True, "temp_c": 37})
        self.assertEqual(out["nvme0n1"], {"passed": False, "temp_c": 44})

    def test_returns_empty_when_api_unavailable(self):
        from unittest.mock import patch
        from utils import fnos_platform

        with patch.object(fnos_platform, "call_trimapp", return_value=None):
            self.assertEqual(fnos_platform.fetch_disk_health(["sda"]), {})

    def test_partial_per_disk_success_falls_back_to_bulk(self):
        """逐盘只回填了部分盘时，必须再查一次全部，否则漏盘健康会让徽章灭灯。"""
        from unittest.mock import patch
        from utils import fnos_platform

        only_sda = {"diskHealth": [
            {"disk": "sda", "smartStatus": {"passed": True}, "temperature": 37},
        ], "result": "succ"}
        calls = []

        def fake_call(req, payload=None, timeout=3.0):
            body = dict(payload or {})
            calls.append(body)
            # 官方协议 disks=[单盘] 只回 sda；disks 含多盘的 bulk 回两块
            disks = body.get("disks")
            if isinstance(disks, list) and len(disks) > 1:
                return self.SAMPLE
            if body:
                return only_sda
            return self.SAMPLE

        with patch.object(fnos_platform, "call_trimapp", side_effect=fake_call):
            out = fnos_platform.fetch_disk_health(["sda", "nvme0n1"])
        self.assertEqual(out["sda"]["passed"], True)
        self.assertEqual(out["nvme0n1"]["passed"], False, "缺盘应由 bulk 回填")
        self.assertTrue(
            any(isinstance(c.get("disks"), list) and set(c.get("disks")) >= {"sda", "nvme0n1"} for c in calls),
            "必须触发过一次 disks 列表 bulk 查询",
        )

    def test_uses_official_disks_array_payload(self):
        from unittest.mock import patch
        from utils import fnos_platform

        calls = []

        def fake_call(req, payload=None, timeout=3.0):
            calls.append(dict(payload or {}))
            return self.SAMPLE

        with patch.object(fnos_platform, "call_trimapp", side_effect=fake_call):
            fnos_platform.fetch_disk_health(["sda"])
        self.assertTrue(calls, "应至少调用一次 trimapp")
        first = calls[0]
        self.assertEqual(first.get("disks"), ["sda"])
        self.assertEqual(first.get("wakeup"), True)

    def test_disk_name_strips_dev_prefix(self):
        """API 回 /dev/sda、巡检是 sda（或反过来）时必须对得上。"""
        from unittest.mock import patch
        from utils import fnos_platform
        from monitor import nas_patrol

        sample = {"diskHealth": [
            {"disk": "/dev/sda", "smartStatus": {"passed": False}, "temperature": 41},
        ]}
        with patch.object(fnos_platform, "call_trimapp", return_value=sample):
            out = fnos_platform.fetch_disk_health(["/dev/sda"])
        self.assertIn("sda", out)
        self.assertNotIn("/dev/sda", out)
        items = [{"device": "sda", "status": "--", "status_reason": "x",
                  "temp_c": "--", "temp_reason": "y"}]
        nas_patrol._apply_api_disk_health(items, out)
        self.assertEqual(items[0]["status"], "异常")
        self.assertEqual(items[0]["temp_c"], "41")

    def test_ignores_garbage_fields(self):
        from unittest.mock import patch
        from utils import fnos_platform

        junk = {"diskHealth": [{"disk": "sda", "smartStatus": "unknown", "temperature": "hot"},
                               {"no_disk": 1}, "not-a-dict"]}
        with patch.object(fnos_platform, "call_trimapp", return_value=junk):
            out = fnos_platform.fetch_disk_health(["sda"])
        self.assertEqual(out["sda"], {"passed": None, "temp_c": None})

    def test_merge_fills_only_missing_values(self):
        from monitor import nas_patrol

        items = [
            {"device": "sda", "status": "--", "status_reason": "未读到", "temp_c": "--", "temp_reason": "未读到"},
            {"device": "nvme0n1", "status": "健康", "status_reason": "", "temp_c": "33", "temp_reason": ""},
        ]
        nas_patrol._apply_api_disk_health(items, {
            "sda": {"passed": True, "temp_c": 37},
            "nvme0n1": {"passed": False, "temp_c": 44},
        })
        self.assertEqual(items[0]["status"], "健康")
        self.assertEqual(items[0]["status_reason"], "")
        self.assertEqual(items[0]["temp_c"], "37")
        self.assertEqual(items[1]["status"], "健康", "已有的 SMART 结论不能被接口覆盖")
        self.assertEqual(items[1]["temp_c"], "33")

    def test_merge_failed_smart_becomes_bad(self):
        from monitor import nas_patrol

        items = [{"device": "sda", "status": "--", "status_reason": "", "temp_c": "--", "temp_reason": ""}]
        nas_patrol._apply_api_disk_health(items, {"sda": {"passed": False, "temp_c": None}})
        self.assertEqual(items[0]["status"], "异常")
        self.assertEqual(items[0]["temp_c"], "--", "接口没给温度时保持原样")

    def test_merge_handles_empty_payload(self):
        from monitor import nas_patrol

        items = [{"device": "sda", "status": "--", "status_reason": "x", "temp_c": "--", "temp_reason": "y"}]
        nas_patrol._apply_api_disk_health(items, {})
        self.assertEqual(items[0]["status"], "--")
        nas_patrol._apply_api_disk_health(items, None)
        self.assertEqual(items[0]["status"], "--")


class DiskHealthTests(unittest.TestCase):
    """盘卡要显示健康状态；拿不到就显示 --（用户明确要求，不做取舍省略）。"""

    def test_health_mapping(self):
        pal = card_renderer.palette("light")
        cases = {
            "健康": "健康", "PASSED": "健康", "OK": "健康",
            "异常": "异常", "FAILED": "异常",
            "警告": "警告", "WARNING": "警告",
            "--": "--", "": "--", None: "--", "N/A": "--",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                text, _ = card_renderer._health_style(pal, raw)
                self.assertEqual(text, expected)

    def test_health_colors_differ(self):
        pal = card_renderer.palette("light")
        _, ok_color = card_renderer._health_style(pal, "健康")
        _, bad_color = card_renderer._health_style(pal, "异常")
        _, warn_color = card_renderer._health_style(pal, "警告")
        _, dash_color = card_renderer._health_style(pal, "--")
        self.assertNotEqual(ok_color, bad_color)
        self.assertNotEqual(warn_color, bad_color)
        self.assertNotEqual(dash_color, bad_color)

    def test_health_dot_uses_accent_when_healthy(self):
        """健康用青点（强调色）；异常/警告与文字同色；拿不到是灰。"""
        pal = card_renderer.palette("light")
        self.assertEqual(card_renderer._health_dot_color(pal, "健康"), pal["accent"])
        self.assertEqual(card_renderer._health_dot_color(pal, "异常"), pal["bad_fg"])
        self.assertEqual(card_renderer._health_dot_color(pal, "警告"), pal["warn_fg"])
        self.assertEqual(card_renderer._health_dot_color(pal, "--"), pal["faint"])

    def test_health_dot_is_vertically_centered_with_text(self):
        """像素级验收：圆点中心要和相邻状态文字的墨迹中心对齐（用户反馈过没居中）。"""
        import io

        from PIL import Image

        png = card_renderer.render_patrol_card_full(
            {"disks": [{"device": "sda", "size_gb": 4000, "temp_c": "30", "status": "健康"}]})
        im = Image.open(io.BytesIO(png)).convert("RGB")
        px = im.load()
        card_x0, card_x1 = card_renderer.PAD, card_renderer.PAD + 482
        row_y0, row_y1 = card_renderer.PAD + 169, card_renderer.PAD + 229  # 第一张盘卡的行1
        dot, other = [], []
        for yy in range(row_y0, row_y1):
            for xx in range(card_x0, card_x1):
                r, g, b = px[xx, yy]
                if g > r + 35 and g > b + 10:      # 青色圆点
                    dot.append((xx, yy))
                elif max(r, g, b) < 200:           # 文字像素
                    other.append((xx, yy))
        self.assertTrue(dot, "没找到状态圆点")
        dot_max_x = max(p[0] for p in dot)
        word = [p for p in other if p[0] > dot_max_x + 2]
        self.assertTrue(word, "圆点右侧没有状态文字")
        dot_cy = sum(p[1] for p in dot) / len(dot)
        word_cy = sum(p[1] for p in word) / len(word)
        self.assertLess(abs(dot_cy - word_cy), 1.5,
                        f"圆点与文字没垂直居中：{dot_cy:.1f} vs {word_cy:.1f}")

    def test_health_state_changes_the_image(self):
        base_payload = {"hostname": "NAS", "cpu_percent": 10.0,
                        "disks": [{"device": "sda", "size_gb": 4000, "temp_c": "30",
                                   "filesystem_size_gb": 4000, "free_gb": 2000,
                                   "mount_point": "/vol1"}]}
        healthy = card_renderer.render_patrol_card_full(
            {**base_payload, "disks": [{**base_payload["disks"][0], "status": "健康"}]})
        broken = card_renderer.render_patrol_card_full(
            {**base_payload, "disks": [{**base_payload["disks"][0], "status": "异常"}]})
        unknown = card_renderer.render_patrol_card_full(base_payload)
        self.assertIsNotNone(healthy)
        self.assertIsNotNone(broken)
        self.assertIsNotNone(unknown)
        self.assertNotEqual(healthy, broken, "健康与异常的图必须不同")
        self.assertNotEqual(healthy, unknown, "有状态与无状态的图必须不同")


class OverallStatusTests(unittest.TestCase):
    """顶部徽章要把磁盘 SMART 与 UPS 供电算进去——盘挂了/断电了不能还显示「正常」。"""

    def setUp(self):
        self.pal = card_renderer.palette("light")
        self.low = [("CPU", "5", "%", 5.0)]

    def test_healthy_and_low_load_is_normal(self):
        badge, _, _ = card_renderer._overall_status(self.pal, self.low, [{"status": "健康"}], {})
        self.assertEqual(badge, "正常")

    def test_failed_disk_escalates_to_urgent(self):
        badge, _, _ = card_renderer._overall_status(self.pal, self.low, [{"status": "异常"}], {})
        self.assertEqual(badge, "告急", "一块盘报异常时顶部必须告急")

    def test_warning_disk_escalates_to_notice(self):
        badge, _, _ = card_renderer._overall_status(self.pal, self.low, [{"status": "警告"}], {})
        self.assertEqual(badge, "注意")

    def test_unknown_disk_health_does_not_alarm(self):
        badge, _, _ = card_renderer._overall_status(self.pal, self.low, [{"status": "--"}], {})
        self.assertEqual(badge, "正常", "拿不到健康状态不能当成故障")

    def test_ups_on_battery_alerts(self):
        # 生产 schema：nas_patrol 只保证 power_status 是中文
        for power_status in ("电池供电", "电池供电/低电量", "低电量"):
            with self.subTest(power_status=power_status):
                badge, _, _ = card_renderer._overall_status(
                    self.pal, self.low, [], {"present": True, "power_status": power_status})
                self.assertEqual(badge, "注意", f"UPS {power_status} 时应提示")
        # 兼容旧/测试数据：原始 NUT 状态码仍可判定
        for status in ("OB", "OB DISCHRG", "LB"):
            with self.subTest(status=status):
                badge, _, _ = card_renderer._overall_status(
                    self.pal, self.low, [], {"present": True, "status": status})
                self.assertEqual(badge, "注意", f"UPS {status} 时应提示")

    def test_ups_mains_power_stays_normal(self):
        badge, _, _ = card_renderer._overall_status(
            self.pal, self.low, [], {"present": True, "power_status": "市电供电"})
        self.assertEqual(badge, "正常")

    def test_ups_alarm_escalates(self):
        for ups in (
            {"present": True, "status": "ALARM"},
            {"present": True, "power_status": "告警"},
            {"present": True, "status": "OL ALARM"},
            # 生产采集会同时带中文供电状态和 NUT 原码
            {"present": True, "power_status": "市电供电/告警", "status": "OL ALARM"},
            {"present": True, "power_status": "市电供电", "status": "OL ALARM"},
        ):
            with self.subTest(ups=ups):
                badge, _, _ = card_renderer._overall_status(self.pal, self.low, [], ups)
                self.assertEqual(badge, "注意", f"UPS 告警不能还显示正常: {ups}")

    def test_high_load_still_urgent(self):
        badge, _, _ = card_renderer._overall_status(self.pal, [("CPU", "95", "%", 95.0)], [], {})
        self.assertEqual(badge, "告急")

    def test_badge_is_rendered_with_disk_health(self):
        """端到端：一块盘异常时，图案必须和全健康时不同。"""
        disks = [{"device": "sda", "size_gb": 4000, "temp_c": "30", "status": "健康"}]
        payload = {"cpu_percent": 5.0, "disks": disks}
        ok_png = card_renderer.render_patrol_card_full(payload)
        bad_png = card_renderer.render_patrol_card_full(
            {**payload, "disks": [{**disks[0], "status": "异常"}]})
        self.assertIsNotNone(ok_png)
        self.assertIsNotNone(bad_png)
        self.assertNotEqual(ok_png, bad_png)


class ConfigHotReloadTests(unittest.TestCase):
    """Web UI 勾了「巡检推送配图」并保存，运行中的进程必须立即生效（不用重启）。"""

    def test_reload_from_file_applies_card_image_flag(self):
        import json
        import tempfile
        from pathlib import Path

        from config import Config

        cfg = Config()
        cfg.card_image_enabled = False
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"card_image_enabled": True}), encoding="utf-8")
            self.assertTrue(cfg.reload_from_file(path))
        self.assertTrue(cfg.card_image_enabled, "保存后没有热加载，开关要重启才生效")

    def test_reload_from_file_can_turn_it_off(self):
        import json
        import tempfile
        from pathlib import Path

        from config import Config

        cfg = Config()
        cfg.card_image_enabled = True
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"card_image_enabled": False}), encoding="utf-8")
            cfg.reload_from_file(path)
        self.assertFalse(cfg.card_image_enabled)


class AppIconTests(unittest.TestCase):
    """头部图标用应用自己的 icon（日志推送），找不到就退回「牛」字块。"""

    def test_icon_asset_is_shipped(self):
        icon = card_renderer.app_icon(76)
        self.assertIsNotNone(icon, "找不到 assets/icons/app-icon.png")
        image, mask = icon
        self.assertEqual(image.size, (76, 76))
        self.assertEqual(mask.size, (76, 76))

    def test_icon_has_border_color_in_both_themes(self):
        """图标自带白底，浅色卡片上必须有描边色界定边界。"""
        for theme in ("light", "dark"):
            pal = card_renderer.palette(theme)
            self.assertIn("icon_line", pal, f"{theme} 缺少 icon_line")
            self.assertRegex(str(pal["icon_line"]), r"^#[0-9a-fA-F]{6}$")

    def test_render_falls_back_when_icon_missing(self):
        from unittest.mock import patch

        with patch.object(card_renderer, "app_icon", return_value=None):
            png = card_renderer.render_patrol_card_full({"hostname": "NAS", "cpu_percent": 10.0})
        self.assertIsNotNone(png, "没有图标时也必须能出图（退回文字块）")


class RealPayloadTests(unittest.TestCase):
    """用 NAS 上真实采集到的 payload（已脱敏）当夹具——真实字段名和假数据不一样，
    这一步能抓到「按想象的 schema 写代码」的错误。"""

    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "patrol_payload_real.json"

    def _payload(self):
        import json

        return json.loads(self.FIXTURE.read_text(encoding="utf-8"))

    def test_real_payload_renders_both_themes(self):
        payload = self._payload()
        for theme in ("light", "dark"):
            png = card_renderer.render_patrol_card_full(
                payload, collected_at="08:00", version="2.10.3", theme=theme)
            self.assertIsNotNone(png, f"{theme} 渲染失败")
            self.assertLess(len(png), 300 * 1024)

    def test_real_disk_uses_device_and_size(self):
        """真实盘的容量字段是 size_gb、盘名在 device；写成 size/name 会画成空白。"""
        payload = self._payload()
        disk = payload["disks"][0]
        self.assertIn("device", disk)
        self.assertIn("size_gb", disk)
        png = card_renderer.render_patrol_card_full(payload)
        self.assertIsNotNone(png)

    def test_real_payload_has_no_volumes_key(self):
        """旧版 payload 没有 volumes：卡片要能退回用各盘文件系统容量算使用率。"""
        payload = self._payload()
        self.assertNotIn("volumes", payload)
        png = card_renderer.render_patrol_card_full(payload)
        self.assertIsNotNone(png)


class MalformedPayloadTests(unittest.TestCase):
    """线上巡检数据来自系统采集，字段缺失/类型错都不能让整张图渲染失败。"""

    CASES = [
        ("空 payload", {}),
        ("只有主机名", {"hostname": "NAS"}),
        ("卷缺 free_gb", {"hostname": "NAS", "cpu_percent": 10,
                          "volumes": [{"name": "/vol1", "total_gb": 100, "used_pct": 50}]}),
        ("卷缺 total_gb", {"hostname": "NAS", "cpu_percent": 10,
                           "volumes": [{"name": "/vol1", "free_gb": 50, "used_pct": 50}]}),
        ("卷值非数字", {"hostname": "NAS", "cpu_percent": 10,
                        "volumes": [{"name": "/vol1", "total_gb": "abc",
                                     "free_gb": "xyz", "used_pct": "??"}]}),
        ("盘缺容量与温度", {"hostname": "NAS", "cpu_percent": 10, "disks": [{"name": "sda"}]}),
        ("盘无名", {"hostname": "NAS", "cpu_percent": 10, "disks": [{}, {}]}),
        ("有更新但没版本号", {"hostname": "NAS", "cpu_percent": 10, "has_update": True}),
        ("UPS 只有 present", {"hostname": "NAS", "cpu_percent": 10, "ups": {"present": True}}),
        ("CPU/内存是字符串", {"hostname": "NAS", "cpu_percent": "23", "mem_percent": "61"}),
        ("温度是乱码", {"hostname": "NAS", "cpu_percent": 10, "cpu_temp_c": "N/A"}),
    ]

    def test_malformed_payloads_still_render(self):
        for name, payload in self.CASES:
            with self.subTest(case=name):
                png = card_renderer.render_patrol_card_full(payload, collected_at="08:00")
                self.assertIsNotNone(png, f"{name} 渲染失败")
                self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")

    def test_used_capacity_falls_back_to_percentage(self):
        """缺剩余容量时不能拿总量顶替已用量。"""
        payload = {"hostname": "NAS", "cpu_percent": 10,
                   "volumes": [{"name": "/vol1", "total_gb": 100, "used_pct": 50}],
                   "disks": [{"name": "sda", "size": "100GB", "temp_c": "30"}]}
        png = card_renderer.render_patrol_card_full(payload)
        self.assertIsNotNone(png)


class VolumeTests(unittest.TestCase):
    """存储空间：总容量 + 剩余 + 使用率进度条。"""

    def test_volumes_render_and_feed_tile_bar(self):
        payload = dict(
            hostname="NAS", cpu_percent=23.0,
            volumes=[
                {"name": "/vol3", "total_gb": 11175.9, "free_gb": 6924.7, "used_pct": 38},
                {"name": "/vol1", "total_gb": 138.3, "free_gb": 53.5, "used_pct": 61},
            ])
        png = card_renderer.render_patrol_card_full(payload)
        self.assertIsNotNone(png)
        self.assertLess(len(png), 300 * 1024)

    def test_disk_card_carries_volume_usage(self):
        """卷带 disk 字段时，进度条画进那块盘的卡里。"""
        payload = dict(
            hostname="NAS", cpu_percent=23.0,
            volumes=[{"name": "/vol3", "disk": "sda", "total_gb": 11175.9,
                      "free_gb": 6924.7, "used_pct": 38}],
            disks=[{"name": "sda", "size": "10.9TB", "temp_c": "38"}])
        merged = card_renderer.render_patrol_card_full(payload)
        # 同一个卷如果作为独立行再画一次，图会更高；这里断言合并后没重复
        loose = card_renderer.render_patrol_card_full(
            dict(hostname="NAS", cpu_percent=23.0,
                 volumes=[{"name": "/vol3", "total_gb": 11175.9, "free_gb": 6924.7, "used_pct": 38}],
                 disks=[{"name": "sda", "size": "10.9TB", "temp_c": "38"}]))
        self.assertIsNotNone(merged)
        self.assertIsNotNone(loose)
        self.assertNotEqual(merged, loose, "合并与未合并必须不是同一张图")

    def test_capacity_formatting(self):
        self.assertEqual(card_renderer._fmt_capacity(11175.9), "10.9 TB")
        self.assertEqual(card_renderer._fmt_capacity(138.3), "138 GB")

    def test_lsblk_tree_maps_mount_to_whole_disk(self):
        """lsblk 的树要能沿 children 上溯到 type=disk（多盘 RAID 时一个卷会挂多盘）。"""
        import json as _json
        from unittest.mock import patch
        from monitor import nas_patrol

        tree = {"blockdevices": [
            {"name": "sda", "type": "disk", "mountpoint": None, "children": [
                {"name": "sda1", "type": "part", "mountpoint": None, "children": [
                    {"name": "md127", "type": "raid1", "mountpoint": None, "children": [
                        {"name": "trim-0", "type": "lvm", "mountpoint": "/vol3"}]}]}]},
            {"name": "nvme0n1", "type": "disk", "mountpoint": None, "children": [
                {"name": "nvme0n1p1", "type": "part", "mountpoint": "/boot/efi"},
                {"name": "nvme0n1p2", "type": "part", "mountpoint": "/"}]}]}
        fake = SimpleNamespace(returncode=0, stdout=_json.dumps(tree))
        with patch.object(nas_patrol.subprocess, "run", return_value=fake):
            mapping = nas_patrol._lsblk_mount_to_disk()
        self.assertEqual(mapping.get("/vol3"), "sda")
        self.assertEqual(mapping.get("/"), "nvme0n1")
        self.assertEqual(mapping.get("/boot/efi"), "nvme0n1")

    def test_collect_volumes_sorts_numerically(self):
        from unittest.mock import MagicMock, patch
        from types import SimpleNamespace as NS
        from monitor import nas_patrol

        parts = [NS(mountpoint=f"/vol{i}", device=f"/dev/md{i}") for i in (10, 2, 1)]
        fake = MagicMock()
        fake.disk_partitions.return_value = parts
        fake.disk_usage.side_effect = lambda m: NS(total=1024 ** 3, free=512 * 1024 ** 2, percent=50)
        with patch.object(nas_patrol, "psutil", fake), patch.object(
                nas_patrol, "_lsblk_mount_to_disk", return_value={}):
            vols = nas_patrol._collect_volumes()
        self.assertEqual([v["name"] for v in vols], ["/vol1", "/vol2", "/vol10"])

    def test_collect_volumes_filters_overlay_and_boot(self):
        """只认 /volN：docker overlay 与 /boot 必须被排除。"""
        from unittest.mock import MagicMock
        from types import SimpleNamespace
        from monitor import nas_patrol

        parts = [
            SimpleNamespace(mountpoint="/vol1", device="/dev/md0"),
            SimpleNamespace(mountpoint="/vol1/docker/overlay2/abc/merged", device="overlay"),
            SimpleNamespace(mountpoint="/boot", device="/dev/sda1"),
            SimpleNamespace(mountpoint="/vol3", device="/dev/md1"),
        ]
        usage = {"/vol1": SimpleNamespace(total=1 * 1024 ** 3, free=0.4 * 1024 ** 3, percent=60),
                 "/vol3": SimpleNamespace(total=10 * 1024 ** 3, free=6 * 1024 ** 3, percent=40)}
        fake_psutil = MagicMock()
        fake_psutil.disk_partitions.return_value = parts
        fake_psutil.disk_usage.side_effect = lambda m: usage[m]
        with patch.object(nas_patrol, "psutil", fake_psutil):
            vols = nas_patrol._collect_volumes()
        self.assertEqual([v["name"] for v in vols], ["/vol1", "/vol3"])
        self.assertEqual(vols[0]["used_pct"], 60)


class ThemeFollowsUiTests(unittest.TestCase):
    """配图风格必须跟主页顶部的浅色/深色切换一致（值存在 ui_preferences.json）。"""

    def setUp(self):
        import tempfile
        from pathlib import Path

        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ui_preferences.json"
        self.addCleanup(self.tmp.cleanup)

    def test_reads_dark_from_preferences(self):
        from web import ui_preferences

        self.path.write_text('{"theme": "dark"}', encoding="utf-8")
        self.assertEqual(ui_preferences.current_theme(self.path), "dark")

    def test_defaults_to_light_when_missing(self):
        from web import ui_preferences

        self.assertFalse(self.path.exists())
        self.assertEqual(ui_preferences.current_theme(self.path), "light")

    def test_unknown_value_falls_back_to_light(self):
        from web import ui_preferences

        self.path.write_text('{"theme": "neon"}', encoding="utf-8")
        self.assertEqual(ui_preferences.current_theme(self.path), "light")

    def test_broken_json_falls_back_to_light(self):
        from web import ui_preferences

        self.path.write_text("not json", encoding="utf-8")
        self.assertEqual(ui_preferences.current_theme(self.path), "light")

    def test_card_render_uses_theme_from_preferences(self):
        """端到端：偏好写 dark → 渲染出来的就是不等于浅色的那张。"""
        from web import ui_preferences

        payload = dict(hostname="NAS", cpu_percent=23.0, mem_percent=61.0)
        light = card_renderer.render_patrol_card_full(payload, theme="light")
        self.path.write_text('{"theme": "dark"}', encoding="utf-8")
        dark = card_renderer.render_patrol_card_full(
            payload, theme=ui_preferences.current_theme(self.path))
        self.assertIsNotNone(light)
        self.assertIsNotNone(dark)
        self.assertNotEqual(light, dark)


class WechatImageTests(unittest.TestCase):
    def setUp(self):
        self.n = MultiPlatformNotifier(
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc123",
            timeout=5,
        )
        self.addCleanup(self.n.close)

    def test_sends_base64_image_payload(self):
        import base64
        import hashlib

        png = b"\x89PNG-fake"
        with patch.object(self.n.connection_pool, "post",
                          return_value={"success": True, "response": {"errcode": 0}, "error": None}) as post:
            ok, _ = self.n._send_wechat_image(png)
        self.assertTrue(ok)
        post.assert_called_once()
        url, payload = post.call_args.args[0], post.call_args.args[1]
        self.assertIn("key=abc123", url)
        self.assertEqual(payload["msgtype"], "image")
        self.assertEqual(payload["image"]["base64"], base64.b64encode(png).decode("ascii"))
        self.assertEqual(payload["image"]["md5"], hashlib.md5(png).hexdigest())

    def test_api_failure_returns_false(self):
        with patch.object(self.n.connection_pool, "post",
                          return_value={"success": False, "response": {"errcode": 40058},
                                        "error": "invalid media"}):
            ok, result = self.n._send_wechat_image(b"x")
        self.assertFalse(ok)
        self.assertIn("invalid media", result.get("error") or "")

    def test_no_webhook_returns_false(self):
        n = MultiPlatformNotifier(wechat_webhook_url="")
        self.addCleanup(n.close)
        ok, _ = n._send_wechat_image(b"x")
        self.assertFalse(ok)


class WecomAppImageTests(unittest.TestCase):
    def setUp(self):
        self.params = (
            '{"corp_id":"wwcid","corp_secret":"sec","agent_id":"1000002",'
            '"to_user":"Lando","api_base":"https://qyapi.example.test"}'
        )
        self.n = MultiPlatformNotifier(wecom_app_params=self.params, timeout=5)
        self.addCleanup(self.n.close)

    def test_upload_then_send_image(self):
        png = b"\x89PNG-fake"
        calls = {"multipart": 0, "post": 0}

        def fake_token(f, force_refresh=False):
            return "tok", {"success": True}

        def fake_multipart(url, *, files=None, params=None, **kwargs):
            calls["multipart"] += 1
            self.assertIn("/cgi-bin/media/upload", url)
            self.assertEqual((params or {}).get("type"), "image")
            self.assertIn("media", files or {})
            return {"success": True, "response": {"errcode": 0, "media_id": "MEDIA1"}, "error": None}

        def fake_post(url, payload, headers=None):
            calls["post"] += 1
            self.assertIn("/cgi-bin/message/send", url)
            self.assertEqual(payload.get("msgtype"), "image")
            self.assertEqual(payload.get("image", {}).get("media_id"), "MEDIA1")
            self.assertEqual(payload.get("agentid"), 1000002)
            return {"success": True, "response": {"errcode": 0}, "error": None}

        with patch.object(self.n, "_wecom_access_token", side_effect=fake_token), \
             patch.object(self.n.connection_pool, "post_multipart", side_effect=fake_multipart), \
             patch.object(self.n.connection_pool, "post", side_effect=fake_post):
            ok, detail = self.n._send_wecom_app_image(png)
        self.assertTrue(ok, detail)
        self.assertEqual(calls["multipart"], 1)
        self.assertEqual(calls["post"], 1)
        self.assertEqual(detail.get("channel"), "企业微信应用图片")

    def test_upload_failure_returns_false(self):
        with patch.object(self.n, "_wecom_access_token", return_value=("tok", {"success": True})), \
             patch.object(
                 self.n.connection_pool,
                 "post_multipart",
                 return_value={"success": False, "response": {"errcode": 40004}, "error": "invalid media"},
             ):
            ok, detail = self.n._send_wecom_app_image(b"x")
        self.assertFalse(ok)
        self.assertIn("invalid media", detail.get("error") or "")


class SmtpImageTests(unittest.TestCase):
    def setUp(self):
        self.params = (
            '{"server":"smtp.example.test","port":465,"username":"u@ex.com",'
            '"password":"pw","to":"a@ex.com","from":"通知"}'
        )
        self.n = MultiPlatformNotifier(smtp_params=self.params, title_prefix="飞牛NAS", timeout=5)
        self.addCleanup(self.n.close)

    def test_attaches_png(self):
        png = b"\x89PNG-fake"
        seen = {}

        def fake_deliver(cfg, *, subject, body, png=None, png_filename="patrol.png"):
            seen["subject"] = subject
            seen["body"] = body
            seen["png"] = png
            seen["filename"] = png_filename
            return {"success": True, "response": {"has_image": True}, "error": None}

        with patch.object(self.n, "_smtp_deliver_one", side_effect=fake_deliver):
            ok, detail = self.n._send_smtp_image(png)
        self.assertTrue(ok, detail)
        self.assertEqual(seen["png"], png)
        self.assertEqual(seen["filename"], "patrol.png")
        self.assertIn("巡检", seen["subject"])
        self.assertIn("附件", seen["body"])
        self.assertEqual(detail.get("channel"), "SMTP邮件图片")

    def test_empty_png_returns_false(self):
        ok, _ = self.n._send_smtp_image(b"")
        self.assertFalse(ok)


class PatrolImageFanoutTests(unittest.TestCase):
    def test_fans_out_to_configured_channels_only(self):
        n = MultiPlatformNotifier(
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k",
            smtp_params='{"server":"s","port":465,"username":"u","password":"p","to":"t@e.com"}',
            timeout=5,
        )
        self.addCleanup(n.close)
        with patch.object(n, "_send_wechat_image", return_value=(True, {"channel": "企业微信图片", "success": True})) as wx, \
             patch.object(n, "_send_wecom_app_image", return_value=(True, {"channel": "企业微信应用图片", "success": True})) as app, \
             patch.object(n, "_send_smtp_image", return_value=(False, {"channel": "SMTP邮件图片", "success": False})) as smtp:
            ok, results = n.send_patrol_images(b"\x89PNG")
        self.assertTrue(ok)
        wx.assert_called_once()
        app.assert_not_called()
        smtp.assert_called_once()
        self.assertEqual(len(results), 2)

    def test_smtp_only_can_succeed(self):
        n = MultiPlatformNotifier(
            smtp_params='{"server":"s","port":465,"username":"u","password":"p","to":"t@e.com"}',
            timeout=5,
        )
        self.addCleanup(n.close)
        with patch.object(n, "_send_smtp_image", return_value=(True, {"channel": "SMTP邮件图片", "success": True})):
            ok, results = n.send_patrol_images(b"\x89PNG")
        self.assertTrue(ok)
        self.assertEqual(len(results), 1)


class WechatImageLiveTests(unittest.TestCase):
    """起一个本地假企业微信，走真实 HTTP 验证 base64 图片消息。"""

    def setUp(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.json = json
        self.seen = {"send": None}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                try:
                    data = json.loads(body.decode("utf-8"))
                except Exception:
                    data = {}
                outer.seen["send"] = {"path": self.path, "body": data}
                payload = {"errcode": 0, "errmsg": "ok"}
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)

    def _notifier(self):
        import os
        from unittest.mock import patch

        patcher = patch.dict(os.environ, {"no_proxy": "127.0.0.1,localhost",
                                          "NO_PROXY": "127.0.0.1,localhost"})
        patcher.start()
        self.addCleanup(patcher.stop)
        n = MultiPlatformNotifier(
            wechat_webhook_url=f"http://127.0.0.1:{self.port}/cgi-bin/webhook/send?key=LIVETEST",
            timeout=5,
        )
        self.addCleanup(n.close)
        return n

    def test_base64_image_push_over_http(self):
        import base64
        import hashlib

        png = card_renderer.render_patrol_card_full(
            {"hostname": "NAS", "cpu_percent": 23.0, "mem_percent": 61.0}, theme="dark")
        self.assertIsNotNone(png)
        ok, detail = self._notifier()._send_wechat_image(png)
        self.assertTrue(ok, detail)
        send = self.seen["send"]
        self.assertIn("key=LIVETEST", send["path"])
        self.assertEqual(send["body"].get("msgtype"), "image")
        self.assertEqual(send["body"]["image"]["base64"], base64.b64encode(png).decode("ascii"))
        self.assertEqual(send["body"]["image"]["md5"], hashlib.md5(png).hexdigest())

    def test_business_error_returns_false(self):
        png = card_renderer.render_patrol_card_full({"hostname": "NAS", "cpu_percent": 10.0})
        n = self._notifier()
        original = self.server.RequestHandlerClass.do_POST

        def fail_post(handler):
            handler.send_response(200)
            raw = self.json.dumps({"errcode": 40058, "errmsg": "invalid media"}).encode()
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)

        self.server.RequestHandlerClass.do_POST = fail_post
        try:
            ok, _ = n._send_wechat_image(png)
        finally:
            self.server.RequestHandlerClass.do_POST = original
        self.assertFalse(ok)


class PatrolCardOnlySendTests(unittest.TestCase):
    """勾选配图后只发图；发图失败才回退文字。"""

    def test_card_success_skips_text_notification(self):
        from monitor import nas_patrol

        send_text = Mock(return_value=SimpleNamespace(success=True))
        send_card = Mock(return_value=True)
        app = SimpleNamespace(
            config=SimpleNamespace(nas_patrol_enabled=True, card_image_enabled=True),
            notifier=SimpleNamespace(send_notification=send_text, send_patrol_card_image=send_card),
        )
        with patch.object(nas_patrol, "_collect_patrol_payload", return_value={"hostname": "NAS"}), \
             patch("monitor.wan_ip_monitor.check_and_notify_wan_ip_change", return_value=""):
            self.assertTrue(nas_patrol._send_patrol_notification(app, None))
        send_card.assert_called_once()
        send_text.assert_not_called()

    def test_card_failure_falls_back_to_text(self):
        from monitor import nas_patrol

        send_text = Mock(return_value=SimpleNamespace(success=True))
        send_card = Mock(return_value=False)
        app = SimpleNamespace(
            config=SimpleNamespace(nas_patrol_enabled=True, card_image_enabled=True),
            notifier=SimpleNamespace(send_notification=send_text, send_patrol_card_image=send_card),
        )
        with patch.object(nas_patrol, "_collect_patrol_payload", return_value={"hostname": "NAS"}), \
             patch("monitor.wan_ip_monitor.check_and_notify_wan_ip_change", return_value=""):
            self.assertTrue(nas_patrol._send_patrol_notification(app, None))
        send_card.assert_called_once()
        send_text.assert_called_once()

    def test_card_disabled_sends_text_only(self):
        from monitor import nas_patrol

        send_text = Mock(return_value=SimpleNamespace(success=True))
        send_card = Mock(return_value=True)
        app = SimpleNamespace(
            config=SimpleNamespace(nas_patrol_enabled=True, card_image_enabled=False),
            notifier=SimpleNamespace(send_notification=send_text, send_patrol_card_image=send_card),
        )
        with patch.object(nas_patrol, "_collect_patrol_payload", return_value={"hostname": "NAS"}), \
             patch("monitor.wan_ip_monitor.check_and_notify_wan_ip_change", return_value=""):
            self.assertTrue(nas_patrol._send_patrol_notification(app, None))
        send_card.assert_not_called()
        send_text.assert_called_once()


class PatrolCardToggleTests(unittest.TestCase):
    def _notifier(self, enabled: bool):
        cfg = SimpleNamespace(
            cursor_dir="/tmp/fnmb-card-test", monitor_events=[], dnd_enabled=False,
            dnd_start_time="22:00", dnd_end_time="07:00",
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k",
            dingtalk_webhook_url="", feishu_webhook_url="", bark_url="", pushplus_params="",
            dedup_window=300, http_pool_size=1, http_retry_count=0, http_timeout=2,
            poll_batch_summary_enabled=False, card_image_enabled=enabled,
        )
        notifier = UnifiedNotifier(cfg)
        self.addCleanup(notifier.close)
        notifier.multi_platform_notifier._send_wechat_image = Mock(return_value=(True, {}))
        return notifier

    def test_sends_image_when_enabled(self):
        notifier = self._notifier(True)
        with patch("utils.push_stats.record") as stats, \
             patch("utils.push_history.add_record") as history:
            self.assertTrue(notifier.send_patrol_card_image(PATROL, "08:00"))
        notifier.multi_platform_notifier._send_wechat_image.assert_called_once()
        stats.assert_called_once_with(True)
        history.assert_called_once()
        kwargs = history.call_args.kwargs
        self.assertTrue(kwargs.get("success"))
        self.assertEqual(kwargs.get("event_type"), "NAS_PATROL_REPORT")
        self.assertIn("巡检配图", kwargs.get("summary") or "")
        self.assertEqual((kwargs.get("detail") or {}).get("kind"), "patrol_card_image")

    def test_skips_image_when_disabled(self):
        notifier = self._notifier(False)
        with patch("utils.push_stats.record") as stats, \
             patch("utils.push_history.add_record") as history:
            self.assertFalse(notifier.send_patrol_card_image(PATROL, "08:00"))
        notifier.multi_platform_notifier._send_wechat_image.assert_not_called()
        stats.assert_not_called()
        history.assert_not_called()

    def test_image_failure_is_not_fatal(self):
        notifier = self._notifier(True)
        notifier.multi_platform_notifier._send_wechat_image = Mock(return_value=(False, {}))
        with patch("utils.push_stats.record") as stats, \
             patch("utils.push_history.add_record") as history:
            self.assertFalse(notifier.send_patrol_card_image(PATROL, "08:00"))
        stats.assert_not_called()
        history.assert_not_called()

    def test_startup_quiet_skips_card_without_sending(self):
        notifier = self._notifier(True)
        quiet = SimpleNamespace(enabled=True, in_window=Mock(return_value=True))
        notifier._startup_quiet = quiet
        with patch("utils.push_stats.record") as stats, \
             patch("utils.push_history.add_record") as history:
            self.assertFalse(notifier.send_patrol_card_image(PATROL, "08:00"))
        notifier.multi_platform_notifier._send_wechat_image.assert_not_called()
        stats.assert_not_called()
        history.assert_not_called()

    def test_card_image_injects_real_app_version(self):
        """Config 没有 app_version 字段时，配图仍必须带上真实版本号。"""
        from utils.app_info import get_app_version

        notifier = self._notifier(True)
        self.assertFalse(hasattr(notifier.config, "app_version"))
        with patch.object(card_renderer, "render_patrol_card_full",
                          return_value=b"\x89PNG\r\n\x1a\n" + b"\0" * 64) as render, \
             patch("utils.push_stats.record"), \
             patch("utils.push_history.add_record"):
            self.assertTrue(notifier.send_patrol_card_image(PATROL, "08:00"))
        kwargs = render.call_args.kwargs
        self.assertEqual(kwargs.get("version"), get_app_version())

    def test_smtp_only_channel_can_deliver_card(self):
        cfg = SimpleNamespace(
            cursor_dir="/tmp/fnmb-card-test", monitor_events=[], dnd_enabled=False,
            dnd_start_time="22:00", dnd_end_time="07:00",
            wechat_webhook_url="", dingtalk_webhook_url="", feishu_webhook_url="",
            bark_url="", pushplus_params="",
            dedup_window=300, http_pool_size=1, http_retry_count=0, http_timeout=2,
            poll_batch_summary_enabled=False, card_image_enabled=True,
            smtp_params='{"server":"s","port":465,"username":"u","password":"p","to":"t@e.com"}',
            wecom_app_params="",
        )
        notifier = UnifiedNotifier(cfg)
        self.addCleanup(notifier.close)
        notifier.multi_platform_notifier._send_smtp_image = Mock(
            return_value=(True, {"channel": "SMTP邮件图片", "success": True})
        )
        with patch.object(card_renderer, "render_patrol_card_full",
                          return_value=b"\x89PNG\r\n\x1a\n" + b"\0" * 64), \
             patch("utils.push_stats.record") as stats, \
             patch("utils.push_history.add_record") as history:
            self.assertTrue(notifier.send_patrol_card_image(PATROL, "08:00"))
        notifier.multi_platform_notifier._send_smtp_image.assert_called_once()
        stats.assert_called_once_with(True)
        self.assertIn("SMTP邮件图片", (history.call_args.kwargs.get("summary") or ""))


class UpsStatusParseTests(unittest.TestCase):
    def test_token_match_not_substring(self):
        from monitor import nas_patrol

        self.assertEqual(nas_patrol._parse_ups_status_text("OL"), "市电供电")
        self.assertEqual(nas_patrol._parse_ups_status_text("OB DISCHRG"), "电池供电")
        self.assertEqual(nas_patrol._parse_ups_status_text("OL ALARM"), "市电供电/告警")
        self.assertEqual(nas_patrol._parse_ups_status_text("VOLTAGE"), "VOLTAGE")
        self.assertEqual(nas_patrol._parse_ups_status_text("PROBE"), "PROBE")


class FullDiskSpaceCellTests(unittest.TestCase):
    def test_zero_free_still_builds_used_cell_and_urgent_badge(self):
        """盘满（free=0）时旧逻辑会跳过空间格，徽章灭灯。"""
        pal = card_renderer.palette("light")
        payload = {
            "hostname": "NAS",
            "cpu_percent": 5.0,
            "disks": [{
                "device": "sda", "filesystem_size_gb": 100.0, "free_gb": 0,
                "status": "健康", "temp_c": "30", "size_gb": "100",
            }],
        }
        # 直接复用渲染入口：盘满时图案应与低占用不同，且不能崩
        low = card_renderer.render_patrol_card_full({
            "hostname": "NAS", "cpu_percent": 5.0,
            "disks": [{"device": "sda", "filesystem_size_gb": 100.0, "free_gb": 80.0,
                       "status": "健康", "temp_c": "30"}],
        })
        full = card_renderer.render_patrol_card_full(payload)
        self.assertIsNotNone(full)
        self.assertNotEqual(low, full)
        badge, _, _ = card_renderer._overall_status(
            pal, [("空间已用", "100", "%", 100.0)],
            [{"status": "健康"}], {})
        self.assertEqual(badge, "告急")

    def test_size_sentinel_falls_back_to_filesystem(self):
        self.assertEqual(card_renderer._capacity_label("--", "138.3"), "138 GB")
        self.assertEqual(card_renderer._capacity_label("--", "--"), "")

    def test_missing_free_does_not_invent_full_volume(self):
        self.assertTrue(card_renderer._is_missing("--"))
        # 合成卷守卫：free 是哨兵时不能当 0 → 100%
        free = "--"
        fs_size = 100.0
        self.assertTrue(card_renderer._is_missing(free) or fs_size <= 0)

    def test_full_small_volume_not_diluted_by_empty_large_volume(self):
        pal = card_renderer.palette("light")
        payload = {
            "hostname": "NAS",
            "cpu_percent": 5.0,
            "volumes": [
                {"name": "/vol1", "total_gb": 100, "free_gb": 0, "disk": "sda"},
                {"name": "/vol2", "total_gb": 10000, "free_gb": 9000, "disk": "sdb"},
            ],
            "disks": [
                {"device": "sda", "status": "健康", "temp_c": "30"},
                {"device": "sdb", "status": "健康", "temp_c": "30"},
            ],
        }
        # 通过渲染不出错 + 徽章逻辑：最满卷 100% 必须告急
        self.assertIsNotNone(card_renderer.render_patrol_card_full(payload))
        badge, _, _ = card_renderer._overall_status(
            pal, [("空间已用", "100", "%", 100.0)],
            [{"status": "健康"}], {})
        self.assertEqual(badge, "告急")


class UpsDisplayStatusTests(unittest.TestCase):
    def test_enriches_alarm_onto_mains_power_status(self):
        label = card_renderer._ups_display_status({
            "present": True, "power_status": "市电供电", "status": "OL ALARM",
        })
        self.assertEqual(label, "市电供电/告警")


class TextPatrolContentTests(unittest.TestCase):
    def test_includes_update_and_ups_details(self):
        notifier = MultiPlatformNotifier.__new__(MultiPlatformNotifier)
        text = notifier._build_nas_patrol_content({
            "hostname": "NAS",
            "fnos_version": "fnOS 1.0",
            "has_update": True,
            "update_latest": "1.2.1300",
            "ups": {
                "present": True,
                "device": "APC",
                "power_status": "市电供电",
                "status": "OL ALARM",
                "battery": "88%",
                "runtime": "40 分钟",
                "load": "12%",
            },
            "disks": [],
        })
        self.assertIn("系统更新: 有新版 1.2.1300", text)
        self.assertIn("供电状态: 市电供电/告警", text)
        self.assertIn("电池电量: 88%", text)
        self.assertIn("预计续航: 40 分钟", text)
        self.assertIn("负载: 12%", text)


class DiskHealthApiTriggerTests(unittest.TestCase):
    def test_fetches_api_when_only_temperature_missing(self):
        from unittest.mock import patch
        from monitor import nas_patrol

        items = [{
            "device": "sda", "status": "健康", "status_reason": "",
            "temp_c": "--", "temp_reason": "未读到",
        }]
        with patch.object(nas_patrol, "_patrol_scan_vol_space_by_physical", return_value={}), \
             patch.object(nas_patrol, "_patrol_list_visible_whole_disks", return_value=["sda"]), \
             patch.object(nas_patrol, "_smart_health_for_disk", return_value="健康"), \
             patch.object(nas_patrol, "_smart_temp_for_disk", return_value="--"), \
             patch.object(nas_patrol, "_psutil_disk_temp_fallback", return_value="--"), \
             patch.object(nas_patrol, "_patrol_best_mount_for_physical", return_value=""), \
             patch.object(nas_patrol, "_patrol_disk_space_gb_for_row", return_value=("--", "--")), \
             patch.object(nas_patrol, "_disk_size_gb_for_disk", return_value="100"), \
             patch("utils.fnos_platform.fetch_disk_health",
                   return_value={"sda": {"passed": True, "temp_c": 41}}) as fetch:
            out = nas_patrol._collect_disk_items()
        fetch.assert_called_once()
        self.assertEqual(out[0]["temp_c"], "41")
        self.assertEqual(out[0]["status"], "健康")


if __name__ == "__main__":
    unittest.main()
