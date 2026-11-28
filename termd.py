"""termd.py - full PTY terminal sessions for the file agent (fsd.py). stdlib only, portable: copy this file
next to fsd.py in any other "SSH terminal" repo and it works the same way.

Not a server by itself. fsd.py exposes it under /fs/term/* on 127.0.0.1 (published ONLY to your tailnet with
`tailscale serve`, same trust model as sshd). The password / brute-force protection lives in the website that
opens the terminal (tgstorage "Machines" page) - never expose fsd.py itself to the public internet.

Model: a session = one real shell on a PTY. Output is kept in a ring buffer; the browser long-polls it
(no WebSocket needed, so it also works through plain HTTP proxies).

  open(rows, cols, who) -> id          start a shell (limited number of sessions, idle ones are reaped)
  poll(id, since, wait) -> dict        bytes written since offset `since` (blocks up to `wait` s)
  write(id, data)                      keystrokes
  resize(id, rows, cols)
  close(id)

Env: TERM_ENABLED (1)  TERM_SHELL (/bin/bash)  TERM_CWD (home)  TERM_IDLE_SECS (1800)  TERM_MAX_SESSIONS (3)
     TERM_BUF_MAX (2000000)
"""
import fcntl
import os
import pty
import secrets
import signal
import struct
import subprocess
import termios
import threading
import time

ENABLED = os.environ.get("TERM_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
SHELL = os.environ.get("TERM_SHELL", "").strip() or ("/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh")
IDLE = int(os.environ.get("TERM_IDLE_SECS", "1800") or 1800)
MAX_SESSIONS = int(os.environ.get("TERM_MAX_SESSIONS", "3") or 3)
BUF_MAX = int(os.environ.get("TERM_BUF_MAX", "2000000") or 2000000)

_sessions = {}
_lock = threading.Lock()
_reaper_started = False

# Anything done in a shell / the file manager should reach the Drive backup soon, not only at the next 5-minute tick:
# start.sh's sync loop starts at once when this trigger file appears (the same file the dashboard's "Backup now" creates).
# Debounced: many changes in a row -> ONE backup, BACKUP_DEBOUNCE seconds after the last change.
_bk_lock = threading.Lock()
_bk_timer = None


def request_backup(delay=None):
    global _bk_timer
    path = os.environ.get("BACKUP_TRIGGER_FILE", "/tmp/backup_now")
    delay = float(os.environ.get("BACKUP_DEBOUNCE", "20") if delay is None else delay)

    def fire():
        global _bk_timer
        with _bk_lock:
            _bk_timer = None
        try:
            open(path, "a").close()
        except OSError:
            pass

    with _bk_lock:
        if _bk_timer is not None:
            _bk_timer.cancel()
        _bk_timer = threading.Timer(delay, fire)
        _bk_timer.daemon = True
        _bk_timer.start()


class TermErr(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


class Session:
    def __init__(self, rows, cols, who):
        self.id = secrets.token_urlsafe(12)
        self.who = who
        self.cond = threading.Condition()
        self.buf = bytearray()
        self.off = 0                       # bytes already dropped from the front of buf
        self.last = time.time()
        self.opened = time.time()
        master, slave = pty.openpty()
        self._winsize(master, rows, cols)
        env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
        cwd = os.environ.get("TERM_CWD") or os.path.expanduser("~")
        if not os.path.isdir(cwd):
            cwd = "/"
        self.proc = subprocess.Popen([SHELL, "-l"] if SHELL.endswith("bash") else [SHELL],
                                     stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                                     preexec_fn=os.setsid, close_fds=True)
        os.close(slave)
        self.fd = master
        threading.Thread(target=self._reader, daemon=True, name=f"term-{self.id[:4]}").start()

    @staticmethod
    def _winsize(fd, rows, cols):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(1, rows), max(1, cols), 0, 0))

    def alive(self):
        return self.fd is not None and self.proc.poll() is None

    def _reader(self):
        fd = self.fd
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            with self.cond:
                self.buf.extend(chunk)
                if len(self.buf) > BUF_MAX:
                    drop = len(self.buf) - BUF_MAX // 2
                    del self.buf[:drop]
                    self.off += drop
                self.cond.notify_all()
        self.close()

    def close(self):
        with self.cond:
            fd, self.fd = self.fd, None
            self.cond.notify_all()
        if fd is None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except Exception:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2)
        except Exception:
            pass
        request_backup()                    # whatever this shell changed is saved to Drive shortly


def _reap_loop():
    while True:
        time.sleep(30)
        now = time.time()
        with _lock:
            items = list(_sessions.items())
        for sid, s in items:
            if not s.alive() or now - s.last > IDLE:
                s.close()
                with _lock:
                    _sessions.pop(sid, None)
                print(f"[termd] session {sid[:4]} closed ({'idle' if s.alive() is False and now - s.last > IDLE else 'ended'})", flush=True)


def _get(sid):
    with _lock:
        s = _sessions.get(sid or "")
    if not s:
        raise TermErr(404, "no such terminal session")
    return s


def open_session(rows=24, cols=80, who="?"):
    global _reaper_started
    if not ENABLED:
        raise TermErr(403, "terminal disabled on this machine (TERM_ENABLED=0)")
    with _lock:
        for sid, s in list(_sessions.items()):
            if not s.alive():
                _sessions.pop(sid, None)
        if len(_sessions) >= MAX_SESSIONS:
            raise TermErr(429, f"too many open terminals (max {MAX_SESSIONS}) - close one first")
        if not _reaper_started:
            _reaper_started = True
            threading.Thread(target=_reap_loop, daemon=True, name="term-reaper").start()
        s = Session(int(rows), int(cols), str(who)[:80])
        _sessions[s.id] = s
    print(f"[termd] shell opened by {s.who} (session {s.id[:4]})", flush=True)
    return s.id


def poll(sid, since=0, wait=20.0):
    s = _get(sid)
    deadline = time.time() + max(0.0, min(float(wait), 25.0))
    with s.cond:
        while time.time() < deadline:
            if s.off + len(s.buf) > since or not s.alive():
                break
            s.cond.wait(timeout=1.0)
        start = max(0, since - s.off)
        data = bytes(s.buf[start:])
        nxt = s.off + len(s.buf)
    s.last = time.time()
    return {"data": data, "next": nxt, "alive": s.alive()}


def write(sid, data):
    s = _get(sid)
    if not s.alive():
        raise TermErr(409, "session ended")
    if len(data) > 1 << 20:
        raise TermErr(413, "too much input at once")
    try:
        os.write(s.fd, data)
    except OSError:
        raise TermErr(409, "session ended")
    s.last = time.time()


def resize(sid, rows, cols):
    s = _get(sid)
    if not s.alive():
        raise TermErr(409, "session ended")
    s._winsize(s.fd, int(rows), int(cols))


def close(sid):
    with _lock:
        s = _sessions.pop(sid or "", None)
    if s:
        s.close()


def count():
    with _lock:
        return sum(1 for s in _sessions.values() if s.alive())
