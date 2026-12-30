#!/usr/bin/env python3
"""tg_backup.py - backup / restore of the Hermes state through tgstorage (Telegram) with the `tgbak` client.

PART-WISE backup: ~/.picow_clow and ~/.picoclaw are cut into small independent PARTS (one per sub-folder; a folder
bigger than TGBAK_SPLIT_MB is cut again, up to TGBAK_SPLIT_DEPTH path levels). Every part has its own fingerprint, so a
run uploads ONLY the parts that changed since the last upload - a new chat message re-uploads the small history part,
not the python packages or the system archive. A tiny manifest (hermes-state.manifest.json) lists the parts that make
up the current state; it is uploaded last and is the commit point.

  tg_backup.py pack    [full|quick]   upload every changed part (+ manifest). Nothing changed = nothing uploaded.
                                      Parts that are missing / LOST on the server are uploaded again (self-healing).
                                      quick = do not wait until Telegram has the files
  tg_backup.py restore [--attempt N --attempts M]
                                      newest manifest -> newest version of every part (SHA-256 verified by tgbak) ->
                                      unpacked into $HOME. An old single-file backup (hermes-state.tar.gz, made by the
                                      previous version of this script) is still restored; the first pack then migrates it.

Env: TGBAK_URL, TGBAK_TOKEN (required)   TGBAK_NAME (hermes-state.tar.gz; its stem is the prefix of every part)
     TGBAK_TMP (/tmp/tgbak)   TGBAK_WAIT_MIN (10: how long a periodic backup waits for the Telegram copies)
     TGBAK_SPLIT_MB (10)  TGBAK_SPLIT_DEPTH (3)   TGBAK_FORCE=1 (upload every part again)
Exit codes: pack 0 ok / unchanged, 1 failed.   restore 0 ok, 3 no backup exists yet (fresh start), 2 failed.
"""
import hashlib
import json
import os
import re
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
PREFIX = NAME[:-len(".tar.gz")] if NAME.endswith(".tar.gz") else NAME
MANIFEST = PREFIX + ".manifest.json"
STATE_FILE = os.path.join(TMP, "parts.json")
SPLIT_BYTES = int(float(os.environ.get("TGBAK_SPLIT_MB", "10") or 10) * 1048576)
SPLIT_DEPTH = int(os.environ.get("TGBAK_SPLIT_DEPTH", "3") or 3)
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


def fingerprint(items):
    h = hashlib.md5()
    for _p, arc, st in items:
        if stat.S_ISDIR(st.st_mode):
            continue
        h.update(f"{arc}\0{st.st_size}\0{int(st.st_mtime)}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


# ───────────────────────────────────────────────────────── parts
def part_id(key):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", key).strip("_.")[:50] or "root"
    return safe + "-" + hashlib.md5(key.encode("utf-8", "surrogateescape")).hexdigest()[:6]


def part_filename(pid):
    return f"{PREFIX}.part-{pid}.tar.gz"


def _key_of(arc, split, isdir):
    """which part does this entry belong to? A split folder keeps its own entry and its direct files in '<dir>/*';
    every other sub-folder is one part of its own."""
    if arc in split:
        return arc + "/*"
    segs = arc.split("/")
    for i in range(len(segs) - 1, 0, -1):
        base = "/".join(segs[:i])
        if base in split:
            if i + 1 == len(segs) and arc not in isdir:
                return base + "/*"
            return "/".join(segs[:i + 1])
    return arc


def group_entries(items):
    """-> {part_id: {"key", "items", "fp"}}"""
    isdir, size = set(), {}
    for _p, arc, st in items:
        if stat.S_ISDIR(st.st_mode):
            isdir.add(arc)
        elif stat.S_ISREG(st.st_mode):
            segs = arc.split("/")
            for i in range(1, len(segs)):
                k = "/".join(segs[:i])
                size[k] = size.get(k, 0) + st.st_size
    split = {r for r in ROOTS if r in isdir}
    for d in sorted(isdir, key=lambda x: x.count("/")):          # parents before children
        parent = d.rsplit("/", 1)[0] if "/" in d else None
        if parent in split and d.count("/") + 1 <= SPLIT_DEPTH and size.get(d, 0) > SPLIT_BYTES:
            split.add(d)
    groups = {}
    for p, arc, st in items:
        key = _key_of(arc, split, isdir)
        g = groups.setdefault(part_id(key), {"key": key, "items": []})
        g["items"].append((p, arc, st))
    for g in groups.values():
        g["fp"] = fingerprint(g["items"])
    return groups


def manifest_core(groups):
    return {pid: {"key": g["key"], "fp": g["fp"]} for pid, g in groups.items()}


def core_hash(core):
    return hashlib.md5(json.dumps(core, sort_keys=True).encode()).hexdigest()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict) and isinstance(d.get("parts"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"parts": {}, "manifest": ""}


def save_state(state):
    os.makedirs(TMP, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_FILE)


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


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ───────────────────────────────────────────────────────── server helpers
def api_list(url, tok):
    r = urllib.request.Request(url + "/hapi/rclone/list", headers={"Authorization": "Bearer " + tok})
    with urllib.request.urlopen(r, timeout=60) as resp:
        return json.load(resp)


def newest(backups, filename):
    """newest usable (not lost) server entry whose name ends with `filename` (the server may prefix a timestamp)."""
    for b in backups:                      # the server lists newest first
        if b["filename"].endswith(filename) and not b.get("lost"):
            return b
    return None


def versions(backups, filename):
    return [b for b in backups if b["filename"].endswith(filename) and not b.get("lost")]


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


# ───────────────────────────────────────────────────────── pack (backup)
def _wait_on_telegram(url, tok, names, minutes):
    """Wait until the newest copy of every uploaded file is on Telegram (the server's disk is only temporary)."""
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        time.sleep(5)
        try:
            backups = api_list(url, tok).get("backups", [])
        except (urllib.error.URLError, OSError, ValueError):
            continue
        pending = []
        for n in names:
            b = newest(backups, n)
            if b is None:
                if any(x["filename"].endswith(n) and x.get("lost") for x in backups):
                    log(f"ERROR: the server lost {n} before it reached Telegram - it is uploaded again on the next run")
                    return False
                pending.append(n)
            elif not b.get("on_telegram"):
                pending.append(n)
        if not pending:
            log(f">> [tg_backup] safely stored on Telegram ({len(names)} file(s))")
            return True
    log("⏳ still syncing to Telegram (see `tgbak list`) - it stays safe on the server in the meantime")
    return False


def cmd_pack(mode="full"):
    url, tok = cfg()
    signal.signal(signal.SIGTERM, _term)
    items = entries()
    groups = group_entries(items)
    core = manifest_core(groups)
    mhash = core_hash(core)
    state = load_state()
    force = os.environ.get("TGBAK_FORCE", "0") == "1"

    try:                                   # what the server really has: a part that is gone (rotated out / lost) is uploaded again
        remote = api_list(url, tok).get("backups", [])
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"WARNING: cannot list the server ({e}) - going by the local record only")
        remote = None

    todo = []
    for pid in sorted(groups):
        if force or state["parts"].get(pid) != groups[pid]["fp"]:
            todo.append(pid)
        elif remote is not None and newest(remote, part_filename(pid)) is None:
            log(f">> [tg_backup] part {groups[pid]['key']} is missing on the server - uploading it again")
            todo.append(pid)
    manifest_due = bool(force or todo or state.get("manifest") != mhash
                        or (remote is not None and newest(remote, MANIFEST) is None))
    if not todo and not manifest_due:
        log(">> [tg_backup] unchanged since the last backup - nothing to upload")
        return 0

    os.makedirs(TMP, exist_ok=True)
    try:
        os.nice(10)
    except OSError:
        pass
    t0 = time.time()
    log(f">> [tg_backup] {len(todo)} of {len(groups)} part(s) changed - uploading only those")
    uploaded, failed = [], 0
    for pid in todo:
        g, fname = groups[pid], part_filename(pid)
        tmp = os.path.join(TMP, fname)
        try:
            with tarfile.open(tmp, "w:gz", compresslevel=1) as tar:
                for path, arc, _st in g["items"]:
                    tar.add(path, arcname=arc, recursive=False)
        except (OSError, tarfile.TarError) as e:   # a file changed / vanished while it was read: try again next round
            log(f"ERROR: packing {g['key']} failed ({e}) - will retry on the next run")
            _rm(tmp)
            failed += 1
            continue
        log(f">> [tg_backup] {g['key']}: {len(g['items'])} entries, {fmt(os.path.getsize(tmp))} -> tgstorage")
        rc = run_tgbak_logged(["backup", tmp, "--name", fname, "--no-wait"])
        _rm(tmp)
        if rc != 0:
            log(f"ERROR: tgbak backup of {g['key']} failed (exit {rc})")
            failed += 1
            continue
        state["parts"][pid] = g["fp"]
        save_state(state)
        uploaded.append(fname)
    if failed:                             # no new manifest: the old one still points at a complete older state
        log(f"ERROR: {failed} part(s) failed - the manifest is not updated, they are retried on the next run")
        return 1

    mfile = os.path.join(TMP, MANIFEST)
    with open(mfile, "w", encoding="utf-8") as fh:
        json.dump({"version": 2, "created": int(time.time()), "parts": core}, fh)
    rc = run_tgbak_logged(["backup", mfile, "--name", MANIFEST, "--no-wait"])
    _rm(mfile)
    if rc != 0:
        log(f"ERROR: tgbak backup of the manifest failed (exit {rc})")
        return 1
    uploaded.append(MANIFEST)
    state["parts"] = {k: v for k, v in state["parts"].items() if k in groups}
    state["manifest"] = mhash
    save_state(state)
    log(f">> [tg_backup] done in {time.time() - t0:.0f}s")
    if mode != "quick":
        _wait_on_telegram(url, tok, uploaded, float(os.environ.get("TGBAK_WAIT_MIN", "10") or 10))
    return 0


# ───────────────────────────────────────────────────────── restore
def progress(**fields):
    """Feed the /memory dashboard (same state file restore_progress.py used for rclone)."""
    try:
        import restore_progress as rp
        rp.update_state(**fields)
    except Exception:  # noqa: BLE001 - a dashboard problem must never break a restore
        pass


def _extract_member_atomic(tar, m, dest, idx):
    """Extract a single tar member safely without failing on ETXTBSY (running binaries like ttyd) or read-only files."""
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
        tmp = os.path.join(parent, f".tgbak-tmp-{os.getpid()}-{idx}")
        try:
            src = tar.extractfile(m)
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
            _rm(tmp)
            raise
        return None
    if m.issym():
        tmp = os.path.join(parent, f".tgbak-tmp-{os.getpid()}-{idx}")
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
    tar.extract(m, path=HOME)
    return None


def safe_extract(archive, on_progress):
    total = None
    dirs_meta = []
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        total = len(members)
        base = os.path.realpath(HOME)
        for i, m in enumerate(members, 1):
            name = os.path.normpath(m.name)
            first = name.split(os.sep)[0]
            bad = (name.startswith("..") or os.path.isabs(name) or first not in ROOTS
                   or m.isdev() or m.islnk())
            dest_logical = os.path.join(HOME, name)
            parent_real = os.path.realpath(os.path.dirname(dest_logical))
            dest_check = os.path.join(parent_real, os.path.basename(dest_logical))
            if bad or not (dest_check == base or dest_check.startswith(base + os.sep)):
                log(f"WARNING: skipping unsafe archive entry {m.name!r}")
                continue
            dmeta = _extract_member_atomic(tar, m, dest_logical, i)
            if dmeta is not None:
                dirs_meta.append(dmeta)
            if i % 500 == 0 or i == total:
                on_progress(i, total)
    # Apply directory permissions/mtimes deepest-first so restrictive modes never block child extraction
    for dpath, dmode, dmtime in sorted(dirs_meta, key=lambda x: len(x[0]), reverse=True):
        try:
            os.chmod(dpath, dmode & 0o7777)
        except OSError:
            pass
        try:
            os.utime(dpath, (dmtime, dmtime))
        except OSError:
            pass
    return total


def _public(base):
    return {k: v for k, v in base.items() if k != "error"}


def _download(b, out, offset, grand, base, t0):
    """tgbak restore of server entry `b` into `out`, with live progress (bytes of ALL parts: offset + this file)."""
    state = {"stop": False}
    part = out + ".part"
    size = int(b["size"])

    def watch():
        samples = []
        while not state["stop"]:
            try:
                done = os.path.getsize(part)
            except OSError:
                done = 0
            done_all = offset + min(done, size)
            now = time.time()
            samples.append((now, done_all))
            samples[:] = [s for s in samples if now - s[0] <= 20]
            speed = 0.0
            if len(samples) > 1 and samples[-1][0] - samples[0][0] >= 3:
                speed = max(0.0, (samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0]))
            eta = int((grand - done_all) / speed) if speed > 0 else None
            progress(stage="restoring", message="Restoring from tgstorage (Telegram)",
                     percent=round(100.0 * min(done_all, grand) / max(1, grand), 1),
                     bytes_done=int(done_all), bytes_total=grand, speed_bps=int(speed), eta_seconds=eta,
                     elapsed_seconds=int(now - t0), estimated=False, **_public(base), error="")
            time.sleep(1)

    _rm(out)
    _rm(part)
    th = threading.Thread(target=watch, daemon=True)
    th.start()
    rc = run_tgbak_logged(["restore", b["filename"], "-o", out])
    state["stop"] = True
    th.join(3)
    return rc


def _fail(base, attempt, msg):
    log(f"ERROR: restore failed: {msg}")
    progress(stage="failed", message=f"Restore failed (attempt {attempt})", error=msg[:300], **_public(base))
    return 2


def restore_parts(manifests, backups, base, attempt):
    os.makedirs(TMP, exist_ok=True)
    man, mfile = None, os.path.join(TMP, "manifest.json")
    for b in manifests[:3]:                # newest first; an unreadable manifest -> try the previous one
        _rm(mfile)
        if run_tgbak_logged(["restore", b["filename"], "-o", mfile]) == 0:
            try:
                with open(mfile, encoding="utf-8") as fh:
                    d = json.load(fh)
                if isinstance(d.get("parts"), dict):
                    man = d
                    break
            except (OSError, ValueError):
                pass
        log(f"WARNING: manifest {b['filename']} could not be read - trying an older one")
    _rm(mfile)
    if man is None:
        return _fail(base, attempt, "no readable manifest")

    parts = man["parts"]
    plan, missing = [], []
    for pid in sorted(parts):
        vs = versions(backups, part_filename(pid))
        if vs:
            plan.append((pid, vs))
        else:
            missing.append(parts[pid].get("key", pid))
    for k in missing:
        log(f"WARNING: part {k} is no longer on the server - it is skipped (everything else is restored)")
    grand = sum(int(vs[0]["size"]) for _pid, vs in plan)
    base = dict(base, files_total=len(plan))
    t0 = time.time()
    log(f">> [tg_backup] restoring {len(plan)} part(s) ({fmt(grand)})")
    out = os.path.join(TMP, "restore.tar.gz")
    done_bytes, restored, last_err = 0, [], ""
    for n, (pid, vs) in enumerate(plan, 1):
        ok = False
        for b in vs[:3]:                   # newest first; fall back to an older version of THIS part
            rc = _download(b, out, done_bytes, grand, dict(base, files_done=n - 1), t0)
            if rc != 0 or not os.path.isfile(out):
                last_err = f"tgbak restore exit {rc} for {b['filename']}"
                log(f"WARNING: {last_err} - trying an older version")
                continue
            try:
                safe_extract(out, lambda i, t: None)
            except (OSError, tarfile.TarError, EOFError) as e:
                last_err = f"unpack failed for {b['filename']}: {e}"
                log(f"WARNING: {last_err} - trying an older version")
                _rm(out)
                continue
            _rm(out)
            ok = True
            done_bytes += int(b["size"])
            break
        if not ok:                         # a part that exists but cannot be served = a failed restore (never a silent gap)
            return _fail(base, attempt, last_err or f"cannot restore part {parts[pid].get('key', pid)}")
        restored.append(pid)
        progress(stage="restoring", message=f"Unpacked {n}/{len(plan)} parts", percent=round(100.0 * done_bytes / max(1, grand), 1),
                 bytes_done=done_bytes, bytes_total=grand, speed_bps=0, eta_seconds=0, **_public(dict(base, files_done=n)), error="")

    groups = group_entries(entries())       # restored state == backup: the first periodic run has nothing to upload
    st = {"parts": {pid: groups[pid]["fp"] for pid in restored if pid in groups}, "manifest": ""}
    if not missing and manifest_core(groups) == parts:
        st["manifest"] = core_hash(parts)
    save_state(st)
    progress(stage="restored", message="Restore complete", percent=100.0, **_public(dict(base, files_done=len(plan))), error="")
    log(f">> [tg_backup] restore OK ({len(plan)} part(s), {time.time() - t0:.0f}s)")
    return 0


def restore_legacy(cands, base, attempt):
    """the old format: ONE hermes-state.tar.gz. The first pack after this uploads every part (migration)."""
    os.makedirs(TMP, exist_ok=True)
    out = os.path.join(TMP, "restore.tar.gz")
    last_err = ""
    for b in cands[:5]:
        total = int(b["size"])
        log(f">> [tg_backup] restoring {b['filename']} ({fmt(total)}, {b['parts']} part(s)) - old single-file backup")
        t0 = time.time()
        rc = _download(b, out, 0, total, base, t0)
        if rc != 0 or not os.path.isfile(out):
            last_err = f"tgbak restore exit {rc} for {b['filename']}"
            log(f"WARNING: {last_err} - trying an older backup")
            continue
        progress(stage="restoring", message="Unpacking...", percent=100.0, bytes_done=total, bytes_total=total,
                 speed_bps=0, eta_seconds=0, **_public(base), error="")
        try:
            n = safe_extract(out, lambda i, t: progress(stage="restoring", message=f"Unpacking {i}/{t} files...", percent=100.0,
                                                         bytes_done=total, bytes_total=total, speed_bps=0, eta_seconds=0,
                                                         **_public(dict(base, files_done=i, files_total=t)), error=""))
        except (OSError, tarfile.TarError, EOFError) as e:
            last_err = f"unpack failed: {e}"
            log(f"WARNING: {last_err} - trying an older backup")
            _rm(out)
            continue
        _rm(out)
        save_state({"parts": {}, "manifest": ""})
        progress(stage="restored", message="Restore complete", percent=100.0, **_public(base), error="")
        log(f">> [tg_backup] restore OK ({n} entries, {time.time() - t0:.0f}s)")
        return 0
    return _fail(base, attempt, last_err)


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
        progress(stage="failed", message=f"Restore failed (attempt {attempt})", error=str(e)[:300], **_public(base))
        return 2
    if not data.get("ok"):
        log(f"ERROR: tgstorage said: {data}")
        progress(stage="failed", message=f"Restore failed (attempt {attempt})", error=str(data)[:300], **_public(base))
        return 2
    backups = data.get("backups", [])
    manifests = versions(backups, MANIFEST)
    legacy = versions(backups, NAME)
    if manifests:
        return restore_parts(manifests, backups, base, attempt)
    if legacy:
        return restore_legacy(legacy, base, attempt)
    log(">> [tg_backup] no backup exists yet - fresh start")
    progress(stage="no_restore", message="No backup yet - fresh state", **base)
    return 3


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
