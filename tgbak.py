#!/usr/bin/env python3
"""
tgbak — backup / restore client for the Telegram Backup server (rclone-like, Python 3 stdlib only).

  tgbak init <server-url> <token>      save URL + token (~/.config/tgbak.json)   [or env TGBAK_URL / TGBAK_TOKEN]
  tgbak backup <file|folder|-> [--name N] [--no-wait]   upload (File = byte-identical, Folder = tar.gz, '-' = stdin).
                                       Waits until the backup is safely on Telegram.
  tgbak list                           show stored backups (size, parts, sha256)
  tgbak restore [name|latest] [-o PATH] [--stdout]   download + verify SHA-256 (resumes if the connection drops)

Any size works: the client sends 32 MB chunks (resumable). The server cuts >~2 GB backups into Telegram-sized parts
and glues them back together on restore — bytes (and so MD5 / SHA-256) are identical to the original.
"""
import os, sys, json, hashlib, subprocess, time, argparse, urllib.request, urllib.error, urllib.parse

DEFAULT_URL = "__DEFAULT_URL__"
CFG = os.path.expanduser("~/.config/tgbak.json")
CHUNK = int(os.environ.get("TGBAK_CHUNK_MB", "32")) << 20


def cfg():
    c = {}
    try:
        with open(CFG) as f:
            c = json.load(f)
    except Exception:
        pass
    url = (os.environ.get("TGBAK_URL") or c.get("url") or DEFAULT_URL or "").rstrip("/")
    tok = os.environ.get("TGBAK_TOKEN") or c.get("token") or ""
    if not url or url.startswith("__") or not tok:
        sys.exit("Not configured. Run:  tgbak init <server-url> <token>")
    return url, tok


def req(method, path, token, url, data=None, headers=None, timeout=300):
    h = {"Authorization": "Bearer " + token}
    h.update(headers or {})
    r = urllib.request.Request(url + path, data=data, method=method, headers=h)
    return urllib.request.urlopen(r, timeout=timeout)


def jcall(method, path, token, url, body=None, tries=4):
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for i in range(tries):
        try:
            with req(method, path, token, url, data, {"Content-Type": "application/json"}) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                j = json.load(e)
            except Exception:
                j = {"ok": False, "msg": f"HTTP {e.code}"}
            if e.code < 500:
                j["_status"] = e.code
                return j
            last = j
        except Exception as e:
            last = {"ok": False, "msg": str(e)}
        time.sleep(2 * (i + 1))
    return last


def human(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.1f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024


def read_full(stream, n):
    buf = b""
    while len(buf) < n:
        b = stream.read(n - len(buf))
        if not b:
            break
        buf += b
    return buf


def cmd_init(a):
    os.makedirs(os.path.dirname(CFG), exist_ok=True)
    with open(CFG, "w") as f:
        json.dump({"url": a.url.rstrip("/"), "token": a.token}, f)
    os.chmod(CFG, 0o600)
    j = jcall("GET", "/hapi/rclone/list", a.token, a.url.rstrip("/"), tries=1)
    print("OK — token valid." if j and j.get("ok") else f"Saved, but the server said: {j}")


def open_source(a):
    """-> (stream, proc, size, name, restartable)"""
    src, name = a.path, a.name
    if src == "-":
        if not name:
            sys.exit("--name is required when reading from stdin")
        return sys.stdin.buffer, None, 0, name, False
    ap = os.path.abspath(src)
    if os.path.isdir(ap):
        proc = subprocess.Popen(["tar", "czf", "-", "-C", os.path.dirname(ap), os.path.basename(ap)], stdout=subprocess.PIPE)
        return proc.stdout, proc, 0, name or os.path.basename(ap) + ".tar.gz", False
    if os.path.isfile(ap):
        return open(ap, "rb"), None, os.path.getsize(ap), name or os.path.basename(ap), True
    sys.exit(f"not found: {src}")


class Restart(Exception):
    pass


def upload_once(a, url, tok):
    stream, proc, size, name, restartable = open_source(a)
    st = jcall("POST", "/hapi/rclone/upload/start", tok, url, {"name": name, "size": size})
    if not st or not st.get("ok"):
        sys.exit(f"start failed: {st and st.get('msg')}")
    uid, off = st["id"], 0
    sha, md5 = hashlib.sha256(), hashlib.md5()
    t0 = time.time()
    while True:
        chunk = read_full(stream, CHUNK)
        if not chunk:
            break
        for attempt in range(8):
            try:
                with req("PUT", f"/hapi/rclone/upload/{uid}?offset={off}", tok, url, chunk,
                         {"Content-Type": "application/octet-stream"}, timeout=600) as r:
                    json.load(r)
                break
            except Exception as e:
                time.sleep(min(30, 2 * (attempt + 1)))
                s = jcall("GET", f"/hapi/rclone/upload/{uid}", tok, url, tries=2)     # did the chunk land anyway?
                if s and s.get("ok") and s["offset"] == off + len(chunk):
                    break
                if s and s.get("ok") and s["offset"] == off:
                    continue
                if s and s.get("_status") == 404:
                    if restartable:
                        raise Restart()                   # server restarted mid-upload: begin again (file can be re-read)
                    sys.exit("\nserver lost the upload (restarted?) — run the backup again")
                if attempt == 7:
                    sys.exit(f"\nupload failed at {human(off)}: {e}")
        sha.update(chunk); md5.update(chunk)
        off += len(chunk)
        rate = off / max(1e-6, time.time() - t0)
        print(f"\r  uploaded {human(off)}  ({human(rate)}/s)", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    if proc and proc.wait() != 0:
        jcall("POST", f"/hapi/rclone/upload/{uid}/abort", tok, url, {})
        sys.exit("tar failed — upload aborted")
    j = jcall("POST", f"/hapi/rclone/upload/{uid}/finish", tok, url, {"size": off, "sha256": sha.hexdigest(), "md5": md5.hexdigest()})
    if j and j.get("_status") == 404 and restartable:
        raise Restart()
    if not j or not j.get("ok"):
        sys.exit(f"finish failed: {j and j.get('msg')}")
    return j


def cmd_backup(a):
    url, tok = cfg()
    for _ in range(4):
        try:
            j = upload_once(a, url, tok)
            break
        except Restart:
            print("\n⚠ server restarted during the upload — starting again…", file=sys.stderr)
            time.sleep(10)
    else:
        sys.exit("upload kept failing")
    print(f"✅ {j['filename']}  {human(j['size'])}  parts={j['parts']}\n   sha256 {j['sha256']}\n   md5    {j['md5']}")
    if a.no_wait:
        print("   (not waited for Telegram sync — the backup is only safe after it shows TG✅ in `tgbak list`)")
        return
    # The backup is DURABLE only once every part is on Telegram (server disk is temporary). Wait for that.
    deadline = time.time() + a.wait_min * 60
    print("   waiting until it is safely stored on Telegram …", file=sys.stderr)
    while time.time() < deadline:
        time.sleep(5)
        l = jcall("GET", "/hapi/rclone/list", tok, url, tries=1)
        for b in (l or {}).get("backups", []):
            if b["filename"] == j["filename"]:
                if b["on_telegram"]:
                    print("🔒 safely stored on Telegram — restore will work even after a server restart.")
                    return
                if b["lost"]:
                    sys.exit("❌ server lost the backup before it reached Telegram — run the backup again")
    print("⏳ still syncing to Telegram (check `tgbak list`); do not delete the source until it shows TG✅", file=sys.stderr)


def cmd_list(a):
    url, tok = cfg()
    j = jcall("GET", "/hapi/rclone/list", tok, url)
    if not j or not j.get("ok"):
        sys.exit(f"failed: {j and j.get('msg')}")
    print(f"token '{j['name']}'  limit {j['limit_mb']} MB\n")
    for b in j["backups"]:
        tg = "TG✅" if b["on_telegram"] else ("LOST❌" if b["lost"] else "TG⏳")
        print(f"{b['filename']}\n   {human(b['size'])} · {b['parts']} part(s) · {tg}{' · disk' if b['on_disk'] else ''}\n   sha256 {b['sha256']}")
    if not j["backups"]:
        print("(no backups yet)")


def cmd_restore(a):
    url, tok = cfg()
    q = "?file=" + urllib.parse.quote(a.file) if a.file and a.file != "latest" else ""
    out = None if a.stdout else a.output
    sha = hashlib.sha256()
    total = want = disp = None
    tmp = None
    fh = sys.stdout.buffer if a.stdout else None
    got = 0
    for attempt in range(60):
        try:
            hdr = {"Range": f"bytes={got}-"} if got else {}
            with req("GET", "/hapi/rclone/restore" + q, tok, url, None, hdr, timeout=900) as r:
                if total is None:
                    total = int(r.headers["Content-Length"])
                    want = r.headers.get("X-Backup-SHA256", "")
                    disp = r.headers.get("X-Backup-Name") or "restored.bin"
                    if not a.stdout:
                        out = out or disp
                        if os.path.isdir(out):
                            out = os.path.join(out, disp)
                        tmp = out + ".part"
                        fh = open(tmp, "wb")
                    print(f"restoring {disp} ({human(total)}, {r.headers.get('X-Backup-Parts', '1')} part(s))", file=sys.stderr)
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    fh.write(b); sha.update(b); got += len(b)
                    print(f"\r  {human(got)} / {human(total)}", end="", file=sys.stderr, flush=True)
            if got >= total:
                break
        except urllib.error.HTTPError as e:
            try:
                msg = json.load(e).get("msg")
            except Exception:
                msg = e.code
            if e.code < 500 and e.code != 416:
                sys.exit(f"\nrestore failed: {msg}")
            if e.code == 503:
                print(f"\n  server is warming up, retrying… ({msg})", file=sys.stderr)
            time.sleep(min(30, 3 * (attempt + 1)))
        except Exception:
            time.sleep(min(30, 3 * (attempt + 1)))        # connection dropped → resume from `got`
    print(file=sys.stderr)
    if total is None or got < total:
        sys.exit("restore incomplete")
    if not a.stdout:
        fh.close()
    ok = (not want) or sha.hexdigest() == want
    if not ok:
        sys.exit(f"❌ SHA-256 MISMATCH (got {sha.hexdigest()}, expected {want}) — file kept as {tmp or 'stdout'}")
    if not a.stdout:
        os.replace(tmp, out)
    print(f"✅ restored {'to ' + out if out else ''} · sha256 verified {sha.hexdigest()}", file=sys.stderr)


def main():
    p = argparse.ArgumentParser(prog="tgbak", description="Telegram backup client")
    s = p.add_subparsers(dest="cmd", required=True)
    x = s.add_parser("init"); x.add_argument("url"); x.add_argument("token"); x.set_defaults(f=cmd_init)
    x = s.add_parser("backup"); x.add_argument("path"); x.add_argument("--name"); x.add_argument("--no-wait", action="store_true")
    x.add_argument("--wait-min", type=int, default=120); x.set_defaults(f=cmd_backup)
    x = s.add_parser("list"); x.set_defaults(f=cmd_list)
    x = s.add_parser("restore"); x.add_argument("file", nargs="?"); x.add_argument("-o", "--output")
    x.add_argument("--stdout", action="store_true"); x.set_defaults(f=cmd_restore)
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
