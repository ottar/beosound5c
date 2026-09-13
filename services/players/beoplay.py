#!/usr/bin/env python3
"""
BeoSound 5c BeoPlay Player (beo-player-beoplay)

Controls the B&O BeoPlay/NetworkLink speakers (Beosound Stage, CA17, ...)
via the pybeoplay library (vendored git submodule at external/pybeoplay).
Monitors every managed speaker's notification stream for state/track/volume
changes and broadcasts updates to the UI, reporting volume to the router
so the volume arc stays in sync.

This service owns the *speakers themselves*, not a streaming backend, and
that is why it runs on its own port alongside whatever player.type names
(exclusive = False).  Two consequences:

  * **B&O radio** is the speaker's own built-in source, so it belongs here
    rather than in a library backend that would have to model it as media.
    The radio source sends beoplay://netradio/<id>; generic stream URLs and
    Spotify URIs are rejected with a log warning.
  * **Grouping (the GO menu)** is the speaker's own NetworkLink
    "experience", which every backend ends up reflected in — so reading and
    changing it here is backend-neutral, and mirrors whatever Music
    Assistant does without asking Music Assistant.  The topology endpoints
    deliberately mirror the MA player's contract (/player/network,
    select_target, join, unjoin) so the speaker overlay speaks to either
    one unchanged.

BeoPlay HTTP API (port 8080, JSON):
  GET  /BeoDevice                    — device info
  GET  /BeoNotify/Notifications      — long-poll notification stream
  POST /BeoZone/Zone/PlayQueue/...   — station/queue playback
"""

import asyncio
import logging
import os
import sys
import time

# Ensure services/ is on the path for sibling imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.config import cfg
from lib.endpoints import BEOPLAY_PLAYER_PORT
from lib.player_base import PlayerBase
from lib.timings import USER_ACTION_HORIZON
from lib.token_store import TokenStore
from lib.vendor import add_vendor_path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

add_vendor_path("pybeoplay")
try:
    from pybeoplay import BeoPlay
except ImportError:
    BeoPlay = None

# Configuration
BEOPLAY_IP = cfg("player", "ip", default="")
NETRADIO_URL_PREFIX = "beoplay://netradio/"
# Same resource pybeoplay reads for the favourites list. We re-read it to
# recover the artwork its parser drops — see _favorite_extras.
RADIO_FAVORITES_PATH = "BeoContent/radio/netRadioProfile/favoriteList"


def _speaker_ips() -> list:
    """Every speaker this service manages.

    ``beoplay.speakers`` is the list the GO menu offers; without it we fall
    back to the single configured player.ip, which is how this service
    behaved when it only drove one speaker.
    """
    ips = cfg("beoplay", "speakers", default=None)
    if isinstance(ips, list) and ips:
        return [str(ip).strip() for ip in ips if str(ip).strip()]
    return [BEOPLAY_IP] if BEOPLAY_IP else []


def _ignored_sources() -> frozenset:
    """Sources that must not count as "this speaker is playing".

    A speaker can be a TV soundbar: Beosound Stage plays music *and* the
    Apple TV, and only one of those is ours to mirror. Matched exactly and
    case-insensitively — never as a substring, which would make "TV" hit
    "Apple TV" and turn a narrow rule into a blunt one.
    """
    raw = cfg("beoplay", "ignore_sources", default=None)
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(str(x).strip().casefold() for x in raw if str(x).strip())


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('beo-player-beoplay')


class BeoplayPlayer(PlayerBase):
    """BeoPlay player service using the B&O NetworkLink HTTP API."""

    id = "beoplay"
    name = "BeoPlay"
    port = BEOPLAY_PLAYER_PORT
    # Owns the speakers, not a streaming backend — so it runs alongside the
    # configured player instead of replacing it (see the module docstring).
    exclusive = False

    def __init__(self):
        super().__init__()
        # serial -> {"ip", "dev", "name"}.  Keyed by the B&O serial number
        # because that is also Music Assistant's player id for the same
        # speaker (verified live: Stage = 33092911 on both sides), so the
        # two systems can talk about one speaker without name matching.
        self._speakers: dict[str, dict] = {}
        # What the *user* chose in the GO menu — persisted, and written by
        # nothing else. Kept apart from the speaker we currently mirror
        # (_active_serial), which is derived from what the speakers are
        # doing; conflating the two meant playback quietly overwrote a
        # deliberate choice.
        self._selected_id: str | None = None
        # serial -> monotonic time of the last command we sent it. Breaks
        # the tie when two rooms play different things: the one you touched
        # last from the BeoSound is the one you meant.
        self._controlled_at: dict[str, float] = {}
        self._ignored = _ignored_sources()
        # Only for logging the transition once per change.
        self._active_logged: str | None = None
        self._state_store = TokenStore("beoplay_state.json",
                                       dev_dir=SCRIPT_DIR)
        self._current_track_uri = None
        self._current_track_id = None
        # The station's own blurb ("Musikkradio for deg som…"). The speaker
        # sends it with the favourites, not with the now-playing
        # notifications — those carry the live programme instead — so it has
        # to be remembered here or it would vanish on the first refresh.
        self._station_description = ""
        # station name -> blurb, filled from the favourites (see
        # _favorite_extras). Lets the third line survive a restart, or
        # playback someone started from the B&O app.
        self._blurb_by_name: dict[str, str] = {}

    # ── Speakers ──

    def _ordered_serials(self) -> list:
        """Speakers in config order.

        ``_speakers`` is filled by a concurrent gather, so its natural
        order is whichever speaker answered first — network timing. That
        would leak into the GO menu's row order and into every tiebreak
        below, making them differ between boots.
        """
        order = {ip: i for i, ip in enumerate(_speaker_ips())}
        return sorted(self._speakers,
                      key=lambda s: order.get(self._speakers[s]["ip"], 1_000))

    @property
    def ip(self) -> str:
        """IP of the speaker we are mirroring, for logs and status."""
        entry = self._speakers.get(self._active_serial() or "")
        return entry["ip"] if entry else (BEOPLAY_IP or "")

    @property
    def _device(self):
        """Handle for the speaker we are mirroring.

        Playback, transport and volume are all written against a single
        device; this decides which one that is.
        """
        entry = self._speakers.get(self._active_serial() or "")
        return entry["dev"] if entry else None

    @staticmethod
    def _speaker_max(dev) -> float:
        """The speaker's own volume ceiling, as pybeoplay's 0-1 fraction.

        Each B&O speaker carries its own: Beosound Stage tops out at 50,
        the CA17s at 40. Sending a level past that just clips, so a wheel
        scaled against one shared number wastes most of its travel — at
        100 the top half did nothing on Stage and the top 60% nothing on
        the others. pybeoplay fills this from the volume notification's
        range; 1.0 until the first one arrives, i.e. unscaled.
        """
        mx = getattr(dev, "max_volume", None)
        return float(mx) if isinstance(mx, (int, float)) and mx > 0 else 1.0

    def _to_speaker_level(self, dev, percent: float) -> float:
        """UI percent → the fraction async_set_volume wants."""
        pct = max(0.0, min(float(percent), 100.0)) / 100.0
        return pct * self._speaker_max(dev)

    def _to_percent(self, dev) -> int | None:
        """The speaker's current level → percent of *its* usable range."""
        level = getattr(dev, "volume", None)
        if level is None:
            return None
        return int(round(level / self._speaker_max(dev) * 100))

    def _acting_device(self):
        """``_device``, and remember that we touched that speaker.

        Only for commands — a status read must never win the tiebreak in
        _active_serial(), or polling would look like intent.
        """
        serial = self._active_serial()
        if serial:
            self._controlled_at[serial] = time.monotonic()
        entry = self._speakers.get(serial or "")
        return entry["dev"] if entry else None

    def _name_of(self, serial: str) -> str:
        return (self._speakers.get(serial) or {}).get("name") or serial

    @staticmethod
    def _is_playing(dev) -> bool:
        # pybeoplay reports the speaker's own vocabulary ("play"), not ours.
        return (getattr(dev, "state", None) or "") in ("play", "playing")

    def _is_ignored(self, dev) -> bool:
        """Is this speaker's current source one we deliberately don't follow?

        Matched against the source's friendly name, the scheme of its id
        (the part before ':'), and the whole id — each exactly, never as a
        substring. On Beosound Stage the real Apple TV arrives as
        ``HDMI_A:<jid>`` while Music Assistant arrives as ``music:<jid>``,
        and *both* are named "Apple TV" — so the scheme is the only honest
        discriminator, and a substring rule on the name would silence the
        music too.
        """
        if not self._ignored:
            return False
        source_id = str(getattr(dev, "source_id", "") or "")
        candidates = {str(getattr(dev, "source", "") or "").casefold(),
                      source_id.casefold(),
                      source_id.split(":", 1)[0].casefold()}
        return bool(candidates & self._ignored)

    def _counts_as_playing(self, dev) -> bool:
        return self._is_playing(dev) and not self._is_ignored(dev)

    async def _busy_with_ignored_source(self, dev, *, unknown: bool) -> bool:
        """Is this speaker in use by something we deliberately don't follow?

        Same question as :meth:`_is_ignored`, asked of the speaker itself
        rather than of cached notification state. ``source_id`` is filled
        by the notification stream, so a speaker that was already playing
        the television when this service started can carry nothing at all
        — and this is the check standing between auto-standby and
        somebody's film, so it does not get to be wrong that way.

        ``unknown`` is the answer when the speaker cannot be asked, and the
        callers want opposite things. Power keeps a speaker it cannot read
        (a standby we could not send would have failed anyway, so nothing
        is lost by being careful). Stop goes ahead: pressing OFF must not
        be defeated by a network blip on a read.
        """
        if not self._ignored:
            return False
        if self._is_ignored(dev):
            return True
        try:
            active = await dev.async_get_active_sources()
        except Exception as e:
            logger.warning("Could not read active source: %s", e)
            return unknown
        src = ((active or {}).get("primaryExperience") or {}).get("source") or {}
        source_id = str(src.get("id") or "")
        candidates = {str(src.get("friendlyName") or "").casefold(),
                      source_id.casefold(),
                      source_id.split(":", 1)[0].casefold()}
        return bool(candidates & self._ignored)

    @staticmethod
    def _experience_key(serial: str, dev) -> str:
        """What this speaker is part of.

        Speakers sharing one B&O experience carry the same ``primary_jid``
        (the master's), and a borrowed source gives them an identical
        ``source_id`` too — so either identifies the group. Falling back to
        the serial makes an unknown speaker its own group, which lands it
        in the "different things" branch: the safe side.
        """
        return (getattr(dev, "primary_jid", None)
                or getattr(dev, "source_id", None)
                or f"self:{serial}")

    def _representative(self, members: list) -> str:
        """The speaker to credit for a group — its master.

        Not ``role``: pybeoplay sets role="primary" whenever primary_jid
        matches the speaker's own jid, which is also true of a speaker
        playing alone. The master's serial is embedded in the jid
        (``{type}.{item}.{serial}@products…``), so read it from there and
        keep role only as a cross-check.
        """
        for serial in members:
            jid = getattr(self._speakers[serial]["dev"], "primary_jid", None)
            if jid:
                owner = str(jid).split("@")[0].split(".")[-1]
                if owner in members:
                    return owner
                break
        for serial in members:
            if getattr(self._speakers[serial]["dev"], "role", None) == "primary":
                return serial
        return members[0]

    def _default_serial(self) -> str | None:
        """Speaker to fall back on before anything has ever been chosen."""
        want = str(cfg("beoplay", "default_speaker", default="") or "").strip()
        order = self._ordered_serials()
        if want:
            for serial in order:
                entry = self._speakers[serial]
                if want in (serial, entry["ip"], entry["name"]):
                    return serial
        for serial in order:
            if self._speakers[serial]["ip"] == BEOPLAY_IP:
                return serial
        return order[0] if order else None

    def _active_serial(self) -> str | None:
        """The speaker BeoSound 5 mirrors and acts on.

        A pick in the GO menu is a deliberate statement and holds until you
        pick another room — it is not a hint that decays. Everything below
        it is derivation, used only when nothing has been picked: the
        system is then the source of truth.

        1. A picked room wins outright, playing or silent.
        2. Only one room playing → that one.
        3. Several as one group → the master, so the screen names the room
           the music comes from rather than a follower.
        4. Several playing different things → the one last commanded from
           here, since that is the one you were listening to.
        5. Nothing playing → the last pick, else the configured default.
        """
        if self._selected_id in self._speakers:
            return self._selected_id

        playing = [s for s in self._ordered_serials()
                   if self._counts_as_playing(self._speakers[s]["dev"])]
        if not playing:
            return (self._selected_id if self._selected_id in self._speakers
                    else self._default_serial())
        if len(playing) == 1:
            return playing[0]

        groups: dict[str, list] = {}
        for serial in playing:
            key = self._experience_key(serial, self._speakers[serial]["dev"])
            groups.setdefault(key, []).append(serial)
        if len(groups) == 1:
            return self._representative(playing)

        touched = [s for s in playing if s in self._controlled_at]
        if touched:
            return max(touched, key=lambda s: self._controlled_at[s])
        if self._selected_id in playing:
            return self._selected_id
        return playing[0]

    async def _add_speaker(self, ip: str):
        """Probe one speaker and register it by serial."""
        dev = BeoPlay(ip, session=self._http_session)
        try:
            await dev.async_get_device_info()
        except Exception as e:
            logger.warning("Speaker %s did not answer /BeoDevice: %s", ip, e)
            return
        # Learn this speaker's volume ceiling now. It also arrives with the
        # first volume notification, but a command sent before then would be
        # scaled against 1.0 and land far too loud.
        try:
            await dev.async_get_volume()
        except Exception as e:
            logger.debug("Volume range unknown for %s: %s", ip, e)
        # name / serialNumber are properties on BeoPlay, not accessors.
        serial = str(dev.serialNumber or "").strip()
        if not serial:
            logger.warning("Speaker %s reported no serial — skipping", ip)
            return
        self._speakers[serial] = {"ip": ip, "dev": dev,
                                  "name": dev.name or ip}
        logger.info("Speaker %s = %s (%s)", serial, dev.name or "?", ip)

    def _restore_selection(self):
        """Restore the user's last GO-menu pick, if there is one.

        The stored key stays ``player_id`` so an existing state file keeps
        working; only its meaning narrowed, from "target" to "what the user
        chose".

        Nothing saved means nothing was *chosen*, which is not the same as
        choosing the default speaker: a pick wins outright in
        :meth:`_active_serial` (rule 1), so seeding one here made that rule
        fire on every boot and left rules 2-4 unreachable — the system
        could never follow the room that was actually playing. The
        configured default still applies, but as the last resort it was
        written to be (rule 5), only once nothing is playing.
        """
        stored = self._state_store.load() or {}
        saved = stored.get("player_id")
        if saved and saved in self._speakers:
            self._selected_id = saved
            logger.info("Restored selection: %s", self._name_of(saved))
        else:
            self._selected_id = None
            logger.info("No saved selection — following whatever plays")

    def _save_selection(self):
        self._state_store.save({"player_id": self._selected_id})

    # ── PlayerBase abstract methods ──

    async def play(self, uri=None, url=None, track_uri=None, meta=None,
                   radio=False, track_uris=None) -> bool:
        try:
            if uri:
                logger.warning("BeoPlay does not support Spotify URIs — ignoring uri=%s", uri)
            if url and url.startswith(NETRADIO_URL_PREFIX):
                station_id = url[len(NETRADIO_URL_PREFIX):]
                if not station_id:
                    # The source without a station: hand the speaker back to
                    # its own BEO RADIO and let it resume whatever it last
                    # played. The speaker is the one that remembers, so
                    # nothing here has to — and unlike a station id held in
                    # memory, its memory survives our restarts.
                    if not await self._activate_beoradio_source():
                        return False
                    self._current_track_uri = url
                    logger.info("Activated B&O Radio on %s", self._name_of(
                        self._active_serial() or "-"))
                    return True
                if not await self._play_beoradio_station(station_id):
                    logger.error("BeoPlay rejected B&O Radio station %s", station_id)
                    return False
                self._current_track_uri = url
                if meta:
                    self._cache_media_from_meta(meta)
                logger.info("Playing B&O Radio station %s", station_id)
                return True
            if url:
                logger.warning(
                    "BeoPlay backend cannot stream URL %s (only B&O Radio is supported)", url)
                return False
            # Resume playback
            return await self.resume()
        except Exception as e:
            logger.error("Play failed: %s", e)
            return False

    async def _play_beoradio_station(self, station_id: str) -> bool:
        """Play a specific B&O Radio station.

        B&O Radio stations are selected by activating the BEO RADIO source
        with the station's ``contentId`` (POST /BeoZone/Zone/ActiveSources),
        which starts playback automatically. The play-queue/instantplay route
        used for TuneIn is rejected on BEO RADIO sources with 403 "PQ with id
        radio doesn't exist!". Reports the POST result so a rejected play
        doesn't look like success.
        """
        ready = await self._beoradio_target()
        if ready is None:
            return False
        dev, src_id = ready
        return await dev.async_play_beoradio_station(src_id, station_id)

    async def _activate_beoradio_source(self) -> bool:
        """Select BEO RADIO on the speaker without naming a station.

        POSTing the source alone hands playback back to the speaker's own
        radio, which resumes the station it last played — the same thing
        the B&O app's source button does.
        """
        ready = await self._beoradio_target()
        if ready is None:
            return False
        dev, src_id = ready
        await dev.async_borrow_source(src_id)
        return True

    async def _beoradio_target(self):
        """(device, beoradio source id) for the speaker we act on, woken
        if it was in standby. ``None`` when there is no speaker, or none
        that offers B&O Radio."""
        dev = self._acting_device()
        if dev is None:
            logger.error("No speaker to play on (selected=%s, known=%d)",
                         self._selected_id, len(self._speakers))
            return None
        if not dev.on:
            await dev.async_turn_on()
        # Find this speaker's B&O Radio source id (beoradio:...@...).
        if not dev.sourcesID:
            await dev.async_get_sources()
        src_id = next((sid for sid in dev.sourcesID
                       if sid.startswith("beoradio:")), None)
        if not src_id:
            logger.warning("No B&O Radio (beoradio:) source found on %s", self.ip)
            return None
        return dev, src_id

    async def pause(self) -> bool:
        try:
            await self._acting_device().async_pause()
            logger.info("Paused")
            return True
        except Exception as e:
            logger.error("Pause failed: %s", e)
            return False

    async def resume(self) -> bool:
        try:
            await self._acting_device().async_play()
            logger.info("Resumed")
            return True
        except Exception as e:
            logger.error("Resume failed: %s", e)
            return False

    async def next_track(self) -> bool:
        try:
            await self._acting_device().async_forward()
            logger.info("Next track")
            return True
        except Exception as e:
            logger.error("Next track failed: %s", e)
            return False

    async def prev_track(self) -> bool:
        try:
            await self._acting_device().async_backward()
            logger.info("Previous track")
            return True
        except Exception as e:
            logger.error("Previous track failed: %s", e)
            return False

    async def stop(self) -> bool:
        # A source we deliberately don't follow is not ours to stop, for the
        # same reason it is not ours to power off: auto-standby reads an
        # ignored source as "nothing playing" (which is what keeps a film
        # from holding the screen on) and then told the speaker to stop —
        # aiming transport at somebody's television. Blanking our own screen
        # is the intended half; commanding the speaker is not.
        serial = self._active_serial()
        entry = self._speakers.get(serial or "")
        if entry is None:
            return False
        if await self._busy_with_ignored_source(entry["dev"], unknown=False):
            logger.info("Stop refused for %s: playing %s",
                        self._name_of(serial),
                        getattr(entry["dev"], "source", None)
                        or "an ignored source")
            return True
        try:
            await self._acting_device().async_stop()
            logger.info("Stopped")
            return True
        except Exception as e:
            logger.error("Stop failed: %s", e)
            return False

    async def get_capabilities(self) -> list:
        return ["bo_radio"]

    async def get_track_uri(self) -> str:
        return self._current_track_uri or ""

    async def get_status(self) -> dict:
        base = await super().get_status()
        cached = self._cached_media_data or {}
        base.update({
            "speaker_ip": self.ip,
            # The room the wheel drives. The router reads this at startup so
            # the volume overlay is labelled correctly before any speaker
            # has said anything — a restart of the router alone must not
            # drop the label back to the configured default.
            "output_name": self._name_of(self._active_serial() or ""),
            "state": self._current_playback_state or "stopped",
            "volume": cached.get("volume"),
            "current_track": {
                "title": cached.get("title", "—"),
                "artist": cached.get("artist", "—"),
                "album": cached.get("album", "—"),
            } if cached else None,
        })
        return base

    async def fade_volume(self, target: float, duration: float = 0.5):
        """Set speaker volume (0-100) — used for TTS announce ducking."""
        try:
            dev = self._acting_device()
            await dev.async_set_volume(self._to_speaker_level(dev, target))
        except Exception as e:
            logger.warning("fade_volume failed: %s", e)

    # ── Extra routes (consumed by the radio source) ──

    def add_routes(self, app):
        app.router.add_get("/beoplay/radio_favorites", self._handle_radio_favorites)
        # Same handler under /player/ so a source can reach it through
        # SourceBase._player_get without path games.
        app.router.add_get("/player/radio_favorites", self._handle_radio_favorites)
        # Same paths and payloads as the MA player so the speaker overlay
        # works against either without knowing which one it reached.
        app.router.add_get("/player/network", self._handle_network)
        app.router.add_post("/player/select_target", self._handle_select_target)
        app.router.add_post("/player/join", self._handle_join)
        app.router.add_post("/player/unjoin", self._handle_unjoin)
        app.router.add_post("/player/volume", self._handle_volume)
        app.router.add_post("/player/standby", self._handle_standby)

    async def _handle_volume(self, request):
        """POST /player/volume {"volume": 0-100} — wheel volume, applied to
        the speaker we are targeting (which follows what is playing, see
        _process_device_state). Keeping the speaker choice here means the
        volume adapter stays a dumb pipe."""
        from aiohttp import web
        self._stamp_command()
        data = await self._json_body(request)
        vol = data.get("volume")
        if vol is None or not isinstance(vol, (int, float)):
            return web.json_response({"error": "missing or invalid 'volume'"},
                                     status=400, headers=self._cors_headers())
        dev = self._device
        if dev is None:
            return web.json_response({"error": "no target speaker"}, status=409,
                                     headers=self._cors_headers())
        try:
            await self._apply_volume(dev, float(vol))
            return web.json_response({"status": "ok"},
                                     headers=self._cors_headers())
        except Exception as e:
            logger.warning("Volume set failed: %s", e)
            return web.json_response({"error": str(e)}, status=500,
                                     headers=self._cors_headers())

    async def _handle_standby(self, request):
        """POST /player/standby {"on": bool} — power the room we drive.

        Power belongs with volume: both are properties of the speaker, so
        both follow the room the wheel drives rather than a config-pinned
        IP that goes stale the moment you listen somewhere else.

        Powering *off* refuses a speaker whose current source we ignore.
        A Beosound Stage playing the television reports itself as stopped
        — that is exactly what ignore_sources is for — so auto-standby
        cannot tell it is in use, and following the active room blindly
        would cut the TV after 30 idle minutes. The wheel still reaches it
        (it is meant to work as a TV remote); its power is not ours.
        """
        from aiohttp import web
        self._stamp_command()
        data = await self._json_body(request)
        on = data.get("on")
        if not isinstance(on, bool):
            return web.json_response({"error": "missing or invalid 'on'"},
                                     status=400, headers=self._cors_headers())
        serial = self._active_serial()
        entry = self._speakers.get(serial or "")
        if entry is None:
            return web.json_response({"error": "no target speaker"}, status=409,
                                     headers=self._cors_headers())
        dev = entry["dev"]
        name = self._name_of(serial)
        if not on and await self._busy_with_ignored_source(dev, unknown=True):
            logger.info("Standby refused for %s: playing %s", name,
                        getattr(dev, "source", None) or "an ignored source")
            return web.json_response(
                {"status": "skipped", "reason": "source_in_use",
                 "speaker": name},
                headers=self._cors_headers())
        try:
            if on:
                await dev.async_turn_on()
            else:
                await dev.async_standby()
            logger.info("Power %s: %s", "on" if on else "standby", name)
            return web.json_response({"status": "ok", "speaker": name},
                                     headers=self._cors_headers())
        except Exception as e:
            logger.warning("Power %s failed for %s: %s",
                           "on" if on else "standby", name, e)
            return web.json_response({"error": str(e)}, status=500,
                                     headers=self._cors_headers())

    def _experience_members(self) -> list:
        """Every speaker sharing the acting speaker's experience, itself
        included. Read from cached notification state, so it costs nothing
        at wheel rates. A speaker with no experience is its own group (see
        _experience_key), which makes the solo case fall out for free."""
        serial = self._active_serial()
        entry = self._speakers.get(serial or "")
        if entry is None:
            return []
        key = self._experience_key(serial, entry["dev"])
        return [self._speakers[s]["dev"] for s in self._ordered_serials()
                if self._experience_key(s, self._speakers[s]["dev"]) == key]

    async def _apply_volume(self, dev, pct: float):
        """Set the wheel volume on the acting speaker, and carry the rest
        of its experience with it.

        Joining on B&O shares a *source*, not a volume: each room keeps
        its own level, so a wheel that moved one speaker left the other
        room exactly where it was — join Kaffi to Stage from the speaker
        itself and only Stage answered the wheel. Members are scaled by
        the same ratio rather than levelled, so the trim between rooms
        survives — the same thing MA's group_volume does on its side, and
        the Beo app's group slider on its own.
        """
        others = [d for d in self._experience_members() if d is not dev]
        current = self._to_percent(dev)
        await dev.async_set_volume(self._to_speaker_level(dev, pct))
        if not others:
            return

        if not current:
            # Muted, or no level reported yet: there is no ratio to keep,
            # so put the group on one level rather than invent one.
            targets = [pct] * len(others)
        else:
            ratio = pct / current
            targets = []
            for other in others:
                theirs = self._to_percent(other)
                targets.append(None if theirs is None
                               else max(0.0, min(100.0, theirs * ratio)))

        await asyncio.gather(*(
            other.async_set_volume(self._to_speaker_level(other, target))
            for other, target in zip(others, targets) if target is not None
        ), return_exceptions=True)

    # ── Speaker topology (the GO menu) ──

    async def _speaker_row(self, serial: str, entry: dict) -> dict:
        """One /player/network row, read straight from the speaker."""
        dev = entry["dev"]
        source_id, playing, volume = "", False, None
        try:
            active = await dev.async_get_active_sources()
            src = ((active or {}).get("primaryExperience") or {}).get("source") or {}
            source_id = src.get("id") or ""
            playing = bool(source_id)
        except Exception as e:
            logger.debug("ActiveSources failed for %s: %s", entry["ip"], e)
        try:
            # async_get_volume stores a 0-1 float on .volume (an attribute,
            # not an accessor) and also refreshes the speaker's range, which
            # is what makes the percentage meaningful.
            await dev.async_get_volume()
            volume = self._to_percent(dev)
        except Exception:
            pass
        return {
            "id": serial,
            "name": entry["name"],
            # An ignored source (a TV on a speaker that also plays music)
            # is not playback we mirror, and the router reads this row to
            # decide auto-standby — so a film must not hold the screen on.
            "state": ("playing" if playing and not self._is_ignored(dev)
                      else "stopped"),
            "is_target": serial == self._active_serial(),
            "volume": volume,
            "_source_id": source_id,
        }

    async def _network_rows(self) -> list:
        # Config order, not probe order — otherwise the GO menu's rows would
        # shuffle between boots depending on which speaker answered first.
        rows = await asyncio.gather(*(
            self._speaker_row(s, self._speakers[s])
            for s in self._ordered_serials()))
        # "In the group" means sharing the target's experience — which is
        # exactly what the speaker itself reports, so a group formed in the
        # Beo app or by Music Assistant shows up here identically.
        target = next((r for r in rows if r["is_target"]), None)
        target_src = (target or {}).get("_source_id") or ""
        for r in rows:
            r["in_group"] = bool(target_src) and r["_source_id"] == target_src \
                and not r["is_target"]
            # Anything that isn't the target can be borrowed onto it, but
            # only once the target actually has an experience to share.
            r["can_join"] = (not r["is_target"]) and bool(target_src)
            r.pop("_source_id", None)
        return rows

    async def _handle_network(self, request):
        from aiohttp import web
        try:
            return web.json_response(await self._network_rows(),
                                     headers=self._cors_headers())
        except Exception as e:
            logger.warning("network failed: %s", e)
            return web.json_response([], headers=self._cors_headers())

    async def _handle_select_target(self, request):
        """POST /player/select_target {"id": serial} — choose the room the
        BeoSound controls.

        Control only: playback and the queue stay exactly where they are.
        Moving the music is a separate act — start it again from the room
        you want it in.
        """
        from aiohttp import web
        self._stamp_command()
        data = await self._json_body(request)
        serial = str(data.get("id") or data.get("player_id") or "")
        if serial not in self._speakers:
            return web.json_response({"error": f"unknown speaker {serial}"},
                                     status=404, headers=self._cors_headers())
        self._selected_id = serial
        self._controlled_at[serial] = time.monotonic()
        self._save_selection()
        logger.info("Controlling: %s", self._name_of(serial))
        # Hand the router the new room's level and name straight away. A
        # silent speaker sends no notification, so waiting for one would
        # leave the volume overlay labelled with the room you just left.
        active = self._active_serial()
        entry = self._speakers.get(active or "")
        if entry is not None:
            pct = self._to_percent(entry["dev"])
            if pct is not None:
                self._spawn(
                    self.report_volume_to_router(pct, self._name_of(active)),
                    name="report_volume")
        # Report what the rules actually settled on, so the UI does not have
        # to wait for the next /player/network to learn it.
        return web.json_response({"status": "ok", "target": self._active_serial()},
                                 headers=self._cors_headers())

    async def _handle_join(self, request):
        """POST /player/join {"id": serial} — borrow the target's source.

        This is the canonical B&O multiroom join: the joining speaker
        adopts the target's primaryExperience source id, so it follows
        whatever the target plays regardless of which backend produced it.
        """
        from aiohttp import web
        self._stamp_command()
        data = await self._json_body(request)
        serial = str(data.get("id") or data.get("name") or "")
        entry = self._speakers.get(serial)
        if not entry:
            return web.json_response({"error": f"unknown speaker {serial}"},
                                     status=404, headers=self._cors_headers())
        target = self._speakers.get(self._active_serial() or "")
        if not target:
            return web.json_response({"error": "no target speaker"},
                                     status=409, headers=self._cors_headers())
        try:
            active = await target["dev"].async_get_active_sources()
            src = ((active or {}).get("primaryExperience") or {}).get("source") or {}
            source_id = src.get("id")
            if not source_id:
                return web.json_response(
                    {"error": "target is not playing anything to join"},
                    status=409, headers=self._cors_headers())
            await entry["dev"].async_borrow_source(source_id)
            logger.info("Joined %s to %s", entry["name"], target["name"])
            return web.json_response({"status": "ok"},
                                     headers=self._cors_headers())
        except Exception as e:
            logger.error("Join failed: %s", e)
            return web.json_response({"error": str(e)}, status=500,
                                     headers=self._cors_headers())

    async def _handle_unjoin(self, request):
        """POST /player/unjoin {"id": serial} — drop it out of the group."""
        from aiohttp import web
        self._stamp_command()
        data = await self._json_body(request)
        serial = str(data.get("id") or data.get("name") or "")
        entry = self._speakers.get(serial)
        if not entry:
            return web.json_response({"error": f"unknown speaker {serial}"},
                                     status=404, headers=self._cors_headers())
        try:
            await entry["dev"].async_leave_experience()
            logger.info("Unjoined %s", entry["name"])
            return web.json_response({"status": "ok"},
                                     headers=self._cors_headers())
        except Exception as e:
            logger.error("Unjoin failed: %s", e)
            return web.json_response({"error": str(e)}, status=500,
                                     headers=self._cors_headers())

    # Station artwork, preferred size first. The speaker offers large /
    # medium / small; medium is already bigger than an arc-list cover, so
    # taking large would only cost download time.
    _IMAGE_SIZES = ("medium", "large", "small")

    async def _favorite_extras(self) -> dict:
        """station id -> {"image", "description"} from the raw favourites.

        pybeoplay's async_get_radio_favorites() reduces each station to
        name + id, which is all playback needs but leaves the arc list
        without artwork. The device sends more than that, so read the same
        resource again and keep the rest. Best-effort: the list is still
        usable without it, so any failure here just means no covers.
        """
        extras: dict[str, dict] = {}

        def walk(obj):
            if isinstance(obj, dict):
                sid = obj.get("stationId") or obj.get("id")
                images = obj.get("image")
                if sid and isinstance(images, list) and images:
                    by_size = {img.get("size"): img.get("url")
                               for img in images if isinstance(img, dict)}
                    url = next((by_size[s] for s in self._IMAGE_SIZES
                                if by_size.get(s)), "")
                    if not url:
                        url = next((i.get("url") for i in images
                                    if isinstance(i, dict) and i.get("url")), "")
                    if url:
                        extras.setdefault(str(sid), {})["image"] = url
                name = obj.get("name")
                if sid and obj.get("liveDescription"):
                    extras.setdefault(str(sid), {})["description"] = \
                        obj["liveDescription"]
                    # Also keyed by name: the now-playing notifications
                    # identify the station by name only, so this is how the
                    # blurb is recovered for playback we did not start.
                    if isinstance(name, str) and name:
                        self._blurb_by_name[name] = obj["liveDescription"]
                for value in obj.values():
                    walk(value)
            elif isinstance(obj, list):
                for value in obj:
                    walk(value)

        dev = self._device
        try:
            listing = await dev.async_getReq(RADIO_FAVORITES_PATH)
            containers = ((listing or {}).get("favoriteListList") or {}) \
                .get("favoriteList") or []
            for container in containers:
                cid = container.get("id") if isinstance(container, dict) else None
                if not cid:
                    continue
                walk(await dev.async_getReq(
                    f"{RADIO_FAVORITES_PATH}/{cid}/favoriteListStation"))
        except Exception as e:
            logger.debug("Could not read favourite artwork: %s", e)
        return extras

    async def _blurb_for(self, station_name: str) -> str:
        """The station's blurb for the third line.

        Prefers what the source told us when it started playback; otherwise
        looks the station up by name among the favourites, which is what
        makes the line survive a restart or a station someone picked in the
        B&O app. Loaded once and cached — the favourites rarely change.
        """
        if self._station_description:
            return self._station_description
        if not self._blurb_by_name:
            await self._favorite_extras()   # fills _blurb_by_name
        return self._blurb_by_name.get(station_name, "")

    async def _handle_radio_favorites(self, request):
        """GET /beoplay/radio_favorites — the speaker's B&O Radio favourites,
        each with artwork and description where the device offers them."""
        from aiohttp import web
        try:
            favorites = await self._device.async_get_radio_favorites() or []
            extras = await self._favorite_extras()
            enriched = []
            for fav in favorites:
                extra = extras.get(str(fav.get("station", "")), {})
                enriched.append({**fav,
                                 "image": extra.get("image", ""),
                                 "description": extra.get("description", "")})
            return web.json_response({"favorites": enriched},
                                     headers=self._cors_headers())
        except Exception as e:
            logger.warning("radio_favorites failed: %s", e)
            return web.json_response({"favorites": []},
                                     headers=self._cors_headers())

    # ── PlayerBase hooks ──

    async def on_start(self):
        if BeoPlay is None:
            logger.error("pybeoplay not available — run: git submodule update --init")
            sys.exit(1)
        ips = _speaker_ips()
        if not ips:
            logger.error("No speakers configured (set beoplay.speakers or player.ip)")
            sys.exit(1)
        logger.info("Probing %d speaker(s): %s", len(ips), ", ".join(ips))
        # Probed concurrently: an unplugged speaker should cost one timeout,
        # not delay every speaker behind it.
        await asyncio.gather(*(self._add_speaker(ip) for ip in ips))
        if not self._speakers:
            logger.error("No speakers answered — check beoplay.speakers")
            sys.exit(1)
        self._restore_selection()
        # Tell the router which room owns the wheel before anything makes a
        # sound. The selection survives a restart, so the volume overlay
        # should come back naming it — waiting for the first notification
        # would leave it on config's volume.output_name until someone
        # played something, which is exactly how it came to sit on a room
        # the wheel had not driven since boot.
        active = self._active_serial()
        entry = self._speakers.get(active or "")
        if entry is not None:
            pct = self._to_percent(entry["dev"])
            if pct is not None:
                self._spawn(
                    self.report_volume_to_router(pct, self._name_of(active)),
                    name="report_volume")
        # One stream per speaker: playback started in another room is only
        # visible on that room's own stream.
        for serial in self._speakers:
            task = self._spawn(self._monitor_notifications(serial),
                               name=f"beoplay_monitor:{self._name_of(serial)}")
            # PlayerBase.shutdown() cancels _monitor_task; the rest are
            # cancelled with the background-task set.
            self._monitor_task = self._monitor_task or task

    # ── Monitoring (notification stream) ──

    async def _monitor_notifications(self, serial: str):
        """Consume one speaker's notification long-poll stream.

        Every managed speaker gets its own stream, not just the target:
        playback started elsewhere — a DLNA push to another room, or the
        B&O app — is otherwise invisible to us, and the screen would keep
        showing whatever played last. pybeoplay updates that speaker's
        object per notification and invokes the (sync) callback; the
        stream disconnects after ~5 minutes of inactivity, so reconnect
        in a loop.
        """
        entry = self._speakers[serial]
        dev, name = entry["dev"], entry["name"]
        logger.info("Monitoring %s (%s)", name, entry["ip"])
        while self.running:
            try:
                await dev.async_notificationsTask(
                    callback=self._notification_cb(serial))
                # Stream ended normally (idle disconnect) — reconnect
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Notification stream lost for %s: %s", name, e)
                await asyncio.sleep(2)

    def _notification_cb(self, serial: str):
        """Sync callback from pybeoplay — hand off to async processing,
        remembering which speaker it came from."""
        def _cb(notification: dict):
            self._spawn(self._process_device_state(serial),
                        name=f"beoplay_process:{serial}")
        return _cb

    async def _process_device_state(self, serial: str | None = None):
        """Map a speaker's auto-updated attributes to UI/router updates.

        ``serial`` names the speaker whose notification woke us. Only the
        room we are mirroring publishes: the others have already had their
        state recorded by pybeoplay (which is what _active_serial reads),
        and letting them all broadcast would have the rooms fighting over
        the screen.

        Nothing here mutates the user's selection — which room we mirror is
        derived, and an earlier version that adopted it from playback would
        quietly overwrite a deliberate GO-menu pick.
        """
        active = self._active_serial()
        serial = serial or active
        entry = self._speakers.get(serial or "")
        if entry is None or serial != active:
            return
        if active != self._active_logged:
            logger.info("Mirroring %s (was %s)", self._name_of(active or "-"),
                        self._name_of(self._active_logged or "-"))
            self._active_logged = active
        dev = entry["dev"]
        try:
            raw_state = dev.state
            if raw_state == "play":
                state = "playing"
            elif raw_state == "pause":
                state = "paused"
            else:
                state = "stopped"

            # Volume first, then bail on a source we don't follow: the TV on
            # a speaker that also plays music must not wake the screen or
            # put a film's title on it, but the wheel should still work as a
            # TV remote.
            if self._is_ignored(dev):
                pct = self._to_percent(dev)
                if pct is not None:
                    self._spawn(
                        self.report_volume_to_router(pct, self._name_of(active)),
                        name="report_volume")
                self._current_playback_state = "stopped"
                return

            # Wake trigger on transition to playing
            if state == "playing" and self._current_playback_state in (
                "paused", "stopped", None
            ):
                logger.info("Playback started (was: %s), triggering wake",
                            self._current_playback_state)
                self._spawn(self.trigger_wake(), name="trigger_wake")
                if self.seconds_since_command() > USER_ACTION_HORIZON:
                    logger.info("External playback detected, clearing active source")
                    self._spawn(
                        self.notify_router_playback_override(force=True),
                        name="playback_override")
            elif state == "stopped" and self._current_playback_state == "playing":
                if self.seconds_since_command() > USER_ACTION_HORIZON:
                    logger.info("External stop detected")
                    self._spawn(
                        self.notify_router_playback_override(force=True),
                        name="playback_override")

            self._current_playback_state = state

            # Volume reporting (raw device level; router maps to UI via
            # _hw_to_ui/volume.max; base method deduplicates).  The room is
            # named so the volume overlay labels the speaker the wheel
            # actually drives: with B&O speakers configured the wheel always
            # goes through this player, so nobody else is left to tell the
            # router which room that is, and it would otherwise sit on the
            # configured default for ever.
            pct = self._to_percent(dev)
            if pct is not None:
                self._spawn(
                    self.report_volume_to_router(pct, self._name_of(active)),
                    name="report_volume")

            # Track change detection
            title = dev.media_track or ""
            artist = dev.media_artist or ""
            album = dev.media_album or ""
            if not (title or artist):
                return

            # The station we started is only ours until the speaker moves on.
            # Someone AirPlaying to it is a different source, and the URI we
            # remembered has no bearing on what is playing now — left standing
            # it made every later track "radio" for ever: the swap below put
            # the song's *artist* on the title line and the old station's
            # blurb underneath it, so an AirPlayed Tame Impala track read as
            # "Tame Impala / On Track / NRKs barneradio!" under the station's
            # logo. An empty source_id means the speaker has not said yet,
            # which is not the same as having changed — so only a source we
            # can actually read clears it.
            source_id = str(dev.source_id or "")
            if (source_id and not source_id.startswith(("beoradio:", "radio:"))
                    and self._current_track_uri):
                logger.info("Source is now %s — forgetting the station",
                            dev.source or source_id.split(":", 1)[0])
                self._current_track_uri = None
                self._station_description = ""

            # B&O Radio reports the station name as "artist" and the live
            # programme as "track". The now-playing view shows the title line
            # largest, so for radio put the station there and the programme
            # underneath (otherwise the long programme text dominates and the
            # channel is relegated to a smaller line).
            # Detect net radio from the speaker's active source (works even
            # when playback started outside our session, e.g. after a restart)
            # and fall back to our own play URI for the just-started case.
            is_netradio = (
                source_id.startswith(("beoradio:", "radio:"))
                or (self._current_track_uri or "").startswith(NETRADIO_URL_PREFIX)
            )
            if is_netradio:
                disp_title, disp_artist = (artist or "—"), (title or "—")
            else:
                disp_title, disp_artist = (title or "—"), (artist or "—")

            track_id = f"{title}|{artist}|{album}"
            if track_id != self._current_track_id:
                self._current_track_id = track_id

                artwork_base64 = None
                artwork_size = None
                if dev.media_url:
                    result = await self.fetch_artwork(
                        dev.media_url, session=self._http_session)
                    if result:
                        artwork_base64 = result["base64"]
                        artwork_size = result["size"]

                media_data = {
                    "title": disp_title,
                    "artist": disp_artist,
                    # Net radio has no album; the station blurb goes here so
                    # the third line says something about the channel while
                    # the second one tracks the live programme.
                    "album": (await self._blurb_for(disp_title) if is_netradio
                              else album) or "—",
                    "artwork": f"data:image/jpeg;base64,{artwork_base64}" if artwork_base64 else None,
                    "artwork_size": artwork_size,
                    "position": "0:00",
                    "duration": "0:00",
                    "state": state,
                    "volume": self._to_percent(dev) or 0,
                    "speaker_ip": entry["ip"],
                    # Names us as the origin so the router can route volume
                    # back here when no source is active — external playback
                    # has no source to key an adapter off.
                    "player_id": self.id,
                    "service": dev.source or "",
                    "uri": self._current_track_uri or "",
                    "timestamp": int(time.time()),
                }
                self._cached_media_data = media_data
                await self.broadcast_media_update(media_data, "track_change")
                logger.info("Track changed: %s — %s", artist, title)

                # External track change? Clear active source.
                #
                # Not for net radio we are already playing: a live stream
                # changes "track" every time the programme or song does,
                # with no command from us, so this fired within minutes of
                # starting radio and dropped our own source — after which
                # the router believed nothing was playing. A takeover means
                # the *station or source* changed, which shows up as a
                # source_id change, not as new track text on the one we
                # started.
                ours = is_netradio and bool(self._current_track_uri)
                if not ours and self.seconds_since_command() > USER_ACTION_HORIZON:
                    self._spawn(
                        self.notify_router_playback_override(force=True),
                        name="playback_override")
            elif self._cached_media_data:
                self._cached_media_data["state"] = state
                if dev.volume is not None:
                    self._cached_media_data["volume"] = self._to_percent(dev)
        except Exception as e:
            logger.error("Error processing BeoPlay state: %s", e)

    # ── Helpers ──

    def _cache_media_from_meta(self, meta: dict):
        """Seed cached media from the source's meta until notifications refine it."""
        # Remember the blurb: notifications only carry the live programme,
        # so this is the one chance to learn it.
        self._station_description = meta.get("album") or ""
        self._cached_media_data = {
            "title": meta.get("title", "—"),
            "artist": meta.get("artist", "—"),
            "album": self._station_description or "—",
            "artwork": None,
            "artwork_size": None,
            "position": "0:00",
            "duration": "0:00",
            "state": "playing",
            "volume": round(self._device.volume * 100) if self._device.volume is not None else 0,
            "speaker_ip": self.ip,
            "service": "netRadio",
            "uri": self._current_track_uri or "",
            "timestamp": int(time.time()),
        }


async def main():
    player = BeoplayPlayer()
    await player.run()


if __name__ == "__main__":
    asyncio.run(main())
