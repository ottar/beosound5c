#!/bin/bash
# Reconcile BeoSound 5c services with /etc/beosound5c/config.json.
#
# Idempotent — safe to re-run any time the config changes:
#   - enables + starts the player + dependencies for player.type, plus the
#     Beotone player whenever BEOTONE is in the menu (it has its own port)
#   - disables + stops the other player implementations
#   - enables + starts optional sources listed in the menu, disables others
#   - MUSIC's value (music_assistant vs beotone) separately picks which
#     library source backend runs — same menu key, two possible services
#   - try-restarts running beo-* services so they pick up the new config
#
# Called by:
#   - install-services.sh (initial install / re-deploy)
#   - input.py:handle_config_save (config UI save → live switch)

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=service-registry.sh
source "$SCRIPT_DIR/service-registry.sh"

CONFIG_FILE="/etc/beosound5c/config.json"

if [ ! -f "$CONFIG_FILE" ]; then
    echo "❌ $CONFIG_FILE not found — cannot reconcile"
    exit 1
fi

# --- Determine desired player set ----------------------------------------
PLAYER_TYPE=$(python3 -c "import json;print(json.load(open('$CONFIG_FILE')).get('player',{}).get('type','sonos'))" 2>/dev/null || echo "sonos")
echo "ℹ️  Configured player type: $PLAYER_TYPE"

ALL_PLAYERS=(beo-player-sonos beo-player-bluesound beo-player-local beo-player-beoplay beo-player-music-assistant beo-player-beotone beo-librespot)

case "$PLAYER_TYPE" in
    local)     WANT_PLAYERS=(beo-librespot beo-player-local) ;;
    sonos)     WANT_PLAYERS=(beo-player-sonos) ;;
    bluesound) WANT_PLAYERS=(beo-player-bluesound) ;;
    beoplay)   WANT_PLAYERS=(beo-player-beoplay) ;;
    music_assistant) WANT_PLAYERS=(beo-player-music-assistant) ;;
    beotone)   WANT_PLAYERS=(beo-player-beotone) ;;
    none)      WANT_PLAYERS=() ;;
    *)
        echo "⚠️  Unknown player type '$PLAYER_TYPE' — defaulting to sonos"
        WANT_PLAYERS=(beo-player-sonos)
        ;;
esac

# --- The speaker service runs alongside too --------------------------------
# beo-player-beoplay owns the speakers themselves over NetworkLink (B&O radio
# + the GO-menu grouping) rather than a streaming backend, so it is gated on
# having speakers configured, not on player.type.
if python3 -c "import json,sys; sys.exit(0 if (json.load(open('$CONFIG_FILE')).get('beoplay') or {}).get('speakers') else 1)" 2>/dev/null; then
    beoplay_wanted=0
    for want in ${WANT_PLAYERS[@]+"${WANT_PLAYERS[@]}"}; do
        [ "$want" = "beo-player-beoplay" ] && beoplay_wanted=1
    done
    if [ "$beoplay_wanted" -eq 0 ]; then
        WANT_PLAYERS+=(beo-player-beoplay)
        echo "ℹ️  beoplay.speakers configured — running the speaker service"
    fi
fi

# --- Beotone's player runs *alongside* the configured one -----------------
# Beotone is the one non-exclusive player: it binds its own port (8784), so
# MUSIC and BEOTONE both stay live and switchable from the menu without a
# restart. Gate it on the BEOTONE menu entry — the same signal the optional
# source services use below. player.type=beotone still works and then just
# means Beotone is also the idle/default player, so guard against listing
# the unit twice.
if grep -q '"BEOTONE"' "$CONFIG_FILE"; then
    beotone_wanted=0
    for want in ${WANT_PLAYERS[@]+"${WANT_PLAYERS[@]}"}; do
        if [ "$want" = "beo-player-beotone" ]; then
            beotone_wanted=1
        fi
    done
    if [ "$beotone_wanted" -eq 0 ]; then
        WANT_PLAYERS+=(beo-player-beotone)
        echo "ℹ️  BEOTONE in menu — running its player alongside $PLAYER_TYPE"
    fi
fi

# --- Disable/stop players not in want set --------------------------------
for svc in "${ALL_PLAYERS[@]}"; do
    keep=0
    for want in "${WANT_PLAYERS[@]}"; do
        [ "$svc" = "$want" ] && keep=1 && break
    done
    if [ "$keep" -eq 0 ]; then
        systemctl disable "$svc.service" 2>/dev/null || true
        systemctl stop    "$svc.service" 2>/dev/null || true
    fi
done

# --- Enable/start wanted players -----------------------------------------
for svc in "${WANT_PLAYERS[@]}"; do
    systemctl enable "$svc.service" 2>/dev/null || true
    systemctl start  "$svc.service"
done

# --- Optional sources (driven by config.json menu) -----------------------
for entry in "${OPTIONAL_SOURCES[@]}"; do
    IFS='|' read -r menu_key service _ _ <<< "$entry"
    if grep -q "\"$menu_key\"" "$CONFIG_FILE"; then
        systemctl enable "$service" 2>/dev/null || true
        systemctl start  "$service"
    else
        systemctl disable "$service" 2>/dev/null || true
        systemctl stop    "$service" 2>/dev/null || true
    fi
done

# --- MUSIC menu entry picks its own library backend -----------------------
# Unlike the sources above, MUSIC's *value* (not just its presence) decides
# which backend browses it: "music_assistant" or "beotone". Beotone also has
# its own standalone BEOTONE entry above for running it as a separate menu
# item alongside MUSIC, so only turn it *on* here, never off — the BEOTONE
# entry above already owns the "nothing wants it" case.
MUSIC_VALUE=$(python3 -c "import json;print(json.load(open('$CONFIG_FILE')).get('menu',{}).get('MUSIC',''))" 2>/dev/null || echo "")
if [ "$MUSIC_VALUE" = "music_assistant" ]; then
    systemctl enable beo-source-music-assistant.service 2>/dev/null || true
    systemctl start  beo-source-music-assistant.service
else
    systemctl disable beo-source-music-assistant.service 2>/dev/null || true
    systemctl stop    beo-source-music-assistant.service 2>/dev/null || true
fi
if [ "$MUSIC_VALUE" = "beotone" ]; then
    systemctl enable beo-source-beotone.service 2>/dev/null || true
    systemctl start  beo-source-beotone.service
fi

# --- Restart running beo-* services so they pick up the new config -------
# The kiosk (either browser) reconnects automatically — skip it. beo-ui-wpe
# must be named explicitly: it is a separate unit from beo-ui, so the old
# '^beo-ui\.service$' anchor never matched it and a config save restarted
# the WPE kiosk under the user.
# beo-input is restarted LAST because it may host the caller of this script
# (the /config save handler runs in beo-input's process).
ACTIVE=$(systemctl list-units --state=active --no-legend --plain 'beo-*.service' \
         | awk '{print $1}' \
         | grep -Ev '^(beo-ui|beo-ui-wpe|beo-input)\.service$' || true)

if [ -n "$ACTIVE" ]; then
    # shellcheck disable=SC2086
    systemctl try-restart $ACTIVE
fi

systemctl try-restart beo-input.service

echo "✅ Reconcile complete"
