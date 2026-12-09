import json, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wa_allow  # noqa: E402


class WaAllowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        os.makedirs(os.path.join(self.home, "workspace"))
        self.env = mock.patch.dict(os.environ, {"PICOCLAW_HOME": self.home, "WHATSAPP_ENABLED": "1"}, clear=True)
        self.env.start()
        cfg = {"channels": {"whatsapp_native": {"enabled": True, "allow_from": ["old"]}}}
        with open(os.path.join(self.home, "config.json"), "w") as fh:
            json.dump(cfg, fh)

    def tearDown(self):
        self.env.stop(); self.tmp.cleanup()

    def cfg_allow(self):
        with open(os.path.join(self.home, "config.json")) as fh:
            return json.load(fh)["channels"]["whatsapp_native"]["allow_from"]

    def test_normalize(self):
        n = wa_allow.normalize_entry
        self.assertEqual(n("919876543210"), "919876543210@s.whatsapp.net")
        self.assertEqual(n("+91 98765-43210"), "919876543210@s.whatsapp.net")
        self.assertEqual(n("9876543210"), "919876543210@s.whatsapp.net")      # 10 digits -> default country 91
        self.assertEqual(n("123456789012345@LID"), "123456789012345@lid")
        self.assertEqual(n("*"), "*")
        self.assertIsNone(n("abc")); self.assertIsNone(n("123")); self.assertIsNone(n(""))

    def test_split(self):
        self.assertEqual(wa_allow.split_entries("9811111111 9822222222, +91 98333 33333;5@lid"),
                         ["9811111111", "9822222222", "+91 98333 33333", "5@lid"])

    def test_env_expansion_and_extra_merge(self):
        self.assertEqual(wa_allow.expand_allow_list("919876543210, 5@lid"),
                         ["919876543210@s.whatsapp.net", "5@lid"])
        wa_allow.save_state({"extra": ["918888888888@s.whatsapp.net"], "removed": []})
        self.assertEqual(wa_allow.expand_allow_list("919876543210"),
                         ["919876543210@s.whatsapp.net", "918888888888@s.whatsapp.net"])

    def test_add_multiple_remove_and_live_apply(self):
        with mock.patch.object(wa_allow, "apply_live", wraps=lambda a: (wa_allow.patch_config(a)[0], "ok")) as live:
            os.environ["WHATSAPP_ALLOW_FROM"] = "919876543210"
            out = wa_allow.run_command("/waallow add 9811111111, +91 98222 22222, bad")
            self.assertIn("✅ जोडले", out); self.assertIn("bad", out)
            self.assertEqual(self.cfg_allow(), ["919876543210@s.whatsapp.net", "919811111111@s.whatsapp.net",
                                                "919822222222@s.whatsapp.net"])
            out = wa_allow.run_command("/waallow remove 919876543210")        # also removes an env-provided number
            self.assertEqual(self.cfg_allow(), ["919811111111@s.whatsapp.net", "919822222222@s.whatsapp.net"])
            self.assertEqual(live.call_count, 2)
            self.assertEqual(wa_allow.expand_allow_list("919876543210"), self.cfg_allow())   # survives a restart

    def test_never_applies_an_empty_list(self):
        os.environ["WHATSAPP_ALLOW_FROM"] = "919876543210"
        with mock.patch.object(wa_allow, "apply_live") as live:
            out = wa_allow.run_command("/waallow remove 919876543210")
            self.assertIn("रिकामी", out); live.assert_not_called()

    def test_command_detection_and_list(self):
        mk = lambda t: {"messages": [{"role": "user", "content": t}]}
        self.assertTrue(wa_allow.is_command(mk("/waallow")))
        self.assertTrue(wa_allow.is_command(mk("/waallow@mybot add 9811111111")))
        self.assertFalse(wa_allow.is_command(mk("please /waallow")))
        os.environ["WHATSAPP_ALLOW_FROM"] = "919876543210"
        self.assertIn("919876543210@s.whatsapp.net", wa_allow.run_command("/waallow"))

    def test_lid_lookup_from_session_db(self):
        import sqlite3
        os.makedirs(os.path.join(self.home, "workspace", "whatsapp"))
        con = sqlite3.connect(os.path.join(self.home, "workspace", "whatsapp", "store.db"))
        con.execute("CREATE TABLE whatsmeow_lid_map (lid TEXT, pn TEXT)")
        con.execute("INSERT INTO whatsmeow_lid_map VALUES ('777', '919876543210')"); con.commit(); con.close()
        self.assertEqual(wa_allow.expand_allow_list("919876543210"),
                         ["919876543210@s.whatsapp.net", "777@lid"])


if __name__ == "__main__":
    unittest.main()
