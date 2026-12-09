#!/usr/bin/env python3
"""Telegram ``/waqr`` command + ``waqr`` CLI: send the WhatsApp link QR to Telegram as a PHOTO.

Why: the QR that PicoClaw prints in the log only lives ~2.5 minutes after (re)start, usually while nobody is watching
the deploy log. With this you link WhatsApp whenever you want:

  1. send ``/waqr`` to the bot (or tell the agent "whatsapp connect" - it runs ``waqr``)
  2. a QR photo arrives in Telegram; WhatsApp -> Linked devices -> Link a device -> scan it
  3. every ~20 s WhatsApp makes a new QR: the new photo arrives and the old one is deleted
  4. "WhatsApp linked" message = done; the session is stored, restarts do not need a new QR

How: the patched PicoClaw (patches/picoclaw-whatsapp-version.patch) writes the raw QR string to WHATSAPP_QR_FILE
(default /tmp/whatsapp_qr.txt) and removes it when the login ends. If there is no fresh QR, this module POSTs the
gateway's /reload (restarts the channels, which starts a new WhatsApp login = new QR). The QR is rendered with the
``qrcode`` package and uploaded with sendPhoto using the bot token - nothing leaves the container except to Telegram.

Env: WA_QR_COMMAND=0 turns the /waqr command off; WHATSAPP_QR_FILE, WHATSAPP_SESSION_PATH, PICOCLAW_HEALTH_PORT.
"""
import http.client
import io
import json
import os
import re
import sqlite3
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.request
import uuid

HOME = os.path.expanduser("~")
COMMAND_RE = re.compile(r"^/waqr(?:@\w+)?\s*$", re.I)
FRESH_SECONDS = 20          # a QR file younger than this is the live QR, no reload needed
FLOW_SECONDS = 240          # WhatsApp gives up after ~160 s; keep watching a bit longer
POLL_SECONDS = 2
CAPTION = ("📱 WhatsApp → Linked devices → Link a device → हा QR scan करा.\n"
           "⏱ ~20 सेकंद valid. नवीन QR आला की जुना आपोआप delete होतो.")

MAX_VERSION_FIXES = 2        # automatic "set newest version + reload" rounds after a 405
REJECTED_VERSION_RE = re.compile(r"client version: (\d+\.\d+\.\d+)")

_lock = threading.Lock()


# --------------------------------------------------------------------------- command detection
def last_user_text(payload):
    msgs = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(msgs, list) or not msgs or not isinstance(msgs[-1], dict) or msgs[-1].get("role") != "user":
        return None
    content = msgs[-1].get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        return "".join(parts) if parts else None
    return None


def is_waqr_command(payload):
    if os.environ.get("WA_QR_COMMAND", "1").strip() == "0":
        return False
    text = last_user_text(payload)
    return bool(text and COMMAND_RE.match(text.strip()))


# --------------------------------------------------------------------------- local state
def qr_file():
    return os.environ.get("WHATSAPP_QR_FILE", "").strip() or "/tmp/whatsapp_qr.txt"


def read_qr():
    """(code, mtime) of the current QR, or (None, 0)."""
    path = qr_file()
    try:
        mtime = os.path.getmtime(path)
        with open(path, "r", encoding="utf-8") as fh:
            code = fh.read().strip()
        return (code or None), mtime
    except OSError:
        return None, 0


def session_db():
    base = os.environ.get("WHATSAPP_SESSION_PATH", "").strip()
    if not base:
        home = os.environ.get("PICOCLAW_HOME", os.path.join(HOME, ".picoclaw"))
        workspace = os.environ.get("PICOCLAW_WORKSPACE", os.path.join(home, "workspace"))
        base = os.path.join(workspace, "whatsapp")
    return os.path.join(base, "store.db")


def linked_jid():
    """The linked WhatsApp id if this container is already paired, else None."""
    db = session_db()
    if not os.path.isfile(db):
        return None
    try:
        con = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=3)
        try:
            row = con.execute("SELECT jid FROM whatsmeow_device LIMIT 1").fetchone()
        finally:
            con.close()
        return str(row[0]) if row and row[0] else None
    except sqlite3.Error:
        return None


def gateway_reload(force_relogin=True):
    """POST /reload on the local PicoClaw gateway (restarts the channels -> new WhatsApp login). (ok, message)"""
    home = os.environ.get("PICOCLAW_HOME", os.path.join(HOME, ".picoclaw"))
    token, port = "", os.environ.get("PICOCLAW_HEALTH_PORT", "18790").strip() or "18790"
    try:
        with open(os.path.join(home, ".picoclaw.pid"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        token = str(data.get("token") or "")
        port = str(data.get("port") or port)
    except (OSError, ValueError):
        pass
    # PicoClaw's /reload only restarts channels whose config CHANGED; this file (read by the patched channel manager)
    # forces the WhatsApp channel to stop/start, i.e. a brand new QR login.
    # (force_relogin=False: plain config reload, e.g. a changed allow list - the saved session is reused, no new QR.)
    try:
        if force_relogin:
            with open(os.environ.get("WHATSAPP_RELOGIN_FILE", "").strip() or "/tmp/whatsapp_relogin", "w", encoding="utf-8") as fh:
                fh.write(str(time.time()))
    except OSError:
        pass
    req = urllib.request.Request(f"http://127.0.0.1:{port}/reload", data=b"", method="POST")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status == 200, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} {exc.read().decode('utf-8', 'replace')[:120]}"
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:160]


# --------------------------------------------------------------------------- error diagnosis (gateway log)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
WA_LINE_RE = re.compile(r"whatsapp|\bERR\b|\bERROR\b|outdated|405|websocket", re.I)
OUTDATED_RE = re.compile(r"client outdated|\(405\)|err-client-outdated", re.I)
MAX_LOG_LINES = 12
MAX_LOG_CHARS = 2500


def picoclaw_log_file():
    return os.environ.get("PICOCLAW_LOG_FILE", "").strip() or "/tmp/picoclaw.log"


def log_mark():
    """Current size of the PicoClaw log: everything after it belongs to the login attempt we are about to start."""
    try:
        return os.path.getsize(picoclaw_log_file())
    except OSError:
        return 0


def wa_log_since(mark):
    """WhatsApp / error lines written to the PicoClaw log after `mark` (ANSI colours stripped, newest last)."""
    path = picoclaw_log_file()
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(mark if 0 <= mark <= size else 0)      # log was truncated/rotated -> read from the start
            raw = fh.read(400_000).decode("utf-8", "replace")
    except OSError:
        return []
    lines = []
    for line in raw.splitlines():
        line = ANSI_RE.sub("", line).strip()
        if line and WA_LINE_RE.search(line) and line not in lines[-3:]:
            lines.append(line[:300])
    return lines


def diagnosis(mark):
    """Human readable reason + the relevant log lines, appended to every failure message of the flow."""
    lines = wa_log_since(mark)
    out = []
    if any(OUTDATED_RE.search(x) for x in lines):
        out.append("🔎 कारण: WhatsApp ने client version नाकारला (Client outdated 405). Env WHATSAPP_CLIENT_VERSION "
                   "(उदा. 2.3000.1054751086, latest web.whatsapp.com चा client_revision) set करून restart करा, "
                   "किंवा PicoClaw नवीन patch सोबत rebuild करा.")
    elif not any(re.search(r"whatsapp", x, re.I) and not re.search(r"Channels enabled", x) for x in lines):
        out.append("🔎 कारण अजून स्पष्ट नाही: Gateway log मध्ये WhatsApp ची एकही line आली नाही (QR, error, किंवा 'WhatsApp channel starting'). "
                   "म्हणजे channel सुरू झाला नाही किंवा नवीन build चा patch (+whatsapp) चालत नाही. "
                   "सोबतची waqr-error-log.txt मध्ये ENVIRONMENT (session folder, network checks) बघा.")
    if lines:
        tail = "\n".join(lines[-MAX_LOG_LINES:])
        out.append("📜 Log (शेवटच्या WhatsApp/error lines):\n" + tail[-MAX_LOG_CHARS:])
    return "\n\n".join(out)


def probe_host(host, port=443, timeout=6):
    """TCP + TLS handshake to host:port, e.g. WhatsApp's websocket host. Returns 'OK 123ms' or the error."""
    import socket
    import ssl
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=host):
                pass
        return f"OK {int((time.time() - t0) * 1000)}ms"
    except Exception as exc:  # noqa: BLE001
        return f"FAILED {exc!r}"[:160]


def environment_report():
    db = session_db()
    folder = os.path.dirname(db)
    try:
        files = ", ".join(f"{n} ({os.path.getsize(os.path.join(folder, n))}b)" for n in sorted(os.listdir(folder))) or "empty"
    except OSError:
        files = "folder does not exist"
    return (f"WHATSAPP_ENABLED={os.environ.get('WHATSAPP_ENABLED', '')!r} "
            f"WHATSAPP_ALLOW_FROM set={bool(os.environ.get('WHATSAPP_ALLOW_FROM', '').strip())} "
            f"WHATSAPP_CLIENT_VERSION={os.environ.get('WHATSAPP_CLIENT_VERSION', '')!r}\n"
            f"linked (store.db): {linked_jid()}\nsession folder {folder}: {files}\n"
            f"qr file {qr_file()}: {'exists' if os.path.exists(qr_file()) else 'missing'}\n"
            f"network web.whatsapp.com:443 -> {probe_host('web.whatsapp.com')}\n"
            f"network g.whatsapp.net:443 -> {probe_host('g.whatsapp.net')}\n"
            f"network raw.githubusercontent.com:443 -> {probe_host('raw.githubusercontent.com')}\n")


def build_log_file(mark, reason, dest_dir=None):
    """A redacted .txt with everything the gateway logged since this /waqr started (+ the end of gateway.log)."""
    try:
        import log_command
        secret_re = log_command._secret_regex()
        scrub = lambda b: log_command.redact(b, secret_re)          # noqa: E731
    except Exception:  # noqa: BLE001 - never lose the log because redaction is unavailable
        scrub = lambda b: b                                            # noqa: E731
    parts = [f"/waqr failed: {reason}\ntime: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
             f"picoclaw build: {_read_small('/etc/picoclaw-version') or 'unknown'}\n"
             f"version file ({version_file_path()}): {_read_small(version_file_path()) or 'none'}\n"]
    try:
        parts.append("\n===== ENVIRONMENT =====\n" + environment_report())
    except Exception as exc:  # noqa: BLE001
        parts.append(f"\n===== ENVIRONMENT =====\n(report failed: {exc!r})\n")
    for title, path, start in (("PICOCLAW LOG since /waqr", picoclaw_log_file(), mark),
                               ("GATEWAY LOG (tail)", os.path.join(os.environ.get("PICOCLAW_HOME", os.path.join(HOME, ".picoclaw")),
                                                                    "logs", "gateway.log"), -60000)):
        try:
            size = os.path.getsize(path)
            begin = start if start >= 0 else max(0, size + start)
            with open(path, "rb") as fh:
                fh.seek(begin if begin <= size else 0)
                body = ANSI_RE.sub("", fh.read(300_000).decode("utf-8", "replace")).encode("utf-8")
            parts.append(f"\n===== {title} ({path}) =====\n" + scrub(body).decode("utf-8", "replace"))
        except OSError:
            parts.append(f"\n===== {title} ({path}) =====\n(not readable)\n")
    out = os.path.join(dest_dir or tempfile.gettempdir(), "waqr-error-log.txt")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("".join(parts))
    return out


def _read_small(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read(200).strip()
    except OSError:
        return ""


def version_file_path():
    try:
        import wa_version
        return wa_version.version_file()
    except Exception:  # noqa: BLE001
        return "/tmp/wa_version.txt"


def send_log_file(token, ids, mark, reason):
    """Failure path: upload the log as a .txt document to every owner chat."""
    try:
        import log_command
        path = build_log_file(mark, reason)
        for chat in ids:
            log_command.send_document(token, chat, path, f"📎 /waqr error log ({reason})")
    except Exception as exc:  # noqa: BLE001
        print(f"[waqr] could not send the log file: {exc!r}", file=sys.stderr)


# --------------------------------------------------------------------------- QR image + Telegram
def make_png(code):
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_L
    except ImportError as exc:  # pragma: no cover - the Dockerfile installs qrcode[pil]
        raise RuntimeError("python package 'qrcode[pil]' is not installed (pip install qrcode[pil])") from exc
    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_L, box_size=10, border=4)
    qr.add_data(code)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return buf.getvalue()


def _tg(token, method, fields, file_field=None, timeout=30):
    """Telegram Bot API call (multipart when a file is attached). Returns the parsed JSON (never raises)."""
    boundary = "----hermes" + uuid.uuid4().hex
    body = b""
    for name, value in fields.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode("utf-8")
    if file_field:
        name, filename, ctype, blob = file_field
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
                 f"Content-Type: {ctype}\r\n\r\n").encode("utf-8") + blob + b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=timeout)
    try:
        conn.request("POST", f"/bot{token}/{method}", body=body,
                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return json.loads(conn.getresponse().read().decode("utf-8", "replace") or "{}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "description": repr(exc)[:150]}
    finally:
        conn.close()


def send_text(token, chat_id, text):
    return _tg(token, "sendMessage", {"chat_id": chat_id, "text": text})


def send_photo(token, chat_id, png):
    res = _tg(token, "sendPhoto", {"chat_id": chat_id, "caption": CAPTION},
              ("photo", "whatsapp-qr.png", "image/png", png))
    return (res.get("result") or {}).get("message_id") if res.get("ok") else None


def delete_message(token, chat_id, message_id):
    _tg(token, "deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def _owner():
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    ids = [x.strip() for x in (os.environ.get("TELEGRAM_ALLOW_FROM") or "").split(",")]
    return token, [x for x in ids if x.lstrip("-").isdigit()]


# --------------------------------------------------------------------------- the flow
def run_flow(token, ids, say=None, timeout=FLOW_SECONDS, poll=POLL_SECONDS, sleep=time.sleep, clock=time.time,
             send_file=None, resolve_version=None, write_version=None):
    """Get a live QR (reload the gateway if needed) and keep the newest QR photo in Telegram until linked/expired."""
    say = say or (lambda text: [send_text(token, c, text) for c in ids])
    send_file = send_file or (lambda mark, reason: send_log_file(token, ids, mark, reason))
    if resolve_version is None or write_version is None:
        import wa_version
        resolve_version = resolve_version or wa_version.resolve
        write_version = write_version or wa_version.write
    rejected, fixes = set(), 0
    jid = linked_jid()
    if jid:
        say(f"✅ WhatsApp आधीच linked आहे ({jid}). नवीन QR हवा असेल तर आधी WhatsApp मधून जुनं linked device काढा आणि "
            "session folder (workspace/whatsapp) delete करा.")
        return "already-linked"
    mark = log_mark()
    code, mtime = read_qr()
    if not (code and clock() - mtime < FRESH_SECONDS):
        try:
            os.unlink(qr_file())            # never send a stale (expired) code
        except OSError:
            pass
        ok, msg = gateway_reload()
        if not ok:
            say(f"❌ Gateway reload फेल ({msg}). PicoClaw चालू आहे का तपासा; नाहीतर container restart करा - "
                "restart नंतर नवीन QR आपोआप येतो आणि /waqr तो पाठवेल.\n\n" + diagnosis(0))
            send_file(0, "gateway reload failed")
            return "reload-failed"
        say("⏳ WhatsApp login सुरू करतोय, QR १०-३० सेकंदात येईल. फोन तयार ठेवा.")
    deadline = clock() + timeout
    last, sent = None, {}
    while clock() < deadline:
        code, _ = read_qr()
        if code is None and last is None:
            new_lines = wa_log_since(mark)
            if any(OUTDATED_RE.search(x) for x in new_lines):
                for x in new_lines:
                    m = REJECTED_VERSION_RE.search(x)
                    if m:
                        rejected.add(m.group(1))
                # 405: find the newest version WhatsApp has not rejected yet, write it, restart the login - automatically
                fixed = None
                if fixes < MAX_VERSION_FIXES:
                    try:
                        fixed = resolve_version(exclude=rejected)
                    except Exception:  # noqa: BLE001
                        fixed = None
                if fixed:
                    fixes += 1
                    write_version(fixed)
                    say(f"🔧 WhatsApp ने version नाकारला (405). आपोआप नवीन version {fixed} set करून परत प्रयत्न करतोय "
                        f"({fixes}/{MAX_VERSION_FIXES})...")
                    mark = log_mark()
                    try:
                        os.unlink(qr_file())
                    except OSError:
                        pass
                    ok, msg = gateway_reload()
                    if not ok:
                        say(f"❌ Gateway reload फेल ({msg}).\n\n" + diagnosis(0))
                        send_file(0, "gateway reload failed after version fix")
                        return "reload-failed"
                    deadline = clock() + timeout
                    sleep(poll)
                    continue
                say("❌ WhatsApp ने login नाकारला (Client outdated 405) आणि आपोआप चालेल असा नवा version मिळाला नाही; QR येणार नाही.\n\n"
                    + diagnosis(mark))
                send_file(mark, "client outdated 405")
                return "client-outdated"
        if code and code != last:
            try:
                png = make_png(code)
            except Exception as exc:  # noqa: BLE001
                say(f"❌ QR image बनवता आली नाही: {exc}")
                return "render-failed"
            for chat in ids:
                new_id = send_photo(token, chat, png)
                if new_id and sent.get(chat):
                    delete_message(token, chat, sent[chat])
                if new_id:
                    sent[chat] = new_id
            last = code
        elif code is None and last is not None:
            sleep(3)                         # QR file is removed on success AND on timeout: see which one it was
            jid = linked_jid()
            for chat, mid in sent.items():
                delete_message(token, chat, mid)
            if jid:
                say(f"✅ WhatsApp linked ({jid}). आता WhatsApp वरून message पाठवून बघा.")
                return "linked"
            say("⌛ QR expire झाला (link झालं नाही). पुन्हा /waqr पाठवा.\n\n" + diagnosis(mark))
            send_file(mark, "QR expired")
            return "expired"
        sleep(poll)
    for chat, mid in sent.items():
        delete_message(token, chat, mid)
    say("⌛ वेळ संपली, QR मिळाला नाही / scan झाला नाही. पुन्हा /waqr पाठवा.\n\n" + diagnosis(mark))
    send_file(mark, "timeout, no QR" if last is None else "timeout, not scanned")
    return "timeout"


def start_async(token=None, ids=None):
    """Called from llm_proxy for /waqr: start the flow in a background thread, return the immediate chat reply."""
    if token is None or ids is None:
        token, ids = _owner()
    if not token or not ids:
        return "⚠️ /waqr: TELEGRAM_BOT_TOKEN / TELEGRAM_ALLOW_FROM सेट नाहीत."
    if not _lock.acquire(blocking=False):
        return "⏳ /waqr आधीच चालू आहे - QR photo येईपर्यंत थांबा."
    if linked_jid():
        _lock.release()
        return f"✅ WhatsApp आधीच linked आहे ({linked_jid()})."

    def work():
        try:
            time.sleep(4)                    # let this very reply reach Telegram before the channels are restarted
            run_flow(token, ids)
        except Exception as exc:  # noqa: BLE001
            print(f"[waqr] flow failed: {exc!r}", file=sys.stderr)
        finally:
            _lock.release()

    threading.Thread(target=work, name="waqr", daemon=True).start()
    return "📲 WhatsApp QR तयार करतोय - काही सेकंदात photo म्हणून येईल."


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help", "help"):
        print("waqr          send the WhatsApp link QR to Telegram (reloads the gateway if there is no live QR)\n"
              "waqr status   linked or not")
        return 0
    if argv and argv[0] == "status":
        jid = linked_jid()
        print(f"linked: {jid}" if jid else "not linked")
        return 0
    token, ids = _owner()
    if not token or not ids:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_ALLOW_FROM are not set", file=sys.stderr)
        return 1
    result = run_flow(token, ids, say=lambda t: (print(t, flush=True), [send_text(token, c, t) for c in ids]))
    print("result:", result)
    return 0 if result in ("linked", "already-linked") else 2


if __name__ == "__main__":
    sys.exit(main())
