#!/usr/bin/env bash
# BeoSound 5c — WPE WebKit kiosk (X-free replacement for the Chromium kiosk)
#
# Runs the UI in WPE WebKit via `cog`, on KMS, with no Xorg.  Used either by
# hand (evaluation) or as the ExecStart of beo-ui-wpe.service.
#
# By hand — stop the Chromium kiosk first so the display is free:
#
#     sudo systemctl stop beo-ui
#     sudo bash services/ui-wpe.sh
#
# To return to the Chromium kiosk at any time:
#
#     (Ctrl-C here, then)  sudo systemctl start beo-ui
#
# cog is not optional: libwpewebkit ships no standalone binary, so cog *is*
# the WPE launcher.  We run it straight on DRM/KMS with no compositor —
# lightest path, and nothing draws a mouse pointer.
#
# The auto-picked 'modeset' renderer uses dumb buffers and dies with
# "failed to create framebuffer: Invalid argument" on vc4, so we force
# renderer=gles (override via COG_DRM_PARAMS).
#
# Fallback, if a cog/WPE upgrade ever breaks the drm platform: cage (the
# wlroots kiosk compositor) + `cog --platform=wl` was verified working here
# too.  It costs a compositor's worth of RAM, and wlroots draws its own
# pointer that must be hidden with a transparent xcursor theme *named*
# "default" first on XCURSOR_PATH — cage 0.2 loads the theme with a NULL
# name, so XCURSOR_THEME is ignored.
#
# Root is required: cog/cage must become DRM master.  Run as root, libseat
# uses its builtin backend; as a plain SSH user it cannot claim the VT
# ("Could not set VT mode ... Operation not permitted") and nothing renders.
#
# Video (Spotify Canvas / music video) is deliberately out of scope for the
# WPE migration, so no GStreamer codec setup is attempted here.

set -u

# Crash recovery: relaunch the browser if it exits, mirroring ui.sh.  Disabled
# (single run, exit on quit) when RUN_ONCE=1 — handy for interactive testing.
RUN_ONCE="${RUN_ONCE:-0}"
MAX_CRASHES=10
CRASH_RESET_TIME=300  # a run longer than this resets the crash counter

URL="http://localhost"

# cog's DRM platform parameters.  renderer=gles is required on vc4 (see header).
DRM_PARAMS="${COG_DRM_PARAMS:-renderer=gles}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] ui-wpe: $*"; }

# cog needs XDG_RUNTIME_DIR (Wayland/fdo socket dir). systemd gives the login
# user one at /run/user/<uid>; create a private fallback if we're bare (e.g.
# a raw ssh session without lingering).
if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ ! -d "${XDG_RUNTIME_DIR}" ]; then
  export XDG_RUNTIME_DIR="/tmp/xdg-runtime-$(id -u)"
  mkdir -p "$XDG_RUNTIME_DIR"
  chmod 700 "$XDG_RUNTIME_DIR"
  log "XDG_RUNTIME_DIR was unset — using $XDG_RUNTIME_DIR"
fi

if ! command -v cog &>/dev/null; then
  log "ERROR: 'cog' not installed. Install with: sudo apt install -y cog"
  exit 1
fi

# Refuse to fight X for the display — if the Chromium kiosk is still up, its
# Xorg holds DRM master and cog's drm platform will fail to modeset.
if pgrep -x Xorg &>/dev/null || pgrep -x chromium &>/dev/null || pgrep -x chromium-browser &>/dev/null; then
  log "ERROR: Xorg/Chromium still running — DRM is busy."
  log "Stop the Chromium kiosk first:  sudo systemctl stop beo-ui"
  exit 1
fi

# Wait for the local HTTP UI to be serving (same contract as ui.sh).
log "Waiting for HTTP server on port 80..."
for i in {1..30}; do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' http://localhost/ 2>/dev/null)" = "200" ]; then
    log "HTTP server ready"; break
  fi
  [ "$i" -eq 30 ] && log "HTTP not ready after 15s — launching anyway"
  sleep 0.5
done

# Expose the WebKit remote inspector — the WPE equivalent of Chromium's
# --remote-debugging-port.  Must be a bind address the inspector can listen
# on; 0.0.0.0 makes it try to *connect* there instead and log "Connection
# refused" on every start.
export WEBKIT_INSPECTOR_SERVER="${WEBKIT_INSPECTOR_SERVER:-127.0.0.1:9223}"

# Disable DMABUF/video sinks we don't need; keeps startup lean on Pi Zero.
export WEBKIT_DISABLE_COMPOSITING_MODE="${WEBKIT_DISABLE_COMPOSITING_MODE:-0}"

BROWSER_CMD=(cog --platform=drm -O "$DRM_PARAMS" "$URL")

# Stop cleanly on SIGTERM (systemctl stop) instead of restarting the browser.
STOPPING=0
BROWSER_PID=""
trap 'STOPPING=1; [ -n "$BROWSER_PID" ] && kill -TERM "$BROWSER_PID" 2>/dev/null; exit 0' SIGTERM SIGINT

if [ "$RUN_ONCE" = "1" ]; then
  log "Launching WPE WebKit (drm, $DRM_PARAMS, single run) at $URL"
  exec "${BROWSER_CMD[@]}"
fi

# Crash-recovery loop (mirrors ui.sh).  Backgrounded + `wait` so the SIGTERM
# trap above can run: bash defers traps until a foreground command finishes.
CRASH_COUNT=0
while true; do
  log "Launching WPE WebKit (drm, $DRM_PARAMS) at $URL (crash count: $CRASH_COUNT)"
  START_TIME=$(date +%s)

  "${BROWSER_CMD[@]}" &
  BROWSER_PID=$!
  wait "$BROWSER_PID"
  EXIT_CODE=$?
  BROWSER_PID=""

  [ "$STOPPING" -eq 1 ] && exit 0

  RUN_TIME=$(( $(date +%s) - START_TIME ))
  log "Browser exited with code $EXIT_CODE after ${RUN_TIME}s"

  if [ "$RUN_TIME" -gt "$CRASH_RESET_TIME" ]; then
    CRASH_COUNT=0
    log "Stable run, reset crash count"
  else
    CRASH_COUNT=$((CRASH_COUNT + 1))
  fi

  if [ "$CRASH_COUNT" -ge "$MAX_CRASHES" ]; then
    log "Too many crashes ($CRASH_COUNT), waiting 60s before restart..."
    sleep 60
    CRASH_COUNT=0
  else
    sleep 2
  fi
done
