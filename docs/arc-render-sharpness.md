# Arc list rendering — text sharpness

Why arc-list text used to look blurry, and what was changed (merge
`arc-render-sharpness`, commit `d971021`) to make it sharp. Display is a
fixed low-DPI 1024×768 panel, which makes every rasterisation mistake
visible.

## The problem

Text in the softarc lists looked soft/fuzzy even when the list was at
rest, and smeared during slow scrolling. Chromium was fully
GPU-accelerated (verified via CDP `SystemInfo.getInfo`), so this was not
a compositing fallback — it was how the rows were being rasterised.

Three compounding causes:

1. **Continuous `transform: scale()` on text.** Every row was scaled by
   a fractional factor (1.0 at the centre, floor 0.58 at the edges).
   The GPU rasterises the glyphs once at layer creation and then
   *resamples that bitmap* for other scales — fractional scaling of a
   text raster is inherently blurry.
2. **Fractional pixel positions.** The circle math produced positions
   like `x = 763.42px`, so glyphs straddled physical pixels and were
   smeared by the compositor's bilinear filtering.
3. **`will-change: transform, opacity, filter` on every row.** Hinting
   `opacity`/`filter` forced each row onto its own composited layer
   whose cached raster Chromium reused across scale changes, and layer
   promotion disables subpixel antialiasing for the text on it.

## The fixes

All in `web/js/arc-utils.js`, `web/softarc/script-v2.js`,
`web/softarc/styles.css` and the arc views in `web/sources/`:

1. **Rows only translate.** The row transform is
   `translate(x, y)` — never `scale()`. Text is therefore rasterised
   exactly once, at its CSS size, and stays sharp at rest and in motion.
2. **Only the artwork scales.** The size falloff toward the list edges
   is applied by `_applyImageScale(el, scale)` to `.item-image-wrap`
   alone. Images survive bitmap scaling fine; text does not.
   Text-size differentiation (selected vs unselected) is done with CSS
   font sizes instead — see `docs/ui-theming.md`.
3. **Integer positions.** `ArcMath.getItemPosition()` returns
   `Math.round()`-ed x/y (scale quantised to 2 decimals), so rows land
   on whole physical pixels.
4. **Minimal layer hinting.** `.arc-item` declares
   `will-change: transform` only. `opacity`/`filter` hints were removed
   (`web/softarc/styles.css`, the comment there explains why).
5. **rAF loop parks when idle.** `startAnimation()` guards against
   double-start and stops the loop once
   `currentIndex === targetIndex` with no position change; input paths
   (wheel events, `handleNavFromParent`, the snap timer) wake it via
   `_ensureAnimation()`. This is a CPU/power fix rather than a
   sharpness fix, but it belongs to the same rewrite.

## Behavioural consequence to be aware of

Before this change the CSS font sizes were "pre-scale" values that the
row transform then multiplied, so the on-screen size ≠ CSS size. Now the
CSS font sizes (`--fs-arc-*` tokens in `web/theme.css`) are the literal
on-screen sizes. If the visual hierarchy between the selected and
unselected rows looks off, tune the tokens — do not reintroduce row
scaling.

## Shared render layer

All four arc lists (softarc, CD, join, lights) now go through
`ArcMath.applyRow(el, item, opts)` in `web/js/arc-utils.js` — the single
place that enforces the contract above: translate-only row transform,
depth scale only on the child named by `opts.scaleSelector` (softarc:
`.item-image-wrap`, CD: `.cd-arc-item-badge`, join/lights: none — their
emphasis is font-size only), and the right-trim against the physical
wheel rim (`Constants.wheel`). The trim writes `padding-right` — a
layout property — so it is computed from the row's *rest pose* (its
nearest integer slot, `restX`/`restY` from `getItemPosition`): the
padding changes once per slot hop, never per frame, so scrolling never
reflows text. New arc views should call `applyRow`, never write
`scale()` on a row.

## Deferred (recommended, not implemented)

- Drive drill-down/breadcrumb animations with the Web Animations API
  instead of per-frame JS style writes.
