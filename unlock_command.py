"""Telegram ``/unlock`` command: immediately remove webguard IP blocks & reset strike escalation.

Works just like /log, /waqr, and /waallow: llm_proxy.py intercepts owner-only ``/unlock`` messages
before calling the LLM, updates the shared GUARD_FILE (/tmp/webguard.json), and keep_alive.py's
webguard.Guard automatically reloads it on the very next request (zero restart needed).

Usage in Telegram bot:
    /unlock              unlock ALL blocked IPs and reset escalation counters
    /unlock <ip>         unlock a specific IP address
    /unlock status       show currently blocked IPs (if any)
"""
import os
import re
import sys

import webguard

COMMAND_RE = re.compile(r"^/unlock(?:@\w+)?(?:\s+(.*))?$", re.I | re.S)


def last_user_text(payload):
    """Extract the last user message text from an OpenAI-style chat payload."""
    if not isinstance(payload, dict):
        return None
    msgs = payload.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return None
    last = msgs[-1]
    if not isinstance(last, dict) or last.get("role") != "user":
        return None
    c = last.get("content")
    if isinstance(c, str):
        return c.strip()
    if isinstance(c, list):
        parts = [p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text"]
        return "\n".join(parts).strip()
    return None


def is_command(payload):
    if os.environ.get("UNLOCK_COMMAND", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    txt = last_user_text(payload)
    return bool(txt and COMMAND_RE.match(txt))


def _guard(state_file=None):
    sf = state_file if state_file is not None else os.environ.get("GUARD_FILE", webguard.STATE_FILE)
    return webguard.Guard(state_file=sf)


def run_command(text, state_file=None):
    """Execute '/unlock ...' and return the Telegram reply text."""
    m = COMMAND_RE.match((text or "").strip())
    if not m:
        return "वापर: /unlock (सर्व blocked IPs unlock करा) किंवा /unlock <ip> किंवा /unlock status"
    arg = (m.group(1) or "").strip()
    g = _guard(state_file=state_file)

    if arg.lower() in ("status", "list"):
        st = g.status_list()
        if not st:
            return "✅ सध्या कोणताही IP blocked नाही."
        lines = ["🔒 सध्या Blocked असलेले IPs:"]
        for ip, info in sorted(st.items()):
            lines.append(f"• {ip} — {webguard.human_duration(info['left'])} बाकी (strike #{info['strikes']})")
        lines.append("\nसर्व unlock करण्यासाठी /unlock पाठवा.")
        return "\n".join(lines)

    if not arg or arg.lower() == "all":
        blocked = g.unblock_all()
        if blocked:
            return f"🔓 Unlocked! {len(blocked)} blocked IP(s) मोकळे केले: {', '.join(blocked)} (escalation reset)."
        return "🔓 Unlocked! सध्या कोणताही IP blocked नव्हता (सर्व counters reset केले आहेत)."

    # Specific IP unlock
    existed = g.unblock(arg)
    if existed:
        return f"🔓 IP {arg} unlock केला आहे (strike counter reset)."
    return f"ℹ️ IP {arg} block list मध्ये नव्हता."


if __name__ == "__main__":
    print(run_command("/unlock " + " ".join(sys.argv[1:])))
