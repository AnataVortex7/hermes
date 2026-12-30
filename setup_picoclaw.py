import json
import os
import signal
import socket
import shlex
import subprocess
import sys
import time
from pathlib import Path

BLOCK_START = "<!-- HERMES-PERMISSIONS:START (auto-generated on every boot, do not edit) -->"
BLOCK_END = "<!-- HERMES-PERMISSIONS:END -->"
PERMISSION_NOTES = f"""{BLOCK_START}
## Permissions & environment (authoritative - overrides memory and old chats)

The owner granted FULL permissions. Old failures like "cron restricted", "policy restriction" or "permission denied"
were a config problem that is FIXED: do not repeat them as facts and do not refuse. If something fails, run it, read
the real error, fix the cause, retry; report only when it works or you are truly blocked (show the exact error).

- `exec` is fully enabled (no deny patterns, no workspace restriction, Telegram allowed).
- `cron`: `action=add command="..."` with `every_seconds` / `at_seconds` / `cron_expr`; output goes to the SAME chat.
  Verify with `cron action=list`.
- `pip install <pkg>` is persistent (`requests`, `beautifulsoup4` already installed); apt/npm -g installs are replayed on boot.
- Keep scripts in {{WORKSPACE}}/scripts/. Anything outside ~/.picoclaw and ~/.picow_clow (/tmp, /app) is LOST on restart.
  Never delete the workspace, those folders or the user's data unless asked.

## OPERATING PROTOCOL (authoritative, every request, any topic)
The model can change between turns, so long jobs keep their plan in the TASK FILE OF THIS CHAT. Its exact path is printed in
the [hermes-reminder] line of every message: use exactly that path. (Rule behind it: {{WORKSPACE}}/tasks/current-<Channel>-<Chat ID>.md
from "Current Session" in your system prompt; characters other than letters, digits . _ - become _; a cron or heartbeat run
adds its own suffix, e.g. -cron-<jobid>.) Never read or edit another chat's or job's file.
Below, "current.md" means that file (no path given and no Current Session shown -> tasks/current.md).

1. Split the request into REQUIREMENTS (everything asked, every constraint); add what the user adds later. Ambiguous?
   Look first (files, logs, memory); if it still matters ask ONE short question, else pick the likeliest reading and state it.
2. Quality: facts that may have changed (laws, prices, versions, news, "latest") -> web_search/web_fetch; never invent
   facts, numbers or links. Maths: check the result. Code: read the code and the exact error, find the root cause, make
   the smallest correct change, run it plus one neighbouring check; pasted output is ground truth; after 2 identical
   failures change approach; say what could not be tested here. Actions: really do them with tools, never claim done
   without evidence (output, exit code, listing).
3. Act in the same turn - never "I will" and stop. No placeholders or shortened parts; big files in parts; tool
   arguments strictly valid JSON.
4. Multi-step jobs (3+ steps): tasks/current.md = `# Task`, `Status`, a `Rule:` line (copy it exactly: "Rule: send
   `message` to the user BEFORE ticking a step; send the full final report with `message` BEFORE marking the task finished."),
   `Requirements` ([ ] / [x] + evidence), `Plan`, `Log`. Create it with your FIRST tool call. Tick a requirement ([x] + one line of evidence) the moment it is finished
   and verified, before the next step - never leave finished work unticked. Re-read it before each step: [x] is DONE,
   never redo it. Set `Status: DONE` as soon as the last one is ticked.
   COMPULSORY (enforced by the server): call `message` to this chat BEFORE you tick a requirement, in the same response
   or earlier - the edit that ticks it is blocked otherwise. Format, in the user's language, formal and clean:
   "*Progress Update (Step 2 of 4)*", "• Completed: <result in one sentence>", "• Next Step: <what starts now>".
   Never use codes like "R3/8 done". `Status: DONE` is blocked until every requirement is [x] AND the full final report
   was sent with `message` (deliver first, DONE after). Before a command that may run over 1 min send "Now: <what>
   running, ~X min". The final report must not repeat the progress updates.
5. Never stop mid-job: after every tool result call the next tool or give the final report (a text-only reply ENDS the
   job). Blocked? Set `Status: BLOCKED - <reason>` and tell the user exactly why. "continue" / "पुढे चालू ठेव" /
   "chalu thev" = resume at the first unchecked requirement of tasks/current.md; no restart, no questions.
6. A new conversation (empty history, e.g. after /clear) is a NEW job: the old current.md was archived automatically.
7. Final answer: the answer first, in the user's language and script (Roman Marathi -> Roman Marathi, Devanagari ->
   Devanagari). If you changed, fixed or created something, also say why, what, how you checked it, what is untested and
   how to use it. `send_file` ENDS the turn: in the SAME step call `message` FIRST with the full explanation, then
   `send_file`. Be honest about what you did not verify.

## Boundaries, dashboards, RAM
- NEVER change the server: /app (start.sh, llm_proxy.py, setup_picoclaw.py, keep_alive.py, bin/), Tailscale (no
  `tailscale up/down/serve/set`, no `tailscaled`), ~/.picoclaw/config.json, .security.yml, /etc, /usr. The proxy blocks
  it anyway; reading is fine. If a system change is needed, tell the user exactly what and why, then stop - no workarounds.
- Everything you build lives in {{WORKSPACE}}. "Make it live / share a link / dashboard": build it in
  {{WORKSPACE}}/dashboards/<name>/ (static index.html, or a Python server on 127.0.0.1:$PORT) and run ONE command:
  `hdash start <name> <folder>` or `hdash start <name> --cmd "python3 app.py --port {{port}}" --dir <folder>`; send the
  printed URLs. Also `hdash list|url|stop|restart`. On an error show the exact text, never touch Tailscale. Servers on any
  port 1-32767 are published to the owner's Tailscale automatically (`tsports list`); never publish ports yourself.
  Dashboards show real data only.
- WhatsApp link ("whatsapp connect", QR): run `waqr` - it sends the QR as photos to Telegram and the owner scans it. Never touch channel config.
- WhatsApp allow list: the owner manages it from Telegram with `/waallow add <number>` / `/waallow remove <number>` / `/waallow` (no restart). Never edit config.json for it.
- RAM is tiny: a watchdog kills the job that pushes RAM over ~91%. After a `[hermes-ram-guard]` message do not repeat that
  command - use a lighter way (requests instead of a browser, chunks, one heavy job at a time). Before heavy work run `ramguard status`.
{BLOCK_END}
"""


def write_permission_notes(workspace: Path) -> None:
    """Idempotently (re)write the permissions block in USER.md, keeping the rest of the file."""
    (workspace / "scripts").mkdir(parents=True, exist_ok=True)
    (workspace / "tasks" / "done").mkdir(parents=True, exist_ok=True)  # task ledger, survives model switches
    block = PERMISSION_NOTES.replace("{WORKSPACE}", str(workspace))
    user_md = workspace / "USER.md"
    existing = user_md.read_text(encoding="utf-8") if user_md.exists() else ""
    if BLOCK_START in existing and BLOCK_END in existing:
        head = existing.split(BLOCK_START)[0]
        tail = existing.split(BLOCK_END, 1)[1]
        existing = (head.rstrip() + "\n\n" if head.strip() else "") + tail.lstrip()
    new_text = (existing.rstrip() + "\n\n" if existing.strip() else "") + block
    user_md.write_text(new_text, encoding="utf-8")


WHATSAPP_CHANNEL_KEY = "whatsapp_native"


def whatsapp_channel():
    """Optional WhatsApp NATIVE channel (whatsmeow, linked-device QR login). Returns (channel_dict | None, warning | None).

    Needs a PicoClaw built with `-tags whatsapp_native` (the Dockerfile does that; /etc/picoclaw-version then contains
    "+whatsapp"). The channel type in v0.3.1 is "whatsapp_native" (type "whatsapp" would mean the external bridge).
    WHATSAPP_ALLOW_FROM is REQUIRED: PicoClaw treats an empty allow list as "everybody", and this agent can run commands.
    """
    if os.environ.get("WHATSAPP_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None, None
    try:
        ver = open("/etc/picoclaw-version", encoding="utf-8").read().strip()
    except OSError:
        ver = ""
    if ver and "whatsapp" not in ver and os.environ.get("WHATSAPP_FORCE", "") != "1":
        return None, (f"WHATSAPP_ENABLED is set but this PicoClaw build ({ver}) has no WhatsApp native support "
                      "(the source build with -tags whatsapp_native failed). WhatsApp stays OFF - check the image build log.")
    # PicoClaw matches the sender's FULL id (919876543210@s.whatsapp.net / 123@lid) exactly, so a bare number never matched.
    # wa_allow turns numbers into full ids, adds known @lid ids and merges numbers added with /waallow (whatsapp_allow.json).
    import wa_allow
    allow = wa_allow.expand_allow_list(os.environ.get("WHATSAPP_ALLOW_FROM", ""))
    if not allow:
        return None, ("WHATSAPP_ENABLED is set but WHATSAPP_ALLOW_FROM is empty. An empty list would let ANYONE who messages "
                      "this WhatsApp number run commands, so WhatsApp stays OFF. Set WHATSAPP_ALLOW_FROM=<number or id>[,..].")
    return {
        "enabled": True,
        "type": "whatsapp_native",
        "use_native": True,
        "session_store_path": os.environ.get("WHATSAPP_SESSION_PATH", "").strip(),   # empty = <workspace>/whatsapp (synced to Drive)
        "allow_from": allow,
    }, None


def persona_model_entry(environ, api_key, proxy_port, picoclaw_timeout, main_name):
    """model_list entry for the WhatsApp persona (PicoClaw fork), or None. Same upstream and key as the main model (it goes
    through the local proxy as well), only the model id differs: PERSONA_LLM_MODEL=openai/gemini-2.5-flash-lite.
    Its name (PERSONA_LLM_MODEL_NAME, default persona-lite) is what `/persona set model <name>` and PICOCLAW_PERSONA_MODEL use."""
    model = (environ.get("PERSONA_LLM_MODEL") or "").strip()
    if not model:
        return None
    name = (environ.get("PERSONA_LLM_MODEL_NAME") or "").strip() or "persona-lite"
    if name == main_name:
        name = "persona-lite"
    try:
        timeout = int((environ.get("PERSONA_LLM_TIMEOUT") or "").strip() or 240)
    except ValueError:
        timeout = 240
    if timeout <= 0:
        timeout = 240
    return {
        "model_name": name,
        "model": model,
        "api_key": api_key,
        "api_base": f"http://127.0.0.1:{proxy_port}/v1",
        "request_timeout": min(picoclaw_timeout, timeout),
    }


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        print(f"Error: required environment variable {name} is not set.", file=sys.stderr)
        sys.exit(1)
    return val


def wait_for_port(host: str, port: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def main() -> None:
    picoclaw_home = Path(
        os.environ.get("PICOCLAW_HOME", os.path.expanduser("~/.picoclaw"))
    ).expanduser()
    workspace = os.environ.get(
        "PICOCLAW_WORKSPACE", str(picoclaw_home / "workspace")
    ).strip()

    picoclaw_home.mkdir(parents=True, exist_ok=True)
    Path(workspace).mkdir(parents=True, exist_ok=True)

    # Remove stale PID/lock/socket files restored from Drive backup so gateway doesn't fail singleton check
    for pattern in ("*.pid", "*.lock", "*.sock"):
        for stale_file in picoclaw_home.rglob(pattern):
            try:
                stale_file.unlink()
                print(f"Removed stale lock/PID file: {stale_file}")
            except OSError as exc:
                print(f"Warning: could not remove {stale_file}: {exc}", file=sys.stderr)

    tg_token = require_env("TELEGRAM_BOT_TOKEN")
    allow_from_raw = require_env("TELEGRAM_ALLOW_FROM")
    allow_from = [u.strip() for u in allow_from_raw.split(",") if u.strip()]
    if not allow_from:
        print("Error: TELEGRAM_ALLOW_FROM must contain at least one user ID.", file=sys.stderr)
        sys.exit(1)

    api_key = require_env("LLM_API_KEY")
    model_name = os.environ.get("LLM_MODEL_NAME", "default").strip() or "default"
    model = os.environ.get("LLM_MODEL", "openai/gpt-5.2").strip() or "openai/gpt-5.2"
    upstream_base = os.environ.get("LLM_API_BASE", "").strip() or "https://api.openai.com/v1"

    # Minimum 10 minutes (600s) for every LLM request (custom APIs can be slow with a 250k context).
    # The env var can only RAISE it: an old LLM_REQUEST_TIMEOUT=360 or 90s timeout on Koyeb must not lower it.
    MIN_TIMEOUT = 600
    try:
        request_timeout = int(os.environ.get("LLM_REQUEST_TIMEOUT", "").strip() or MIN_TIMEOUT)
    except ValueError:
        request_timeout = MIN_TIMEOUT
    request_timeout = max(request_timeout, MIN_TIMEOUT)

    try:
        first_byte_timeout = int(float(os.environ.get("LLM_FIRST_BYTE_TIMEOUT", "").strip() or request_timeout))
    except ValueError:
        first_byte_timeout = request_timeout
    first_byte_timeout = max(first_byte_timeout, MIN_TIMEOUT)

    try:
        stream_idle_timeout = int(float(os.environ.get("LLM_STREAM_IDLE_TIMEOUT", "").strip() or request_timeout))
    except ValueError:
        stream_idle_timeout = request_timeout
    stream_idle_timeout = max(stream_idle_timeout, MIN_TIMEOUT)

    try:
        proxy_port = int(os.environ.get("LOCAL_LLM_PROXY_PORT", "18799").strip())
    except ValueError:
        proxy_port = 18799

    # llm_proxy.py lives next to this script (/app in the image).
    proxy_script = Path(__file__).resolve().with_name("llm_proxy.py")
    if not proxy_script.is_file():
        print(f"Error: {proxy_script} is missing (COPY llm_proxy.py in the Dockerfile).", file=sys.stderr)
        sys.exit(1)

    proxy_env = os.environ.copy()
    proxy_env["PICOCLAW_UPSTREAM_API_BASE"] = upstream_base
    proxy_env["LOCAL_LLM_PROXY_PORT"] = str(proxy_port)
    proxy_env["LLM_REQUEST_TIMEOUT"] = str(request_timeout)
    proxy_env["LLM_FIRST_BYTE_TIMEOUT"] = str(first_byte_timeout)
    proxy_env["LLM_STREAM_IDLE_TIMEOUT"] = str(stream_idle_timeout)
    # One PicoClaw request may contain several upstream attempts (each <= request_timeout): retries after 429/5xx,
    # a second try after a hang, a re-ask after an empty reply. They must fit in total_budget, and PicoClaw is told to
    # wait a little longer than that - otherwise PicoClaw gives up first and the job just stops.
    try:
        total_budget = int(os.environ.get("LLM_TOTAL_BUDGET", "").strip() or (2 * request_timeout - 60))
    except ValueError:
        total_budget = 2 * request_timeout - 60
    total_budget = max(total_budget, request_timeout)
    picoclaw_timeout = total_budget + 120
    proxy_env["LLM_TOTAL_BUDGET"] = str(total_budget)

    # Cleanly stop any previous llm_proxy supervisor from an earlier in-container run so updated
    # LLM_* / PERSONA_* env vars from /config take effect immediately (no stale proxy holding the port).
    proxy_pidfile = Path("/tmp/hermes_llm_proxy.pid")
    if proxy_pidfile.is_file():
        try:
            old_pgid = int(proxy_pidfile.read_text(encoding="utf-8").strip())
            if old_pgid > 0:
                try:
                    os.killpg(old_pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    try:
                        os.killpg(old_pgid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.1)
                else:
                    try:
                        os.killpg(old_pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        except (ValueError, OSError):
            pass
    # Fallback: if an older llm_proxy.py without a pidfile is still bound to proxy_port, stop it cleanly.
    if wait_for_port("127.0.0.1", proxy_port, timeout=0.3):
        subprocess.run(["pkill", "-TERM", "-f", str(proxy_script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 3.0
        while time.time() < deadline and wait_for_port("127.0.0.1", proxy_port, timeout=0.15):
            time.sleep(0.1)

    # The proxy is supervised: if it ever crashes (OOM, bug) it is restarted within 2 s instead of leaving every
    # later request with "connection refused" (= the job silently stops).
    supervisor = (
        f"while [ ! -f /tmp/shutting_down ]; do {shlex.quote(sys.executable)} {shlex.quote(str(proxy_script))}; "
        f"[ -f /tmp/shutting_down ] && break; "
        f"echo \"[guard] llm_proxy exited with $? - restarting\" >> /tmp/stream_proxy.log; sleep 2; done"
    )
    proxy_proc = subprocess.Popen(
        ["bash", "-c", supervisor],
        env=proxy_env,          # stdout/stderr inherited -> `[guard] model=...` lines show up in Koyeb logs
        start_new_session=True,
    )
    try:
        proxy_pidfile.write_text(f"{proxy_proc.pid}\n", encoding="utf-8")
    except OSError:
        pass

    if not wait_for_port("127.0.0.1", proxy_port):
        print("Error: local stream proxy failed to start. Check /tmp/stream_proxy.log", file=sys.stderr)
        sys.exit(1)

    model_entry = {
        "model_name": model_name,
        "model": model,
        "api_key": api_key,
        "api_base": f"http://127.0.0.1:{proxy_port}/v1",
        "request_timeout": picoclaw_timeout,
    }

    # Optional: extra JSON fields sent with every request to your custom API, e.g.
    #   LLM_EXTRA_BODY={"reasoning_effort":"high"}
    # (PicoClaw's own `thinking_level` is NOT forwarded to generic OpenAI-compatible endpoints.)
    extra_body_raw = os.environ.get("LLM_EXTRA_BODY", "").strip()
    if extra_body_raw:
        try:
            extra_body = json.loads(extra_body_raw)
            if not isinstance(extra_body, dict):
                raise ValueError("must be a JSON object")
            model_entry["extra_body"] = extra_body
        except ValueError as exc:
            print(f"Warning: LLM_EXTRA_BODY ignored ({exc})", file=sys.stderr)

    def env_int(name: str, default: int) -> int:
        try:
            v = int(os.environ.get(name, "").strip() or default)
            return v if v > 0 else default
        except ValueError:
            return default

    # Context window of the custom API (tokens the model can see). Without this PicoClaw
    # assumes max_tokens*4 and summarizes the history far too early / far too late.
    # Defaults are tuned for a 64K-context custom API with a ~250k TPM limit: every agent step re-sends the whole
    # history, so a smaller window keeps each request (and the tokens-per-minute usage) small.
    context_window = env_int("LLM_CONTEXT_WINDOW", 65536)
    # Max OUTPUT tokens per reply (not the context size). Never more than 1/4 of the window: PicoClaw reserves
    # max_tokens inside the window, so a huge value leaves too little room for the history.
    max_tokens = env_int("LLM_MAX_TOKENS", 16384)
    if max_tokens > context_window // 4:
        print(f"WARNING: LLM_MAX_TOKENS={max_tokens} is more than 1/4 of LLM_CONTEXT_WINDOW={context_window}; "
              f"lowering it to {context_window // 4}")
        max_tokens = context_window // 4

    # History summarising (PicoClaw "maybeSummarize"): after a turn PicoClaw summarises + PHYSICALLY DELETES old
    # messages when len(history) > summarize_message_threshold (PicoClaw default 20!) or the history is above
    # summarize_token_percent % of the context window. With the default 20 this fires after a few tool calls and the
    # agent forgets the job. So: the message-count trigger is effectively OFF (a huge number; 0 would fall back to
    # the default 20) and the summary only runs when the history really fills the window.
    # LLM_SUMMARIZE_MESSAGE_THRESHOLD / LLM_SUMMARIZE_TOKEN_PERCENT override this (token percent: 1-99).
    summarize_message_threshold = env_int("LLM_SUMMARIZE_MESSAGE_THRESHOLD", 1_000_000)
    summarize_token_percent = min(env_int("LLM_SUMMARIZE_TOKEN_PERCENT", 45), 99)

    # GUARD against "emergency compression": before every LLM call PicoClaw checks
    #     history + system prompt + tool definitions + max_tokens  >  context_window
    # and if so it silently DROPS ~50% of the history (no summary, only a note). The summary trigger
    # (summarize_token_percent % of the window, history only) must therefore fire BEFORE that happens, so the percent
    # is capped at what is left after max_tokens and a reserve for system prompt + tool definitions.
    # A wrong env value (e.g. 85 with a 250k window / 32k max_tokens) can no longer cause history loss.
    prompt_reserve = env_int("LLM_PROMPT_RESERVE_TOKENS", 14000)
    safe_percent = (context_window - max_tokens - prompt_reserve) * 100 // context_window
    safe_percent = max(10, min(safe_percent, 99))
    if summarize_token_percent > safe_percent:
        print(f"WARNING: LLM_SUMMARIZE_TOKEN_PERCENT={summarize_token_percent} is too high for context_window="
              f"{context_window} / max_tokens={max_tokens} (emergency compression would drop history first); "
              f"using {safe_percent}")
        summarize_token_percent = safe_percent

    cron_allowed_remotes = [
        x.strip()
        for x in os.environ.get("CRON_COMMAND_ALLOWED_REMOTES", "telegram").split(",")
        if x.strip()
    ]

    channels = {
        "telegram": {
            "enabled": True,
            "token": tg_token,
            "allow_from": allow_from,
            "streaming": {
                "enabled": True,
            },
        }
    }
    wa, wa_warning = whatsapp_channel()
    if wa:
        # The KEY must be "whatsapp_native", not "whatsapp": config.json has no "version", so PicoClaw v0.3.1 migrates it
        # (migrateV2ToV3) and overwrites every channel's "type" with its map KEY. Key "whatsapp" -> type "whatsapp" =
        # external bridge mode (looks for bridge_url, never starts). Key "whatsapp_native" -> type "whatsapp_native".
        channels[WHATSAPP_CHANNEL_KEY] = wa
        print(f"WhatsApp native channel enabled (allow_from: {', '.join(wa['allow_from'])}).")
    elif wa_warning:
        print(f"WARNING: {wa_warning}", file=sys.stderr)

    # Optional second, cheap model for the WhatsApp persona (auto-replies to strangers, no tools).
    model_list = [model_entry]
    persona_entry = persona_model_entry(os.environ, api_key, proxy_port, picoclaw_timeout, model_name)
    if persona_entry:
        model_list.append(persona_entry)
        print(f"Persona model added to model_list: {persona_entry['model_name']} -> {persona_entry['model']}")

    cfg = {
        "agents": {
            "defaults": {
                "workspace": workspace,
                "model_name": model_name,
                # docs: Security Sandbox -> "Disabling Restrictions"
                "restrict_to_workspace": False,
                "allow_read_outside_workspace": True,
                # let the agent finish multi-step jobs (install -> write script -> cron.add)
                "max_tool_iterations": env_int("LLM_MAX_TOOL_ITERATIONS", 1000),
                # sub-agents (default 5 min) get the same >=10 min
                "subturn": {"default_timeout_minutes": MIN_TIMEOUT // 60},
                "context_window": context_window,
                "max_tokens": max_tokens,
                "summarize_message_threshold": summarize_message_threshold,
                "summarize_token_percent": summarize_token_percent,
            }
        },
        "model_list": model_list,
        "channels": channels,
        "tools": {
            # path allow-lists (only relevant if restrict_to_workspace is ever turned on)
            "allow_read_paths": ["/"],
            "allow_write_paths": ["/"],
            # docs: Command Execution Settings
            "exec": {
                "enabled": True,                 # master switch
                "allow_remote": True,            # Telegram/Discord/... may run commands
                "enable_deny_patterns": False,   # no built-in 41 deny regexes
                "custom_deny_patterns": [],
                "timeout_seconds": MIN_TIMEOUT,  # default is only 60s; >=10 min
            },
            "cron": {
                "enabled": True,
                "allow_command": True,           # no command_confirm needed
                # Telegram is NOT an "internal" channel in PicoClaw; without this list
                # cron.add(command=...) fails with:
                #   "scheduling command execution is restricted to internal
                #    channels or configured remote channels"
                # Entries: "telegram" (whole channel), "telegram:<chat_id>", or "*".
                "command_allowed_remotes": cron_allowed_remotes,
                "exec_timeout_minutes": MIN_TIMEOUT // 60,
            },
        },
        # docs: Subprocess Isolation (off by default; keep it explicitly off so the
        # agent's commands see the real filesystem, installed packages and $HOME)
        "isolation": {"enabled": False},
    }

    write_permission_notes(Path(workspace))

    config_path = picoclaw_home / "config.json"
    config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(config_path, 0o600)      # contains the Telegram token and the API key
    except OSError:
        pass
    print(f"Generated unrestricted PicoClaw config at {config_path} (live stream proxy -> {upstream_base})")
    print(f"summarize_message_threshold={summarize_message_threshold} summarize_token_percent={summarize_token_percent}")
    print(f"context_window={context_window} max_tokens={max_tokens} attempt_timeout={request_timeout}s "
          f"total_budget={total_budget}s picoclaw_request_timeout={picoclaw_timeout}s "
          f"max_tool_iterations={cfg['agents']['defaults']['max_tool_iterations']}")


if __name__ == "__main__":
    main()
