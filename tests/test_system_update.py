"""系统更新检查：清单解析、版本比较、失败不猜。"""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils import system_update

# 真实响应形态：JSON + 一段二进制签名
MANIFEST = json.dumps({
    "branchId": 1,
    "liveupdate": {"version": "1.0.22"},
    "packages": [
        {"packageName": "linux-image-amd64", "url": "https://x/linux-image_6.18_amd64.deb"},
        {"packageName": "trim", "version": "1.2.1300",
         "url": "https://download.liveupdate.fnnas.com/x86/update/fnos_Mainland-PE_x86_1.2.1300_3158.deb"},
        {"packageName": "docker-ce", "url": "https://x/docker-ce_28_amd64.deb"},
    ],
}, ensure_ascii=False) + "\x00\x01\x02binary-signature\xff\xfe"


class ParseTests(unittest.TestCase):
    def test_parses_json_before_binary_signature(self):
        manifest = system_update.parse_manifest(MANIFEST)
        self.assertEqual(manifest["branchId"], 1)
        self.assertEqual(len(manifest["packages"]), 3)

    def test_latest_version_from_trim_package(self):
        manifest = system_update.parse_manifest(MANIFEST)
        self.assertEqual(system_update.extract_latest_version(manifest), "1.2.1300")

    def test_latest_version_falls_back_to_url(self):
        manifest = {"packages": [{"packageName": "trim",
                                  "url": "https://x/fnos_x86_1.2.1400_9.deb"}]}
        self.assertEqual(system_update.extract_latest_version(manifest), "1.2.1400")

    def test_no_trim_package_returns_empty(self):
        self.assertEqual(system_update.extract_latest_version({"packages": []}), "")

    def test_version_tuple_compare(self):
        self.assertGreater(system_update.version_tuple("1.2.1202"), system_update.version_tuple("1.2.1102"))
        self.assertEqual(system_update.version_tuple(""), ())


class CheckTests(unittest.TestCase):
    def test_has_update_when_manifest_newer(self):
        with patch.object(system_update, "_fetch", return_value=MANIFEST):
            r = system_update.check(current_version="1.2.1102")
        self.assertEqual(r["status"], "ok")
        self.assertTrue(r["has_update"])
        self.assertEqual(r["latest"], "1.2.1300")

    def test_no_update_when_local_newer(self):
        # 本地 1.2.1400 > 清单 1.2.1300 → 不该报有更新
        with patch.object(system_update, "_fetch", return_value=MANIFEST):
            r = system_update.check(current_version="1.2.1400")
        self.assertEqual(r["status"], "ok")
        self.assertFalse(r["has_update"])

    def test_network_failure_is_unknown_not_guess(self):
        with patch.object(system_update, "_fetch", side_effect=OSError("boom")):
            r = system_update.check(current_version="1.2.1202")
        self.assertEqual(r["status"], "unknown")
        self.assertIsNone(r["has_update"])
        self.assertIn("boom", r["error"])

    def test_garbage_response_is_unknown(self):
        with patch.object(system_update, "_fetch", return_value="<html>blocked</html>"):
            r = system_update.check(current_version="1.2.1202")
        self.assertEqual(r["status"], "unknown")
        self.assertIsNone(r["has_update"])

    def test_missing_local_version_is_unknown(self):
        r = system_update.check(current_version="")
        self.assertEqual(r["status"], "unknown")

    def test_patrol_always_checks(self):
        """巡检一跑就检查（没有独立开关）：拿到结果就用，拿不到就是 None。"""
        from monitor import nas_patrol

        with patch.object(system_update, "_fetch", return_value=MANIFEST), patch.object(
                system_update, "read_local_version", return_value="1.2.1102"):
            status, latest = nas_patrol._read_update_status()
        self.assertIs(status, True)
        self.assertEqual(latest, "1.2.1300")

    def test_patrol_check_failure_is_none_not_guess(self):
        from monitor import nas_patrol

        with patch.object(system_update, "_fetch", side_effect=OSError("no network")):
            status, latest = nas_patrol._read_update_status()
        self.assertIsNone(status)
        self.assertEqual(latest, "")


if __name__ == "__main__":
    unittest.main()
