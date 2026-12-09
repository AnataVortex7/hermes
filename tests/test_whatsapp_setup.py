import os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import setup_picoclaw  # noqa: E402


def with_version(text):
    return mock.patch("builtins.open", mock.mock_open(read_data=text))


class WhatsAppChannelTests(unittest.TestCase):
    def run_wa(self, env, version="v0.3.1+summaryfix+whatsapp"):
        with mock.patch.dict(os.environ, env, clear=True), with_version(version):
            return setup_picoclaw.whatsapp_channel()

    def test_off_by_default(self):
        self.assertEqual(self.run_wa({}), (None, None))
        self.assertEqual(self.run_wa({"WHATSAPP_ENABLED": "0", "WHATSAPP_ALLOW_FROM": "919876543210"}), (None, None))

    def test_native_channel_uses_the_whatsapp_native_type_and_use_native(self):
        ch, warn = self.run_wa({"WHATSAPP_ENABLED": "1", "WHATSAPP_ALLOW_FROM": "919876543210, 123@lid"})
        self.assertIsNone(warn)
        self.assertEqual(ch["type"], "whatsapp_native")            # "whatsapp" would mean the external bridge in v0.3.1
        self.assertTrue(ch["enabled"]); self.assertTrue(ch["use_native"])
        self.assertEqual(ch["allow_from"], ["919876543210@s.whatsapp.net", "123@lid"])   # full ids: PicoClaw matches exactly
        self.assertEqual(ch["session_store_path"], "")             # empty = <workspace>/whatsapp, which is synced to Drive

    def test_empty_allow_list_keeps_whatsapp_off_because_empty_means_everybody(self):
        ch, warn = self.run_wa({"WHATSAPP_ENABLED": "1", "WHATSAPP_ALLOW_FROM": " , "})
        self.assertIsNone(ch); self.assertIn("WHATSAPP_ALLOW_FROM", warn)

    def test_binary_without_native_support_keeps_whatsapp_off_instead_of_breaking_the_gateway(self):
        ch, warn = self.run_wa({"WHATSAPP_ENABLED": "1", "WHATSAPP_ALLOW_FROM": "919876543210"}, version="v0.3.1+summaryfix")
        self.assertIsNone(ch); self.assertIn("no WhatsApp native support", warn)
        ch, warn = self.run_wa({"WHATSAPP_ENABLED": "1", "WHATSAPP_ALLOW_FROM": "919876543210", "WHATSAPP_FORCE": "1"}, version="v0.3.1")
        self.assertIsNotNone(ch)

    def test_channel_key_is_whatsapp_native_because_picoclaw_migration_overwrites_type_with_the_key(self):
        # PicoClaw v0.3.1 migrateV2ToV3 does chVal["type"] = <map key>; key "whatsapp" would turn the channel into bridge mode.
        self.assertEqual(setup_picoclaw.WHATSAPP_CHANNEL_KEY, "whatsapp_native")


if __name__ == "__main__":
    unittest.main()
