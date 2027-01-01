import html
import http.server
import base64
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from sysstats import Stats
import restore_progress
import backup_status
import portproxy
import config_ui
import webguard
import config_panel

def _current_ui_basic_auth():
    # If tests or callers updated UI_BASIC_AUTH directly, honor that first.
    if UI_BASIC_AUTH != _INITIAL_UI_BASIC_AUTH:
        return UI_BASIC_AUTH
    # Live /config cache (updated immediately on Save in /config without waiting for a restart).
    try:
        cached = (config_ui.load_cache().get("values", {}).get("UI_BASIC_AUTH") or "").strip()
        if cached:
            return cached
    except Exception:
        pass
    return (os.environ.get("UI_BASIC_AUTH", "") or UI_BASIC_AUTH).strip()


# One password + one brute-force limiter for the whole public port (see webguard.py).
GUARD = webguard.Guard(auth_fn=_current_ui_basic_auth)
PUBLIC_PORT = int(os.environ.get("PORT", 10000))

# ── Accurate container stats (cgroup based, see sysstats.py) ──
STATS = Stats()
STATS.start()


def get_stats():
    STATS.touch()                      # somebody is looking -> sample fast; idle again ~15 s after the last request
    snap = STATS.snapshot()
    snap["platform"] = _platform()
    snap["startup"] = get_startup_phase()
    snap["backup"] = backup_status.summary()
    if snap["backup"]["alert"]:                  # a failing / stale Drive backup must be visible without opening logs
        snap["alerts"] = list(snap.get("alerts") or []) + [snap["backup"]["alert"]]
    return snap


def _platform():
    env = os.environ
    if env.get("RENDER"):
        return "Render"
    if env.get("KOYEB_SERVICE_NAME") or env.get("KOYEB_APP_NAME"):
        return "Koyeb"
    if env.get("FLY_APP_NAME"):
        return "Fly.io"
    return "Container"


# ── PicoClaw route ──
# /picoclaw        -> PicoClaw web UI on 127.0.0.1:PICOCLAW_UI_PORT (18800) if something listens there,
#                     otherwise a built-in status page (gateway health/ready + LLM proxy).
# /picoclaw/status.json -> same status as JSON.
# Only ONE public port is exposed by the host, so everything is reached through this server.
# Optional protection: UI_BASIC_AUTH="user:password" (recommended - the route is public otherwise).
PICOCLAW_PREFIX = "/picoclaw"
PICOCLAW_HOST = "127.0.0.1"
PICOCLAW_UI_PORT = int(os.environ.get("PICOCLAW_UI_PORT", "18800"))
PICOCLAW_HEALTH_PORT = int(os.environ.get("PICOCLAW_HEALTH_PORT", "18790"))
LLM_PROXY_PORT = int(os.environ.get("LOCAL_LLM_PROXY_PORT", "18799"))
UI_BASIC_AUTH = os.environ.get("UI_BASIC_AUTH", "").strip()
_INITIAL_UI_BASIC_AUTH = UI_BASIC_AUTH

HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host",
}

# ── Startup state — gateway ला signal करायला वापरतो ──
# "waiting" : Drive restore अजून चालू आहे
# "ready"   : Restore झालं, gateway restart झालं
_startup_state = {"phase": "waiting", "message": "Restoring state from Google Drive..."}
_startup_lock = threading.Lock()


def set_startup_ready():
    with _startup_lock:
        _startup_state["phase"] = "ready"
        _startup_state["message"] = "Hermes is fully operational."
    # also persisted in the progress file: if this process is restarted, the dashboard must not fall back to "restoring"
    restore_progress.update_state(stage="ready", ready=True, message="Hermes is fully operational.")


def get_startup_phase():
    """{"phase": waiting|ready, "message", "restore": {live restore progress written by restore_progress.py}}"""
    with _startup_lock:
        out = _startup_state.copy()
    st = restore_progress.read_state()
    if st.get("ready"):
        out["phase"] = "ready"
    if out["phase"] != "ready" and st.get("stage"):
        out["message"] = st.get("message") or out["message"]
    restore = {k: st[k] for k in (
        "stage", "message", "attempt", "attempts", "phase", "phases", "label", "percent", "bytes_done",
        "bytes_total", "files_done", "files_total", "speed_bps", "eta_seconds", "elapsed_seconds", "estimated",
        "current", "error") if k in st}
    if restore:
        age = max(0, int(time.time() - st.get("updated", time.time())))
        restore["age_seconds"] = age
        restore["stalled"] = st.get("stage") in ("scanning", "restoring") and age > 30   # no update for 30s
    out["restore"] = restore
    out["clean_start"] = bool(st.get("clean_start"))
    return out


def port_open(port, timeout=0.5):
    try:
        with socket.create_connection((PICOCLAW_HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


def _fetch(port, path, timeout=2):
    try:
        with urllib.request.urlopen(f"http://{PICOCLAW_HOST}:{port}{path}", timeout=timeout) as r:
            body = r.read(4000).decode("utf-8", "replace")
            return r.status, body
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:  # noqa: BLE001
        return None, ""


def picoclaw_status():
    h_code, h_body = _fetch(PICOCLAW_HEALTH_PORT, "/health")
    r_code, r_body = _fetch(PICOCLAW_HEALTH_PORT, "/ready")
    return {
        "gateway_listening": port_open(PICOCLAW_HEALTH_PORT),
        "health": {"http": h_code, "body": h_body.strip()[:500]},
        "ready": {"http": r_code, "body": r_body.strip()[:500]},
        "ready_ok": r_code == 200,
        "llm_proxy_listening": port_open(LLM_PROXY_PORT),
        "web_ui_listening": port_open(PICOCLAW_UI_PORT),
        "web_ui_port": PICOCLAW_UI_PORT,
    }


STATUS_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0"><title>PicoClaw status</title>
<style>
body{background:#0f172a;color:#f8fafc;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;padding:20px;max-width:760px;margin:0 auto}
h1{color:#38bdf8;font-size:22px}.card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;margin:14px 0}
.ok{color:#34d399}.bad{color:#f43f5e}.muted{color:#94a3b8;font-size:13px}pre{white-space:pre-wrap;word-break:break-word;color:#cbd5e1;font-size:12px}
a{color:#38bdf8}
</style></head><body>
<h1>🦞 PicoClaw</h1><div class="muted"><a href="/memory">← Live stats</a></div>
<div class="card"><div>Gateway: <b id="gw">...</b></div><div>LLM guard proxy: <b id="px">...</b></div>
<div>Web UI (port <span id="uip">?</span>): <b id="ui">...</b></div></div>
<div class="card"><div class="muted">/ready</div><pre id="ready">...</pre><div class="muted">/health</div><pre id="health">...</pre></div>
<div class="muted" id="hint"></div>
<script>
function set(id,ok,t){var e=document.getElementById(id);e.textContent=t;e.className=ok?'ok':'bad';}
function upd(){fetch('/picoclaw/status.json').then(function(r){return r.json()}).then(function(s){
 set('gw',s.ready_ok,s.ready_ok?'ready ✅':(s.gateway_listening?'running, not ready yet':'not running ❌'));
 set('px',s.llm_proxy_listening,s.llm_proxy_listening?'up ✅':'down ❌');
 set('ui',s.web_ui_listening,s.web_ui_listening?'up ✅ (reload this page to open it)':'not running');
 document.getElementById('uip').textContent=s.web_ui_port;
 document.getElementById('ready').textContent='HTTP '+s.ready.http+'  '+s.ready.body;
 document.getElementById('health').textContent='HTTP '+s.health.http+'  '+s.health.body;
 document.getElementById('hint').textContent=s.web_ui_listening?'':'No PicoClaw web UI is listening here. Start it on this port and this route will show it automatically.';
}).catch(function(){});}
setInterval(upd,3000);upd();
</script></body></html>"""


# ── /memory page ──
STARTUP_BANNER = """
<div id="startup-banner" class="hidden">
  <div class="sb-top">
    <div class="sb-icon" id="banner-icon">&#9203;</div>
    <div class="sb-text">
      <div class="sb-title" id="banner-title">Starting up...</div>
      <div class="sb-sub" id="banner-sub"></div>
    </div>
    <div class="sb-pct" id="banner-pct"></div>
  </div>
  <div class="sb-bar"><div class="sb-fill" id="banner-bar" style="width:0%"></div></div>
  <div class="sb-grid" id="banner-grid">
    <div><span>Restored</span><b id="sb-done">-</b></div>
    <div><span>Remaining</span><b id="sb-left">-</b></div>
    <div><span>Speed</span><b id="sb-speed">-</b></div>
    <div><span>Time left</span><b id="sb-eta">-</b></div>
  </div>
  <div class="sb-line" id="banner-files"></div>
  <div class="sb-err" id="banner-err"></div>
</div>
"""

HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Hermes Live Stats</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
body { background-color: #0f172a; color: #f8fafc; padding: 20px; min-height: 100vh; }
.container { max-width: 900px; margin: 0 auto; }
header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 24px; border-bottom: 1px solid #1e293b; padding-bottom: 16px; }
h1 { font-size: 24px; color: #38bdf8; display: flex; align-items: center; gap: 10px; }
.status-badge { background-color: #065f46; color: #34d399; padding: 4px 12px; border-radius: 9999px; font-size: 12px; font-weight: 600; display: inline-flex; align-items: center; gap: 6px; }
.status-dot { width: 8px; height: 8px; background-color: #34d399; border-radius: 50%; animation: pulse 2s infinite; }
@keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.4; } 100% { opacity: 1; } }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 16px; margin-bottom: 24px; }
.card { background-color: #1e293b; border-radius: 12px; padding: 20px; border: 1px solid #334155; }
.card h2 { font-size: 14px; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 12px; display: flex; justify-content: space-between; }
.value { font-size: 24px; font-weight: 700; color: #f8fafc; margin-bottom: 8px; }
.subtext { font-size: 13px; color: #64748b; line-height: 1.6; }
.progress-bar { width: 100%; height: 8px; background-color: #334155; border-radius: 4px; overflow: hidden; margin-top: 12px; }
.progress-fill { height: 100%; background-color: #38bdf8; transition: width 0.5s ease; border-radius: 4px; }
.table-card { background-color: #1e293b; border-radius: 12px; padding: 20px; border: 1px solid #334155; overflow-x: auto; }
.table-card h2 { font-size: 16px; color: #f8fafc; margin-bottom: 16px; }
table { width: 100%; border-collapse: collapse; text-align: left; font-size: 14px; }
th, td { padding: 10px 12px; border-bottom: 1px solid #334155; }
th { color: #94a3b8; font-weight: 600; font-size: 12px; text-transform: uppercase; }
td { color: #e2e8f0; }
tr:last-child td { border-bottom: none; }
footer { text-align: center; margin-top: 24px; color: #64748b; font-size: 12px; line-height: 1.6; }
#startup-banner { background: linear-gradient(135deg,#1e3a5f,#0f2744); border: 1px solid #38bdf8; border-radius: 12px; padding: 18px 20px; margin-bottom: 20px; }
#startup-banner.hidden { display: none !important; }
#startup-banner.bad { border-color: #f43f5e; background: linear-gradient(135deg,#3b1418,#1f0b0e); }
#startup-banner.good { border-color: #34d399; }
.sb-top { display: flex; align-items: center; gap: 14px; }
.sb-icon { font-size: 30px; }
.sb-text { flex: 1; min-width: 0; }
.sb-title { color: #38bdf8; font-weight: 700; font-size: 16px; }
#startup-banner.bad .sb-title { color: #fb7185; }
.sb-sub { color: #94a3b8; font-size: 13px; margin-top: 3px; word-break: break-word; }
.sb-pct { font-size: 30px; font-weight: 800; color: #f8fafc; white-space: nowrap; }
.sb-bar { width: 100%; height: 12px; background: #334155; border-radius: 6px; overflow: hidden; margin: 14px 0 12px; position: relative; }
.sb-fill { height: 100%; background: #38bdf8; border-radius: 6px; transition: width 0.8s ease; }
#startup-banner.good .sb-fill { background: #34d399; }
#startup-banner.bad .sb-fill { background: #f43f5e; }
.sb-bar.indet .sb-fill { width: 35% !important; position: absolute; animation: sbslide 1.4s ease-in-out infinite; }
@keyframes sbslide { 0% { left: -35%; } 100% { left: 100%; } }
.sb-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 10px; }
.sb-grid div { background: rgba(15,23,42,0.55); border-radius: 8px; padding: 8px 10px; }
.sb-grid span { display: block; color: #94a3b8; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
.sb-grid b { color: #f8fafc; font-size: 15px; }
.sb-line { color: #94a3b8; font-size: 12px; margin-top: 10px; word-break: break-word; }
.sb-err { color: #fecdd3; font-size: 12px; margin-top: 8px; white-space: pre-wrap; word-break: break-word; }
.dash-link { display: inline-block; margin-top: 10px; color: #38bdf8; font-size: 13px; text-decoration: none; }
.dash-link:hover { text-decoration: underline; }
.warn { color: #f43f5e; font-weight: 700; }
.btn { margin-top: 12px; background: #0ea5e9; color: #0b1220; border: 0; border-radius: 8px; padding: 9px 16px; font-size: 14px; font-weight: 700; cursor: pointer; }
.btn:hover { background: #38bdf8; }
.btn:disabled { background: #334155; color: #94a3b8; cursor: not-allowed; }
.bk-dots { margin-top: 8px; font-size: 14px; letter-spacing: 2px; min-height: 18px; }
.bk-ok { color: #34d399; }
.bk-bad { color: #f43f5e; }
.bk-err { color: #fecdd3; font-size: 12px; margin-top: 6px; word-break: break-word; }
.alert { background: #3b1418; border: 1px solid #f43f5e; border-radius: 10px; padding: 10px 14px; margin-bottom: 16px; color: #fecdd3; font-size: 14px; line-height: 1.7; }
</style>
</head>
<body>
<div class="container">
  <header>
    <h1>⚡ Hermes Live Stats <span id="platform" style="font-size:14px;color:#94a3b8"></span></h1>
    <div class="status-badge"><span class="status-dot"></span> <span id="limits">...</span></div>
  </header>

""" + STARTUP_BANNER + """

  <div id="alerts"></div>
  <div class="grid">
    <div class="card">
      <h2>RAM <span id="mem-pct">0%</span></h2>
      <div class="value" id="mem-val">...</div>
      <div class="subtext" id="mem-sub"></div>
      <div class="progress-bar"><div class="progress-fill" id="mem-bar" style="width:0%"></div></div>
    </div>
    <div class="card">
      <h2>Disk <span id="disk-pct">0%</span></h2>
      <div class="value" id="disk-val">...</div>
      <div class="subtext" id="disk-sub"></div>
      <div class="progress-bar"><div class="progress-fill" id="disk-bar" style="width:0%;background-color:#34d399"></div></div>
    </div>
    <div class="card">
      <h2>CPU <span id="cpu-pct">0%</span></h2>
      <div class="value" id="cpu-val">...</div>
      <div class="subtext" id="cpu-sub"></div>
      <div class="progress-bar"><div class="progress-fill" id="cpu-bar" style="width:0%;background-color:#f43f5e"></div></div>
    </div>
    <div class="card" id="bk-card">
      <h2>Drive backup <span id="bk-state"></span></h2>
      <div class="value" id="bk-val">...</div>
      <div class="subtext" id="bk-sub"></div>
      <div class="bk-dots" id="bk-dots" title="last backups (newest on the right)"></div>
      <div class="bk-err" id="bk-err"></div>
      <button class="btn" id="bk-btn" type="button">&#9729; Backup now</button>
      <div class="subtext" id="bk-msg"></div>
    </div>
  </div>
  <div class="table-card" id="ports-card" style="margin-bottom:16px;">
    <h2>Internal ports <span id="ports-n" style="font-weight:400;color:#64748b"></span></h2>
    <div class="subtext" id="ports-msg" style="margin-bottom:10px">Loading...</div>
    <table>
      <thead><tr><th>Port</th><th>What</th><th>Open</th></tr></thead>
      <tbody id="ports-table"></tbody>
    </table>
    <div class="subtext" style="margin-top:10px">Every port this server listens on, opened through this one public address as
      <code>/&lt;port&gt;/</code>. New ports appear here by themselves. <a class="dash-link" href="/_logout">Log out</a></div>
  </div>
  <div class="table-card">
    <h2>Container uptime &amp; top processes</h2>
    <div style="margin-bottom:16px;font-size:14px;color:#94a3b8;">Container uptime: <strong id="uptime" style="color:#f8fafc;">...</strong></div>
    <table>
      <thead><tr><th>PID</th><th>Command</th><th>RAM (MB)</th><th>RAM %</th><th>CPU % of limit</th></tr></thead>
      <tbody id="proc-table"><tr><td colspan="5" style="text-align:center;color:#64748b;">Loading...</td></tr></tbody>
    </table>
  </div>
  <div class="table-card" style="margin-top:16px;">
    <h2>Top by CPU</h2>
    <table>
      <thead><tr><th>PID</th><th>Command</th><th>CPU % of limit</th><th>RAM (MB)</th></tr></thead>
      <tbody id="cpu-table"><tr><td colspan="4" style="text-align:center;color:#64748b;">Loading...</td></tr></tbody>
    </table>
    <a class="dash-link" href="/picoclaw" target="_blank">Open PicoClaw →</a> &nbsp;·&nbsp; <a class="dash-link" href="/config">Config</a> &nbsp;·&nbsp; <a class="dash-link" href="/config/files">File Manager (/root) →</a>
  </div>
  <footer id="foot">Auto-refreshing every 2 seconds</footer>
</div>
<script>
function $(id){return document.getElementById(id);}
function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  var u = ['KB', 'MB', 'GB', 'TB'], i = -1;
  do { n = n / 1024; i++; } while (n >= 1024 && i < u.length - 1);
  return n.toFixed(n >= 100 ? 0 : 1) + ' ' + u[i];
}
function fmtEta(s) {
  if (s === null || s === undefined) return 'calculating...';
  if (Math.round(s) <= 1) return 'almost done';
  return fmtDur(s);
}
function fmtDur(s) {
  s = Math.round(Number(s) || 0);
  if (s < 60) return s + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm ' + ('0' + (s % 60)).slice(-2) + 's';
  return Math.floor(s / 3600) + 'h ' + ('0' + Math.floor((s % 3600) / 60)).slice(-2) + 'm';
}
function renderStartup(st) {
  var b = $('startup-banner');
  if (!st || st.phase === 'ready') { b.classList.add('hidden'); return; }
  b.classList.remove('hidden');
  var r = st.restore || {}, stage = r.stage || '';
  var bar = document.querySelector('.sb-bar'), fill = $('banner-bar');
  var title = st.message || 'Starting up...', sub = '', icon = '\u23f3', pct = '', cls = '', indet = false, showGrid = false;
  if (stage === 'scanning' || !stage) {
    title = stage ? 'Scanning the latest backup...' : (st.message || 'Starting up...');
    sub = 'Measuring how much has to be restored, so the progress and time left are accurate.'; indet = true; icon = '🔎';
  } else if (stage === 'restoring') {
    var p = Math.max(0, Math.min(100, Number(r.percent) || 0));
    title = 'Restoring from Google Drive' + (r.phases > 1 ? ' (' + r.phase + '/' + r.phases + ': ' + r.label + ')' : '');
    sub = 'History, skills and state are coming back. PicoClaw starts automatically when this reaches 100%.' + (r.attempt > 1 ? ' (attempt ' + r.attempt + ')' : '');
    pct = (r.estimated ? '~' : '') + p.toFixed(p < 10 ? 1 : 0) + '%'; fill.style.width = p + '%'; showGrid = true;
  } else if (stage === 'restored' || stage === 'packages') {
    title = stage === 'packages' ? 'Re-installing saved packages...' : 'Restore complete, finishing up...';
    sub = 'Almost there.'; pct = '100%'; fill.style.width = '100%'; cls = 'good'; icon = '\u2705';
  } else if (stage === 'failed' || stage === 'retrying') {
    title = stage === 'retrying' ? (st.message || 'Retrying restore...') : (r.message || 'Restore failed');
    sub = 'PicoClaw is not started yet.'; cls = 'bad'; icon = '\u26a0\ufe0f'; fill.style.width = (Number(r.percent) || 0) + '%';
  } else if (stage === 'clean_start') {
    title = st.message || 'Starting with a clean history'; cls = 'bad'; icon = '🧹'; indet = true;
  } else {
    sub = st.message || ''; indet = true;
  }
  if (r.stalled) { sub = 'No progress update for ' + r.age_seconds + 's - the backup server (tgstorage) may be slow or stuck. ' + sub; }
  b.className = cls;
  bar.className = 'sb-bar' + (indet ? ' indet' : '');
  $('banner-icon').textContent = icon;
  $('banner-title').textContent = title;
  $('banner-sub').textContent = sub;
  $('banner-pct').textContent = pct;
  $('banner-grid').style.display = showGrid ? '' : 'none';
  if (showGrid) {
    var left = Math.max(0, (r.bytes_total || 0) - (r.bytes_done || 0));
    $('sb-done').textContent = fmtBytes(r.bytes_done) + ' / ' + fmtBytes(r.bytes_total);
    $('sb-left').textContent = fmtBytes(left);
    $('sb-speed').textContent = (r.speed_bps ? fmtBytes(r.speed_bps) + '/s' : '-');
    $('sb-eta').textContent = r.estimated ? 'unknown' : fmtEta(r.eta_seconds);
  }
  var cur = (r.current || []).map(function(c){ return c.name + ' ' + c.percent + '%'; }).join('  |  ');
  $('banner-files').textContent = (showGrid ? 'Files: ' + (r.files_done || 0) + ' / ' + (r.files_total || 0) + ' | elapsed ' + fmtDur(r.elapsed_seconds) : '') + (cur && showGrid ? ' | now: ' + cur : '');
  $('banner-err').textContent = (cls === 'bad' && r.error) ? r.error : '';
}
function fmtAgo(s) {
  if (s === null || s === undefined) return 'never';
  s = Math.round(Number(s) || 0);
  if (s < 5) return 'just now';
  if (s < 60) return s + 's ago';
  if (s < 3600) return Math.floor(s / 60) + 'm ago';
  if (s < 86400) return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm ago';
  return Math.floor(s / 86400) + 'd ago';
}
function renderBackup(b) {
  if (!b) return;
  var val = '...', st = '', cls = '';
  if (b.state === 'running') { val = '\u23f3 Backup running... ' + fmtDur(b.running_s); st = 'running'; }
  else if (b.state === 'disabled') { val = '\u23f8 OFF'; st = 'disabled'; cls = 'bk-bad'; }
  else if (b.state === 'failed') { val = '\u274c Failed ' + fmtAgo(b.last_fail_ago_s); st = 'failed'; cls = 'bk-bad'; }
  else if (b.state === 'ok') { val = '\u2705 ' + fmtAgo(b.last_ok_ago_s); st = 'ok'; cls = b.overdue ? 'bk-bad' : 'bk-ok'; }
  else { val = '\u23f3 waiting for the first backup'; st = ''; }
  $('bk-val').textContent = val;
  $('bk-val').className = 'value ' + cls;
  $('bk-state').textContent = st;
  var sub = [];
  if (b.state === 'failed' && b.last_ok_ago_s !== null) sub.push('last good backup: ' + fmtAgo(b.last_ok_ago_s));
  if (b.state === 'disabled') sub.push(b.disabled_reason || 'sync is off for this run');
  else {
    if (b.last_duration_s !== null && b.last_duration_s !== undefined && b.state !== 'running') sub.push('took ' + fmtDur(b.last_duration_s));
    sub.push('auto every ' + (b.interval_s >= 7200 ? Math.round(b.interval_s / 3600) + ' h' : Math.round(b.interval_s / 60) + ' min'));
    sub.push(b.ok_count + ' ok / ' + b.fail_count + ' failed since boot');
  }
  if (b.pending) sub.push('manual backup queued');
  $('bk-sub').textContent = sub.join(' \u2022 ');
  var dots = $('bk-dots'); dots.innerHTML = '';
  (b.history || []).forEach(function(h) {
    var sp = document.createElement('span');
    sp.className = h.ok ? 'bk-ok' : 'bk-bad';
    sp.textContent = h.ok ? '\u25cf' : '\u2716';
    sp.title = (h.ok ? 'ok' : 'FAILED') + ' - ' + fmtAgo(h.ago_s) + ' - ' + fmtDur(h.secs);
    dots.appendChild(sp);
  });
  $('bk-err').textContent = (b.state === 'failed' && b.last_error) ? b.last_error : '';
  $('bk-btn').disabled = (b.state === 'running' || b.pending);
}
function requestBackup() {
  var btn = $('bk-btn'); btn.disabled = true; $('bk-msg').textContent = 'Requesting...';
  fetch('/api/backup-now', {method: 'POST', cache: 'no-store'}).then(function(r) {
    return r.json().catch(function(){ return {}; }).then(function(j){ return {status: r.status, j: j}; });
  }).then(function(x) {
    var m = {queued: 'Backup requested - it starts within a second.', already_queued: 'A backup is already queued.',
             running: 'A backup is already running.', error: 'Could not request a backup.'};
    $('bk-msg').textContent = x.status === 401 ? 'Login required.' : (m[x.j.result] || ('Error ' + x.status));
    updateStats();
  }).catch(function() { $('bk-msg').textContent = 'Request failed.'; btn.disabled = false; });
}
function updateStats() {
  return fetch('/api/stats', {cache: 'no-store'}).then(function(r){return r.json();}).then(function(d) {
    var m=d.memory, k=d.disk, c=d.cpu;
    $('platform').textContent = '(' + d.platform + ')';
    $('limits').textContent = c.limit_cores + ' vCPU / ' + m.total_mb + ' MB RAM / ' + k.total_mb + ' MB disk';
    $('mem-val').textContent = m.used_mb + ' MB / ' + m.total_mb + ' MB';
    $('mem-pct').textContent = m.percent + '%';
    $('mem-bar').style.width = m.percent + '%';
    var ms = 'Free: ' + m.free_mb + ' MB • page cache (not counted): ' + m.cache_mb + ' MB';
    if (m.peak_mb) ms += ' • peak: ' + m.peak_mb + ' MB';
    $('mem-sub').textContent = ms;
    if (m.oom_kills) { var w=document.createElement('div'); w.className='warn'; w.textContent='⚠ OOM kills so far: ' + m.oom_kills + ' (a process was killed for using too much RAM)'; $('mem-sub').appendChild(w); }
    $('disk-val').textContent = k.used_mb + ' MB / ' + k.total_mb + ' MB';
    $('disk-pct').textContent = k.percent + '%';
    $('disk-bar').style.width = k.percent + '%';
    var parts = Object.keys(k.parts || {}).map(function(p){return p + ' ' + k.parts[p] + ' MB';}).join(' • ');
    $('disk-sub').textContent = 'Free: ' + k.free_mb + ' MB' + (parts ? ' • ' + parts : '');
    $('cpu-val').textContent = c.percent + '% of ' + c.limit_cores + ' vCPU';
    $('cpu-pct').textContent = c.percent + '%';
    $('cpu-bar').style.width = c.percent + '%';
    $('cpu-sub').textContent = 'Using ' + c.cores_used + ' vCPU • avg 1m/5m/15m: ' + c.avg['1m'] + '% / ' + c.avg['5m'] + '% / ' + c.avg['15m'] + '% • throttled: ' + c.throttled_percent + '%';
    $('uptime').textContent = d.uptime;
    $('foot').textContent = 'Auto-refreshing every 2 seconds (paused while this tab is hidden) • only the container plan allotment, not the host • RAM/CPU from ' + m.source + ' (limits: ' + m.limit_source + '; ' + c.limit_source + ') • disk limit: ' + k.limit_source;
    renderStartup(d.startup);
    renderBackup(d.backup);
    var tbody = $('proc-table'); tbody.innerHTML = '';
    d.processes.forEach(function(p) {
      var tr = document.createElement('tr');
      [p.pid, p.command, p.rss_mb, p.mem + '%', p.cpu + '%'].forEach(function(v){ var td=document.createElement('td'); td.textContent=v; tr.appendChild(td); });
      tbody.appendChild(tr);
    });
    var ct = $('cpu-table'); ct.innerHTML = '';
    (d.processes_cpu || []).forEach(function(p) {
      var tr = document.createElement('tr');
      [p.pid, p.command, p.cpu + '%', p.rss_mb].forEach(function(v){ var td=document.createElement('td'); td.textContent=v; tr.appendChild(td); });
      ct.appendChild(tr);
    });
    var al = $('alerts'); al.innerHTML = '';
    var alerts = (d.alerts || []).slice();
    if (d.startup && d.startup.clean_start) { alerts.push('Drive restore failed, so this run started with a CLEAN history. Drive sync is OFF for this run (the old backup on Drive is safe). Fix Drive and restart to get the history back.'); }
    if (alerts.length) {
      var box = document.createElement('div'); box.className = 'alert';
      alerts.forEach(function(a, i){ if (i) box.appendChild(document.createElement('br')); box.appendChild(document.createTextNode('\u26a0 ' + a)); });
      al.appendChild(box);
    }
    document.title = (alerts.length ? '\u26a0 ' : '') + 'Hermes Live Stats';
  }).catch(function(err) { console.error('Stats fetch error:', err); });
}
var _portsTick = 0;
function updatePorts() {
  return fetch('/api/ports', {cache: 'no-store', credentials: 'same-origin'}).then(function(r) {
    if (r.status === 401 || r.status === 429) { return r.status; }
    if (r.status === 503) { return 503; }
    return r.json();
  }).then(function(d) {
    var tb = $('ports-table'), msg = $('ports-msg');
    if (d === 401) { tb.innerHTML = ''; $('ports-n').textContent = '';
      msg.innerHTML = '&#128274; <a class="dash-link" style="margin:0" href="/_login?next=/memory">Log in</a> to see and open the internal ports.'; return; }
    if (d === 429) { tb.innerHTML = ''; msg.textContent = 'This IP is blocked for a while (too many wrong passwords).'; return; }
    if (d === 503) { tb.innerHTML = ''; msg.textContent = 'Remote port access is off: UI_BASIC_AUTH is not set on the server.'; return; }
    var list = d.ports || [];
    $('ports-n').textContent = '(' + list.length + ')';
    msg.textContent = list.length ? 'Live - refreshes every few seconds.' : 'Nothing else is listening right now.';
    tb.innerHTML = '';
    list.forEach(function(p) {
      var tr = document.createElement('tr'), td = document.createElement('td');
      td.textContent = p.port; tr.appendChild(td);
      td = document.createElement('td'); td.textContent = p.label || ''; tr.appendChild(td);
      td = document.createElement('td'); var a = document.createElement('a');
      a.href = p.path; a.target = '_blank'; a.rel = 'noopener'; a.textContent = location.host + p.path; a.style.color = '#38bdf8';
      td.appendChild(a); tr.appendChild(td); tb.appendChild(tr);
    });
  }).catch(function() {});
}
function loop() {
  if (document.hidden) { setTimeout(loop, 2000); return; }      // hidden tab: no requests -> server goes idle
  if ((_portsTick++ % 2) === 0) { updatePorts(); }               // ports: every 4 s
  updateStats().then(function(){ setTimeout(loop, 2000); }, function(){ setTimeout(loop, 2000); });
}
$('bk-btn').addEventListener('click', requestBackup);
loop();
</script>
</body>
</html>
"""

SILENT_ROUTES = {'/', '/api/stats', '/api/ports', '/picoclaw/status.json'}


def _is_picoclaw_path(path):
    return path == PICOCLAW_PREFIX or path.startswith((PICOCLAW_PREFIX + "/", PICOCLAW_PREFIX + "?"))


_ABS_LINK_RE = re.compile(r'''(\s(?:src|href|action)=["'])/(?!/|picoclaw/)''', re.I)


def rewrite_html_links(html):
    """Best effort: make root-absolute links of the proxied UI work under /picoclaw/ (JS-built URLs are not touched)."""
    return _ABS_LINK_RE.sub(lambda m: m.group(1) + PICOCLAW_PREFIX + "/", html)


_LOGIN_PAGE = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Hermes login</title><style>body{background:#0f172a;color:#f8fafc;font:16px system-ui,sans-serif;display:flex;align-items:center;
justify-content:center;min-height:100vh;margin:0}.c{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:28px;width:340px;max-width:92vw}
h1{font-size:22px;color:#38bdf8;margin:0 0 14px;text-align:center}input{width:100%;box-sizing:border-box;padding:12px;border-radius:8px;
border:1px solid #334155;background:#0f172a;color:#f8fafc;font-size:16px;margin-bottom:12px}button{width:100%;padding:12px;border:0;border-radius:8px;
background:#0ea5e9;color:#fff;font-weight:600;font-size:16px;cursor:pointer}.err{color:#f87171;font-size:14px;margin:10px 0 0;text-align:center}
p{text-align:center;color:#94a3b8}</style></head><body><div class=c>{{BODY}}</div></body></html>"""


class PingHandler(http.server.BaseHTTPRequestHandler):
    # StreamRequestHandler.timeout: a client that connects and then says nothing (bots scanning the public URL, half-open
    # sockets) used to keep one thread for ever (ThreadingHTTPServer, no limit). 60 s is far above any real request here.
    timeout = int(os.environ.get("KEEP_ALIVE_IDLE_TIMEOUT", "60") or "60")

    def log_message(self, format, *args):
        request_line = str(args[0]) if args else ''       # BaseHTTPRequestHandler passes an exception here on timeouts
        for route in SILENT_ROUTES:
            if f'GET {route} ' in request_line or f'HEAD {route} ' in request_line:
                return
        super().log_message(format, *args)

    # ── helpers ──
    def _send(self, code, ctype, body, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # ── access control (shared by /picoclaw, /<port>/, /api/ports and the login form) ──
    def _client_ip(self):
        return GUARD.client_ip(self.headers, self.client_address[0])

    def _blocked_page(self, left):
        body = _LOGIN_PAGE.replace("{{BODY}}", (
            "<h1>&#128683; Blocked</h1><p class=err>Access temporarily blocked.</p>"
            f"<p>Try again in <b>{webguard.human_duration(left)}</b>.</p>"))
        self._send(429, "text/html; charset=utf-8", body, {"Retry-After": str(left), "Cache-Control": "no-store"})

    def _has_session(self):
        return GUARD.valid_cookie(webguard.parse_cookies(self.headers.get("Cookie", "")).get(webguard.COOKIE))

    def _authorized(self, realm="Hermes", must_have_password=False):
        """True when the request may continue; otherwise the response has already been written.
        Accepts the login cookie or HTTP Basic (UI_BASIC_AUTH). Wrong credentials count towards the IP block."""
        if not GUARD.enabled:
            if must_have_password:
                self._send(503, "text/plain; charset=utf-8",
                           "Remote access is switched off: set the UI_BASIC_AUTH environment variable (user:password).")
                return False
            return True                                   # old behaviour: no password configured -> open
        ip = self._client_ip()
        left = GUARD.blocked_for(ip)
        if left:
            self._blocked_page(left)
            return False
        if self._has_session():
            return True
        hdr = self.headers.get("Authorization", "")
        if hdr and GUARD.check_basic(hdr):
            GUARD.record_ok(ip)
            return True
        if hdr:                                            # credentials were sent and are wrong
            _left, blocked = GUARD.record_fail(ip)
            if blocked:
                self._blocked_page(blocked)
                return False
        self._send(401, "text/plain", "Authentication required", {"WWW-Authenticate": f'Basic realm="{realm}"'})
        return False

    def _need_login(self):
        """Port / API access without a session: browsers go to the login form, scripts get a plain 401."""
        if not GUARD.enabled:
            self._send(503, "text/plain; charset=utf-8",
                       "Remote access is switched off: set the UI_BASIC_AUTH environment variable (user:password).")
            return False
        ip = self._client_ip()
        left = GUARD.blocked_for(ip)
        if left:
            self._blocked_page(left)
            return False
        if self._has_session():
            return True
        hdr = self.headers.get("Authorization", "")
        if hdr and GUARD.check_basic(hdr):                 # API clients may also use Basic
            GUARD.record_ok(ip)
            return True
        is_browser_nav = self.command in ("GET", "HEAD") and "text/html" in self.headers.get("Accept", "")
        if hdr:
            # Browsers automatically send /config's Basic Auth header to /config/* subpaths;
            # never count that cached /config header as a brute-force failure on HTML navigation.
            if not (is_browser_nav and config_ui.is_valid_basic(hdr)):
                _l, blocked = GUARD.record_fail(ip)
                if blocked:
                    self._blocked_page(blocked)
                    return False
        if is_browser_nav:
            nxt = urllib.parse.quote(self.path, safe="/?=&%")
            self._send(302, "text/plain", b"", {"Location": "/_login?next=" + nxt, "Cache-Control": "no-store"})
        else:
            self._send(401, "application/json", json.dumps({"error": "login required", "login": "/_login"}),
                       {"Cache-Control": "no-store"})
        return False

    @staticmethod
    def _safe_next(n):
        n = n or "/memory"
        return n if n.startswith("/") and not n.startswith("//") and "\\" not in n and "\n" not in n and "\r" not in n else "/memory"

    def _login(self, method):
        if not GUARD.enabled:
            self._send(503, "text/plain; charset=utf-8",
                       "Remote access is switched off: set the UI_BASIC_AUTH environment variable (user:password).")
            return
        ip = self._client_ip()
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        nxt = self._safe_next((q.get("next") or [""])[0])
        left = GUARD.blocked_for(ip)
        if left:
            self._blocked_page(left)
            return
        err = ""
        if method == "POST":
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 4096)
            except ValueError:
                n = 0
            form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
            nxt = self._safe_next((form.get("next") or [nxt])[0])
            if GUARD.check_password((form.get("password") or [""])[0]):
                GUARD.record_ok(ip)
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
                self._send(303, "text/plain", b"", {
                    "Location": nxt, "Cache-Control": "no-store",
                    "Set-Cookie": f"{webguard.COOKIE}={GUARD.make_cookie()}; Path=/; HttpOnly; SameSite=Lax; "
                                  f"Max-Age={webguard.SESSION_SECS}{secure}"})
                return
            time.sleep(0.7)                                # slows down guessing a little more
            remaining, blocked = GUARD.record_fail(ip)
            if blocked:
                self._blocked_page(blocked)
                return
            err = "Invalid password."
        body = _LOGIN_PAGE.replace("{{BODY}}", (
            "<h1>&#128274; Hermes</h1><form method=post action=\"/_login\">"
            f"<input type=hidden name=next value=\"{html.escape(nxt, quote=True)}\">"
            "<input type=password name=password placeholder=\"Enter your minimum 8-digit password\" autocomplete=current-password autofocus>"
            "<button>Open</button></form>" + (f"<p class=err>{html.escape(err)}</p>" if err else "")))
        self._send(200, "text/html; charset=utf-8", body, {"Cache-Control": "no-store"})

    # ── /api/ports : live list of everything listening inside this container ──
    def _api_ports(self):
        if not self._need_login():
            return
        self._send(200, "application/json", json.dumps({"ports": portproxy.port_list(PUBLIC_PORT), "ts": int(time.time())}),
                   {"Cache-Control": "no-store"})

    # ── /<port>/... : reverse proxy to 127.0.0.1:<port> ──
    def _port_route(self, method):
        pp = portproxy.parse_path(self.path)
        port, rest, query, bare = pp
        if not self._need_login():
            return
        if not (0 < port <= portproxy.MAX_PORT) or port in portproxy.excluded_ports(PUBLIC_PORT):
            self._send(403, "text/plain; charset=utf-8", f"Port {port} cannot be opened through this route.")
            return
        if bare:                                          # /8100  ->  /8100/   (relative links need the slash)
            self._send(302, "text/plain", b"", {"Location": f"/{port}/"})
            return
        if not portproxy.port_open(port):
            self._send(502, "text/html; charset=utf-8",
                       f"<meta charset=utf-8><body style='font:16px system-ui;padding:2rem'>Nothing is listening on "
                       f"port <b>{port}</b> right now.<p><a href='/memory'>&larr; dashboard</a></p>")
            return
        self.command = method
        portproxy.proxy(self, port, rest, query, self._client_ip(), webguard.COOKIE)

    # ── /picoclaw ──
    def _picoclaw(self, method):
        if not self._authorized():
            return
        path = self.path.split("?", 1)[0]
        query = self.path[len(path):]
        if path == PICOCLAW_PREFIX + "/status.json":
            self._send(200, "application/json", json.dumps(picoclaw_status()))
            return
        ui_up = port_open(PICOCLAW_UI_PORT)
        if not ui_up:
            if path in (PICOCLAW_PREFIX, PICOCLAW_PREFIX + "/") and method in ("GET", "HEAD"):
                self._send(200, "text/html; charset=utf-8", STATUS_PAGE)
            else:
                self._send(503, "text/plain", f"PicoClaw web UI is not running on port {PICOCLAW_UI_PORT}")
            return
        if "websocket" in (self.headers.get("Upgrade", "") or "").lower():
            self._send(501, "text/plain", "WebSocket is not supported through this route; open the UI via Tailscale "
                                          f"(http://<hostname>:{PICOCLAW_UI_PORT}/).")
            return
        upstream_path = path[len(PICOCLAW_PREFIX):] or "/"
        url = f"http://{PICOCLAW_HOST}:{PICOCLAW_UI_PORT}{upstream_path}{query}"
        body = None
        length = self.headers.get("Content-Length")
        if length:
            try:
                body = self.rfile.read(int(length))
            except Exception:  # noqa: BLE001
                body = None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP_HEADERS}
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                self._relay(resp.status, resp.getheaders(), resp.read())
        except urllib.error.HTTPError as e:
            data = b""
            try:
                data = e.read()
            except Exception:  # noqa: BLE001
                pass
            self._relay(e.code, list(e.headers.items()) if e.headers else [], data)
        except Exception as e:  # noqa: BLE001
            self._send(502, "text/plain", f"PicoClaw UI proxy error: {e}")

    def _relay(self, status, headers, data):
        ctype = ""
        out = []
        for k, v in headers:
            if k.lower() in HOP_BY_HOP_HEADERS:
                continue
            if k.lower() == "content-type":
                ctype = v
            out.append((k, v))
        if "text/html" in ctype.lower():
            data = rewrite_html_links(data.decode("utf-8", "replace")).encode("utf-8")
        self.send_response(status)
        for k, v in out:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    # ── /config/files : full /root file manager & real-time editor ──
    def _config_files_route(self, method):
        if not self._need_login():
            return
        self.command = method
        config_panel.handle(self, method)

    # ── routes ──
    def do_GET(self):
        route = self.path.split("?", 1)[0]
        if route == "/config":
            config_ui.handle(self, "GET")
        elif config_panel.is_config_path(self.path):
            self._config_files_route("GET")
        elif portproxy.parse_path(self.path):
            self._port_route("GET")
        elif route == "/_login":
            self._login("GET")
        elif route == "/_logout":
            self._send(303, "text/plain", b"", {"Location": "/_login", "Cache-Control": "no-store",
                                                "Set-Cookie": f"{webguard.COOKIE}=; Path=/; Max-Age=0; HttpOnly"})
        elif route == "/api/ports":
            self._api_ports()
        elif _is_picoclaw_path(self.path):
            self._picoclaw("GET")
        elif route == '/memory':
            self._send(200, 'text/html; charset=utf-8', HTML_PAGE)
        elif route == '/api/stats':
            self._send(200, 'application/json', json.dumps(get_stats()), {"Cache-Control": "no-store"})
        elif route == '/startup-ready':
            # start.sh calls this when the restore is finished. Only from this machine: a stranger must not be able
            # to hide the "restoring" banner by opening the URL.
            if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                self._send(403, 'text/plain', b"forbidden")
                return
            set_startup_ready()
            self._send(200, 'text/plain', b"OK")
        else:
            self._send(200, 'text/html', b"Hermes Agent is Alive and Running!")

    def _write_method(self, method):
        if portproxy.parse_path(self.path):
            self._port_route(method)
        elif config_panel.is_config_path(self.path):
            self._config_files_route(method)
        elif _is_picoclaw_path(self.path):
            self._picoclaw(method)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):
        if self.path.split("?", 1)[0] == "/config":
            config_ui.handle(self, "POST")
            return
        if self.path.split("?", 1)[0] == "/_login":
            self._login("POST")
            return
        if self.path.split("?", 1)[0] == "/api/backup-now":
            if not self._authorized():          # UI_BASIC_AUTH (when set) protects the button too
                return
            res = backup_status.request_now()
            self._send(200 if res != "error" else 500, "application/json", json.dumps({"result": res}),
                       {"Cache-Control": "no-store"})
            return
        self._write_method("POST")

    def do_PUT(self):
        self._write_method("PUT")

    def do_DELETE(self):
        self._write_method("DELETE")

    def do_PATCH(self):
        self._write_method("PATCH")

    def do_HEAD(self):
        if portproxy.parse_path(self.path):
            self._port_route("HEAD")
        elif config_panel.is_config_path(self.path):
            self._config_files_route("HEAD")
        elif _is_picoclaw_path(self.path):
            self._picoclaw("HEAD")
        else:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()


if __name__ == "__main__":
    try:    # file-manager API for the tgstorage "Machines" page: 127.0.0.1 only, reaches the tailnet via tailscale serve (see start.sh)
        import fsd; fsd.start()
    except Exception as e:
        print(f"fsd: not started: {e}", flush=True)
    port = PUBLIC_PORT
    # Threaded: a slow request (UI proxy, many pollers) must never block the platform's health check on "/".
    http.server.ThreadingHTTPServer.daemon_threads = True
    httpd = http.server.ThreadingHTTPServer(('0.0.0.0', port), PingHandler)
    print(f"Ping server running on port {port} with /memory stats page and /picoclaw route...")
    httpd.serve_forever()
