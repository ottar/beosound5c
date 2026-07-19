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
            wheelEdgeX:           _sa.wheelEdgeX ?? 0,
            wheelGap:             _sa.wheelGap ?? 12,
        };
    }

    /**
     * X of the physical wheel's rim at vertical offset `y` from the list
     * centre (which coincides with the wheel hub height). Rows right-trim
     * against this so text never runs under the wheel. Returns Infinity
     * when the rim doesn't reach this row (or the trim is disabled).
     */
    function wheelRimX(y) {
        const parentC = (window.parent?.Constants || window.Constants) || {};
        const edgeX = parentC.softarc?.wheelEdgeX ?? 0;
        if (!edgeX) return Infinity;
        const hubX = parentC.arc?.centerX ?? 1147;
        const rimR = hubX - edgeX;
        if (Math.abs(y) >= rimR) return Infinity;
        return hubX - Math.sqrt(rimR * rimR - y * y);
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

        // Whole-pixel positions: text rendered at a half-pixel offset gets
        // smeared across two pixel rows by antialiasing. Motion masks the
        // 1px stepping while scrolling; at rest rows sit on the pixel grid.
        return { x: Math.round(x), y: Math.round(y), scale, opacity: 1 };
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
                isSelected: Math.abs(actualRel) < 0.5,
            });
        }
        return result;
    }

    /**
     * Apply arc transform to a DOM element.
     */
    function applyTransform(element, item) {
        element.style.transform = `translate(${item.x}px, ${item.y}px) scale(${item.scale})`;
        if (item.opacity !== undefined && item.opacity < 1) {
            element.style.opacity = item.opacity;
        }
    }

    return { getConstants, getItemPosition, getVisibleItems, applyTransform, wheelRimX };
})();

// Export for both module and script contexts
if (typeof window !== 'undefined') window.ArcMath = ArcMath;
