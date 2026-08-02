"""Beotone volume adapter — volume and power via the Beotone backend.

Routing through Beotone rather than straight at the speaker (as the
``beoplay`` adapter does) means a volume change follows Beotone's
multiroom grouping: PUT /api/player/volume applies to the active speaker
*and* every speaker joined to it.
"""

import logging

import aiohttp

from .base import VolumeAdapter
from ..beotone_client import BeotoneClient, BeotoneError

logger = logging.getLogger("beo-router.volume.beotone")


class BeotoneVolume(VolumeAdapter):
    """Volume control via the Beotone REST API."""

    def __init__(self, base_url: str, speaker_ip: str, max_volume: int,
                 session: aiohttp.ClientSession):
        super().__init__(max_volume, debounce_ms=50)
        self._speaker_ip = speaker_ip
        self._client = BeotoneClient(base_url, session)

    async def _apply_volume(self, volume: float) -> None:
        # ``volume`` arrives in the device's hardware scale (the router
        # already mapped UI 0-100 → 0-volume.max). Beotone's endpoint
        # takes the same 0-100 device scale, so pass it straight through.
        level = int(round(max(0.0, min(float(volume), 100.0))))
        try:
            await self._client.put("/api/player/volume", {"volume": level})
            logger.info("-> Beotone volume: hw level %d", level)
        except BeotoneError as e:
            logger.warning("Beotone unreachable: %s", e)

    async def get_volume(self) -> float | None:
        try:
            state = await self._client.get("/api/player")
        except BeotoneError as e:
            logger.warning("Could not read Beotone volume: %s", e)
            return None
        volume = state.get("volume")
        if volume is None:
            return None
        logger.info("Beotone volume read: hw level %d", int(volume))
        return float(volume)

    async def is_on(self) -> bool:
        try:
            state = await self._client.get("/api/player")
        except BeotoneError as e:
            logger.warning("Could not read Beotone power state: %s", e)
            return False
        speaker = state.get("speaker") or {}
        return bool(speaker.get("is_on"))

    async def power_on(self) -> None:
        await self._standby(True)

    async def power_off(self) -> None:
        await self._standby(False)

    async def _standby(self, on: bool) -> None:
        """Beotone's standby endpoint takes ``on`` = "powered on"."""
        if not self._speaker_ip:
            logger.debug("No beotone.speaker_ip — skipping power change")
            return
        try:
            await self._client.put(f"/api/speakers/{self._speaker_ip}/standby",
                                   {"on": on})
        except BeotoneError as e:
            logger.warning("Beotone power %s failed: %s",
                           "on" if on else "off", e)
