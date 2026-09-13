# BeoSound 5c

Custom firmware/UI turning a Raspberry Pi into the brain of a Bang & Olufsen
BeoSound 5: the physical wheel, laser pointer and GO/‹/› buttons drive a
kiosk web UI plus a set of Python microservices.

## Project focus — Beotone only

**We only care about Beotone as the audio source, and about adapting the UI
to it.** Music Assistant now runs behind the Beotone backend rather than
being talked to directly, so its own catalog and playback come from Beotone
too. Do NOT invest effort in Sonos, Spotify, Apple Music, TIDAL, Plex,
BlueSound or any other source/player integration — code for those may still
exist in the tree, but it is not a target. When making changes, optimise for
the `beotone` player + source and the BeoSound 5 look/feel; don't add
features, tests, or polish for the other backends, and don't let them
constrain Beotone-focused designs. The live device runs `player.type=beotone`
with the `beotone` volume adapter.

**Exception — the `beoplay` speaker service.** `players/beoplay.py`
(beo-player-beoplay, **:8785**) talks to the speakers themselves over
NetworkLink via pybeoplay, rather than to a streaming backend. It is a
deliberate second first-class integration and owns two things Beotone (like
MA before it) models badly:

- **B&O radio** — the speaker's own source, not library media. Browsed by
  `sources/beoradio/` (beo-source-beoradio, :8786, menu key `RADIO`) as one
  flat favourites list read off the speaker; GO plays via
  `beoplay://netradio/<station>`.
- **Speaker grouping (the GO menu)** — the speaker's own NetworkLink
  *experience*, so it is backend-neutral: a group formed by Beotone, Music
  Assistant or the Beo app reads back identically. `borrow_source()` joins,
  `leave_experience()` unjoins. Its topology endpoints (`/player/network`,
  `select_target`, `join`, `unjoin`) are the canonical join implementation —
  `router.py`'s BLUE→JOIN and `lib/lydbro.py`'s join/unjoin both target
  beoplay directly rather than the active player's own port, since grouping
  is speaker topology, not a source feature. `js/speaker-overlay.js` speaks
  to either backend unchanged (`GROUPING_PLAYERS`).

Speakers are listed in `beoplay.speakers` (IPs) and keyed internally by B&O
**serial number** — which is also MA's and Beotone's id for the same speaker
(Stage = 33092911 everywhere), so the systems refer to one speaker without
name matching. That shared key is how `beotone_player._picked_room_ip()`
turns the GO-menu pick into a speaker Beotone can play to.

**The room the wheel drives owns volume, power and transport.** It is the
GO-menu pick when there is one, otherwise derived from what is playing
(`beoplay._active_serial()`). Three rules hold this together — don't undo
them without reading `docs/onsket-oppforsel.md`:
- *Nothing saved means nothing picked.* Seeding `_selected_id` with the
  configured default makes a pick win rule 1 on every boot and leaves the
  derivation unreachable, so the box can never follow the room playing.
- *A source in `beoplay.ignore_sources` is not ours to stop or power off.*
  A Stage on HDMI reports itself stopped (deliberately — a film must not
  hold our screen on), so auto-standby would otherwise aim stop+standby at
  somebody's television. `_busy_with_ignored_source()` asks the speaker
  rather than the cache, and takes the answer to use when it cannot ask.
- *New playback lands in the picked room*, resolved per play, not pinned at
  startup. `beotone.speaker_ip` is only the fallback.

**Music Assistant is disconnected but present.** `players/music_assistant_player.py`
(:8766) and `sources/music_assistant/` (:8780) still build, test and run, but
`MUSIC` no longer points at `music_assistant` so reconcile leaves both units
stopped. Keep the code working; don't extend it. `lib/ma_client.py` remains
the MA websocket client, used only by those two dormant units.

**MUSIC and RADIO run side by side.** beoplay is a non-exclusive player: it
binds its own port so it runs *alongside* whatever `player.type` names
(`PlayerBase.exclusive = False` skips the player-type guard), and reconcile
starts it whenever `beoplay.speakers` is set. So both sources stay browsable
and selectable without a restart, while only one plays at a time (the
registry's single-active-source rule). Consequences:
- `player.type` means the *default/idle* player and volume-adapter fallback —
  not "the only player running".
- "The player" is only meaningful relative to a source: `Source.player_port`
  carries it, `Router._player_base(source)` resolves it, and the kiosk
  retargets `AppConfig.playerUrl` on every `source_change`.
- Switching between sources on different players is a **handoff**: the outgoing
  source gets `{"action": "stop", "reason": "source_switch"}` and clears its
  queue, so it can't resume behind the new backend's back.

**How it is meant to behave** — `docs/onsket-oppforsel.md` (Norwegian) states
the owner's intent for speaker control, radio, buttons and LYS, with the
reasoning and the open questions. Where the code disagrees with that document,
the code is wrong.

## Layout

- `services/` — Python microservices, one per unit (`beo-*.service`), each on a
  fixed port. Key ones for Beotone:
  - `sources/beotone/service.py` (beo-source-beotone, :8783) +
    `players/beotone_player.py` (beo-player-beotone, :8784) — library browse
    and playback, talking to the external Beotone backend over its own
    REST+WS API (`lib/beotone_client.py`), not to Music Assistant directly.
  - `players/beoplay.py` (beo-player-beoplay, :8785) — the speakers over
    NetworkLink (pybeoplay): B&O radio playback plus the GO-menu grouping.
    Runs alongside the Beotone player. `sources/beoradio/service.py`
    (beo-source-beoradio, :8786) browses its favourites.
  - `players/music_assistant_player.py` (:8766) +
    `sources/music_assistant/service.py` (:8780) — Music Assistant,
    **disconnected** (see above) but kept working.
  - `router.py` (beo-router, :8770) — event routing, volume adapter, menu.
  - `input.py` (beo-input, :8765) — HID wheel/laser/buttons → WebSocket.
  - `lib/ma_client.py` — MA websocket client, used only by the dormant units.
- `web/` — kiosk UI (served by beo-http on **port 80**). `js/` shared, `softarc/`
  arc-list views (`script-v2.js` is the ArcList), `sources/<id>/view.js` per
  source. `js/speaker-overlay.js` = the double-GO speaker overlay.
- `config/default.json` — repo template. Live config is
  `/etc/beosound5c/config.json`; secrets in `/etc/beosound5c/secrets.env`
  (root-only; e.g. MASS_TOKEN/MASS_WS_URL for the dormant MA integration).
- `tests/unit/python/` — pytest. Run `python3 -m pytest tests/unit/python -q`.

## Working on the device

The repo is checked out at `/home/ottar/bs5c`; `/home/ottar/beosound5c` is a
symlink to it, and services are served/run from there — so edits are live
immediately. To apply:

- Frontend (web/): `sudo systemctl restart beo-ui` (kiosk reloads).
- A service (services/): `sudo systemctl restart beo-<name>` — e.g.
  `beo-router`, `beo-player-beotone`, `beo-source-beotone`, `beo-input`.
- Config/player-type change: also run
  `sudo bash services/system/reconcile-services.sh` (swaps active player unit).

`ottar` has passwordless sudo for `systemctl start/stop/restart beo-*`,
`tee/cat /etc/beosound5c/{config.json,secrets.env}`, reconcile and post-update;
general sudo needs a password.

## Working in a browser (demo mode)

`cd web && python3 -m http.server` serves a working UI with no services behind
it: `js/demo-backend.js` intercepts `fetch` and answers the menu, now-playing
and per-source browse requests from `web/json/demo/`. It switches itself on
whenever the page is *not* served over plain HTTP on port 80 — i.e. never on
the device — and `?demo=false` forces it off. Anything it doesn't mock fails
exactly as it does with that service stopped, so this exercises the real UI,
not a parallel mock. Ported from upstream v0.9.5.

- MUSIC and BEOTONE browse real captured data. Re-capture from the running
  device with `python3 tools/capture-demo-data.py` (needs the source services
  up; it trims each level and follows a few drill-downs). The other sources'
  demo content is synthesised by `tools/gen-demo-data.py`.
- Input comes from `js/dummy-hardware.js`, which `ws-dispatcher.js` starts
  whenever the real hardware WS (:8765) is unreachable: ↑/↓ = nav wheel,
  Enter/Space = GO, PageUp/PageDown (or +/−) = volume wheel, Esc = power,
  mouse = laser.
- Good for browse logic, view wiring and arc behaviour. **Geometry and
  look-and-feel still get verified on the device** — the browser is not
  1024×768, has no wheel rim to trim against, and no laser.

## Hardware / UI notes

- Display is exactly **1024×768** (HDMI-1). The physical wheel's on-screen
  footprint is `Constants.wheel` (hub 1146,384, r396 → rim's leftmost point
  x≈750); arc lists right-trim against that rim (`ArcMath.applyRow`). The
  volume guide arc (index.html, r274) is concentric with the same hub.
- Input model (`input.py`): nav wheel (`nav`) scrolls lists; volume wheel
  (`volume`) = volume; laser pointer (`laser`) picks the left main menu; GO/
  ‹/› buttons. GO is edge-detected (short `go` / long `go_long`).
- Verify UI changes by deploying and looking on the device — do not spend time
  on headless-chromium screenshot renders.
- Never trigger real speaker playback in tests; use fakes/the emulator. For
  live B&O debugging, ask the user for physical confirmation.
