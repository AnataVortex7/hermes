#!/usr/bin/env python3
"""Find the CURRENT WhatsApp Web client version so nobody has to set WHATSAPP_CLIENT_VERSION by hand.

WhatsApp answers "Client outdated (405)" (and never shows a QR) when whatsmeow's built-in version is old. The patched
PicoClaw reads the file written here (WHATSAPP_VERSION_FILE, default /tmp/wa_version.txt, used while it is < 24 h old)
before it connects. Sources, best first:
  1. web.whatsapp.com           ("client_revision":N  ->  2.3000.N)   what whatsmeow itself uses
  2. wppconnect wa-version list (GitHub, versions.json)                reachable even when web.whatsapp.com is blocked
  3. whatsmeow main on GitHub   (store/clientpayload.go waVersion)     may lag behind
Used by: start.sh at boot (``python3 /app/wa_version.py``) and by wa_qr.py, which re-resolves + reloads the gateway
automatically when the log shows 405. Stdlib only; every network step is best effort.
"""
import os
import json
import re
import shutil
import subprocess
import sys
import urllib.request

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")
WEB_URL = "https://web.whatsapp.com/"
GITHUB_URL = "https://raw.githubusercontent.com/tulir/whatsmeow/main/store/clientpayload.go"
WPPCONNECT_URL = "https://raw.githubusercontent.com/wppconnect-team/wa-version/main/versions.json"
REVISION_RE = re.compile(r'"client_revision":(\d+),')
MANIFEST_RE = re.compile(r'data-btmanifest="(\d+)_main"')
GO_RE = re.compile(r"waVersion\s*=\s*WAVersionContainer\{\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\}")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def version_file():
    return os.environ.get("WHATSAPP_VERSION_FILE", "").strip() or "/tmp/wa_version.txt"


def _get(url, timeout=12):
    """GET as text. web.whatsapp.com answers HTTP 400 to some urllib header sets while curl works, so: urllib with
    minimal curl-like headers first, then the real curl binary (the image has it), then a browser-like header set."""
    last = None
    for headers in ({"User-Agent": "curl/8.5.0", "Accept": "*/*"}, None):
        try:
            if headers is None:
                headers = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                           "Accept-Language": "en-US,en;q=0.9", "Sec-Fetch-Mode": "navigate"}
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(3_000_000).decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            last = exc
        if headers.get("User-Agent") == "curl/8.5.0" and shutil.which("curl"):
            try:
                out = subprocess.run(["curl", "-s", "-L", "-m", str(timeout), url], capture_output=True, timeout=timeout + 3)
                if out.returncode == 0 and out.stdout:
                    return out.stdout[:3_000_000].decode("utf-8", "replace")
            except Exception as exc:  # noqa: BLE001
                last = exc
    raise last or OSError("fetch failed")


def from_web(fetch=_get):
    text = fetch(WEB_URL)
    m = MANIFEST_RE.search(text) or REVISION_RE.search(text)      # data-btmanifest="1057552367_main" | "client_revision":N
    return f"2.3000.{int(m.group(1))}" if m else None


def from_wppconnect(fetch=_get):
    """Newest entry of wppconnect-team/wa-version versions.json (entries look like '2.3000.1057525921-alpha')."""
    data = json.loads(fetch(WPPCONNECT_URL))
    names = [data.get("currentAlpha"), data.get("currentVersion")] + [v.get("version") for v in data.get("versions", [])
                                                                         if isinstance(v, dict)]
    found = [re.match(r"(\d+\.\d+\.\d+)", n).group(1) for n in names if isinstance(n, str) and re.match(r"\d+\.\d+\.\d+", n)]
    return max(found, key=key) if found else None


def from_github(fetch=_get):
    m = GO_RE.search(fetch(GITHUB_URL))
    return ".".join(m.groups()) if m else None


def key(version):
    return tuple(int(x) for x in version.split("."))


def candidates(fetch=_get):
    """Every version the sources know, newest first (errors of single sources are ignored)."""
    found = []
    for source in (from_web, from_wppconnect, from_github):
        try:
            v = source(fetch)
        except Exception:  # noqa: BLE001 - blocked host, timeout, ...
            continue
        if v and VERSION_RE.match(v) and v not in found:
            found.append(v)
    return sorted(found, key=key, reverse=True)


def resolve(exclude=(), fetch=_get):
    """Newest known version that is not in `exclude` (versions WhatsApp already rejected), else None."""
    for v in candidates(fetch):
        if v not in set(exclude):
            return v
    return None


def write(version):
    path = version_file()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(version + "\n")
    os.replace(tmp, path)


def main():
    v = resolve()
    if not v:
        print("wa_version: could not determine the latest WhatsApp version (the patched PicoClaw will try on its own)")
        return 1
    write(v)
    print(f"wa_version: WhatsApp client version {v} -> {version_file()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
