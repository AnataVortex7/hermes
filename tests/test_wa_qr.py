import os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wa_qr  # noqa: E402


def payload(text, role="user"):
    return {"messages": [{"role": "assistant", "content": "x"}, {"role": role, "content": text}]}


class FakeTime:
    def __init__(self): self.now = 1000.0
    def clock(self): return self.now
    def sleep(self, s): self.now += s


class CommandTests(unittest.TestCase):
    def test_only_a_bare_user_waqr_message_matches(self):
        for ok in ("/waqr", " /waqr ", "/WAQR", "/waqr@my_bot"):
            self.assertTrue(wa_qr.is_waqr_command(payload(ok)), ok)
        for bad in ("waqr", "/waqr now", "please run /waqr", "/log"):
            self.assertFalse(wa_qr.is_waqr_command(payload(bad)), bad)
        self.assertFalse(wa_qr.is_waqr_command(payload("/waqr", role="tool")))   # tool results never trigger it

    def test_can_be_switched_off(self):
        with mock.patch.dict(os.environ, {"WA_QR_COMMAND": "0"}):
            self.assertFalse(wa_qr.is_waqr_command(payload("/waqr")))


class QrFileTests(unittest.TestCase):
    def test_read_qr(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"WHATSAPP_QR_FILE": d + "/qr.txt"}):
            self.assertEqual(wa_qr.read_qr(), (None, 0))
            with open(d + "/qr.txt", "w") as fh:
                fh.write("2@abc\n")
            code, mtime = wa_qr.read_qr()
            self.assertEqual(code, "2@abc"); self.assertGreater(mtime, 0)

    def test_png_is_rendered(self):
        self.assertEqual(wa_qr.make_png("2@abcdefgh,ijklmnop=")[:4], b"\x89PNG")


class FlowTests(unittest.TestCase):
    def run_flow(self, qr_sequence, jids, reload_result=(True, "HTTP 200"), resolve=None):
        ft, said, photos, deleted = FakeTime(), [], [], []
        self.files, self.versions, self.reloads = [], [], []
        seq, jid_seq = list(qr_sequence), list(jids)

        def read_qr():
            code = seq.pop(0) if len(seq) > 1 else seq[0]
            return code, ft.now
        def send_photo(token, chat, png):
            photos.append(png); return 100 + len(photos)
        with mock.patch.object(wa_qr, "read_qr", read_qr), \
             mock.patch.object(wa_qr, "linked_jid", lambda: jid_seq.pop(0) if len(jid_seq) > 1 else jid_seq[0]), \
             mock.patch.object(wa_qr, "gateway_reload", lambda: (self.reloads.append(1), reload_result)[1]), \
             mock.patch.object(wa_qr, "make_png", lambda code: code.encode()), \
             mock.patch.object(wa_qr, "send_photo", send_photo), \
             mock.patch.object(wa_qr, "delete_message", lambda t, c, m: deleted.append(m)), \
             mock.patch.object(wa_qr.os, "unlink", lambda p: None):
            result = wa_qr.run_flow("tok", ["1"], say=said.append, sleep=ft.sleep, clock=ft.clock, timeout=60,
                                     send_file=lambda mark, reason: self.files.append(reason),
                                     resolve_version=resolve or (lambda exclude=(): None),
                                     write_version=self.versions.append)
        return result, said, photos, deleted

    def test_each_new_qr_replaces_the_previous_photo_and_link_is_reported(self):
        result, said, photos, deleted = self.run_flow(
            [None, "A", "A", "B", None], [None, "919876543210:1@s.whatsapp.net"])
        self.assertEqual(result, "linked")
        self.assertEqual(photos, [b"A", b"B"])
        self.assertEqual(deleted, [101, 102])             # old photo deleted when B arrived, last one deleted at the end
        self.assertIn("WhatsApp linked", said[-1])

    def test_qr_file_gone_without_pairing_means_expired(self):
        result, said, _, _ = self.run_flow([None, "A", None], [None])
        self.assertEqual(result, "expired"); self.assertIn("/waqr", said[-1])

    def test_already_linked_does_not_reload(self):
        with mock.patch.object(wa_qr, "linked_jid", lambda: "x@s.whatsapp.net"), \
             mock.patch.object(wa_qr, "gateway_reload", side_effect=AssertionError("must not reload")):
            said = []
            self.assertEqual(wa_qr.run_flow("t", ["1"], say=said.append), "already-linked")
            self.assertIn("linked", said[0])

    def test_reload_failure_is_reported(self):
        result, said, photos, _ = self.run_flow([None], [None], reload_result=(False, "HTTP 401"))
        self.assertEqual(result, "reload-failed"); self.assertEqual(photos, []); self.assertIn("HTTP 401", said[-1])

    def test_timeout_without_qr_sends_the_log_lines_and_reason(self):
        lines = ["21:09:54 [WhatsApp ERROR] Client outdated (405) connect failure (client version: 2.3000.1)"]
        with mock.patch.object(wa_qr, "wa_log_since", lambda mark: lines):
            result, said, photos, _ = self.run_flow([None], [None])
        self.assertEqual(result, "client-outdated"); self.assertEqual(photos, [])
        self.assertIn("Client outdated", said[-1]); self.assertIn("WHATSAPP_CLIENT_VERSION", said[-1])

    def test_405_is_fixed_automatically_with_a_newer_version_and_the_login_is_retried(self):
        out405 = ["21:09:54 [WhatsApp ERROR] Client outdated (405) connect failure (client version: 2.3000.1033703022)"]
        calls = []
        def log(mark):                       # first attempt: 405; after the fix: no error, QR appears
            return out405 if not self.versions else []
        def resolve(exclude=()):
            calls.append(set(exclude)); return "2.3000.1099999999"
        with mock.patch.object(wa_qr, "wa_log_since", log):
            result, said, photos, _ = self.run_flow([None, None, "A", None], [None, "919@s.whatsapp.net"], resolve=resolve)
        self.assertEqual(self.versions, ["2.3000.1099999999"])
        self.assertEqual(calls, [{"2.3000.1033703022"}])   # the rejected version is excluded
        self.assertEqual(len(self.reloads), 2)             # initial login + retry after the fix
        self.assertEqual(photos, [b"A"]); self.assertEqual(result, "linked")
        self.assertTrue(any("2.3000.1099999999" in x for x in said))

    def test_405_without_a_new_version_sends_the_log_file(self):
        out405 = ["[WhatsApp ERROR] Client outdated (405) connect failure (client version: 2.3000.1)"]
        with mock.patch.object(wa_qr, "wa_log_since", lambda mark: out405):
            result, said, _, _ = self.run_flow([None], [None])
        self.assertEqual(result, "client-outdated"); self.assertEqual(self.files, ["client outdated 405"])

    def test_405_that_persists_stops_after_max_fixes(self):
        out405 = ["[WhatsApp ERROR] Client outdated (405) connect failure (client version: 2.3000.1)"]
        n = iter(range(100, 200))
        with mock.patch.object(wa_qr, "wa_log_since", lambda mark: out405):
            result, _, _, _ = self.run_flow([None], [None], resolve=lambda exclude=(): f"2.3000.{next(n)}")
        self.assertEqual(result, "client-outdated"); self.assertEqual(len(self.versions), wa_qr.MAX_VERSION_FIXES)
        self.assertEqual(self.files, ["client outdated 405"])

    def test_gateway_reload_creates_the_relogin_trigger_file(self):
        with tempfile.TemporaryDirectory() as d:
            trig = os.path.join(d, "relogin")
            with mock.patch.dict(os.environ, {"WHATSAPP_RELOGIN_FILE": trig, "PICOCLAW_HOME": d, "PICOCLAW_HEALTH_PORT": "1"}):
                ok, _ = wa_qr.gateway_reload()          # nothing listens on port 1 -> fails, trigger is already written
            self.assertFalse(ok); self.assertTrue(os.path.exists(trig))

    def test_timeout_sends_the_log_file(self):
        result, _, _, _ = self.run_flow([None], [None])
        self.assertEqual(result, "timeout"); self.assertEqual(self.files, ["timeout, no QR"])

    def test_build_log_file_contains_new_lines_only_and_hides_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "picoclaw.log")
            open(f, "w").write("OLD LINE\n")
            env = {"PICOCLAW_LOG_FILE": f, "PICOCLAW_HOME": d, "TELEGRAM_BOT_TOKEN": "123456:SECRETSECRET"}
            with mock.patch.dict(os.environ, env):
                mark = wa_qr.log_mark()
                open(f, "a").write("\x1b[31m[WhatsApp ERROR] boom token=123456:SECRETSECRET\x1b[0m\n")
                out = wa_qr.build_log_file(mark, "timeout, no QR", dest_dir=d)
            text = open(out).read()
        self.assertIn("boom", text); self.assertNotIn("OLD LINE", text); self.assertNotIn("SECRETSECRET", text)
        self.assertIn("timeout, no QR", text)

    def test_log_with_only_non_whatsapp_lines_is_reported_as_no_whatsapp_activity(self):
        lines = ["21:09:48 WRN tools deny patterns are disabled", "  ✓ Channels enabled: [whatsapp_native telegram]"]
        with mock.patch.object(wa_qr, "wa_log_since", lambda mark: lines):
            result, said, _, _ = self.run_flow([None], [None])
        self.assertEqual(result, "timeout"); self.assertIn("WhatsApp ची एकही line", said[-1])

    def test_environment_report_lists_session_folder_and_network(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"WHATSAPP_SESSION_PATH": d, "WHATSAPP_ENABLED": "1"}), \
                 mock.patch.object(wa_qr, "probe_host", lambda host, *a, **k: "OK 5ms"):
                rep = wa_qr.environment_report()
        self.assertIn("web.whatsapp.com:443 -> OK 5ms", rep); self.assertIn("session folder", rep)

    def test_timeout_with_other_errors_attaches_log_tail(self):
        lines = ["21:09:54 ERR channels whatsapp_native start failed: connect: dial tcp: i/o timeout"]
        with mock.patch.object(wa_qr, "wa_log_since", lambda mark: lines):
            result, said, _, _ = self.run_flow([None], [None])
        self.assertEqual(result, "timeout"); self.assertIn("i/o timeout", said[-1])

    def test_timeout_with_empty_log_explains_whatsapp_may_be_off(self):
        with mock.patch.object(wa_qr, "wa_log_since", lambda mark: []):
            result, said, _, _ = self.run_flow([None], [None])
        self.assertEqual(result, "timeout"); self.assertIn("WhatsApp ची एकही line", said[-1])

    def test_wa_log_since_strips_colours_and_only_reads_new_lines(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "picoclaw.log")
            open(f, "w").write("old line WhatsApp ERROR before\n")
            with mock.patch.dict(os.environ, {"PICOCLAW_LOG_FILE": f}):
                mark = wa_qr.log_mark()
                open(f, "a").write("\x1b[31m[WhatsApp ERROR] Client outdated (405)\x1b[0m\nunrelated line\n")
                self.assertEqual(wa_qr.wa_log_since(mark), ["[WhatsApp ERROR] Client outdated (405)"])

    def test_start_async_needs_telegram_settings(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIn("TELEGRAM_BOT_TOKEN", wa_qr.start_async())


if __name__ == "__main__":
    unittest.main()
