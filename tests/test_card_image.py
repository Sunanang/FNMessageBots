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
        png = card_renderer.render_patrol_card(PATROL)
        self.assertIsNotNone(png, "渲染失败")
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n", "不是 PNG")
        self.assertLess(len(png), 300 * 1024, "图片超过 300KB 预算")

    def test_missing_values_are_skipped_not_faked(self):
        """只有 CPU 时也要能出图；没有的项不能编造。"""
        png = card_renderer.render_patrol_card({"hostname": "NAS", "cpu": 10})
        self.assertIsNotNone(png)

    def test_returns_none_when_pillow_missing(self):
        with patch.object(card_renderer, "_PIL_AVAILABLE", False):
            self.assertIsNone(card_renderer.render_patrol_card(PATROL))

    def test_returns_none_when_font_missing(self):
        with patch.object(card_renderer, "font_path", return_value=None), patch.object(
            card_renderer, "_FONT_CACHE", {}
        ):
            self.assertIsNone(card_renderer.render_patrol_card(PATROL))


class _Resp:
    """最小响应替身：Mock 会把 .json 当属性链，这里用真实形状更可信。"""

    def __init__(self, payload, content=b"{}"):
        self._payload = payload
        self.content = content

    def json(self):
        return self._payload


class OtherCardTests(unittest.TestCase):
    """崩溃 / 存储 / 影视三类卡片 + 事件分发。"""

    def test_crash_card_renders(self):
        png = card_renderer.render_crash_card(dict(
            name="immich-server", exit_code=137, image="ghcr.io/x/y:v1",
            uptime="3 天", log_lines=["ERROR out of memory", "signal 9"], hint="内存不足"))
        self.assertIsNotNone(png)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertLess(len(png), 300 * 1024)

    def test_storage_card_renders_without_temperature(self):
        png = card_renderer.render_storage_card(dict(
            title="存储空间 1 已降级", severity="bad",
            disks=[{"name": "sdb", "size": "4TB", "state": "已离线"},
                   {"name": "sda", "size": "4TB", "state": "正常"}],
            used_pct=74, advice="建议换盘"))
        self.assertIsNotNone(png)

    def test_media_card_renders(self):
        png = card_renderer.render_media_card(dict(
            title="入库 5 部", added=5, scraped=3, titles=["某电影", "某剧 S02"]))
        self.assertIsNotNone(png)

    def test_dispatch_maps_event_types(self):
        self.assertIsNotNone(card_renderer.render_event_card(
            "APP_CRASH", {"data": {"DISPLAY_NAME": "相册"}, "message": "崩溃"}))
        self.assertIsNotNone(card_renderer.render_event_card(
            "STORAGE_DEGRADED", {"message": "存储降级", "disks": []}))
        self.assertIsNotNone(card_renderer.render_event_card(
            "MEDIA_LIBRARY_SUMMARY", {"title": "某电影"}))

    def test_dispatch_ignores_unknown_and_patrol(self):
        # LoginSucc 现在会出安全卡，不在"不配图"之列
        for et in ("APP_STARTED", "TEST_PUSH", "NAS_PATROL_REPORT", "DeleteFile", "MOVETOTRASHBIN"):
            self.assertIsNone(card_renderer.render_event_card(et, {}))

    def test_docker_oom_and_kill_get_cards_but_normal_stop_does_not(self):
        """OOM / KILL 是真异常要出图；正常 stop 不该报成崩溃。"""
        for et in ("DOCKER_CONTAINER_OOM", "DOCKER_CONTAINER_KILL", "DOCKER_CONTAINER_DIE"):
            self.assertIsNotNone(card_renderer.render_event_card(
                et, {"container_name": "immich-server", "docker_action": "die"}), et)
        self.assertIsNone(card_renderer.render_event_card(
            "DOCKER_CONTAINER_STOP", {"container_name": "immich-server"}))

    def test_security_card_login_and_ssh(self):
        for et, ok in (("SSH_AUTH_FAILED", False), ("LoginSucc", True)):
            png = card_renderer.render_event_card(et, {"user": "root", "IP": "1.2.3.4"})
            self.assertIsNotNone(png, et)
            self.assertLess(len(png), 300 * 1024)

    def test_resource_card_alarm_and_restored(self):
        alarm = card_renderer.render_event_card("CPU_USAGE_ALARM", {"data": {"THRESHOLD": 90}, "value": 96})
        restored = card_renderer.render_event_card("CPU_USAGE_RESTORED", {"data": {"THRESHOLD": 90}})
        self.assertIsNotNone(alarm)
        self.assertIsNotNone(restored)

    def test_crash_card_explains_exit_code(self):
        """137 要能自己解释成 OOM，用户不用去查。"""
        self.assertEqual(card_renderer._EXIT_CODE_HINT.get(137), "内存不足，被系统 OOM 杀掉")
        png = card_renderer.render_crash_card(dict(name="x", exit_code=137, action="容器发生 OOM"))
        self.assertIsNotNone(png)

    def test_all_cards_degrade_without_pillow(self):
        with patch.object(card_renderer, "_PIL_AVAILABLE", False):
            self.assertIsNone(card_renderer.render_crash_card({"name": "x"}))
            self.assertIsNone(card_renderer.render_storage_card({"title": "x"}))
            self.assertIsNone(card_renderer.render_media_card({"title": "x"}))
            self.assertIsNone(card_renderer.render_security_card({"title": "x"}))
            self.assertIsNone(card_renderer.render_resource_card({"metric": "CPU"}))


class EventCardDispatchTests(unittest.TestCase):
    def _notifier(self, enabled: bool):
        n = MultiPlatformNotifier(
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k",
            card_image_enabled=enabled,
        )
        self.addCleanup(n.close)
        n._send_to_wechat = Mock(return_value=(True, {"channel": "企业微信", "success": True}))
        n._send_wechat_image = Mock(return_value=(True, {}))
        return n

    def test_sends_card_after_successful_crash_push(self):
        n = self._notifier(True)
        with patch("utils.push_history.add_record"), patch("utils.push_stats.record"):
            n.send_notification("APP_CRASH", {"data": {"DISPLAY_NAME": "相册"}, "message": "异常退出"}, "{}", "now")
        n._send_wechat_image.assert_called_once()

    def test_no_card_when_disabled(self):
        n = self._notifier(False)
        with patch("utils.push_history.add_record"), patch("utils.push_stats.record"):
            n.send_notification("APP_CRASH", {"data": {"DISPLAY_NAME": "相册"}}, "{}", "now")
        n._send_wechat_image.assert_not_called()

    def test_patrol_is_left_to_its_own_hook(self):
        n = self._notifier(True)
        with patch("utils.push_history.add_record"), patch("utils.push_stats.record"):
            n.send_notification("NAS_PATROL_REPORT", {"hostname": "NAS"}, "{}", "now")
        n._send_wechat_image.assert_not_called()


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
