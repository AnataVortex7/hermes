#!/usr/bin/env python3
"""Setup/config page. Config is stored in MongoDB (MONGO_URI). `python3 config_ui.py gate` runs at boot."""
import base64, hashlib, hmac, html, http.server, json, os, re, shlex, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE, ENVFILE, RESTART = "/tmp/hermes_config.json", "/tmp/config.env", "/tmp/restart_req"
BLOCKED = {"MONGO_URI", "PATH", "HOME", "PORT", "LD_PRELOAD", "BASH_ENV"}
LOCK = threading.Lock()


_MONGO_CLIENT = None
_MONGO_URI_USED = None


def db():
    global _MONGO_CLIENT, _MONGO_URI_USED
    from pymongo import MongoClient
    uri = os.environ["MONGO_URI"]
    if _MONGO_CLIENT is None or _MONGO_URI_USED != uri:
        if _MONGO_CLIENT is not None:
            try:
                _MONGO_CLIENT.close()
            except Exception:
                pass
        _MONGO_CLIENT = MongoClient(uri, serverSelectionTimeoutMS=15000, maxPoolSize=2)
        _MONGO_URI_USED = uri
    return _MONGO_CLIENT["hermes_setup"]["config"]


def is_valid_basic(header_value):
    """True when header_value matches the cached /config Basic Auth password (admin:<config_pw>)."""
    got = header_value or ""
    if not got.lower().startswith("basic "):
        return False
    cfg = load_cache()
    if not cfg.get("hash") or not cfg.get("salt"):
        return False
    try:
        user, _, password = base64.b64decode(got[6:]).decode("utf-8").partition(":")
    except Exception:
        return False
    return user == "admin" and hmac.compare_digest(pw_hash(password, cfg["salt"]), cfg["hash"])


def schema():
    with open(os.path.join(HERE, "config_schema.json")) as f:
        return json.load(f)


def load_cache():
    try:
        with open(CACHE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"version": 0, "values": {}}


def write_private(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)


def fetch():
    """True = loaded, or nothing saved yet. False = database unreachable (never treat that as empty)."""
    try:
        doc = db().find_one({"_id": "config"}) or {}
    except Exception as e:
        print("config: MongoDB failed:", type(e).__name__, flush=True)
        return False
    doc.pop("_id", None)
    write_private(CACHE, json.dumps({"version": 0, "values": {}, **doc}))
    return True


def save(cfg):
    doc = {**load_cache(), **cfg}
    try:
        db().replace_one({"_id": "config"}, {"_id": "config", **doc}, upsert=True)
    except Exception as e:
        raise RuntimeError("DB save failed: " + type(e).__name__)
    write_private(CACHE, json.dumps(doc))


def pw_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200000).hex()


def claim(password):
    """First visit only: insert_one fails if a password already exists."""
    salt = os.urandom(16).hex()
    db().insert_one({"_id": "config", "version": 0, "values": {}, "salt": salt, "hash": pw_hash(password, salt)})


def missing(cfg):
    have = cfg.get("values", {})
    return [f["key"] for f in schema()["fields"] if f.get("required") and not (have.get(f["key"]) or os.environ.get(f["key"]))]


def export(cfg):
    write_private(ENVFILE, "".join("export %s=%s\n" % (k, shlex.quote(v)) for k, v in cfg.get("values", {}).items()))


def token():
    return hmac.new(load_cache().get("hash", "").encode(), b"csrf", hashlib.sha256).hexdigest()


def page(msg=""):
    values, fields = load_cache().get("values", {}), schema()["fields"]
    rows = []
    for f in fields:
        k, secret = f["key"], f.get("secret")
        val = "" if secret else values.get(k, f.get("default", ""))
        hint = "saved (leave empty to keep)" if secret and values.get(k) else ""
        rows.append('<label>%s%s<input name="%s" type="%s" value="%s" placeholder="%s"></label>' % (
            k, " *" if f.get("required") else "", k, "password" if secret else "text", html.escape(val), hint))
    known = {f["key"] for f in fields}
    extra = "\n".join("%s=%s" % (k, v) for k, v in values.items() if k not in known)
    return ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Hermes config</title><style>:root{color-scheme:light dark}body{font:16px sans-serif;max-width:34rem;'
            'margin:auto;padding:1rem}input,textarea{display:block;width:100%%;box-sizing:border-box;margin:4px 0 12px;'
            'padding:8px}button{padding:10px 16px;margin-right:8px}</style><div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap"><h2 style="margin:0">Config</h2><a href="/files" style="display:inline-block;padding:8px 14px;border-radius:8px;background:#0284c7;color:#fff;text-decoration:none;font-weight:600;font-size:14px">&#128194; Server File Manager (/root) &rarr;</a></div><p><b>%s</b></p>'
            '<form method="post" action="/config"><input type="hidden" name="_t" value="%s">%s'
            '<label>Extra (KEY=VALUE, one per line)<textarea name="_extra" rows="6">%s</textarea></label>'
            '<button name="_a" value="test" formtarget="_blank" formnovalidate>Test values</button><button name="_a" value="save">Save</button><button name="_a" value="restart">Save and restart</button></form>'
            ) % (html.escape(msg), token(), "".join(rows), html.escape(extra))


def build(form):
    old, values, fields = load_cache().get("values", {}), {}, schema()["fields"]
    for f in fields:
        k = f["key"]
        v = form.get(k, "").strip() or (old.get(k, "") if f.get("secret") else "")
        if v:
            values[k] = v
    for line in form.get("_extra", "").splitlines():
        if not line.strip():
            continue
        k, sep, v = line.partition("=")
        k = k.strip()
        if not sep or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", k) or k in BLOCKED:
            raise ValueError("Invalid or blocked line: " + k)
        values[k] = v.strip()
    cfg = {"version": schema()["version"], "values": values}
    if missing(cfg):
        raise ValueError("Required: " + ", ".join(missing(cfg)))
    return cfg


def run_tests(form):
    saved = load_cache().get("values", {})
    def val(k):
        return form.get(k, "").strip() or saved.get(k) or os.environ.get(k, "")
    out = []
    try:
        r = subprocess.run([os.environ.get("TGBAK_BIN") or "tgbak", "list"], capture_output=True, text=True, timeout=90,
                           env=dict(os.environ, TGBAK_URL=val("TGBAK_URL"), TGBAK_TOKEN=val("TGBAK_TOKEN")))
        out.append("BACKUP %s\n%s" % ("connected" if r.returncode == 0 else "FAILED", (r.stdout + r.stderr)[-1500:]))
    except Exception as e:
        out.append("BACKUP FAILED: " + type(e).__name__)
    base = (val("LLM_API_BASE") or "https://api.openai.com/v1").rstrip("/")
    for name, url, headers in (
            ("TELEGRAM", "https://api.telegram.org/bot%s/getMe" % val("TELEGRAM_BOT_TOKEN"), {}),
            ("LLM API (/models)", base + "/models", {"Authorization": "Bearer " + val("LLM_API_KEY")})):
        try:
            urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "hermes", **headers}), timeout=30).close()
            out.append(name + " OK")
        except urllib.error.HTTPError as e:
            out.append("%s FAILED: HTTP %s" % (name, e.code))
        except Exception as e:
            out.append("%s FAILED: %s" % (name, type(e).__name__))
    try:
        with open("/tmp/restore.log", errors="replace") as fh:
            out.append("LAST RESTORE LOG\n" + fh.read()[-2500:])
    except OSError:
        out.append("No restore log yet")
    text = "\n\n".join(out)
    for secret in (val("TGBAK_TOKEN"), val("TELEGRAM_BOT_TOKEN"), val("LLM_API_KEY")):
        if secret:
            text = text.replace(secret, "***")
    return text


def send(h, code, body, extra=None):
    data = body.encode()
    h.send_response(code)
    for k, v in {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                 "Content-Length": str(len(data)), **(extra or {})}.items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(data)


SETUP_PAGE = ('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><h2>Set config password</h2>'
              '<p>%s</p><form method="post" action="/config"><input type="password" name="_new" minlength="12" required> '
              '<button>Set password</button></form>')


def read_form(h):
    size = min(int(h.headers.get("Content-Length") or 0), 65536)
    return {k: v[0] for k, v in urllib.parse.parse_qs(h.rfile.read(size).decode(), keep_blank_values=True).items()}


def authorized(h, method):
    if not fetch():
        send(h, 503, "MongoDB unreachable. Check MONGO_URI and reload.")
        return False
    cfg = load_cache()
    if not cfg.get("hash"):
        msg = "At least 12 characters. Login name will be admin."
        if method == "POST":
            new = read_form(h).get("_new", "")
            if len(new) >= 12:
                try:
                    claim(new)
                    send(h, 200, '<a href="/config">Password set. Continue and log in as admin</a>')
                    return False
                except Exception:
                    msg = "Could not save. Reload."
        send(h, 200, SETUP_PAGE % msg)
        return False
    got = h.headers.get("Authorization", "")
    try:
        user, _, password = base64.b64decode(got[6:]).decode().partition(":")
    except ValueError:
        user, password = "", ""
    with LOCK:
        ok = user == "admin" and hmac.compare_digest(pw_hash(password, cfg["salt"]), cfg["hash"])
        if got and not ok:
            time.sleep(3)     # one wrong guess at a time
    if not ok:
        send(h, 401, "Login: admin", {"WWW-Authenticate": 'Basic realm="config"'})
    return ok


def handle(h, method, gate=False):
    """Serve /config. Returns True after a successful save."""
    if not authorized(h, method):
        return False
    if method == "GET":
        send(h, 200, page())
        return False
    form = read_form(h)
    if not hmac.compare_digest(form.get("_t", "").encode(), token().encode()):
        send(h, 403, "Reload the page and try again")
        return False
    if form.get("_a") == "test":
        send(h, 200, '<meta charset="utf-8"><pre style="white-space:pre-wrap">%s</pre>' % html.escape(run_tests(form)))
        return False
    try:
        cfg = build(form)
        save(cfg)
        export(cfg)
    except (ValueError, RuntimeError) as e:
        send(h, 400, page(str(e)))
        return False
    restart = form.get("_a") == "restart" and not gate
    send(h, 200, page("Saved. Starting..." if gate else "Saved. Restarting..." if restart else "Saved. Restart to apply."))
    if restart:
        open(RESTART, "w").close()
    return True


def gate():
    ok = fetch()
    cfg = load_cache()
    if ok and cfg["version"] >= schema()["version"] and not missing(cfg):
        export(cfg)
        return
    print("config: waiting for setup at /config", flush=True)
    done = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        timeout = 60

        def do_GET(self):
            if self.path.split("?")[0] == "/config":
                handle(self, "GET", True)
            else:                               # platform health check stays green while waiting
                send(self, 200, '<a href="/config">Setup required</a>')

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            if self.path.split("?")[0] == "/config" and handle(self, "POST", True):
                done.set()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), H)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    while not done.wait(30):      # a short database outage at boot must not leave the bot waiting for ever
        if fetch():
            cfg = load_cache()
            if cfg["version"] >= schema()["version"] and not missing(cfg):
                export(cfg)
                break
    time.sleep(2)
    server.shutdown()
    server.server_close()


if __name__ == "__main__" and sys.argv[1:] == ["gate"]:
    gate()
