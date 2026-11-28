"""portproxy.py - reach EVERY internal port of this server through the ONE public port.

  https://<your-domain>/<port>/<path>      ->   http://127.0.0.1:<port>/<path>

* listening_ports()  scans /proc/net/tcp{,6}: a port that starts listening later shows up on the next scan,
                     a port that stops disappears. No registration needed.
* proxy(handler, ...) streams the request/response (no whole-file buffering, so big downloads keep RAM flat),
                     passes WebSocket / Upgrade connections through as a raw tunnel, and fixes what breaks under a
                     path prefix: Location headers, Set-Cookie Path, root-absolute links in HTML.

Authentication is NOT done here - keep_alive.py checks the shared webguard (password + 3-strikes IP block)
before it calls proxy().

Env: PROXY_EXCLUDE_PORTS  extra ports that must never be proxied (comma separated). Always excluded: the public
                          port itself (would loop) and 1055 (tailscale SOCKS).
     PROXY_MAX_HTML       largest HTML page (bytes) whose links are rewritten, default 5000000
"""
import http.client
import os
import re
import select
import socket
import threading

HOST = "127.0.0.1"
MAX_PORT = 65535
MAX_HTML = int(os.environ.get("PROXY_MAX_HTML", "5000000") or 5000000)
PATH_RE = re.compile(r"^/(\d{1,5})(?=/|\?|$)")

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "proxy-connection"}

KNOWN = {10000: "Hermes dashboard (keep_alive, /memory)", 18790: "PicoClaw gateway health", 18800: "PicoClaw web UI",
         18799: "LLM guard proxy", 8765: "File agent (fsd, Machines page)", 8099: "Port index (tailscale)"}


def excluded_ports(public_port):
    ex = {int(public_port), 1055}
    for x in os.environ.get("PROXY_EXCLUDE_PORTS", "").replace(" ", "").split(","):
        if x.isdigit():
            ex.add(int(x))
    return ex


# ── listening ports ──
def _port_of(h):
    return int(h.split(":")[1], 16)


def listening_ports(files=("/proc/net/tcp", "/proc/net/tcp6")):
    """sorted list of TCP ports in LISTEN state (any address)."""
    ports = set()
    for fn in files:
        try:
            with open(fn) as fh:
                lines = fh.read().splitlines()[1:]
        except OSError:
            continue
        for ln in lines:
            f = ln.split()
            if len(f) > 3 and f[3] == "0A":          # 0A = LISTEN
                try:
                    ports.add(_port_of(f[1]))
                except (ValueError, IndexError):
                    pass
    return sorted(ports)


def port_list(public_port, files=("/proc/net/tcp", "/proc/net/tcp6")):
    ex = excluded_ports(public_port)
    out = []
    for p in listening_ports(files):
        if 0 < p <= MAX_PORT and p not in ex:
            out.append({"port": p, "label": KNOWN.get(p, ""), "path": f"/{p}/"})
    return out


def parse_path(path):
    """'/8100/a/b?x=1' -> (8100, '/a/b', '?x=1');  not a port path -> None."""
    m = PATH_RE.match(path)
    if not m:
        return None
    port = int(m.group(1))
    rest = path[m.end():]
    q = ""
    if "?" in rest:
        rest, q = rest.split("?", 1)
        q = "?" + q
    return port, rest or "/", q, (rest == "" and not q)


def port_open(port, timeout=0.6):
    try:
        with socket.create_connection((HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


# ── rewriting ──
_LINK_RE = re.compile(r"""(\s(?:src|href|action|data-src|poster)\s*=\s*["'])/(?!/)""", re.I)


def rewrite_html(html, port):
    """root-absolute links -> under /<port>/ (best effort; links built by JavaScript are not touched)."""
    prefix = f"/{port}/"
    return _LINK_RE.sub(lambda m: m.group(1) + prefix, html)


def rewrite_location(value, port):
    if value.startswith("/") and not value.startswith("//"):
        return f"/{port}{value}"
    m = re.match(r"^https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])(?::(\d+))?(/.*)?$", value, re.I)
    if m and int(m.group(1) or 80) == port:
        return f"/{port}{m.group(2) or '/'}"
    return value


def rewrite_set_cookie(value, port):
    return re.sub(r"(?i)(;\s*path\s*=\s*)/", lambda m: f"{m.group(1)}/{port}/", value) \
        if re.search(r"(?i);\s*path\s*=", value) else value + f"; Path=/{port}/"


# ── the proxy ──
def _client_headers(handler, port, client_ip, cookie_name):
    h = {}
    for k, v in handler.headers.items():
        kl = k.lower()
        if kl in HOP or kl in ("host", "content-length", "accept-encoding", "x-forwarded-for", "x-forwarded-prefix",
                               "x-forwarded-proto", "x-forwarded-host", "authorization"):
            continue
        if kl == "cookie":                         # our own login cookie never reaches the app
            keep = [c.strip() for c in v.split(";") if c.strip() and not c.strip().startswith(cookie_name + "=")]
            if not keep:
                continue
            v = "; ".join(keep)
        h[k] = v
    h["Host"] = f"{HOST}:{port}"
    h["Accept-Encoding"] = "identity"                # so HTML can be rewritten and the stream stays simple
    h["X-Forwarded-For"] = client_ip
    h["X-Forwarded-Prefix"] = f"/{port}"
    h["X-Forwarded-Proto"] = handler.headers.get("X-Forwarded-Proto", "http")
    h["X-Forwarded-Host"] = handler.headers.get("Host", "")
    return h


def _is_upgrade(handler):
    return "upgrade" in (handler.headers.get("Connection", "") or "").lower() and \
        bool(handler.headers.get("Upgrade"))


def _tunnel(handler, port, path_q, client_ip, cookie_name):
    """WebSocket & co: send the request upstream, then copy bytes both ways until either side closes."""
    try:
        up = socket.create_connection((HOST, port), timeout=10)
    except OSError as e:
        handler.send_error(502, f"port {port} is not reachable: {e}")
        return
    hdr = _client_headers(handler, port, client_ip, cookie_name)
    hdr["Connection"] = "Upgrade"
    hdr["Upgrade"] = handler.headers.get("Upgrade")
    for k in ("Sec-WebSocket-Key", "Sec-WebSocket-Version", "Sec-WebSocket-Protocol", "Sec-WebSocket-Extensions", "Origin"):
        if handler.headers.get(k):
            hdr[k] = handler.headers.get(k)
    if "Origin" in hdr:                              # app checks Origin == Host
        hdr["Origin"] = f"http://{HOST}:{port}"
    req = f"{handler.command} {path_q} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdr.items()) + "\r\n"
    up.sendall(req.encode("latin-1", "replace"))
    cli = handler.connection
    handler.close_connection = True
    up.settimeout(None)
    cli.settimeout(None)
    socks = [cli, up]
    try:
        while True:
            r, _, x = select.select(socks, [], socks, 120)
            if x or not r:
                break
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                (up if s is cli else cli).sendall(data)
    except OSError:
        pass
    finally:
        try:
            up.close()
        except OSError:
            pass


def proxy(handler, port, rest, query, client_ip, cookie_name="hx_auth"):
    """Forward the current request of `handler` (a BaseHTTPRequestHandler) to 127.0.0.1:port."""
    path_q = rest + query
    if _is_upgrade(handler):
        return _tunnel(handler, port, path_q, client_ip, cookie_name)

    body = None
    n = handler.headers.get("Content-Length")
    if n and n.isdigit() and int(n) > 0:
        body = handler.rfile.read(int(n))
    hdr = _client_headers(handler, port, client_ip, cookie_name)
    if body is not None:
        hdr["Content-Length"] = str(len(body))
    try:
        conn = http.client.HTTPConnection(HOST, port, timeout=60)
        conn.request(handler.command, path_q, body=body, headers=hdr)
        resp = conn.getresponse()
    except Exception as e:  # noqa: BLE001
        handler._send(502, "text/plain; charset=utf-8", f"Port {port} is not reachable ({type(e).__name__}). "
                                                        "Is something still listening there?")
        return

    ctype = resp.getheader("Content-Type", "") or ""
    is_html = "text/html" in ctype.lower()
    clen = resp.getheader("Content-Length")
    headers = []
    for k, v in resp.getheaders():
        kl = k.lower()
        if kl in HOP or kl == "content-length":
            continue
        if kl == "location":
            v = rewrite_location(v, port)
        elif kl == "set-cookie":
            v = rewrite_set_cookie(v, port)
        elif kl == "content-security-policy":        # the app's own CSP would be wrong for our path; keep it
            pass
        headers.append((k, v))

    try:
        if is_html and (not clen or (clen.isdigit() and int(clen) <= MAX_HTML)) and handler.command != "HEAD":
            data = resp.read(MAX_HTML + 1)
            if len(data) <= MAX_HTML:
                enc = "utf-8"
                m = re.search(r"charset=([\w-]+)", ctype, re.I)
                if m:
                    enc = m.group(1)
                try:
                    data = rewrite_html(data.decode(enc, "replace"), port).encode(enc, "replace")
                except LookupError:
                    pass
            handler.send_response(resp.status)
            for k, v in headers:
                handler.send_header(k, v)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        handler.send_response(resp.status)
        for k, v in headers:
            handler.send_header(k, v)
        if clen is not None:
            handler.send_header("Content-Length", clen)
        else:
            handler.close_connection = True          # unknown length: the end of the body = closing the connection
        handler.end_headers()
        if handler.command == "HEAD":
            return
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
        handler.close_connection = True
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
