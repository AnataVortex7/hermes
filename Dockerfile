FROM docker.io/tailscale/tailscale:stable AS tailscale

# PicoClaw built from source with:
#   * WhatsApp NATIVE support (-tags whatsapp_native, whatsmeow in-process, pure Go - no CGO needed). The official release
#     binaries do NOT contain it (docs/guides/chat-apps.md: "build with -tags whatsapp_native").
#   * our own changes (summary fix, /log /waqr /waallow commands, WhatsApp QR/version hooks) - they live in the fork.
# Best effort: if cloning / patching / building fails (network, low build RAM) /out stays empty and the final image
# simply keeps the plain release binary installed below (works for Telegram, but has NO WhatsApp - the startup log says so).
FROM docker.io/library/golang:1.25-bookworm AS picobuild
ARG PICOCLAW_WHATSAPP=on
ARG PICOCLAW_BUILD=on
ENV CGO_ENABLED=0 GOMEMLIMIT=1200MiB
# PicoClaw source comes from OUR FORK (default branch: hermes), downloaded at build time - nothing is vendored in this repo.
# Push your changes to AnataVortex7/picoclaw @ hermes, then just redeploy: the downloaded tarball content changes, so the
# layer cache is invalidated and the binary is rebuilt. (If your platform still reuses an old layer, use "Clear build cache
# & deploy", or pin an exact commit: --build-arg PICOCLAW_REF=<commit-sha>.) The fork must be PUBLIC.
ARG PICOCLAW_REPO=AnataVortex7/picoclaw
ARG PICOCLAW_REF=hermes
ADD https://github.com/${PICOCLAW_REPO}/archive/${PICOCLAW_REF}.tar.gz /tmp/picoclaw-src.tar.gz
# Record WHICH commit this is: GitHub puts the commit sha into the tarball header (git get-tar-commit-id), details come from
# the API (best effort). picoclaw_build_info.py reports it at boot (log + Telegram) and compares it with the fork's latest.
RUN set -e; mkdir -p /src /out; \
    (gzip -dc /tmp/picoclaw-src.tar.gz | git get-tar-commit-id > /out/commit 2>/dev/null) || : > /out/commit; \
    tar -xzf /tmp/picoclaw-src.tar.gz -C /src --strip-components=1; rm -f /tmp/picoclaw-src.tar.gz; \
    SHA="$(cat /out/commit)"; \
    if [ -n "$SHA" ]; then curl -fsS -m 20 -H "Accept: application/vnd.github+json" \
         "https://api.github.com/repos/${PICOCLAW_REPO}/commits/${SHA}" -o /out/commit.json || rm -f /out/commit.json; fi; \
    echo ">> PicoClaw source: ${PICOCLAW_REPO}@${PICOCLAW_REF} commit ${SHA:-unknown}"
# PICOCLAW_REQUIRE_FORK=on: if the fork build fails, FAIL the deploy (the running instance stays on the old, working
# version) instead of silently shipping the plain release binary without WhatsApp native / persona / media.
ARG PICOCLAW_REQUIRE_FORK=off
RUN mkdir -p /out; \
    if [ "$PICOCLAW_BUILD" = "on" ]; then \
      ( set -e; \
        TAGS="goolm,stdjson"; SUFFIX="+summaryfix"; \
        [ "$PICOCLAW_WHATSAPP" = "on" ] && TAGS="$TAGS,whatsapp_native" && SUFFIX="$SUFFIX+whatsapp"; \
        cd /src; \
        echo ">> building picoclaw (fork source) with tags: $TAGS"; \
        BSHA=$(sed -n 's/.*"sha": *"\([0-9a-f]\{8\}\).*/\1/p' /out/commit.json 2>/dev/null | head -1); \
        go build -p 1 -tags "$TAGS" -ldflags "-s -w -X github.com/sipeed/picoclaw/pkg/config.Version=hermes-${BSHA:-src}" -o /out/picoclaw ./cmd/picoclaw; \
        /out/picoclaw --help >/dev/null 2>&1 || true; \
        if [ "$PICOCLAW_WHATSAPP" = "on" ]; then \
          go version -m /out/picoclaw | grep -q 'go.mau.fi/whatsmeow' || { echo "whatsmeow is NOT in the binary"; exit 1; }; \
        fi; \
        echo "$SUFFIX" > /out/suffix \
      ) || { echo "### PICOCLAW SOURCE BUILD FAILED - using the plain release binary (no WhatsApp native)"; \
            if [ "$PICOCLAW_REQUIRE_FORK" = "on" ]; then echo "### PICOCLAW_REQUIRE_FORK=on -> failing the build instead of shipping the old binary"; exit 1; fi; \
            rm -f /out/picoclaw /out/suffix; }; \
    else echo "PICOCLAW_BUILD=$PICOCLAW_BUILD - skipping the source build"; fi

FROM python:3.10-slim

ARG PICOCLAW_REPO=AnataVortex7/picoclaw
ARG PICOCLAW_REF=hermes

# Install tools + libatomic1 (Node.js साठी)
RUN apt-get update && apt-get install -y procps curl git sudo bash unzip libatomic1 ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# PicoClaw (single static Go binary, very low RAM) - PINNED version, so every rebuild/restart/redeploy gets
# exactly the same binary. Downloaded straight from the release URL: no GitHub API call (no rate limit, no JSON parsing).
# To move to another version change ONLY this line (or --build-arg PICOCLAW_VERSION=vX.Y.Z), after reading the release notes.
ARG PICOCLAW_VERSION=v0.3.1
RUN set -e; \
    case "$(uname -m)" in \
      x86_64)  ASSET=picoclaw_Linux_x86_64.tar.gz ;; \
      aarch64) ASSET=picoclaw_Linux_arm64.tar.gz ;; \
      *) echo "unsupported arch $(uname -m)"; exit 1 ;; \
    esac; \
    case "$PICOCLAW_VERSION" in latest|"") echo "PICOCLAW_VERSION must be a fixed tag like v0.3.1, not 'latest'"; exit 1 ;; esac; \
    URL="https://github.com/sipeed/picoclaw/releases/download/${PICOCLAW_VERSION}/${ASSET}"; \
    echo "Installing PicoClaw ${PICOCLAW_VERSION} from $URL"; \
    mkdir -p /tmp/pc && curl -fsSL --retry 5 --retry-delay 3 "$URL" | tar -xz -C /tmp/pc; \
    install -m 0755 "$(find /tmp/pc -type f -name picoclaw | head -n1)" /usr/local/bin/picoclaw; \
    rm -rf /tmp/pc; echo "$PICOCLAW_VERSION" > /etc/picoclaw-version; \
    picoclaw --help >/dev/null 2>&1 || true

# Swap in the source-built binary when the picobuild stage produced one. /etc/picoclaw-build/ = what picoclaw_build_info.py reports.
COPY --from=picobuild /out/ /tmp/picoclaw-patched/
RUN mkdir -p /etc/picoclaw-build; \
    echo "${PICOCLAW_REPO}" > /etc/picoclaw-build/repo; echo "${PICOCLAW_REF}" > /etc/picoclaw-build/ref; \
    date -u +%Y-%m-%dT%H:%M:%SZ > /etc/picoclaw-build/built_at; \
    if [ -x /tmp/picoclaw-patched/picoclaw ]; then \
      install -m 0755 /tmp/picoclaw-patched/picoclaw /usr/local/bin/picoclaw; \
      echo "${PICOCLAW_VERSION}$(cat /tmp/picoclaw-patched/suffix 2>/dev/null)" > /etc/picoclaw-version; \
      echo fork > /etc/picoclaw-build/source; \
      cp /tmp/picoclaw-patched/commit /tmp/picoclaw-patched/commit.json /etc/picoclaw-build/ 2>/dev/null || true; \
      echo "Using SOURCE-BUILT PicoClaw $(cat /etc/picoclaw-version) commit $(cat /etc/picoclaw-build/commit 2>/dev/null)"; \
    else echo release > /etc/picoclaw-build/source; \
      echo "Using plain release PicoClaw ${PICOCLAW_VERSION} (no WhatsApp native, no summary fix)"; fi; \
    rm -rf /tmp/picoclaw-patched

# Playwright + Chromium, baked into the image (so it survives restarts).
# --with-deps pulls the system libs Chromium needs.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pw
RUN pip install --no-cache-dir pymongo dnspython requests beautifulsoup4 playwright && \
    playwright install --with-deps chromium && \
    rm -rf /var/lib/apt/lists/* /root/.cache/pip

# Baseline of the apt packages that belong to the IMAGE. persist.py compares against it, so every package you install
# later (by any means: apt, apt-get, dpkg ...) is remembered and re-installed after a restart.
RUN apt-mark showmanual | sort > /etc/image-apt-manual

# Tailscale (official static binaries, run in userspace mode - no TUN device needed)
COPY --from=tailscale /usr/local/bin/tailscaled /usr/local/bin/tailscaled
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscale

WORKDIR /app

COPY keep_alive.py /app/keep_alive.py
COPY config_panel.py /app/config_panel.py
COPY fsd.py /app/fsd.py
COPY termd.py /app/termd.py
COPY persist.py /app/persist.py
COPY tg_backup.py /app/tg_backup.py
COPY webguard.py /app/webguard.py
COPY portproxy.py /app/portproxy.py
COPY sysstats.py /app/sysstats.py
COPY restore_progress.py /app/restore_progress.py
COPY backup_status.py /app/backup_status.py
COPY ram_guard.py /app/ram_guard.py
COPY start.sh /app/start.sh
# hub_agent.py is optional (the wildcard does not fail when it is absent)
COPY run.sh config_ui.py config_schema.json hub_agent.py* /app/
RUN chmod +x /app/run.sh
ENV PROJECT_NAME="hermes-main"
COPY setup_picoclaw.py /app/setup_picoclaw.py
COPY llm_proxy.py /app/llm_proxy.py
COPY notify.py /app/notify.py
COPY picoclaw_build_info.py /app/picoclaw_build_info.py
RUN pip install --no-cache-dir "qrcode[pil]"
COPY log_command.py /app/log_command.py
COPY unlock_command.py /app/unlock_command.py
COPY wa_qr.py /app/wa_qr.py
COPY wa_allow.py /app/wa_allow.py
COPY wa_version.py /app/wa_version.py
RUN chmod +x /app/start.sh

# tgbak = backup/restore client for the tgstorage server (Python stdlib only). Replaces rclone.
COPY tgbak.py /usr/local/bin/tgbak
RUN chmod +x /usr/local/bin/tgbak

COPY bin/ /app/bin/
RUN chmod +x /app/bin/*
ENV PATH="/app/bin:${PATH}"

# RAM optimization environment variables
ENV PYTHONOPTIMIZE=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV NODE_OPTIONS="--max-old-space-size=256"
ENV MALLOC_ARENA_MAX=2

EXPOSE 10000
CMD ["bash", "-c", "if [ -f /app/hub_agent.py ]; then exec python3 /app/hub_agent.py --exec /app/run.sh; else exec /app/run.sh; fi"]
# CMD ["/app/start.sh"]
