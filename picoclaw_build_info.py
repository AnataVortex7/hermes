#!/usr/bin/env python3
"""Tell which PicoClaw commit is built into this image, and whether it is the LATEST one on the fork.

The Dockerfile records (in /etc/picoclaw-build/): repo, ref, commit (sha read from the GitHub tarball), commit.json
(message/author/date, best effort), source (fork | release) and built_at. At boot start.sh runs

    python3 /app/picoclaw_build_info.py --notify

which prints the report to the log AND sends it to Telegram (same ids as notify.py). It then asks GitHub for the
current head of the fork branch and compares: same sha = LATEST, different sha = OLD (and lists the newer commits).
Never raises - a failed check must not break the boot. Disable the Telegram message with PICOCLAW_INFO_NOTIFY=0.
Optional env: GITHUB_TOKEN (private fork / rate limit), PICOCLAW_BUILD_DIR (default /etc/picoclaw-build).
"""
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

BUILD_DIR = os.environ.get("PICOCLAW_BUILD_DIR", "/etc/picoclaw-build")
IST = timezone(timedelta(hours=5, minutes=30))


def _read(name: str) -> str:
    try:
        with open(os.path.join(BUILD_DIR, name), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _read_json(name: str):
    try:
        return json.loads(_read(name) or "null")
    except ValueError:
        return None


def _get_json(url: str):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "hermes-build-info"}
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("PICOCLAW_GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[build-info] {url}: {e}", file=sys.stderr)
        return None


def latest_head(repo: str, ref: str):
    """-> (sha, commit-json-or-None) of the branch head on GitHub, or ("", None)."""
    data = _get_json(f"https://api.github.com/repos/{repo}/commits/{ref}")
    if isinstance(data, dict) and data.get("sha"):
        return data["sha"], data
    try:  # no API (rate limit?): git ls-remote needs no API quota
        out = subprocess.run(["git", "ls-remote", f"https://github.com/{repo}.git", f"refs/heads/{ref}"],
                             capture_output=True, text=True, timeout=20).stdout.split()
        if out:
            return out[0], None
    except Exception as e:  # noqa: BLE001
        print(f"[build-info] git ls-remote: {e}", file=sys.stderr)
    return "", None


def newer_commits(repo: str, built: str, latest: str):
    """-> (ahead_by, [one-line messages]) for built...latest, or (None, [])."""
    data = _get_json(f"https://api.github.com/repos/{repo}/compare/{built}...{latest}")
    if not isinstance(data, dict):
        return None, []
    msgs = [((c.get("commit") or {}).get("message") or "").split("\n")[0] for c in data.get("commits") or []]
    return data.get("ahead_by"), msgs


def _when(commit_json) -> str:
    try:
        iso = commit_json["commit"]["author"]["date"]
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(IST).strftime("%d %b %Y %H:%M IST")
    except Exception:  # noqa: BLE001
        return ""


def _describe(sha: str, cj) -> list:
    lines = [f"commit {sha[:7]}" + (f"  ({_when(cj)})" if cj and _when(cj) else "")]
    if cj:
        msg = ((cj.get("commit") or {}).get("message") or "").split("\n")[0]
        who = ((cj.get("commit") or {}).get("author") or {}).get("name") or ""
        if msg:
            lines.append(f"  \"{msg[:120]}\"" + (f" - {who}" if who else ""))
    return lines


def build_report(lookup=latest_head, compare=newer_commits) -> str:
    repo, ref = _read("repo"), _read("ref")
    source, sha = _read("source"), _read("commit")
    version = ""
    try:
        with open("/etc/picoclaw-version", encoding="utf-8") as f:
            version = f.read().strip()
    except OSError:
        pass
    out = ["🧩 PicoClaw build info (deploy)", f"Binary: {version or 'unknown'}"]
    if source == "release":
        out += ["❌ Fork build वापरली गेली नाही - plain release binary चालतोय (source build FAIL झाली).",
                "→ deploy build log मध्ये 'SOURCE BUILD FAILED' शोधा; fork मधले changes apply झालेले नाहीत."]
        return "\n".join(out)
    out.append(f"Source: {repo or '?'} @ {ref or '?'}")
    built_at = _read("built_at")
    if built_at:
        out.append(f"Image built: {built_at}")
    if not sha:
        out.append("⚠️ Build commit समजला नाही (tarball मध्ये commit id नव्हता).")
        return "\n".join(out)
    out.append("Built commit:")
    out += ["  " + l for l in _describe(sha, _read_json("commit.json"))]
    latest, lj = lookup(repo, ref) if repo and ref else ("", None)
    if not latest:
        out.append("❓ Fork वरचा latest commit तपासता आला नाही (network/GitHub).")
    elif latest == sha:
        out.append("✅ LATEST - fork च्या सर्वात नवीन commit वरून build झालंय.")
    else:
        n, msgs = compare(repo, sha, latest)
        out.append(f"⚠️ OLD - fork वर {n if n is not None else 'काही'} नवीन commit(s) आहेत "
                   f"({sha[:7]} → {latest[:7]}).")
        for m in msgs[-5:]:
            out.append(f"  • {m[:100]}")
        if not msgs:
            out += ["  latest: " + l for l in _describe(latest, lj)]
        out.append("→ 'Clear build cache & redeploy' करा, किंवा Dockerfile मध्ये PICOCLAW_REF = नवीन commit sha ठेवा.")
    return "\n".join(out)


def main() -> None:
    try:
        text = build_report()
    except Exception as e:  # noqa: BLE001
        text = f"🧩 PicoClaw build info: तपासताना error: {e}"
    print(text)
    if "--notify" in sys.argv and os.environ.get("PICOCLAW_INFO_NOTIFY", "1") != "0":
        try:
            subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "notify.py"), text],
                           timeout=80, check=False)
        except Exception as e:  # noqa: BLE001
            print(f"[build-info] notify failed: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
