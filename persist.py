#!/usr/bin/env python3
"""persist.py - everything you change on this container's disk survives a restart / redeploy.

Koyeb/Render start a fresh container from the image every time, so by default every file you create, every folder you
unzip, every program you install from the terminal is gone after a restart. This tool closes that gap:

  * It finds every file/folder/symlink that was created or changed AFTER this boot (inode change time, so files that
    keep an old date - `unzip`, `cp -p`, `wget` - are caught too) and packs them into ONE archive,
    ~/.picow_clow/archives/system.tar.gz, which start.sh's normal Drive sync uploads (one file instead of thousands:
    Google Drive handles ~1 small file per second, so a file-by-file sync would take hours to restore).
  * After the Drive restore the archive is unpacked back to the same paths.
  * apt packages: the list of packages you installed (compared with /etc/image-apt-manual, the image's own list) is kept in
    ~/.picow_clow/installed/apt.list and re-installed on boot (their files live in /usr, which is image-managed).

Not captured (on purpose - they belong to the image, and an old copy must never overwrite a newer image):
  /app (the code from GitHub), /usr (except /usr/local), /bin /sbin /lib*, /etc, /var (except /var/www /var/opt /var/local),
  /proc /sys /dev /run /tmp, caches (~/.cache, ~/.npm/_cacache, any .cache / __pycache__), ~/.config/rclone (secrets, rebuilt
  from the env at boot), ~/.picoclaw and ~/.picow_clow (own sync), /usr/local/bin/{picoclaw,tailscale,tailscaled}.
  Need one of the excluded places? PERSIST_PATHS="/etc/nginx /app/data" adds them.  Too big? PERSIST_EXCLUDE="/root/dl".
Files you DELETE stay deleted (the archive is rebuilt from the current state); `apt remove` is honoured too.

Commands:  pack [full|quick] | unpack | aptsync | stamp | status
Env: PERSIST_ENABLED(1) PERSIST_MAX_MB(1500) PERSIST_PATHS PERSIST_EXCLUDE PERSIST_QUICK_SECS(15) PERSIST_STAMP(/tmp/persist.boot)
     (tests only: PERSIST_ROOT PERSIST_HOME PERSIST_ARCHIVE_DIR PERSIST_APT_MARK PERSIST_APT_BASELINE PERSIST_STATE)
Exit codes: 0 ok / nothing to do, 1 failed (an unpack that fails makes start.sh switch the system backup off for this run,
so a broken restore can never overwrite the good archive on Drive).
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time

ROOT = os.environ.get("PERSIST_ROOT", "/") or "/"
HOME = (os.environ.get("PERSIST_HOME") or os.path.expanduser("~")).rstrip("/") or "/root"
ARCH_DIR = os.environ.get("PERSIST_ARCHIVE_DIR") or os.path.join(HOME, ".picow_clow", "archives")
ARCHIVE = os.path.join(ARCH_DIR, "system.tar.gz")
FPFILE = os.path.join(ARCH_DIR, "system.fp")
STAMP = os.environ.get("PERSIST_STAMP", "/tmp/persist.boot")
STATE = os.environ.get("PERSIST_STATE", "/tmp/persist.state.json")
ENABLED = os.environ.get("PERSIST_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
MAX_BYTES = int(float(os.environ.get("PERSIST_MAX_MB", "1500") or 1500) * 1024 * 1024)
QUICK_SECS = float(os.environ.get("PERSIST_QUICK_SECS", "15") or 15)
INSTALLED = os.path.join(HOME, ".picow_clow", "installed")
APT_MARK = os.environ.get("PERSIST_APT_MARK", "apt-mark")
APT_BASELINE = os.environ.get("PERSIST_APT_BASELINE", "/etc/image-apt-manual")


def _split(v):
    return [x for x in (v or "").replace(":", " ").replace(",", " ").split() if x.startswith("/")]


# never captured, never restored (even if someone puts them in PERSIST_PATHS)
HARD = ["/proc", "/sys", "/dev", "/run", "/tmp",
        HOME + "/.cache", HOME + "/.npm/_cacache", HOME + "/.config/rclone", HOME + "/.config/tgbak.json", HOME + "/.picoclaw", HOME + "/.picow_clow",
        "/usr/local/bin/picoclaw", "/usr/local/bin/tailscale", "/usr/local/bin/tailscaled",
        "/etc/picoclaw-version", "/etc/image-apt-manual"] + _split(os.environ.get("PERSIST_EXCLUDE"))
# owned by the image / package manager: skipped unless inside one of EXTRA
SOFT = ["/app", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/boot", "/etc", "/usr", "/var", "/opt/pw", "/lost+found"]
EXTRA = ["/usr/local", "/var/www", "/var/opt", "/var/local"] + _split(os.environ.get("PERSIST_PATHS"))
SKIP_DIRNAMES = {".cache", "__pycache__"}


def real(p):
    return os.path.join(ROOT, p.lstrip("/")) if ROOT != "/" else p


def _under(p, base):
    return p == base or p.startswith(base.rstrip("/") + "/")


def allowed(p):
    """may this (logical, absolute) path be captured / restored?"""
    if any(_under(p, h) for h in HARD):
        return False
    if any(part in SKIP_DIRNAMES for part in p.split("/")):
        return False
    if any(_under(p, s) for s in SOFT):
        return any(_under(p, e) for e in EXTRA)
    return True


def _ancestor_of_extra(p):
    return any(_under(e, p) and e != p for e in EXTRA)


def _stamp_ns():
    try:
        return os.stat(STAMP).st_mtime_ns
    except OSError:
        return None


def scan(stamp_ns):
    """-> list of (logical_path, lstat) changed since the stamp."""
    out = []
    try:
        root_dev = os.lstat(ROOT).st_dev
    except OSError:
        return out
    stack = ["/"]
    while stack:
        d = stack.pop()
        try:
            it = list(os.scandir(real(d)))
        except OSError:
            continue
        for e in it:
            lp = (d.rstrip("/") + "/" + e.name)
            if any(_under(lp, h) for h in HARD) or (e.name in SKIP_DIRNAMES):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_dev != root_dev:                       # another mount (volume, tmpfs): not ours to copy
                continue
            ok = allowed(lp)
            if ok and st.st_ctime_ns > stamp_ns and (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                out.append((lp, st))
            if stat.S_ISDIR(st.st_mode) and (ok or _ancestor_of_extra(lp)):
                stack.append(lp)
    out.sort(key=lambda x: x[0])
    return out


def fingerprint(entries):
    h = hashlib.md5()
    for lp, st in entries:
        if stat.S_ISDIR(st.st_mode):
            h.update(f"d|{lp}|{st.st_mode & 0o7777}\n".encode("utf-8", "surrogateescape"))
        elif stat.S_ISLNK(st.st_mode):
            try:
                tgt = os.readlink(real(lp))
            except OSError:
                tgt = "?"
            h.update(f"l|{lp}|{tgt}\n".encode("utf-8", "surrogateescape"))
        else:
            h.update(f"f|{lp}|{st.st_size}|{int(st.st_mtime)}|{st.st_mode & 0o7777}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def _notify(text):
    try:
        subprocess.run([sys.executable, "/app/notify.py", text], timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _state(**kw):
    try:
        cur = json.load(open(STATE))
    except Exception:
        cur = {}
    if kw:
        cur.update(kw)
        try:
            json.dump(cur, open(STATE, "w"))
        except OSError:
            pass
    return cur


def cmd_stamp():
    if not os.path.exists(STAMP):
        open(STAMP, "w").close()
    return 0


def cmd_pack(mode="full"):
    if not ENABLED:
        return 0
    sns = _stamp_ns()
    if sns is None:
        print("[persist] no boot stamp - nothing packed", file=sys.stderr)
        return 1
    t0 = time.time()
    if mode != "quick":
        try:
            os.nice(19)
        except OSError:
            pass
    entries = scan(sns)
    total = sum(st.st_size for _, st in entries if stat.S_ISREG(st.st_mode))
    if total > MAX_BYTES:
        if not _state().get("warned_big"):
            _state(warned_big=True)
            _notify(f"⚠️ persist: तू बदललेल्या files {total // 1048576} MB झाल्या (limit {MAX_BYTES // 1048576} MB), म्हणून नवीन बदल Drive वर "
                    "save होत नाहीयेत. मोठ्या folders PERSIST_EXCLUDE मध्ये टाक किंवा PERSIST_MAX_MB वाढव. `persist status` ने मोठे folders दिसतात.")
        print(f"[persist] {total // 1048576} MB > limit {MAX_BYTES // 1048576} MB - keeping the previous archive", file=sys.stderr)
        return 0
    _state(warned_big=False)
    os.makedirs(ARCH_DIR, exist_ok=True)
    if not entries:
        for f in (ARCHIVE, FPFILE):
            try:
                os.remove(f)
            except OSError:
                pass
        return 0
    fp = fingerprint(entries)
    try:
        if os.path.exists(ARCHIVE) and open(FPFILE).read().strip() == fp:
            return 0                                          # nothing changed since the last archive
    except OSError:
        pass
    tmp = ARCHIVE + ".tmp"
    n = 0
    try:
        with tarfile.open(tmp, "w:gz", compresslevel=1, format=tarfile.PAX_FORMAT) as tf:
            for lp, _st in entries:
                if mode == "quick" and time.time() - t0 > QUICK_SECS:
                    raise TimeoutError("quick pack ran out of time")
                try:
                    tf.add(real(lp), arcname=lp.lstrip("/"), recursive=False)
                    n += 1
                except (OSError, FileNotFoundError):
                    continue                                  # vanished while packing
        os.replace(tmp, ARCHIVE)
        with open(FPFILE, "w") as f:
            f.write(fp)
    except Exception as ex:
        try:
            os.remove(tmp)
        except OSError:
            pass
        print(f"[persist] pack failed ({ex}) - the previous archive stays", file=sys.stderr)
        return 1
    _state(last_pack=int(time.time()), files=n, bytes=total)
    print(f"[persist] saved {n} changed files/folders ({total // 1024} KiB -> {os.path.getsize(ARCHIVE) // 1024} KiB archive) in {time.time() - t0:.1f}s")
    return 0


def _extract_member_atomic(tf, m, dest, idx):
    """Extract a tar member atomically so running executables never fail with ETXTBSY."""
    if m.isdir():
        if os.path.lexists(dest) and (not os.path.isdir(dest) or os.path.islink(dest)):
            os.unlink(dest)
        os.makedirs(dest, exist_ok=True)
        return (dest, m.mode, m.mtime)
    parent = os.path.dirname(dest)
    os.makedirs(parent, exist_ok=True)
    if os.path.isdir(dest) and not os.path.islink(dest):
        shutil.rmtree(dest)
    if m.isfile():
        tmp = os.path.join(parent, f".persist-tmp-{os.getpid()}-{idx}")
        try:
            src = tf.extractfile(m)
            if src is not None:
                with src, open(tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                try:
                    os.chmod(tmp, m.mode & 0o7777)
                except OSError:
                    pass
                try:
                    os.utime(tmp, (m.mtime, m.mtime))
                except OSError:
                    pass
                os.replace(tmp, dest)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return None
    if m.issym():
        tmp = os.path.join(parent, f".persist-tmp-{os.getpid()}-{idx}")
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
            os.symlink(m.linkname, tmp)
            os.replace(tmp, dest)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return None
    tf.extract(m, path=ROOT)
    return None


def cmd_unpack():
    if not ENABLED or not os.path.exists(ARCHIVE):
        return 0
    t0 = time.time()
    done = skipped = failed = 0
    dirs_meta = []
    try:
        with tarfile.open(ARCHIVE, "r:gz") as tf:
            for idx, m in enumerate(tf, 1):
                lp = os.path.normpath("/" + m.name.lstrip("/"))
                if ".." in m.name.split("/") or not allowed(lp) or m.isdev() or m.isfifo():
                    skipped += 1
                    continue
                m.name = lp.lstrip("/")
                dest = real(lp)
                try:
                    dmeta = _extract_member_atomic(tf, m, dest, idx)
                    if dmeta is not None:
                        dirs_meta.append(dmeta)
                    done += 1
                except (OSError, tarfile.TarError):
                    failed += 1
        for dpath, dmode, dmtime in sorted(dirs_meta, key=lambda x: len(x[0]), reverse=True):
            try:
                os.chmod(dpath, dmode & 0o7777)
            except OSError:
                pass
            try:
                os.utime(dpath, (dmtime, dmtime))
            except OSError:
                pass
    except (tarfile.TarError, OSError, EOFError) as ex:
        print(f"[persist] system archive is unreadable ({ex}) - NOT touching Drive's copy this run", file=sys.stderr)
        return 1
    print(f"[persist] restored {done} files/folders in {time.time() - t0:.1f}s (skipped {skipped}, failed {failed})")
    return 0


def _apt_manual():
    try:
        r = subprocess.run(APT_MARK.split() + ["showmanual"], capture_output=True, text=True, timeout=60)
    except Exception:
        return None
    return sorted({x.strip() for x in r.stdout.split() if x.strip()}) if r.returncode == 0 else None


def cmd_aptsync():
    """apt.list := packages that are installed now but are not part of the image (when the last replay succeeded)."""
    if not ENABLED:
        return 0
    try:
        base = {x.strip() for x in open(APT_BASELINE) if x.strip()}
    except OSError:
        return 0
    cur = _apt_manual()
    if cur is None:
        return 0
    new = sorted(set(cur) - base)
    os.makedirs(INSTALLED, exist_ok=True)
    lst = os.path.join(INSTALLED, "apt.list")
    try:
        old = [x.strip() for x in open(lst) if x.strip()]
    except OSError:
        old = []
    truth = os.environ.get("APT_REPLAY_OK") == "1" or not old
    merged = new if truth else sorted(set(old) | set(new))   # replay failed/unknown -> never drop entries
    if merged != sorted(old):
        with open(lst, "w") as f:
            f.write("\n".join(merged) + ("\n" if merged else ""))
        print(f"[persist] apt.list updated: {' '.join(merged) or '(empty)'}")
    return 0


def cmd_status():
    sns = _stamp_ns()
    print(f"enabled: {ENABLED}   boot stamp: {time.strftime('%F %T', time.localtime(sns / 1e9)) if sns else 'MISSING'}")
    if sns is None:
        return 1
    entries = scan(sns)
    files = [(lp, st) for lp, st in entries if stat.S_ISREG(st.st_mode)]
    total = sum(st.st_size for _, st in files)
    print(f"changed since boot: {len(files)} files, {total / 1048576:.1f} MB (limit {MAX_BYTES // 1048576} MB)")
    top = {}
    for lp, st in files:
        parts = lp.split("/")
        key = "/".join(parts[:4]) if len(parts) > 4 else lp
        top[key] = top.get(key, 0) + st.st_size
    for k, v in sorted(top.items(), key=lambda kv: -kv[1])[:10]:
        print(f"  {v / 1048576:9.1f} MB  {k}")
    if os.path.exists(ARCHIVE):
        print(f"archive: {os.path.getsize(ARCHIVE) / 1048576:.1f} MB, saved {time.strftime('%F %T', time.localtime(os.path.getmtime(ARCHIVE)))}")
    else:
        print("archive: none yet (first save runs at the next backup, or touch /tmp/backup_now)")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "pack":
        return cmd_pack(argv[2] if len(argv) > 2 else "full")
    return {"unpack": cmd_unpack, "aptsync": cmd_aptsync, "stamp": cmd_stamp, "status": cmd_status}.get(
        cmd, lambda: (print(__doc__), 2)[1])()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
