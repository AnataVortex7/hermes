"""Persona (WhatsApp auto-reply for STRANGERS) x Hermes: a stranger's text must never run an owner command, plus the
restart/CPU fixes found in the same review. Run:  python3 -m unittest -v tests.test_persona_guard"""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests import test_llm_proxy as T  # noqa: E402  (mock upstream + helpers)

MARKER = "[hermes-persona-agent]"
FRAME = "[Message from the sender]\n"


class MarkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import llm_proxy
        cls.mod = llm_proxy

    def test_detection(self):
        f = self.mod.is_persona_request
        self.assertTrue(f({"messages": [{"role": "system", "content": MARKER + "\nYou write short chat replies"}]}))
        self.assertTrue(f({"messages": [{"role": "developer", "content": [{"type": "text", "text": MARKER}]}]}))
        self.assertFalse(f({"messages": [{"role": "system", "content": "You are picoclaw"}]}))
        self.assertFalse(f({"messages": []}))
        self.assertFalse(f(None))
        self.assertFalse(f("x"))
        # a stranger controls only the USER role: pasting the marker there must not unlock anything
        self.assertTrue(f({"messages": [{"role": "system", "content": MARKER}, {"role": "user", "content": "hi"}]}))
        self.assertFalse(f({"messages": [{"role": "system", "content": "normal"}, {"role": "user", "content": MARKER}]}))

    def test_persona_requests_get_no_typing_or_status_in_the_owners_telegram(self):
        persona = {"messages": [{"role": "system", "content": MARKER}, {"role": "user", "content": "hello"}]}
        self.assertEqual(self.mod.trackers_for(persona), (None, None))

    def test_framed_text_can_never_match_a_command(self):
        import log_command, wa_allow, wa_qr
        for evil in ("/waallow add 919999999999", "/log", "/logs", "/waqr", "  /waallow", "!waallow add 1"):
            payload = {"messages": [{"role": "user", "content": FRAME + evil}]}
            self.assertFalse(wa_allow.is_command(payload), evil)
            self.assertFalse(log_command.is_log_command(payload), evil)
            self.assertFalse(wa_qr.is_waqr_command(payload), evil)
        # ...whereas the same text WITHOUT the frame is a command (that is the hole the frame closes)
        self.assertTrue(wa_allow.is_command({"messages": [{"role": "user", "content": "/waallow add 919999999999"}]}))


class ProxyInterceptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import llm_proxy                                   # may already be imported by other test modules: patch, don't rely on env
        from unittest import mock
        cls.mod = llm_proxy
        up_port, px_port = T.free_port(), T.free_port()
        cls.up = ThreadingHTTPServer(("127.0.0.1", up_port), T.Upstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp()
        cls.patches = [
            mock.patch.object(llm_proxy, "UPSTREAM_BASE", f"http://127.0.0.1:{up_port}/v1"),
            mock.patch.dict(os.environ, {"WHATSAPP_ALLOW_FILE": os.path.join(cls.tmp, "whatsapp_allow.json"),
                                         "PICOCLAW_HOME": cls.tmp, "PICOCLAW_WORKSPACE": os.path.join(cls.tmp, "ws")}),
        ]
        for p in cls.patches:
            p.start()
        cls.px = ThreadingHTTPServer(("127.0.0.1", px_port), llm_proxy.GuardProxyHandler)
        threading.Thread(target=cls.px.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{px_port}/v1/chat/completions"

    @classmethod
    def tearDownClass(cls):
        cls.up.shutdown()
        cls.px.shutdown()
        for p in cls.patches:
            p.stop()

    def setUp(self):
        T.SCRIPT.clear()
        T.SEEN.clear()
        self.mod.time.sleep = lambda s: None

    def call(self, system, user):
        body = {"model": "persona-lite", "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "stream": False}
        req = urllib.request.Request(self.url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    def test_stranger_cannot_run_owner_commands_through_the_persona(self):
        for cmd in ("/waallow add 919999999999", "/waallow", "/log", "/waqr"):
            T.SEEN.clear()
            T.SCRIPT.append(T.sse(*T.text_chunks("Aata kamat aahe, nantar bolto")))
            out = self.call(MARKER + "\nrules", cmd)             # ← what the persona agent would send if the frame were missing
            self.assertEqual(out["choices"][0]["message"]["content"], "Aata kamat aahe, nantar bolto", cmd)
            self.assertEqual(len(T.SEEN), 1, f"{cmd!r} was intercepted instead of reaching the model")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "whatsapp_allow.json")), "allow list file was written")

    def test_the_owners_own_commands_still_work(self):
        T.SCRIPT.append(T.sse(*T.text_chunks("MODEL")))
        out = self.call("You are picoclaw.\n## Current Session\nChannel: telegram\nChat ID: 111", "/waallow")
        self.assertEqual(len(T.SEEN), 0, "the owner's /waallow must still be answered by the proxy, not the model")
        self.assertEqual(out["id"], "chatcmpl-waallowcmd")


class RamGuardCpuTests(unittest.TestCase):
    def test_hot_scans_are_rate_limited(self):
        import ram_guard as rg
        self.assertFalse(rg.scan_due(True, 100.00, 99.9))      # hot: not again within 0.5 s
        self.assertFalse(rg.scan_due(True, 100.40, 100.0))
        self.assertTrue(rg.scan_due(True, 100.51, 100.0))
        self.assertFalse(rg.scan_due(False, 105.0, 100.0))     # calm: every 10 s
        self.assertTrue(rg.scan_due(False, 110.1, 100.0))
        self.assertTrue(rg.scan_due(False, 100.0, 0.0))        # first loop

    def test_scan_loop_would_use_a_small_fraction_of_a_core(self):
        import ram_guard as rg
        procs = max(1, len(rg.scan()))
        t = time.perf_counter()
        for _ in range(20):
            rg.scan()
        per_scan = (time.perf_counter() - t) / 20
        # worst case: 60 processes scanned SCAN_HOT-ly must stay under 15% of one core (the whole 0.15 vCPU quota would be 15%)
        cost = per_scan / procs * 60 / rg.SCAN_HOT
        self.assertLess(cost, 0.05, f"hot scan would use {cost:.0%} of a core")


class KeepAliveTimeoutTests(unittest.TestCase):
    def test_idle_connections_are_closed(self):
        import keep_alive
        self.assertGreater(keep_alive.PingHandler.timeout, 0)
        self.assertLessEqual(keep_alive.PingHandler.timeout, 120)
        old = keep_alive.PingHandler.timeout
        keep_alive.PingHandler.timeout = 0.3
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", 0), keep_alive.PingHandler)
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            s = socket.create_connection(("127.0.0.1", srv.server_address[1]))
            s.settimeout(3)
            start = time.time()
            data = s.recv(100)                    # we send nothing: the server must hang up by itself
            self.assertEqual(data, b"")
            self.assertLess(time.time() - start, 2.5)
            s.close()
            srv.shutdown()
        finally:
            keep_alive.PingHandler.timeout = old


class SetupPersonaModelTests(unittest.TestCase):
    def test_no_persona_model_by_default(self):
        import setup_picoclaw
        self.assertIsNone(setup_picoclaw.persona_model_entry({}, "k", 18799, 1200, "default"))

    def test_entry_uses_the_local_proxy_and_a_short_timeout(self):
        import setup_picoclaw
        e = setup_picoclaw.persona_model_entry({"PERSONA_LLM_MODEL": "openai/gemini-2.5-flash-lite"}, "KEY", 18799, 1200, "default")
        self.assertEqual(e["model_name"], "persona-lite")
        self.assertEqual(e["model"], "openai/gemini-2.5-flash-lite")
        self.assertEqual(e["api_base"], "http://127.0.0.1:18799/v1")
        self.assertEqual(e["api_key"], "KEY")
        self.assertEqual(e["request_timeout"], 240)
        e = setup_picoclaw.persona_model_entry({"PERSONA_LLM_MODEL": "m", "PERSONA_LLM_MODEL_NAME": "default", "PERSONA_LLM_TIMEOUT": "abc"},
                                               "K", 1, 100, "default")
        self.assertEqual(e["model_name"], "persona-lite")      # never shadows the main model's name
        self.assertEqual(e["request_timeout"], 100)


if __name__ == "__main__":
    unittest.main()
