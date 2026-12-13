# hermes – PicoClaw + Telegram (Render / Koyeb / any container host)

Container runs `keep_alive.py` (health, live stats and the PicoClaw route on port 10000) and
**PicoClaw** (`picoclaw gateway`) connected to a Telegram bot via long polling.

## Koyeb environment variables

| Variable | Required | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | from @BotFather (`/newbot`) |
| `TELEGRAM_ALLOW_FROM` | yes | comma separated numeric user IDs (get yours from @userinfobot). Empty = refuses to start, so the bot is never public |
| `LLM_API_KEY` | yes | key of your LLM provider |
| `LLM_MODEL` | no | `provider/model`, default `openai/gpt-5.2` |
| `LLM_API_BASE` | no | custom OpenAI-compatible endpoint |
| `LLM_REQUEST_TIMEOUT` | no | seconds per LLM request; default and minimum `600` (10 min), can only be raised |
| `LLM_CONTEXT_WINDOW` | no | model context size in tokens, default `65536` (smaller window = smaller requests = less TPM usage) |
| `LLM_SUMMARIZE_TOKEN_PERCENT` | no | history is summarised (and old messages deleted) only when it fills this % of the context window, default `45` (max 99). It is automatically capped so the summary always fires BEFORE PicoClaw's "emergency compression" (which drops half the history without a summary); the cap is printed as a WARNING in `/tmp/setup_picoclaw.log` |
| `LLM_SUMMARIZE_MESSAGE_THRESHOLD` | no | summarise after this many messages; default `1000000` = off (PicoClaw's own default is 20, which wipes the job context too early) |
| `LLM_MAX_TOKENS` | no | max output tokens per reply, default `16384` (never more than 1/4 of the context window) |
| `LLM_PROMPT_RESERVE_TOKENS` | no | tokens kept free for system prompt + tool definitions when capping the summarize percent, default `14000` |
| `LLM_MAX_TOOL_ITERATIONS` | no | max tool calls per turn, default `100` (was 50) |
| `LLM_EXTRA_BODY` | no | JSON object merged into every request to your API, e.g. `{"reasoning_effort":"high"}` (only if your API supports it) |
| `TGBAK_URL` | no | tgstorage server URL (backup/restore). Fallback in `start.sh`: your Koyeb tgstorage URL |
| `TGBAK_TOKEN` | no | tgstorage backup token (`bk_tok_...`, from the bot's `/newtoken`). Fallback in `start.sh` - set the env var and delete the fallback |
| `TGBAK_NAME` | no | backup file name on the server, default `hermes-state.tar.gz` |
| `TGBAK_WAIT_MIN` | no | how long a periodic backup waits until Telegram has the file, default `10` |

`~/.picoclaw/config.json` is rebuilt from these on every boot and is **not**
backed up (it contains secrets). Sessions/memory/workspace are.

## PicoClaw version is pinned
The Dockerfile installs a fixed release (`ARG PICOCLAW_VERSION=v0.3.1`) from
`github.com/<repo>/releases/download/<tag>/...`, so restarts and redeploys always give the same binary
(`cat /etc/picoclaw-version`). `latest` is rejected on purpose. To upgrade, change that one line and redeploy.

## Live "Agent is working" status (Telegram)
While a job runs, the proxy keeps ONE message updated, with **what exactly** the tool is doing and **why**:

```
⚙️ Agent is working…
🔧 exec — installing pandas, openpyxl
💡 Now I install the libraries to parse the CSV.
Step 27 · 8m
⏱ tool running: 3m
```
- `⏱ …` (new): how long since the model's **last tool call**, so you can see at a glance whether the agent is stuck.
  While a tool runs: `⏱ tool running: 3m`. While it waits for the LLM: `⏱ last tool call: 2m ago` (plus `· waiting for the LLM: 1m`
  once that wait passes a minute - long LLM waits and long-running commands look different). Minute resolution (`<1m`, `5m`, `1h 5m`), so the
  message is still edited only once a minute. Nothing is shown before the first tool call. The "no activity" warning also says how long ago
  the last tool call was.
- `🔧 tool — what`: built from the tool call's name + arguments by plain parsing (no extra LLM request, no API, no tokens):
  `exec` commands become `running scrape.py`, `installing ...`, `downloading host`, `running tests`, `waiting 30s`, `searching ...`;
  file tools become `reading/writing/editing <file>`; `web_search` shows the query, `web_fetch` the host.
- `💡 why`: the first sentence the model already wrote next to its tool call (free); omitted when it wrote none.
- Secrets are masked (tokens, passwords, `Bearer ...`, long keys, `user:pass@`), URLs show only the host.
- While it waits for the LLM: `🧠 Thinking… (last: exec — installing pandas)`; the step count and elapsed time stay (minutes change every
  minute, so a 3-hour job visibly stays alive). When the job ends the message is deleted; if there is no activity for
  `TYPING_MAX_IDLE` (12 min) it becomes a warning and stays.

| Variable | Default | Notes |
|---|---|---|
| `STATUS_MESSAGE` | `1` | `0` = only the typing indicator |
| `STATUS_MIN_INTERVAL` | `3` | min seconds between edits |
| `STATUS_DELETE_ON_FINISH` | `1` | `0` = keep it as `✅ Agent finished (Nm)` |

## Custom OpenAI-compatible API
Set these env vars (model must keep the `openai/` prefix):

```
LLM_API_BASE=https://my-api.example.com/v1
LLM_MODEL=openai/<your-model-id>
LLM_API_KEY=<your-key>
```

## Tailscale (private access to dashboards from your phone)
Runs in the background in userspace mode (no TUN / NET_ADMIN needed on Koyeb).

| Variable | Notes |
|---|---|
| `TAILSCALE_AUTHKEY` | Tailscale admin -> Settings -> Keys -> Generate auth key. Tick **Reusable** and **Ephemeral** (state is in RAM, so every deploy would otherwise leave a stale device behind) |
| `TAILSCALE_HOSTNAME` | optional, default `hermes` |
| `TAILSCALE_PORTS` | optional, default `10000,18790,18800` - local ports forwarded to your tailnet |

Install the Tailscale app on your phone, log in to the same account, then open
`http://hermes:10000/memory` (or `http://<100.x.y.z>:10000/memory`; the IP is
printed in the Koyeb logs as `[tailscale] connected, IPv4: ...`).

Port 10000 = keep_alive (`/memory` live stats, `/picoclaw` PicoClaw route),
18790 = PicoClaw gateway health, 18800 = PicoClaw web UI (only if something listens there).

## Debugging the model
On boot the log prints `[picoclaw] model=... api_base_host=...`. If it says
`openai/gpt-5.2`, the `LLM_MODEL` env var was not picked up (name must be exactly `LLM_MODEL`).

## Browser (Playwright/Chromium)
Chromium is baked into the image (`PLAYWRIGHT_BROWSERS_PATH=/opt/pw`).
See `examples/browser_example.py` for flags that work in a 512MB container
(`--no-sandbox --disable-dev-shm-usage`, one page at a time, always `browser.close()`).
If it still gets OOM-killed, use `requests` / `curl_cffi` instead.

## Persistent installs
`apt-get` / `pip` / `npm -g` wrappers in `bin/` log packages to
`~/.picow_clow/installed/*.list` (synced to Drive); `start.sh` re-installs them on boot.
Drive sync only starts after a successful restore, so an empty local folder cannot wipe the backup.

## Full permissions (cron + exec from Telegram)
`setup_picoclaw.py` follows https://docs.picoclaw.io/docs/configuration/exec/ and the Security Sandbox page:
`exec.enabled/allow_remote = true`, `enable_deny_patterns = false`, `restrict_to_workspace = false`,
`isolation.enabled = false`, and `tools.cron.command_allowed_remotes = ["telegram"]`
(Telegram is not an "internal" channel, so cron shell commands were rejected without it).
Override with env `CRON_COMMAND_ALLOWED_REMOTES` (e.g. `telegram:123456789` or `*`).
On every boot a marked block is (re)written into `workspace/USER.md` telling the bot it has full
permissions, so stale "cron is restricted" notes in its memory stop making it refuse.
Python packages persist via `PYTHONUSERBASE=~/.picow_clow/pyuser` (synced to Drive).

## Backup = tgstorage (Telegram), PART-WISE (only what changed is uploaded)
`start.sh` -> `tg_backup.py` saves `~/.picow_clow` + `~/.picoclaw` (same excludes as before: `cache`, `audio_cache`, `image_cache`, `runtime`, `node_modules`, `__pycache__`, `.env`, `~/.picoclaw/config.json`, `.security.yml`, `*.log/*.pid/*.lock/*.sock`) with `tgbak backup`.
- **Parts instead of one big file.** Every sub-folder is its own small archive (`hermes-state.part-<folder>-<id>.tar.gz`); a folder bigger than `TGBAK_SPLIT_MB` (10) is cut again, up to `TGBAK_SPLIT_DEPTH` (3) path levels. Each part has its own fingerprint (names/sizes/mtimes), so a new chat message uploads only the small history part - **not** the python packages (`pyuser`) or the system archive (`archives/system.tar.gz`). Nothing changed = nothing uploaded. This is what keeps the server's outbound traffic low.
- A tiny **manifest** (`hermes-state.manifest.json`, the list of parts) is uploaded last; it is the commit point. If a part fails to upload, the manifest is not updated and the part is retried on the next run.
- **Self-healing:** each run asks the server what it has; a part that is missing / LOST there (e.g. rotated out by the server's `TOKEN_KEEP` versions limit) is uploaded again.
- **Default interval = 8 hours** (`BACKUP_INTERVAL=28800`). The dashboard's **Backup now** button works exactly as before, and a terminal / file-manager change still requests one ~20 s later (`BACKUP_DEBOUNCE`) - both upload only the changed parts. A backup also runs at shutdown.
- Periodic backup waits up to `TGBAK_WAIT_MIN` until the files are on Telegram; the initial and shutdown backups do not wait (`--no-wait`).
- Needs free disk on the tgstorage server and the token limit (`/setlimit`) must be bigger than the biggest part.
- **Restore** reads the newest manifest, takes the newest usable version of every part (falls back to an older one), SHA-256 is verified by `tgbak`, then it is unpacked into `$HOME`. A part that is gone from the server is skipped with a warning; a part that exists but cannot be downloaded = **failed** restore (retry, then CLEAN start with backups OFF so the good backup is never replaced). "No backup yet" = fresh start; an unreachable server = **failed** restore.
- **Old single-file backups** (`hermes-state.tar.gz`) are still restored; the first backup after that migrates them to parts (one-time full upload).
- A big single file (e.g. a 50 MB log kept in a tracked folder) is re-uploaded whole when it changes - put such folders in `PERSIST_EXCLUDE` or keep them out of `~/.picoclaw` / `~/.picow_clow`.
- Env: `TGBAK_SPLIT_MB`, `TGBAK_SPLIT_DEPTH`, `TGBAK_FORCE=1` (upload every part again).
- Tests: `python -m unittest tests.test_tg_backup` (fake tgstorage server: changed-parts-only, split, self-heal, deleted folders, old-format restore).

## Backup status + "Backup now" button (`/memory`)
Every run is recorded by `backup_status.py` (`/tmp/backup_status.json`); the **backup** card on `/memory` shows last backup "X ago", duration, ok/failed counts, the last 10 results and the last error. **Backup now** (`POST /api/backup-now`) creates `/tmp/backup_now`, which the loop watches.

## Live restore progress on the dashboard (`/memory`)
`tg_backup.py restore` writes percent / MB / speed / ETA into the same state file (`RESTORE_PROGRESS_FILE`, default `/tmp/restore_progress.json`) that the `/memory` card reads. (`restore_progress.py` keeps its old rclone mode, but `start.sh` no longer uses it except for stage messages.)

## Restart / restore notifications
On every boot `start.sh` messages every numeric id in `TELEGRAM_ALLOW_FROM` (you must have pressed
/start on the bot once):
1. `🔄 Server restart ... restore सुरू` - right at boot (PicoClaw is NOT running yet).
2. `✅ PicoClaw ready` - only after the Drive restore succeeded AND the gateway `/ready` returned 200
   (with restore time, restored files, cron job count).
PicoClaw is never started before the restore succeeds. A failed restore is retried (20s apart);
after **2 failed attempts** (`RESTORE_MAX_ATTEMPTS`, default 2) it starts with a **clean history**:
half-restored local files are wiped, a `🧹` message is sent, and Drive sync is disabled for that run so
the old backup on Drive is never overwritten. Restart once Drive works to get the old history back.
Env vars: `NOTIFY_ENABLED=0` (all messages off), `NOTIFY_ON_BOOT=0` (skip the first one),
`RESTORE_MAX_ATTEMPTS=0` or `ALLOW_START_WITHOUT_RESTORE=0` (never start without a restore: retry forever).

## Agent quality guard (round-robin + lite models)
Your custom API rotates several models and ends on `*-lite` ones; the model that answers can change
**every turn**, and lite models are the ones that skip steps, send broken tool JSON or "announce" an
action without doing it. Three layers handle that:

1. **Operating protocol in `workspace/USER.md`** (rewritten on every boot, `setup_picoclaw.py`):
   requirements checklist -> plan -> execute -> verify -> final report per requirement. The plan lives in
   `workspace/tasks/current.md` (synced to Drive), so whichever model answers next can continue the same job.
2. **`llm_proxy.py` (guard proxy on 127.0.0.1:18799)** - validates every agent reply before PicoClaw sees it:
   retries 408/429/5xx; repairs or retries tool calls with invalid JSON / cut off by max_tokens; retries empty
   replies and "Now I will run X:" replies that never call the tool (max 2 retries per request, stall retry max 1);
   fixes Gemini-style parallel tool calls that all arrive with `index 0`; appends a short reminder to the *last*
   message of each agent request (not saved in history), a stronger one when the previous answer came from a lite model.
3. **Logs**: every call prints `[guard] model=<who answered> finish=... reason=ok|empty|stalled|bad_tool_json ... ms=<time> req_kb=<request size>`
   in the Koyeb logs (also `/tmp/stream_proxy.log`), so you can see the round-robin, which model misbehaves, and whether 504s happen when `req_kb` (prompt size) is large.

| Variable | Default | Notes |
|---|---|---|
| `LLM_GUARD` | `1` | `0` = no validation/retry/reminder (proxy only folds SSE and retries HTTP errors) |
| `LLM_REMINDER` | `1` | `0` = do not append the per-request reminder |
| `LLM_GUARD_MAX_RETRIES` | `2` | retries of bad/empty/stalled replies. Each retry is one more call on your model quota - set `1` or `0` if quota is tight |
| `LLM_HTTP_RETRIES` | `3` | retries on 408/429/5xx/connection errors (backoff `LLM_RETRY_BACKOFF`, default 2s, doubling) |
| `LLM_FIRST_BYTE_TIMEOUT` | `600` | seconds (10 min minimum) without any response byte from your API before the call is treated as hung |
| `LLM_STREAM_IDLE_TIMEOUT` | `600` | seconds (10 min minimum) of silence in the middle of a streamed reply before it is treated as hung |
| `LLM_TIMEOUT_RETRIES` | `0` | retries after a hang / 504 / 524 / 408 (`0` = do not send a new request on timeout) |
| `LLM_LITE_PATTERN` | `lite` | regex on the model name returned by your API that switches to the stronger reminder |
| `LLM_PROXY_ACCESS_LOG` | `0` | `1` = also log every HTTP request line |

Tests (no network needed): `python3 -m unittest -v tests.test_llm_proxy`

**Telegram `/log` command.** Send `/log` to the bot and you get ONE zip with the complete logs: `server.log` (everything the platform log page shows, mirrored by `start.sh`), `picoclaw.log`, `setup_picoclaw.log`, `stream_proxy.log`, `restore.log`, `ram_guard.log`, Tailscale logs, `~/.picoclaw/logs`, plus `00_info.txt` (time, PicoClaw build, non-secret settings). Secrets (bot token, API keys, bearer tokens, `*KEY*/*TOKEN*/*SECRET*` env values) are replaced by `<redacted>`. How it works: PicoClaw does not know `/log`, so it forwards it like normal text; `llm_proxy.py` sees that the LAST message is a user message that is exactly `/log`, builds the zip (streamed, tiny RAM, no LLM call, 0 tokens) and sends it with `sendDocument` to the ids in `TELEGRAM_ALLOW_FROM`. It never touches a running job (tool results / normal chat never match) and uses no second `getUpdates` poller. Zips over 45 MB automatically keep only the last part of the biggest files. `LOG_COMMAND=0` turns it off.

**PicoClaw summary patch.** `patches/picoclaw-summary-fix.patch` is applied to PicoClaw v0.3.1 at image build time (see the `picobuild` stage in the `Dockerfile`). It fixes official bugs in `pkg/agent/context_legacy.go`: (1) when more than 10 messages were summarised, the *previous* summary was thrown away and overwritten, so every summarisation forgot everything before it; (2) tool calls and tool results were dropped from the summary completely; (3) the 120 s summarisation timeout was too short for a slow custom API (now 600 s); (4) the summary prompt now asks to keep goals, paths, commands, results and pending work. If the patched build fails (e.g. low build RAM) the Dockerfile silently falls back to the unpatched release binary; `cat /etc/picoclaw-version` shows `v0.3.1+summaryfix` when the patch is active. Use `--build-arg PICOCLAW_PATCH=off` to skip it.

Note: the old unused copy `Setup Picoclaw.py` was removed; `setup_picoclaw.py` is the live one. The block it writes into `~/.picoclaw/workspace/USER.md` (permissions + operating protocol, sent with EVERY request) was shortened from ~2,100 to ~1,200 tokens without dropping any rule; keep anything you add to USER.md yourself short, because every line costs tokens on every request.

### 504 although the API logged "200 Success"
`API request failed: Status: 504 Body: error code: 504` is an HTTP reply from the edge (Cloudflare/Koyeb) in front
of your API, not a PicoClaw timer. If one call to a slow model (e.g. 184 s) sends no byte for ~100 s, the edge cuts
the client with 504 while the backend keeps working and later logs 200. Real fix is in the API: open the SSE
response immediately and send a comment line (`: keepalive` + blank line) every ~15 s until the model answers.
The proxy ignores comment lines, so this is safe. By default the proxy waits the full 10 minutes (600 s) without cutting silent calls at 90 s or sending duplicate retries.

## v2 guard fixes (explanations, cut-off replies, streaming)
- **send_file explanation**: PicoClaw's `send_file` result tells the model "provide only a brief confirmation", so the user got a file and no explanation. The proxy now rewrites that sentence in the outgoing request and retries a bare "delivered" reply (`reason=no_explanation`). USER.md section 4 also tells the model to send the explanation with `message` *before* `send_file`.
- **Cut-off replies**: text that ends with `finish_reason=length` (`truncated_text`) and streams that die without `finish_reason`/`[DONE]` (`incomplete_stream`) are retried instead of being delivered as if complete.
- **Streaming bypass**: agent requests (with `tools`) are validated even when PicoClaw asks for `stream=true` (Telegram streaming); the validated reply is re-emitted as SSE. `LLM_GUARD_STREAM=0` turns this off.
- **Temperature**: agent turns use `LLM_AGENT_TEMPERATURE` (default `0.3`; empty = leave PicoClaw's value) for more reliable tool JSON.
- Check in Koyeb logs: agent turns must print `[guard] model=... reason=ok`. If they do not, the guard was being bypassed.

## Typing indicator stays on while working
Telegram hides "typing..." ~5 s after the last `sendChatAction`, so during long LLM calls or long `exec` runs the chat looked dead.
`llm_proxy.py` now re-sends `typing` every 4 s from the moment an agent turn starts, keeps it on while the model asks for tools
(tools run between LLM calls), and stops right after the final answer (or after `TYPING_MAX_IDLE`=720 s of no proxy activity, or on an error).
Uses `TELEGRAM_BOT_TOKEN` + `TELEGRAM_ALLOW_FROM` (private chats). Env: `TYPING_KEEPALIVE=0` off, `TYPING_INTERVAL` (default 4), `TYPING_MAX_IDLE` (default 720).
Limit: it only knows about work that goes through the LLM proxy; background `spawn` sub-agents while the main agent waits without calling the model are not covered.

## Dashboards from Telegram + protected server
**Make a dashboard live (any topic):** tell the AI "dashboard live kar". It builds the page in `workspace/dashboards/<name>/`,
runs `hdash start <name> <folder>` and sends you the URL (`http://hermes:81xx/` or `http://100.x.y.z:81xx/`). Open it on any device
that is logged in to your Tailscale - no extra setup. `bin/hdash` only ever publishes ports 8100-8199 (own server: `hdash start n --cmd "python3 app.py --port {port}" --dir folder`).
`hdash list|url|stop|restart`. After a server restart `start.sh` runs `hdash restore`, so dashboards come back with the same URLs (registry is in the workspace, synced to Drive).
Needs the existing `TAILSCALE_AUTHKEY`; no new env var.

**Protected server:** the proxy checks every tool call the model emits and blocks changes to `/app`, `/usr`, `/etc`, Tailscale
(`up/down/serve/set`, `tailscaled`), `~/.picoclaw/config.json`, `.security.yml`, rclone config, killing proxy/gateway, and `rm` of top-level dirs.
The model gets a `BLOCKED` message and is told to use `hdash` or to ask you; if it keeps trying, the call is replaced by a refusal and never reaches PicoClaw.
Reading is allowed. Disable with `PROTECT_SYSTEM=0`. This is a guardrail on what the model asks for (string checks), not an OS sandbox:
a determined obfuscated command could slip through. Real isolation = run the gateway as a non-root user with `/app` read-only (not done here).

## All ports on Tailscale (`tsports`)
Koyeb exposes only one public port (10000). `bin/tsports watch` (started by `start.sh` right after Tailscale connects) scans every 5 s for
TCP ports the server listens on (PicoClaw gateway 18790, web UI 18800, `hdash` dashboards 81xx, anything new) and publishes
each with `tailscale serve --tcp=<port>`; ports that stop listening are removed after ~15 s. An index page with clickable links is on
`http://hermes:8099/`; `tsports list` prints the same in the shell. Excluded by default: 1055 (Tailscale SOCKS), 18799 (LLM proxy, holds the API key), 22, 53 and ports above 32767 (ephemeral).
Env: `TS_EXCLUDE_PORTS`, `TS_MAX_PORT`, `TS_INTERVAL`, `TS_INDEX_PORT` (0 = off). Non-HTTP ports are forwarded too but only open in a browser if they speak HTTP.
Only devices logged in to YOUR tailnet can reach them (nothing is public). Note: a service that listens only on a non-loopback container IP is forwarded to that IP.

## Reliability fixes (typing / missing replies)
- Typing indicator stops as soon as the turn ends with `send_file` (before: it kept typing up to 12 min). After quick tools (read/write file ...) it waits max `TYPING_QUICK_TOOL_IDLE`=150 s for the next request; after `exec`/web/spawn up to `TYPING_MAX_IDLE`=720 s.
- Semantic retries (bad/empty/blocked replies) no longer run past PicoClaw's own request timeout - a late answer after PicoClaw gave up was simply lost.
- Streaming clients (`stream=true`, Telegram streaming) get `: keep-alive` SSE comments every `LLM_SSE_KEEPALIVE`=8 s while the reply is validated, so PicoClaw does not time out on a silent socket. Errors after the first ping are reported in-band.
- The log now says `typing keeper OFF: ...` at start if `TELEGRAM_BOT_TOKEN` / numeric `TELEGRAM_ALLOW_FROM` are missing.

## Long jobs that stop "by themselves" - what was fixed
Per-attempt timeout stays 10 min (`LLM_REQUEST_TIMEOUT`). Jobs of 30+ minutes with hundreds of requests (10 s ... 500 s each) are normal; these were the silent killers:
1. **PicoClaw `max_tool_iterations` = 100** (default here) - a long job simply hit the cap. Now `LLM_MAX_TOOL_ITERATIONS` default **1000**.
2. **Only 3 retries on 429/5xx/connection errors** (~14 s). A short burst of 429s (key pool cooling down) ended the job. Now retries run with backoff (max 30 s) until the request budget is used (`LLM_HTTP_RETRIES`=60).
3. **PicoClaw gave up first.** Proxy retries / re-asks could run past PicoClaw's own `request_timeout` (= 600 s). Now each upstream attempt is still max 10 min, but one PicoClaw request has a total budget `LLM_TOTAL_BUDGET` (default 2x - 60 s = 1140 s) and PicoClaw is told to wait budget+120 s (1260 s).
4. **A hung attempt** (no answer at all, or 408/504/524) is retried once if the budget allows (`LLM_TIMEOUT_RETRIES`=1; set 0 for the old behaviour).
5. **Premature end:** a text-only reply ends a PicoClaw job. If the reply comes in the middle of work (after a tool result) while `tasks/current.md` (fresh, < 45 min) still has `- [ ]` items and no `Status: DONE/BLOCKED/WAITING`, the proxy asks the model once to continue or to state the blocker. Replies that end with a question to the user are never re-asked. Stalled "I will do X:" replies are now re-asked up to `LLM_GUARD_MAX_RETRIES` (2) times (was 1).
6. **/clear = new job:** PicoClaw wipes the chat history on `/clear` (the command never reaches the proxy). The next agent request then holds only the system prompt + one user message; the proxy sees that, **archives `tasks/current.md` to `tasks/done/<time>-cleared.md`** and the new task starts clean - the old plan can no longer be "continued" or re-asked by the premature-end guard. A short "continue" / "chalu thev" / "पुढे चालू ठेव" keeps the file. `LLM_TASK_RESET_ON_FRESH=0` turns it off.
7. **Tick on time:** the system prompt and the reminder now tell the model to create `current.md` with its first tool call, tick every requirement (`[x]` + evidence) right after verifying it and before the next step, never redo a `[x]` item, and set `Status: DONE` at once when all are ticked. The premature-end nudge also says "if it is already done, do NOT redo it - tick it".
6. **Protection false positives** could end a job with a refusal. The system-protection now blocks only real write targets (redirect, `rm/mv/cp/sed -i/tee/chmod ...`, `curl -o`, scripts with write calls, `cd /app && ...`), not mere mentions/reads of `/usr`, `/etc`, `/app`.
7. **Crashes:** the proxy runs under a supervisor loop (restart in 2 s) and `start.sh` restarts the gateway after a crash (`PICOCLAW_MAX_RESTARTS`=20 quick crashes in a row, a run > 10 min resets the counter), with a Telegram notice.
8. **Never a mystery:** when the proxy has to give up (API error after all retries, bad replies after all re-asks, request failure) you get a Telegram message with the reason and the hint to send `continue` (`LLM_NOTIFY_ERRORS=0` to disable, max 1/min). `[guard] ...` lines in the Koyeb log show every decision.
Protocol: "continue" resumes from `tasks/current.md`; a text-only reply ends the job, so the model must call the next tool or write `Status: BLOCKED - <reason>`.

## Final review fixes
- **`dash` renamed to `hdash`**: `/app/bin` is first in PATH, so a helper called `dash` shadowed Debian's real `/usr/bin/dash` shell.
- Requests without a guard (summaries, non-chat endpoints) now also have the retry time budget; before, 60 retries could keep hammering an already rate-limited API for ~30 min after PicoClaw had given up.
- `500/502` retry only `LLM_SERVER_ERROR_RETRIES` (8) times (usually deterministic -> you hear about it early); `429/503`/connection errors keep retrying until the budget is used.
- The "explain before send_file" rule applies only when work was done in the turn (write/edit/exec/...); a plain "send me that file" is not blocked or slowed.
- `tsports`: if `tailscale serve status --json` fails it no longer re-publishes every port on every scan.

## Live stats are now real (`/memory`, `/api/stats`) + `/picoclaw` route
**Why the old numbers were fake:** inside a container `/proc/meminfo`, `/proc/stat`, `/proc/loadavg` and `/proc/uptime` describe the whole *host*. The old page showed host memory against a hard-coded 512 MB, host CPU multiplied by 10, host load average, host uptime and `ps` %mem relative to host RAM.
**Now (`sysstats.py`)**, from the container's own cgroup:
- **RAM**: working set = `memory.current` minus reclaimable page cache (what the OOM killer judges), limit from `memory.max`; also page cache, peak, and **OOM-kill count** (`memory.events`) - a red warning appears if a process was ever killed for memory.
- **CPU**: real usage from `cpu.stat`/`cpuacct.usage` as % of your allotment (cgroup quota, e.g. 0.1 vCPU), avg 1m/5m/15m, and **throttled %** (how much the host held your process back).
- **Processes**: RSS in MB and CPU % of your limit per process (only this container's PIDs). **Uptime** = container uptime (host uptime minus PID 1 start).
- **Disk**: exact `du -x` of `/root`, `/app`, `/tmp` (your data), refreshed every minute in a background thread.
- If the host hides the cgroup, RAM falls back to the sum of process RSS and CPU to the sum of process CPU time; the page footer states the `source` and where each limit came from.
**Set your plan's allotment** (a container cannot always read it): `RAM_LIMIT_MB` (default: cgroup limit, else 512), `CPU_LIMIT` in cores (default: cgroup quota, else 0.1), `DISK_LIMIT_MB` (default 15360 = 15 GB). The disk limit is never visible from inside, so set it to what your plan gives.
Slow work (disk scan, process scan) is in a background thread and the server is threaded, so the platform health check on `/` can no longer be blocked by a stats request.
**`/picoclaw`** replaces the old `/dashboard` (it forwarded to a Hermes dashboard on 9119 that nothing starts any more; removed). `/picoclaw` shows the PicoClaw web UI if something listens on `PICOCLAW_UI_PORT` (18800) - links are rewritten best-effort, WebSockets are not supported through this route (use Tailscale `:18800` for those) - otherwise a built-in status page (gateway `/ready` + `/health`, LLM guard proxy, UI up/down); `/picoclaw/status.json` is the same as JSON. The route is **public** unless you set `UI_BASIC_AUTH=user:password`.

## RAM guard (kills the job that spikes RAM, before Linux OOM does)
`ram_guard.py` (started by `start.sh`, supervised) keeps your **allotted** RAM safe.

**Accurate RAM (your plan, not the host).** Limit = the smallest of `RAM_LIMIT_MB` (you set it), the cgroup limit (all
levels) and `/proc/meminfo` MemTotal (a microVM / sandbox shows only its plan there; ignored if it looks like the host,
> 8 GB or above the cgroup limit). Used = the **higher** of the cgroup working set and system used (MemTotal - MemAvailable).
Check it: `ramguard status` prints the limit, where it came from and both readings. Compare with your host dashboard;
if the limit is wrong or says `UNKNOWN`, set `RAM_LIMIT_MB` (e.g. `512`). The guard also messages you its detected limit at every boot.

**Speed.** Polls every 0.1 s when calm, 0.02 s from 75% and 0.01 s near the limit (about 0.4% of one core calm, ~18 MB RSS).
Besides the 91% line it kills early when the growth rate says RAM would reach ~99% within 0.4 s, and whenever free RAM
would drop under 32 MB (small plans). The guard runs with `oom_score_adj=-1000`, higher priority and `mlockall` (when
allowed) so it is never the OOM victim and never stalls. If Linux still kills something, the guard notices (OOM counter)
and lowers its own threshold by 3 points (min 70%) and tells you.
Measured in a test box (limit 300 MB): a 1 GB/s runaway was cut at ~66%, 250 MB/s at ~81%, slow growth at ~90%.

**What it kills.** At the threshold it picks the agent job that **grew the most in the last 20 s** (no history: the one
**started last**); a job = the command + all its children (a script + its Chromium), shell wrappers are looked through.
It `SIGKILL`s the whole job; if RAM is still high it takes the next culprit (max 3). Jobs under 25 MB that are not growing are never picked.
The event goes to `/tmp/ram_guard/events.jsonl`; `llm_proxy.py` then appends a `[hermes-ram-guard]` message to the agent's
next 3 requests: what was killed, why, and lighter alternatives (requests instead of a browser, chunks/streaming, one
heavy job at a time ...), plus "do not repeat the same command". You also get a Telegram message.

**Never killed:** PicoClaw gateway, keep_alive.py, llm_proxy.py, ram_guard.py, start.sh, tailscaled, rclone, notify.py,
tsports (+ children of those services). If one of those is the biggest process, nothing is killed, only reported (max 1 message / 5 min).

Agent commands: `ramguard status`, `ramguard log`.

| Variable | Default | Notes |
|---|---|---|
| `RAM_GUARD` | `1` | `0` = off |
| `RAM_LIMIT_MB` | auto | your plan's RAM, overrides detection |
| `RAM_GUARD_PERCENT` | `91` | kill threshold, % of the allotted RAM |
| `RAM_GUARD_MIN_FREE_MB` | `32` | also cut when free RAM < this (`0` = off) |
| `RAM_GUARD_WATCH` | `75` | above this, scan processes fast and keep growth history |
| `RAM_GUARD_PREDICT` / `RAM_GUARD_LOOKAHEAD` | `1` / `0.4` | early kill on a runaway growth rate |
| `RAM_GUARD_TICK` | `0.1` | calm polling seconds (0.02 / 0.01 when RAM fills) |
| `RAM_GUARD_MIN_MB` / `RAM_GUARD_MIN_GROW_MB` | `25` / `15` | size / growth needed to count as culprit |
| `RAM_GUARD_PROTECT` | - | extra regex of command lines that must never be killed |
| `RAM_GUARD_NOTIFY` / `RAM_GUARD_MLOCK` | `1` / `1` | Telegram message / lock guard pages in RAM |

A kill is `SIGKILL`: the job cannot save, so the agent is told to continue in small batches.

## Live stats page (`/memory`, JSON at `/api/stats`)
Shows only **this container's plan allotment** (cgroup: RAM working set without page cache, CPU vs the vCPU quota, disk by `du`), never the host machine.
It has red alerts (RAM/CPU >= 85 %, CPU throttled, disk >= 90 %, new OOM kills) and two tables (top by RAM, top by CPU).

Low overhead by design: while nobody has the page/API open the server reads ONE cgroup file every 10 s (to keep the 1m/5m/15m averages)
and nothing else. Opening the page switches to a 2 s sample + process scan; `du` runs at most every 120 s, niced. About 15 s after the last request
it goes idle again. The page pauses its refresh while the browser tab is hidden. Command lines are shown with passwords/keys/tokens redacted.
Tune the limits with `RAM_LIMIT_MB`, `CPU_LIMIT`, `DISK_LIMIT_MB` if auto-detection shows the wrong plan size.

## File manager API (for the tgstorage "Machines" page)
`fsd.py` runs inside `keep_alive.py` as one idle thread (no extra process), listens on `127.0.0.1:8765` and is published to your tailnet only
(`tailscale serve`, via `TAILSCALE_PORTS`). No password - the tailnet is the boundary. Whole machine by default (`FS_ROOT=/`); `FS_ROOT` confines it,
`FS_ENABLED=0` turns it off, `FS_PORT` changes the port. The tgstorage website discovers this machine automatically (it shows up as `hermes`).

## Every internal port through the ONE public port (`/<port>/`) + password
Koyeb/Render expose only one public port. Everything else that listens inside the container (PicoClaw UI, `hdash`
dashboards 8100-8199, your own apps, ...) is now reachable through it:

```
https://<your-domain>/<port>/<path>   ->   http://127.0.0.1:<port>/<path>
```
* **Dashboard (`/memory`)** has an **Internal ports** card: every listening port with a link. It is a live scan, so a
  port that starts listening later appears by itself (and disappears when it stops) - nothing to register.
  `/api/ports` returns the same list as JSON.
* **Password = the one you already use**: the password part of `UI_BASIC_AUTH` (`user:password`). No new variable,
  nothing hard-coded. **If `UI_BASIC_AUTH` is not set the `/<port>/` routes are OFF** (they never run open).
  Browsers get a login form (`/_login`, cookie valid 12 h, `/_logout` to leave); scripts can send HTTP Basic instead.
* **Brute force**: 3 wrong passwords from one IP -> that IP is blocked for **3 hours** (then it is unblocked
  automatically). One counter for ALL entry points (login form, `/<port>/`, `/picoclaw`), kept in `GUARD_FILE`
  so a restart does not reset it.
* **Real visitor IP**: behind Koyeb/Render/Cloudflare the socket address is the proxy, so the IP is taken from the
  RIGHT side of `X-Forwarded-For` (`GUARD_TRUST_PROXY=1`, the number of proxies in front of you; `0` = none).
  If every visitor shows the same IP in the block list, raise it (Cloudflare + Koyeb = `2`).
* HTTP, streaming downloads and WebSocket all work. Redirects, cookie paths and root-absolute links in HTML are
  rewritten to stay under `/<port>/`; links built by JavaScript are not (apps that support a base path / the
  `X-Forwarded-Prefix` header work best).

| Variable | Default | Notes |
|---|---|---|
| `UI_BASIC_AUTH` | - | `user:password`; its password protects everything above |
| `GUARD_MAX_FAIL` | `3` | wrong passwords before the block |
| `GUARD_BLOCK_HOURS` | `3` | block length |
| `GUARD_TRUST_PROXY` | `1` | proxies in front of the app (see above) |
| `GUARD_SESSION_HOURS` | `12` | login cookie lifetime |
| `GUARD_FILE` | `/tmp/webguard.json` | block list (put it on `~/.picow_clow/` to keep it across redeploys) |
| `PROXY_EXCLUDE_PORTS` | - | extra ports that must never be proxied (the public port and 1055 are always excluded) |

## Terminal (opened from the tgstorage "Machines" page)
`fsd.py` (the file agent, tailnet-only) now also serves a **full PTY shell** (`termd.py`): `/fs/term/open|poll|write|resize|close`.
You do not open it from here - open **tgstorage -> Machines -> pick this machine -> 💻 Terminal**. tgstorage adds the website
login, the password and the same 3-strikes / 3-hour IP block, and sends you a Telegram message whenever a shell is opened.
`fsd.py` itself has no password (same trust model as sshd): never publish its port to the internet, only to the tailnet
(`start.sh` already does that). Env: `TERM_ENABLED=0` switches the terminal off on this machine, `TERM_IDLE_SECS` (1800),
`TERM_MAX_SESSIONS` (3), `TERM_SHELL`, `TERM_CWD`.

To get the terminal on another machine/repo copy **`fsd.py` + `termd.py`** next to each other (and `COPY termd.py` in its Dockerfile).

Tests: `python3 -m unittest -v tests.test_webguard tests.test_portproxy`

## Everything you change survives a restart (`persist.py`)
Koyeb/Render start a **fresh container from the image** on every restart/redeploy. Until now only `~/.picoclaw`, `~/.picow_clow`,
pip packages and packages installed through the apt/npm wrappers were kept. Now **every file/folder/symlink you create or change
anywhere** - with the terminal (Machines -> Terminal), the file manager, `unzip`, `git clone`, `curl | sh`, `npm i`, `go install`,
`cargo`, a program copied to `/usr/local/bin`, a new top-level folder like `/myproject` - comes back after a restart.

How: every file whose inode-change time is newer than this boot (`/tmp/persist.boot`, so files that keep an old date, e.g. from a
zip, are found too) is packed into **one** archive `~/.picow_clow/archives/system.tar.gz`. The normal Drive sync uploads it, the restore
unpacks it (one big file instead of thousands of small ones - Drive does ~1 small file/s). It is saved every `BACKUP_INTERVAL` (8 h),
**and ~20 s after you close a terminal or change a file in the file manager** (the same trigger file as the dashboard's "Backup now"),
and once more at shutdown (15 s budget).

* **apt**: packages you install (any way: `apt`, `apt-get`, `dpkg`...) are found by comparing with `/etc/image-apt-manual` (the image's own list,
  made at build time) and re-installed on boot from `~/.picow_clow/installed/apt.list`. `apt remove` is honoured.
* **pip** goes to the persistent `pyuser` (as before) - now also inside terminal shells (`/etc/profile.d/00-hermes.sh` sets `PIP_USER`,
  `PYTHONUSERBASE`, PATH; the shell is started by a process that began before start.sh's own exports).
* **Not captured, on purpose** (they belong to the image; an old copy must never overwrite a newer image): `/app` (code comes from
  GitHub - change it in the repo), `/usr` except `/usr/local`, `/bin /sbin /lib*`, `/etc`, `/var` except `/var/www /var/opt /var/local`,
  `/proc /sys /dev /run /tmp`, caches (`.cache`, `__pycache__`, `~/.npm/_cacache`), `~/.config/rclone, ~/.config/tgbak.json`, `/usr/local/bin/{picoclaw,tailscale,tailscaled}`.
  Need one of them? `PERSIST_PATHS="/etc/nginx /app/data"`.
* **Deleted files stay deleted**; the archive is rebuilt from the current state. Files on a separate volume/mount are skipped (a volume persists by itself).
* **Safety**: if the restore did not finish, or the archive cannot be read, nothing is uploaded that run (the good copy on Drive is never overwritten).
  Restoring never writes into the excluded places above, even if an old archive contains them.
* **Size**: `PERSIST_MAX_MB` (default 1500). Above it new changes are NOT saved (previous archive stays) and you get a Telegram message.
  `persist status` (terminal) lists the biggest changed folders; put them in `PERSIST_EXCLUDE="/root/downloads /srv/cache"`. `PERSIST_ENABLED=0` switches it all off.
* Changes made within the last ~20 s before a hard kill can still be lost; for anything precious press "Backup now" on `/memory` or just close the terminal.

`persist status` | `persist pack` are available inside the terminal as `python3 /app/persist.py status`.
Tests: `python3 -m unittest tests.test_persist`

## WhatsApp (native, in-process)
The official release binaries of PicoClaw do **not** include WhatsApp native; per the official docs
(`docs/guides/chat-apps.md`) it must be built with `-tags whatsapp_native`. The `Dockerfile` now always builds PicoClaw from source with
`goolm,stdjson,whatsapp_native` (whatsmeow, pure Go, no CGO) and **checks that whatsmeow is really inside the binary**.
`cat /etc/picoclaw-version` shows `v0.3.1+summaryfix+whatsapp`. If the source build fails (low build RAM, network) the image falls back to the
plain release binary - Telegram keeps working, WhatsApp stays off and the startup log says why. Build args: `PICOCLAW_WHATSAPP=off`,
`PICOCLAW_PATCH=off`, `PICOCLAW_BUILD=off` (use the release binary only). A bigger binary and ~+100 MB build RAM are the price.

Enable (env vars):

| Variable | Notes |
|---|---|
| `WHATSAPP_ENABLED=1` | turns the channel on |
| `WHATSAPP_ALLOW_FROM` | **required**, comma separated numbers or ids (e.g. `919876543210`; expanded to full ids automatically, more can be added with `/waallow`). PicoClaw treats an empty list as "everybody", and this agent can run commands, so with an empty list WhatsApp stays OFF |
| `WHATSAPP_SESSION_PATH` | optional; default `~/.picoclaw/workspace/whatsapp/` (synced to Drive, so you pair only once) |

Pairing: after the deploy open the logs (Koyeb -> Logs); PicoClaw prints a QR code once. On the phone: WhatsApp -> Linked devices -> Link a device ->
scan. The session is saved in `workspace/whatsapp/store.db`, so restarts do not ask again. If your messages are ignored, WhatsApp may identify you
by a `...@lid` id instead of your number: look for `sender_id` in the log line and put that value in `WHATSAPP_ALLOW_FROM`.
Note: in PicoClaw v0.3.1 the channel type for native mode is `whatsapp_native` (the docs example with type `whatsapp` means the external bridge);
`setup_picoclaw.py` writes the right one.
**Important (fixed):** `config.json` has no `"version"`, so PicoClaw migrates it on load and sets every channel's `type` to its *map key*.
The channel is therefore stored under the key `whatsapp_native` (not `whatsapp`) - with the key `whatsapp` the type became `whatsapp`
(external bridge mode, wants `bridge_url`) and the QR code never appeared.
Tests: `python3 -m unittest tests.test_whatsapp_setup`

**WhatsApp "Client outdated (405)" (fixed).** PicoClaw v0.3.1 ships a whatsmeow release whose built-in WhatsApp Web version (2.3000.1033703022) is
rejected by WhatsApp. `patches/picoclaw-whatsapp-version.patch` (applied in the `picobuild` stage when `PICOCLAW_WHATSAPP=on`) sets the client
version before connecting: 1) env `WHATSAPP_CLIENT_VERSION` (e.g. `2.3000.1054751086`) if set, else 2) the latest version fetched from
web.whatsapp.com, else 3) a built-in fallback. The log shows `WhatsApp client version ...`. If WhatsApp ever says outdated again, set
`WHATSAPP_CLIENT_VERSION` to a newer number (no rebuild needed, only a restart).
**Automatic (no manual setting needed):** `wa_version.py` finds the newest version (web.whatsapp.com, else whatsmeow `main` on GitHub) and writes
`/tmp/wa_version.txt` (`WHATSAPP_VERSION_FILE`) at every boot (when `WHATSAPP_ENABLED=1`); the patched PicoClaw uses that file while it is < 24 h old.
**Root causes fixed in the patch:** (1) whatsmeow's `SetWAVersion` never updated `BaseClientPayload.UserAgent.AppVersion`, so the OLD version kept going out on the wire even with a new one configured; the patch sets both. (2) `/reload` only restarts channels whose config hash changed, so it never started a new WhatsApp login; `/waqr` now creates `/tmp/whatsapp_relogin` (`WHATSAPP_RELOGIN_FILE`) which the patched channel manager consumes to force a stop/start of `whatsapp_native`. (3) `wa_version.py` reads web.whatsapp.com (`data-btmanifest`), then wppconnect's `versions.json`, then whatsmeow main.
If `/waqr` still sees a 405 it picks the next newer version that was not rejected, writes it, reloads the gateway and retries (max 2 rounds).

## WhatsApp allow list: full ids + `/waallow` (no restart)
**Why WhatsApp -> agent was silent:** PicoClaw compares the sender's FULL id (`919876543210@s.whatsapp.net`, or `123456789@lid`) with
`allow_from` by exact match, so a bare number never matched and the message was dropped without any log line (Telegram -> WhatsApp
still worked, it does not use the allow list). Now `wa_allow.py` fixes that:
- `WHATSAPP_ALLOW_FROM` may hold plain numbers (`919876543210`, `+91 98765 43210`, 10 digit Indian numbers get `91`, see
  `WHATSAPP_DEFAULT_COUNTRY`) - `setup_picoclaw.py` turns them into full ids on every boot and adds the `@lid` id the linked session already knows.
- **Telegram commands** (answered by `llm_proxy.py`, 0 tokens, `WA_ALLOW_COMMAND=0` = off):
  `/waallow` (list), `/waallow add 9811111111, 9822222222`, `/waallow remove 9811111111`.
  Saved in `workspace/whatsapp_allow.json` (backed up, merged with the env var on every boot; `remove` also works for env numbers),
  `config.json` is patched and the gateway `/reload` is called -> only the WhatsApp channel restarts (same session, no QR, no container restart).
  An empty list is never applied (empty = everybody).
- If a message is still ignored, WhatsApp is using a `...@lid` id for that person: `/waallow add <lid>@lid`.
- Tests: `python3 -m unittest tests.test_wa_allow`

**WhatsApp "typing..." while the agent works.** PicoClaw v0.3.1's native WhatsApp channel had no typing indicator (only Telegram did), so
you could not tell whether the agent was working. `patches/picoclaw-whatsapp-typing.patch` adds `StartTyping` to the channel
(whatsmeow `SendChatPresence`, refreshed every 7 s, "paused" when the reply is sent, max 10 min); PicoClaw's base channel calls it for every inbound message.
Applied together with the other WhatsApp patch (`PICOCLAW_WHATSAPP=on`); needs a redeploy (image rebuild).

## WhatsApp QR in Telegram (`/waqr`, `waqr`)
Linking WhatsApp no longer needs you to watch the deploy log. Send **`/waqr`** to the bot (or tell the agent "whatsapp connect": it runs `waqr`).
You get the QR as a **photo** in Telegram -> WhatsApp -> Linked devices -> Link a device -> scan. WhatsApp changes the QR about every 20 s: the new
photo arrives and the old one is deleted. A "WhatsApp linked" message ends the flow; the session is saved (workspace/whatsapp/store.db), so restarts
do not ask again. If the QR expired (~2.5 min) just send `/waqr` again.
- How: the PicoClaw patch writes the raw QR string to `WHATSAPP_QR_FILE` (default `/tmp/whatsapp_qr.txt`) and removes it when the login ends.
  `wa_qr.py` renders it (`qrcode[pil]`) and uploads it with `sendPhoto` using the bot token. With no live QR it POSTs the gateway `/reload`
  (token from `~/.picoclaw/.picoclaw.pid`), which restarts the channels and starts a new WhatsApp login. **Side effect:** Telegram and WhatsApp channels
  restart for a few seconds, so do not send `/waqr` in the middle of a running agent job.
- `/waqr` is answered by `llm_proxy.py` (like `/log`): no LLM call, 0 tokens. `WA_QR_COMMAND=0` turns it off. `waqr status` shows linked / not linked.
- Needs `WHATSAPP_ENABLED=1` and `WHATSAPP_ALLOW_FROM`. If already linked, `/waqr` just says so.
- **Errors / timeout:** if no QR arrives (or it expires, or the reload fails) the Telegram message now includes the reason and the last WhatsApp/error
  lines of `/tmp/picoclaw.log` written since `/waqr` started (`PICOCLAW_LOG_FILE` to change the path). A `Client outdated (405)` line stops the wait
  immediately (result `client-outdated`) after the automatic version fix above failed.
  The patched channel now logs `WhatsApp channel starting` / `QR code generated` / `no QR code after 45s` at WARN level (visible at the default log level)
  and whatsmeow's own connection log at INFO (`WHATSAPP_LOG_LEVEL=WARN` to silence). On every failure a redacted **`waqr-error-log.txt`** (now with an ENVIRONMENT block: session folder, linked state, network checks to WhatsApp hosts) (PicoClaw log since `/waqr` + end of `gateway.log`) is also sent to Telegram as a file. An empty log means WhatsApp is probably not enabled in this build/config.
- Tests: `python3 -m unittest tests.test_wa_qr`


## Lower RAM use (512 MB plans)
- `start.sh` exports `MALLOC_ARENA_MAX=2` (fewer glibc arenas for the Python threads) and `PYTHONDONTWRITEBYTECODE=1`.
- PicoClaw gateway starts with `GOGC=50 GOMEMLIMIT=200MiB` (override: `PICOCLAW_GOGC`, `PICOCLAW_GOMEMLIMIT`); tailscaled with `GOGC=50 GOMEMLIMIT=48MiB`
  (`TAILSCALED_GOGC`, `TAILSCALED_GOMEMLIMIT`). These only make the Go GC collect earlier, nothing is killed.
- If `tailscale up` fails (wrong/expired `TAILSCALE_AUTHKEY`), tailscaled is stopped, because without a login it only wastes ~35 MB.
  `TAILSCALE_KEEP_ON_FAIL=1` keeps it running.
- `RAM_GUARD_PERCENT` stays 91: on a 512 MB plan the guard never goes above `100 - RAM_GUARD_MIN_FREE_MB/limit` (= 93.75 %) anyway.
  Real headroom comes from a lower baseline, not from a higher kill threshold.

## Per-chat task file (new Telegram group / WhatsApp / other gateway)
Before: every chat shared ONE `workspace/tasks/current.md`, so a new group could "continue" another chat's job and a fresh
conversation in chat B archived the plan chat A was still running. Now PicoClaw's "Current Session" block (Channel + Chat ID,
already in the system prompt) selects the file: `tasks/current-<channel>-<chatid>.md` (chars other than letters, digits `. _ -` become `_`).
The proxy's premature-end guard, reminder, `/clear` archive (`tasks/done/<time>-<channel>-<chatid>-cleared.md`) all use the chat's own file.
If the prompt has no Current Session block, the old `tasks/current.md` is used. USER.md (rewritten on every boot) tells the model the naming rule.

## Multi-chat hardening (per-chat status, long tools, evidence)
* **Status + typing per Telegram chat.** A request whose prompt says `Channel: telegram / Chat ID: <n>` gets its own typing keeper and
  "Agent is working" message that go to THAT chat only (a group now shows its own status; two jobs no longer mix). Forum-topic ids
  (`-100123/45`) use the chat part. WhatsApp / no session info keep the old default (all ids in `TELEGRAM_ALLOW_FROM`).
  `HERMES_PER_CHAT_STATUS=0` switches it off. The "last model was lite / last reply was bad" memory is per chat too.
* **Long tools.** When the request carries a tool result, the task file counts as fresh for `LLM_TASK_FRESH_MID_JOB_SECS` (default 6 h)
  instead of 45 min, so a tool that runs for an hour no longer disables the premature-end guard. A plain new message still ignores a file older than 45 min.
* **Evidence.** The premature-end nudge also lists ticked requirements (`[x]`) with no evidence (fewer than 4 words) and asks for a line each.
* **Cheaper tool turns.** Messages that carry a tool result get a one-line reminder (full text only with the user's message or after a bad/lite reply).
* **Side jobs never wipe a plan.** A history-less request is not always `/clear`: sub-agents (`You are a subagent...`), heartbeat checks
  (`# Heartbeat Check`) and cron jobs start the same way. The `/clear` archive now skips sub-agents and heartbeats, and skips any
  history-less request that comes within `LLM_TASK_RESET_IDLE_SECS` (90 s) of another request of the same chat (cron firing during a job).
  The reminder now names the exact task file of the chat, so a model that misspells the file name is still guarded. If a prompt carries
  several `Channel/Chat ID` blocks the LAST one (the dynamic part) is used.
* **Session key (needs the patched PicoClaw fork).** The fork now prints `Session: <key>` under `Chat ID` in the system prompt. A cron run
  (`agent:cron-<jobid>-<uuid>`) or a heartbeat then gets its own plan file `tasks/current-<channel>-<chat>-cron-<jobid>.md` / `-heartbeat.md`
  (same file for every run of one cron job), so it can no longer overwrite or archive the owner's job in the same chat. Without the `Session:`
  line everything still works as before (the 90 s idle rule protects the plan). The reminder prints the exact path; USER.md tells the model to use it.
* **No cross-channel status.** A WhatsApp (or other non-Telegram) job no longer shows its "Agent is working" message in the owner's Telegram chat
  (it was mixed with the Telegram job's status). The proxy cannot post into WhatsApp, which has its own native "typing..." from PicoClaw.
  `HERMES_OTHER_CHANNEL_STATUS=telegram` restores the old behaviour.
* **Progress messages in every chat.** USER.md protocol (rule 4): for jobs with a task file the agent sends one short `message` after each tick
  ("R3/8 done: ... Now: R4 ...") and before a long command ("Now: ... ~X min"). Works on every channel (WhatsApp has no proxy status message),
  costs ~60 tokens of USER.md per request. Remove the "Progress" lines in `setup_picoclaw.py` to switch it off.

## WhatsApp persona (auto-reply to strangers, PicoClaw fork) - security + setup

The fork's *persona* answers people who are NOT in `WHATSAPP_ALLOW_FROM` (a restricted agent, no tools, cheap model). Details in the
fork's `docs/guides/persona.md` and `persona-deploy.md`.

* **Where the code comes from.** The Dockerfile builds PicoClaw from `PICOCLAW_REPO@PICOCLAW_REF` (default `AnataVortex7/picoclaw`
  branch `hermes`), NOT from this repo. A persona/WhatsApp change must be pushed to that fork+branch, then the image rebuilt (no cache).
  If the fork build fails the Dockerfile silently ships the plain release binary (the boot message says "Fork build NOT used").
  Build with `--build-arg PICOCLAW_REQUIRE_FORK=on` (Koyeb: build args) to make that a FAILED deploy instead; the running instance stays.
  The build also stamps `hermes-<commit>` as the version: `/persona diag` in the chat shows it.
* **A stranger can never run Hermes commands.** Persona requests carry the marker `[hermes-persona-agent]` in the system prompt (and
  the fork frames every stranger message as `[Message from the sender] ...`). `llm_proxy.py` does not intercept `/waallow`, `/log`,
  `/waqr` in such requests and shows no typing/status for them. Without this a stranger writing `/waallow add <number>` could have
  edited the allow list and got the full agent (shell). Commands still work for you exactly as before.
* **Cheap model for the persona.** `PERSONA_LLM_MODEL=openai/<cheap-model-id>` adds a second `model_list` entry named `persona-lite`
  (`PERSONA_LLM_MODEL_NAME` to rename, `PERSONA_LLM_TIMEOUT` seconds, default 240). Same upstream API and key (it goes through the local
  proxy). `start.sh` then exports `PICOCLAW_PERSONA_MODEL=persona-lite`; `/persona set model <name>` in chat overrides it.
  Without `PERSONA_LLM_MODEL` the persona would use the main model, or not start if you name a model that is not in `model_list`.

## Restart / CPU fixes (review)

* **RAM guard no longer eats the CPU quota.** While RAM was >= `RAM_GUARD_WATCH` (75%) it scanned `/proc` on EVERY 20 ms tick (~0.3 ms per
  process, a browser alone is 15+ processes): 25-45% of a whole core, i.e. the entire quota of a 0.15 vCPU plan. keep_alive (health check)
  and PicoClaw were throttled exactly when RAM was high, which looks like a sudden restart. Now the periodic scan runs every
  `RAM_GUARD_SCAN_HOT` (0.5 s) while hot and every `RAM_GUARD_SCAN_CALM` (10 s) otherwise; a kill still takes its own fresh scan.
* **Idle connections are closed.** keep_alive's HTTP handler had no socket timeout: every client that connected and stayed silent held a
  thread for ever (bots scanning the public URL). `KEEP_ALIVE_IDLE_TIMEOUT` (default 60 s). Timeouts no longer print a traceback.
