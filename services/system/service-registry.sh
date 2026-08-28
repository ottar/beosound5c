#!/bin/bash
# Service registry — single source of truth for BeoSound 5c service names,
# descriptions, and optional-source metadata.
# Sourced by install-services.sh and status-services.sh.

# All service unit files (for install / copy / final status)
ALL_SERVICES=(
    "beo-http.service"
    "beo-player-sonos.service"
    "beo-player-bluesound.service"
    "beo-player-local.service"
    "beo-player-beoplay.service"
    "beo-player-music-assistant.service"
    "beo-player-beotone.service"
    "beo-librespot.service"
    "beo-input.service"
    "beo-router.service"
    "beo-masterlink.service"
    "beo-bluetooth.service"
    "beo-source-cd.service"
    "beo-source-spotify.service"
    "beo-source-apple-music.service"
    "beo-source-tidal.service"
    "beo-source-plex.service"
    "beo-source-usb.service"
    "beo-source-news.service"
    "beo-source-radio.service"
    "beo-source-music-assistant.service"
    "beo-source-beotone.service"
    "beo-source-beoradio.service"
    "beo-homeassistant.service"
    "beo-ui.service"
    # X-free WPE WebKit kiosk — installed but NOT enabled; it Conflicts with
    # beo-ui.service, so exactly one of the two may be enabled at a time.
    "beo-ui-wpe.service"
    "beo-notify-failure@.service"
    "beo-health.service"
    "beo-health.timer"
)

# User-facing services (for status display — excludes infra-only units)
STATUS_SERVICES=(
    "beo-http.service"
    "beo-player-sonos.service"
    "beo-player-bluesound.service"
    "beo-player-local.service"
    "beo-player-beoplay.service"
    "beo-player-music-assistant.service"
    "beo-player-beotone.service"
    "beo-librespot.service"
    "beo-input.service"
    "beo-router.service"
    "beo-masterlink.service"
    "beo-bluetooth.service"
    "beo-source-cd.service"
    "beo-source-spotify.service"
    "beo-source-apple-music.service"
    "beo-source-tidal.service"
    "beo-source-plex.service"
    "beo-source-usb.service"
    "beo-source-news.service"
    "beo-source-radio.service"
    "beo-source-music-assistant.service"
    "beo-source-beotone.service"
    "beo-source-beoradio.service"
    "beo-homeassistant.service"
    "beo-ui.service"
)

# Service descriptions (for status display)
declare -A SERVICE_DESC
SERVICE_DESC["beo-http.service"]="HTTP Web Server (Port 8000)"
SERVICE_DESC["beo-player-sonos.service"]="Sonos Player (Port 8766)"
SERVICE_DESC["beo-player-bluesound.service"]="BlueSound Player (Port 8766)"
SERVICE_DESC["beo-player-local.service"]="Local Player (Port 8766)"
SERVICE_DESC["beo-player-beoplay.service"]="BeoPlay Speakers + B&O Radio (Port 8785)"
SERVICE_DESC["beo-player-music-assistant.service"]="Music Assistant Player (Port 8766)"
SERVICE_DESC["beo-player-beotone.service"]="Beotone Player (Port 8784)"
SERVICE_DESC["beo-librespot.service"]="go-librespot (Spotify Connect)"
SERVICE_DESC["beo-input.service"]="Hardware Input Server (Port 8765)"
SERVICE_DESC["beo-router.service"]="Event Router (Port 8770)"
SERVICE_DESC["beo-masterlink.service"]="MasterLink Sniffer"
SERVICE_DESC["beo-bluetooth.service"]="Bluetooth Remote Service"
SERVICE_DESC["beo-source-cd.service"]="CD Source (Port 8769)"
SERVICE_DESC["beo-source-usb.service"]="USB File Source (Port 8773)"
SERVICE_DESC["beo-source-spotify.service"]="Spotify Source (Port 8771)"
SERVICE_DESC["beo-source-apple-music.service"]="Apple Music Source (Port 8774)"
SERVICE_DESC["beo-source-tidal.service"]="TIDAL Source (Port 8777)"
SERVICE_DESC["beo-source-plex.service"]="Plex Source (Port 8778)"
SERVICE_DESC["beo-source-news.service"]="News Source (Port 8776)"
SERVICE_DESC["beo-source-radio.service"]="Radio Source (Port 8779)"
SERVICE_DESC["beo-source-music-assistant.service"]="Music Assistant Source (Port 8780)"
SERVICE_DESC["beo-source-beotone.service"]="Beotone Library Source (Port 8783)"
SERVICE_DESC["beo-source-beoradio.service"]="B&O Radio Source (Port 8786)"
SERVICE_DESC["beo-homeassistant.service"]="Home Assistant Bridge (Port 8781)"
SERVICE_DESC["beo-ui.service"]="Chromium UI Kiosk"
SERVICE_DESC["beo-ui-wpe.service"]="WPE WebKit UI Kiosk (X-free)"

# Optional sources: menu_key|service|emoji|label
# Used by install-services.sh to start/skip based on config.json menu.
# MUSIC is deliberately absent here — its menu *value* picks between
# Music Assistant and Beotone, so a plain "is the key present" check can't
# tell them apart; reconcile-services.sh handles it explicitly instead.
OPTIONAL_SOURCES=(
    "CD|beo-source-cd.service|💿|CD source"
    "SPOTIFY|beo-source-spotify.service|🎵|Spotify source"
    "APPLE MUSIC|beo-source-apple-music.service|🍎|Apple Music source"
    "TIDAL|beo-source-tidal.service|🎵|TIDAL source"
    "PLEX|beo-source-plex.service|🎵|Plex source"
    "USB|beo-source-usb.service|💾|USB source"
    "NEWS|beo-source-news.service|📰|News source"
    "RADIO|beo-source-beoradio.service|📻|B&O Radio (speaker favourites)"
    "BEOTONE|beo-source-beotone.service|🎼|Beotone library source"
    "LYS|beo-homeassistant.service|💡|Home Assistant bridge"
)
