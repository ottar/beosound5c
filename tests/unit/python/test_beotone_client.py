"""Tests for the shared Beotone HTTP client.

No network: aiohttp's session is a MagicMock whose request() returns an
async context manager wrapping a fake response.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.beotone_client import BeotoneClient, BeotoneError


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _session(status=200, body=None, exc=None):
    """Build a fake ClientSession whose request() yields one response."""
    session = MagicMock()
    if exc is not None:
        session.request = MagicMock(side_effect=exc)
        return session
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=body)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    session.request = MagicMock(return_value=ctx)
    return session


@pytest.fixture
def client_factory():
    def _make(**kw):
        return BeotoneClient("http://10.0.0.10:8000", _session(**kw))
    return _make


# ── Requests ──

def test_get_returns_parsed_json(client_factory):
    c = client_factory(body={"state": "play"})
    assert _run(c.get("/api/player")) == {"state": "play"}


def test_get_passes_query_params(client_factory):
    c = client_factory(body=[])
    _run(c.get("/api/library/recent", limit=20))
    _, kwargs = c._session.request.call_args
    assert kwargs["params"] == {"limit": 20}


def test_get_omits_params_when_none_given(client_factory):
    c = client_factory(body=[])
    _run(c.get("/api/player"))
    _, kwargs = c._session.request.call_args
    assert kwargs["params"] is None


def test_post_sends_json_payload(client_factory):
    c = client_factory(body={"status": "ok"})
    _run(c.post("/api/player/play-track", {"track_id": 42}))
    args, kwargs = c._session.request.call_args
    assert args[0] == "POST"
    assert args[1] == "http://10.0.0.10:8000/api/player/play-track"
    assert kwargs["json"] == {"track_id": 42}


def test_put_uses_put_method(client_factory):
    c = client_factory(body={"status": "ok"})
    _run(c.put("/api/player/volume", {"volume": 30}))
    args, _ = c._session.request.call_args
    assert args[0] == "PUT"


def test_post_allows_empty_payload(client_factory):
    """Transport endpoints take no body."""
    c = client_factory(body={"status": "ok"})
    _run(c.post("/api/player/next"))
    _, kwargs = c._session.request.call_args
    assert kwargs["json"] is None


# ── Errors ──

def test_http_error_raises_beotone_error_with_detail(client_factory):
    c = client_factory(status=503, body={"detail": "No active speaker"})
    with pytest.raises(BeotoneError) as e:
        _run(c.get("/api/player/next"))
    assert "503" in str(e.value)
    assert "No active speaker" in str(e.value)


def test_http_error_with_non_dict_body(client_factory):
    c = client_factory(status=500, body="boom")
    with pytest.raises(BeotoneError):
        _run(c.get("/api/player"))


def test_transport_failure_raises_beotone_error(client_factory):
    c = client_factory(exc=OSError("connection refused"))
    with pytest.raises(BeotoneError):
        _run(c.get("/api/player"))


def test_beotone_error_is_not_swallowed_and_rewrapped(client_factory):
    """A BeotoneError raised for a 4xx must not be re-wrapped by the
    generic except — the HTTP status has to survive to the caller."""
    c = client_factory(status=404, body={"detail": "No tracks found"})
    with pytest.raises(BeotoneError) as e:
        _run(c.post("/api/player/play-genre", {"genre": "bebop"}))
    assert "404" in str(e.value)
    assert "failed:" not in str(e.value)


# ── Artwork URLs ──

def test_image_url_prefixes_relative_paths(client_factory):
    c = client_factory(body=None)
    assert c.image_url("album-art/Foo.jpg") == \
        "http://10.0.0.10:8000/album-art/Foo.jpg"
    # Leading slash is tolerated, not doubled
    assert c.image_url("/album-art/Foo.jpg") == \
        "http://10.0.0.10:8000/album-art/Foo.jpg"


def test_image_url_passes_absolute_urls_through(client_factory):
    c = client_factory(body=None)
    url = "https://resources.tidal.com/images/abc/640x640.jpg"
    assert c.image_url(url) == url


def test_image_url_passes_data_uris_through(client_factory):
    c = client_factory(body=None)
    assert c.image_url("data:image/png;base64,AAA") == \
        "data:image/png;base64,AAA"


def test_image_url_of_empty_is_empty(client_factory):
    c = client_factory(body=None)
    assert c.image_url("") == ""
    assert c.image_url(None) == ""


# ── URL shapes ──

def test_base_url_strips_trailing_slash():
    c = BeotoneClient("http://10.0.0.10:8000/", _session(body=None))
    assert c.base_url == "http://10.0.0.10:8000"


def test_ws_url_derived_from_base():
    c = BeotoneClient("http://10.0.0.10:8000", _session(body=None))
    assert c.ws_url == "ws://10.0.0.10:8000/ws"


def test_ws_url_https_becomes_wss():
    c = BeotoneClient("https://beotone.example", _session(body=None))
    assert c.ws_url == "wss://beotone.example/ws"


def test_empty_base_url_is_tolerated():
    """An unconfigured backend must not crash at construction — the
    player checks for it and exits with a clear message instead."""
    c = BeotoneClient("", _session(body=None))
    assert c.base_url == ""
    assert c.image_url("album-art/x.jpg") == "/album-art/x.jpg"
