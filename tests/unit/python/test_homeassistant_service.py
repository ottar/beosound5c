"""Tests for the Home Assistant bridge service (beo-homeassistant).

Exercised with fake websocket / HTTP objects — no network, no real HA.
Pins the contract the frontend and router depend on:

  * HA websocket auth handshake (auth_required → auth token → auth_ok)
  * label resolution from the entity registry (opt-in by label)
  * /ha/entities cache filtering by domain, in the frozen contract shape
  * state_changed on a labeled light → lights_update broadcast to the
    router; labeled switch / unlabeled light → NO broadcast
  * /ha/service input validation (reject before touching HA) and the
    happy-path proxy (merged body + Bearer header)
  * /ha/entities 503 before the first bootstrap completes
  * reconnect → full re-bootstrap
"""

from __future__ import annotations

import asyncio
import json
import types

import aiohttp
import pytest

from homeassistant import (
    HAWebSocket,
    HomeAssistantBridge,
    ha_ws_url,
)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _text_msg(data: dict):
    return types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT,
                                 data=json.dumps(data))


_CLOSE = types.SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None)


class FakeWS:
    """Minimal stand-in for an aiohttp ClientWebSocketResponse (HA protocol).

    Emits the auth_required hello, answers ``auth`` with auth_ok, and lets
    a ``responder`` callback produce result frames for issued commands.
    """

    def __init__(self, auth_ok=True, responder=None):
        self.sent = []
        self.queue = asyncio.Queue()
        self.auth_ok = auth_ok
        self.responder = responder  # fn(payload) -> iterable of reply dicts
        self.closed = False
        self.feed({"type": "auth_required", "ha_version": "2024.1.0"})

    def feed(self, data: dict):
        self.queue.put_nowait(_text_msg(data))

    async def send_json(self, payload):
        self.sent.append(payload)
        if payload.get("type") == "auth":
            self.feed({"type": "auth_ok" if self.auth_ok else "auth_invalid",
                       "ha_version": "2024.1.0", "message": "bad token"})
        elif self.responder is not None:
            for reply in self.responder(payload) or []:
                self.feed(reply)

    async def receive(self):
        return await self.queue.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        msg = await self.queue.get()
        if msg.type == aiohttp.WSMsgType.CLOSED:
            raise StopAsyncIteration
        return msg

    async def close(self):
        self.closed = True
        self.queue.put_nowait(_CLOSE)


async def _aret(value):
    return value


# ── Fake aiohttp HTTP session (for broadcast + service proxy) ──


class _FakeResp:
    def __init__(self, status=200):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return ""


class _FakeSession:
    """Records .post() calls and returns a canned response."""

    def __init__(self, status=200):
        self._status = status
        self.posts = []  # list of (url, json, headers)

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json, headers))
        return _FakeResp(self._status)


class _FakeRequest:
    def __init__(self, method="GET", query=None, body=None):
        self.method = method
        self.query = query or {}
        self._body = body

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _body(resp):
    return json.loads(resp.text)


def _bridge(mock_config, monkeypatch, config=None, token="tok"):
    mock_config(config or {"home_assistant": {
        "url": "http://ha.test:8123", "label": "bs5c"}})
    monkeypatch.setenv("HA_TOKEN", token)
    return HomeAssistantBridge(session=_FakeSession())


# ── URL derivation ──


def test_ha_ws_url_derivation():
    assert ha_ws_url("http://homeassistant.local:8123") == \
        "ws://homeassistant.local:8123/api/websocket"
    assert ha_ws_url("https://ha.example.com/") == \
        "wss://ha.example.com/api/websocket"
    assert ha_ws_url("ha.local:8123") == "ws://ha.local:8123/api/websocket"


# ── 1. WS auth handshake ──


def test_ws_auth_handshake_sends_token():
    async def scenario():
        ws = FakeWS()
        client = HAWebSocket("ws://ha.test:8123/api/websocket", "sekret",
                             ws_factory=lambda: _aret(ws))
        await client.start()
        assert await client.wait_connected(2)
        auth = ws.sent[0]
        assert auth == {"type": "auth", "access_token": "sekret"}
        await client.close()
    _run(scenario())


def test_ws_auth_invalid_raises():
    async def scenario():
        from homeassistant import HAWebSocketError
        ws = FakeWS(auth_ok=False)
        client = HAWebSocket("ws://ha.test:8123/api/websocket", "bad",
                             ws_factory=lambda: _aret(ws))
        client._ws = await client._ws_factory()
        with pytest.raises(HAWebSocketError):
            await client._connect_once()
        assert not client.connected
    _run(scenario())


# ── 2. Label resolution ──


def test_label_resolution(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    registry = [
        {"entity_id": "light.a", "labels": ["bs5c", "other"]},
        {"entity_id": "switch.b", "labels": ["bs5c"]},
        {"entity_id": "light.c", "labels": ["other"]},
        {"entity_id": "light.d", "labels": []},
        {"entity_id": "sensor.e"},  # no labels key
    ]
    bridge._resolve_labeled(registry)
    assert bridge._labeled == {"light.a", "switch.b"}


# ── 3. /ha/entities filtering + contract shape ──


def test_entities_filter_by_domain(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    bridge._bootstrapped = True
    bridge._labeled = {"light.a", "switch.b"}
    bridge._cache = {
        "light.a": {"entity_id": "light.a", "state": "on",
                    "attributes": {"friendly_name": "Zeta Lamp",
                                   "brightness": 200}},
        "switch.b": {"entity_id": "switch.b", "state": "off",
                     "attributes": {"friendly_name": "Fan"}},
    }
    resp = _run(bridge.handle_entities(
        _FakeRequest(query={"domain": "light"})))
    assert resp.status == 200
    payload = _body(resp)
    assert payload["label"] == "bs5c"
    assert len(payload["entities"]) == 1
    ent = payload["entities"][0]
    assert ent == {
        "entity_id": "light.a",
        "name": "Zeta Lamp",
        "state": "on",
        "attributes": {"friendly_name": "Zeta Lamp", "brightness": 200},
    }


def test_entities_sorted_by_name(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    bridge._bootstrapped = True
    bridge._cache = {
        "light.z": {"entity_id": "light.z", "state": "on",
                    "attributes": {"friendly_name": "Zebra"}},
        "light.a": {"entity_id": "light.a", "state": "on",
                    "attributes": {"friendly_name": "Apple"}},
    }
    resp = _run(bridge.handle_entities(
        _FakeRequest(query={"domain": "light"})))
    names = [e["name"] for e in _body(resp)["entities"]]
    assert names == ["Apple", "Zebra"]


def test_entities_name_falls_back_to_entity_id(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    bridge._bootstrapped = True
    bridge._cache = {
        "light.nameless": {"entity_id": "light.nameless", "state": "on",
                           "attributes": {}},
    }
    resp = _run(bridge.handle_entities(
        _FakeRequest(query={"domain": "light"})))
    assert _body(resp)["entities"][0]["name"] == "light.nameless"


def test_entities_invalid_label_400(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    bridge._bootstrapped = True
    resp = _run(bridge.handle_entities(
        _FakeRequest(query={"domain": "light", "label": "bad label!"})))
    assert resp.status == 400


# ── 4. state_changed broadcasts ──


def test_state_changed_light_broadcasts(mock_config, monkeypatch):
    async def scenario():
        bridge = _bridge(mock_config, monkeypatch)
        bridge._labeled = {"light.a"}
        bridge._cache = {}
        await bridge._handle_state_changed({
            "entity_id": "light.a",
            "new_state": {"entity_id": "light.a", "state": "on",
                          "attributes": {"friendly_name": "Lamp"}},
        })
        assert len(bridge._session.posts) == 1
        url, payload, _headers = bridge._session.posts[0]
        from lib.endpoints import ROUTER_BROADCAST
        assert url == ROUTER_BROADCAST
        assert payload["type"] == "lights_update"
        entities = payload["data"]["entities"]
        assert entities == [{
            "entity_id": "light.a",
            "name": "Lamp",
            "state": "on",
            "attributes": {"friendly_name": "Lamp"},
        }]
        # cache also updated
        assert bridge._cache["light.a"]["state"] == "on"
    _run(scenario())


def test_state_changed_switch_does_not_broadcast(mock_config, monkeypatch):
    async def scenario():
        bridge = _bridge(mock_config, monkeypatch)
        bridge._labeled = {"switch.b"}
        await bridge._handle_state_changed({
            "entity_id": "switch.b",
            "new_state": {"entity_id": "switch.b", "state": "on",
                          "attributes": {}},
        })
        # cached but not broadcast (only lights push to the UI)
        assert "switch.b" in bridge._cache
        assert bridge._session.posts == []
    _run(scenario())


def test_state_changed_unlabeled_light_ignored(mock_config, monkeypatch):
    async def scenario():
        bridge = _bridge(mock_config, monkeypatch)
        bridge._labeled = {"light.a"}
        await bridge._handle_state_changed({
            "entity_id": "light.unlabeled",
            "new_state": {"entity_id": "light.unlabeled", "state": "on",
                          "attributes": {}},
        })
        assert bridge._session.posts == []
        assert "light.unlabeled" not in bridge._cache
    _run(scenario())


# ── 5. /ha/service validation ──


@pytest.mark.parametrize("body", [
    {"domain": "light; rm", "service": "turn_on", "entity_id": "light.kitchen"},
    {"domain": "light", "service": "turn on", "entity_id": "light.kitchen"},
    {"domain": "light", "service": "turn_on", "entity_id": "lightkitchen"},
    {"domain": "light", "service": "turn_on", "entity_id": "light.Kitchen"},
    {"domain": "light", "service": "turn_on", "entity_id": "../../etc"},
])
def test_service_rejects_malicious_input(mock_config, monkeypatch, body):
    bridge = _bridge(mock_config, monkeypatch)
    resp = _run(bridge.handle_service(
        _FakeRequest(method="POST", body=body)))
    assert resp.status == 400
    # HA must never be called for invalid input
    assert bridge._session.posts == []


# ── 6. /ha/service happy path ──


def test_service_happy_path(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    resp = _run(bridge.handle_service(_FakeRequest(method="POST", body={
        "domain": "light", "service": "turn_on",
        "entity_id": "light.kitchen", "data": {"brightness_pct": 62},
    })))
    assert resp.status == 200
    assert _body(resp) == {"ok": True}
    assert len(bridge._session.posts) == 1
    url, payload, headers = bridge._session.posts[0]
    assert url == "http://ha.test:8123/api/services/light/turn_on"
    assert payload == {"entity_id": "light.kitchen", "brightness_pct": 62}
    assert headers == {"Authorization": "Bearer tok"}


def test_service_upstream_error_502(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    bridge._session = _FakeSession(status=500)
    resp = _run(bridge.handle_service(_FakeRequest(method="POST", body={
        "domain": "light", "service": "turn_on", "entity_id": "light.kitchen",
    })))
    assert resp.status == 502
    assert _body(resp)["ok"] is False


# ── 7. /ha/entities before bootstrap → 503 ──


def test_entities_503_before_bootstrap(mock_config, monkeypatch):
    bridge = _bridge(mock_config, monkeypatch)
    assert bridge._bootstrapped is False
    resp = _run(bridge.handle_entities(
        _FakeRequest(query={"domain": "light"})))
    assert resp.status == 503
    assert "error" in _body(resp)


# ── 8. Reconnect re-bootstraps ──


def test_reconnect_re_bootstraps(mock_config, monkeypatch):
    """After a WS drop the client reconnects and the bootstrap callback
    runs again against the fresh connection."""
    async def scenario():
        def responder(payload):
            t = payload.get("type")
            if t == "config/entity_registry/list":
                return [{
                    "id": payload["id"], "type": "result", "success": True,
                    "result": [{"entity_id": "light.a", "labels": ["bs5c"]}]}]
            if t == "get_states":
                return [{"id": payload["id"], "type": "result", "success": True,
                         "result": [{"entity_id": "light.a", "state": "on",
                                     "attributes": {}}]}]
            if t == "subscribe_events":
                return [{"id": payload["id"], "type": "result",
                         "success": True, "result": None}]
            return []

        ws_objs = [FakeWS(responder=responder), FakeWS(responder=responder)]
        made = []

        async def factory():
            ws = ws_objs[len(made)]
            made.append(ws)
            return ws

        bootstrap_count = {"n": 0}
        bridge = _bridge(mock_config, monkeypatch)

        real_bootstrap = bridge._bootstrap

        async def counting_bootstrap():
            bootstrap_count["n"] += 1
            await real_bootstrap()

        bridge._bootstrap = counting_bootstrap
        bridge.ws = HAWebSocket(
            "ws://ha.test:8123/api/websocket", "tok",
            on_event=bridge._on_event, on_connect=bridge._bootstrap,
            ws_factory=factory)
        await bridge.ws.start()
        assert await bridge.ws.wait_connected(2)

        # Wait for the first bootstrap to complete.
        for _ in range(50):
            if bridge._bootstrapped:
                break
            await asyncio.sleep(0.02)
        assert bootstrap_count["n"] == 1
        assert bridge._labeled == {"light.a"}

        # Drop the connection — maintain loop should reconnect via factory.
        bridge._bootstrapped = False
        await ws_objs[0].close()

        for _ in range(100):
            if len(made) >= 2 and bridge._bootstrapped:
                break
            await asyncio.sleep(0.02)
        assert len(made) == 2
        assert bootstrap_count["n"] == 2
        await bridge.ws.close()

    _run(scenario())
