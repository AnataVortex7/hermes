import base64, hashlib, http.client, http.server, json, os, socket, sys, tempfile, threading, time, unittest, urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import keep_alive  # noqa: E402
import portproxy   # noqa: E402
import webguard    # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p



def _real_wait(sec):
    # other test modules stub time.sleep globally, so wait on an Event instead
    import threading
    threading.Event().wait(sec)


class App(http.server.BaseHTTPRequestHandler):
    """A pretend internal service."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        seen = {"path": self.path, "cookie": self.headers.get("Cookie"), "host": self.headers.get("Host"),
                "prefix": self.headers.get("X-Forwarded-Prefix"), "xff": self.headers.get("X-Forwarded-For"),
                "auth": self.headers.get("Authorization")}
        if self.path == "/redir":
            self.send_response(302); self.send_header("Location", "/target"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if self.path == "/redir-abs":
            self.send_response(302); self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/abs"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if self.path == "/html":
            data = b'<a href="/x">x</a><img src="/i.png"><a href="//cdn/y">y</a><a href="rel">r</a>'
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(data)))
            self.send_header("Set-Cookie", "sid=1; Path=/; HttpOnly"); self.end_headers(); self.wfile.write(data); return
        if self.path == "/stream":                     # no Content-Length: body ends when the connection closes
            self.send_response(200); self.send_header("Content-Type", "text/plain"); self.send_header("Connection", "close"); self.end_headers()
            for i in range(3):
                self.wfile.write(b"chunk%d;" % i); self.wfile.flush()
            self.close_connection = True; return
        if self.path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            self.send_response(101); self.send_header("Upgrade", "websocket"); self.send_header("Connection", "Upgrade"); self.end_headers()
            self.wfile.flush()
            data = self.rfile.read1(100) if hasattr(self.rfile, "read1") else self.connection.recv(100)
            self.wfile.write(b"echo:" + data); self.wfile.flush(); self.close_connection = True; return
        data = json.dumps(seen).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        data = json.dumps({"got": body.decode(), "path": self.path}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        http.server.ThreadingHTTPServer.daemon_threads = True
        cls.state = os.path.join(tempfile.mkdtemp(), "guard.json")
        cls.port = free_port()
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", cls.port), keep_alive.PingHandler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.app_port = free_port()
        cls.app = http.server.ThreadingHTTPServer(("127.0.0.1", cls.app_port), App)
        threading.Thread(target=cls.app.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown(); cls.app.shutdown()

    def setUp(self):
        keep_alive.UI_BASIC_AUTH = "me:Correct-Horse-1"
        keep_alive.GUARD = webguard.Guard(auth_fn=lambda: keep_alive.UI_BASIC_AUTH, state_file=self.state,
                                          max_fail=3, block_secs=3 * 3600, trust_proxy=1)
        keep_alive.PUBLIC_PORT = self.port
        self.n = 0

    # helper: every call gets its own fake client IP through X-Forwarded-For (what Koyeb/Render would add)
    def req(self, method, path, body=None, headers=None, ip="198.51.100.7"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"X-Forwarded-For": ip, "Accept": "text/html"}
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data

    def login(self, pw="Correct-Horse-1", ip="198.51.100.7", nxt="/memory"):
        return self.req("POST", "/_login", urllib.parse.urlencode({"password": pw, "next": nxt}),
                        {"Content-Type": "application/x-www-form-urlencoded"}, ip=ip)

    def cookie(self, ip="198.51.100.7"):
        st, h, _ = self.login(ip=ip)
        self.assertEqual(st, 303)
        return h["set-cookie"].split(";")[0]

    # ── access control ──
    def test_port_url_needs_login_browsers_get_the_form_scripts_get_401(self):
        st, h, _ = self.req("GET", f"/{self.app_port}/hello")
        self.assertEqual(st, 302)
        self.assertTrue(h["location"].startswith("/_login?next="))
        st, h, body = self.req("GET", f"/{self.app_port}/hello", headers={"Accept": "application/json"})
        self.assertEqual(st, 401)

    def test_login_sets_httponly_cookie_and_redirects_to_next(self):
        st, h, _ = self.login(nxt=f"/{self.app_port}/hello")
        self.assertEqual(st, 303)
        self.assertEqual(h["location"], f"/{self.app_port}/hello")
        self.assertIn("HttpOnly", h["set-cookie"]); self.assertIn("SameSite=Lax", h["set-cookie"])

    def test_open_redirect_is_not_possible_through_next(self):
        st, h, _ = self.login(nxt="//evil.example/x")
        self.assertEqual(h["location"], "/memory")
        st, h, _ = self.login(nxt="https://evil.example/")
        self.assertEqual(h["location"], "/memory")

    def test_three_wrong_passwords_block_the_ip_for_three_hours_and_even_the_right_one_is_refused(self):
        ip = "203.0.113.50"
        st, _, body = self.login("wrong1", ip=ip); self.assertEqual(st, 200); self.assertNotIn(b"attempt", body)
        st, _, body = self.login("wrong2", ip=ip); self.assertEqual(st, 200); self.assertNotIn(b"attempt", body)
        st, h, body = self.login("wrong3", ip=ip)
        self.assertEqual(st, 429); self.assertIn(b"3 h", body); self.assertEqual(int(h["retry-after"]), 3 * 3600)
        st, _, _ = self.login("Correct-Horse-1", ip=ip)           # the correct password does not help during the block
        self.assertEqual(st, 429)
        st, _, _ = self.req("GET", f"/{self.app_port}/", ip=ip)   # and the ports are shut too
        self.assertEqual(st, 429)
        st, _, _ = self.login("Correct-Horse-1", ip="203.0.113.51")   # another visitor is not affected
        self.assertEqual(st, 303)

    def test_wrong_tries_on_different_entry_points_add_up(self):
        ip = "203.0.113.60"
        bad = {"Authorization": "Basic " + base64.b64encode(b"me:nope").decode()}
        self.req("GET", "/picoclaw", headers=bad, ip=ip)                       # 1  (picoclaw Basic)
        self.req("GET", f"/{self.app_port}/", headers=bad, ip=ip)              # 2  (port proxy Basic)
        self.login("nope", ip=ip)                                              # 3  (login form)
        self.assertEqual(self.req("GET", "/api/ports", headers={"Accept": "application/json"}, ip=ip)[0], 429)

    def test_ip_is_taken_from_the_proxy_side_of_x_forwarded_for_so_it_cannot_be_dodged(self):
        for i in range(3):    # the attacker changes the LEFT value each time; our proxy always appends the real IP on the right
            self.login("nope", ip=f"10.9.9.{i}, 203.0.113.70")
        st, _, _ = self.login("Correct-Horse-1", ip="1.1.1.1, 203.0.113.70")
        self.assertEqual(st, 429)

    def test_without_ui_basic_auth_remote_ports_are_off_not_open(self):
        keep_alive.UI_BASIC_AUTH = ""
        st, _, body = self.req("GET", f"/{self.app_port}/")
        self.assertEqual(st, 503); self.assertIn(b"UI_BASIC_AUTH", body)
        self.assertEqual(self.req("GET", "/api/ports", headers={"Accept": "application/json"})[0], 503)

    # ── proxying ──
    def test_logged_in_request_reaches_the_internal_port_with_the_prefix_stripped(self):
        ck = self.cookie()
        st, _, body = self.req("GET", f"/{self.app_port}/a/b?x=1", headers={"Cookie": ck + "; app=keep"})
        self.assertEqual(st, 200)
        d = json.loads(body)
        self.assertEqual(d["path"], "/a/b?x=1")
        self.assertEqual(d["prefix"], f"/{self.app_port}")
        self.assertEqual(d["host"], f"127.0.0.1:{self.app_port}")
        self.assertEqual(d["cookie"], "app=keep")                 # OUR login cookie never reaches the app
        self.assertEqual(d["xff"], "198.51.100.7")
        self.assertIsNone(d["auth"])

    def test_basic_auth_also_works_for_scripts(self):
        ok = {"Authorization": "Basic " + base64.b64encode(b"me:Correct-Horse-1").decode(), "Accept": "application/json"}
        st, _, body = self.req("GET", f"/{self.app_port}/ping", headers=ok)
        self.assertEqual(st, 200); self.assertEqual(json.loads(body)["path"], "/ping")

    def test_bare_port_url_gets_a_trailing_slash(self):
        ck = self.cookie()
        st, h, _ = self.req("GET", f"/{self.app_port}", headers={"Cookie": ck})
        self.assertEqual((st, h["location"]), (302, f"/{self.app_port}/"))

    def test_post_body_is_forwarded(self):
        ck = self.cookie()
        st, _, body = self.req("POST", f"/{self.app_port}/save", body=b"hello", headers={"Cookie": ck, "Content-Type": "text/plain"})
        self.assertEqual(json.loads(body), {"got": "hello", "path": "/save"})

    def test_redirects_html_links_and_cookie_paths_are_rewritten(self):
        ck = self.cookie(); p = self.app_port
        st, h, _ = self.req("GET", f"/{p}/redir", headers={"Cookie": ck}); self.assertEqual(h["location"], f"/{p}/target")
        st, h, _ = self.req("GET", f"/{p}/redir-abs", headers={"Cookie": ck}); self.assertEqual(h["location"], f"/{p}/abs")
        st, h, body = self.req("GET", f"/{p}/html", headers={"Cookie": ck})
        self.assertIn(f'href="/{p}/x"'.encode(), body); self.assertIn(f'src="/{p}/i.png"'.encode(), body)
        self.assertIn(b'href="//cdn/y"', body); self.assertIn(b'href="rel"', body)
        self.assertIn(f"Path=/{p}/".encode(), h["set-cookie"].encode())

    def test_response_without_content_length_is_streamed_to_the_end(self):
        ck = self.cookie()
        st, _, body = self.req("GET", f"/{self.app_port}/stream", headers={"Cookie": ck})
        self.assertEqual(body, b"chunk0;chunk1;chunk2;")

    def test_closed_port_gives_a_clear_502_and_the_public_port_itself_is_refused(self):
        ck = self.cookie()
        st, _, body = self.req("GET", f"/{free_port()}/", headers={"Cookie": ck}); self.assertEqual(st, 502); self.assertIn(b"Nothing is listening", body)
        st, _, _ = self.req("GET", f"/{self.port}/", headers={"Cookie": ck}); self.assertEqual(st, 403)      # would loop forever
        st, _, _ = self.req("GET", "/1055/", headers={"Cookie": ck}); self.assertEqual(st, 403)

    def test_websocket_upgrade_is_tunnelled(self):
        ck = self.cookie()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall((f"GET /{self.app_port}/ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: abc==\r\nSec-WebSocket-Version: 13\r\nX-Forwarded-For: 198.51.100.7\r\nCookie: {ck}\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += s.recv(4096)
        self.assertIn(b"101", buf.split(b"\r\n")[0])
        s.sendall(b"ping")
        got = b""
        deadline = time.time() + 5
        while b"echo:ping" not in got and time.time() < deadline:
            got += s.recv(4096)
        s.close()
        self.assertIn(b"echo:ping", got)

    def test_websocket_without_login_is_not_tunnelled(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall((f"GET /{self.app_port}/ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nX-Forwarded-For: 198.51.100.7\r\n\r\n").encode())
        self.assertIn(b" 401 ", s.recv(4096).split(b"\r\n")[0] + b" ")
        s.close()

    # ── dashboard list ──
    def test_api_ports_lists_live_ports_and_updates_by_itself(self):
        ck = self.cookie()
        st, _, body = self.req("GET", "/api/ports", headers={"Cookie": ck, "Accept": "application/json"})
        ports = {p["port"] for p in json.loads(body)["ports"]}
        self.assertIn(self.app_port, ports)
        self.assertNotIn(self.port, ports)                               # the public port itself is not listed
        newp = free_port()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", newp), App)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st, _, body = self.req("GET", "/api/ports", headers={"Cookie": ck, "Accept": "application/json"})
            self.assertIn(newp, {p["port"] for p in json.loads(body)["ports"]})     # a NEW port shows up without any registration
        finally:
            srv.shutdown(); srv.server_close()
        _real_wait(0.2)
        st, _, body = self.req("GET", "/api/ports", headers={"Cookie": ck, "Accept": "application/json"})
        self.assertNotIn(newp, {p["port"] for p in json.loads(body)["ports"]})      # and disappears again

    def test_dashboard_has_the_ports_card(self):
        st, _, body = self.req("GET", "/memory")
        self.assertEqual(st, 200); self.assertIn(b'id="ports-table"', body)

    def test_parse_path(self):
        self.assertEqual(portproxy.parse_path("/8100/a/b?x=1"), (8100, "/a/b", "?x=1", False))
        self.assertEqual(portproxy.parse_path("/8100")[3], True)
        self.assertEqual(portproxy.parse_path("/8100?x=1")[2], "?x=1")
        self.assertIsNone(portproxy.parse_path("/memory"))
        self.assertIsNone(portproxy.parse_path("/80abc/"))
        self.assertIsNone(portproxy.parse_path("/picoclaw/18800"))


if __name__ == "__main__":
    unittest.main()
