/**
 * LIGHTS View Controller (Home Assistant)
 *
 * Native arc view (same structural pattern as JOIN — see
 * web/sources/join/view.js) listing HA `light.*` entities labelled
 * "bs5c". Context: menu/lights.
 *
 *  - Nav wheel scrolls/selects a light.
 *  - Volume wheel trims the SELECTED light's brightness (claims the
 *    wheel away from master volume — see handleVolumeEvent).
 *  - ‹ / › step the selected light's colour temperature ±250K.
 *  - Short GO toggles the selected light on/off.
 *
 * A row is a name over a 240px brightness bar, and nothing else: no
 * percentage, no kelvin, no lamp glyph. The bar's track is drawn on
 * EVERY row (not just the selected one) so the whole list reads as a
 * column of level meters — an off light is an empty track rather than
 * a blank row. Lights with no brightness support read full or empty.
 *
 * Backend contract (beo-homeassistant, :8781 by default):
 *  - GET  {haServiceUrl}/ha/entities?domain=light
 *         -> { label, entities: [{entity_id, name, state, attributes}] }
 *  - POST {haServiceUrl}/ha/service
 *         { domain:'light', service:'turn_on'|'turn_off', entity_id, data? }
 *  - Broadcast push (ws-dispatcher.js): "lights_update" -> updateMetadata
 *    with { entities: [...changed lights...] }.
 */

// ── Pure math helpers ────────────────────────────────────────────
// Exposed early as window.LightsMath so tests/unit/js/test_lights_math.js
// can load just this slice (everything above the LightsView IIFE below)
// without needing to stub the DOM/fetch/etc.

const KELVIN_STEP = 250;
// Throttle window, not a debounce: the first wheel event goes out at
// once and the rest follow at this cadence for as long as the wheel is
// turning, so the lamp tracks the wheel instead of jumping when you
// stop. It also sets how coarse a fast spin looks — every event inside
// one window collapses into a single jump — so it is kept just under a
// Hue bridge's ~10 calls/s per light rather than as slow as it could be.
const SEND_INTERVAL_MS = 100;
const ECHO_SUPPRESS_MS = 1500;

const CT_CAPABLE = 'color_temp';
const BRIGHTNESS_CAPABLE_MODES = new Set([
    'brightness', 'color_temp', 'hs', 'rgb', 'rgbw', 'rgbww', 'xy', 'white',
]);

function pctFromBrightness(brightness) {
    if (brightness == null) return 0;
    return Math.round(brightness / 255 * 100);
}

/** Same non-linear accumulation as the master volume wheel and JOIN's
 * per-speaker volume (hardware-input.js / join/view.js handleVolumeEvent):
 * finer steps at low values, coarser near the top.
 *
 * The divisor is a QUARTER of the master volume wheel's (3.5 vs. 14) on
 * purpose: the wheel emits ~72 events per revolution, so /14 spent two
 * full turns on one lamp and /7 one. At /3.5 the sweep is ~36 events —
 * half a turn, which is as much wheel as a lamp is worth. Volume keeps
 * its own feel; this is only the lights view. */
function stepBrightness(pct, direction, speed) {
    const dirSign = direction === 'clock' ? 1 : -1;
    const s = speed || 10;
    const scale = 1.5 - (pct / 100) * 0.9;
    const next = pct + dirSign * (s / 3.5) * scale;
    return Math.max(0, Math.min(100, next));
}

function stepKelvin(kelvin, direction, minK, maxK) {
    const delta = direction === 'left' ? -KELVIN_STEP : KELVIN_STEP;
    return Math.max(minK, Math.min(maxK, kelvin + delta));
}

function supportsBrightness(modes) {
    if (!Array.isArray(modes)) return false;
    return modes.some(m => BRIGHTNESS_CAPABLE_MODES.has(m));
}

function supportsCt(modes) {
    if (!Array.isArray(modes)) return false;
    return modes.includes(CT_CAPABLE);
}

window.LightsMath = {
    pctFromBrightness,
    stepBrightness,
    stepKelvin,
    supportsBrightness,
    supportsCt,
};

// ── LIGHTS View Controller ───────────────────────────────────────
window.LightsView = (() => {
    const HA_URL = getServiceUrl('haServiceUrl', 8781);

    // ── State ──
    let menuActive = false;
    let mountGen = 0;   // increments per init(); suspended stale inits bail
    let lights = [];    // canonical model snapshot — persists across destroy→init
    let loading = false;

    // Arc browser state (same pattern as JOIN/CD)
    let arcItems = [];
    let arcTargetIndex = 0;
    let arcCurrentIndex = 0;
    let arcAnimFrame = null;
    let arcSnapTimer = null;
    let lastScrollTime = 0;
    let lastClickedItemId = null;

    // Per-entity throttled service calls + echo suppression bookkeeping.
    // These persist across mount cycles (a queued change must survive a
    // quick nav-away/back, and lastKnownPct/lastSentAt are session-scoped).
    const pendingByEntity = new Map();   // entityId -> { data?, off?, timer }
    const inFlightEntities = new Set();  // entityId currently POSTing
    const lastSentAt = new Map();        // entityId -> Date.now() of last successful send
    const lastKnownPct = new Map();      // entityId -> last known "on" brightness pct

    // Softarc constants (shared via ArcMath)
    const _ac = ArcMath.getConstants();
    const SCROLL_SPEED = _ac.scrollSpeed;
    const SCROLL_STEP = _ac.scrollStep;
    const SNAP_DELAY = _ac.snapDelay;

    /** Reset transient state. ``lights`` deliberately persists across
     * destroy→init cycles so the view renders instantly from the previous
     * snapshot on nav-back (mirrors JOIN's ``devices``). */
    function resetState() {
        if (arcSnapTimer) clearTimeout(arcSnapTimer);
        if (arcAnimFrame) cancelAnimationFrame(arcAnimFrame);
        menuActive = false;
        loading = false;
        arcItems = [];
        arcTargetIndex = 0;
        arcCurrentIndex = 0;
        arcAnimFrame = null;
        arcSnapTimer = null;
        lastScrollTime = 0;
        lastClickedItemId = null;
    }

    // ── Model ──

    function modelFromEntity(e) {
        const attrs = e.attributes || {};
        const modes = attrs.supported_color_modes || [];
        const on = e.state === 'on';
        const unavailable = e.state === 'unavailable';

        let brightnessPct;
        if (on && attrs.brightness != null) {
            brightnessPct = LightsMath.pctFromBrightness(attrs.brightness);
            lastKnownPct.set(e.entity_id, brightnessPct);
        } else if (lastKnownPct.has(e.entity_id)) {
            brightnessPct = lastKnownPct.get(e.entity_id);
        } else {
            brightnessPct = 60;
        }

        const minK = attrs.min_color_temp_kelvin ?? 2000;
        const maxK = attrs.max_color_temp_kelvin ?? 6500;
        const kelvin = attrs.color_temp_kelvin ?? Math.round((minK + maxK) / 2);

        return {
            id: e.entity_id,
            label: e.name || e.entity_id,
            on,
            unavailable,
            brightnessPct,
            kelvin,
            minK,
            maxK,
            supportsBrightness: LightsMath.supportsBrightness(modes),
            supportsCt: LightsMath.supportsCt(modes),
        };
    }

    /** The bar's fill, 0–100. An off or unavailable light reads empty;
     * a light with no brightness support is simply full or empty. The
     * remembered level of an off light is deliberately NOT shown — off
     * is off. */
    function levelFor(m) {
        if (m.unavailable || !m.on) return 0;
        if (!m.supportsBrightness) return 100;
        return Math.max(0, Math.min(100, Math.round(m.brightnessPct)));
    }

    // ── Lifecycle ──

    async function init() {
        if (!document.getElementById('lights-view')) return;
        resetState();
        menuActive = true;
        // Mount generation: an older init() suspended at an await and
        // resuming after a remount passes the shared menuActive check and
        // would render into a container that's no longer ours.
        const gen = ++mountGen;

        // Cached-first render: draw the previous snapshot immediately so
        // the view isn't blank while the network fetch is in flight.
        // refreshLights() below patches any changes in place.
        if (lights.length > 0) {
            buildArcItems();
            renderArc();
            startAnimation();
            refreshLights();
        } else {
            loading = true;
            renderLoading();
            const { ok, entities } = await fetchEntities();
            if (gen !== mountGen || !menuActive) return;  // destroyed/remounted while fetching
            loading = false;

            if (!ok) {
                renderError();
            } else {
                lights = entities.map(modelFromEntity);
                if (lights.length === 0) {
                    renderEmpty();
                } else {
                    buildArcItems();
                    renderArc();
                    startAnimation();
                }
            }
        }
    }

    function destroy() {
        // Flush any pending throttled service call immediately (fire-and
        // forget) so a queued brightness/CT change isn't lost on nav-away.
        for (const entityId of Array.from(pendingByEntity.keys())) {
            flushEntity(entityId);
        }
        resetState();
    }

    /** Fetch fresh data and update in-place without flicker. */
    async function refreshLights() {
        if (!menuActive || loading) return;
        const { ok, entities } = await fetchEntities();
        if (!ok || !menuActive) return;
        applyEntityUpdates(entities);
    }

    async function fetchEntities() {
        try {
            const resp = await fetch(`${HA_URL}/ha/entities?domain=light`);
            if (!resp.ok) {
                if (resp.status === 503) {
                    const body = await resp.json().catch(() => ({}));
                    console.warn('[LIGHTS] HA not connected:', body.error || resp.status);
                } else {
                    console.warn(`[LIGHTS] Entities fetch failed: HTTP ${resp.status}`);
                }
                return { ok: false, entities: [] };
            }
            const data = await resp.json();
            return { ok: true, entities: data.entities || [] };
        } catch (e) {
            console.warn('[LIGHTS] Entities fetch failed:', e);
            return { ok: false, entities: [] };
        }
    }

    /** Merge fresh entity data (from GET or a broadcast push) into
     * ``lights``, skipping any entity we have an optimistic change in
     * flight for (echo suppression), then patch/rebuild the arc. */
    function applyEntityUpdates(entityList) {
        if (!entityList || !entityList.length) return;
        const now = Date.now();

        for (const e of entityList) {
            const id = e.entity_id;
            if (pendingByEntity.has(id) || inFlightEntities.has(id)) continue;
            const sentAt = lastSentAt.get(id);
            if (sentAt && (now - sentAt) < ECHO_SUPPRESS_MS) continue;

            const model = modelFromEntity(e);
            const idx = lights.findIndex(l => l.id === id);
            if (idx === -1) lights.push(model);
            else lights[idx] = model;
        }

        if (!menuActive) return;

        const oldIds = arcItems.map(i => i.id).join(',');
        buildArcItems();
        const newIds = arcItems.map(i => i.id).join(',');

        if (arcItems.length === 0) {
            renderEmpty();
            return;
        }

        if (oldIds !== newIds) {
            arcCurrentIndex = Math.max(0, Math.min(arcCurrentIndex, arcItems.length - 1));
            arcTargetIndex = Math.round(arcCurrentIndex);
            const container = document.getElementById('lights-arc-container');
            if (container) container.innerHTML = '';
            renderArc();
            startAnimation();
        } else {
            patchArcContent();
        }
    }

    /** Update visible DOM elements in-place when item data changes
     * (background refresh / broadcast push — no scroll in progress). */
    function patchArcContent() {
        for (const item of arcItems) patchRow(item);
    }

    /** Patch a single row's DOM in place: dimming and bar fill. Used both
     * for optimistic (wheel/GO/‹›) feedback and for background merges. */
    function patchRow(item) {
        const container = document.getElementById('lights-arc-container');
        if (!container) return;
        const el = container.querySelector(`[data-item-id="${item.id}"]`);
        if (!el) return;

        el.classList.toggle('lights-item-unavailable', !!item.unavailable);
        el.classList.toggle('lights-item-off', !item.unavailable && !item.on);

        syncBar(el, item);
    }

    /** Update the row's bar fill. The bar itself is always present (the
     * track is part of every row), so this only moves the fill. */
    function syncBar(el, item) {
        const fill = el.querySelector('.lights-vol-fill');
        if (fill) fill.style.width = `${levelFor(item)}%`;
    }

    function buildBar(item) {
        const bar = document.createElement('div');
        bar.className = 'lights-vol';
        const fill = document.createElement('div');
        fill.className = 'lights-vol-fill';
        fill.style.width = `${levelFor(item)}%`;
        bar.appendChild(fill);
        return bar;
    }

    // ── Arc Browser ──

    /** Rebuild ``arcItems`` from ``lights``. A fresh array each call (not
     * an alias of ``lights``) so callers can diff old vs. new id sets
     * before this runs (see applyEntityUpdates). Model objects themselves
     * are shared by reference, so an optimistic mutation on an arcItems
     * entry (handleVolumeEvent/handleButton) is visible on the matching
     * ``lights`` entry too. */
    function buildArcItems() {
        arcItems = lights.slice();
    }

    function getVisibleItems() {
        return ArcMath.getVisibleItems(arcCurrentIndex, arcItems);
    }

    function updateExistingElements(container) {
        const existingItems = Array.from(container.querySelectorAll('.cd-arc-item'));
        const visibleItems = getVisibleItems();

        if (existingItems.length !== visibleItems.length) return false;

        for (let i = 0; i < existingItems.length; i++) {
            if (!existingItems[i] || !visibleItems[i] ||
                existingItems[i].dataset.itemId !== visibleItems[i].id) {
                return false;
            }
        }

        existingItems.forEach((element, index) => {
            const item = visibleItems[index];
            if (!item) return;
            // Shared render contract: translate-only row + wheel-rim trim
            // (text-only rows: no depth-scale child). See ArcMath.applyRow.
            ArcMath.applyRow(element, item);

            const nameEl = element.querySelector('.cd-arc-item-name');
            if (item.isSelected && !element.classList.contains('cd-arc-item-selected')) {
                element.classList.add('cd-arc-item-selected');
                if (nameEl) nameEl.classList.add('selected');
            } else if (!item.isSelected && element.classList.contains('cd-arc-item-selected')) {
                element.classList.remove('cd-arc-item-selected');
                if (nameEl) nameEl.classList.remove('selected');
            }

            syncBar(element, item);
        });

        return true;
    }

    function renderArc() {
        const container = document.getElementById('lights-arc-container');
        if (!container || !arcItems.length) return;

        if (updateExistingElements(container)) return;

        container.innerHTML = '';
        const visibleItems = getVisibleItems();

        for (const item of visibleItems) {
            const el = document.createElement('div');
            el.className = 'cd-arc-item leaf';
            el.dataset.itemId = item.id;
            if (item.isSelected) el.classList.add('cd-arc-item-selected');
            if (item.unavailable) el.classList.add('lights-item-unavailable');
            else if (!item.on) el.classList.add('lights-item-off');

            const textEl = document.createElement('div');
            textEl.className = 'cd-arc-item-text';

            const nameEl = document.createElement('div');
            nameEl.className = 'cd-arc-item-name';
            if (item.isSelected) nameEl.classList.add('selected');
            nameEl.textContent = item.label;
            textEl.appendChild(nameEl);
            textEl.appendChild(buildBar(item));

            el.appendChild(textEl);

            container.appendChild(el);
            // After append: connected, so the rim trim can measure the row.
            ArcMath.applyRow(el, item);
        }
    }

    function renderLoading() {
        const container = document.getElementById('lights-arc-container');
        if (!container) return;
        container.innerHTML = '';
        const msg = document.createElement('div');
        msg.className = 'lights-empty';
        msg.textContent = 'Loading…';
        container.appendChild(msg);
    }

    function renderEmpty() {
        const container = document.getElementById('lights-arc-container');
        if (!container) return;
        container.innerHTML = '';
        const msg = document.createElement('div');
        msg.className = 'lights-empty';
        msg.innerHTML = 'No lights found<br><span style="font-size:13px;opacity:0.5">Label entities "bs5c" in Home Assistant</span>';
        container.appendChild(msg);
    }

    function renderError() {
        const container = document.getElementById('lights-arc-container');
        if (!container) return;
        container.innerHTML = '';
        const msg = document.createElement('div');
        msg.className = 'lights-empty';
        msg.textContent = 'Home Assistant unreachable';
        container.appendChild(msg);
    }

    function checkForSelectionClick() {
        const centerIndex = Math.round(arcCurrentIndex);
        const currentItem = arcItems[centerIndex];
        if (currentItem && currentItem.id !== lastClickedItemId) {
            lastClickedItemId = currentItem.id;
            if (window.uiStore?.sendClickCommand) {
                window.uiStore.sendClickCommand();
            }
        }
    }

    function startAnimation() {
        if (arcAnimFrame) return;
        let lastRenderedIndex = -999;
        let lastRenderTime = 0;
        const MIN_RENDER_INTERVAL = 16;

        function tick() {
            const route = window.uiStore?.currentRoute;
            if (route !== 'menu/lights') {
                arcAnimFrame = null;
                return;
            }

            const diff = arcTargetIndex - arcCurrentIndex;
            if (Math.abs(diff) < 0.01) {
                arcCurrentIndex = arcTargetIndex;
            } else {
                arcCurrentIndex += diff * SCROLL_SPEED;
            }

            checkForSelectionClick();

            const positionChanged = Math.abs(arcCurrentIndex - lastRenderedIndex) > 0.001;
            const now = Date.now();
            const enoughTimeElapsed = (now - lastRenderTime) >= MIN_RENDER_INTERVAL;

            if (positionChanged && enoughTimeElapsed) {
                renderArc();
                lastRenderedIndex = arcCurrentIndex;
                lastRenderTime = now;
            }

            arcAnimFrame = requestAnimationFrame(tick);
        }
        arcAnimFrame = requestAnimationFrame(tick);
    }

    function scrollArc(direction, speed) {
        const speedMultiplier = Math.min(speed / 10, 5);
        const scrollStep = SCROLL_STEP * speedMultiplier;

        if (direction === 'clock') {
            arcTargetIndex = Math.min(arcItems.length - 1, arcTargetIndex + scrollStep);
        } else {
            arcTargetIndex = Math.max(0, arcTargetIndex - scrollStep);
        }

        lastScrollTime = Date.now();

        if (arcSnapTimer) clearTimeout(arcSnapTimer);
        arcSnapTimer = setTimeout(() => {
            if (Date.now() - lastScrollTime >= SNAP_DELAY) {
                const closest = Math.round(arcTargetIndex);
                arcTargetIndex = Math.max(0, Math.min(arcItems.length - 1, closest));
            }
        }, SNAP_DELAY);

        startAnimation();
    }

    function snapToNearest() {
        const nearest = Math.round(arcCurrentIndex);
        arcCurrentIndex = Math.max(0, Math.min(arcItems.length - 1, nearest));
        arcTargetIndex = arcCurrentIndex;
        if (arcSnapTimer) {
            clearTimeout(arcSnapTimer);
            arcSnapTimer = null;
        }
    }

    // ── Throttled sender ──
    //
    // Leading-edge throttle per entity: the first change goes out
    // immediately and further ones follow every SEND_INTERVAL_MS while
    // the wheel keeps turning, always carrying the latest merged value.
    // A trailing call is guaranteed because a change that arrives inside
    // the window schedules the timer rather than being dropped.

    /** Store ``pending`` for ``entityId`` and make sure it gets sent:
     * now if the entity is idle and outside the throttle window, else on
     * a timer for the remainder of it. */
    function scheduleSend(entityId, pending) {
        pendingByEntity.set(entityId, pending);
        if (pending.timer) return;

        const since = Date.now() - (lastSentAt.get(entityId) ?? 0);
        const wait = Math.max(0, SEND_INTERVAL_MS - since);
        if (wait === 0 && !inFlightEntities.has(entityId)) {
            flushEntity(entityId);
            return;
        }
        // In flight with the window already expired: retry a full window
        // later rather than piling a second request on the same light.
        pending.timer = setTimeout(() => { flushEntity(entityId); },
                                   wait || SEND_INTERVAL_MS);
    }

    function queueChange(entityId, patch) {
        const existing = pendingByEntity.get(entityId);
        // A queued turn_off is superseded — but clear ITS timer first,
        // or the orphan fires and flushes this change early.
        if (existing?.off && existing.timer) clearTimeout(existing.timer);
        const pending = (existing && !existing.off) ? existing : { data: {} };
        pending.data = { ...pending.data, ...patch };
        scheduleSend(entityId, pending);
    }

    function queueOff(entityId) {
        const existing = pendingByEntity.get(entityId);
        if (existing?.timer) clearTimeout(existing.timer);
        scheduleSend(entityId, { off: true });
    }

    /** Fire the queued change for one entity now (used by the trailing
     * throttle timer, and by destroy()/GO to flush immediately). */
    function flushEntity(entityId) {
        const pending = pendingByEntity.get(entityId);
        if (!pending) return Promise.resolve();
        pendingByEntity.delete(entityId);
        if (pending.timer) clearTimeout(pending.timer);
        return sendService(entityId, pending);
    }

    /** POST /ha/service. ``pending`` is either { off: true } or
     * { data: {...} } (turn_on with the merged brightness/CT patch, or
     * an empty data object for a bare turn_on — e.g. GO's explicit
     * toggle, which must send no data per the API contract). */
    function sendService(entityId, pending) {
        inFlightEntities.add(entityId);
        // Stamped when the request LEAVES, not when it lands: it starts
        // the throttle window (so a slow HA doesn't stretch the cadence)
        // and the echo-suppression window (which must cover the round
        // trip, not begin after it).
        lastSentAt.set(entityId, Date.now());
        const body = pending.off
            ? { domain: 'light', service: 'turn_off', entity_id: entityId }
            : {
                domain: 'light', service: 'turn_on', entity_id: entityId,
                ...(pending.data && Object.keys(pending.data).length ? { data: pending.data } : {}),
            };
        return fetch(`${HA_URL}/ha/service`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        }).catch(e => {
            console.warn('[LIGHTS] Service call failed:', e);
        }).finally(() => {
            inFlightEntities.delete(entityId);
        });
    }

    // ── Event Handlers ──

    function handleNavEvent(data) {
        if (menuActive && arcItems.length) {
            scrollArc(data.direction, data.speed || 10);
            return true;
        }
        return false;
    }

    /** Volume wheel over the selected light row trims ITS brightness
     * (hardware-input.js offers views the wheel before the global master
     * volume — see hardware-input.js handleVolumeEvent). Only falls
     * through to master volume when the list is empty/not loaded. */
    function handleVolumeEvent(data) {
        if (!menuActive || !arcItems.length) return false;

        const item = arcItems[Math.round(arcCurrentIndex)];
        if (!item) return false;
        if (item.unavailable || !item.supportsBrightness) return true;  // consume, no-op

        const dirSign = data.direction === 'clock' ? 1 : -1;
        if (!item.on && dirSign < 0) return true;  // wheel-down on an off light: no-op

        // An off light dims up from 0, not from its remembered level:
        // the empty bar you are looking at IS the starting point, so the
        // wheel moves what you see. (GO is the other affordance — it
        // hands the light back to HA, which restores its own level.)
        const wasOff = !item.on;
        const base = item.on ? item.brightnessPct : 0;
        const nextPct = LightsMath.stepBrightness(base, data.direction, data.speed || 10);

        if (wasOff) item.on = true;
        item.brightnessPct = nextPct;

        if (item.brightnessPct <= 0) {
            item.on = false;
            item.brightnessPct = 0;
            lastKnownPct.set(item.id, 0);
            queueOff(item.id);
        } else {
            lastKnownPct.set(item.id, Math.round(item.brightnessPct));
            queueChange(item.id, { brightness_pct: Math.round(item.brightnessPct) });
        }

        patchRow(item);
        return true;
    }

    function handleButton(button) {
        if (!menuActive || !arcItems.length) return false;

        if (button === 'go') {
            snapToNearest();
            const item = arcItems[arcTargetIndex];
            if (!item || item.unavailable) return true;

            // Explicit toggle overrides any queued brightness/CT change —
            // drop anything queued, this is the authoritative command.
            const pending = pendingByEntity.get(item.id);
            if (pending?.timer) clearTimeout(pending.timer);
            pendingByEntity.delete(item.id);

            const turningOn = !item.on;
            item.on = turningOn;
            patchRow(item);
            sendService(item.id, turningOn ? { data: {} } : { off: true });
            return true;
        }

        if (button === 'left' || button === 'right') {
            const item = arcItems[Math.round(arcCurrentIndex)];
            if (!item || item.unavailable || !item.supportsCt) return true;

            item.kelvin = LightsMath.stepKelvin(item.kelvin, button, item.minK, item.maxK);
            if (!item.on) item.on = true;  // HA turns the light on as a side effect
            patchRow(item);
            queueChange(item.id, { color_temp_kelvin: Math.round(item.kelvin) });
            return true;
        }

        return false;
    }

    /** Broadcast push: { entities: [...changed lights...] }. Echo
     * suppression (see applyEntityUpdates) keeps our own optimistic
     * changes from being clobbered by the round-trip. */
    function updateMetadata(data) {
        if (!data || !Array.isArray(data.entities)) return;
        applyEntityUpdates(data.entities);
    }

    // ── Public API ──
    return {
        init,
        destroy,
        handleNavEvent,
        handleButton,
        handleVolumeEvent,
        updateMetadata,
        get isActive() { return menuActive; },
    };
})();

// ── LIGHTS Source Preset ──
window.SourcePresets = window.SourcePresets || {};
window.SourcePresets.lights = {
    controller: window.LightsView,
    item: { title: 'LYS', path: 'menu/lights' },
    view: {
        title: 'LYS',
        content: `
            <div id="lights-view" class="media-view" style="background: black;">
                <div id="lights-arc-container" class="cd-arc-container"></div>
            </div>`
    },

    onMount() {
        if (window.LightsView) window.LightsView.init();
    },

    onRemove() {
        if (window.LightsView) window.LightsView.destroy();
    },
};
