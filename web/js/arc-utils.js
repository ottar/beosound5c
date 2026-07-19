// Arc Math Utilities
// Shared positioning math for all arc-based list views (softarc, CD, Spotify).
// Single source of truth — all arc item positioning flows through here.

const ArcMath = (() => {

    /**
     * Read softarc constants from the centralized Constants object.
     * Works in both parent page and iframe contexts.
     */
    function getConstants() {
        const _sa = (window.parent?.Constants || window.Constants)?.softarc || {};
        return {
            middleIndex:          _sa.middleIndex ?? 4,
            baseItemSize:         _sa.baseItemSize ?? 128,
            maxRadius:            _sa.maxRadius ?? 220,
            horizontalMultiplier: _sa.horizontalMultiplier ?? 0.35,
            baseXOffset:          _sa.baseXOffset ?? 200,
            scrollSpeed:          _sa.scrollSpeed ?? 0.5,
            scrollStep:           _sa.scrollStep ?? 0.5,
            snapDelay:            _sa.snapDelay ?? 0010,
            scaleFactor:          _sa.scaleFactor ?? 0.10,
            scaleFloor:           _sa.scaleFloor ?? 0.58,
            arcRadius:            _sa.arcRadius ?? 620,
        };
    }

    // Physical-wheel config (Constants.wheel — the canonical model of
    // where the wheel sits on the panel), resolved once since Constants
    // is frozen at load time. Left uncached while Constants is still
    // missing so early calls retry.
    let _wheelCfgCache;
    function _wheelCfg() {
        if (_wheelCfgCache !== undefined) return _wheelCfgCache;
        const parentC = window.parent?.Constants || window.Constants;
        if (!parentC) return null;
        const w = parentC.wheel;
        _wheelCfgCache = {
            hubX: w?.centerX ?? 1146,
            rimR: w?.radius ?? 0,      // 0 = trim disabled
            gap:  w?.gap ?? 12,
        };
        return _wheelCfgCache;
    }

    /**
     * X of the physical wheel's rim at vertical offset `y` from the list
     * centre (which coincides with the wheel hub height). Rows right-trim
     * against this so text never runs under the wheel. Returns Infinity
     * when the rim doesn't reach this row (or the trim is disabled via
     * Constants.wheel.radius = 0).
     */
    function wheelRimX(y) {
        const cfg = _wheelCfg();
        if (!cfg || !cfg.rimR || Math.abs(y) >= cfg.rimR) return Infinity;
        return cfg.hubX - Math.sqrt(cfg.rimR * cfg.rimR - y * y);
    }

    /**
     * Compute the visual properties of an item at a given relative position.
     *
     * @param {number} actualRelativePos - Distance from center (fractional, negative=above).
     * @param {Object} [opts] - Override defaults from Constants.softarc.
     * @param {number} [opts.baseXOffset]
     * @param {number} [opts.maxRadius]
     * @param {number} [opts.horizontalMultiplier]
     * @param {number} [opts.baseItemSize]
     * @param {number} [opts.scaleFactor]  - Scale falloff per unit distance (default Constants.softarc.scaleFactor).
     * @param {number} [opts.scaleFloor]   - Minimum scale (default Constants.softarc.scaleFloor).
     * @param {number} [opts.padding=20]         - Vertical gap between items.
     * @returns {{ x: number, y: number, scale: number, opacity: number }}
     */
    function getItemPosition(actualRelativePos, opts = {}) {
        const c = getConstants();
        const absPos            = Math.abs(actualRelativePos);
        const baseXOffset       = opts.baseXOffset ?? c.baseXOffset;
        const maxRadius         = opts.maxRadius ?? c.maxRadius;
        const horizontalMult    = opts.horizontalMultiplier ?? c.horizontalMultiplier;
        const baseItemSize      = opts.baseItemSize ?? c.baseItemSize;
        const scaleFactor       = opts.scaleFactor ?? c.scaleFactor;
        const scaleFloor        = opts.scaleFloor ?? c.scaleFloor;
        const padding           = opts.padding ?? 20;
        const arcRadius         = opts.arcRadius ?? c.arcRadius;

        // Scale is quantised to 1/100 so consumers that write it into a
        // transform string get a stable value once the wheel settles
        // (continuous floats made every frame's string unique → a style
        // write per row per frame even at rest).
        const scale = Math.round(Math.max(scaleFloor, 1.0 - absPos * scaleFactor) * 100) / 100;
        const y     = actualRelativePos * (baseItemSize * scale + padding);
        // Horizontal position follows a true circle of radius arcRadius
        // (like the original BeoSound 5 arc): items bow left at the centre
        // and curve right toward the ends. Falls back to the old linear
        // model when arcRadius is 0/unset (maxRadius × horizontalMultiplier).
        const x = arcRadius > 0
            ? baseXOffset + (arcRadius - Math.sqrt(Math.max(0, arcRadius * arcRadius - y * y)))
            : baseXOffset + absPos * maxRadius * horizontalMult;

        // Rest pose: where this row will sit once the wheel settles into
        // its nearest integer slot. The wheel-rim trim is computed from
        // this (not the per-frame pose) so a row's padding changes once
        // per slot hop instead of every frame — padding is a layout
        // property, and per-frame writes would reflow text mid-scroll.
        // At rest the two poses coincide, so the trim is exact where it
        // matters.
        const rel0   = Math.round(actualRelativePos);
        const scale0 = Math.round(Math.max(scaleFloor, 1.0 - Math.abs(rel0) * scaleFactor) * 100) / 100;
        const restY  = rel0 * (baseItemSize * scale0 + padding);
        const restX  = arcRadius > 0
            ? baseXOffset + (arcRadius - Math.sqrt(Math.max(0, arcRadius * arcRadius - restY * restY)))
            : baseXOffset + Math.abs(rel0) * maxRadius * horizontalMult;

        // Whole-pixel positions: text rendered at a half-pixel offset gets
        // smeared across two pixel rows by antialiasing. Motion masks the
        // 1px stepping while scrolling; at rest rows sit on the pixel grid.
        return {
            x: Math.round(x), y: Math.round(y), scale, opacity: 1,
            restX: Math.round(restX), restY: Math.round(restY),
        };
    }

    /**
     * Compute visible items with positions for an arc list.
     *
     * @param {number} currentIndex - Smooth-scrolling center index (fractional).
     * @param {Array}  items        - Full item array.
     * @param {Object} [opts]       - Same as getItemPosition opts, plus:
     * @param {number} [opts.middleIndex] - Number of items shown above/below center.
     * @returns {Array} Items with added { index, relativePosition, x, y, scale, opacity, isSelected }.
     */
    function getVisibleItems(currentIndex, items, opts = {}) {
        const c = getConstants();
        const middleIndex = opts.middleIndex ?? c.middleIndex;
        const centerIndex = Math.round(currentIndex);
        const result = [];

        for (let rel = -middleIndex; rel <= middleIndex; rel++) {
            const idx = centerIndex + rel;
            if (idx < 0 || idx >= items.length) continue;

            const actualRel = rel - (currentIndex - centerIndex);
            const pos = getItemPosition(actualRel, opts);

            result.push({
                ...items[idx],
                index: idx,
                relativePosition: actualRel,
                x: pos.x,
                y: pos.y,
                scale: pos.scale,
                opacity: pos.opacity,
                restX: pos.restX,
                restY: pos.restY,
                isSelected: Math.abs(actualRel) < 0.5,
            });
        }
        return result;
    }

    // Per-container row box (static left + width), measured from the first
    // laid-out row. Measured, not hardcoded: widths differ per view (380px
    // softarc items, 280px cd-style rows). A detached or zero-width row is
    // never cached, so a hidden first render self-corrects on the next
    // frame instead of locking in bogus geometry.
    const _rowBoxes = new WeakMap();
    function _rowBox(el) {
        const parent = el.parentElement;
        if (!parent) return null;
        let box = _rowBoxes.get(parent);
        if (!box && el.offsetWidth > 0) {
            box = { left: el.offsetLeft, width: el.offsetWidth };
            _rowBoxes.set(parent, box);
        }
        return box || null;
    }

    /**
     * Apply an item's geometry to a row element — THE shared render
     * contract for every arc list (softarc, CD, join, lights):
     *
     *  - translate-only row transform: scaling a row GPU-stretches its
     *    rasterised text (permanently fuzzy outer rows on the 1024×768
     *    panel). Selected-row emphasis comes from CSS font-size classes.
     *  - depth scale only on a designated child (artwork tile, badge),
     *    named by opts.scaleSelector; omit it for text-only rows.
     *  - right-trim against the physical wheel rim (padding-right) so no
     *    row runs under the wheel. Computed from the row's REST pose
     *    (nearest slot), so the padding changes once per slot hop, never
     *    per frame — no text reflow mid-scroll. opts.trim === false
     *    disables it.
     *
     * @param {Element} el   - The row element (already created).
     * @param {Object}  item - From getVisibleItems (x, y, scale).
     * @param {Object}  [opts]
     * @param {string}  [opts.scaleSelector] - Child to depth-scale.
     * @param {boolean} [opts.trim=true]     - Wheel rim trim on/off.
     */
    function applyRow(el, item, opts = {}) {
        const transform = `translate(${item.x}px, ${item.y}px)`;
        if (el.style.transform !== transform) el.style.transform = transform;

        if (opts.scaleSelector) {
            // Cached per element; re-queried if the row's children were
            // rebuilt (softarc re-creates them when an item's sig changes).
            let child = el.__arcScaleEl;
            if (!child || child.parentNode !== el) {
                child = el.__arcScaleEl = el.querySelector(opts.scaleSelector);
            }
            if (child) {
                const t = item.scale === 1 ? '' : `scale(${item.scale})`;
                if (child.style.transform !== t) child.style.transform = t;
            }
        }

        if (opts.trim === false) return;
        const rim = wheelRimX(item.restY ?? item.y);
        let pad = 0;
        if (isFinite(rim)) {
            const box = _rowBox(el);
            if (!box) return; // detached/unlaid-out — retried next frame
            const rowRight = box.left + box.width + (item.restX ?? item.x);
            pad = Math.max(0, Math.ceil(rowRight - (rim - _wheelCfg().gap)));
        }
        const v = pad ? `${pad}px` : '';
        if (el.style.paddingRight !== v) el.style.paddingRight = v;
    }

    return { getConstants, getItemPosition, getVisibleItems, applyRow, wheelRimX };
})();

// Export for both module and script contexts
if (typeof window !== 'undefined') window.ArcMath = ArcMath;
