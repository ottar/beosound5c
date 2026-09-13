# BeoSound 5c
# Copyright (C) 2024-2026 Markus Kirsten
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Attribution required — see LICENSE, Section 7(b).

"""
BeoPlay speaker-service volume adapter — forwards to beo-player-beoplay.

Distinct from ``beoplay.py``, which talks NetworkLink straight to one
configured IP. That is right when a single speaker *is* the system, but
this device manages several and the one being listened to changes: the
player service follows playback and knows which speaker that is, so this
adapter stays a dumb pipe and lets it decide.
"""

import logging

import aiohttp

from ..endpoints import BEOPLAY_PLAYER_PORT
from .base import VolumeAdapter

logger = logging.getLogger("beo-router.volume.beoplay_service")


class BeoplayServiceVolume(VolumeAdapter):
    """Master volume via the local BeoPlay speaker service."""

    def __init__(self, max_volume: int, session: aiohttp.ClientSession,
                 port: int = BEOPLAY_PLAYER_PORT):
        super().__init__(max_volume, debounce_ms=50)
        self._session = session
        self._base = f"http://127.0.0.1:{port}"

    async def _apply_volume(self, volume: float) -> None:
        try:
            async with self._session.post(
                f"{self._base}/player/volume",
                json={"volume": int(volume)},
                timeout=aiohttp.ClientTimeout(total=3.0),
            ) as resp:
                if resp.status == 200:
                    logger.info("-> BeoPlay volume: %.0f%%", volume)
                else:
                    body = await resp.text()
                    logger.warning("BeoPlay volume set failed: HTTP %d %s",
                                   resp.status, body[:120])
        except Exception as e:
            logger.warning("BeoPlay player service unreachable: %s", e)

    async def get_volume(self) -> float | None:
        try:
            async with self._session.get(
                f"{self._base}/player/status",
                timeout=aiohttp.ClientTimeout(total=3.0),
            ) as resp:
                if resp.status != 200:
                    return None
                vol = (await resp.json()).get("volume")
                return float(vol) if vol is not None else None
        except Exception as e:
            logger.warning("Could not read BeoPlay volume: %s", e)
            return None

    async def get_output_name(self) -> str | None:
        """The room the player service is mirroring.

        Read once at router startup: the player only volunteers the name
        with a volume report, and a silent speaker sends none — so without
        this a router restart would leave the overlay on the configured
        default until something played.
        """
        try:
            async with self._session.get(
                f"{self._base}/player/status",
                timeout=aiohttp.ClientTimeout(total=3.0),
            ) as resp:
                if resp.status != 200:
                    return None
                return (await resp.json()).get("output_name") or None
        except Exception as e:
            logger.debug("Could not read BeoPlay output name: %s", e)
            return None

    async def is_on(self) -> bool:
        return True  # B&O speakers power-manage themselves

    async def power_on(self) -> None:
        await self._standby(True)

    async def power_off(self) -> None:
        await self._standby(False)

    async def _standby(self, on: bool) -> None:
        """Power the room the player service is driving.

        Same reasoning as the volume above: the speaker being listened to
        changes, so the pipe stays dumb and the player service picks. It
        may decline — a speaker playing the television is in use even
        though it reports itself stopped — which is a normal answer here,
        not an error.
        """
        try:
            async with self._session.post(
                f"{self._base}/player/standby",
                json={"on": on},
                timeout=aiohttp.ClientTimeout(total=5.0),
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.warning("BeoPlay power %s failed: HTTP %d %s",
                                   "on" if on else "off", resp.status, body[:120])
                    return
                data = await resp.json()
                if data.get("status") == "skipped":
                    logger.info("BeoPlay power off skipped: %s is in use",
                                data.get("speaker") or "speaker")
                else:
                    logger.info("-> BeoPlay power %s: %s", "on" if on else "off",
                                data.get("speaker") or "speaker")
        except Exception as e:
            logger.warning("BeoPlay player service unreachable: %s", e)
