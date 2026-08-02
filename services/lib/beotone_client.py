# BeoSound 5c
# Copyright (C) 2024-2026 Markus Kirsten
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Attribution required — see LICENSE, Section 7(b).

"""Shared HTTP client for the Beotone backend.

Beotone is an external FastAPI server (default port 8000) that owns a
merged local+Tidal music library and drives B&O NetworkLink speakers.
Both ``players/beotone_player.py`` and ``sources/beotone/service.py`` talk to
it, so request plumbing, error wrapping and artwork-URL resolution live
here rather than being duplicated — the same split as ``lib/ma_client.py``
serves for Music Assistant.

The API has no authentication and returns FastAPI's default error shape
``{"detail": "..."}``; every non-2xx is surfaced as :class:`BeotoneError`
so callers can degrade gracefully instead of leaking aiohttp exceptions.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

log = logging.getLogger(__name__)


class BeotoneError(RuntimeError):
    """Beotone returned a non-2xx response, or was unreachable."""


class BeotoneClient:
    """Thin async wrapper around Beotone's REST API."""

    def __init__(self, base_url: str, session: aiohttp.ClientSession):
        self._base = (base_url or "").rstrip("/")
        self._session = session

    @property
    def base_url(self) -> str:
        return self._base

    @property
    def ws_url(self) -> str:
        """WebSocket URL for Beotone's ``player_state`` feed."""
        if self._base.startswith("https://"):
            return "wss://" + self._base[len("https://"):] + "/ws"
        if self._base.startswith("http://"):
            return "ws://" + self._base[len("http://"):] + "/ws"
        return self._base + "/ws"

    # ── Requests ──

    async def get(self, path: str, **params) -> Any:
        return await self._request("GET", path, params=params or None)

    async def post(self, path: str, payload: dict | None = None, *,
                   timeout: float = 15.0) -> Any:
        # Play commands load a queue and hand it to the speaker over DLNA,
        # which can take several seconds — hence the longer default.
        return await self._request("POST", path, payload=payload,
                                   timeout=timeout)

    async def put(self, path: str, payload: dict | None = None, *,
                  timeout: float = 10.0) -> Any:
        return await self._request("PUT", path, payload=payload,
                                   timeout=timeout)

    async def _request(self, method: str, path: str, *,
                       params: dict | None = None,
                       payload: dict | None = None,
                       timeout: float = 10.0) -> Any:
        url = f"{self._base}{path}"
        try:
            async with self._session.request(
                method, url,
                params=params,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                # content_type=None: some endpoints answer 204/empty body.
                body = await resp.json(content_type=None)
                if resp.status >= 400:
                    detail = (body.get("detail")
                              if isinstance(body, dict) else body)
                    raise BeotoneError(
                        f"{method} {path} -> HTTP {resp.status}: {detail}")
                return body
        except BeotoneError:
            # Must not fall into the generic handler below, or the HTTP
            # status would be buried under a "failed:" wrapper.
            raise
        except Exception as e:
            raise BeotoneError(f"{method} {path} failed: {e}") from e

    # ── Helpers ──

    def image_url(self, artwork_url: str | None) -> str:
        """Resolve a Beotone artwork field to an absolute URL.

        Beotone returns either an absolute URL (Tidal CDN) or a path
        relative to its own root with no leading slash
        (``album-art/Foo.jpg``).
        """
        if not artwork_url:
            return ""
        if artwork_url.startswith(("http://", "https://", "data:")):
            return artwork_url
        return f"{self._base}/{artwork_url.lstrip('/')}"
