"""
Pluggable volume adapters for BeoSound 5c audio outputs.

Each adapter handles volume control, power management, and debouncing for a
specific output type.  The factory function ``create_volume_adapter`` reads
config.json and returns the correct adapter.

Supported types:
  - ``beolab5``                 – BeoLab 5 via controller REST API (default)
  - ``sonos``                  – Sonos speaker via SoCo library
  - ``bluesound``              – BlueSound speaker via BluOS HTTP API
  - ``beoplay``                – B&O BeoPlay/NetworkLink speaker via pybeoplay
  - ``music_assistant``        – group-aware volume via the MA player service
  - ``powerlink``              – B&O speakers via masterlink.py mixer HTTP API
  - ``c4amp``                  – Control4 amplifier via UDP
  - ``hdmi``                   – HDMI1 audio output (ALSA software volume)
  - ``spdif``                  – S/PDIF HAT output (ALSA software volume)
  - ``rca``                    – RCA analog output (no volume control)
"""

import logging

import aiohttp

from ..config import cfg
from .base import VolumeAdapter
from .beolab5 import BeoLab5Volume
from .beoplay import BeoplayVolume
from .beotone import BeotoneVolume
from .bluesound import BluesoundVolume
from .c4amp import C4AmpVolume
from .hdmi import HdmiVolume
from .local import LocalVolume
from .music_assistant import MusicAssistantVolume
from .powerlink import PowerLinkVolume
from .rca import RcaVolume
from .sonos import SonosVolume
from .spdif import SpdifVolume

logger = logging.getLogger("beo-router.volume")

__all__ = [
    "VolumeAdapter",
    "LocalVolume",
    "BeoLab5Volume",
    "BeoplayVolume",
    "BluesoundVolume",
    "C4AmpVolume",
    "HdmiVolume",
    "MusicAssistantVolume",
    "PowerLinkVolume",
    "RcaVolume",
    "SonosVolume",
    "SpdifVolume",
    "infer_volume_type",
    "create_volume_adapter",
]


def infer_volume_type() -> str:
    """Infer the volume adapter type from config.json.

    Returns the explicit ``volume.type`` if set, otherwise derives it from
    ``player.type``: sonos/bluesound/beoplay/music_assistant map to
    themselves, local/powerlink map to "powerlink", everything else
    defaults to "beolab5".
    """
    vol_type = cfg("volume", "type")
    if vol_type is None:
        player_type = str(cfg("player", "type", default="")).lower()
        if player_type in ("sonos", "bluesound", "beoplay", "music_assistant",
                           "beotone"):
            vol_type = player_type
        elif player_type in ("local", "powerlink"):
            vol_type = "powerlink"
        else:
            vol_type = "beolab5"
    return str(vol_type).lower()


def create_volume_adapter(session: aiohttp.ClientSession,
                          vol_type: str | None = None) -> VolumeAdapter:
    """Create the right volume adapter based on config.json.

    ``vol_type`` overrides :func:`infer_volume_type`.  The router uses it to
    build a second adapter when Beotone runs alongside Music Assistant, so
    the wheel can follow whichever source is actually playing.

    Reads from config.json "volume" section:
      type        – "beolab5", "sonos", "bluesound", "beoplay", "beotone",
                    "music_assistant", "powerlink", "c4amp", "hdmi",
                    "spdif", or "rca".
                    If omitted, defaults to player.type for
                    sonos/bluesound/beoplay/music_assistant, "powerlink"
                    for local/powerlink, otherwise "beolab5".
      host        – target host/IP (not used by hdmi/spdif/rca/powerlink-localhost)
      max         – max volume percentage (default 70)
      zone        – C4 amp output zone, e.g. "01" (c4amp only, default "01")
      input       – C4 amp source input for power_on (c4amp only, default "01")
      mixer_port  – masterlink.py mixer HTTP port (default 8768, powerlink only)
    """
    vol_type = (vol_type or infer_volume_type()).lower()
    # Default host: use player IP for sonos/bluesound, otherwise beolab5 controller
    vol_host_default = "beolab5-controller.local"
    if vol_type in ("sonos", "bluesound", "beoplay") and not cfg("volume", "host"):
        vol_host_default = cfg("player", "ip", default="")
    elif vol_type == "powerlink" and not cfg("volume", "host"):
        vol_host_default = "localhost"
    vol_host = cfg("volume", "host", default=vol_host_default)
    vol_max = int(cfg("volume", "max", default=70))

    if vol_type == "powerlink":
        host = cfg("volume", "host", default="localhost")
        port = int(cfg("volume", "mixer_port", default=8768))
        vol_default = int(cfg("volume", "default", default=30))
        logger.info("Volume adapter: PowerLink via masterlink.py @ %s:%d (max %d, default %d)",
                     host, port, vol_max, vol_default)
        return PowerLinkVolume(host, vol_max, vol_default, session, port)
    elif vol_type == "c4amp":
        zone = str(cfg("volume", "zone", default="01"))
        input_id = str(cfg("volume", "input", default="01"))
        logger.info("Volume adapter: C4 amp @ %s zone %s (max %d%%)",
                     vol_host, zone, vol_max)
        return C4AmpVolume(vol_host, vol_max, zone, input_id)
    elif vol_type == "bluesound":
        logger.info("Volume adapter: BlueSound @ %s (max %d%%)", vol_host, vol_max)
        return BluesoundVolume(vol_host, vol_max, session)
    elif vol_type == "beoplay":
        logger.info("Volume adapter: BeoPlay @ %s (max %d%%)", vol_host, vol_max)
        return BeoplayVolume(vol_host, vol_max, session)
    elif vol_type == "beotone":
        # Reads its URL from beotone_base_url(), not volume.host — the
        # Beotone backend is a separate address from the speaker.
        from ..endpoints import beotone_base_url
        speaker_ip = cfg("beotone", "speaker_ip", default="")
        base = beotone_base_url()
        logger.info("Volume adapter: Beotone @ %s speaker %s (max %d%%)",
                    base, speaker_ip or "<unset>", vol_max)
        return BeotoneVolume(base, speaker_ip, vol_max, session)
    elif vol_type == "beoplay_service":
        # Not volume.host: the speaker service picks the speaker, because
        # which one is being listened to changes (see beoplay_service.py).
        from .beoplay_service import BeoplayServiceVolume
        logger.info("Volume adapter: BeoPlay via speaker service (max %d%%)",
                    vol_max)
        return BeoplayServiceVolume(vol_max, session)
    elif vol_type == "music_assistant":
        logger.info("Volume adapter: Music Assistant via player service "
                    "(max %d%%)", vol_max)
        return MusicAssistantVolume(vol_max, session)
    elif vol_type == "sonos":
        logger.info("Volume adapter: Sonos @ %s (max %d%%)", vol_host, vol_max)
        return SonosVolume(vol_host, vol_max)
    elif vol_type == "hdmi":
        logger.info("Volume adapter: HDMI1 ALSA software volume (max %d%%)", vol_max)
        return HdmiVolume(vol_max)
    elif vol_type == "spdif":
        logger.info("Volume adapter: S/PDIF ALSA software volume (max %d%%)", vol_max)
        return SpdifVolume(vol_max)
    elif vol_type == "rca":
        logger.info("Volume adapter: RCA analog output (no volume control, max %d%%)", vol_max)
        return RcaVolume(vol_max)
    else:
        logger.info("Volume adapter: BeoLab 5 @ %s (max %d%%)", vol_host, vol_max)
        return BeoLab5Volume(vol_host, vol_max, session)
