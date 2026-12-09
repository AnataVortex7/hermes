#!/usr/bin/env python3
"""WhatsApp allow list helper + Telegram ``/waallow`` command (no restart needed).

Why this exists
---------------
PicoClaw's native WhatsApp channel compares the sender's FULL WhatsApp id (``919876543210@s.whatsapp.net`` or, on newer
accounts, ``123456789012345@lid``) with ``allow_from`` by exact string match. A bare number such as ``919876543210``
never matches, so every WhatsApp message was silently dropped while Telegram -> WhatsApp sending (which does not use the
allow list) kept working.

* ``expand_allow_list()`` (used by ``setup_picoclaw.py`` on every boot) turns plain numbers into the full ids, so
  ``WHATSAPP_ALLOW_FROM=919876543210`` (or ``+91 98765 43210``, or a 10 digit Indian number) just works. If the linked
  WhatsApp session knows the matching ``@lid`` id it is added too.
* Numbers added with the Telegram command are stored in ``<workspace>/whatsapp_allow.json`` (inside the backed-up
  workspace, so they survive restarts and are merged with the env var on every boot).

Telegram commands (answered by llm_proxy.py, no LLM call, 0 tokens)::

    /waallow                      show the current list
    /waallow add 919876543210     add one or more numbers / ids (comma or space separated)
    /waallow remove 919876543210  remove (also works for numbers that come from the env var)

After a change the file is saved, ``~/.picoclaw/config.json`` is patched and the gateway ``/reload`` is called, which
restarts only the WhatsApp channel (the saved session is reused, no new QR). ``WA_ALLOW_COMMAND=0`` turns the command off.
"""
import json
import os
import re
import sqlite3
import sys
import tempfile

HOME = os.path.expanduser("~")
COMMAND_RE = re.compile(r"^/waallow(?:@\w+)?(?:\s+(.*))?$", re.I | re.S)
USER_SERVER = "s.whatsapp.net"
CHANNEL_KEY = "whatsapp_native"


# --------------------------------------------------------------------------- paths
def picoclaw_home():
    return os.environ.get("PICOCLAW_HOME", os.path.join(HOME, ".picoclaw"))


def workspace():
    return os.environ.get("PICOCLAW_WORKSPACE", os.path.join(picoclaw_home(), "workspace"))


def store_file():
    return os.environ.get("WHATSAPP_ALLOW_FILE", "").strip() or os.path.join(workspace(), "whatsapp_allow.json")


def session_db():
    base = os.environ.get("WHATSAPP_SESSION_PATH", "").strip() or os.path.join(workspace(), "whatsapp")
    return os.path.join(base, "store.db")


# --------------------------------------------------------------------------- normalising
def normalize_entry(raw):
    """'+91 98765-43210' -> '919876543210@s.whatsapp.net'; ids with '@' and '*' are kept; junk -> None."""
    s = (raw or "").strip().strip(",;")
    if not s:
        return None
    if s == "*":
        return s
    if "@" in s:
        user, _, server = s.partition("@")
        user = user.strip()
        server = server.strip().lower()
        if not user or not server:
            return None
        if user.startswith("+") or re.fullmatch(r"[\d\s\-()+]+", user):
            user = re.sub(r"\D", "", user)
        return f"{user}@{server}" if user else None
    digits = re.sub(r"\D", "", s)
    if len(digits) < 7 or len(digits) > 15:
        return None
    country = re.sub(r"\D", "", os.environ.get("WHATSAPP_DEFAULT_COUNTRY", "91"))
    if country and len(digits) == 10:
        digits = country + digits                       # 9876543210 -> 919876543210
    return f"{digits}@{USER_SERVER}"


def split_entries(text):
    """'9811111111, +91 98222 22222' -> two entries. Commas/semicolons/newlines separate numbers; inside one chunk,
    space separated tokens are separate numbers only if each looks like a full number (else they are one spaced number)."""
    out = []
    for chunk in re.split(r"[,;\n]+", text or ""):
        tokens = chunk.split()
        if not tokens:
            continue
        if len(tokens) > 1 and all(len(re.sub(r"\D", "", t)) >= 7 or "@" in t for t in tokens):
            out.extend(tokens)
        else:
            out.append(" ".join(tokens))
    return out


def lids_for(jids):
    """Best effort: '@lid' ids that the linked session already knows for these phone numbers (whatsmeow_lid_map)."""
    db = session_db()
    out = []
    if not os.path.isfile(db):
        return out
    try:
        con = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=3)
        try:
            for jid in jids:
                user, _, server = jid.partition("@")
                if server != USER_SERVER:
                    continue
                for (lid,) in con.execute("SELECT lid FROM whatsmeow_lid_map WHERE pn = ?", (user,)):
                    lid = str(lid or "").split("@")[0].split(":")[0]
                    if lid:
                        out.append(f"{lid}@lid")
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return out


# --------------------------------------------------------------------------- persistent state
def load_state():
    try:
        with open(store_file(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        extra = [e for e in (normalize_entry(x) for x in data.get("extra", [])) if e]
        removed = [e for e in (normalize_entry(x) for x in data.get("removed", [])) if e]
        return {"extra": extra, "removed": removed}
    except (OSError, ValueError, AttributeError):
        return {"extra": [], "removed": []}


def save_state(state):
    path = store_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".waallow.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, path)


def _dedupe(items):
    seen, out = set(), []
    for x in items:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def effective_allow_list(env_value=None, with_lids=True):
    """env var + saved extras - removed, all as full ids (phone numbers also get their known @lid)."""
    if env_value is None:
        env_value = os.environ.get("WHATSAPP_ALLOW_FROM", "")
    state = load_state()
    base = [normalize_entry(x) for x in split_entries(env_value)] + state["extra"]
    base = [x for x in _dedupe(base) if x not in set(state["removed"])]
    if with_lids:
        base = _dedupe(base + lids_for(base))
        removed_lids = set(state["removed"])
        base = [x for x in base if x not in removed_lids]
    return base


def expand_allow_list(env_value):
    """Used by setup_picoclaw.py. Same as effective_allow_list but never raises."""
    try:
        return effective_allow_list(env_value)
    except Exception as exc:  # noqa: BLE001 - boot must never break because of this helper
        print(f"WARNING: wa_allow: {exc!r}", file=sys.stderr)
        return _dedupe([e for e in (normalize_entry(x) for x in split_entries(env_value)) if e])


# --------------------------------------------------------------------------- live apply (config.json + /reload)
def _find_channel(node):
    if isinstance(node, dict):
        ch = node.get(CHANNEL_KEY)
        if isinstance(ch, dict) and "allow_from" in ch:
            return ch
        for v in node.values():
            found = _find_channel(v)
            if found is not None:
                return found
    elif isinstance(node, list):
        for v in node:
            found = _find_channel(v)
            if found is not None:
                return found
    return None


def patch_config(allow):
    """Write the new allow_from into config.json. Returns (ok, message)."""
    path = os.path.join(picoclaw_home(), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError) as exc:
        return False, f"config.json वाचता आला नाही ({exc!r})"
    ch = _find_channel(cfg)
    if ch is None:
        return False, "config.json मध्ये WhatsApp channel नाही (WHATSAPP_ENABLED=1 आहे का?)"
    ch["allow_from"] = allow
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".config.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    try:
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    except OSError:
        pass
    os.replace(tmp, path)
    return True, "ok"


def apply_live(allow):
    """Patch config.json and ask the gateway to reload (restarts only the changed WhatsApp channel)."""
    ok, msg = patch_config(allow)
    if not ok:
        return False, msg
    try:
        import wa_qr
    except ImportError:
        return False, "wa_qr module नाही"
    ok, msg = wa_qr.gateway_reload(force_relogin=False)
    return ok, ("gateway reload " + msg)


# --------------------------------------------------------------------------- command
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


def is_command(payload):
    if os.environ.get("WA_ALLOW_COMMAND", "1").strip() == "0":
        return False
    text = last_user_text(payload)
    return bool(text and COMMAND_RE.match(text.strip()))


def render(allow):
    if not allow:
        return "(रिकामी)"
    return "\n".join("• " + a for a in allow)


def _strip_server(entry):
    return entry.split("@")[0]


def run_command(text, live=True):
    """Execute '/waallow ...' and return the Telegram reply text."""
    m = COMMAND_RE.match((text or "").strip())
    rest = (m.group(1) or "").strip() if m else ""
    words = rest.split(None, 1)
    action = words[0].lower() if words else "list"
    args = words[1] if len(words) > 1 else ""
    usage = ("वापर:\n/waallow – यादी\n/waallow add 919876543210 [दुसरा नंबर …]\n/waallow remove 919876543210\n"
             "(नंबर country code सह; 10 अंकी भारतीय नंबरला 91 आपोआप लागतो. @lid id पण चालतो.)")
    if os.environ.get("WHATSAPP_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
        return "❌ WhatsApp बंद आहे (WHATSAPP_ENABLED=1 नाही)."
    if action in ("list", "show", "ls"):
        return "📋 WhatsApp allow list:\n" + render(effective_allow_list(with_lids=True))
    if action not in ("add", "remove", "rm", "del", "delete"):
        return usage
    entries = [normalize_entry(x) for x in split_entries(args)]
    bad = [x for x, e in zip(split_entries(args), entries) if not e]
    entries = _dedupe([e for e in entries if e])
    if not entries:
        return "❌ वैध नंबर नाही.\n" + usage
    state = load_state()
    if action == "add":
        state["extra"] = _dedupe(state["extra"] + entries)
        state["removed"] = [x for x in state["removed"] if x not in set(entries)]
    else:
        # removing a phone number also removes the @lid ids we know for it
        targets = _dedupe(entries + lids_for(entries))
        state["extra"] = [x for x in state["extra"] if x not in set(targets)]
        state["removed"] = _dedupe(state["removed"] + targets)
    save_state(state)
    allow = effective_allow_list(with_lids=True)
    if not allow:
        return ("⚠️ यादी रिकामी झाली. रिकामी यादी = सगळ्यांना परवानगी, म्हणून मी ती लागू केली नाही. "
                "काहीतरी एक नंबर ठेवा (/waallow add ...).")
    lines = [("✅ जोडले:" if action == "add" else "✅ काढले:") + " " + ", ".join(_strip_server(e) for e in entries)]
    if bad:
        lines.append("⚠️ ignore केले (चुकीचे): " + ", ".join(bad))
    if live:
        ok, msg = apply_live(allow)
        lines.append("🔄 लगेच लागू केले (restart नको) – " + msg if ok else
                     f"⚠️ लगेच लागू करता आले नाही ({msg}). फाईल सेव्ह आहे, पुढच्या restart ला लागू होईल.")
    lines.append("📋 आता यादी:\n" + render(allow))
    return "\n".join(lines)


if __name__ == "__main__":
    print(run_command("/waallow " + " ".join(sys.argv[1:])))
