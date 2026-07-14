#!/usr/bin/env python3
"""BeoSound 5c Home Assistant Bridge (beo-homeassistant).

Token-holding bridge between the kiosk UI and a Home Assistant instance.
The browser must NEVER talk to HA directly — it talks to this service,
which holds the long-lived token (HA_TOKEN from secrets.env) and a
persistent authenticated websocket to HA.

Opt-in by label: only HA entities carrying the configured label
(``home_assistant.label``, default ``bs5c``) are exposed.  Labels are
resolved from the entity registry; state is cached from ``get_states``
and kept live via ``state_changed`` events.  Light state changes are
pushed to the UI through the router broadcast endpoint (``lights_update``)
so the arc-list view updates without polling.

HTTP surface (port 8781, all CORS-enabled):
  * GET  /ha/entities?domain=light[&label=...]  — labeled entities from cache
  * POST /ha/service  {domain,service,entity_id,data}  — proxy a HA service call
  * GET  /health  — {"status":"ok","ha_connected":bool}

Websocket protocol (HA native, /api/websocket):
  auth_required → auth(access_token) → auth_ok; commands carry an
  incrementing integer id and are answered by a matching result frame;
  subscribed events arrive as {"type":"event","event":{...}}.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal

import aiohttp
from aiohttp import web

from lib.background_tasks import BackgroundTaskSet
from lib.config import cfg
from lib.endpoints import ROUTER_BROADCAST
from lib.loop_monitor import LoopMonitor

logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(message)s')
log = logging.getLogger('beo-homeassistant')
logging.getLogger('aiohttp').setLevel(logging.WARNING)

HTTP_PORT = 8781

CONNECT_TIMEOUT = 10
CALL_TIMEOUT = 30
RECONNECT_DELAY_INITIAL = 1
RECONNECT_DELAY_MAX = 30

# Short timeout for the fire-and-forget broadcast to the router — the
# router may be down/restarting and we must not stall the WS dispatch.
BROADCAST_TIMEOUT = 2
SERVICE_CALL_TIMEOUT = 5

# Validation patterns for the /ha/service proxy — reject anything that
# isn't a plain HA domain/service/entity id before we ever touch HA.
_DOMAIN_RE = re.compile(r"^[a-z_]{1,32}$")
_SERVICE_RE = re.compile(r"^[a-z_]{1,32}$")
_ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def ha_ws_url(http_url: str) -> str:
    """Derive the HA websocket URL from its HTTP base URL.

    ``http://homeassistant.local:8123`` → ``ws://homeassistant.local:8123/api/websocket``
    (and https → wss).  A bare host with no scheme is assumed http.
    """
    url = (http_url or "").rstrip("/")
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):] + "/api/websocket"
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):] + "/api/websocket"
    return "ws://" + url + "/api/websocket"


class HAWebSocketError(Exception):
    """A websocket command failed — transport-level or an HA error result."""


class HAWebSocket:
    """Persistent authenticated websocket to a Home Assistant server.

    Mirrors lib.ma_client.MAClient: a maintain/reconnect loop with capped
    exponential backoff, request/response correlation by incrementing
    integer id, and automatic event dispatch to ``on_event``.  On every
    (re)connect the ``on_connect`` callback runs concurrently with the
    dispatch loop so it can issue commands (bootstrap) without deadlocking.

    ``ws_factory`` exists for tests: an async callable returning a ws-like
    object (send_json + async iteration + receive + close).
    """

    def __init__(self, ws_url: str, token: str,
                 session: aiohttp.ClientSession | None = None,
                 on_event=None, on_connect=None, on_disconnect=None,
                 ws_factory=None):
        self.ws_url = ws_url
        self.token = token
        self._session = session
        self._own_session = session is None
        self._on_event = on_event
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._ws_factory = ws_factory
        self._ws = None
        self._connected = asyncio.Event()
        self._closing = False
        self._maintain_task: asyncio.Task | None = None
        self._msg_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._tasks = BackgroundTaskSet(log, label="ha-ws")

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    async def start(self):
        if self._maintain_task is None or self._maintain_task.done():
            self._closing = False
            self._maintain_task = self._tasks.spawn(
                self._maintain(), name="ha_ws_maintain")

    async def wait_connected(self, timeout: float = CONNECT_TIMEOUT) -> bool:
        try:
            await asyncio.wait_for(self._connected.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def call(self, msg_type: str, timeout: float = CALL_TIMEOUT, **args):
        """Send a command and await its result payload.

        Returns the ``result`` field of the matching result frame; raises
        HAWebSocketError on an unsuccessful result or transport failure.
        """
        if not self.connected or self._ws is None:
            raise HAWebSocketError(f"not connected to HA ({self.ws_url})")
        self._msg_id += 1
        mid = self._msg_id
        payload = {"id": mid, "type": msg_type, **args}
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await self._ws.send_json(payload)
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise HAWebSocketError(f"{msg_type} timed out after {timeout}s") from None
        finally:
            self._pending.pop(mid, None)

    async def close(self):
        self._closing = True
        await self._tasks.cancel_all()
        self._maintain_task = None
        await self._teardown_ws()
        if self._own_session and self._session:
            await self._session.close()
            self._session = None

    # ── Connection lifecycle ──

    async def _maintain(self):
        delay = RECONNECT_DELAY_INITIAL
        while not self._closing:
            try:
                await self._connect_once()
                delay = RECONNECT_DELAY_INITIAL
                await self._dispatch_loop()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("HA connection lost (%s): %s", self.ws_url, e)
            await self._teardown_ws()
            if self._closing:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_DELAY_MAX)

    async def _connect_once(self):
        # A fresh connection restarts HA's id sequence — reset ours too.
        self._msg_id = 0
        if self._ws_factory is not None:
            self._ws = await self._ws_factory()
        else:
            if self._session is None:
                self._session = aiohttp.ClientSession()
            self._ws = await self._session.ws_connect(
                self.ws_url, heartbeat=25,
                timeout=aiohttp.ClientWSTimeout(ws_close=CONNECT_TIMEOUT))
        # HA sends auth_required first, before any command.
        hello = await self._receive_json()
        if hello.get("type") == "auth_required":
            await self._ws.send_json({"type": "auth", "access_token": self.token})
            res = await self._receive_json()
            if res.get("type") == "auth_invalid":
                raise HAWebSocketError(
                    f"HA auth rejected: {res.get('message')}")
            if res.get("type") != "auth_ok":
                raise HAWebSocketError(
                    f"unexpected HA auth reply: {res.get('type')}")
            log.info("Authenticated to HA %s (version %s)",
                     self.ws_url, res.get("ha_version"))
        elif hello.get("type") != "auth_ok":
            raise HAWebSocketError(
                f"unexpected HA handshake frame: {hello.get('type')}")
        self._connected.set()
        if self._on_connect:
            # Run bootstrap concurrently with the dispatch loop: it issues
            # call()s whose responses are only read once _dispatch_loop is
            # running, so awaiting it inline here would deadlock.
            self._tasks.spawn(self._run_on_connect(), name="ha_on_connect")

    async def _run_on_connect(self):
        try:
            await self._on_connect()
        except Exception as e:
            log.error("HA on_connect (bootstrap) failed: %s", e)

    async def _receive_json(self) -> dict:
        msg = await asyncio.wait_for(self._ws.receive(), CONNECT_TIMEOUT)
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise HAWebSocketError(
                f"unexpected ws message during handshake: {msg.type}")
        return json.loads(msg.data)

    async def _teardown_ws(self):
        was_connected = self._connected.is_set()
        self._connected.clear()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(HAWebSocketError("connection lost"))
        self._pending.clear()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if was_connected and self._on_disconnect:
            try:
                await self._on_disconnect()
            except Exception as e:
                log.error("HA on_disconnect callback failed: %s", e)

    # ── Message dispatch ──

    async def _dispatch_loop(self):
        async for msg in self._ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    log.warning("Non-JSON ws message ignored")
                    continue
                self._handle_message(data)
            elif msg.type in (aiohttp.WSMsgType.ERROR,
                              aiohttp.WSMsgType.CLOSE,
                              aiohttp.WSMsgType.CLOSED):
                break

    def _handle_message(self, data: dict):
        mtype = data.get("type")
        if mtype == "result":
            mid = data.get("id")
            fut = self._pending.get(mid)
            if fut is None or fut.done():
                return
            if data.get("success"):
                fut.set_result(data.get("result"))
            else:
                err = data.get("error") or {}
                fut.set_exception(HAWebSocketError(
                    str(err.get("message") or err.get("code") or "HA error")))
            return
        if mtype == "event":
            if self._on_event:
                self._tasks.spawn(
                    self._safe_event(data.get("event") or {}),
                    name="ha_event")

    async def _safe_event(self, event: dict):
        try:
            await self._on_event(event)
        except Exception as e:
            log.error("HA event handler failed for %s: %s",
                      event.get("event_type"), e)


class HomeAssistantBridge:
    """HA bridge: label resolution, live state cache, HTTP surface."""

    def __init__(self, session: aiohttp.ClientSession | None = None):
        self.label = cfg("home_assistant", "label", default="bs5c")
        self.ha_url = cfg("home_assistant", "url",
                          default="http://homeassistant.local:8123")
        self.token = os.getenv("HA_TOKEN", "")

        self._session = session
        self._own_session = session is None
        self._runner: web.AppRunner | None = None
        self._tasks = BackgroundTaskSet(log, label="ha-bridge")

        self._labeled: set[str] = set()          # entity_ids carrying our label
        self._cache: dict[str, dict] = {}         # entity_id -> HA state dict
        self._bootstrapped = False                # first full sync completed

        self.ws: HAWebSocket | None = None

    # ── Lifecycle ──

    async def start(self):
        if self._session is None:
            self._session = aiohttp.ClientSession()
        if not self.token:
            log.warning("No HA_TOKEN set — HA websocket will fail to authenticate")
        self.ws = HAWebSocket(
            ha_ws_url(self.ha_url), self.token, session=self._session,
            on_event=self._on_event, on_connect=self._bootstrap)
        await self.ws.start()
        await self._start_http()
        log.info("HA bridge ready (label=%s, ha=%s)", self.label, self.ha_url)

    async def _start_http(self):
        app = web.Application()
        app.router.add_get("/ha/entities", self.handle_entities)
        app.router.add_options("/ha/entities", self.handle_entities)
        app.router.add_post("/ha/service", self.handle_service)
        app.router.add_options("/ha/service", self.handle_service)
        app.router.add_get("/health", self.handle_health)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", HTTP_PORT)
        await site.start()
        log.info("HA bridge HTTP server on port %d", HTTP_PORT)

    async def stop(self):
        await self._tasks.cancel_all()
        if self.ws:
            await self.ws.close()
        if self._runner:
            await self._runner.cleanup()
        if self._own_session and self._session:
            await self._session.close()
            self._session = None

    # ── Bootstrap (runs on every WS (re)connect) ──

    async def _bootstrap(self):
        registry = await self.ws.call("config/entity_registry/list")
        self._resolve_labeled(registry or [])
        states = await self.ws.call("get_states")
        self._cache = {
            s["entity_id"]: s for s in (states or [])
            if s.get("entity_id") in self._labeled
        }
        await self.ws.call("subscribe_events", event_type="state_changed")
        await self.ws.call("subscribe_events",
                           event_type="entity_registry_updated")
        self._bootstrapped = True
        log.info("HA bootstrap complete: %d labeled entities (%d cached)",
                 len(self._labeled), len(self._cache))

    def _resolve_labeled(self, registry: list):
        """Rebuild the labeled entity set from an entity-registry list.

        An entry is labeled when its ``labels`` list contains our label —
        for ALL domains (domain filtering happens at query time so future
        HA domains can reuse the same registry without re-bootstrapping).
        """
        self._labeled = {
            e["entity_id"] for e in registry
            if e.get("entity_id") and self.label in (e.get("labels") or [])
        }

    # ── Live events ──

    async def _on_event(self, event: dict):
        etype = event.get("event_type")
        if etype == "state_changed":
            await self._handle_state_changed(event.get("data") or {})
        elif etype == "entity_registry_updated":
            await self._handle_registry_updated()

    async def _handle_state_changed(self, data: dict):
        entity_id = data.get("entity_id")
        if entity_id not in self._labeled:
            return
        new_state = data.get("new_state")
        if new_state is None:
            # Entity removed / became unavailable with no state.
            self._cache.pop(entity_id, None)
            return
        self._cache[entity_id] = new_state
        # Only lights push to the UI in v1 — other labeled domains are
        # cached for /ha/entities but don't drive the lights view.
        if entity_id.startswith("light."):
            await self._broadcast_lights([entity_id])

    async def _handle_registry_updated(self):
        """A label/registry change — re-resolve the labeled set.

        Kept deliberately simple: re-list the registry, drop cache entries
        that lost the label, and fetch states for newly labeled entities.
        """
        old = self._labeled
        registry = await self.ws.call("config/entity_registry/list")
        self._resolve_labeled(registry or [])
        for eid in list(self._cache):
            if eid not in self._labeled:
                self._cache.pop(eid, None)
        new_ids = self._labeled - old
        if new_ids:
            states = await self.ws.call("get_states")
            for s in (states or []):
                if s.get("entity_id") in new_ids:
                    self._cache[s["entity_id"]] = s

    async def _broadcast_lights(self, entity_ids: list):
        entities = [self._contract(self._cache[e])
                    for e in entity_ids if e in self._cache]
        if not entities:
            return
        payload = {"type": "lights_update", "data": {"entities": entities}}
        try:
            async with self._session.post(
                ROUTER_BROADCAST, json=payload,
                timeout=aiohttp.ClientTimeout(total=BROADCAST_TIMEOUT)) as resp:
                if resp.status != 200:
                    log.warning("router broadcast returned HTTP %d", resp.status)
        except Exception as e:
            # Router may be down/restarting — never let this stall the WS.
            log.debug("router broadcast failed: %s", e)

    @staticmethod
    def _contract(state: dict) -> dict:
        """The FROZEN entity contract shared with the frontend."""
        attrs = state.get("attributes") or {}
        entity_id = state.get("entity_id", "")
        return {
            "entity_id": entity_id,
            "name": attrs.get("friendly_name") or entity_id,
            "state": state.get("state", ""),
            "attributes": attrs,
        }

    # ── HTTP handlers ──

    @staticmethod
    def _cors(resp: web.Response) -> web.Response:
        resp.headers['Access-Control-Allow-Origin'] = '*'
        return resp

    @staticmethod
    def _preflight(methods: str) -> web.Response:
        return web.Response(headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': methods,
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    async def handle_entities(self, request: web.Request) -> web.Response:
        if request.method == 'OPTIONS':
            return self._preflight('GET, OPTIONS')

        label = request.query.get('label')
        if label is not None and not _LABEL_RE.match(label):
            return self._cors(web.json_response(
                {"error": "invalid label"}, status=400))

        if not self._bootstrapped:
            return self._cors(web.json_response(
                {"error": "home assistant not connected"}, status=503))

        domain = request.query.get('domain')
        prefix = f"{domain}." if domain else None
        entities = [
            self._contract(state)
            for eid, state in self._cache.items()
            if prefix is None or eid.startswith(prefix)
        ]
        entities.sort(key=lambda e: e["name"].lower())
        return self._cors(web.json_response(
            {"label": self.label, "entities": entities}))

    async def handle_service(self, request: web.Request) -> web.Response:
        if request.method == 'OPTIONS':
            return self._preflight('POST, OPTIONS')

        try:
            body = await request.json()
        except Exception:
            return self._cors(web.json_response(
                {"error": "invalid json"}, status=400))

        domain = body.get("domain", "")
        service = body.get("service", "")
        entity_id = body.get("entity_id", "")
        data = body.get("data") or {}

        if not _DOMAIN_RE.match(str(domain)):
            return self._cors(web.json_response(
                {"error": "invalid domain"}, status=400))
        if not _SERVICE_RE.match(str(service)):
            return self._cors(web.json_response(
                {"error": "invalid service"}, status=400))
        if not _ENTITY_RE.match(str(entity_id)):
            return self._cors(web.json_response(
                {"error": "invalid entity_id"}, status=400))
        if not isinstance(data, dict):
            return self._cors(web.json_response(
                {"error": "invalid data"}, status=400))

        url = f"{self.ha_url}/api/services/{domain}/{service}"
        payload = {"entity_id": entity_id, **data}
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            async with self._session.post(
                url, json=payload, headers=headers,
                timeout=aiohttp.ClientTimeout(total=SERVICE_CALL_TIMEOUT)) as resp:
                if 200 <= resp.status < 300:
                    return self._cors(web.json_response({"ok": True}))
                return self._cors(web.json_response(
                    {"ok": False, "error": f"HA returned HTTP {resp.status}"},
                    status=502))
        except Exception as e:
            return self._cors(web.json_response(
                {"ok": False, "error": str(e)}, status=502))

    async def handle_health(self, request: web.Request) -> web.Response:
        connected = bool(self.ws and self.ws.connected)
        return self._cors(web.json_response(
            {"status": "ok", "ha_connected": connected}))


async def main():
    bridge = HomeAssistantBridge()
    await bridge.start()

    loop_monitor = LoopMonitor().start()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    await stop_event.wait()

    await loop_monitor.stop()
    await bridge.stop()


if __name__ == '__main__':
    asyncio.run(main())
