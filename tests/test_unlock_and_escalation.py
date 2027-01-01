import http.client
import http.server
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
import urllib.parse

import keep_alive
import llm_proxy
import unlock_command
import webguard


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class EscalationAndUnlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="unlock_test_")
        self.state_file = os.path.join(self.tmp, "webguard.json")
        self.clock = Clock()
        self._old_guard_file = os.environ.get("GUARD_FILE")
        os.environ["GUARD_FILE"] = self.state_file

    def tearDown(self):
        if self._old_guard_file is None:
            os.environ.pop("GUARD_FILE", None)
        else:
            os.environ["GUARD_FILE"] = self._old_guard_file
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_recurring_escalating_block_30_90_180_min(self):
        g = webguard.Guard(auth_fn=lambda: "u:mysecret12345", state_file=self.state_file, now=self.clock)
        ip = "203.0.113.10"

        # 1st cycle: 3 wrong -> 30 min (1800s)
        self.assertEqual(g.record_fail(ip), (2, 0))
        self.assertEqual(g.record_fail(ip), (1, 0))
        self.assertEqual(g.record_fail(ip), (0, 30 * 60))
        self.assertEqual(g.blocked_for(ip), 30 * 60)

        # Wait for 30 min to expire -> 2nd cycle: 3 wrong -> 90 min (5400s)
        self.clock.t += 30 * 60 + 1
        self.assertEqual(g.blocked_for(ip), 0)
        self.assertEqual(g.record_fail(ip), (2, 0))
        self.assertEqual(g.record_fail(ip), (1, 0))
        self.assertEqual(g.record_fail(ip), (0, 90 * 60))
        self.assertEqual(g.blocked_for(ip), 90 * 60)

        # Wait for 90 min to expire -> 3rd cycle: 3 wrong -> 180 min (10800s)
        self.clock.t += 90 * 60 + 1
        self.assertEqual(g.blocked_for(ip), 0)
        self.assertEqual(g.record_fail(ip), (2, 0))
        self.assertEqual(g.record_fail(ip), (1, 0))
        self.assertEqual(g.record_fail(ip), (0, 180 * 60))
        self.assertEqual(g.blocked_for(ip), 180 * 60)

        # Wait for 180 min to expire -> 4th cycle stays at 180 min
        self.clock.t += 180 * 60 + 1
        self.assertEqual(g.blocked_for(ip), 0)
        for _ in range(2):
            g.record_fail(ip)
        self.assertEqual(g.record_fail(ip), (0, 180 * 60))

    def test_login_ui_silent_warning_and_unlimited_password_input(self):
        port = _free_port()
        old_auth, old_guard = keep_alive.UI_BASIC_AUTH, keep_alive.GUARD
        # Test a 25-char password to verify unlimited digits/chars work with zero length hint
        long_pw = "9876543210123456789012345"
        keep_alive.UI_BASIC_AUTH = f"admin:{long_pw}"
        keep_alive.GUARD = webguard.Guard(
            auth_fn=lambda: keep_alive.UI_BASIC_AUTH,
            state_file=self.state_file,
            trust_proxy=0,
        )
        http.server.ThreadingHTTPServer.daemon_threads = True
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), keep_alive.PingHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def req(method, path, body=None, headers=None):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    c.request(method, path, body=body, headers=headers or {})
                    r = c.getresponse()
                    return r.status, dict((k.lower(), v) for k, v in r.getheaders()), r.read()
                finally:
                    c.close()

            # GET /_login shows minimum 8-digit placeholder and NO maxlength/minlength
            st, _, body = req("GET", "/_login?next=/config/files")
            self.assertEqual(st, 200)
            html_s = body.decode("utf-8")
            self.assertIn('placeholder="Enter your minimum 8-digit password"', html_s)
            self.assertNotIn("maxlength", html_s.lower())
            self.assertNotIn("minlength", html_s.lower())

            # 2 wrong attempts -> NO warning about attempts left or blocking
            for bad in ("1111", "2222222222222"):
                st, _, b = req(
                    "POST", "/_login",
                    urllib.parse.urlencode({"password": bad, "next": "/config/files"}),
                    {"Content-Type": "application/x-www-form-urlencoded"},
                )
                self.assertEqual(st, 200)
                txt = b.decode("utf-8").lower()
                self.assertIn("invalid password", txt)
                self.assertNotIn("attempt", txt)
                self.assertNotIn("block", txt)

            # 3rd wrong attempt -> silent instant 30 min block (429)
            st, hdrs, b = req(
                "POST", "/_login",
                urllib.parse.urlencode({"password": "3333", "next": "/config/files"}),
                {"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 429)
            self.assertEqual(int(hdrs["retry-after"]), 30 * 60)
            self.assertIn(b"30 min", b)

            # Right password is refused while blocked
            st, _, _ = req(
                "POST", "/_login",
                urllib.parse.urlencode({"password": long_pw, "next": "/config/files"}),
                {"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 429)

            # Bot /unlock command immediately clears the block across processes!
            reply = unlock_command.run_command("/unlock", state_file=self.state_file)
            self.assertIn("Unlocked", reply)
            self.assertIn("127.0.0.1", reply)

            # Very next login with the 25-digit password succeeds immediately!
            st, hdrs, _ = req(
                "POST", "/_login",
                urllib.parse.urlencode({"password": long_pw, "next": "/config/files"}),
                {"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 303)
            self.assertEqual(hdrs["location"], "/config/files")
        finally:
            srv.shutdown()
            srv.server_close()
            keep_alive.UI_BASIC_AUTH = old_auth
            keep_alive.GUARD = old_guard

    def test_unlock_via_llm_proxy_owner_only(self):
        # Block an IP in GUARD_FILE first
        g = webguard.Guard(state_file=self.state_file)
        for _ in range(3):
            g.record_fail("198.51.100.77")
        self.assertGreater(g.blocked_for("198.51.100.77"), 0)

        # Start llm_proxy and send /unlock as owner
        px = http.server.ThreadingHTTPServer(("127.0.0.1", 0), llm_proxy.GuardProxyHandler)
        port = px.server_address[1]
        threading.Thread(target=px.serve_forever, daemon=True).start()
        try:
            payload = json.dumps({
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "/unlock"}],
                "stream": False,
            }).encode("utf-8")
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("POST", "/v1/chat/completions", body=payload, headers={"Content-Type": "application/json"})
            r = c.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            c.close()
            self.assertEqual(r.status, 200)
            msg = data["choices"][0]["message"]["content"]
            self.assertIn("Unlocked", msg)
            self.assertIn("198.51.100.77", msg)
            # Confirm Guard sees it unblocked immediately
            self.assertEqual(g.blocked_for("198.51.100.77"), 0)
        finally:
            px.shutdown()
            px.server_close()




class DefaultAdminAndRouteTests(unittest.TestCase):
    def test_password_without_username_defaults_to_admin(self):
        import base64
        d = tempfile.mkdtemp()
        g = webguard.Guard(auth_fn=lambda: "MyPass12345", state_file=os.path.join(d, "g.json"))
        self.assertTrue(g.enabled)
        self.assertEqual(g.password, "MyPass12345")
        self.assertEqual(g.full_auth, "admin:MyPass12345")
        self.assertTrue(g.check_password("MyPass12345"))
        ok = "Basic " + base64.b64encode(b"admin:MyPass12345").decode()
        bad = "Basic " + base64.b64encode(b"root:MyPass12345").decode()
        self.assertTrue(g.check_basic(ok))
        self.assertFalse(g.check_basic(bad))

    def test_leading_colon_defaults_to_admin_and_trailing_colon_disabled(self):
        d = tempfile.mkdtemp()
        g1 = webguard.Guard(auth_fn=lambda: ":Secret99", state_file=os.path.join(d, "g1.json"))
        self.assertTrue(g1.enabled)
        self.assertEqual(g1.full_auth, "admin:Secret99")
        g2 = webguard.Guard(auth_fn=lambda: "admin:", state_file=os.path.join(d, "g2.json"))
        self.assertFalse(g2.enabled)

    def test_files_and_config_files_routes_recognized(self):
        import config_panel
        self.assertTrue(config_panel.is_config_path("/files"))
        self.assertTrue(config_panel.is_config_path("/files/api/list?path="))
        self.assertTrue(config_panel.is_config_path("/config/files"))
        self.assertTrue(config_panel.is_config_path("/config/files/api/info"))
        self.assertFalse(config_panel.is_config_path("/config"))


if __name__ == "__main__":
    unittest.main()
