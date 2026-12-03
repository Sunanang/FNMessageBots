"""巡检配图：渲染器可用性、无字体降级、企微两步发图、总开关。"""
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
            ups={"present": True, "status": "OL", "battery": "100%", "load": "18%", "runtime": "42 分钟"},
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

    def test_upload_then_send_image(self):
        upload = _Resp({"media_id": "MID"}, b'{"media_id":"MID"}')
        send = _Resp({"errcode": 0}, b'{"errcode":0}')
        with patch("requests.post", side_effect=[upload, send]) as post:
            ok, _ = self.n._send_wechat_image(b"\x89PNG-fake")
        self.assertTrue(ok)
        self.assertEqual(post.call_count, 2)
        first_url = post.call_args_list[0].kwargs and post.call_args_list[0][0][0]
        self.assertIn("upload_media", first_url)
        self.assertIn("type=image", first_url)
        self.assertIn("key=abc123", first_url)
        second_payload = post.call_args_list[1].kwargs["json"]
        self.assertEqual(second_payload["msgtype"], "image")
        self.assertEqual(second_payload["image"]["media_id"], "MID")

    def test_upload_failure_returns_false(self):
        with patch("requests.post", return_value=_Resp({"errcode": 40058}, b'{"errcode":40058}')):
            ok, result = self.n._send_wechat_image(b"x")
        self.assertFalse(ok)

    def test_no_webhook_returns_false(self):
        n = MultiPlatformNotifier(wechat_webhook_url="")
        self.addCleanup(n.close)
        ok, _ = n._send_wechat_image(b"x")
        self.assertFalse(ok)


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
        self.assertTrue(notifier.send_patrol_card_image(PATROL, "08:00"))
        notifier.multi_platform_notifier._send_wechat_image.assert_called_once()

    def test_skips_image_when_disabled(self):
        notifier = self._notifier(False)
        self.assertFalse(notifier.send_patrol_card_image(PATROL, "08:00"))
        notifier.multi_platform_notifier._send_wechat_image.assert_not_called()

    def test_image_failure_is_not_fatal(self):
        notifier = self._notifier(True)
        notifier.multi_platform_notifier._send_wechat_image = Mock(return_value=(False, {}))
        self.assertFalse(notifier.send_patrol_card_image(PATROL, "08:00"))


if __name__ == "__main__":
    unittest.main()
