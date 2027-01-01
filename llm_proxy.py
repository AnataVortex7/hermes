#!/usr/bin/env python3
"""hermes LLM guard proxy (127.0.0.1 -> your custom OpenAI-compatible API).

Sits between PicoClaw and the custom API (which round-robins gemini-* models and
falls back to *-lite models at the end). What it does:

1. Always talks SSE to upstream (avoids Koyeb/Cloudflare 504 on long replies) and,
   when PicoClaw asked for a normal JSON reply, folds the SSE back into one
   chat.completion.                                         (same as the old proxy)
2. Retries transient upstream failures (408/429/5xx, connection errors) with backoff.
   Each retry is a fresh call, so your round-robin can pick another model.
3. Validates every agent reply BEFORE PicoClaw sees it and silently retries bad ones,
   which is what weak/lite models get wrong most often:
     - empty reply (no text, no tool call)
     - tool call with broken JSON arguments (repaired if possible, else retried)
     - tool call cut off by max_tokens
     - "announcement" replies ("Now I will run X:") that never call the tool
4. Fixes Gemini-style streamed tool calls that all arrive with index 0
   (old code glued them into one broken call like  exec+exec  /  {..}{..}).
5. Appends a short reminder to the LAST message of every agent request (not stored in
   the session history). Stronger wording when the previous answer came from a *lite* model.

Guard is applied only to requests that carry `tools` (agent turns); summarisation and
other plain calls pass through untouched.

Env: see README ("Agent quality guard"). LLM_GUARD=0 turns steps 3 and 5 off.
"""
import http.client
import json
import os
import random
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:                                      # Telegram /waqr command (WhatsApp QR as photo), see wa_qr.py
    import wa_qr
except Exception:  # noqa: BLE001
    wa_qr = None
try:                                      # Telegram /waallow command (WhatsApp allow list, no restart), see wa_allow.py
    import wa_allow
except Exception:  # noqa: BLE001
    wa_allow = None
try:                                      # Telegram /log command (logs zip), see log_command.py
    import log_command
except Exception:  # noqa: BLE001 - the proxy must start even if this optional file is missing
    log_command = None
try:                                      # Telegram /unlock command (clear webguard IP blocks), see unlock_command.py
    import unlock_command
except Exception:  # noqa: BLE001
    unlock_command = None


def _env_int(name, default):
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except ValueError:
        return default


def _env_float(name, default):
    try:
        return float((os.environ.get(name) or "").strip() or default)
    except ValueError:
        return default


UPSTREAM_BASE = os.environ.get("PICOCLAW_UPSTREAM_API_BASE", "https://api.openai.com/v1").rstrip("/")
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = _env_int("LOCAL_LLM_PROXY_PORT", 18799)
TIMEOUT = _env_int("LLM_REQUEST_TIMEOUT", 600)

GUARD = (os.environ.get("LLM_GUARD", "1").strip() != "0")
REMINDER = (os.environ.get("LLM_REMINDER", "1").strip() != "0")
# Each upstream ATTEMPT may take up to TIMEOUT (default 10 min). One PicoClaw request may use several attempts
# (retries after 429/5xx/timeouts, or a re-ask after an empty reply) as long as they fit in TOTAL_BUDGET;
# setup_picoclaw.py gives PicoClaw a request_timeout slightly above it, so PicoClaw never gives up first.
TOTAL_BUDGET = _env_int("LLM_TOTAL_BUDGET", 2 * TIMEOUT - 60)
# Transient upstream errors (429/5xx/conn): keep retrying with backoff (max 30 s) until the budget is used up.
# A job of 30+ minutes must not die because of a short burst of 429s or a restarting backend.
HTTP_RETRIES = _env_int("LLM_HTTP_RETRIES", 60)
# 500/502 are often deterministic (bad request, backend bug): fail after a few tries so the owner hears about it early,
# instead of waiting the whole budget. 429/503/connection errors are usually temporary and keep retrying.
SERVER_ERR_RETRIES = _env_int("LLM_SERVER_ERROR_RETRIES", 8)
# Default 10 minutes (600 s) for first byte and stream idle so slow requests are not cut at 90-100 s.
# TIMEOUT_RETRIES defaults to 0 so a slow/timed-out request does not automatically trigger a duplicate new request.
FIRST_BYTE_TIMEOUT = _env_float("LLM_FIRST_BYTE_TIMEOUT", TIMEOUT)    # default 600s (10 min)
STREAM_IDLE_TIMEOUT = _env_float("LLM_STREAM_IDLE_TIMEOUT", TIMEOUT)  # default 600s (10 min)
TIMEOUT_RETRIES = _env_int("LLM_TIMEOUT_RETRIES", 1)    # 408/504/524 or no answer at all: one more attempt (0 = never) if the budget allows
BAD_REPLY_RETRIES = _env_int("LLM_GUARD_MAX_RETRIES", 2)  # bad/empty/stalled replies
BACKOFF = _env_float("LLM_RETRY_BACKOFF", 2.0)
LITE_RE = re.compile(os.environ.get("LLM_LITE_PATTERN", "lite") or "lite", re.I)
KEEPALIVE_SECS = _env_float("LLM_SSE_KEEPALIVE", 8.0)   # comment pings while a streamed reply is validated
GUARD_STREAM = (os.environ.get("LLM_GUARD_STREAM", "1").strip() != "0")   # validate agent turns even if PicoClaw asked for SSE
try:
    AGENT_TEMPERATURE = float((os.environ.get("LLM_AGENT_TEMPERATURE", "0.3") or "").strip())  # "" = leave as is
except ValueError:
    AGENT_TEMPERATURE = None
WORKSPACE = os.environ.get("HERMES_WORKSPACE", "~/.picoclaw/workspace")
SLOW_STATUS = {408, 504, 524}                 # backend already waited a long time
RETRY_STATUS = {425, 429, 500, 502, 503}

_state_lock = threading.Lock()
_state = {"last_model": "", "last_was_bad": False}     # fallback (no chat id in the prompt)
_chat_state = {}                                         # per chat: {"last_model": ..., "last_was_bad": ...}


LOGFILE = os.environ.get("LLM_PROXY_LOGFILE", "/tmp/stream_proxy.log")
ACCESS_LOG = os.environ.get("LLM_PROXY_ACCESS_LOG", "0") == "1"


def log(msg):
    """stderr = container/Koyeb log (shows which model answered); also kept in LOGFILE."""
    line = f"[guard] {msg}\n"
    sys.stderr.write(line)
    sys.stderr.flush()
    if LOGFILE:
        try:
            with open(LOGFILE, "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%H:%M:%S ") + line)
        except OSError:
            pass


# --------------------------------------------------------------------------- URL
def build_upstream_url(req_path: str) -> str:
    parsed_base = urllib.parse.urlparse(UPSTREAM_BASE)
    base_path = parsed_base.path.rstrip("/")
    if base_path.endswith("/v1") and req_path.startswith("/v1/"):
        req_path = req_path[3:]
    elif base_path.endswith("/v1") and req_path == "/v1":
        req_path = ""
    return f"{UPSTREAM_BASE}{req_path}"


# --------------------------------------------------------------------------- SSE -> JSON
def sse_to_chat_completion(raw_lines):
    content_parts = []
    reasoning_parts = []
    tool_calls = []          # list of entries, in arrival order
    by_index = {}            # upstream index -> position in tool_calls
    model = ""
    comp_id = "chatcmpl-proxy"
    finish_reason = "stop"
    seen_finish = False
    seen_done = False
    usage = None

    def new_entry(tc, idx):
        entry = {
            "id": tc.get("id") or f"call_{len(tool_calls)}",
            "type": tc.get("type") or "function",
            "function": {"name": "", "arguments": ""},
            "_real_id": bool(tc.get("id")),
        }
        tool_calls.append(entry)
        by_index[idx] = len(tool_calls) - 1
        return entry

    def args_complete(entry):
        a = entry["function"]["arguments"].strip()
        if not a:
            return False
        try:
            json.loads(a)
            return True
        except ValueError:
            return False

    for raw in raw_lines:
        line = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, bytes) else raw.strip()
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            seen_done = True
            continue
        if not data_str:
            continue
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue

        if chunk.get("id"):
            comp_id = chunk["id"]
        if chunk.get("model"):
            model = chunk["model"]
        if chunk.get("usage"):
            usage = chunk["usage"]

        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
                seen_finish = True
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content_parts.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning_parts.append(delta["reasoning_content"])
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                fn = tc.get("function") or {}
                pos = by_index.get(idx)
                entry = tool_calls[pos] if pos is not None else None
                # Gemini-compatible gateways often stream EVERY parallel tool call with
                # index 0. A different id, or a second function name once the first call's
                # arguments are already complete JSON, means "this is a new call".
                if entry is not None:
                    new_id = tc.get("id")
                    if new_id and entry["_real_id"] and new_id != entry["id"]:
                        entry = None
                    elif fn.get("name") and entry["function"]["name"] and args_complete(entry):
                        entry = None
                if entry is None:
                    entry = new_entry(tc, idx)
                if tc.get("id"):
                    entry["id"] = tc["id"]
                    entry["_real_id"] = True
                if fn.get("name"):
                    entry["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    entry["function"]["arguments"] += fn["arguments"]

    if not seen_finish and not seen_done and (content_parts or tool_calls):
        finish_reason = "incomplete_stream"      # connection died mid-reply: do NOT pass it on as a finished answer
    message = {"role": "assistant", "content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        for e in tool_calls:
            e.pop("_real_id", None)
        message["tool_calls"] = tool_calls
        if finish_reason == "stop":
            finish_reason = "tool_calls"

    result = {
        "id": comp_id,
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if usage:
        result["usage"] = usage
    return result


# --------------------------------------------------------------------------- validation
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


def repair_tool_arguments(msg):
    """Make every tool call's `arguments` valid JSON. Returns None if ok, else a reason."""
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        if not (fn.get("name") or "").strip():
            return "tool_call_without_name"
        args = fn.get("arguments")
        if args is None or (isinstance(args, str) and not args.strip()):
            fn["arguments"] = "{}"
            continue
        if not isinstance(args, str):
            fn["arguments"] = json.dumps(args)
            continue
        try:
            obj = json.loads(args)
            if isinstance(obj, dict):
                continue
        except ValueError:
            pass
        cleaned = _FENCE_RE.sub("", args.strip())
        lo, hi = cleaned.find("{"), cleaned.rfind("}")
        if lo != -1 and hi > lo:
            try:
                obj = json.loads(cleaned[lo:hi + 1])
                if isinstance(obj, dict):
                    fn["arguments"] = json.dumps(obj, ensure_ascii=False)
                    continue
            except ValueError:
                pass
        return "bad_tool_json"
    return None


# forward-looking "I will do X" phrases (English / Hindi / Marathi, Devanagari + Roman)
_INTENT_RE = re.compile(
    r"(\blet me(?! know)\b|\bi(?:'|’)ll\b|\bi will\b|\bi am going to\b|\bi(?:'|’)m going to\b|"
    r"\bnow i\b|\bnext,? i\b|\bgoing to (?:run|check|create|write|install|fix|test)\b|"
    r"आता मी|मी आता|पुढे मी|आता मैं|अब मैं|करता हूँ|करता हूं|करतो|बघतो|पाहतो|"
    r"\b(?:ata|aata) mi\b|\bmi (?:ata|aata)\b|\bpudhe mi\b|\bbaghto\b|\bpahto\b|\bkarto\b)",
    re.I,
)
_DONE_RE = re.compile(r"(✅|\bdone\b|\bcompleted\b|\bfinished\b|पूर्ण झाले|झालं|झाले|\bzala\b|\bkela\b)", re.I)


def looks_stalled(content, last_role):
    text = (content or "").strip()
    if not text:
        return False
    limit = 600 if last_role == "tool" else 300
    if len(text) > limit or _DONE_RE.search(text):
        return False
    last_line = [ln for ln in text.splitlines() if ln.strip()][-1].strip()
    if len(last_line) > 220:
        return False
    return bool(_INTENT_RE.search(last_line)) or last_line.endswith((":", "…", "..."))


_SENT_RE = re.compile(r"already been delivered to the user|sent to user", re.I)


def _last_tool_text(msgs):
    last = msgs[-1] if msgs and isinstance(msgs[-1], dict) else {}
    c = last.get("content")
    if isinstance(c, list):
        c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
    return c if isinstance(c, str) else ""


def _after_send_file(msgs):
    return bool(_SENT_RE.search(_last_tool_text(msgs)))


def _is_bare_confirmation(content):
    """True for 'Requested output delivered via tool attachment.'-style replies: tiny, no explanation."""
    return len(content.strip()) < 160


# PicoClaw's send_file result says "provide only a brief confirmation". Models obey it and the user
# gets a file with NO explanation. Replace that sentence (outgoing request only, history untouched).
_BRIEF_RE = re.compile(r"If you reply, provide only a brief confirmation\.?", re.I)
_EXPLAIN_INSTRUCTION = (
    "Do not send the file again. Now write the explanation for the user, in the user's own language and "
    "script: what it is and why it was needed (the cause or goal), what you did or changed as short points, "
    "how you checked it and the real result, what is still untested or open, and how to use it. "
    "Never reply with only a confirmation."
)


def rewrite_send_file_result(payload):
    msgs = payload.get("messages")
    if not isinstance(msgs, list) or not msgs or not isinstance(msgs[-1], dict):
        return False
    last = msgs[-1]
    if last.get("role") != "tool":
        return False
    c = last.get("content")
    if isinstance(c, str) and _BRIEF_RE.search(c):
        last["content"] = _BRIEF_RE.sub(_EXPLAIN_INSTRUCTION, c)
        return True
    return False


# PicoClaw ends the turn right after `send_file` (no further LLM call; it stores a canned "delivered" reply),
# so the model's final text is never produced or shown. The explanation must therefore be sent with the
# `message` tool in the SAME response, before `send_file`.
_TURN_ENDING_TOOLS = {"send_file"}
_WORK_TOOLS = {"write_file", "edit_file", "append_file", "exec", "spawn", "subagent", "install_skill", "cron"}
_SLOW_TOOLS = {"exec", "spawn", "subagent", "web_fetch", "web_search", "cron", "install_skill", "find_skills"}
QUICK_TOOL_IDLE = _env_float("TYPING_QUICK_TOOL_IDLE", 150.0)
_MIN_EXPLANATION_CHARS = _env_int("MIN_EXPLANATION_CHARS", 120)


def _longest_text(args):
    best = 0
    if isinstance(args, dict):
        for v in args.values():
            if isinstance(v, str):
                best = max(best, len(v.strip()))
    return best


def _tool_args(tc):
    try:
        a = json.loads((tc.get("function") or {}).get("arguments") or "{}")
        return a if isinstance(a, dict) else {}
    except (ValueError, TypeError):
        return {}


def send_file_unexplained(payload, tool_calls):
    """True if this response sends a file but no explanatory `message` was sent first (this response or earlier this turn)."""
    names = {((t.get("function") or {}).get("name") or "") for t in (payload.get("tools") or []) if isinstance(t, dict)}
    if "message" not in names:
        return False
    calls = tool_calls or []
    if not any(((c.get("function") or {}).get("name") in _TURN_ENDING_TOOLS) for c in calls):
        return False
    explained = False
    did_work = False
    for m in reversed(payload.get("messages") or []):          # earlier in this same turn
        if not isinstance(m, dict):
            continue
        if m.get("role") == "user" and not str(m.get("content") or "").lstrip().startswith("[hermes-guard]"):
            break
        for c in m.get("tool_calls") or []:
            cname = (c.get("function") or {}).get("name")
            if cname == "message" and _longest_text(_tool_args(c)) >= _MIN_EXPLANATION_CHARS:
                explained = True
            elif cname in _WORK_TOOLS:
                did_work = True
    if not did_work:                                             # plain "send me that file": no report needed
        return False
    for c in calls:                                              # earlier in this response
        name = (c.get("function") or {}).get("name")
        if name == "message" and _longest_text(_tool_args(c)) >= _MIN_EXPLANATION_CHARS:
            explained = True
        elif name in _TURN_ENDING_TOOLS and not explained:
            return True
    return False


# --------------------------------------------------------------------------- progress message BEFORE a step is ticked
# Owner rule (MEMORY.md: "Step-by-Step Progress Reporting" + "Delivery-First Completion"). A model that only REMEMBERS the
# rule sometimes skips it, so it is enforced here, in code, on every agent response:
#   * a requirement may be ticked ([ ] -> [x]) in tasks/current*.md only after a `message` to the user that was sent AFTER
#     the previous tick of this turn (or earlier in the same response, before the tick call);
#   * `Status: DONE` only when no [ ] is left AND a full report (>= MIN_EXPLANATION_CHARS) was sent with `message` first.
# A violating response is re-asked (BAD_REPLY_RETRIES). If the model still does not comply, the proxy inserts the `message`
# call itself (built from the ticked lines / the task file), so the rule can never be skipped.
# Cron / heartbeat runs are exempt (one message per step would spam the owner). LLM_PROGRESS_GUARD=0 switches it off.
PROGRESS_GUARD = (os.environ.get("LLM_PROGRESS_GUARD", "1").strip() != "0")
PROGRESS_MIN_CHARS = _env_int("LLM_PROGRESS_MIN_CHARS", 40)
PROGRESS_REASONS = ("tick_without_progress", "done_without_report", "done_with_open_items")
_TASK_FILE_RE = re.compile(r"tasks/current[^\s\"'`;|&]*\.md")
_TICK_RE = re.compile(r"\[[xX]\]")
_OPEN_RE = re.compile(r"\[ \]")
_FINISHED_RE = re.compile(r"status\s*:?\s*\**\s*(done|complete[d]?)\b", re.I)
_FILE_TOOLS = ("write_file", "edit_file", "append_file")
_WRITES_RE = re.compile(r"sed\s+-[a-z]*i|>>?|\btee\b|\.write\(|write_text|open\(", re.I)
_MSG_FAILED_RE = re.compile(r"\s*(error|failed|failure)", re.I)


def _task_disk_text(path):
    p = os.path.expanduser(str(path))
    if not os.path.isabs(p):
        p = os.path.join(os.path.expanduser(WORKSPACE), p)
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _line_set(text):
    return {ln.strip() for ln in (text or "").splitlines() if ln.strip()}


def _item_text(line):
    return re.sub(r"^\s*[-*]\s*\[[ xX]\]\s*", "", line).strip()


def task_file_change(tc, use_disk=True, open_state=None):
    """For a tool call that edits a tasks/current*.md file: {'path', 'ticked': [lines], 'n_ticks', 'finished', 'open_after'}
    (finished = sets Status: DONE; open_after = unchecked lines left, None if unknown). Other calls / no tick and no DONE -> None.
    use_disk=False (history calls, already applied): compare nothing against the file on disk."""
    fn = tc.get("function") or {}
    name, args = fn.get("name") or "", _tool_args(tc)
    open_state = open_state if open_state is not None else {}
    if name in _FILE_TOOLS:
        path = str(args.get("path") or "")
        if not _TASK_FILE_RE.search(path):
            return None
        disk = _task_disk_text(path) if use_disk else ""
        if name == "write_file":
            new, old = str(args.get("content") or ""), disk
        elif name == "edit_file":
            new, old = str(args.get("new_text") or ""), str(args.get("old_text") or "")
        else:
            new, old = str(args.get("content") or ""), ""
        n_ticks = len(_TICK_RE.findall(new)) - len(_TICK_RE.findall(old))
        ticked = [ln.strip() for ln in new.splitlines() if _TICK_RE.search(ln) and ln.strip() not in _line_set(old)]
        head_new, head_old = "\n".join(new.splitlines()[:12]), "\n".join(old.splitlines()[:12])
        if name == "edit_file":
            finished = bool(_FINISHED_RE.search(new)) and not _FINISHED_RE.search(old)
        else:
            finished = bool(_FINISHED_RE.search(head_new)) and not _FINISHED_RE.search(head_old)
        if name == "write_file":
            open_after = len(_OPEN_RE.findall(new))
        else:
            cur = open_state.get(path)
            if cur is None:
                cur = len(_OPEN_RE.findall(disk)) if use_disk else None
            open_after = None if cur is None else max(0, cur - len(_OPEN_RE.findall(old)) + len(_OPEN_RE.findall(new)))
        open_state[path] = open_after
    elif name == "exec":
        cmd = str(args.get("command") or "")
        path = _TASK_FILE_RE.search(cmd)
        if not path or not _WRITES_RE.search(cmd):
            return None
        path = path.group(0)
        n_ticks = len(_TICK_RE.findall(cmd))
        ticked = []
        finished = bool(_FINISHED_RE.search(cmd))
        open_after = None
        open_state.pop(path, None)
    else:
        return None
    if finished:
        return {"path": path, "ticked": ticked, "n_ticks": max(n_ticks, 0), "finished": True, "open_after": open_after}
    if n_ticks > 0:
        return {"path": path, "ticked": ticked, "n_ticks": n_ticks, "finished": False, "open_after": open_after}
    return None


def progress_violation(payload, tool_calls):
    """-> (reason, index_of_offending_call, change) if this response ticks a step / sets DONE without the required `message`
    to the user first, else None."""
    if not PROGRESS_GUARD or not tool_calls:
        return None
    names = {((t.get("function") or {}).get("name") or "") for t in (payload.get("tools") or []) if isinstance(t, dict)}
    if "message" not in names:
        return None
    info = session_info(payload)
    if info and background_job_key(info[2]):
        return None
    msgs = payload.get("messages") or []
    results = {m.get("tool_call_id"): str(m.get("content") or "") for m in msgs
               if isinstance(m, dict) and m.get("role") == "tool"}
    sent = 0                                         # longest successful `message` since the previous tick of this turn
    for m in reversed(msgs):
        if not isinstance(m, dict):
            continue
        if m.get("role") == "user" and not str(m.get("content") or "").lstrip().startswith("[hermes-guard]"):
            break
        stop = False
        for c in reversed(m.get("tool_calls") or []):
            if ((c.get("function") or {}).get("name")) == "message":
                if not _MSG_FAILED_RE.match(results.get(c.get("id"), "")):
                    sent = max(sent, _longest_text(_tool_args(c)))
            elif task_file_change(c, use_disk=False):
                stop = True
                break
        if stop:
            break
    open_state = {}
    for i, c in enumerate(tool_calls):
        if ((c.get("function") or {}).get("name")) == "message":
            sent = max(sent, _longest_text(_tool_args(c)))
            continue
        ch = task_file_change(c, open_state=open_state)
        if not ch:
            continue
        if ch["finished"]:
            if ch["open_after"]:
                return "done_with_open_items", i, ch
            if sent < _MIN_EXPLANATION_CHARS:
                return "done_without_report", i, ch
        elif sent < PROGRESS_MIN_CHARS:
            return "tick_without_progress", i, ch
        sent = 0                                     # the next tick in this response needs its own message
    return None


def _next_open_items(path, skip_texts, limit=2):
    out = []
    for ln in _task_disk_text(path).splitlines():
        if _OPEN_RE.search(ln) and re.match(r"\s*[-*]\s*\[ \]", ln) and _item_text(ln) not in skip_texts:
            out.append(_item_text(ln)[:200])
    return out[:limit]


def progress_message_text(reason, ch):
    """Formal progress / final text the proxy sends itself when the model did not (format = MEMORY.md section 3)."""
    done_items = [_item_text(x)[:300] for x in ch.get("ticked") or []][:4]
    if reason == "tick_without_progress":
        nxt = _next_open_items(ch["path"], set(done_items))
        return ("*Progress Update*\n"
                "• Completed: " + ("; ".join(done_items) if done_items else "a step of the current task") + "\n"
                "• Next Step: " + ("; ".join(nxt) if nxt else "preparing the final report"))
    if reason == "done_without_report":
        lines = []
        for ln in _task_disk_text(ch["path"]).splitlines():
            if re.match(r"\s*[-*]\s*\[[xX]\]", ln):
                lines.append("• " + _item_text(ln)[:300])
        title = next((ln.lstrip("# ").strip() for ln in _task_disk_text(ch["path"]).splitlines() if ln.startswith("#")), "")
        body = "\n".join(lines) if lines else "• All requirements are complete."
        return ("✅ *Task Complete*" + (f" — {title[:150]}" if title else "") + "\n" + body)[:3500]
    open_items = _next_open_items(ch["path"], set(), limit=4)
    return ("*Progress Update*\n• The task is not finished yet; still open: "
            + ("; ".join(open_items) if open_items else "some requirements") + "\n• Next Step: continuing the work")


def apply_progress_fallback(comp, payload, reason, idx, ch):
    """Retries used up: insert the `message` call ourselves just before the offending call (or replace it when it would
    set DONE while requirements are still open). The turn goes on - nothing is dropped except the premature DONE."""
    msg = comp["choices"][0]["message"]
    calls = list(msg.get("tool_calls") or [])
    call = {"id": f"call_hermes_progress_{int(time.time() * 1000)}", "type": "function",
            "function": {"name": "message", "arguments": json.dumps({"content": progress_message_text(reason, ch)}, ensure_ascii=False)}}
    if reason == "done_with_open_items":
        calls[idx] = call
    else:
        calls.insert(idx, call)
    msg["tool_calls"] = calls
    comp["choices"][0]["finish_reason"] = "tool_calls"


# Claude/Gemini sometimes ends a long job with a text-only reply although the plan in tasks/current.md still has
# open requirements. PicoClaw treats a text-only reply as "turn finished" -> the job just stops. If we are in the
# middle of work (last message is a tool result) and the live task file has unchecked items, ask once more.
TASK_FRESH_SECS = _env_int("LLM_TASK_FRESH_SECS", 2700)      # ignore a stale task file (> 45 min old)
# ...but when the request carries a TOOL RESULT the job is demonstrably running: one tool (build, download, long exec)
# can take longer than 45 min without touching the file, and the guard must still work when it returns.
TASK_FRESH_MID_JOB_SECS = _env_int("LLM_TASK_FRESH_MID_JOB_SECS", 21600)   # 6 h
_TASK_DONE_RE = re.compile(r"status\s*:?\s*\**\s*(done|blocked|waiting|cancel|paused|complete)", re.I)


# One task file PER CHAT. PicoClaw puts "## Current Session / Channel: telegram / Chat ID: 123" into the system prompt, so
# every chat (Telegram DM, a group, WhatsApp...) gets its own tasks/current-<channel>-<chatid>.md. Without this, all chats
# shared ONE tasks/current.md: a new group saw (and "continued") another chat's job, and a fresh conversation in chat B
# archived the plan chat A was still working on. No session info in the prompt -> the old shared tasks/current.md.
_SESSION_RE = re.compile(r"Channel:[ \t]*(\S+)[ \t]*\r?\n[ \t]*Chat ID:[ \t]*(\S+)(?:[ \t]*\r?\n[ \t]*Session:[ \t]*(\S+))?")
_CRON_SESSION_RE = re.compile(r"^agent:cron-(.+?)(?:-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$", re.I)


def session_info(payload):
    """(channel, chat_id, session_key) from the LAST 'Current Session' block of the system prompt (the dynamic part comes
    after USER.md and memory), or None. session_key is '' when the fork does not print the 'Session:' line."""
    msgs = payload.get("messages") if isinstance(payload, dict) else None
    for m in (msgs if isinstance(msgs, list) else []):
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            hits = _SESSION_RE.findall(_message_text(m))
            if hits:
                return hits[-1][0], hits[-1][1], hits[-1][2]
    return None


# The WhatsApp "persona" agent (PicoClaw fork) answers STRANGERS. Its system prompt starts with this marker (written by
# the Go code, a stranger cannot forge it). Text of such requests is never an owner command: without this check a
# stranger who writes "/waallow add <his number>" to the persona would edit the WhatsApp allow list through the
# command interception below and get the full agent (shell access).
PERSONA_MARKER = "[hermes-persona-agent]"


def is_persona_request(payload):
    """True for a chat request made by the restricted persona agent (system/developer message carries the marker)."""
    msgs = payload.get("messages") if isinstance(payload, dict) else None
    for m in (msgs if isinstance(msgs, list) else []):
        if isinstance(m, dict) and m.get("role") in ("system", "developer") and PERSONA_MARKER in _message_text(m):
            return True
    return False


def background_job_key(session_key):
    """'cron-<jobid>' for a cron run (its session key is agent:cron-<jobid>-<uuid>), 'heartbeat' for heartbeat checks, else ''.
    The uuid is dropped so every run of one cron job uses the same task file."""
    if session_key == "heartbeat":
        return "heartbeat"
    hit = _CRON_SESSION_RE.match(session_key or "")
    return "cron-" + hit.group(1) if hit and (session_key or "").lower().startswith("agent:cron-") else ""


def session_slug(payload):
    """'telegram--1001234' style id of the chat this request belongs to ('' if the prompt does not say). A cron / heartbeat
    run in that chat gets '-cron-<jobid>' appended, so it never shares a plan file with the owner's own job."""
    info = session_info(payload)
    if not info:
        return ""
    channel, chat, session = info
    base = f"{channel}-{chat}" + (f"-{background_job_key(session)}" if background_job_key(session) else "")
    return re.sub(r"[^A-Za-z0-9_.-]", "_", base)[:100]


def task_rel(payload=None):
    slug = session_slug(payload) if payload else ""
    return f"tasks/current-{slug}.md" if slug else "tasks/current.md"


def task_path(payload=None):
    return os.path.join(os.path.expanduser(WORKSPACE), *task_rel(payload).split("/"))


def open_task_items(path=None, payload=None, fresh_secs=None):
    """Unchecked requirement lines of the live task file, or [] (no file / stale / DONE / BLOCKED / WAITING)."""
    path = path or task_path(payload)
    try:
        if time.time() - os.path.getmtime(path) > (fresh_secs or TASK_FRESH_SECS):
            return []
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return []
    head = "\n".join(text.splitlines()[:12])
    if _TASK_DONE_RE.search(head):
        return []
    return [ln.strip() for ln in text.splitlines() if re.match(r"\s*[-*]\s*\[ \]", ln)]


_DONE_LINE_RE = re.compile(r"\s*[-*]\s*\[[xX]\]\s*(.*)")


def thin_evidence_items(path=None, payload=None):
    """Ticked requirements ([x]) that carry no evidence (fewer than 4 words after the tick, e.g. '- [x] R1')."""
    path = path or task_path(payload)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        m = _DONE_LINE_RE.match(ln)
        if m and len(m.group(1).split()) < 4:
            out.append(ln.strip())
    return out


# After Telegram's /clear (PicoClaw wipes the chat history itself, the command never reaches us) the NEXT agent request
# holds nothing but the system prompt + ONE user message. A tasks/current.md that is still lying around then belongs to
# the wiped conversation: the model would "continue" it and the guard above would keep asking for its open items - that is
# how an old job got repeated. So the file is archived (tasks/done/) and the new task starts from a clean slate.
# "continue" / "chalu thev" keeps it. LLM_TASK_RESET_ON_FRESH=0 switches this off.
TASK_RESET_ON_FRESH = os.environ.get("LLM_TASK_RESET_ON_FRESH", "1") != "0"
_CONTINUE_RE = re.compile(r"\b(continue|resume|carry on|go on|chalu(?: thev| kar)?|pudhe chalu)\b|पुढे चालू|चालू ठेव|सुरू ठेव|चालू कर", re.I)


def _message_text(msg):
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def is_fresh_session(payload):
    """True for an agent request that carries no history: [system..., ONE user message] (e.g. right after /clear)."""
    msgs = payload.get("messages") if isinstance(payload, dict) else None
    if not payload.get("tools") or not isinstance(msgs, list):
        return False
    rest = [m for m in msgs if isinstance(m, dict) and m.get("role") not in ("system", "developer")]
    return len(rest) == 1 and rest[0].get("role") == "user"


def wants_continue(text):
    text = (text or "").strip()
    return len(text) <= 80 and bool(_CONTINUE_RE.search(text))


def archive_task_file(path=None, label="cleared"):
    """Move the task file to tasks/done/<time>-<label>.md. Returns the new path, or None if there was no file."""
    path = path or task_path()
    if not os.path.isfile(path):
        return None
    done = os.path.join(os.path.dirname(path), "done")
    try:
        os.makedirs(done, exist_ok=True)
        stem = os.path.basename(path)[len("current"):-len(".md")]            # "" or "-telegram-123"
        dest = os.path.join(done, time.strftime("%Y%m%d-%H%M%S") + f"{stem}-{label}.md")
        os.replace(path, dest)
        return dest
    except OSError as exc:
        log(f"could not archive {path}: {exc!r}")
        try:                                   # a stale plan must not survive: delete if it cannot be moved
            os.remove(path)
        except OSError:
            pass
        return None


# A history-less request is NOT always /clear: sub-agents, heartbeat checks and cron jobs also start with [system, ONE user
# message] in the SAME chat while the owner's real job may be running or paused - archiving the plan then loses it.
TASK_RESET_IDLE_SECS = _env_int("LLM_TASK_RESET_IDLE_SECS", 90)   # a fresh request this soon after another one is a side job
_chat_seen = {}
_chat_seen_lock = threading.Lock()


def is_background_trigger(payload):
    """Sub-agent ('You are a subagent...') or heartbeat ('# Heartbeat Check') request: never a user starting a new job."""
    msgs = payload.get("messages") if isinstance(payload, dict) else None
    for m in (msgs if isinstance(msgs, list) else []):
        if not isinstance(m, dict):
            continue
        text = _message_text(m).lstrip()
        if m.get("role") in ("system", "developer") and text.startswith("You are a subagent"):
            return True
        if m.get("role") == "user" and text.startswith("# Heartbeat Check"):
            return True
    return False


def reset_task_on_fresh_session(payload, path=None):
    """Start of a new conversation (after /clear): archive the old task file unless the user says 'continue'.
    Not for sub-agents / heartbeats, and not while another request of the same chat was served a moment ago (cron)."""
    if not isinstance(payload, dict) or not payload.get("tools") or is_background_trigger(payload):
        return None
    key, now = session_slug(payload) or "-", time.time()
    with _chat_seen_lock:
        idle = now - _chat_seen.get(key, 0.0)
        _chat_seen[key] = now
    if not TASK_RESET_ON_FRESH or not is_fresh_session(payload):
        return None
    if idle < TASK_RESET_IDLE_SECS:
        log(f"history-less request {int(idle)}s after the previous one in this chat: plan kept (cron/side job, not /clear)")
        return None
    rest = [m for m in payload["messages"] if isinstance(m, dict) and m.get("role") not in ("system", "developer")]
    if wants_continue(_message_text(rest[0])):
        return None
    dest = archive_task_file(path or task_path(payload), "cleared")
    if dest:
        log(f"new conversation (history empty / after /clear): old {task_rel(payload)} archived -> {dest}")
    return dest


def classify(comp, payload):
    """Return a reason string if the reply is bad, else None."""
    try:
        choice = comp["choices"][0]
    except (KeyError, IndexError, TypeError):
        return "no_choices"
    msg = choice.get("message") or {}
    if choice.get("finish_reason") == "incomplete_stream":
        return "incomplete_stream"
    if msg.get("tool_calls"):
        reason = repair_tool_arguments(msg)
        if reason:
            return reason
        if choice.get("finish_reason") == "length":
            return "truncated_tool_call"
        why = find_violation(msg.get("tool_calls"))
        if why:
            comp["_violation"] = why
            return "protected"
        if send_file_unexplained(payload, msg.get("tool_calls")):
            return "send_file_unexplained"
        pv = progress_violation(payload, msg.get("tool_calls"))
        if pv:
            comp["_progress"] = pv
            return pv[0]
        return None
    content = msg.get("content") or ""
    if not content.strip():
        return "empty"
    if choice.get("finish_reason") == "length":
        return "truncated_text"
    msgs = payload.get("messages") or []
    last_role = msgs[-1].get("role") if msgs and isinstance(msgs[-1], dict) else ""
    if payload.get("tools") and last_role == "tool" and _after_send_file(msgs) and _is_bare_confirmation(content):
        return "no_explanation"
    if payload.get("tools") and looks_stalled(content, last_role):
        return "stalled"
    if payload.get("tools") and last_role == "tool" and not content.rstrip().endswith(("?", "؟", "？")):
        items = open_task_items(payload=payload, fresh_secs=TASK_FRESH_MID_JOB_SECS)   # last message is a tool result
        if items:
            comp["_open_items"] = items[:4]
            thin = thin_evidence_items(payload=payload)
            if thin:
                comp["_thin"] = thin[:3]
            comp["_task_rel"] = task_rel(payload)
            return "premature_end"
    return None


# --------------------------------------------------------------------------- tell the owner when a job really stopped
_last_notice = [0.0]


def notify_owner(text):
    """Telegram message (via notify.py) when the proxy has to give up, so a stopped job is never a mystery. Max 1/min."""
    if os.environ.get("LLM_NOTIFY_ERRORS", "1").strip() == "0":
        return
    now = time.time()
    if now - _last_notice[0] < 60:
        return
    _last_notice[0] = now
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "notify.py")
    try:
        subprocess.Popen([sys.executable, script, text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        log(f"notify failed: {exc!r}")


# --------------------------------------------------------------------------- system protection
# The agent runs as root and has "full permissions", but it must not change the server itself: the app code,
# Tailscale, bot/API config. Every tool call the model emits is checked here BEFORE PicoClaw executes it;
# a blocked call is bounced back to the model with an explanation. (A guardrail on what the model asks for,
# not an OS sandbox - see README for hardening.)
PROTECT = (os.environ.get("PROTECT_SYSTEM", "1").strip() != "0")

_PROT_PATH_RE = re.compile(
    r"(?<![\w.\-])(?:/app|/usr|/etc|/bin|/sbin|/lib|/lib64|/opt/pw)(?=/|\s|$|[\"'`;|&)])"
    r"|\.picoclaw/(?:config\.json|\.security\.yml)\b|rclone\.conf\b|tgbak\.json\b"
)
_READ_CMDS = {"cat", "ls", "head", "tail", "grep", "egrep", "wc", "diff", "stat", "file", "less", "more",
              "cd", "echo", "pwd", "du", "tree", "sha256sum", "md5sum", "which", "type", "test", "["}
_TS_READ_SUBS = {"status", "ip", "ping", "whois", "netcheck", "version", "metrics", "dns", "id", "licenses", "bugreport"}
_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_KILL_RE = re.compile(r"\b(?:pkill|killall|kill)\b.*(?:tailscaled|llm_proxy|keep_alive|start\.sh|picoclaw)", re.I)
_RMROOT_RE = re.compile(r"\brm\b[^;|&\n]*\s(?:/|~|\$HOME|/root|/root/\.picoclaw|/root/\.picow_clow)/?(?=\s|$)")
_WRITE_TOOLS = {"write_file", "edit_file", "append_file"}
_DASH_HINT = ("To publish a dashboard use `hdash start <name> <folder>` (it prints the Tailscale URL). "
              "Do not change system files, Tailscale or config yourself; if a change is really needed, "
              "tell the user exactly what to change and why, and stop.")


def _norm(text):
    return (text or "").replace("~/", "/root/").replace("$HOME", "/root").replace("${HOME}", "/root")


_WRITE_VERBS = {"rm", "mv", "touch", "mkdir", "rmdir", "chmod", "chown", "ln", "truncate", "install", "tee", "shred", "unlink"}
_INTERP = {"python", "python3", "node", "perl", "ruby", "php", "bash", "sh", "zsh"}
_INTERP_WRITE_RE = re.compile(r"open\([^)]*,\s*['\"][^'\"]*[wax+]|\.write|write_text|write_bytes|unlink|remove\(|rmtree|rename|\.replace\(|"
                              r"shutil|os\.system|subprocess|sed\s+-i|\bcp\b|\bmv\b|\brm\b|>\s*\S|\btee\b|chmod|chown", re.I)
_REDIR_RE = re.compile(r"(?<![<>&\d])>{1,2}\s*([^\s;|&<>]+)")


def _is_prot(arg, cwd_prot=False):
    a = _norm(arg)
    if a in ("/dev/null", "/dev/stdout", "/dev/stderr"):
        return False
    if _PROT_PATH_RE.search(a):
        return True
    return bool(cwd_prot and a and not a.startswith(("/", "~", "-", "$")))      # relative path while cd'ed into /app


def _segment_violation(seg, cwd_prot=False):
    """Only what actually WRITES to a protected place is blocked (reading /usr, /etc, /app is fine).

    A false positive stops a long job, so this checks write targets, not mere mentions of a path."""
    seg = seg.strip()
    if not seg:
        return None
    toks = shlex.split(seg, posix=True) if _safe_split(seg) else seg.split()
    while toks and (toks[0] in ("sudo", "nohup", "time", "env") or "=" in toks[0].split("/")[0]):
        toks = toks[1:]
    if not toks:
        return None
    head = os.path.basename(toks[0])
    if head in ("tailscaled",):
        return "starting/stopping tailscaled"
    if head == "tailscale":
        sub = ""
        skip = False
        for t in toks[1:]:
            if skip:
                skip = False
                continue
            if t == "--socket":
                skip = True
                continue
            if t.startswith("-"):
                continue
            sub = t
            break
        if sub and sub not in _TS_READ_SUBS:
            return f"`tailscale {sub}` (changes Tailscale)"
        return None
    for m in _REDIR_RE.finditer(seg):                       # echo x > /app/start.sh
        if _is_prot(m.group(1), cwd_prot):
            return "redirecting output into a protected system path"
    args = [t for t in toks[1:] if not t.startswith("-")]
    if head in _WRITE_VERBS and any(_is_prot(a, cwd_prot) for a in args):
        return f"`{head}` on a protected system path"
    if head == "cp" and args and _is_prot(args[-1], cwd_prot):
        return "`cp` into a protected system path"
    if head in ("sed", "perl") and any(t in ("-i", "--in-place") or t.startswith("-i") or re.fullmatch(r"-[a-z]*i[a-z]*", t) for t in toks[1:]) \
            and any(_is_prot(a, cwd_prot) for a in args):
        return "in-place edit of a protected system file"
    if head == "dd" and any(t.startswith("of=") and _is_prot(t[3:], cwd_prot) for t in toks[1:]):
        return "`dd` onto a protected system path"
    if head in ("curl", "wget"):
        for i, t in enumerate(toks[1:], 1):
            if t in ("-o", "-O", "--output", "-P", "--directory-prefix") and i + 1 < len(toks) and _is_prot(toks[i + 1], cwd_prot):
                return f"`{head}` download into a protected system path"
    if head in _INTERP and _PROT_PATH_RE.search(_norm(seg)):
        if re.search(r"/app/notify\.py\b", seg):
            return None
        if _INTERP_WRITE_RE.search(seg):
            return "a script that writes to a protected system path"
    return None


def _safe_split(seg):
    try:
        shlex.split(seg, posix=True)
        return True
    except ValueError:
        return False


def find_violation(tool_calls):
    """Return a human-readable reason if any tool call would change the protected system, else None."""
    if not PROTECT:
        return None
    for tc in tool_calls or []:
        fn = tc.get("function") or {}
        name = fn.get("name") or ""
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(args, dict):
            continue
        if name in _WRITE_TOOLS:
            path = _norm(str(args.get("path") or ""))
            if _PROT_PATH_RE.search(path):
                return f"{name} on protected path {args.get('path')}"
        elif name == "exec":
            cmd = _norm(str(args.get("command") or ""))
            if _KILL_RE.search(cmd):
                return "killing a core service (tailscaled / proxy / gateway / start.sh)"
            if _RMROOT_RE.search(cmd):
                return "deleting a top-level / workspace directory"
            cwd_prot = False
            for seg in _SPLIT_RE.split(cmd):
                why = _segment_violation(seg, cwd_prot)
                if why:
                    return why
                st = seg.strip().split()
                if len(st) >= 2 and st[0] == "cd":
                    cwd_prot = _is_prot(st[1])
    return None


NUDGES = {
    "stalled": (
        "[hermes-guard] You described an action but did not perform it. Do NOT answer with a plan "
        "or an announcement. Call the needed tool NOW. Only if every requirement is really finished "
        "and verified, reply with the final report instead."
    ),
    "empty": (
        "[hermes-guard] Your last reply was empty. Continue the task: call the next tool, or give "
        "the final report if everything is finished and verified."
    ),
    "bad_tool_json": (
        "[hermes-guard] Your last tool call had invalid JSON arguments. Call the tool again with "
        "strictly valid JSON (double quotes, no comments, no trailing commas, escape newlines)."
    ),
    "truncated_text": (
        "[hermes-guard] Your last reply was cut off because it hit the output limit. Write the answer again, "
        "shorter and complete (put long code in a file and only summarise it in chat)."
    ),
    "incomplete_stream": (
        "[hermes-guard] Your last reply was cut off by a broken connection. Repeat it completely."
    ),
    "send_file_unexplained": (
        "[hermes-guard] You are about to send a file with NO explanation. The turn ENDS right after send_file - "
        "your final text will never be produced or shown. In ONE response call the `message` tool FIRST with the "
        "full explanation in the user's language and script (what was wrong / the goal, what you changed, how you "
        "tested it and the real result, what is untested, how to run it), and `send_file` AFTER it."
    ),
    "no_explanation": (
        "[hermes-guard] The file was delivered, but you gave the user no explanation. " + _EXPLAIN_INSTRUCTION
    ),
    "tick_without_progress": (
        "[hermes-guard] BLOCKED: you are marking a step as done in tasks/current*.md but the user has NOT received a progress "
        "message for it. The owner's rule is compulsory: FIRST call the `message` tool with a clean, formal progress update "
        "in the user's language (*Progress Update (Step N of M)* / • Completed: <what was done, with the real result> / "
        "• Next Step: <what starts now>), THEN tick the step. You may do both in ONE response: `message` first, the "
        "task-file edit after it."
    ),
    "done_without_report": (
        "[hermes-guard] BLOCKED: you are setting Status: DONE but the user has NOT received the final result yet. "
        "Delivery first: call the `message` tool with the full final report (what was done, the real results, what is "
        "open) and only AFTER it set Status: DONE (same response is fine: `message` first, the edit after it)."
    ),
    "done_with_open_items": (
        "[hermes-guard] BLOCKED: you are setting Status: DONE but requirements in the task file are still unchecked. "
        "DONE only when every requirement is [x]. Finish and tick the open ones (each after its own `message` progress "
        "update), or set Status: BLOCKED with the exact reason and tell the user."
    ),
    "truncated_tool_call": (
        "[hermes-guard] Your last tool call was cut off because it was too long. Split the work into "
        "smaller steps (e.g. write a big file in several parts) and call the tool again."
    ),
}


# --------------------------------------------------------------------------- reminder
def reminder_text(strong, payload=None):
    base = (
        "[hermes-reminder] Finish EVERY part of the user's request: each thing they asked = one "
        "requirement. Do the work with tools instead of describing it. Verify with real output "
        "before saying done. If you say you will do something, do it now with a tool call. "
        "Give a correct, complete answer in the user's language; if facts may have changed, look them up "
        "instead of guessing. If you changed or created anything, also explain why, what changed, how you "
        "checked it and how to use it. A file or a bare 'done' alone is never an answer."
        f" (Task file of this chat, for jobs of 3+ steps: {WORKSPACE}/{task_rel(payload)}.)"
    )
    if not strong:
        return base
    return (
        base
        + f" Keep the checklist in {WORKSPACE}/{task_rel(payload)}: create it BEFORE the first step and tick each "
        "requirement ([x] + one line of evidence) IMMEDIATELY after you verified it, before the next tool call - "
        "never leave finished work unticked. Never redo a requirement that is already [x]; set Status: DONE as "
        "soon as all are ticked. Do not skip steps, do not shorten code, no placeholders. Tool arguments must be valid "
        "JSON. Work one step at a time: act, read the result, then the next step."
    )


def compact_reminder(payload=None):
    """One line for the many tool-result turns of a job (the full text goes with the user's message)."""
    return ("[hermes-reminder] Finish every requirement with tools, verify with real output, keep "
            f"{WORKSPACE}/{task_rel(payload)} ticked, answer in the user's language.")


def inject_reminder(payload, strong):
    msgs = payload.get("messages")
    if not isinstance(msgs, list) or not msgs or not isinstance(msgs[-1], dict):
        return payload
    last = msgs[-1]
    if last.get("role") not in ("user", "tool"):
        return payload
    text = "\n\n" + (compact_reminder(payload) if last.get("role") == "tool" and not strong else reminder_text(strong, payload))
    content = last.get("content")
    if isinstance(content, str):
        if "[hermes-reminder]" in content:
            return payload
        last["content"] = content + text
    elif isinstance(content, list):
        if any(isinstance(p, dict) and "[hermes-reminder]" in str(p.get("text", "")) for p in content):
            return payload
        content.append({"type": "text", "text": text.strip()})
    else:
        return payload
    return payload

# --------------------------------------------------------------------------- ram guard notice
RAM_EVENTS = os.path.join(os.environ.get("RAM_GUARD_DIR", "/tmp/ram_guard"), "events.jsonl")
RAM_NOTICE_TTL = _env_int("RAM_GUARD_NOTICE_TTL", 900)     # seconds an event keeps being shown to the agent
RAM_NOTICE_MAX = _env_int("RAM_GUARD_NOTICE_MAX", 3)       # ... and how many agent requests it is shown in
_ram_lock = threading.Lock()


def ram_guard_notice():
    """Text for the agent when ram_guard.py killed one of its processes recently (else ''). Shown in the next few
    agent requests only (not stored in history), so the model stops repeating the same heavy approach."""
    with _ram_lock:            # read-modify-write as one step: parallel requests must not double-count or lose events
        try:
            with open(RAM_EVENTS, encoding="utf-8") as fh:
                lines = fh.read().splitlines()[-5:]
        except OSError:
            return ""
        now, shown, parts, changed = time.time(), [], [], False
        for ln in lines:
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if ev.get("killed") and now - ev.get("t", 0) <= RAM_NOTICE_TTL and ev.get("shown", 0) < RAM_NOTICE_MAX:
                ev["shown"] = ev.get("shown", 0) + 1
                changed = True
                parts.append(
                    f"[hermes-ram-guard] The server RAM guard KILLED your process `{ev['cmd'][:160]}` "
                    f"(pid {ev['pid']}, {ev['job_mb']} MB, grew {ev['grew_mb']} MB just before) because container RAM went "
                    f"{ev['before_percent']}% -> over the {ev['limit_mb']} MB limit; it was killed to protect the server "
                    "(the Linux OOM killer would have killed something important). Its output may be incomplete. "
                    "Do NOT rerun the same command the same way. Use a lighter/smarter alternative: "
                    + " | ".join(ev.get("tips", [])) + ". Run `ramguard status` to see free RAM, then continue the task "
                    "step by step with small batches, and tell the user briefly what happened and what you changed.")
            shown.append(ev)
        if changed:
            try:
                tmp = RAM_EVENTS + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(json.dumps(e, ensure_ascii=False) for e in shown) + "\n")
                os.replace(tmp, RAM_EVENTS)
            except OSError:
                pass
    return "\n".join(parts)


def inject_ram_notice(payload):
    text = ram_guard_notice()
    if not text:
        return payload
    msgs = payload.get("messages")
    if not isinstance(msgs, list) or not msgs or not isinstance(msgs[-1], dict) or msgs[-1].get("role") not in ("user", "tool"):
        return payload
    last = msgs[-1]
    if isinstance(last.get("content"), str):
        last["content"] += "\n\n" + text
    elif isinstance(last.get("content"), list):
        last["content"].append({"type": "text", "text": text})
    return payload


def append_nudge(payload, reason, comp=None):
    text = NUDGES.get(reason)
    if reason == "premature_end":
        text = ("[hermes-guard] You replied with plain text, but " + (comp or {}).get("_task_rel", "tasks/current.md") + " still has open requirements: "
                + " | ".join((comp or {}).get("_open_items", [])[:4])
                + (" Also ticked WITHOUT evidence: " + " | ".join((comp or {}).get("_thin", [])[:3])
                   + " - add one line (command output / exit code / file listing) to each." if (comp or {}).get("_thin") else "")
                + ". If the work for them is ALREADY done (check the Log and the tool results above), do NOT redo it: tick them "
                "now with evidence and set Status: DONE; if you are blocked, set Status: BLOCKED with the exact reason and "
                "tell the user. Otherwise do NOT stop - call the next tool now.")
    if reason == "protected":
        text = (f"[hermes-guard] BLOCKED: {(comp or {}).get('_violation', 'system change')}. "
                "The owner has protected the server (app code, Tailscale, bot/API config). " + _DASH_HINT)
    if text:
        payload.setdefault("messages", []).append({"role": "user", "content": text})


# --------------------------------------------------------------------------- upstream
def _expired(deadline):
    return deadline is not None and time.time() > deadline


def open_upstream(method, target_url, headers, body, deadline=None):
    """Open upstream with retries. Returns (conn, resp) of the final try.

    - connection errors / 425/429/5xx        -> up to LLM_HTTP_RETRIES retries with backoff
    - no headers for FIRST_BYTE_TIMEOUT, 408/504/524 -> up to LLM_TIMEOUT_RETRIES retries
    - when retries are used up, an error *response* is returned as is (so PicoClaw sees the status).
    """
    parsed = urllib.parse.urlparse(target_url)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    http_fail = slow_fail = err5xx = 0
    while True:
        conn = resp = err = None
        t0 = time.time()
        try:
            tmo = FIRST_BYTE_TIMEOUT
            if deadline is not None:                      # never wait past what PicoClaw is still willing to wait
                tmo = min(tmo, max(15.0, deadline + 30 - time.time()))
            conn = conn_cls(parsed.hostname, port, timeout=tmo)
            conn.request(method, path, body=body if body else None, headers=headers)
            resp = conn.getresponse()
        except (socket.timeout, TimeoutError) as exc:
            err, kind = exc, "slow"
        except Exception as exc:  # noqa: BLE001
            err, kind = exc, "http"
        else:
            if resp.status in SLOW_STATUS:
                kind = "slow"
            elif resp.status in RETRY_STATUS:
                kind = "http"
            else:
                if conn.sock is not None:
                    conn.sock.settimeout(STREAM_IDLE_TIMEOUT)   # from now on: max silence between chunks
                return conn, resp

        if kind == "slow":
            slow_fail += 1
            allowed = slow_fail <= TIMEOUT_RETRIES
            wait = 1.0 + random.random()
            limit = f"{slow_fail}/{TIMEOUT_RETRIES}"
        else:
            http_fail += 1
            if resp is not None and resp.status in (500, 502):
                err5xx += 1
            allowed = http_fail <= HTTP_RETRIES and err5xx <= SERVER_ERR_RETRIES
            wait = _retry_wait(resp, http_fail - 1) if resp is not None else min(BACKOFF * (2 ** (http_fail - 1)) + random.random(), 30.0)
            limit = f"{http_fail}/{HTTP_RETRIES}"
        what = f"HTTP {resp.status}" if resp is not None else repr(err)
        took = int((time.time() - t0) * 1000)
        if not allowed or _expired(deadline):
            log(f"upstream {what} after {took}ms - giving up ({'time budget used' if allowed else 'retries used'})")
            if resp is not None:
                return conn, resp
            if conn:
                conn.close()
            raise err
        log(f"upstream {what} after {took}ms ({kind}), retry {limit} in {wait:.1f}s")
        if conn:
            try:
                if resp is not None:
                    resp.read()
            except Exception:  # noqa: BLE001
                pass
            conn.close()
        time.sleep(wait)


def _retry_wait(resp, attempt):
    ra = resp.getheader("Retry-After")
    try:
        if ra:
            return min(float(ra), 30.0)
    except ValueError:
        pass
    return min(BACKOFF * (2 ** attempt) + random.random(), 30.0)


def read_completion(resp, hard_deadline=None):
    """Return (completion_dict, None) or (None, raw_bytes) when it is not a chat completion.
    Raises socket.timeout when the stream goes silent (STREAM_IDLE_TIMEOUT) or the hard deadline passes."""
    ctype = (resp.getheader("Content-Type") or "").lower()
    if resp.status == 200 and "text/event-stream" in ctype:
        lines = []
        while True:
            line = resp.readline()
            if not line:
                break
            lines.append(line)
            if hard_deadline is not None and time.time() > hard_deadline:
                raise TimeoutError("stream exceeded LLM_REQUEST_TIMEOUT")
        return sse_to_chat_completion(lines), None
    raw = resp.read()
    if resp.status == 200:
        try:
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict) and obj.get("choices"):
                return obj, None
        except Exception:  # noqa: BLE001
            pass
    return None, raw


# --------------------------------------------------------------------------- typing keeper
class TypingKeeper:
    """Keeps Telegram's "typing..." indicator alive for the whole time the agent is working.

    Telegram hides the indicator ~5 s after the last sendChatAction, so during a long LLM call or a long
    `exec` it disappears and the chat looks dead. This proxy sees every agent request, so it knows when a turn
    starts (user/tool message arrives), keeps going while the model asks for tools (tools run between LLM calls),
    and stops when the model gives a final answer (reply without tool calls) or after MAX_IDLE of silence.
    """

    def __init__(self, send, interval=4.0, max_idle=720.0, linger=1.5):
        self.send = send
        self.interval = interval
        self.max_idle = max_idle          # > LLM timeout (600s) + some tool time; any proxy activity resets it
        self.linger = linger
        self._lock = threading.Lock()
        self._active = False
        self._last = 0.0
        self._off_at = 0.0
        self._idle = max_idle
        self._thread = None

    def touch(self, idle=None):
        """Agent is working (LLM request started/finished with tool calls). idle = how long to wait for the next request."""
        with self._lock:
            self._active = True
            self._idle = idle or self.max_idle
            self._last = time.time()
            self._off_at = 0.0
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True)
                self._thread.start()

    def finish(self):
        """Final answer delivered: stop shortly after (lets the message land first)."""
        with self._lock:
            self._off_at = time.time() + self.linger

    def is_on(self):
        with self._lock:
            now = time.time()
            if not self._active:
                return False
            if self._off_at and now >= self._off_at:
                self._active = False
                return False
            if now - self._last > self._idle:
                self._active = False
                return False
            return True

    def _loop(self):
        while True:
            if not self.is_on():
                threading.Event().wait(0.2)
                with self._lock:
                    if not self._active:
                        self._thread = None
                        return
                continue
            try:
                self.send()
            except Exception as exc:  # noqa: BLE001
                log(f"typing send failed: {exc!r}")
            threading.Event().wait(self.interval)


def _telegram_typing_sender(only_ids=None):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    ids = only_ids or [x.strip() for x in (os.environ.get("TELEGRAM_ALLOW_FROM") or "").split(",") if x.strip().lstrip("-").isdigit()]
    if not token or not ids:
        log("typing keeper OFF: needs TELEGRAM_BOT_TOKEN and numeric ids in TELEGRAM_ALLOW_FROM")
        return None
    failed = {"n": 0}

    def send():
        for cid in ids:
            data = urllib.parse.urlencode({"chat_id": cid, "action": "typing"}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendChatAction", data=data)
            try:
                urllib.request.urlopen(req, timeout=5).read()
                failed["n"] = 0
            except Exception as exc:  # noqa: BLE001
                failed["n"] += 1
                if failed["n"] in (1, 20):
                    log(f"typing: sendChatAction failed for {cid}: {type(exc).__name__}")
    return send


TYPING_ENABLED = (os.environ.get("TYPING_KEEPALIVE", "1").strip() != "0")
TYPING = None
if TYPING_ENABLED:
    _sender = _telegram_typing_sender()
    if _sender:
        TYPING = TypingKeeper(_sender, interval=_env_float("TYPING_INTERVAL", 4.0),
                              max_idle=_env_float("TYPING_MAX_IDLE", 720.0))


# --------------------------------------------------------------------------- live status message
def short_tool_name(name, limit=24):
    """`mcp__server__web_search` -> `web_search`; long names are cut so the status line stays short."""
    name = (name or "?").strip().split("__")[-1] or "?"
    return name if len(name) <= limit else name[:limit - 1] + "…"


# --------------------------------------------------------------------------- what is the agent doing? (status text)
# Built ONLY from the tool call the model already emitted (name + arguments) and the sentence it wrote next to it:
# no extra LLM request, no API, no tokens. Secrets are masked, everything is cut to one short line.
_SECRET_RE = re.compile(r"(?i)((?:bearer|token|api[_-]?key|apikey|secret|passw(?:or)?d|pwd|authorization|auth)[\"'\s:=]+)\S+")
_LONG_RE = re.compile(r"[A-Za-z0-9_\-+=]{28,}")
_NOISE_CMDS = {"cd", "export", "set", "source", ".", "echo", "mkdir", "true", "clear", "unset", "umask", "pwd", "ulimit"}
_PREFIX_CMDS = {"sudo", "nohup", "time", "env", "stdbuf", "nice", "setsid"}
_CMD_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\n)\s*")


def _clip(text, limit):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _redact(text):
    text = re.sub(r"://[^/\s:@]+:[^/\s@]+@", "://", text or "")
    text = _SECRET_RE.sub(lambda m: m.group(1) + "***", text)
    return _LONG_RE.sub("***", text)


def _host(url):
    m = re.match(r"(?:\w+://)?(?:[^/@\s]*@)?([^/?#\s:]+)", (url or "").strip())
    return m.group(1) if m else _clip(url, 30)


def _pkgs(rest):
    names = [w for w in rest.split() if not w.startswith("-") and not w.startswith(("&", "|", ">", "2>"))]
    return _clip(", ".join(names[:4]) + (" …" if len(names) > 4 else ""), 40) or "packages"


def describe_command(cmd):
    """Short human phrase for a shell command: `cd x && pip install pandas` -> `installing pandas`."""
    segs = []
    for seg in _CMD_SPLIT.split(cmd or ""):
        words = seg.split()
        while words and (re.match(r"^\w+=\S*$", words[0]) or words[0] in _PREFIX_CMDS):
            words = words[1:]
        if words and words[0] == "timeout" and len(words) > 2:
            words = words[2:]
        if words and words[0] not in _NOISE_CMDS:
            segs.append(words)
    if not segs:
        return _clip(_redact(cmd), 50) or "shell"
    w = segs[-1]                                              # the last real step is what runs now
    line = " ".join(w)
    head = os.path.basename(w[0])
    if re.match(r"^(pip3?|python3?|uv)$", head) and re.search(r"\b(?:pip )?install\b", line):
        return "installing " + _pkgs(re.split(r"\binstall\b", line, 1)[1])
    if head in ("npm", "yarn", "pnpm") and len(w) > 1 and w[1] in ("install", "i", "add"):
        return "installing " + _pkgs(" ".join(w[2:]))
    if head in ("apt", "apt-get") and "install" in w:
        return "installing " + _pkgs(line.split("install", 1)[1])
    if re.match(r"^python[\d.]*$", head) or head in ("node", "ruby", "php", "perl", "bash", "sh"):
        script = next((a for a in w[1:] if not a.startswith("-")), "")
        if "pytest" in line or "unittest" in line:
            return "running tests"
        return "running " + _clip(os.path.basename(script) or "inline code", 30)
    if head in ("pytest", "tox"):
        return "running tests"
    if head in ("curl", "wget"):
        url = next((a for a in w[1:] if re.match(r"^\w+://", a)), "")
        return "downloading " + _host(url) if url else head
    if head == "git" and len(w) > 1:
        tail = _host(w[2]) if w[1] == "clone" and len(w) > 2 else ""
        return _clip(("git " + w[1] + (" " + os.path.basename(w[2].rstrip("/")) if tail else "")), 40)
    if head in ("cat", "head", "tail", "less", "sed", "awk", "wc", "stat", "file"):
        f = next((a for a in reversed(w[1:]) if not a.startswith("-")), "")
        return "reading " + _clip(os.path.basename(f) or "file", 30)
    if head in ("ls", "find", "tree", "du"):
        return "listing files"
    if head in ("grep", "rg", "egrep"):
        pat = next((a for a in w[1:] if not a.startswith("-")), "")
        return "searching " + _clip(_redact(pat.strip("\"'")), 24)
    if head == "sleep" and len(w) > 1:
        return f"waiting {w[1]}s"
    if head in ("rm", "mv", "cp", "chmod", "touch"):
        return _clip(head + " " + os.path.basename(w[-1]) if len(w) > 1 else head, 40)
    if head in ("hdash", "ramguard", "tsports"):
        return _clip(_redact(line), 40)
    return _clip(_redact(line), 50)


def describe_tool(name, args):
    """One short line (no icon) about what a tool call does. Never raises."""
    try:
        n = (name or "").split("__")[-1].lower()
        a = args if isinstance(args, dict) else {}
        s = lambda *keys: next((str(a[k]) for k in keys if isinstance(a.get(k), (str, int)) and str(a[k]).strip()), "")  # noqa: E731
        path = s("path", "file_path", "filepath", "filename", "file", "dir")
        if n in ("exec", "bash", "shell", "run", "run_command", "execute"):
            return describe_command(s("command", "cmd", "script"))
        if n in ("read_file", "read", "view", "cat"):
            return "reading " + _clip(os.path.basename(path) or path, 36)
        if n in ("write_file", "create_file", "write"):
            return "writing " + _clip(os.path.basename(path) or path, 36)
        if n in ("edit_file", "append_file", "str_replace", "edit"):
            return "editing " + _clip(os.path.basename(path) or path, 36)
        if n in ("list_dir", "ls", "list_files"):
            return "listing " + _clip(path or "files", 36)
        if n in ("web_search", "search"):
            return "searching “" + _clip(_redact(s("query", "q")), 40) + "”"
        if n in ("web_fetch", "fetch", "browse", "open_url", "navigate"):
            return "opening " + _host(s("url", "link"))
        if n == "message":
            return "sending a message"
        if n == "send_file":
            return "sending " + _clip(os.path.basename(path) or "a file", 30)
        if n == "cron":
            return "cron " + _clip(s("action", "op", "name"), 20)
        if n in ("spawn", "subagent", "task"):
            return "sub-agent: " + _clip(_redact(s("task", "prompt", "description")), 40)
        return _clip(_redact(s("description", "command", "query", "url", "path", "task", "name", "text")), 50)
    except Exception:  # noqa: BLE001
        return ""


def describe_why(content):
    """The sentence the model wrote next to its tool call ('Now I will ... because ...'), cut short. Free: already in the reply."""
    if isinstance(content, list):
        content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    text = re.sub(r"\s+", " ", str(content or "")).strip()
    if len(text) < 8 or text.startswith("[hermes"):
        return ""
    first = re.split(r"(?<=[.!?:।])\s", text, 1)[0]
    return _clip(_redact(first), 90)


class _Turn:
    def __init__(self):
        self.started = time.time()
        self.steps = 0
        self.phase = "thinking"       # thinking = waiting for the LLM, tool = tools are running
        self.phase_at = self.started  # when the current phase began (a new LLM request / a new tool call)
        self.last_tool_at = 0.0       # when the model last asked for a tool call (0 = none yet)
        self.names = []
        self.last_tools = []
        self.details = []             # one short 'what exactly' phrase per tool in names
        self.why = ""                 # the model's own one-line reason (free, from its reply)
        self.finish_at = 0.0          # explicit finish (final answer); cancelled by a new request within the linger
        self.stalled = False
        self.done = threading.Event()
        self.msg_ids = {}             # chat id -> telegram message id


class StatusMessage:
    """One Telegram message per job: "Agent is working" + the tool it is running right now.

    "typing..." alone says nothing during a 2-4 hour job, so it looks like the bot crashed. This proxy sees every
    LLM request and every tool call the model asks for, so it keeps ONE message up to date (editMessageText) with the
    short tool name, step number and elapsed minutes. When the job ends the message is deleted (the real answer is
    the only thing left in the chat); if nothing happens for too long it turns into a warning and stays.
    """

    def __init__(self, call, ids, min_interval=3.0, linger=3.0, delete_on_finish=True, stall_after=None):
        self.call = call                  # call(method, **params) -> dict (Telegram Bot API)
        self.ids = ids
        self.min_interval = min_interval
        self.linger = linger
        self.delete_on_finish = delete_on_finish
        self.stall_after = stall_after    # callable -> True when the turn is dead (typing keeper expired)
        self._lock = threading.Lock()
        self._turn = None

    # -- called by the proxy
    def begin(self):
        """An agent LLM request starts (new job, or the next step of the running one)."""
        with self._lock:
            t = self._turn
            if t is not None and not t.done.is_set():
                t.finish_at = 0.0
                t.phase = "thinking"
                t.phase_at = time.time()
                return
            t = self._turn = _Turn()
        threading.Thread(target=self._run, args=(t,), daemon=True).start()

    def tools(self, names, details=None, why=""):
        with self._lock:
            t = self._turn
            if t is None or t.done.is_set():
                return
            t.finish_at = 0.0
            t.phase = "tool"
            t.phase_at = t.last_tool_at = time.time()
            t.names = [short_tool_name(n) for n in names][:3]
            t.details = [_clip(d, 60) for d in (details or [])][:3]
            t.why = why or ""
            t.last_tools = self._labels(t)
            t.steps += max(len(names), 1)

    @staticmethod
    def _labels(t):
        """`exec — installing pandas` per tool (just `exec` when no detail is known)."""
        return [n + (" — " + t.details[i] if i < len(t.details) and t.details[i] else "") for i, n in enumerate(t.names)]

    def finish(self):
        with self._lock:
            t = self._turn
            if t is not None and not t.done.is_set():
                t.finish_at = time.time() + self.linger

    # -- rendering
    @staticmethod
    def ago(seconds):
        """Minute resolution on purpose: the text only changes once a minute, so a 3-hour job does not mean 10 000 edits."""
        mins = max(int(seconds), 0) // 60
        if mins < 1:
            return "<1m"
        h, m = divmod(mins, 60)
        return f"{h}h {m}m" if h else f"{m}m"

    @staticmethod
    def timing(t, now):
        """How long since the last tool call - tells you at a glance whether the agent is stuck (empty until the first tool call)."""
        if not t.last_tool_at:
            return ""
        if t.phase == "tool":
            return f"⏱ tool running: {StatusMessage.ago(now - t.last_tool_at)}"
        out = f"⏱ last tool call: {StatusMessage.ago(now - t.last_tool_at)} ago"
        if now - t.phase_at >= 60:
            out += f" · waiting for the LLM: {StatusMessage.ago(now - t.phase_at)}"
        return out

    @staticmethod
    def render(t, now=None):
        now = now or time.time()
        mins = int((now - t.started) // 60)
        labels = StatusMessage._labels(t)
        if t.phase == "tool" and t.names:
            line = "🔧 " + "\n🔧 ".join(labels)
            if t.why:
                line += "\n💡 " + t.why
        elif t.last_tools:
            line = "🧠 Thinking… (last: " + " + ".join(t.last_tools[:2]) + ")"
        else:
            line = "🧠 Thinking…"
        h, m = divmod(mins, 60)
        elapsed = f"{h}h {m}m" if h else f"{m}m"
        out = f"⚙️ Agent is working…\n{line}\nStep {t.steps} · {elapsed}"
        timing = StatusMessage.timing(t, now)
        return out + ("\n" + timing if timing else "")

    # -- telegram plumbing (never raises)
    def _api(self, method, **params):
        try:
            return self.call(method, **params) or {}
        except Exception as exc:  # noqa: BLE001
            log(f"status {method} failed: {exc!r}")
            return {}

    def _push(self, t, text):
        for cid in self.ids:
            mid = t.msg_ids.get(cid)
            if mid:
                r = self._api("editMessageText", chat_id=cid, message_id=mid, text=text)
                if r.get("ok") or "not modified" in str(r.get("description", "")):
                    continue
                if r.get("parameters", {}).get("retry_after"):
                    time.sleep(min(int(r["parameters"]["retry_after"]), 30))
                    continue
                t.msg_ids.pop(cid, None)          # message gone (user deleted it): send a fresh one below
            r = self._api("sendMessage", chat_id=cid, text=text, disable_notification=True)
            if r.get("ok"):
                t.msg_ids[cid] = r["result"]["message_id"]

    def _run(self, t):
        shown = ""
        last_edit = 0.0
        while True:
            now = time.time()
            with self._lock:
                if t.finish_at and now >= t.finish_at:
                    break
                text = self.render(t, now)
            if self.stall_after is not None and not t.finish_at and self.stall_after():
                with self._lock:
                    t.stalled = True
                break
            if text != shown and now - last_edit >= self.min_interval:
                self._push(t, text)
                shown, last_edit = text, time.time()
            t.done.wait(0.5)
        with self._lock:
            t.done.set()
            mins = int((time.time() - t.started) // 60)
            last = " + ".join(t.last_tools) or "-"
            since = self.ago(time.time() - t.last_tool_at) if t.last_tool_at else "-"
            stalled = t.stalled
        for cid, mid in list(t.msg_ids.items()):
            if stalled:
                self._api("editMessageText", chat_id=cid, message_id=mid, text=(
                    f"⚠️ Agent कडून बराच वेळ काहीही activity नाही (last: {last}, {mins}m नंतर; last tool call {since} ago). "
                    "काम थांबलं असू शकतं — 'continue' पाठवा."))
            elif self.delete_on_finish:
                r = self._api("deleteMessage", chat_id=cid, message_id=mid)
                if not r.get("ok"):
                    self._api("editMessageText", chat_id=cid, message_id=mid, text=f"✅ Agent finished ({mins}m)")
            else:
                self._api("editMessageText", chat_id=cid, message_id=mid, text=f"✅ Agent finished ({mins}m)")


def _telegram_api_caller(token):
    def call(method, **params):
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                     data=json.dumps(params).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        except urllib.error.HTTPError as exc:      # 400 "message is not modified", 429 retry_after ... carry a JSON body
            try:
                return json.loads(exc.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                return {"ok": False, "description": f"HTTP {exc.code}"}
    return call


STATUS = None
if TYPING is not None and os.environ.get("STATUS_MESSAGE", "1").strip() != "0":
    _tok = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    _ids = [x.strip() for x in (os.environ.get("TELEGRAM_ALLOW_FROM") or "").split(",") if x.strip().lstrip("-").isdigit()]
    STATUS = StatusMessage(_telegram_api_caller(_tok), _ids,
                           min_interval=_env_float("STATUS_MIN_INTERVAL", 3.0),
                           delete_on_finish=(os.environ.get("STATUS_DELETE_ON_FINISH", "1").strip() != "0"),
                           stall_after=lambda: TYPING is not None and not TYPING.is_on())


# --------------------------------------------------------------------------- one tracker pair PER Telegram chat
# TYPING / STATUS above are the default pair: they talk to every id in TELEGRAM_ALLOW_FROM. With several chats (DM + groups)
# that mixed the jobs into one status message and never showed it in the group. A request whose system prompt says
# "Channel: telegram / Chat ID: <n>" now gets its own TypingKeeper + StatusMessage that talk to THAT chat only.
# Other channels (WhatsApp...) and prompts without session info keep using the default pair.
_chat_trackers = {}
_chat_trackers_lock = threading.Lock()
PER_CHAT_TRACKERS = os.environ.get("HERMES_PER_CHAT_STATUS", "1").strip() != "0"
# A job that comes from WhatsApp (or any non-Telegram channel) used to show its "Agent is working" status in the owner's
# TELEGRAM chat, mixed with whatever the Telegram chat was doing. The proxy has no way to post into WhatsApp (WhatsApp shows its
# own native "typing..." from PicoClaw), so by default such jobs get no status/typing here. HERMES_OTHER_CHANNEL_STATUS=telegram
# brings the old behaviour back (status of every channel in the owner's Telegram chat).
OTHER_CHANNEL_STATUS = os.environ.get("HERMES_OTHER_CHANNEL_STATUS", "off").strip().lower()
_TG_CHAT_RE = re.compile(r"^\s*(-?\d+)")


def telegram_chat_id(payload):
    """Numeric Telegram chat id of this request, or '' (other channel / no session info). 'id/topic' keeps only the id."""
    info = session_info(payload)
    if not info:
        return ""
    num = _TG_CHAT_RE.match(info[1])
    return num.group(1) if info[0].lower() == "telegram" and num else ""


def trackers_for(payload):
    """(typing_keeper, status_message) for this request: the chat's own pair, else the default TYPING / STATUS."""
    if is_persona_request(payload):
        return None, None           # a stranger's chat: never show "typing/working" in the owner's Telegram
    if TYPING is None or not PER_CHAT_TRACKERS:
        return TYPING, STATUS
    info = session_info(payload)
    if info and info[0].lower() != "telegram" and OTHER_CHANNEL_STATUS != "telegram":
        return None, None          # WhatsApp & co: the proxy cannot post there, so no status/typing (see OTHER_CHANNEL_STATUS)
    cid = telegram_chat_id(payload)
    if not cid:
        return TYPING, STATUS
    with _chat_trackers_lock:
        pair = _chat_trackers.get(cid)
        if pair is None:
            sender = _telegram_typing_sender([cid])
            if sender is None:
                return TYPING, STATUS
            kb = TypingKeeper(sender, interval=TYPING.interval, max_idle=TYPING.max_idle, linger=TYPING.linger)
            st = None
            if STATUS is not None:
                st = StatusMessage(STATUS.call, [cid], min_interval=STATUS.min_interval, linger=STATUS.linger,
                                   delete_on_finish=STATUS.delete_on_finish, stall_after=lambda k=kb: not k.is_on())
            pair = _chat_trackers[cid] = (kb, st)
        return pair


# --------------------------------------------------------------------------- handler
class GuardProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if ACCESS_LOG:
            log(fmt % args)

    # -- small helpers
    def _send_json(self, status, obj):
        out = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(out)

    def _send_raw(self, resp, raw):
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _forward_headers(self, body):
        fwd = {}
        for k, v in self.headers.items():
            if k.lower() in ("host", "content-length", "accept-encoding", "connection"):
                continue
            fwd[k] = v
        if body:
            fwd["Content-Length"] = str(len(body))
        return fwd

    # -- main entry
    def _handle_request(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length > 0 else b""

        payload = None
        client_wants_stream = False
        is_chat = self.path.rstrip("/").endswith("/chat/completions")
        persona_req = False
        if body and "json" in (self.headers.get("Content-Type") or "").lower():
            try:
                parsed = json.loads(body.decode("utf-8"))
                if isinstance(parsed, dict):
                    payload = parsed
                    client_wants_stream = bool(payload.get("stream", False))
            except Exception:  # noqa: BLE001
                payload = None

        persona_req = bool(payload is not None and is_chat and is_persona_request(payload))
        target_url = build_upstream_url(self.path)
        try:
            # Requests of the persona agent (strangers' text) never run owner commands.
            # "/log" typed in Telegram: answered here (logs zip -> Telegram), the real LLM is never called.
            if payload is not None and is_chat and not persona_req and log_command is not None and log_command.is_log_command(payload):
                log("/log command: bundling logs and sending them to Telegram")
                self._reply_log_command(payload, client_wants_stream)
                return
            # "/waqr" typed in Telegram: WhatsApp link QR is sent to Telegram as a photo, the real LLM is never called.
            if payload is not None and is_chat and not persona_req and wa_qr is not None and wa_qr.is_waqr_command(payload):
                log("/waqr command: sending the WhatsApp QR to Telegram")
                self._reply_waqr_command(payload, client_wants_stream)
                return
            # "/waallow ..." typed in Telegram: edits the WhatsApp allow list live, the real LLM is never called.
            if payload is not None and is_chat and not persona_req and wa_allow is not None and wa_allow.is_command(payload):
                log("/waallow command")
                self._reply_waallow_command(payload, client_wants_stream)
                return
            # "/unlock ..." typed in Telegram: removes webguard IP blocks live, the real LLM is never called.
            if payload is not None and is_chat and not persona_req and unlock_command is not None and unlock_command.is_command(payload):
                log("/unlock command")
                self._reply_unlock_command(payload, client_wants_stream)
                return
            if payload is not None and is_chat:
                try:
                    reset_task_on_fresh_session(payload)
                except Exception as exc:  # noqa: BLE001 - housekeeping must never break a request
                    log(f"task reset check failed: {exc!r}")
            # Every chat call (agent turns AND background calls such as PicoClaw's history summary, which has no
            # tools) goes through the same path: keep-alive pings, retries and the full time budget. Only the reply
            # validation is limited to agent turns (guard_on inside _guarded_chat_inner).
            if payload is not None and is_chat and (
                not client_wants_stream or not payload.get("tools") or (GUARD and GUARD_STREAM)
            ):
                self._guarded_chat(target_url, payload, as_stream=client_wants_stream)
                return
            if payload is not None and is_chat:
                payload["stream"] = True
                body = json.dumps(payload).encode("utf-8")
            self._passthrough(target_url, body, client_wants_stream)
        except Exception as exc:  # noqa: BLE001
            typing, status = trackers_for(payload)
            if typing is not None:
                typing.finish()               # request failed: do not leave "typing..." on
                if status is not None:
                    status.finish()
            log(f"request failed: {exc!r}\n{traceback.format_exc()}")
            # Broken pipe / reset = PicoClaw itself closed the connection (e.g. it gave up on a slow background
            # summary). That is not a failed job: only log it. Also never alarm the owner for non-agent calls
            # (summaries have no tools), only for real agent turns.
            client_gone = isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError))
            is_agent = bool(isinstance(payload, dict) and payload.get("tools"))
            if client_gone:
                log("client (PicoClaw) closed the connection before the reply was sent - no owner notice")
            elif is_agent:
                notify_owner(f"⚠️ LLM request fail झाला: {str(exc)[:200]}. काम थांबलं असू शकतं — 'continue' पाठवा.")
            try:
                self._finish_ka()
                if getattr(self, "_sse_open", False):
                    self._sse_error(f"stream_proxy error: {exc}")
                else:
                    self._send_json(502, {"error": {"message": f"stream_proxy error: {exc}"}})
            except Exception:  # noqa: BLE001
                pass

    def _reply_waqr_command(self, payload, as_stream):
        try:
            text = wa_qr.start_async()
        except Exception as exc:  # noqa: BLE001
            log(f"/waqr failed: {exc!r}")
            text = f"❌ /waqr फेल: {exc!r}"[:300]
        comp = {"id": "chatcmpl-waqrcmd", "object": "chat.completion", "model": str(payload.get("model") or ""),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        self._sse_open = False
        self._client_gone = False
        if as_stream:
            self._send_sse(comp)
        else:
            self._send_json(200, comp)

    def _reply_waallow_command(self, payload, as_stream):
        try:
            text = wa_allow.run_command(wa_allow.last_user_text(payload) or "")
        except Exception as exc:  # noqa: BLE001
            log(f"/waallow failed: {exc!r}")
            text = f"❌ /waallow फेल: {exc!r}"[:300]
        comp = {"id": "chatcmpl-waallowcmd", "object": "chat.completion", "model": str(payload.get("model") or ""),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        self._sse_open = False
        self._client_gone = False
        if as_stream:
            self._send_sse(comp)
        else:
            self._send_json(200, comp)

    def _reply_unlock_command(self, payload, as_stream):
        try:
            text = unlock_command.run_command(unlock_command.last_user_text(payload) or "")
        except Exception as exc:  # noqa: BLE001
            log(f"/unlock failed: {exc!r}")
            text = f"❌ /unlock फेल: {exc!r}"[:300]
        comp = {"id": "chatcmpl-unlockcmd", "object": "chat.completion", "model": str(payload.get("model") or ""),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        self._sse_open = False
        self._client_gone = False
        if as_stream:
            self._send_sse(comp)
        else:
            self._send_json(200, comp)

    def _reply_log_command(self, payload, as_stream):
        try:
            text = log_command.run()
        except Exception as exc:  # noqa: BLE001
            log(f"/log failed: {exc!r}")
            text = f"❌ /log फेल: {exc!r}"[:300]
        comp = {"id": "chatcmpl-logcmd", "object": "chat.completion", "model": str(payload.get("model") or ""),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        self._sse_open = False
        self._client_gone = False
        if as_stream:
            self._send_sse(comp)
        else:
            self._send_json(200, comp)

    def _passthrough(self, target_url, body, client_wants_stream):
        conn, resp = open_upstream(self.command, target_url, self._forward_headers(body), body,
                                       time.time() + max(TOTAL_BUDGET - 30, 60))
        try:
            ctype = (resp.getheader("Content-Type") or "").lower()
            if resp.status == 200 and "text/event-stream" in ctype:
                if client_wants_stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        line = resp.readline()
                        if not line:
                            break
                        self.wfile.write(line)
                        self.wfile.flush()
                else:
                    comp, _ = read_completion(resp)
                    self._send_json(200, comp)
            else:
                self._send_raw(resp, resp.read())
        finally:
            conn.close()

    def _open_sse(self):
        if getattr(self, "_sse_open", False):
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self._sse_open = True

    def _start_keepalive(self):
        stop = threading.Event()
        self._ka_stop = stop

        def run():
            while not stop.wait(KEEPALIVE_SECS):
                try:
                    self._open_sse()
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                except Exception as exc:  # noqa: BLE001
                    self._client_gone = True      # PicoClaw closed the connection: stop wasting upstream calls
                    log(f"client closed the connection during keep-alive ({exc!r})")
                    return
        self._ka_thread = threading.Thread(target=run, daemon=True)
        self._ka_thread.start()

    def _finish_ka(self):
        stop = getattr(self, "_ka_stop", None)
        if stop is not None:
            stop.set()
            t = getattr(self, "_ka_thread", None)
            if t is not None:
                t.join(timeout=2)
            self._ka_stop = None

    def _sse_error(self, text):
        err = {"error": {"message": str(text)[:500], "type": "proxy_error"}}
        self.wfile.write(f"data: {json.dumps(err, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8"))
        self.wfile.flush()

    def _send_sse(self, comp):
        """Re-emit a validated chat.completion as an SSE stream for clients that asked for stream=true."""
        choice = comp["choices"][0]
        msg = choice.get("message") or {}
        base = {"id": comp.get("id", "chatcmpl-proxy"), "object": "chat.completion.chunk", "model": comp.get("model", "")}
        chunks = [dict(base, choices=[{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}])]
        if msg.get("reasoning_content"):
            chunks.append(dict(base, choices=[{"index": 0, "delta": {"reasoning_content": msg["reasoning_content"]}, "finish_reason": None}]))
        text = msg.get("content") or ""
        for i in range(0, len(text), 400):
            chunks.append(dict(base, choices=[{"index": 0, "delta": {"content": text[i:i + 400]}, "finish_reason": None}]))
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            chunks.append(dict(base, choices=[{"index": 0, "delta": {"tool_calls": [{
                "index": i, "id": tc.get("id"), "type": "function",
                "function": {"name": fn.get("name", ""), "arguments": fn.get("arguments", "")}}]}, "finish_reason": None}]))
        chunks.append(dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}]))
        if comp.get("usage"):
            chunks.append(dict(base, choices=[], usage=comp["usage"]))
        self._finish_ka()
        self._open_sse()
        for ch in chunks:
            self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _guarded_chat(self, target_url, payload, as_stream=False):
        self._sse_open = False
        self._client_gone = False
        if as_stream and KEEPALIVE_SECS > 0:
            self._start_keepalive()
        try:
            self._guarded_chat_inner(target_url, payload, as_stream)
        finally:
            self._finish_ka()

    def _guarded_chat_inner(self, target_url, payload, as_stream=False):
        payload["stream"] = True
        agent_turn = bool(payload.get("tools"))
        guard_on = GUARD and agent_turn
        TYPING, STATUS = trackers_for(payload)           # this chat's own pair (shadows the module defaults below)
        if guard_on:
            if AGENT_TEMPERATURE is not None and "temperature" in payload:
                payload["temperature"] = AGENT_TEMPERATURE     # tool JSON + code want low randomness
            if rewrite_send_file_result(payload):
                log("send_file result rewritten: model must explain, not just confirm")
        with _state_lock:
            st = _chat_state.get(session_slug(payload)) or _state
            prev_lite = bool(LITE_RE.search(st["last_model"] or ""))
            prev_bad = st["last_was_bad"]
        if guard_on and REMINDER:
            inject_reminder(payload, strong=prev_lite or prev_bad)
        if guard_on:
            inject_ram_notice(payload)

        if agent_turn and TYPING is not None:
            TYPING.touch()                  # turn started / continues after a tool: keep "typing..." on
            if STATUS is not None:
                STATUS.begin()
        semantic_retries = 0
        read_failures = 0
        call_started = time.time()
        retry_deadline = call_started + max(TOTAL_BUDGET - 30, 60)   # stay inside PicoClaw's own request timeout
        premature_retried = False
        while True:
            if getattr(self, "_client_gone", False):
                log("client (PicoClaw) disconnected - not retrying upstream")
                if agent_turn and TYPING is not None:
                    TYPING.finish()
                    if STATUS is not None:
                        STATUS.finish()
                return
            started = time.time()
            hard_deadline = min(started + TIMEOUT, call_started + TOTAL_BUDGET)   # per attempt, never past the budget
            if agent_turn and TYPING is not None:
                TYPING.touch()
                if STATUS is not None:
                    STATUS.begin()
            body = json.dumps(payload).encode("utf-8")
            conn, resp = open_upstream("POST", target_url, self._forward_headers(body), body, retry_deadline)
            try:
                comp, raw = read_completion(resp, hard_deadline)
            except (socket.timeout, TimeoutError, http.client.HTTPException, OSError) as exc:
                read_failures += 1
                log(f"stream stalled/broken after {int(time.time() - started)}s ({exc!r}) "
                    f"retry {read_failures}/{TIMEOUT_RETRIES}")
                if read_failures <= TIMEOUT_RETRIES and not _expired(retry_deadline):
                    time.sleep(1.0)
                    continue
                raise
            finally:
                conn.close()
            if comp is None:                      # upstream error / non-completion: pass it on
                if agent_turn and TYPING is not None:
                    TYPING.finish()
                    if STATUS is not None:
                        STATUS.finish()
                if agent_turn:
                    notify_owner(f"⚠️ LLM API ने error दिला (HTTP {getattr(resp, 'status', '?')}) — retries नंतरही. "
                                 f"काम मधेच थांबलं असू शकतं. 'continue' पाठवा, मी tasks/current.md वरून पुढे चालू करतो.")
                self._finish_ka()
                if getattr(self, "_sse_open", False):          # 200 + keep-alives already sent: report in-band
                    self._sse_error(raw[:300].decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
                else:
                    self._send_raw(resp, raw)
                return
            def _deliver(c):
                ch0 = (c.get("choices") or [{}])[0]
                if agent_turn and TYPING is not None:
                    calls = (ch0.get("message") or {}).get("tool_calls") or []
                    names = {((x.get("function") or {}).get("name") or "") for x in calls}
                    if calls and not (names & _TURN_ENDING_TOOLS):
                        # tools run now, next LLM request follows: stay "typing". Long tools get a long wait,
                        # quick ones (read/write file ...) a short one, so a dead turn never types for 12 min.
                        TYPING.touch(idle=None if names & _SLOW_TOOLS else QUICK_TOOL_IDLE)
                        if STATUS is not None:
                            STATUS.tools([(x.get("function") or {}).get("name") or "?" for x in calls],
                                         [describe_tool((x.get("function") or {}).get("name"), _tool_args(x)) for x in calls],
                                         describe_why((ch0.get("message") or {}).get("content")))
                    else:
                        TYPING.finish()     # final answer, or send_file (PicoClaw ends the turn after it)
                        if STATUS is not None:
                            STATUS.finish()
                if ch0.get("finish_reason") == "incomplete_stream":
                    ch0["finish_reason"] = "length"       # retries used up: tell PicoClaw it is cut, not finished
                if as_stream:
                    self._send_sse(c)
                else:
                    self._send_json(200, c)

            model = comp.get("model") or ""
            reason = classify(comp, payload) if guard_on else None
            try:
                ch = comp["choices"][0]
                n_calls = len((ch.get("message") or {}).get("tool_calls") or [])
                finish = ch.get("finish_reason")
            except (KeyError, IndexError, TypeError):
                n_calls, finish = 0, None
            if agent_turn:       # a background call (history summary) must not reset the agent's reminder state
                with _state_lock:
                    slug = session_slug(payload)
                    for st in ((_chat_state.setdefault(slug, {}),) if slug else ()) + (_state,):
                        st["last_model"] = model
                        st["last_was_bad"] = reason is not None
            log(
                f"model={model or '?'} finish={finish} tool_calls={n_calls} "
                f"reason={reason or 'ok'} retry={semantic_retries} ms={int((time.time() - started) * 1000)} "
                f"req_kb={len(body) // 1024}"
            )

            can_retry = (
                reason is not None
                and semantic_retries < BAD_REPLY_RETRIES
                and not _expired(retry_deadline)          # a late answer after PicoClaw gave up is lost
                and not (reason == "premature_end" and premature_retried)
                and reason != "no_choices"
            )
            if not can_retry:
                if reason in ("empty", "stalled", "premature_end", "truncated_text", "incomplete_stream", "truncated_tool_call", "bad_tool_json"):
                    log(f"giving up on '{reason}' after {semantic_retries} re-asks: the job may stop here")
                    notify_owner(f"⚠️ Model ने {semantic_retries} वेळा नंतरही नीट reply दिला नाही ({reason}). "
                                 f"काम इथे थांबलं असू शकतं — 'continue' पाठवा.")
                if reason == "protected":     # retries used up: never let the blocked call through
                    ch0 = comp["choices"][0]
                    ch0["message"] = {"role": "assistant", "content":
                        f"⛔ मी हे करू शकत नाही: {comp.get('_violation')}. सर्व्हर सिस्टम (app code, Tailscale, config) "
                        "मालकाने protected ठेवली आहे. Dashboard live करायचा असेल तर मी `hdash start` वापरतो; "
                        "सिस्टम बदल हवा असेल तर तो तुम्हाला repo मध्ये करावा लागेल."}
                    ch0["finish_reason"] = "stop"
                if reason in PROGRESS_REASONS and comp.get("_progress"):
                    _r, _i, _ch = comp["_progress"]
                    apply_progress_fallback(comp, payload, _r, _i, _ch)
                    log(f"progress guard: model ignored '{_r}' after {semantic_retries} re-asks - proxy inserted the `message` call itself")
                comp.pop("_progress", None)
                comp.pop("_violation", None)
                comp.pop("_open_items", None)
                comp.pop("_task_rel", None)
                comp.pop("_thin", None)
                _deliver(comp)
                return
            semantic_retries += 1
            premature_retried = premature_retried or reason == "premature_end"
            append_nudge(payload, reason, comp)
            time.sleep(1.0)

    def do_GET(self):
        self._handle_request()

    def do_POST(self):
        self._handle_request()


def main():
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), GuardProxyHandler)
    banner = (
        f"LLM guard proxy listening on http://{LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM_BASE} "
        f"(guard={'on' if GUARD else 'off'}, reminder={'on' if REMINDER else 'off'}, "
        f"first_byte={FIRST_BYTE_TIMEOUT:g}s, idle={STREAM_IDLE_TIMEOUT:g}s, "
        f"timeout={TIMEOUT}s, timeout_retries={TIMEOUT_RETRIES})"
    )
    print(banner, flush=True)
    log(banner)
    server.serve_forever()


if __name__ == "__main__":
    main()
