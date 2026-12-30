"""飞书请求体模板：只使用临时配置和模拟的通知接口。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from config import Config
from notifier.channel_params import render_webhook_request
from notifier.connection_pool import ConnectionPool
from notifier.multi_platform_notifier import MultiPlatformMessage, MultiPlatformNotifier
from notifier.unified_notifier import UnifiedNotifier
from web import ui_app
from web.auth_service import apply_new_password


URL = "https://example.invalid/hook"
TEMPLATE = '{"msg_type":"text","content":{"text":"[NAS] {text}"}}'


class FeishuTemplateTests(unittest.TestCase):
    def setUp(self):
        timer = patch.object(MultiPlatformNotifier, "_start_merge_timer")
        timer.start()
        self.addCleanup(timer.stop)
        sender = patch.object(ConnectionPool, "post", return_value={"success": True, "response": {"code": 0}})
        self.post = sender.start()
        self.addCleanup(sender.stop)

    def notifier(self, template):
        notifier = MultiPlatformNotifier(feishu_webhook_url=URL, feishu_payload_template=template)
        self.addCleanup(notifier.close)
        return notifier

    def test_blank_template_preserves_default_and_business_checks(self):
        notifier = self.notifier("  \n")
        for content in ("正文", ""):
            msg = MultiPlatformMessage("标题", content)
            self.assertTrue(notifier._send_to_feishu(msg)[0])
            self.post.assert_called_with(URL, msg.to_feishu_format())

        notifier = self.notifier(TEMPLATE)
        msg = MultiPlatformMessage("标题")
        for field in ("code", "StatusCode"):
            for value in (0, 19001):
                self.post.return_value = {"success": True, "response": {field: value}}
                self.assertEqual(notifier._send_to_feishu(msg)[0], value == 0)
                self.post.assert_called_with(URL, {"msg_type": "text", "content": {"text": "[NAS] 标题"}})

    def test_card_keeps_keys_and_types_and_expands_only_once(self):
        template = {
            "msg_type": "interactive",
            "card": {"{title}": ["{title}", "{content}", "{text}", "{time}", "{unknown}", True, 2, None]},
        }
        notifier = self.notifier(json.dumps(template))
        with patch("notifier.multi_platform_notifier.display_now_str", return_value="12:30"):
            for title in ('"标题" {content}', "第二条"):
                msg = MultiPlatformMessage(title, '正文\n\\1 {time} | "test"')
                self.assertTrue(notifier._send_to_feishu(msg)[0])
                card = self.post.call_args.args[1]["card"]
                self.assertEqual(card, {"{title}": [
                    title, msg.content, msg.merged_plain_text(), "12:30", "{unknown}", True, 2, None,
                ]})
                req, err = render_webhook_request({"url": URL}, msg.webhook_values())
                self.assertFalse(err)
                self.assertEqual(json.loads(req["body"]), {"title": title, "content": msg.content})

    def test_invalid_template_does_not_send(self):
        ok, result = self.notifier("[]")._send_to_feishu(MultiPlatformMessage("标题"))
        self.assertFalse(ok)
        self.assertIn("飞书请求体模板", result["error"])
        self.post.assert_not_called()

    def test_web_save_reload_and_test_push(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(apply_new_password({}, "test-password")), encoding="utf-8")
            with patch.object(Config, "_get_config_file_path", return_value=path), \
                    patch.object(ui_app, "CONFIG_FILE", path), \
                    patch.object(ui_app, "_collect_external_db_access_warnings", return_value=[]):
                config = Config(log_dir=directory, cursor_dir=directory)
                notifier = UnifiedNotifier(config)
                self.addCleanup(notifier.close)

                def reload_config():
                    self.assertTrue(config.reload_from_file(path))
                    notifier.reload_config()

                client = ui_app.create_app(on_config_saved=reload_config).test_client()
                self.assertEqual(client.post("/api/auth/login", json={"password": "test-password"}).status_code, 200)
                self.assertIn('id="input-feishu-template"', client.get("/").get_data(as_text=True))
                payload = {"events": ["LoginSucc"], "channels": [{"type": "feishu", "url": URL}]}

                def save(**fields):
                    return client.post("/api/save-config", json={**payload, **fields}).status_code

                self.assertEqual(save(feishu_payload_template=TEMPLATE), 200)
                self.assertEqual(save(), 200)  # 旧客户端保存其它设置时保留模板
                self.assertEqual(client.get("/api/config").get_json()["data"]["feishu_payload_template"], TEMPLATE)
                msg = MultiPlatformMessage("标题", "正文")
                notifier.multi_platform_notifier._send_to_feishu(msg)
                self.post.assert_called_with(URL, {"msg_type": "text", "content": {"text": "[NAS] 标题\n正文"}})
                self.post.reset_mock()
                self.assertTrue(client.post("/api/test", json={"content": "测试"}).get_json()["ok"])
                self.assertTrue(self.post.call_args.args[1]["content"]["text"].startswith("[NAS] "))
                before = path.read_bytes()
                for bad in ("{", "[]", "{}", '{"msg_type":" "}', '{"msg_type":"text","n":NaN}',
                            None, {"msg_type": "text"}):
                    self.assertEqual(save(feishu_payload_template=bad), 400)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(save(feishu_payload_template="  "), 200)
                notifier.multi_platform_notifier._send_to_feishu(msg)
                self.post.assert_called_with(URL, msg.to_feishu_format())
