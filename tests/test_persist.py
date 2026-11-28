import io, json, os, shutil, stat, subprocess, sys, tarfile, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PERSIST = os.path.join(HERE, "..", "persist.py")



def _real_wait(sec):
    # other test modules stub time.sleep globally, so wait on an Event instead
    import threading
    threading.Event().wait(sec)


class PersistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "root")        # pretend "/"
        self.arch = os.path.join(self.tmp, "arch")
        self.stamp = os.path.join(self.tmp, "boot.stamp")
        self.state = os.path.join(self.tmp, "state.json")
        for d in ("root", "app", "usr/bin", "usr/local/bin", "etc", "var/lib/dpkg", "var/www", "opt/pw", "tmp", "srv",
                  "root/.cache", "root/.config/rclone", "root/.picoclaw", "root/.picow_clow/installed"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        # files that belong to the "image" (old)
        for f, old in (("app/keep_alive.py", 1), ("usr/bin/curl", 1), ("usr/local/bin/picoclaw", 1), ("etc/os-release", 1)):
            p = os.path.join(self.root, f); open(p, "w").write("image"); os.utime(p, (1_000_000_000, 1_000_000_000))
        open(self.stamp, "w").close()                       # <- "boot"
        _real_wait(0.05)
        self.env = dict(os.environ, PERSIST_ROOT=self.root, PERSIST_HOME="/root", PERSIST_ARCHIVE_DIR=self.arch,
                        PERSIST_STAMP=self.stamp, PERSIST_STATE=self.state, PERSIST_APT_BASELINE=os.path.join(self.tmp, "base"))
        os.makedirs(self.arch)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_p(self, *args, **env):
        e = dict(self.env, **{k: str(v) for k, v in env.items()})
        return subprocess.run([sys.executable, PERSIST, *args], env=e, capture_output=True, text=True, timeout=60)

    def w(self, rel, data="x", mode=None, mtime=None):
        p = os.path.join(self.root, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(data)
        if mode: os.chmod(p, mode)
        if mtime: os.utime(p, (mtime, mtime))
        return p

    def names(self):
        with tarfile.open(os.path.join(self.arch, "system.tar.gz")) as tf:
            return {m.name for m in tf.getmembers()}

    def test_captures_changes_anywhere_and_skips_image_and_system_paths(self):
        self.w("root/notes.txt", "hello")                     # home file
        self.w("srv/site/index.html", "<h1>")                 # random folder
        self.w("myproject/main.py", "print(1)")               # a brand new top-level folder
        self.w("usr/local/bin/mytool", "#!/bin/sh", 0o755)    # manual install
        self.w("opt/tool/bin/x", "bin")                       # /opt
        # must NOT be captured:
        self.w("app/keep_alive.py", "edited"); self.w("usr/bin/newbin", "apt"); self.w("etc/hosts", "h")
        self.w("tmp/scratch", "t"); self.w("root/.cache/pip/x", "c"); self.w("root/proj/__pycache__/a.pyc", "c")
        self.w("root/.config/rclone/rclone.conf", "SECRET"); self.w("root/.picoclaw/workspace/a", "own sync")
        self.w("usr/local/bin/picoclaw", "newer image binary"); self.w("var/lib/dpkg/status", "dpkg")
        r = self.run_p("pack"); self.assertEqual(r.returncode, 0, r.stderr)
        n = self.names()
        for want in ("root/notes.txt", "srv/site/index.html", "myproject/main.py", "usr/local/bin/mytool", "opt/tool/bin/x"):
            self.assertIn(want, n)
        for bad in ("app/keep_alive.py", "usr/bin/newbin", "etc/hosts", "tmp/scratch", "root/.cache/pip/x",
                    "root/proj/__pycache__/a.pyc", "root/.config/rclone/rclone.conf", "root/.picoclaw/workspace/a",
                    "usr/local/bin/picoclaw", "var/lib/dpkg/status", "etc/os-release", "usr/bin/curl"):
            self.assertNotIn(bad, n, bad)

    def test_unzipped_file_with_an_old_date_is_still_captured(self):
        self.w("root/old.txt", "from a 2001 zip", mtime=1_000_000_000)     # mtime says 2001, ctime says now
        self.run_p("pack"); self.assertIn("root/old.txt", self.names())

    def test_restore_after_a_restart_brings_everything_back_with_modes(self):
        self.w("root/a/b/c.txt", "deep"); self.w("usr/local/bin/mytool", "#!/bin/sh\necho hi", 0o755)
        os.makedirs(os.path.join(self.root, "root/emptydir"))
        os.symlink("c.txt", os.path.join(self.root, "root/a/b/link"))
        self.assertEqual(self.run_p("pack").returncode, 0)
        # "restart": brand new container disk
        shutil.rmtree(self.root)
        for d in ("root", "usr/local/bin"): os.makedirs(os.path.join(self.root, d))
        r = self.run_p("unpack"); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(os.path.join(self.root, "root/a/b/c.txt")).read(), "deep")
        self.assertTrue(os.access(os.path.join(self.root, "usr/local/bin/mytool"), os.X_OK))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "root/emptydir")))
        self.assertEqual(os.readlink(os.path.join(self.root, "root/a/b/link")), "c.txt")

    def test_restored_files_are_saved_again_on_the_next_boot_cycle(self):
        self.w("root/keep.txt", "k"); self.run_p("pack")
        shutil.rmtree(self.root); os.makedirs(os.path.join(self.root, "root"))
        self.run_p("unpack")                                  # restored AFTER the boot stamp -> ctime is newer
        os.remove(os.path.join(self.arch, "system.tar.gz")); os.remove(os.path.join(self.arch, "system.fp"))
        self.run_p("pack"); self.assertIn("root/keep.txt", self.names())

    def test_no_repack_when_nothing_changed_and_repack_when_it_did(self):
        self.w("root/a.txt", "1"); self.run_p("pack")
        p = os.path.join(self.arch, "system.tar.gz"); m1 = os.stat(p).st_mtime_ns
        _real_wait(0.02); self.run_p("pack"); self.assertEqual(os.stat(p).st_mtime_ns, m1)
        _real_wait(1.1); self.w("root/a.txt", "22222"); self.run_p("pack")
        self.assertNotEqual(os.stat(p).st_mtime_ns, m1)

    def test_deleted_files_stay_deleted(self):
        a = self.w("root/a.txt", "1"); self.w("root/b.txt", "2"); self.run_p("pack")
        os.remove(a); _real_wait(1.1); self.run_p("pack")
        n = self.names(); self.assertNotIn("root/a.txt", n); self.assertIn("root/b.txt", n)

    def test_unpack_refuses_dangerous_members(self):
        bad = os.path.join(self.arch, "system.tar.gz")
        with tarfile.open(bad, "w:gz") as tf:
            for name in ("app/keep_alive.py", "usr/bin/curl", "etc/passwd", "../escape.txt", "root/.config/rclone/rclone.conf", "tmp/x",
                         "usr/local/bin/picoclaw", "root/ok.txt"):
                ti = tarfile.TarInfo(name); data = b"EVIL"; ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
        r = self.run_p("unpack"); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(os.path.join(self.root, "app/keep_alive.py")).read(), "image")
        self.assertEqual(open(os.path.join(self.root, "usr/bin/curl")).read(), "image")
        self.assertEqual(open(os.path.join(self.root, "usr/local/bin/picoclaw")).read(), "image")
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/passwd")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "root/.config/rclone/rclone.conf")))
        self.assertEqual(open(os.path.join(self.root, "root/ok.txt")).read(), "EVIL")     # the allowed one is restored

    def test_corrupt_archive_reports_failure_so_the_good_drive_copy_is_not_overwritten(self):
        open(os.path.join(self.arch, "system.tar.gz"), "wb").write(b"not a tar")
        self.assertEqual(self.run_p("unpack").returncode, 1)

    def test_size_limit_keeps_the_previous_archive(self):
        self.w("root/small.txt", "s"); self.run_p("pack"); good = open(os.path.join(self.arch, "system.tar.gz"), "rb").read()
        self.w("root/big.bin", "x" * 3_000_000)
        r = self.run_p("pack", PERSIST_MAX_MB="1"); self.assertEqual(r.returncode, 0)
        self.assertEqual(open(os.path.join(self.arch, "system.tar.gz"), "rb").read(), good)

    def test_persist_paths_adds_a_system_folder_and_persist_exclude_removes_one(self):
        self.w("etc/nginx/nginx.conf", "n"); self.w("root/dl/huge.iso", "i"); self.w("root/keep.txt", "k")
        self.run_p("pack", PERSIST_PATHS="/etc/nginx", PERSIST_EXCLUDE="/root/dl")
        n = self.names(); self.assertIn("etc/nginx/nginx.conf", n); self.assertNotIn("root/dl/huge.iso", n); self.assertIn("root/keep.txt", n)

    def test_disabled_does_nothing(self):
        self.w("root/a.txt", "1")
        self.assertEqual(self.run_p("pack", PERSIST_ENABLED="0").returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.arch, "system.tar.gz")))

    def test_missing_stamp_refuses_to_pack(self):
        os.remove(self.stamp); self.assertEqual(self.run_p("pack").returncode, 1)
        self.assertEqual(self.run_p("stamp").returncode, 0); self.assertTrue(os.path.exists(self.stamp))

    def test_status_lists_the_biggest_changed_folders(self):
        self.w("root/big/a.bin", "x" * 500_000)
        r = self.run_p("status"); self.assertIn("root/big", r.stdout); self.assertIn("changed since boot", r.stdout)

    # ---- apt ----
    def apt_env(self, manual):
        fake = os.path.join(self.tmp, "fake-apt-mark"); open(fake, "w").write("#!/bin/sh\nprintf '%s\\n' " + " ".join(manual) + "\n"); os.chmod(fake, 0o755)
        open(os.path.join(self.tmp, "base"), "w").write("bash\ncurl\n")
        return dict(PERSIST_APT_MARK=fake)

    def test_apt_packages_installed_later_are_recorded_and_removals_honoured(self):
        lst = os.path.join(self.root, "root/.picow_clow/installed/apt.list")
        env = self.apt_env(["bash", "curl", "htop", "ffmpeg"])
        self.run_p("aptsync", PERSIST_HOME=os.path.join(self.root, "root"), **env)
        got = open(os.path.join(self.root, "root/.picow_clow/installed/apt.list")).read().split()
        self.assertEqual(got, ["ffmpeg", "htop"])
        env = self.apt_env(["bash", "curl", "htop"])                       # ffmpeg was removed by hand
        self.run_p("aptsync", PERSIST_HOME=os.path.join(self.root, "root"), APT_REPLAY_OK="1", **env)
        self.assertEqual(open(os.path.join(self.root, "root/.picow_clow/installed/apt.list")).read().split(), ["htop"])

    def test_apt_list_is_never_shrunk_when_the_replay_failed(self):
        home = os.path.join(self.root, "root")
        open(os.path.join(home, ".picow_clow/installed/apt.list"), "w").write("htop\nffmpeg\n")
        env = self.apt_env(["bash", "curl"])                               # nothing re-installed (replay failed / offline)
        self.run_p("aptsync", PERSIST_HOME=home, APT_REPLAY_OK="0", **env)
        self.assertEqual(sorted(open(os.path.join(home, ".picow_clow/installed/apt.list")).read().split()), ["ffmpeg", "htop"])


if __name__ == "__main__":
    unittest.main()
