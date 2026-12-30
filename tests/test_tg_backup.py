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

    def run_helper(self, home, *args, token=TOKEN, extra=None):
        env = dict(os.environ, HOME=home, TGBAK_URL=self.url, TGBAK_TOKEN=token, TGBAK_TMP=os.path.join(home, "tmpx"),
                   TGBAK_BIN=os.path.join(ROOT, "tgbak.py"), RESTORE_PROGRESS_FILE=os.path.join(home, "rp.json"))
        env.update(extra or {})
        return subprocess.run([sys.executable, os.path.join(ROOT, "tg_backup.py"), *args], env=env,
                              capture_output=True, text=True, timeout=120)

    def w(self, home, rel, data="x"):
        p = os.path.join(home, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(data)

    def names(self):
        return [b["filename"] for b in Fake.backups]

    def seed(self, home):
        self.w(home, ".picow_clow/history/a.txt", "hello")
        self.w(home, ".picow_clow/pyuser/lib/m.py", "print(1)")
        self.w(home, ".picoclaw/workspace/mem.md", "memory")
        self.w(home, ".picoclaw/config.json", "SECRET")
        self.w(home, ".picoclaw/.security.yml", "SECRET")
        self.w(home, ".picoclaw/gateway.log", "log")
        self.w(home, ".picow_clow/cache/big.bin", "cache")
        self.w(home, ".picow_clow/.env", "SECRET")

    def test_full_cycle_uploads_only_changed_parts(self):
        Fake.backups.clear()
        home = tempfile.mkdtemp()
        r = self.run_helper(home, "restore")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)             # nothing stored yet = fresh start

        self.seed(home)
        r = self.run_helper(home, "pack", "full")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        first = len(Fake.backups)
        self.assertGreater(first, 2)                                       # several parts + manifest
        self.assertTrue(any(n.endswith("manifest.json") for n in self.names()))

        r = self.run_helper(home, "pack", "full")                          # nothing changed -> no second upload
        self.assertEqual(r.returncode, 0)
        self.assertIn("unchanged", r.stdout)
        self.assertEqual(len(Fake.backups), first)

        self.w(home, ".picow_clow/history/a.txt", "hello world")           # ONE part changed -> that part + manifest only
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)
        self.assertEqual(len(Fake.backups), first + 2)
        new = self.names()[first:]
        self.assertTrue(any("part-" in n and "history" in n for n in new), new)
        self.assertTrue(any(n.endswith("manifest.json") for n in new), new)
        self.assertFalse(any("pyuser" in n for n in new), new)             # the python packages were NOT sent again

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
        n = len(Fake.backups)
        r = self.run_helper(home2, "pack", "full")                         # restored state == backup -> nothing to upload
        self.assertIn("unchanged", r.stdout)
        self.assertEqual(len(Fake.backups), n)

    def test_big_folders_are_split_into_smaller_parts(self):
        Fake.backups.clear()
        home = tempfile.mkdtemp()
        self.seed(home)
        extra = {"TGBAK_SPLIT_MB": "0.000001"}                             # everything counts as "big"
        self.assertEqual(self.run_helper(home, "pack", "quick", extra=extra).returncode, 0)
        self.assertTrue(any("pyuser" in n and "lib" in n for n in self.names()), self.names())
        n = len(Fake.backups)
        self.w(home, ".picow_clow/pyuser/lib/m.py", "print(22)")
        self.assertEqual(self.run_helper(home, "pack", "quick", extra=extra).returncode, 0)
        self.assertEqual(len(Fake.backups), n + 2)
        home2 = tempfile.mkdtemp()
        self.assertEqual(self.run_helper(home2, "restore").returncode, 0)
        self.assertEqual(open(os.path.join(home2, ".picow_clow/pyuser/lib/m.py")).read(), "print(22)")

    def test_part_missing_on_server_is_uploaded_again(self):
        Fake.backups.clear()
        home = tempfile.mkdtemp()
        self.seed(home)
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)
        Fake.backups[:] = [b for b in Fake.backups if "history" not in b["filename"]]   # server lost it
        n = len(Fake.backups)
        r = self.run_helper(home, "pack", "quick")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("missing on the server", r.stdout)
        self.assertEqual(len(Fake.backups), n + 2)                         # the part + the manifest

    def test_deleted_folder_is_not_restored(self):
        Fake.backups.clear()
        home = tempfile.mkdtemp()
        self.seed(home)
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)
        import shutil
        shutil.rmtree(os.path.join(home, ".picow_clow/history"))
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)
        home2 = tempfile.mkdtemp()
        self.assertEqual(self.run_helper(home2, "restore").returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(home2, ".picow_clow/history")))
        self.assertTrue(os.path.exists(os.path.join(home2, ".picoclaw/workspace/mem.md")))

    def test_old_single_file_backup_is_still_restored_and_migrated(self):
        import io, tarfile
        Fake.backups.clear()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            data = b"old history"
            ti = tarfile.TarInfo(".picow_clow/history/old.txt"); ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
        raw = buf.getvalue()
        Fake.backups.append({"filename": "20250101_000000_hermes-state.tar.gz", "data": raw, "sha": hashlib.sha256(raw).hexdigest()})
        home = tempfile.mkdtemp()
        r = self.run_helper(home, "restore")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(open(os.path.join(home, ".picow_clow/history/old.txt")).read(), "old history")
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)   # migration: parts + manifest now exist
        self.assertTrue(any(n.endswith("manifest.json") for n in self.names()))
        home2 = tempfile.mkdtemp()
        self.assertEqual(self.run_helper(home2, "restore").returncode, 0)
        self.assertEqual(open(os.path.join(home2, ".picow_clow/history/old.txt")).read(), "old history")

    def test_wrong_token_fails(self):
        home = tempfile.mkdtemp()
        self.assertEqual(self.run_helper(home, "restore", token="nope").returncode, 2)

    def test_unreachable_server_fails_restore_not_fresh(self):
        home = tempfile.mkdtemp()
        env = dict(os.environ, HOME=home, TGBAK_URL="http://127.0.0.1:1", TGBAK_TOKEN=TOKEN, TGBAK_TMP=home + "/t",
                   TGBAK_BIN=os.path.join(ROOT, "tgbak.py"), RESTORE_PROGRESS_FILE=home + "/rp.json")
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tg_backup.py"), "restore"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)             # an unreachable server must NEVER look like "fresh start"


    def test_restore_succeeds_while_binary_is_running_no_etxtbsy(self):
        """Restoring over a currently executing binary (like webterm/ttyd) must NOT fail with Errno 26 Text file busy."""
        import shutil, stat
        sleep_bin = shutil.which("sleep")
        if not sleep_bin:
            self.skipTest("sleep binary not found")
        Fake.backups.clear()
        home = tempfile.mkdtemp()
        ttyd = os.path.join(home, ".picoclaw/workspace/dashboards/webterm/ttyd")
        os.makedirs(os.path.dirname(ttyd), exist_ok=True)
        shutil.copy2(sleep_bin, ttyd)
        os.chmod(ttyd, 0o755)
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)

        # Launch the exact binary so Linux holds its text inode busy (ETXTBSY on in-place open('wb'))
        proc = subprocess.Popen([ttyd, "30"])
        try:
            r = self.run_helper(home, "restore")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn("Text file busy", r.stdout + r.stderr)
            self.assertIsNone(proc.poll())  # running process was not killed
            self.assertTrue(os.stat(ttyd).st_mode & stat.S_IXUSR)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_restore_overwrites_readonly_file_and_symlink_atomically(self):
        Fake.backups.clear()
        home = tempfile.mkdtemp()
        ro = os.path.join(home, ".picoclaw/workspace/ro.txt")
        self.w(home, ".picoclaw/workspace/ro.txt", "v1")
        os.chmod(ro, 0o444)
        link = os.path.join(home, ".picoclaw/workspace/link.txt")
        os.symlink("ro.txt", link)
        self.assertEqual(self.run_helper(home, "pack", "quick").returncode, 0)

        # Re-restore onto the same directory with existing 0444 file and symlink
        r = self.run_helper(home, "restore")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(ro) as fh:
            self.assertEqual(fh.read(), "v1")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), "ro.txt")

if __name__ == "__main__":
    unittest.main()
