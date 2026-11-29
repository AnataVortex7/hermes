"""End-to-end test of tg_backup.py + tgbak.py against a tiny fake tgstorage server (same /hapi/rclone/* API)."""
import hashlib
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "bk_tok_test"


class Fake(http.server.BaseHTTPRequestHandler):
    backups = []          # newest last
    uploads = {}

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _auth(self):
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            self._json({"ok": False, "msg": "bad token"}, 401)
            return False
        return True

    def do_GET(self):
        if not self._auth():
            return
        u = urllib.parse.urlparse(self.path)
        if u.path == "/hapi/rclone/list":
            self._json({"ok": True, "name": "t", "limit_mb": 10240, "backups": [
                {"filename": b["filename"], "size": len(b["data"]), "parts": 1, "sha256": b["sha"], "on_telegram": True,
                 "on_disk": True, "lost": False} for b in reversed(Fake.backups)]})
        elif u.path == "/hapi/rclone/restore":
            fn = urllib.parse.parse_qs(u.query).get("file", [None])[0]
            b = next((x for x in Fake.backups if x["filename"] == fn), Fake.backups[-1] if Fake.backups else None)
            if not b:
                return self._json({"ok": False, "msg": "none"}, 404)
            self.send_response(200)
            self.send_header("Content-Length", str(len(b["data"]))); self.send_header("X-Backup-SHA256", b["sha"])
            self.send_header("X-Backup-Name", b["filename"]); self.send_header("X-Backup-Parts", "1"); self.end_headers()
            self.wfile.write(b["data"])
        else:
            self._json({"ok": False}, 404)

    def do_POST(self):
        if not self._auth():
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if self.path == "/hapi/rclone/upload/start":
            d = json.loads(body)
            uid = "u%d" % len(Fake.uploads)
            Fake.uploads[uid] = {"name": d["name"], "data": b""}
            self._json({"ok": True, "id": uid, "offset": 0})
        elif self.path.endswith("/finish"):
            uid = self.path.split("/")[-2]
            up = Fake.uploads[uid]
            sha = hashlib.sha256(up["data"]).hexdigest()
            fname = "20260101_%06d_%s" % (len(Fake.backups), up["name"])
            Fake.backups.append({"filename": fname, "data": up["data"], "sha": sha})
            self._json({"ok": True, "filename": fname, "size": len(up["data"]), "parts": 1, "sha256": sha,
                        "md5": hashlib.md5(up["data"]).hexdigest()})
        else:
            self._json({"ok": True})

    def do_PUT(self):
        if not self._auth():
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        uid = urllib.parse.urlparse(self.path).path.split("/")[-1]
        Fake.uploads[uid]["data"] += body
        self._json({"ok": True, "offset": len(Fake.uploads[uid]["data"])})


class TgBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Fake.backups, Fake.uploads = [], {}
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def run_helper(self, home, *args, token=TOKEN):
        env = dict(os.environ, HOME=home, TGBAK_URL=self.url, TGBAK_TOKEN=token, TGBAK_TMP=os.path.join(home, "tmpx"),
                   TGBAK_BIN=os.path.join(ROOT, "tgbak.py"), RESTORE_PROGRESS_FILE=os.path.join(home, "rp.json"))
        return subprocess.run([sys.executable, os.path.join(ROOT, "tg_backup.py"), *args], env=env,
                              capture_output=True, text=True, timeout=120)

    def w(self, home, rel, data="x"):
        p = os.path.join(home, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(data)

    def test_full_cycle(self):
        Fake.backups.clear()
        home = tempfile.mkdtemp()
        r = self.run_helper(home, "restore")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)             # nothing stored yet = fresh start

        self.w(home, ".picow_clow/history/a.txt", "hello")
        self.w(home, ".picow_clow/pyuser/lib/m.py", "print(1)")
        self.w(home, ".picoclaw/workspace/mem.md", "memory")
        self.w(home, ".picoclaw/config.json", "SECRET")
        self.w(home, ".picoclaw/.security.yml", "SECRET")
        self.w(home, ".picoclaw/gateway.log", "log")
        self.w(home, ".picow_clow/cache/big.bin", "cache")
        self.w(home, ".picow_clow/.env", "SECRET")
        r = self.run_helper(home, "pack", "full")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(Fake.backups), 1)

        r = self.run_helper(home, "pack", "full")                          # nothing changed -> no second upload
        self.assertEqual(r.returncode, 0)
        self.assertIn("unchanged", r.stdout)
        self.assertEqual(len(Fake.backups), 1)

        self.w(home, ".picow_clow/history/a.txt", "hello world")           # change -> new version
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)
        self.assertEqual(len(Fake.backups), 2)

        home2 = tempfile.mkdtemp()                                         # brand-new container
        r = self.run_helper(home2, "restore")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(open(os.path.join(home2, ".picow_clow/history/a.txt")).read(), "hello world")
        self.assertEqual(open(os.path.join(home2, ".picow_clow/pyuser/lib/m.py")).read(), "print(1)")
        self.assertEqual(open(os.path.join(home2, ".picoclaw/workspace/mem.md")).read(), "memory")
        for gone in (".picoclaw/config.json", ".picoclaw/.security.yml", ".picoclaw/gateway.log",
                     ".picow_clow/cache/big.bin", ".picow_clow/.env"):
            self.assertFalse(os.path.exists(os.path.join(home2, gone)), gone)
        st = json.load(open(os.path.join(home2, "rp.json")))
        self.assertEqual((st["stage"], st["percent"]), ("restored", 100.0))
        r = self.run_helper(home2, "pack", "full")                         # restored state == backup -> nothing to upload
        self.assertIn("unchanged", r.stdout)
        self.assertEqual(len(Fake.backups), 2)

    def test_wrong_token_fails(self):
        home = tempfile.mkdtemp()
        self.assertEqual(self.run_helper(home, "restore", token="nope").returncode, 2)

    def test_unreachable_server_fails_restore_not_fresh(self):
        home = tempfile.mkdtemp()
        env = dict(os.environ, HOME=home, TGBAK_URL="http://127.0.0.1:1", TGBAK_TOKEN=TOKEN, TGBAK_TMP=home + "/t",
                   TGBAK_BIN=os.path.join(ROOT, "tgbak.py"), RESTORE_PROGRESS_FILE=home + "/rp.json")
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tg_backup.py"), "restore"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)             # an unreachable server must NEVER look like "fresh start"


if __name__ == "__main__":
    unittest.main()
