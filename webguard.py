"""webguard.py - ONE password + ONE brute-force limiter for everything that is reachable on the public port.

Entry points that share it (so 2 wrong tries on one and 1 on another still add up to 3):
  * the /<port>/ reverse proxy (every internal port of this server)
  * the /picoclaw route (HTTP Basic, UI_BASIC_AUTH)
  * the dashboard's login form  /_login

Password: the one this project already uses - the part after the first ':' of the UI_BASIC_AUTH env var
("user:password"). Nothing is hard-coded and no new variable is needed. If UI_BASIC_AUTH is not set the
protected routes are switched OFF (fail closed), never left open.

Brute force: GUARD_MAX_FAIL (default 3) wrong passwords from one IP -> that IP is blocked for
GUARD_BLOCK_HOURS (default 3) hours. The state is kept in a small JSON file (GUARD_FILE, default
/tmp/webguard.json) so a process restart does not give an attacker a fresh set of tries.

Client IP: behind a reverse proxy (Koyeb / Render / Cloudflare) the socket address is the proxy, not the visitor.
GUARD_TRUST_PROXY (default 1) = number of proxies in front of us; the IP is taken from the RIGHT side of
X-Forwarded-For (the entry added by OUR proxy - the left side can be forged by the visitor).
0 = no proxy, use the socket address.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import threading
import time

MAX_FAIL = max(1, int(os.environ.get("GUARD_MAX_FAIL", "3") or 3))
BLOCK_SECS = int(float(os.environ.get("GUARD_BLOCK_HOURS", "3") or 3) * 3600)
TRUST_PROXY = max(0, int(os.environ.get("GUARD_TRUST_PROXY", "1") or 0))
STATE_FILE = os.environ.get("GUARD_FILE", "/tmp/webguard.json")
COOKIE = "hx_auth"
SESSION_SECS = int(float(os.environ.get("GUARD_SESSION_HOURS", "12") or 12) * 3600)


def auth_from_env():
    """The configured credentials: UI_BASIC_AUTH = "user:password" ('' if not configured)."""
    return (os.environ.get("UI_BASIC_AUTH", "") or "").strip()


def _digest(s):
    return hashlib.sha256((s or "").encode("utf-8")).digest()


class Guard:
    def __init__(self, auth_fn=auth_from_env, state_file=None, max_fail=None, block_secs=None,
                 trust_proxy=None, now=time.time):
        self._auth_fn = auth_fn               # returns "user:password" (read every time, so a change takes effect at once)
        self.state_file = STATE_FILE if state_file is None else state_file
        self.max_fail = MAX_FAIL if max_fail is None else max_fail
        self.block_secs = BLOCK_SECS if block_secs is None else block_secs
        self.trust_proxy = TRUST_PROXY if trust_proxy is None else trust_proxy
        self.now = now
        self._lock = threading.Lock()
        self._state = {}                      # ip -> {"n": wrong attempts, "until": blocked-until epoch, "t": last fail}
        self._load()

    # ── configuration ──
    @property
    def password(self):
        v = (self._auth_fn() or "").strip()
        return v.split(":", 1)[1] if ":" in v else ""

    @property
    def enabled(self):
        return bool(self.password)

    # ── persistence ──
    def _load(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._state = {k: v for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            self._state = {}

    def _save(self):
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._state, f)
            os.replace(tmp, self.state_file)
        except Exception:
            pass                               # a read-only disk must never break the login itself

    def _prune(self):
        t = self.now()
        for ip in [k for k, v in self._state.items()
                   if v.get("until", 0) <= t and t - v.get("t", 0) > self.block_secs]:
            self._state.pop(ip, None)

    # ── client ip ──
    def client_ip(self, headers, peer):
        ip = peer or ""
        if self.trust_proxy > 0:
            parts = [p.strip() for p in (headers.get("X-Forwarded-For", "") or "").split(",") if p.strip()]
            if len(parts) >= self.trust_proxy:
                ip = parts[-self.trust_proxy]
        for cand in (ip, peer):
            try:
                return str(ipaddress.ip_address((cand or "").strip()))
            except ValueError:
                continue
        return "unknown"

    # ── brute force ──
    def blocked_for(self, ip):
        """seconds this IP is still blocked (0 = not blocked)."""
        with self._lock:
            v = self._state.get(ip)
            if not v:
                return 0
            left = int(v.get("until", 0) - self.now())
            if left > 0:
                return left
            if v.get("n", 0) >= self.max_fail:      # block is over -> fresh set of tries
                self._state.pop(ip, None)
                self._save()
            return 0

    def attempts_left(self, ip):
        with self._lock:
            v = self._state.get(ip) or {}
            if v.get("until", 0) > self.now():
                return 0
            return max(0, self.max_fail - int(v.get("n", 0)))

    def record_fail(self, ip):
        """-> (attempts_left, blocked_seconds)"""
        with self._lock:
            self._prune()
            v = self._state.setdefault(ip, {"n": 0, "until": 0, "t": 0})
            if v.get("until", 0) <= self.now() and v.get("n", 0) >= self.max_fail:
                v["n"] = 0                           # an old, finished block
            v["n"] = int(v.get("n", 0)) + 1
            v["t"] = self.now()
            if v["n"] >= self.max_fail:
                v["until"] = self.now() + self.block_secs
            self._save()
            left = max(0, self.max_fail - v["n"])
            return left, (self.block_secs if v["n"] >= self.max_fail else 0)

    def record_ok(self, ip):
        with self._lock:
            if ip in self._state and self._state[ip].get("until", 0) <= self.now():
                self._state.pop(ip, None)
                self._save()

    def unblock(self, ip):
        with self._lock:
            self._state.pop(ip, None)
            self._save()

    def blocked_list(self):
        with self._lock:
            t = self.now()
            return {ip: int(v["until"] - t) for ip, v in self._state.items() if v.get("until", 0) > t}

    # ── password / session cookie ──
    def check_password(self, candidate):
        pw = self.password
        if not pw:
            return False
        return hmac.compare_digest(_digest(candidate), _digest(pw))

    def check_basic(self, header_value):
        """Authorization: Basic ... must equal the full UI_BASIC_AUTH value ("user:password")."""
        import base64
        full = (self._auth_fn() or "").strip()
        if not full or not (header_value or "").lower().startswith("basic "):
            return False
        try:
            got = base64.b64decode(header_value[6:]).decode("utf-8")
        except Exception:
            return False
        return hmac.compare_digest(_digest(got), _digest(full))

    def _key(self):
        return hashlib.sha256(b"hermes-guard|" + self.password.encode("utf-8")).digest()

    def make_cookie(self):
        exp = str(int(self.now()) + SESSION_SECS)
        sig = hmac.new(self._key(), exp.encode(), hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def valid_cookie(self, value):
        if not self.enabled or not value or "." not in value:
            return False
        exp, sig = value.split(".", 1)
        if not exp.isdigit() or int(exp) < self.now():
            return False
        good = hmac.new(self._key(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good)       # changing the password invalidates every old cookie


def parse_cookies(header):
    out = {}
    for part in (header or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def human_duration(secs):
    secs = max(0, int(secs))
    h, m = divmod(secs, 3600)
    m //= 60
    return f"{h} h {m} min" if h else f"{m} min"
