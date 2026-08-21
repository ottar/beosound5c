# SPDX-License-Identifier: GPL-3.0-or-later

# Seconds since the last BS5c command before a player event is attributed to
# external control (e.g. Sonos/BluOS app, Spotify Connect, auto-advance).
# Used consistently across all player monitors and the router's external-start
# detection — change here to tune system-wide.
USER_ACTION_HORIZON: float = 3.0

# Seconds after a player process starts during which it may not declare
# playback "external". A fresh process has no command history and no memory
# of what it was playing, so the first notification off the speaker looks
# like a takeover — and cost us the active source every time
# beo-player-beoplay restarted while B&O radio was on. The registry already
# knows what is playing; a player that just woke up does not.
PLAYER_STARTUP_GRACE: float = 20.0
