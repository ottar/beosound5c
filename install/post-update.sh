#!/bin/bash
# Post-update migration — run as root after each OTA update.
# Handles system-level changes that the service user can't do:
#   - service files: refreshes /etc/systemd/system/beo-*.service from repo templates
#   - sudoers: writes the current NOPASSWD entries
#   - tone filter-chain: syncs install/configs/53-beosound5c-tone.conf into
#     /etc/pipewire/filter-chain.conf.d/ and bounces the user's filter-chain
#     service if the conf changed
#   - daemon-reload: picks up any changed service definitions
#   - pip packages: installs any new Python dependencies
#
# Idempotent — safe to run multiple times.
#
# Called automatically by the OTA updater (input.py) via:
#   sudo <base>/install/post-update.sh
# Can also be run manually after a git pull:
#   sudo ./install/post-update.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BASE_DIR="$(dirname "$SCRIPT_DIR")"

# SUDO_USER is set by sudo; fall back to the owner of the base directory
SERVICE_USER="${SUDO_USER:-$(stat -c '%U' "$BASE_DIR")}"
SERVICE_HOME=$(getent passwd "$SERVICE_USER" | cut -d: -f6)
SERVICE_UID=$(id -u "$SERVICE_USER")

log() { echo "[post-update] $*"; }

log "Starting (base=$BASE_DIR, user=$SERVICE_USER)"

# ── 0. Sync vendored git submodules (external/) ─────────────────────────────
# Git installs get/refresh submodules here. OTA release tarballs contain no
# submodule files, but the OTA rsync runs without --delete, so a previously
# initialised external/ copy survives tarball updates untouched.
if [ -d "$BASE_DIR/.git" ] && command -v git &>/dev/null; then
    if sudo -u "$SERVICE_USER" git -C "$BASE_DIR" submodule update --init --recursive; then
        log "Submodules synced"
    else
        log "WARNING: submodule sync failed — vendored libraries may be missing"
    fi
fi

# ── 1. Refresh installed systemd service files ───────────────────────────────
# OTA rsync only updates ~/beosound5c/services/system/ templates. This step
# re-stamps every registry-listed service into /etc/systemd/system/ so that
# changes (e.g. port, capabilities, env vars) take effect on next restart.
# Services NEW to the registry are installed too — installing a unit file
# doesn't enable or start it; reconcile-services.sh decides what runs.
TEMPLATE_DIR="$BASE_DIR/services/system"
SYSTEMD_DIR="/etc/systemd/system"
CHANGED=0

source "$TEMPLATE_DIR/service-registry.sh"

for template in "$TEMPLATE_DIR"/beo-*.service; do
    svc="$(basename "$template")"
    target="$SYSTEMD_DIR/$svc"
    if [ ! -f "$target" ]; then
        # Only install new units that the registry knows about
        printf '%s\n' "${ALL_SERVICES[@]}" | grep -qx "$svc" || continue
    fi

    new=$(sed \
        -e "s|__USER__|$SERVICE_USER|g" \
        -e "s|__HOME__|$SERVICE_HOME|g" \
        -e "s|__UID__|$SERVICE_UID|g" \
        "$template")

    if [ "$(cat "$target")" != "$new" ]; then
        echo "$new" > "$target"
        log "Updated $svc"
        CHANGED=$((CHANGED + 1))
    fi
done

[ "$CHANGED" -gt 0 ] && log "$CHANGED service file(s) updated" || log "Service files unchanged"

# ── 2. Sudoers ────────────────────────────────────────────────────────────────
SUDOERS_FILE="/etc/sudoers.d/beosound5c"
POST_UPDATE_PATH="$BASE_DIR/install/post-update.sh"

cat > /tmp/beo-sudoers-new << EOF
# BeoSound 5c — UI kiosk and config management
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/pkill, /usr/bin/fbi, /usr/bin/plymouth, /sbin/reboot, /usr/sbin/reboot
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/tee /etc/beosound5c/config.json
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/cat /etc/beosound5c/secrets.env
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/tee /etc/beosound5c/secrets.env
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/systemctl restart beo-*
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/systemctl stop beo-*
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/systemctl start beo-*
$SERVICE_USER ALL=(ALL) NOPASSWD: $POST_UPDATE_PATH
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/bash $BASE_DIR/services/system/reconcile-services.sh
EOF

visudo -c -f /tmp/beo-sudoers-new
cp /tmp/beo-sudoers-new "$SUDOERS_FILE"
chmod 440 "$SUDOERS_FILE"
rm /tmp/beo-sudoers-new
log "Sudoers updated"

# ── 3. PipeWire tone filter-chain ────────────────────────────────────────────
# Keep /etc/pipewire/filter-chain.conf.d/53-beosound5c-tone.conf in sync
# with the copy in the repo. If it changed, bounce the user's
# filter-chain.service so the new node definition is picked up.  Does NOT
# restart pipewire itself — that would cut active playback.
TONE_SRC="$BASE_DIR/install/configs/53-beosound5c-tone.conf"
TONE_DEST="/etc/pipewire/filter-chain.conf.d/53-beosound5c-tone.conf"
if [ -f "$TONE_SRC" ]; then
    mkdir -p "$(dirname "$TONE_DEST")"
    if ! cmp -s "$TONE_SRC" "$TONE_DEST"; then
        install -m 0644 "$TONE_SRC" "$TONE_DEST"
        log "Installed $(basename "$TONE_DEST")"
        # User-session systemctl needs XDG_RUNTIME_DIR + dbus socket
        if sudo -u "$SERVICE_USER" \
               XDG_RUNTIME_DIR="/run/user/$SERVICE_UID" \
               DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$SERVICE_UID/bus" \
               systemctl --user restart filter-chain.service 2>/dev/null; then
            log "filter-chain.service restarted"
        else
            log "filter-chain.service restart skipped (no user session yet — will load on next login)"
        fi
    else
        log "Tone filter-chain already up to date"
    fi
fi

# ── 3b. MPD config for the beets source ──────────────────────────────────────
# Rendered from the template with the paths the beets source is configured
# with, so MPD's music_directory always matches beets' `directory:`.  Only
# written when the beets source is actually enabled in the menu.
MPD_TMPL="$BASE_DIR/install/configs/mpd.conf.template"
MPD_DEST="/etc/beosound5c/mpd.conf"
CONFIG_JSON="/etc/beosound5c/config.json"
if [ -f "$MPD_TMPL" ] && [ -f "$CONFIG_JSON" ] && grep -q '"BEETS"' "$CONFIG_JSON"; then
    # Resolve music/playlist dirs: explicit config wins, else derive from
    # library.db (the same rule the service itself applies).
    MPD_VARS=$(sudo -u "$SERVICE_USER" python3 - "$CONFIG_JSON" <<'PYEOF'
import json, os, sqlite3, sys
cfg = json.load(open(sys.argv[1])).get("beets", {}) or {}
db = os.path.expanduser(cfg.get("library_db") or "~/.config/beets/library.db")
music = cfg.get("music_dir") or ""
if not music and os.path.isfile(db):
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        dirs = [os.path.dirname(os.fsdecode(r[0]))
                for r in c.execute("SELECT path FROM items LIMIT 500") if r[0]]
        c.close()
        if dirs:
            music = os.path.commonpath(dirs) if len(dirs) > 1 else dirs[0]
    except Exception:
        pass
target = cfg.get("pipewire_target") or ""
print(music)
print(cfg.get("playlist_dir") or os.path.join(os.path.dirname(db), "playlists"))
print(f'    target    "{target}"' if target else "")
PYEOF
)
    MUSIC_DIR=$(sed -n '1p' <<< "$MPD_VARS")
    PLAYLIST_DIR=$(sed -n '2p' <<< "$MPD_VARS")
    PW_TARGET=$(sed -n '3p' <<< "$MPD_VARS")
    if [ -n "$MUSIC_DIR" ]; then
        mkdir -p "$PLAYLIST_DIR" 2>/dev/null || true
        install -d -o "$SERVICE_USER" -g "$SERVICE_USER" /var/lib/beo-mpd
        TMP_MPD=$(mktemp)
        sed -e "s|__MUSIC_DIR__|$MUSIC_DIR|g" \
            -e "s|__PLAYLIST_DIR__|$PLAYLIST_DIR|g" \
            -e "s|__PIPEWIRE_TARGET__|$PW_TARGET|g" \
            "$MPD_TMPL" > "$TMP_MPD"
        if ! cmp -s "$TMP_MPD" "$MPD_DEST"; then
            install -m 0644 -o "$SERVICE_USER" -g "$SERVICE_USER" "$TMP_MPD" "$MPD_DEST"
            log "Installed $MPD_DEST (music_directory=$MUSIC_DIR)"
            systemctl try-restart beo-mpd.service 2>/dev/null || true
        else
            log "mpd.conf already up to date"
        fi
        rm -f "$TMP_MPD"
    else
        log "WARNING: beets enabled but no music_dir resolved — mpd.conf not written"
    fi
fi

# ── 4. daemon-reload (picks up any service file changes from step 1) ─────────
systemctl daemon-reload
log "daemon-reload done"

# ── 5. Python packages ───────────────────────────────────────────────────────
REQUIREMENTS="$BASE_DIR/install/requirements.txt"
if [ -f "$REQUIREMENTS" ]; then
    pip3 install -r "$REQUIREMENTS" -q --break-system-packages 2>/dev/null \
        || pip3 install -r "$REQUIREMENTS" -q
    log "pip packages up to date"
fi

log "Done"
