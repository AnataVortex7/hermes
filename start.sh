#!/bin/bash
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
export TZ="Asia/Kolkata"
# Low-RAM defaults (512 MB plans): fewer glibc malloc arenas for Python threads, no .pyc files written.
export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}" PYTHONDONTWRITEBYTECODE=1
# WhatsApp persona (auto-reply to strangers): when a cheap model is configured (PERSONA_LLM_MODEL, see setup_picoclaw.py) the
# persona uses it by default. Settings made later with /persona set model ... always win over this env default.
if [ -n "${PERSONA_LLM_MODEL:-}" ]; then
  export PICOCLAW_PERSONA_MODEL="${PICOCLAW_PERSONA_MODEL:-${PERSONA_LLM_MODEL_NAME:-persona-lite}}"
fi

# Mirror everything this script prints (= what the Render/Koyeb log page shows) into /tmp/server.log, so the
# Telegram /log command can send the complete server log. Output still goes to the platform log unchanged.
rm -f /tmp/server.log
exec > >(tee -a /tmp/server.log) 2>&1

echo "=== [PicoW Clow Koyeb Instant Startup & Background Sync] ==="

rm -f /tmp/shutting_down /tmp/restore_progress.json /tmp/restore.log /tmp/setup_picoclaw.log /tmp/picoclaw.log /tmp/stream_proxy.log /tmp/backup_now /tmp/backup_status.json
# Boot stamp for persist.py: every file created/changed after this moment is saved to the tgstorage backup and restored after a restart.
# (kept if it already exists, so a supervisor re-running this script in the same container does not forget earlier changes)
[ -f /tmp/persist.boot ] || : > /tmp/persist.boot

# Helper to stop a tracked background loop/process cleanly on in-container config reloads
stop_pidfile() {
  local pf="$1" pid
  [ -f "$pf" ] || return 0
  pid=$(cat "$pf" 2>/dev/null)
  rm -f "$pf"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    pkill -TERM -P "$pid" 2>/dev/null || true
    kill -TERM "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.2
    done
    pkill -KILL -P "$pid" 2>/dev/null || true
    kill -KILL "$pid" 2>/dev/null || true
  fi
}

# Stop any leftover daemons from a previous in-container start.sh run so new /config env vars apply cleanly
stop_pidfile /tmp/hermes_keep_alive.pid
stop_pidfile /tmp/hermes_ram_guard.pid
stop_pidfile /tmp/hermes_sync.pid
stop_pidfile /tmp/hermes_picoclaw.pid

KEEP_ALIVE_PID=""
RAM_GUARD_PID=""

# 1. START KEEP-ALIVE SERVER INSTANTLY
if [ -f /app/keep_alive.py ]; then
  echo ">> Starting keep-alive HTTP server immediately..."
  # supervised: if it ever crashes the platform health check must not start failing until the next redeploy
  (
    while [ ! -f /tmp/shutting_down ]; do
      python3 /app/keep_alive.py
      [ -f /tmp/shutting_down ] && break
      echo ">> keep_alive.py exited - restarting in 2s"
      sleep 2
    done
  ) &
  KEEP_ALIVE_PID=$!
  echo "$KEEP_ALIVE_PID" > /tmp/hermes_keep_alive.pid
fi

# 1a. RAM GUARD: kills the agent job that spikes RAM >= 91% (before the Linux OOM killer), supervised.
if [ -f /app/ram_guard.py ] && [ "${RAM_GUARD:-1}" != "0" ]; then
  (
    while [ ! -f /tmp/shutting_down ]; do
      python3 /app/ram_guard.py >> /tmp/ram_guard.log 2>&1
      sleep 2
    done
  ) &
  RAM_GUARD_PID=$!
  echo "$RAM_GUARD_PID" > /tmp/hermes_ram_guard.pid
fi

BOOT_TS=$(date +%s)
notify() { python3 /app/notify.py "$1" >/dev/null 2>&1 || true; }

# Which PicoClaw commit is in this image, and is it the latest on the fork? -> log + Telegram (background, never blocks the boot)
if [ -f /app/picoclaw_build_info.py ]; then
  ( timeout 90 python3 /app/picoclaw_build_info.py --notify 2>&1 | sed 's/^/>> /' ) &
fi

run_logged() {
  local logfile="$1"
  shift
  "$@" > "$logfile" 2>&1
  local rc=$?
  cat "$logfile"
  return $rc
}

collect_error_logs() {
  python3 - <<'PY' 2>/dev/null
from pathlib import Path

sections = [
    ("picoclaw gateway", "/tmp/picoclaw.log", 35),
    ("setup_picoclaw.py", "/tmp/setup_picoclaw.log", 20),
    ("llm_proxy.py", "/tmp/stream_proxy.log", 15),
    ("tgstorage restore", "/tmp/restore.log", 15),
]
out = []
for title, path, nlines in sections:
    p = Path(path)
    if p.is_file():
        lines = [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if lines:
            tail = "\n".join(lines[-nlines:])
            out.append(f"--- {title} ---\n{tail}")
print("\n\n".join(out) if out else "(कोणताही error log सापडला नाही)")
PY
}

# Detect in-container restart (e.g., config/env change without container recreate):
# /tmp/tg_restore_done is created ONLY after a successful restore (or genuine fresh start) in this container.
# When it exists and local state is still on disk (and FORCE_RESTORE != 1), skip redundant tgstorage restore
# so newer local data is preserved and startup is instant.
LOCAL_STATE_READY=0
if [ "${FORCE_RESTORE:-0}" != "1" ] && [ -f /tmp/tg_restore_done ]; then
  if [ -n "$(find ~/.picoclaw ~/.picow_clow -mindepth 1 -maxdepth 2 -print -quit 2>/dev/null)" ] \
     || [ "$(cat /tmp/tg_restore_done 2>/dev/null)" = "fresh" ]; then
    LOCAL_STATE_READY=1
  fi
fi

if [ "${NOTIFY_ON_BOOT:-1}" = "1" ]; then
  if [ "$LOCAL_STATE_READY" = "1" ]; then
    notify "🔄 Config/process restart झाला (same container — disk वरचा data आधीपासून आहे). tgstorage restore skip करून PicoClaw लगेच start होतोय..."
  else
    notify "🔄 Server restart झाला. tgstorage (Telegram) वरून history restore सुरू आहे...
PicoClaw अजून start केलेला नाही - restore पूर्ण झाल्यावर 'ready' message येईल, तोपर्यंत message पाठवू नका."
  fi
fi

# 1b. TAILSCALE (background, userspace mode: works on Koyeb without TUN/NET_ADMIN)
# Needs TAILSCALE_AUTHKEY (use a Reusable + Ephemeral key). Services that listen
# only on 127.0.0.1 are forwarded to your tailnet with `tailscale serve --tcp`.
# marker "Tailscale is off" (hdash restore does not wait for it): set when there is no usable key or the login failed
mkdir -p /tmp/tailscale; rm -f /tmp/tailscale/disabled
case "$TAILSCALE_AUTHKEY" in
  "") touch /tmp/tailscale/disabled ;;
  tskey-*) ;;
  *) echo ">> [tailscale] TAILSCALE_AUTHKEY does not look like a Tailscale key (tskey-auth-...) - tailscaled is NOT started"
     touch /tmp/tailscale/disabled; TAILSCALE_AUTHKEY="" ;;
esac
TS_CFG_HASH=$(printf '%s|%s|%s|%s' "$TAILSCALE_AUTHKEY" "${TAILSCALE_HOSTNAME:-hermes}" "${TAILSCALE_PORTS:-10000,18790,18800,${FS_PORT:-8765}}" "${FS_PORT:-8765}" | sha256sum 2>/dev/null | awk '{print $1}')
TS_REUSE=0
if [ -n "$TAILSCALE_AUTHKEY" ] && [ -S /tmp/tailscale/tailscaled.sock ] && [ -f /tmp/tailscale/config.hash ] \
   && [ "$(cat /tmp/tailscale/config.hash 2>/dev/null)" = "$TS_CFG_HASH" ] \
   && [ -f /tmp/tailscale/tailscaled.pid ] && kill -0 "$(cat /tmp/tailscale/tailscaled.pid 2>/dev/null)" 2>/dev/null; then
  TS_REUSE=1
  echo ">> [tailscale] already connected with unchanged config - keeping existing tunnel alive"
fi
if [ "$TS_REUSE" = "0" ] && [ -n "$TAILSCALE_AUTHKEY" ] && command -v tailscaled >/dev/null 2>&1; then
  stop_pidfile /tmp/tailscale/tsports.pid
  stop_pidfile /tmp/tailscale/tailscaled.pid
  rm -f /tmp/tailscale/tailscaled.sock
  (
    TS_SOCK=/tmp/tailscale/tailscaled.sock
    TS="tailscale --socket=$TS_SOCK"
    mkdir -p /tmp/tailscale
    echo "$TS_CFG_HASH" > /tmp/tailscale/config.hash
    echo ">> [tailscale] starting tailscaled (userspace)..."
    GOGC="${TAILSCALED_GOGC:-50}" GOMEMLIMIT="${TAILSCALED_GOMEMLIMIT:-48MiB}" \
      tailscaled --tun=userspace-networking --state=mem: --socket="$TS_SOCK" \
      --socks5-server=localhost:1055 >/tmp/tailscale/tailscaled.log 2>&1 &
    TSD_PID=$!
    echo "$TSD_PID" > /tmp/tailscale/tailscaled.pid
    for _ in $(seq 1 30); do [ -S "$TS_SOCK" ] && break; sleep 1; done
    if timeout 90 $TS up --auth-key="$TAILSCALE_AUTHKEY" \
         --hostname="${TAILSCALE_HOSTNAME:-hermes}" --accept-dns=false; then
      echo ">> [tailscale] connected, IPv4: $($TS ip -4 2>/dev/null | head -n1)"
      for p in $(echo "${TAILSCALE_PORTS:-10000,18790,18800,${FS_PORT:-8765}}" | tr ',' ' '); do
        if $TS serve --bg --tcp="$p" "tcp://127.0.0.1:$p" >/dev/null 2>&1; then
          echo ">> [tailscale] forwarding tailnet port $p -> 127.0.0.1:$p"
        else
          echo ">> [tailscale] could not forward port $p"
        fi
      done
      # publish EVERY listening port (PicoClaw gateway/UI, dashboards, ...) automatically + index page on :8099
      echo ">> [tailscale] starting port watcher (all listening ports -> tailnet)"
      tsports watch >> /tmp/tsports.log 2>&1 &
      echo "$!" > /tmp/tailscale/tsports.pid
    else
      echo ">> [tailscale] 'tailscale up' failed - last log lines:"
      tail -n 15 /tmp/tailscale/tailscaled.log 2>/dev/null
      if [ "${TAILSCALE_KEEP_ON_FAIL:-0}" != "1" ] && [ -n "$TSD_PID" ]; then
        echo ">> [tailscale] login failed (check TAILSCALE_AUTHKEY: expired / revoked / not an auth key) - stopping tailscaled to free ~35 MB RAM"
        kill "$TSD_PID" 2>/dev/null || true
        touch /tmp/tailscale/disabled
      fi
    fi
  ) &
elif [ "$TS_REUSE" = "0" ] && [ -n "$TAILSCALE_AUTHKEY" ]; then
  echo ">> [tailscale] TAILSCALE_AUTHKEY set but tailscaled binary is missing"
elif [ -z "$TAILSCALE_AUTHKEY" ]; then
  stop_pidfile /tmp/tailscale/tsports.pid
  stop_pidfile /tmp/tailscale/tailscaled.pid
fi

mkdir -p ~/.picow_clow ~/.picoclaw

# Persistent Python packages: EVERY pip install (pip, pip3, `python3 -m pip`,
# run by the agent or by hand) goes to ~/.picow_clow/pyuser, which is synced to
# the tgstorage backup and restored on boot. This does not depend on the bin/ wrappers, which
# `python3 -m pip install ...` bypasses.
export PYTHONUSERBASE="$HOME/.picow_clow/pyuser"
export PIP_USER=1
export PIP_BREAK_SYSTEM_PACKAGES=1
export PATH="$PYTHONUSERBASE/bin:$PATH"
mkdir -p "$PYTHONUSERBASE"

# Terminal shells (Machines -> Terminal, started by fsd.py inside keep_alive.py, which was launched BEFORE the exports
# above) get the same environment: pip installs go to the persistent pyuser, apt/pip/npm go through the recording wrappers
# in /app/bin. /etc/profile resets PATH for login shells, so this has to be a profile.d script.
cat > /etc/profile.d/00-hermes.sh <<EOF_PROFILE 2>/dev/null || true
export PYTHONUSERBASE="$PYTHONUSERBASE"
export PIP_USER=1
export PIP_BREAK_SYSTEM_PACKAGES=1
export PLAYWRIGHT_BROWSERS_PATH="\${PLAYWRIGHT_BROWSERS_PATH:-/opt/pw}"
export PATH="/app/bin:$PYTHONUSERBASE/bin:\$PATH"
EOF_PROFILE

# 2. tgstorage (Telegram) backup - replaces rclone / Google Drive.
# Set TGBAK_URL and TGBAK_TOKEN as environment variables (Koyeb). The values after ":-" are only a FALLBACK that is used
# when the variables are not set. A token written here is visible to everyone who can read this repo - once the env vars
# are set on Koyeb, delete the token from this file.
export TGBAK_URL="${TGBAK_URL:-}"
export TGBAK_TOKEN="${TGBAK_TOKEN:-}"
export TGBAK_NAME="${TGBAK_NAME:-hermes-state.tar.gz}"
TG_OK=0
if [ -n "$TGBAK_URL" ] && [ -n "$TGBAK_TOKEN" ] && [ -f /app/tg_backup.py ] && command -v tgbak >/dev/null 2>&1; then
  TG_OK=1
  echo ">> [tgbak] backup server: $TGBAK_URL (token ${TGBAK_TOKEN:0:10}...)"
else
  echo ">> [tgbak] NOT configured (TGBAK_URL / TGBAK_TOKEN missing or tgbak not installed) - backup and restore are OFF"
fi

# Live restore progress for the /memory dashboard (percent, MB, speed, time left). See restore_progress.py / tg_backup.py.
progress_stage() {  # progress_stage <stage> <message> [--clean-start]
  [ -f /app/restore_progress.py ] || return 0
  python3 /app/restore_progress.py --stage "$1" --message "$2" ${3:-} >/dev/null 2>&1 || true
}

# One restore attempt. tg_backup.py exit codes: 0 restored, 3 no backup exists yet (fresh start = fine), 2 failed.
do_restore() {
  python3 /app/tg_backup.py restore --attempt "$ATTEMPT" --attempts "${RESTORE_MAX_ATTEMPTS:-2}"
  local rc=$?
  [ "$rc" = "3" ] && return 0
  return "$rc"
}

# 3. Restore from tgstorage (Telegram)
# SYNC_SAFE=1 only if the restore finished OK. Otherwise the background backup is disabled, so an empty local
# folder can never replace the good backup on the server.
SYNC_SAFE=0
RESTORE_OK=0
RESTORE_SECS=0
RESTORE_SKIPPED=0
CLEAN_START=0
if [ "$LOCAL_STATE_READY" = "1" ]; then
  echo ">> [tgbak] Local disk state already restored in this container (/tmp/tg_restore_done) - skipping redundant tgstorage restore."
  SYNC_SAFE=1; RESTORE_OK=1; RESTORE_SKIPPED=1
  progress_stage restored "Local disk state already present - skipped tgstorage restore"
elif [ "$TG_OK" = "1" ]; then
  # PicoClaw is NOT started until the restore has fully succeeded; a failed restore is retried
  # (otherwise it would start with an empty history and the next backup would replace the good one).
  #   After RESTORE_MAX_ATTEMPTS (default 2) failed attempts PicoClaw starts with a CLEAN history
  #   (half-restored files are wiped first). Background backup stays DISABLED for that run
  #   so the old backup is never replaced. The next restart tries the restore again.
  #   RESTORE_MAX_ATTEMPTS=0 or ALLOW_START_WITHOUT_RESTORE=0 -> never start without a restore (retry forever)
  RESTORE_START=$(date +%s)
  ATTEMPT=0
  while true; do
    ATTEMPT=$((ATTEMPT + 1))
    echo ">> Restore attempt $ATTEMPT from tgstorage ($TGBAK_URL)..."
    : > /tmp/restore.log
    if do_restore >> /tmp/restore.log 2>&1; then
      cat /tmp/restore.log
      SYNC_SAFE=1; RESTORE_OK=1
      RESTORE_SECS=$(( $(date +%s) - RESTORE_START ))
      if grep -q "no backup exists yet" /tmp/restore.log 2>/dev/null; then
        echo "fresh" > /tmp/tg_restore_done
      else
        date +%s > /tmp/tg_restore_done
      fi
      echo ">> Restore OK (${RESTORE_SECS}s)."
      break
    fi
    cat /tmp/restore.log
    RESTORE_ERR=$(tail -n 25 /tmp/restore.log 2>/dev/null)
    echo ">> Restore FAILED (attempt $ATTEMPT)."
    if [ "${RESTORE_MAX_ATTEMPTS:-2}" -gt 0 ] && [ "$ATTEMPT" -ge "${RESTORE_MAX_ATTEMPTS:-2}" ] \
       && [ "${ALLOW_START_WITHOUT_RESTORE:-1}" = "1" ]; then
      echo ">> Restore failed $ATTEMPT times -> wiping partial local state and starting with a CLEAN history."
      # Local-only wipe (container disk). The backup on the server is untouched because SYNC_SAFE stays 0.
      find ~/.picoclaw ~/.picow_clow -mindepth 1 -delete 2>/dev/null || true
      mkdir -p ~/.picow_clow ~/.picoclaw
      CLEAN_START=1
      progress_stage clean_start "Restore failed ${ATTEMPT} times - starting with a CLEAN history" --clean-start
      notify "🧹 Restore $ATTEMPT वेळा फेल झाला, म्हणून PicoClaw CLEAN history ने start होतोय (जुनी history या वेळी नाही).
⚠️ जुना backup सुरक्षित ठेवण्यासाठी या run चा backup बंद आहे. tgstorage ठीक झाल्यावर Koyeb मध्ये redeploy/restart केला की जुनी history परत येईल.

📋 Error Log:
${RESTORE_ERR:-(कोणताही error log सापडला नाही)}"
      break
    fi
    [ "$ATTEMPT" = "1" ] && notify "⚠️ tgstorage restore फेल झाला (attempt 1). PicoClaw अजून start केलेला नाही, परत प्रयत्न करतोय...

📋 Error Log:
${RESTORE_ERR:-(कोणताही error log सापडला नाही)}"
    progress_stage retrying "Restore failed (attempt ${ATTEMPT}) - retrying in 20s"
    sleep 20
  done
else
  progress_stage no_restore "tgstorage not configured - nothing to restore (fresh state)"
  echo ">> tgstorage not configured - nothing to restore (fresh state)."
  notify "⚠️ tgstorage (TGBAK_URL / TGBAK_TOKEN) सेट नाही, म्हणून restore झालं नाही (fresh state). env तपासा."
fi

mkdir -p "$PYTHONUSERBASE"

# 3a. Put back everything you created/changed with the terminal or the file manager (persist.py, one archive).
# PERSIST_SAFE=1 only when this worked: if the archive is unreadable the backup copy is left alone (never overwritten).
PERSIST_SAFE=0
if [ "${PERSIST_ENABLED:-1}" != "0" ] && [ "$RESTORE_OK" = "1" ]; then
  if [ "$RESTORE_SKIPPED" = "1" ] && [ -f /tmp/persist_unpack_done ]; then
    echo ">> [persist] System files already unpacked in this container - skipping redundant unpack."
    PERSIST_SAFE=1
  else
    progress_stage unpacking "Restoring your saved files and folders..."
    if python3 /app/persist.py unpack; then
      PERSIST_SAFE=1
      date +%s > /tmp/persist_unpack_done
    else
      notify "⚠️ तुझ्या saved files चा archive (system.tar.gz) वाचता आला नाही. tgstorage वरची जुनी copy सुरक्षित ठेवण्यासाठी या run मध्ये ती overwrite होणार नाही."
    fi
  fi
fi

# 3b. Replay packages installed earlier via the bin/ wrappers (apt/pip/npm)
INST=~/.picow_clow/installed
{ [ -s "$INST/apt.list" ] || [ -s "$INST/pip.list" ] || [ -s "$INST/npm.list" ]; } && progress_stage packages "Re-installing saved packages..."
APT_REPLAY_OK=0
if [ -s "$INST/apt.list" ]; then
  echo ">> Re-installing apt packages: $(tr '\n' ' ' < $INST/apt.list)"
  # real apt-get (not the recording wrapper); keep config files that persist.py just restored
  if /usr/bin/apt-get update -qq && DEBIAN_FRONTEND=noninteractive /usr/bin/apt-get install -y --no-install-recommends \
       -o Dpkg::Options::=--force-confold $(cat "$INST/apt.list"); then
    APT_REPLAY_OK=1
  else
    echo ">> apt replay failed"
  fi
else
  APT_REPLAY_OK=1
fi
export APT_REPLAY_OK
[ -s "$INST/pip.list" ] && { echo ">> Re-installing pip packages..."; pip install $(cat "$INST/pip.list") || echo ">> pip replay failed"; }
[ -s "$INST/npm.list" ] && command -v npm >/dev/null && { echo ">> Re-installing npm globals..."; npm install -g $(cat "$INST/npm.list") || echo ">> npm replay failed"; }

# Signal keep-alive that startup is complete
echo ">> Signaling startup complete..."
curl -s "http://localhost:${PORT:-10000}/startup-ready" || true

# 4. Background Sync Loop
# Every run is recorded by backup_status.py (start / result / duration / error): the /memory dashboard shows
# "last backup ... ago", a failing backup raises a red alert, and its "Backup now" button creates $BACKUP_TRIGGER.
BACKUP_INTERVAL="${BACKUP_INTERVAL:-28800}"   # 8 h; "Backup now" button / terminal+file-manager changes still start one at once
BACKUP_TRIGGER="${BACKUP_TRIGGER_FILE:-/tmp/backup_now}"
bstatus() { python3 /app/backup_status.py "$@" >/dev/null 2>&1 || true; }

sync_to_cloud() {  # sync_to_cloud <full|quick>
  if [ "$TG_OK" = "1" ] && [ "$SYNC_SAFE" = "1" ]; then
    local t0 rc=0 out=/tmp/backup_out.log err
    t0=$(date +%s)
    bstatus start "${1:-full}"
    # everything else you changed (files, folders, manual installs) -> ~/.picow_clow/archives/system.tar.gz, which is part of the backup below
    if [ "${PERSIST_ENABLED:-1}" != "0" ]; then
      python3 /app/persist.py aptsync || true
      [ "$PERSIST_SAFE" = "1" ] && { python3 /app/persist.py pack "${1:-full}" || true; }
    fi
    # one tar.gz of ~/.picow_clow + ~/.picoclaw -> tgstorage (skipped when nothing changed). Output goes to a file first
    # so the exit code is not lost, then to the log.
    python3 /app/tg_backup.py pack "${1:-full}" >"$out" 2>&1 || rc=$?
    cat "$out" >&2
    if [ "$rc" = "0" ]; then
      bstatus done "${1:-full}" ok $(( $(date +%s) - t0 ))
    else
      err=$(grep -a -E 'ERROR|WARNING|failed|exceeds|Not configured' "$out" 2>/dev/null | tail -n 3 | cut -c1-300 | tr '\n' ' ')
      echo ">> [backup] FAILED (tgbak exit code: $rc) $err"
      bstatus done "${1:-full}" fail $(( $(date +%s) - t0 )) "tgbak exit $rc: $err"
    fi
  else
    bstatus disabled "the restore did not finish (or tgstorage is not configured), so backups are switched off to protect the existing backup"
  fi
}

echo ">> Initial backup to tgstorage..."
sync_to_cloud quick

(
  while true; do
    # wait BACKUP_INTERVAL seconds, but start at once when the dashboard's "Backup now" button created the trigger file
    waited=0
    while [ "$waited" -lt "$BACKUP_INTERVAL" ] && [ ! -f "$BACKUP_TRIGGER" ]; do
      sleep 1
      waited=$((waited + 1))
    done
    rm -f "$BACKUP_TRIGGER"
    sync_to_cloud full
  done
) &
SYNC_PID=$!
echo "$SYNC_PID" > /tmp/hermes_sync.pid

# 5. Trap for graceful shutdown
APP_PID=""
TAIL_PID=""
cleanup() {
  trap - SIGTERM SIGINT EXIT
  touch /tmp/shutting_down
  echo ">> Container shutting down. Performing final sync..."
  [ -n "$TAIL_PID" ] && kill "$TAIL_PID" 2>/dev/null || true
  [ -n "$APP_PID" ] && kill "$APP_PID" 2>/dev/null || true
  stop_pidfile /tmp/hermes_keep_alive.pid
  stop_pidfile /tmp/hermes_ram_guard.pid
  if [ -f /tmp/hermes_llm_proxy.pid ]; then
    LPID=$(cat /tmp/hermes_llm_proxy.pid 2>/dev/null)
    [ -n "$LPID" ] && kill -TERM -- -"$LPID" 2>/dev/null || true
  fi
  kill $SYNC_PID 2>/dev/null || true
  pkill -TERM -P "$SYNC_PID" 2>/dev/null || true     # a backup from the loop would otherwise race the final one
  rm -f /tmp/hermes_sync.pid /tmp/hermes_picoclaw.pid
  sync_to_cloud quick
  exit 0
}
trap cleanup SIGTERM SIGINT EXIT

# 6. Start PicoClaw gateway (Telegram long-polling, no inbound port needed)
if command -v picoclaw >/dev/null 2>&1 && run_logged /tmp/setup_picoclaw.log python3 /app/setup_picoclaw.py; then
  echo ">> Starting PicoClaw gateway (Telegram)..."
  echo ">> PicoClaw build: $(cat /etc/picoclaw-version 2>/dev/null || echo unknown)  (\"+summaryfix\" = summary patch, \"+whatsapp\" = WhatsApp native support)"
  # WhatsApp rejects old client versions (405, no QR): resolve the current one BEFORE the gateway connects (best effort)
  case "${WHATSAPP_ENABLED:-}" in 1|true|TRUE|yes|on) timeout 40 python3 /app/wa_version.py 2>&1 | sed 's/^/>> /' || true ;; esac
  : > /tmp/picoclaw.log
  tail -n +1 -f /tmp/picoclaw.log &
  TAIL_PID=$!
  GOGC="${PICOCLAW_GOGC:-50}" GOMEMLIMIT="${PICOCLAW_GOMEMLIMIT:-200MiB}" picoclaw gateway >> /tmp/picoclaw.log 2>&1 &
  APP_PID=$!
  echo "$APP_PID" > /tmp/hermes_picoclaw.pid
  # bring back dashboards published earlier with `hdash start` (waits for Tailscale itself)
  ( hdash restore >> /tmp/dash.log 2>&1 & ) 2>/dev/null

  # Wait up to 120s in the main shell to verify PicoClaw is up (gateway /ready == 200) or detect early crash.
  HP="${PICOCLAW_HEALTH_PORT:-18790}"
  READY=0
  for _ in $(seq 1 120); do
    [ -f /tmp/shutting_down ] && break
    kill -0 "$APP_PID" 2>/dev/null || break
    if [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$HP/ready" 2>/dev/null)" = "200" ]; then
      READY=1; break
    fi
    sleep 1
  done

  if [ ! -f /tmp/shutting_down ]; then
    TOTAL=$(( $(date +%s) - BOOT_TS ))
    JOBS=$(python3 - <<'PY' 2>/dev/null
import json, os
try:
    p = os.path.expanduser("~/.picoclaw/workspace/cron/jobs.json")
    print(len(json.load(open(p)).get("jobs", [])))
except Exception:
    print(0)
PY
)
    PKGS=$(cat "$INST/pip.list" 2>/dev/null | wc -l)
    FILES=$(find ~/.picoclaw ~/.picow_clow -type f 2>/dev/null | wc -l)
    if [ "$READY" = "1" ] && [ "$RESTORE_SKIPPED" = "1" ]; then
      notify "✅ PicoClaw ready! Disk वरचा आधीचा data वापरून restart झाला (tgstorage restore ची गरज पडली नाही).
⏱ एकूण boot: ${TOTAL}s | 📁 Files: ${FILES} | ⏰ Cron jobs: ${JOBS} | 📦 Persisted pip pkgs: ${PKGS}"
    elif [ "$READY" = "1" ] && [ "$RESTORE_OK" = "1" ]; then
      notify "✅ PicoClaw ready! Restore पूर्ण, history आणि सगळं परत आलंय. आता message पाठवू शकता.
⏱ Restore: ${RESTORE_SECS}s | एकूण boot: ${TOTAL}s
📁 Restored files: ${FILES} | ⏰ Cron jobs: ${JOBS} | 📦 Persisted pip pkgs: ${PKGS}"
    elif [ "$READY" = "1" ] && [ "$CLEAN_START" = "1" ]; then
      notify "✅ PicoClaw ready - पण CLEAN history ने (tgstorage restore फेल झाला). Boot: ${TOTAL}s
ℹ️ या run ची history tgstorage ला save होणार नाही. tgstorage ठीक झाल्यावर restart करा."
    elif [ "$READY" = "1" ]; then
      notify "⚠️ PicoClaw चालू आहे, पण tgstorage restore पूर्ण नाही झाला. (${TOTAL}s)"
    elif kill -0 "$APP_PID" 2>/dev/null; then
      ERR_LOG=$(collect_error_logs)
      notify "⚠️ PicoClaw process चालू आहे पण /ready check 120s मध्ये आला नाही. (Restore: $([ "$RESTORE_OK" = "1" ] && echo OK || echo NOT-OK))

📋 Error Log:
${ERR_LOG}"
    else
      wait "$APP_PID" 2>/dev/null
      EXIT_CODE=$?
      sleep 1
      ERR_LOG=$(collect_error_logs)
      echo ">> PicoClaw exited on startup with code $EXIT_CODE"
      notify "❌ PicoClaw start होताच बंद पडला (exit code: ${EXIT_CODE}).

📋 Error Log:
${ERR_LOG}"
      sleep infinity
    fi
  fi

  # Supervise the gateway: if it crashes (panic / OOM kill) restart it automatically instead of leaving the bot dead
  # until someone redeploys. A run that lasted > 10 min resets the counter; > PICOCLAW_MAX_RESTARTS quick crashes in a
  # row = give up (crash loop) and tell the owner.
  MAX_RESTARTS="${PICOCLAW_MAX_RESTARTS:-20}"
  RESTARTS=0
  RUN_START=$(date +%s)
  while true; do
    wait "$APP_PID"
    EXIT_CODE=$?
    [ -f /tmp/shutting_down ] && break
    sleep 1
    RAN=$(( $(date +%s) - RUN_START ))
    if [ "$RAN" -gt 600 ]; then RESTARTS=1; else RESTARTS=$((RESTARTS + 1)); fi
    ERR_LOG=$(collect_error_logs)
    echo ">> PicoClaw exited unexpectedly with code $EXIT_CODE after ${RAN}s (restart #$RESTARTS)"
    if [ "$RESTARTS" -gt "$MAX_RESTARTS" ]; then
      notify "❌ PicoClaw वारंवार बंद पडतोय (${MAX_RESTARTS} वेळा, exit code: ${EXIT_CODE}). Auto-restart थांबवला.

📋 Error Log:
${ERR_LOG}"
      sleep infinity
    fi
    notify "⚠️ PicoClaw अचानक बंद पडला (exit code: ${EXIT_CODE}, ${RAN}s नंतर) — आपोआप परत सुरू करतोय (#${RESTARTS}). चालू काम असेल तर 'continue' पाठवा.

📋 Error Log:
${ERR_LOG}"
    sleep 3
    GOGC="${PICOCLAW_GOGC:-50}" GOMEMLIMIT="${PICOCLAW_GOMEMLIMIT:-200MiB}" picoclaw gateway >> /tmp/picoclaw.log 2>&1 &
    APP_PID=$!
    echo "$APP_PID" > /tmp/hermes_picoclaw.pid
    RUN_START=$(date +%s)
  done
elif [ -f /app/main.py ]; then
  echo ">> Starting main.py..."
  python3 /app/main.py
elif [ -f /app/app.py ]; then
  echo ">> Starting app.py..."
  python3 /app/app.py
else
  if ! command -v picoclaw >/dev/null 2>&1; then
    echo "picoclaw binary not found in PATH ($PATH)" >> /tmp/setup_picoclaw.log
  fi
  ERR_LOG=$(collect_error_logs)
  echo ">> PicoClaw not started (check TELEGRAM_BOT_TOKEN / TELEGRAM_ALLOW_FROM / LLM_API_KEY). Keeping container alive..."
  notify "❌ PicoClaw start झाला नाही (setup फेल). TELEGRAM_BOT_TOKEN / TELEGRAM_ALLOW_FROM / LLM_API_KEY तपासा. Restore: $([ "$RESTORE_OK" = "1" ] && echo OK || echo NOT-OK)

📋 Error Log:
${ERR_LOG}"
  sleep infinity
fi
