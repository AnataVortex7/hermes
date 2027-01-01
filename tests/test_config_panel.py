import base64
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

import config_panel
import keep_alive
import webguard


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ConfigPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        http.server.ThreadingHTTPServer.daemon_threads = True
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", cls.port), keep_alive.PingHandler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cfg_test_")
        self.mock_root = os.path.join(self.tmp, "root")
        os.makedirs(os.path.join(self.mock_root, ".picoclaw", "workspace"))
        os.makedirs(os.path.join(self.mock_root, "scripts"))
        os.makedirs(os.path.join(self.mock_root, "media"))

        with open(os.path.join(self.mock_root, ".env"), "w", encoding="utf-8") as f:
            f.write("API_KEY=secret123\nDEBUG=1\n")
        with open(os.path.join(self.mock_root, ".bashrc"), "w", encoding="utf-8") as f:
            f.write("export PATH=$PATH:/usr/local/bin\n")
        with open(os.path.join(self.mock_root, ".picoclaw", "config.json"), "w", encoding="utf-8") as f:
            f.write('{"model":"gpt-4o"}\n')
        with open(os.path.join(self.mock_root, "scripts", "run.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho hello\n")
        os.chmod(os.path.join(self.mock_root, "scripts", "run.sh"), 0o755)
        with open(os.path.join(self.mock_root, "media", "clip.mp4"), "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"A" * 2048)

        self._old_root = os.environ.get("CONFIG_FS_ROOT")
        os.environ["CONFIG_FS_ROOT"] = self.mock_root

        self._old_auth = keep_alive.UI_BASIC_AUTH
        self._old_guard = keep_alive.GUARD
        keep_alive.UI_BASIC_AUTH = "admin:s3cr3t"
        self.state_file = os.path.join(self.tmp, "guard.json")
        keep_alive.GUARD = webguard.Guard(
            auth_fn=lambda: keep_alive.UI_BASIC_AUTH,
            state_file=self.state_file,
            max_fail=5,
            block_secs=300,
            trust_proxy=0,
        )

    def tearDown(self):
        if self._old_root is None:
            os.environ.pop("CONFIG_FS_ROOT", None)
        else:
            os.environ["CONFIG_FS_ROOT"] = self._old_root
        keep_alive.UI_BASIC_AUTH = self._old_auth
        keep_alive.GUARD = self._old_guard
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            data = r.read()
            return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data
        finally:
            conn.close()

    def login_cookie(self):
        st, hdrs, _ = self.req(
            "POST",
            "/_login",
            urllib.parse.urlencode({"password": "s3cr3t", "next": "/config/files"}),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(st, 303)
        self.assertEqual(hdrs["location"], "/config/files")
        return hdrs["set-cookie"].split(";", 1)[0]

    def test_auth_required_and_html_served(self):
        st, hdrs, _ = self.req("GET", "/config/files", headers={"Accept": "text/html"})
        self.assertEqual(st, 302)
        self.assertIn("/_login?next=/config/files", hdrs["location"])

        st, _, _ = self.req("GET", "/config/files/api/list")
        self.assertEqual(st, 401)

        cookie = self.login_cookie()
        st, hdrs, body = self.req("GET", "/config/files", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        self.assertIn(b"Hermes /config/files", body)

    def test_list_shows_hidden_files_and_folders(self):
        cookie = self.login_cookie()
        st, _, body = self.req("GET", "/config/files/api/list", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        data = json.loads(body)
        names = [x["name"] for x in data["items"]]
        self.assertIn(".env", names)
        self.assertIn(".bashrc", names)
        self.assertIn(".picoclaw", names)
        self.assertIn("scripts", names)

        st, _, body = self.req("GET", "/config/files/api/list?show_hidden=0", headers={"Cookie": cookie})
        names_no_hidden = [x["name"] for x in json.loads(body)["items"]]
        self.assertNotIn(".env", names_no_hidden)
        self.assertIn("scripts", names_no_hidden)

    def test_tree_and_search_hidden_nested(self):
        cookie = self.login_cookie()
        st, _, body = self.req("GET", "/config/files/api/tree", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        dirs = [d["name"] for d in json.loads(body)["dirs"]]
        self.assertIn(".picoclaw", dirs)

        st, _, body = self.req("GET", "/config/files/api/search?q=config.json", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        paths = [x["path"] for x in json.loads(body)["items"]]
        self.assertIn(".picoclaw/config.json", paths)

    def test_read_edit_realtime_save_preserves_perms(self):
        cookie = self.login_cookie()
        st, _, body = self.req("GET", "/config/files/api/read?path=scripts/run.sh", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        d = json.loads(body)
        self.assertFalse(d["is_binary"])
        self.assertIn("echo hello", d["content"])

        st, _, body = self.req(
            "POST",
            "/config/files/api/save",
            json.dumps({"path": "scripts/run.sh", "content": "#!/bin/bash\necho updated\n"}),
            {"Cookie": cookie, "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])
        full = os.path.join(self.mock_root, "scripts", "run.sh")
        with open(full, encoding="utf-8") as f:
            self.assertEqual(f.read(), "#!/bin/bash\necho updated\n")
        self.assertEqual(os.stat(full).st_mode & 0o777, 0o755)

    def test_upload_replace_and_range_stream(self):
        cookie = self.login_cookie()
        payload = b"\x89PNG\r\n\x1a\nFAKEPNGDATA123456"
        st, _, body = self.req(
            "PUT",
            "/config/files/api/upload?path=media/logo.png&overwrite=1",
            payload,
            {"Cookie": cookie, "Content-Length": str(len(payload))},
        )
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(body)["replaced"])

        # Replace the same file
        payload2 = b"\x89PNG\r\n\x1a\nREPLACEDPNGDATA999"
        st, _, body = self.req(
            "PUT",
            "/config/files/api/upload?path=media/logo.png&overwrite=1",
            payload2,
            {"Cookie": cookie, "Content-Length": str(len(payload2))},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["replaced"])

        # Range streaming for video
        st, hdrs, chunk = self.req(
            "GET",
            "/config/files/api/raw?path=media/clip.mp4",
            headers={"Cookie": cookie, "Range": "bytes=0-15"},
        )
        self.assertEqual(st, 206)
        self.assertEqual(len(chunk), 16)
        self.assertEqual(hdrs["content-type"], "video/mp4")

    def test_create_mkdir_rename_delete_and_traversal_blocked(self):
        cookie = self.login_cookie()
        st, _, _ = self.req(
            "POST",
            "/config/files/api/mkdir",
            json.dumps({"path": ".new_hidden_dir"}),
            {"Cookie": cookie, "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(os.path.isdir(os.path.join(self.mock_root, ".new_hidden_dir")))

        st, _, _ = self.req(
            "POST",
            "/config/files/api/create",
            json.dumps({"path": ".new_hidden_dir/.secret", "content": "TOKEN=abc"}),
            {"Cookie": cookie, "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)

        st, _, _ = self.req(
            "POST",
            "/config/files/api/rename",
            json.dumps({"path": ".new_hidden_dir/.secret", "new_name": ".secret_v2"}),
            {"Cookie": cookie, "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(os.path.isfile(os.path.join(self.mock_root, ".new_hidden_dir", ".secret_v2")))

        st, _, _ = self.req(
            "POST",
            "/config/files/api/delete",
            json.dumps({"path": ".new_hidden_dir"}),
            {"Cookie": cookie, "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)
        self.assertFalse(os.path.exists(os.path.join(self.mock_root, ".new_hidden_dir")))

        # Path traversal must be rejected with 403
        st, _, _ = self.req("GET", "/config/files/api/read?path=../../etc/passwd", headers={"Cookie": cookie})
        self.assertEqual(st, 403)

    def test_basic_auth_works_too(self):
        tok = base64.b64encode(b"admin:s3cr3t").decode()
        st, _, body = self.req("GET", "/config/files/api/info", headers={"Authorization": f"Basic {tok}"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["root"], os.path.realpath(self.mock_root))


if __name__ == "__main__":
    unittest.main()
