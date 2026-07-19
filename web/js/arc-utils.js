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
            anglePerRow:          _sa.anglePerRow ?? 0,
        };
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

        // Polar model, like the physical BeoSound 5: rows sit on spokes of a
        // wheel whose hub is at (baseXOffset + arcRadius) right of the row
        // anchor, i.e. roughly the physical wheel's hub off the screen's
        // right edge. Each row is offset by a fixed *angle* around the hub
        // and reports `rotation` so the renderer can lay the row along its
        // spoke (transform-origin: left center) — that is what makes the
        // list visually follow the wheel instead of merely bowing left.
        // anglePerRow (degrees) sets the fan density; 0 → derive it so the
        // row pitch matches the old linear model (baseItemSize + padding).
        if (arcRadius > 0) {
            const anglePerRow = opts.anglePerRow ?? c.anglePerRow;
            const stepRad = anglePerRow > 0
                ? anglePerRow * Math.PI / 180
                : Math.asin(Math.min(0.5, (baseItemSize * 0.92 + padding) / arcRadius));
            const theta = actualRelativePos * stepRad;   // signed, + below centre
            const x = baseXOffset + arcRadius * (1 - Math.cos(theta));
            const y = arcRadius * Math.sin(theta);
            // CSS rotation (deg, clockwise-positive) pointing the row's text
            // run at the hub: a row above centre tilts clockwise, below tilts
            // counter-clockwise. Quantised like scale for stable strings.
            const rotation = Math.round(-theta * 180 / Math.PI * 100) / 100;
            // Whole-pixel positions: text at half-pixel offsets is smeared
            // across two pixel rows by antialiasing. Motion masks the 1px
            // stepping while scrolling; at rest rows sit on the pixel grid.
            return { x: Math.round(x), y: Math.round(y), scale, opacity: 1, rotation };
        }

        // Legacy linear fallback (arcRadius 0/unset): vertical pitch with a
        // gentle rightward drift, no rotation.
        const y = actualRelativePos * (baseItemSize * scale + padding);
        const x = baseXOffset + absPos * maxRadius * horizontalMult;
        return { x: Math.round(x), y: Math.round(y), scale, opacity: 1, rotation: 0 };
    }

    /**
     * Compute visible items with positions for an arc list.
     *
     * @param {number} currentIndex - Smooth-scrolling center index (fractional).
     * @param {Array}  items        - Full item array.
     * @param {Object} [opts]       - Same as getItemPosition opts, plus:
     * @param {number} [opts.middleIndex] - Number of items shown above/below center.
     * @returns {Array} Items with added { index, relativePosition, x, y, scale, opacity, rotation, isSelected }.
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
                rotation: pos.rotation,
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

    return { getConstants, getItemPosition, getVisibleItems, applyTransform };
})();

// Export for both module and script contexts
if (typeof window !== 'undefined') window.ArcMath = ArcMath;
