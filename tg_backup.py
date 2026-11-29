#!/usr/bin/env python3
"""tg_backup.py - backup / restore of the Hermes state through tgstorage (Telegram) with the `tgbak` client.

Replaces the old rclone + Google Drive sync. What is saved: ~/.picow_clow and ~/.picoclaw, packed into ONE
tar.gz (thousands of small files = one upload) and sent with `tgbak backup`. The server keeps the last TOKEN_KEEP
versions; restore always takes the newest usable one.

  tg_backup.py pack    [full|quick]   build the archive and upload it (skipped when nothing changed since the last
                                      backup / restore; quick = do not wait until Telegram has the file)
  tg_backup.py restore [--attempt N --attempts M]
                                      download the newest backup (SHA-256 verified by tgbak) and unpack it into $HOME;
                                      live progress goes to the same state file the /memory dashboard already reads

Env: TGBAK_URL, TGBAK_TOKEN (required)   TGBAK_NAME (hermes-state.tar.gz)   TGBAK_TMP (/tmp/tgbak)
     TGBAK_WAIT_MIN (10: how long a periodic backup waits for the Telegram copy)   TGBAK_FORCE=1 (never skip)
Exit codes: pack 0 ok / unchanged, 1 failed.   restore 0 ok, 3 no backup exists yet (fresh start), 2 failed.
"""
import hashlib
import json
import os
import shutil
import stat
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HOME = os.path.expanduser("~").rstrip("/") or "/root"
ROOTS = (".picow_clow", ".picoclaw")
TMP = os.environ.get("TGBAK_TMP", "/tmp/tgbak")
NAME = os.environ.get("TGBAK_NAME", "hermes-state.tar.gz")
FP_FILE = os.path.join(TMP, "last.fp")
TGBAK = os.environ.get("TGBAK_BIN") or shutil.which("tgbak") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "tgbak.py")

# same rules the old rclone sync used
SKIP_DIRS = {"cache", "audio_cache", "image_cache", "runtime", "node_modules", "__pycache__"}
SKIP_FILES = {".env"}
PICOCLAW_SECRETS = {".picoclaw/config.json", ".picoclaw/.security.yml"}      # rebuilt from env on every boot
PICOCLAW_SKIP_EXT = (".log", ".pid", ".lock", ".sock")

_children = []


def log(msg):
    print(msg, flush=True)


def cfg():
    url = (os.environ.get("TGBAK_URL") or "").rstrip("/")
    tok = os.environ.get("TGBAK_TOKEN") or ""
    if not url or not tok:
        log("ERROR: TGBAK_URL / TGBAK_TOKEN not set")
        sys.exit(1)
    return url, tok


def tgbak_cmd(*args):
    exe = [sys.executable, TGBAK] if TGBAK.endswith(".py") else [TGBAK]
    return exe + list(args)


# ───────────────────────────────────────────────────────── what goes into the archive
def excluded(rel, is_dir):
    parts = rel.split("/")
    if any(p in SKIP_DIRS for p in parts):
        return True
    base = parts[-1]
    if not is_dir and base in SKIP_FILES:
        return True
    if parts[0] == ".picoclaw":
        if rel in PICOCLAW_SECRETS:
            return True
        if not is_dir and base.endswith(PICOCLAW_SKIP_EXT):
            return True
    return False


def entries():
    """[(abs_path, arcname, lstat)] for every dir / file / symlink to save (sorted, deterministic)."""
    out = []
    for root in ROOTS:
        top = os.path.join(HOME, root)
        if not os.path.isdir(top):
            continue
        out.append((top, root, os.lstat(top)))
        for dirpath, dirnames, filenames in os.walk(top):
            rel_dir = os.path.relpath(dirpath, HOME).replace(os.sep, "/")
            keep = []
            for d in sorted(dirnames):
                rel = f"{rel_dir}/{d}"
                if excluded(rel, True):
                    continue
                p = os.path.join(dirpath, d)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                out.append((p, rel, st))
                if not os.path.islink(p):
                    keep.append(d)
            dirnames[:] = keep
            for f in sorted(filenames):
                rel = f"{rel_dir}/{f}"
                if excluded(rel, False):
                    continue
                p = os.path.join(dirpath, f)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if os.path.isfile(p) or os.path.islink(p):         # sockets / fifos / devices are skipped
                    out.append((p, rel, st))
    return out


def fingerprint(items=None):
    h = hashlib.md5()
    for _p, arc, st in (items if items is not None else entries()):
        if stat.S_ISDIR(st.st_mode):
            continue
        h.update(f"{arc}\0{st.st_size}\0{int(st.st_mtime)}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def read_fp():
    try:
        with open(FP_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def write_fp(fp):
    os.makedirs(TMP, exist_ok=True)
    with open(FP_FILE, "w", encoding="utf-8") as fh:
        fh.write(fp)


def fmt(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024.0


def _term(*_):
    for p in list(_children):
        try:
            p.terminate()
        except OSError:
            pass
    sys.exit(143)


# ───────────────────────────────────────────────────────── pack (backup)
def run_tgbak_logged(args, every=30.0):
    """Run tgbak; its \\r progress is shown at most every `every` seconds so the deploy log stays readable."""
    proc = subprocess.Popen(tgbak_cmd(*args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    _children.append(proc)

    def pump(stream):
        buf, last = b"", 0.0
        while True:
            b = stream.read(1)
            if not b:
                break
            if b in (b"\r", b"\n"):
                line = buf.decode("utf-8", "replace").strip()
                buf = b""
                if not line:
                    continue
                progress = line.startswith("uploaded") or " / " in line and line[0].isdigit()
                if not progress or time.time() - last >= every:
                    log(line)
                    last = time.time()
            else:
                buf += b
        if buf.strip():
            log(buf.decode("utf-8", "replace").strip())

    ts = [threading.Thread(target=pump, args=(s,), daemon=True) for s in (proc.stdout, proc.stderr)]
    for t in ts:
        t.start()
    rc = proc.wait()
    for t in ts:
        t.join(2)
    _children.remove(proc)
    return rc


def cmd_pack(mode="full"):
    cfg()
    signal.signal(signal.SIGTERM, _term)
    items = entries()
    fp = fingerprint(items)
    force = os.environ.get("TGBAK_FORCE", "0") == "1"
    if not force and fp == read_fp():
        log(">> [tg_backup] unchanged since the last backup - nothing to upload")
        return 0
    os.makedirs(TMP, exist_ok=True)
    tmp = os.path.join(TMP, NAME)
    try:
        os.nice(10)
    except OSError:
        pass
    t0 = time.time()
    log(f">> [tg_backup] packing {len(items)} entries...")
    try:
        with tarfile.open(tmp, "w:gz", compresslevel=1) as tar:
            for path, arc, _st in items:
                tar.add(path, arcname=arc, recursive=False)
    except (OSError, tarfile.TarError) as e:       # a file changed / vanished while it was read: try again next round
        log(f"ERROR: packing failed ({e}) - will retry on the next run")
        _rm(tmp)
        return 1
    size = os.path.getsize(tmp)
    log(f">> [tg_backup] archive {fmt(size)} ({time.time() - t0:.0f}s) - uploading to tgstorage...")
    args = ["backup", tmp, "--name", NAME]
    if mode == "quick":
        args.append("--no-wait")
    else:
        args += ["--wait-min", os.environ.get("TGBAK_WAIT_MIN", "10")]
    rc = run_tgbak_logged(args)
    _rm(tmp)
    if rc != 0:
        log(f"ERROR: tgbak backup failed (exit {rc})")
        return 1
    write_fp(fp)
    return 0


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ───────────────────────────────────────────────────────── restore
def api_list(url, tok):
    r = urllib.request.Request(url + "/hapi/rclone/list", headers={"Authorization": "Bearer " + tok})
    with urllib.request.urlopen(r, timeout=60) as resp:
        return json.load(resp)


def progress(**fields):
    """Feed the /memory dashboard (same state file restore_progress.py used for rclone)."""
    try:
        import restore_progress as rp
        rp.update_state(**fields)
    except Exception:  # noqa: BLE001 - a dashboard problem must never break a restore
        pass


def safe_extract(archive, on_progress):
    total = None
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        total = len(members)
        base = os.path.realpath(HOME)
        for i, m in enumerate(members, 1):
            name = os.path.normpath(m.name)
            first = name.split(os.sep)[0]
            bad = (name.startswith("..") or os.path.isabs(name) or first not in ROOTS
                   or m.isdev() or m.islnk())
            dest = os.path.realpath(os.path.join(HOME, name))
            if bad or not (dest == base or dest.startswith(base + os.sep)):
                log(f"WARNING: skipping unsafe archive entry {m.name!r}")
                continue
            tar.extract(m, path=HOME)
            if i % 500 == 0 or i == total:
                on_progress(i, total)
    return total


def cmd_restore(attempt=1, attempts=0):
    url, tok = cfg()
    signal.signal(signal.SIGTERM, _term)
    base = {"attempt": attempt, "attempts": attempts, "phase": 1, "phases": 1, "label": "Telegram backup",
            "files_done": 0, "files_total": 0, "current": [], "error": "", "ready": False}
    progress(stage="scanning", message="Looking for the latest backup on tgstorage...", **base)
    try:
        data = api_list(url, tok)
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"ERROR: cannot reach tgstorage: {e}")
        progress(stage="failed", message=f"Restore failed (attempt {attempt})", error=str(e)[:300], **{k: v for k, v in base.items() if k != "error"})
        return 2
    if not data.get("ok"):
        log(f"ERROR: tgstorage said: {data}")
        progress(stage="failed", message=f"Restore failed (attempt {attempt})", error=str(data)[:300], **{k: v for k, v in base.items() if k != "error"})
        return 2
    cands = [b for b in data.get("backups", []) if b["filename"].endswith(NAME) and not b.get("lost")]
    if not cands:
        log(">> [tg_backup] no backup exists yet - fresh start")
        progress(stage="no_restore", message="No backup yet - fresh state", **base)
        return 3

    os.makedirs(TMP, exist_ok=True)
    out = os.path.join(TMP, "restore.tar.gz")
    last_err = ""
    for b in cands[:5]:                    # newest first; fall back to an older one if this one cannot be served
        _rm(out); _rm(out + ".part")
        total = int(b["size"])
        log(f">> [tg_backup] restoring {b['filename']} ({fmt(total)}, {b['parts']} part(s))")
        state = {"stop": False}
        t0 = time.time()

        def watch():
            samples = []
            while not state["stop"]:
                try:
                    done = os.path.getsize(out + ".part")
                except OSError:
                    done = 0
                now = time.time()
                samples.append((now, done))
                samples[:] = [s for s in samples if now - s[0] <= 20]
                speed = 0.0
                if len(samples) > 1 and samples[-1][0] - samples[0][0] >= 3:
                    speed = max(0.0, (samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0]))
                eta = int((total - done) / speed) if speed > 0 else None
                progress(stage="restoring", message="Restoring from tgstorage (Telegram)", percent=round(100.0 * min(done, total) / max(1, total), 1),
                         bytes_done=int(done), bytes_total=total, speed_bps=int(speed), eta_seconds=eta,
                         elapsed_seconds=int(now - t0), estimated=False, **{k: v for k, v in base.items() if k not in ("error",)}, error="")
                time.sleep(1)

        th = threading.Thread(target=watch, daemon=True)
        th.start()
        rc = run_tgbak_logged(["restore", b["filename"], "-o", out])
        state["stop"] = True
        th.join(3)
        if rc != 0 or not os.path.isfile(out):
            last_err = f"tgbak restore exit {rc} for {b['filename']}"
            log(f"WARNING: {last_err} - trying an older backup")
            continue
        progress(stage="restoring", message="Unpacking...", percent=100.0, bytes_done=total, bytes_total=total, speed_bps=0, eta_seconds=0, **{k: v for k, v in base.items() if k != "error"}, error="")
        try:
            n = safe_extract(out, lambda i, t: progress(stage="restoring", message=f"Unpacking {i}/{t} files...", percent=100.0,
                                                         bytes_done=total, bytes_total=total, speed_bps=0, eta_seconds=0,
                                                         **{**{k: v for k, v in base.items() if k != "error"}, "files_done": i, "files_total": t}, error=""))
        except (OSError, tarfile.TarError, EOFError) as e:
            last_err = f"unpack failed: {e}"
            log(f"WARNING: {last_err} - trying an older backup")
            _rm(out)
            continue
        _rm(out)
        write_fp(fingerprint())            # restored state == backup: the first periodic run has nothing to upload
        progress(stage="restored", message="Restore complete", percent=100.0, **{k: v for k, v in base.items() if k != "error"}, error="")
        log(f">> [tg_backup] restore OK ({n} entries, {time.time() - t0:.0f}s)")
        return 0
    log(f"ERROR: restore failed: {last_err}")
    progress(stage="failed", message=f"Restore failed (attempt {attempt})", error=last_err[:300], **{k: v for k, v in base.items() if k != "error"})
    return 2


def main(argv):
    if not argv or argv[0] not in ("pack", "restore"):
        print(__doc__)
        return 1
    if argv[0] == "pack":
        return cmd_pack(argv[1] if len(argv) > 1 else "full")
    attempt, attempts = 1, 0
    for i, a in enumerate(argv):
        if a == "--attempt":
            attempt = int(argv[i + 1])
        elif a == "--attempts":
            attempts = int(argv[i + 1])
    return cmd_restore(attempt, attempts)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
