"""webguard.py - ONE password + ONE recurring escalating brute-force limiter for everything on the public port.

Entry points that share it (so 2 wrong tries on one and 1 on another still add up to 3):
  * the /config file manager & editor
  * the /<port>/ reverse proxy (every internal port of this server)
  * the /picoclaw route (HTTP Basic, UI_BASIC_AUTH)
  * the dashboard's login form  /_login

Password: the part after the first ':' of UI_BASIC_AUTH ("user:password"). If UI_BASIC_AUTH is not set,
protected routes fail closed.

Recurring escalating brute-force block (no warning before block):
  * GUARD_MAX_FAIL (default 3) wrong passwords from one IP -> blocked without prior warning:
      1st block:  30 min
      2nd block:  90 min
      3rd+ block: 180 min
  * Schedule configurable via GUARD_BLOCK_SCHEDULE_MINS (default "30,90,180").
  * State is persisted in GUARD_FILE (default /tmp/webguard.json) and auto-reloaded when modified externally
    (e.g. by the Telegram /unlock command), so unlocking takes effect immediately without a restart.

Client IP: behind a reverse proxy (Koyeb / Render / Cloudflare) the socket address is the proxy, not the visitor.
GUARD_TRUST_PROXY (default 1) = number of proxies in front of us; IP is taken from the RIGHT side of X-Forwarded-For.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import threading
import time

MAX_FAIL = max(1, int(os.environ.get("GUARD_MAX_FAIL", "3") or 3))


def _parse_schedule_mins(raw):
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            mins = float(part)
            if mins > 0:
                out.append(int(mins * 60))
        except ValueError:
            pass
    return tuple(out) if out else (30 * 60, 90 * 60, 180 * 60)


DEFAULT_BLOCK_SCHEDULE = _parse_schedule_mins(os.environ.get("GUARD_BLOCK_SCHEDULE_MINS", "30,90,180"))
BLOCK_SECS = DEFAULT_BLOCK_SCHEDULE[0]
STRIKE_MEMORY_SECS = int(float(os.environ.get("GUARD_STRIKE_MEMORY_HOURS", "24") or 24) * 3600)
TRUST_PROXY = max(0, int(os.environ.get("GUARD_TRUST_PROXY", "1") or 0))
STATE_FILE = os.environ.get("GUARD_FILE", "/tmp/webguard.json")
COOKIE = "hx_auth"
SESSION_SECS = int(float(os.environ.get("GUARD_SESSION_HOURS", "12") or 12) * 3600)


def auth_from_env():
    """The configured credentials: UI_BASIC_AUTH = "user:password" or "password" ('' if not configured)."""
    return (os.environ.get("UI_BASIC_AUTH", "") or "").strip()


def normalize_auth(raw):
    """Normalize UI_BASIC_AUTH: 'pass' -> 'admin:pass', ':pass' -> 'admin:pass', 'u:p' -> 'u:p', ''/'u:' -> ''."""
    v = (raw or "").strip()
    if not v:
        return ""
    if ":" not in v:
        return f"admin:{v}"
    user, pw = v.split(":", 1)
    if not pw:
        return ""
    return f"{user or 'admin'}:{pw}"


def _digest(s):
    return hashlib.sha256((s or "").encode("utf-8")).digest()


class Guard:
    def __init__(self, auth_fn=auth_from_env, state_file=None, max_fail=None, block_secs=None,
                 block_schedule=None, trust_proxy=None, now=time.time):
        self._auth_fn = auth_fn               # returns "user:password" (read every time, so a change takes effect at once)
        self.state_file = STATE_FILE if state_file is None else state_file
        self.max_fail = MAX_FAIL if max_fail is None else max_fail
        if block_schedule is not None:
            self.block_schedule = tuple(max(1, int(s)) for s in block_schedule)
        elif block_secs is not None:
            self.block_schedule = (max(1, int(block_secs)),)
        else:
            self.block_schedule = DEFAULT_BLOCK_SCHEDULE
        self.block_secs = self.block_schedule[0]
        self.trust_proxy = TRUST_PROXY if trust_proxy is None else trust_proxy
        self.now = now
        self._lock = threading.Lock()
        self._state = {}                      # ip -> {"n": wrong attempts, "until": epoch, "t": last fail, "strikes": count}
        self._mtime_ns = None
        self._load()

    # ── configuration ──
    @property
    def full_auth(self):
        return normalize_auth(self._auth_fn())

    @property
    def password(self):
        v = self.full_auth
        return v.split(":", 1)[1] if ":" in v else ""

    @property
    def enabled(self):
        return bool(self.password)

    # ── persistence (auto-reloads when /unlock updates STATE_FILE from another process) ──
    def _file_mtime_ns(self):
        try:
            return os.stat(self.state_file).st_mtime_ns
        except OSError:
            return None

    def _sync_if_changed(self):
        mt = self._file_mtime_ns()
        if mt != self._mtime_ns:
            self._load()

    def _load(self):
        try:
            st = os.stat(self.state_file)
            with open(self.state_file, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._state = {k: v for k, v in data.items() if isinstance(v, dict)}
            else:
                self._state = {}
            self._mtime_ns = st.st_mtime_ns
        except FileNotFoundError:
            self._state = {}
            self._mtime_ns = None
        except Exception:
            self._state = {}
            self._mtime_ns = self._file_mtime_ns()

    def _save(self):
        try:
            parent = os.path.dirname(self.state_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{self.state_file}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._state, f)
            os.replace(tmp, self.state_file)
            self._mtime_ns = self._file_mtime_ns()
        except Exception:
            pass                               # a read-only disk must never break the login itself

    def _prune(self):
        t = self.now()
        max_keep = max(STRIKE_MEMORY_SECS, max(self.block_schedule))
        for ip in [k for k, v in self._state.items()
                   if v.get("until", 0) <= t and t - v.get("t", 0) > max_keep]:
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

    # ── brute force (recurring escalating blocks: 30m -> 90m -> 180m) ──
    def blocked_for(self, ip):
        """seconds this IP is still blocked (0 = not blocked)."""
        with self._lock:
            self._sync_if_changed()
            v = self._state.get(ip)
            if not v:
                return 0
            left = int(v.get("until", 0) - self.now())
            if left > 0:
                return left
            if v.get("n", 0) >= self.max_fail:
                # Block expired -> fresh set of tries, while KEEPING 'strikes' so the next block escalates
                v["n"] = 0
                v["until"] = 0
                self._save()
            return 0

    def attempts_left(self, ip):
        with self._lock:
            self._sync_if_changed()
            v = self._state.get(ip) or {}
            if v.get("until", 0) > self.now():
                return 0
            n = int(v.get("n", 0))
            if n >= self.max_fail:
                n = 0
            return max(0, self.max_fail - n)

    def record_fail(self, ip):
        """-> (attempts_left, blocked_seconds)"""
        with self._lock:
            self._sync_if_changed()
            self._prune()
            t = self.now()
            v = self._state.setdefault(ip, {"n": 0, "until": 0, "t": 0, "strikes": 0})
            if v.get("until", 0) <= t and v.get("n", 0) >= self.max_fail:
                v["n"] = 0                           # previous block finished; keep 'strikes' for escalation
                v["until"] = 0
            v["n"] = int(v.get("n", 0)) + 1
            v["t"] = t
            blocked_dur = 0
            if v["n"] >= self.max_fail:
                strikes = int(v.get("strikes", 0))
                idx = min(strikes, len(self.block_schedule) - 1)
                blocked_dur = self.block_schedule[idx]
                v["until"] = t + blocked_dur
                v["strikes"] = strikes + 1
            self._save()
            left = max(0, self.max_fail - v["n"])
            return left, blocked_dur

    def record_ok(self, ip):
        with self._lock:
            self._sync_if_changed()
            if ip in self._state and self._state[ip].get("until", 0) <= self.now():
                self._state.pop(ip, None)
                self._save()

    def unblock(self, ip):
        with self._lock:
            self._sync_if_changed()
            existed = ip in self._state
            self._state.pop(ip, None)
            self._save()
            return existed

    def unblock_all(self):
        """Clear all blocked IPs and strike counters; returns list of previously blocked IPs."""
        with self._lock:
            self._sync_if_changed()
            t = self.now()
            blocked = [ip for ip, v in self._state.items() if v.get("until", 0) > t]
            self._state.clear()
            self._save()
            return blocked

    def blocked_list(self):
        with self._lock:
            self._sync_if_changed()
            t = self.now()
            return {ip: int(v["until"] - t) for ip, v in self._state.items() if v.get("until", 0) > t}

    def status_list(self):
        """Detailed blocked status: {ip: {"left": secs, "strikes": n}}."""
        with self._lock:
            self._sync_if_changed()
            t = self.now()
            return {
                ip: {"left": int(v["until"] - t), "strikes": int(v.get("strikes", 1))}
                for ip, v in self._state.items()
                if v.get("until", 0) > t
            }

    # ── password / session cookie ──
    def check_password(self, candidate):
        pw = self.password
        if not pw:
            return False
        return hmac.compare_digest(_digest(candidate), _digest(pw))

    def check_basic(self, header_value):
        """Authorization: Basic ... must equal the normalized UI_BASIC_AUTH ("user:password", default user 'admin')."""
        import base64
        full = self.full_auth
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
