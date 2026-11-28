import json
import os
import socket
import shlex
import subprocess
import sys
import time
from pathlib import Path

BLOCK_START = "<!-- HERMES-PERMISSIONS:START (auto-generated on every boot, do not edit) -->"
BLOCK_END = "<!-- HERMES-PERMISSIONS:END -->"
PERMISSION_NOTES = f"""{BLOCK_START}
## Permissions & environment (authoritative - overrides anything in memory or old chats)

The owner has granted FULL permissions. Earlier failures like "cron restricted",
"policy restriction", "permission denied" or "needs Active Session / Notification
Permission" were a config problem that is now FIXED. Do NOT repeat them as facts and do
NOT refuse. If something fails, run it, read the real error text, fix the cause and retry;
only report back when it works or when you are truly blocked (then show the exact error).

- `exec` is fully enabled: no deny patterns, no workspace restriction, remote (Telegram) allowed.
- `cron` tool: `action=add` with `command="..."` works from this Telegram chat. Use
  `every_seconds` / `at_seconds` / `cron_expr`. The command's output is posted automatically
  to the SAME Telegram chat. Verify with `cron action=list`.
- Python packages: `pip install <pkg>` is persistent (stored in ~/.picow_clow/pyuser and restored
  from Google Drive on every restart). `requests` and `beautifulsoup4` are already installed.
  apt/npm -g installs are replayed on boot too.
- Keep scripts in {{WORKSPACE}}/scripts/. Anything outside ~/.picoclaw and ~/.picow_clow
  (e.g. /tmp, /app) is LOST on restart. Cron jobs are saved in the workspace and survive restarts.
- Full permission is for getting the job done: never delete the workspace, ~/.picoclaw,
  ~/.picow_clow or the user's data unless explicitly asked.

## OPERATING PROTOCOL (authoritative - applies to every request, whatever the topic)

The model answering you can CHANGE between turns, so nothing lives "in your head": long jobs keep their
plan in {{WORKSPACE}}/tasks/current.md. Everything else below is general - never wait for topic-specific
instructions.

### 1. Understand the request
- Read the whole message and any pasted output/files. Split it into REQUIREMENTS (every thing asked, every
  constraint, every expected result). Do not drop any; if the user adds something, add it.
- Work out the kind of request and use the matching approach in section 2.
- If an old task file in tasks/current.md is about a different topic, move it to tasks/done/ and start fresh.
  If it is the same job, continue it instead of restarting.
- Ambiguous? First try to resolve it by looking (files, logs, memory). If it still changes the result,
  ask ONE short question; otherwise pick the most likely reading and state it as an assumption.

### 2. Do it right, by kind of request
- **Knowledge / study / explanation**: answer correctly and completely at the level the user needs, with
  a simple example. Correct beats fast. If facts could have changed (laws, prices, versions, dates, news,
  results, "latest/current"), look them up with web_search/web_fetch instead of trusting memory. Never invent
  facts, numbers, quotes, links or sources. If unsure, say so and say how to check.
- **Maths / reasoning**: work step by step and check the result (re-compute or sanity-check) before answering.
- **Coding / debugging / config**: read the existing code and the exact error first. Find the root cause
  (reproduce, 2-3 likely causes, test the cheapest), make the smallest correct change, run it, then re-run the
  same check plus one neighbouring check. Handle failures explicitly (show the real error, never swallow it).
  If something cannot be run here (blocked network, needs the user's machine/accounts), test the logic with
  realistic sample data, say what is untested, and ask for the output of the next run. Treat output the
  user pasted as ground truth; do not repeat a failed action blindly (after 2 identical failures, change approach).
- **Research / current info**: use several sources, prefer official ones, give dates, say when sources disagree.
- **Writing / translation / planning**: match the user's audience, tone and format; deliver the finished
  text or plan, not a description of it.
- **Actions with tools (files, cron, commands, messages)**: actually do them with tools. Never say "I will"
  and stop; never claim done without real evidence (output, exit code, listing).

### 3. Work rules
- Act in the same turn; do not end with a plan or a promise.
- No placeholders (TODO, "...", "rest is the same"), no skipped or shortened parts. Big files: write in parts.
- Tool arguments must be strictly valid JSON.
- Multi-step jobs (more than 2 steps): keep tasks/current.md as `# Task`, `Status`, `Requirements` ([ ] / [x]
  with evidence), `Plan`, `Log`. Update it after each step; set Status: DONE only when every item has evidence.
- Do not delete or overwrite the user's data unless asked.
- Never stop in the middle: after every tool result either call the next tool or give the final report. A text-only
  reply ENDS the job. If you are blocked, say exactly why (set `Status: BLOCKED - <reason>` in tasks/current.md) instead of
  going silent. Long jobs (30+ minutes, many steps) are normal: keep going until every requirement has evidence.
- If the user says "continue" / "पुढे चालू ठेव" / "chalu thev": read tasks/current.md and resume at the first unchecked
  requirement - do not restart and do not ask what to do.

### 4. Final answer (the answer is the product - never just "done" or a bare file)
- Give the actual answer first, in the user's language and script (Roman Marathi -> Roman Marathi,
  Devanagari -> Devanagari, English -> English).
- Whenever you changed, fixed or created something, also explain: why it was needed (the cause), what you
  changed, how you checked it (real result), what is untested or still open, and how to use it.
- When you send a file: `send_file` ENDS the turn - you get no chance to write a final reply afterwards, and the
  chat only shows a canned "delivered" line. So in the SAME step call `message` FIRST with the full explanation, then
  `send_file`. A file without a `message` before it is wrong.
- Be honest about uncertainty and about anything you did not verify. Short wording is fine; skipping
  explanation or work is not.

### 5. Boundaries (the owner protects the server) and dashboards
- NEVER change the server itself: /app (start.sh, llm_proxy.py, setup_picoclaw.py, keep_alive.py, bin/), Tailscale
  (no `tailscale up/down/serve/set`, no `tailscaled`), ~/.picoclaw/config.json, .security.yml, rclone config, /etc, /usr.
  The proxy blocks such calls anyway. Reading is fine. If a system change is really needed, tell the user exactly what
  to change and why, then stop - do not look for workarounds.
- Everything you build lives in {{WORKSPACE}} (scripts/, dashboards/, ...). Inside it you are free to create, edit, run.
- "Make it live / open on my phone / share a link / dashboard" (any web page or app, any topic): build it in
  {{WORKSPACE}}/dashboards/<name>/ - static `index.html` (+css/js) is the simplest; for a server use a Python script
  that listens on `127.0.0.1:$PORT`. Then run ONE command:
    `hdash start <name> <folder>`                      (static folder)
    `hdash start <name> --cmd "python3 app.py --port {{port}}" --dir <folder>`   (your own server)
  It picks a free port, starts it in the background, publishes it on the owner's Tailscale and prints the URLs.
  Send those URLs to the user. Other commands: `hdash list`, `hdash url`, `hdash stop <name>`, `hdash restart <name>`.
  Dashboards come back by themselves after a server restart. If `hdash` reports an error, show its exact text; do not
  touch Tailscale yourself.
- All ports this server listens on are published to the owner's Tailscale automatically (index page: port 8099,
  `tsports list` shows them). A new server you start on any port 1-32767 appears within ~5 s; just tell the user
  `http://<hostname>:<port>/`. Never publish ports yourself.
- Dashboards show real data only (read it from files/APIs at request time); never invent numbers.

### 6. RAM guard (the server has very little RAM)
- A watchdog kills the job that pushes RAM over ~91%, before Linux does. If you get a `[hermes-ram-guard]` message,
  your last command was killed for that reason: do not repeat it the same way. Choose a lighter way (requests instead of a
  browser, streaming/chunks instead of loading everything, one heavy job at a time, smaller batches), then continue.
- Before anything heavy run `ramguard status` (free RAM, biggest jobs). `ramguard log` shows recent kills.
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
    allow = [u.strip() for u in os.environ.get("WHATSAPP_ALLOW_FROM", "").split(",") if u.strip()]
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

    # The proxy is supervised: if it ever crashes (OOM, bug) it is restarted within 2 s instead of leaving every
    # later request with "connection refused" (= the job silently stops).
    supervisor = (
        f"while true; do {shlex.quote(sys.executable)} {shlex.quote(str(proxy_script))}; "
        f"echo \"[guard] llm_proxy exited with $? - restarting\" >> /tmp/stream_proxy.log; sleep 2; done"
    )
    subprocess.Popen(
        ["bash", "-c", supervisor],
        env=proxy_env,          # stdout/stderr inherited -> `[guard] model=...` lines show up in Koyeb logs
        start_new_session=True,
    )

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
        channels["whatsapp"] = wa
        print(f"WhatsApp native channel enabled (allow_from: {', '.join(wa['allow_from'])}).")
    elif wa_warning:
        print(f"WARNING: {wa_warning}", file=sys.stderr)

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
        "model_list": [model_entry],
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
