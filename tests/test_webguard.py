import json, os, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import webguard  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class GuardTests(unittest.TestCase):
    def make(self, auth="me:S3cret-pass", **kw):
        self.clock = Clock()
        self.dir = tempfile.mkdtemp()
        self.file = os.path.join(self.dir, "g.json")
        self.auth = auth
        return webguard.Guard(auth_fn=lambda: self.auth, state_file=self.file, max_fail=3, block_secs=3 * 3600,
                              trust_proxy=kw.get("trust_proxy", 1), now=self.clock)

    def test_password_is_the_part_after_the_first_colon(self):
        g = self.make("me:pa:ss")
        self.assertEqual(g.password, "pa:ss")
        self.assertTrue(g.check_password("pa:ss"))
        self.assertFalse(g.check_password("pa"))

    def test_not_configured_means_disabled_and_nothing_matches(self):
        g = self.make("")
        self.assertFalse(g.enabled)
        self.assertFalse(g.check_password(""))
        self.assertFalse(g.valid_cookie(g.make_cookie()))

    def test_three_wrong_passwords_block_the_ip_for_three_hours(self):
        g = self.make()
        self.assertEqual(g.record_fail("1.2.3.4"), (2, 0))
        self.assertEqual(g.record_fail("1.2.3.4"), (1, 0))
        self.assertEqual(g.blocked_for("1.2.3.4"), 0)
        left, blocked = g.record_fail("1.2.3.4")
        self.assertEqual((left, blocked), (0, 3 * 3600))
        self.assertEqual(g.blocked_for("1.2.3.4"), 3 * 3600)
        self.assertEqual(g.blocked_for("5.6.7.8"), 0)                   # other IPs are untouched
        self.clock.t += 3 * 3600 - 1
        self.assertGreater(g.blocked_for("1.2.3.4"), 0)                 # still blocked one second before the end
        self.clock.t += 2
        self.assertEqual(g.blocked_for("1.2.3.4"), 0)                   # automatically unblocked after 3 hours
        self.assertEqual(g.attempts_left("1.2.3.4"), 3)                 # and gets a fresh set of tries

    def test_correct_password_in_between_resets_nothing_while_blocked_but_clears_counter_before(self):
        g = self.make()
        g.record_fail("9.9.9.9")
        g.record_ok("9.9.9.9")
        self.assertEqual(g.attempts_left("9.9.9.9"), 3)
        for _ in range(3):
            g.record_fail("9.9.9.9")
        g.record_ok("9.9.9.9")                                          # a block is NOT lifted by a later success
        self.assertGreater(g.blocked_for("9.9.9.9"), 0)

    def test_block_survives_a_restart(self):
        g = self.make()
        for _ in range(3):
            g.record_fail("1.1.1.1")
        g2 = webguard.Guard(auth_fn=lambda: self.auth, state_file=self.file, max_fail=3, block_secs=3 * 3600, now=self.clock)
        self.assertGreater(g2.blocked_for("1.1.1.1"), 0)

    def test_corrupt_state_file_is_ignored(self):
        g = self.make()
        open(self.file, "w").write("{not json")
        g2 = webguard.Guard(auth_fn=lambda: self.auth, state_file=self.file, now=self.clock)
        self.assertEqual(g2.blocked_for("1.1.1.1"), 0)

    def test_unwritable_state_file_never_breaks_the_guard(self):
        g = self.make()
        g.state_file = "/nonexistent-dir/x/g.json"
        for _ in range(3):
            g.record_fail("2.2.2.2")
        self.assertGreater(g.blocked_for("2.2.2.2"), 0)

    def test_client_ip_uses_the_right_side_of_x_forwarded_for(self):
        g = self.make(trust_proxy=1)
        # the visitor forged "6.6.6.6"; our proxy appended the real address
        self.assertEqual(g.client_ip({"X-Forwarded-For": "6.6.6.6, 203.0.113.9"}, "10.0.0.1"), "203.0.113.9")
        self.assertEqual(g.client_ip({}, "10.0.0.1"), "10.0.0.1")
        self.assertEqual(g.client_ip({"X-Forwarded-For": "garbage"}, "10.0.0.1"), "10.0.0.1")
        g0 = self.make(trust_proxy=0)
        self.assertEqual(g0.client_ip({"X-Forwarded-For": "6.6.6.6"}, "10.0.0.1"), "10.0.0.1")

    def test_cookie_is_signed_expires_and_dies_with_the_password(self):
        g = self.make()
        c = g.make_cookie()
        self.assertTrue(g.valid_cookie(c))
        self.assertFalse(g.valid_cookie(c[:-1] + ("0" if c[-1] != "0" else "1")))
        self.assertFalse(g.valid_cookie("123.abc"))
        self.clock.t += webguard.SESSION_SECS + 1
        self.assertFalse(g.valid_cookie(c))
        c2 = g.make_cookie()
        self.auth = "me:another-password"
        self.assertFalse(g.valid_cookie(c2))

    def test_basic_header_must_match_the_whole_ui_basic_auth(self):
        import base64
        g = self.make("me:S3cret-pass")
        ok = "Basic " + base64.b64encode(b"me:S3cret-pass").decode()
        bad = "Basic " + base64.b64encode(b"me:nope").decode()
        self.assertTrue(g.check_basic(ok))
        self.assertFalse(g.check_basic(bad))
        self.assertFalse(g.check_basic("Bearer x"))
        self.assertFalse(g.check_basic("Basic !!!"))

    def test_human_duration(self):
        self.assertEqual(webguard.human_duration(3 * 3600), "3 h 0 min")
        self.assertEqual(webguard.human_duration(2 * 3600 + 15 * 60), "2 h 15 min")
        self.assertEqual(webguard.human_duration(90), "1 min")


if __name__ == "__main__":
    unittest.main()
