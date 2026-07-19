# UI theming — colors and type scale

All colors and font sizes used by the kiosk UI live as CSS custom
properties in **`web/theme.css`**. No stylesheet contains raw color or
font-size literals anymore (one exception: the dead Spotify-specific
rules in `web/styles.css`). Changing the look of the UI — or building a
whole alternative theme — means editing tokens in one file.

## How theme.css is loaded

Each stylesheet pulls the tokens in itself via `@import` as its first
rule:

- `web/styles.css` → `@import url('theme.css');`
- `web/softarc/styles.css`, `web/softarc/splash.css` →
  `@import url('../theme.css');`

`@import` is used instead of a `<link>` in the HTML because the softarc
views run in iframes — separate documents that each need the tokens in
their own cascade.

### SVG gradients (menu arc, volume arc, laser pointer)

The gradients in `web/index.html` are also themed, but with a caveat:
SVG *presentation attributes* (`stop-color="…"`) do **not** resolve
`var()`. The stops therefore use inline style attributes, which do:

```html
<stop offset="5%" style="stop-color: rgba(var(--menu-arc-start-rgb), 1)"/>
```

Tokens: `--menu-arc-start-rgb` / `--menu-arc-end-rgb` (main menu arc),
`--volume-arc-rgb`, `--laser-beam-rgb`, `--laser-dot-rgb`. Several
default to `var(--accent-rgb)` so the stock theme stays coherent when
the accent changes.

## Naming conventions

Tokens are named for their **function, never their appearance**
(`--text-muted`, `--lamp-on-rgb` — not `--grey-500`, `--teal`). Many
tokens share a value today; that is deliberate. They are distinct
*roles* that a theme may separate — e.g. `--hairline-rgb`,
`--glow-rgb` and `--fill-rgb` are all white in the stock theme but are
used for borders, box-shadow halos and solid fills respectively.

Two forms:

- `--x` — a complete color, usable directly: `color: var(--text-dim);`
- `--x-rgb` — a bare `R, G, B` triplet for alpha composition at the use
  site: `background: rgba(var(--fill-rgb), 0.25);`

**Alphas stay in the consuming stylesheet**, not in the theme: they
encode per-element emphasis (how faint *this* divider is), not palette.
A theme changes hues; the component keeps its own transparency
hierarchy.

### Color groups (see theme.css for the full annotated list)

| Group | Examples |
|---|---|
| Page & scrims | `--page-bg`, `--scrim-rgb`, `--shadow-rgb` |
| Text, bright → faint | `--text-primary` … `--text-hint` (7 tiers) |
| Structure on dark | `--hairline-rgb`, `--glow-rgb`, `--fill-rgb`, `--overlay-divider` |
| Accent & interaction | `--accent-rgb`, `--go-flash-rgb`, `--focus-ring` |
| Status | `--live-badge`, `--lamp-on-rgb`, `--brand-spotify-rgb` |
| Surfaces, sunken → raised | `--surface-dim`, `--surface`, `--surface-bright`, … |
| Component-specific | `--stack-card*`, `--disc-spindle`, `--qr-card-bg`, … |

## Type scale (`--fs-*`)

Font sizes follow the same philosophy: one token per *role*, grouped by
component (arc list, CD list, overlays, screensaver, now-playing,
camera, splash …). `px` values are legacy fixed sizes; `rem` values
scale with the root font size.

### Why the arc list has three item sizes

A softarc row's name element is always in one of three states, each
with its own rule in `web/softarc/styles.css`:

- `--fs-arc-item` — the base `.item-name` size. Acts as the fallback
  when the name has neither state class; in practice that means
  **breadcrumb rows**: on drill-down the parent row loses `selected`
  and becomes `.breadcrumb`, whose CSS overrides only color/alignment.
- `--fs-arc-item-selected` — the centred (selected) row; rendered bold.
- `--fs-arc-item-unselected` — every other visible row.

The render loop always assigns `selected` or `unselected`
(`web/softarc/script-v2.js`), so the base size is essentially the
breadcrumb size. A fourth token, `--fs-arc-section-header`, overrides
all three states for the uppercase Discover section-divider rows.

Since the sharpness rewrite (see `docs/arc-render-sharpness.md`), rows
are no longer transform-scaled, so these tokens are the **literal
on-screen sizes** — the selected/unselected visual hierarchy is tuned
entirely here.

## Making changes

- **Tweak the stock look**: edit values in `web/theme.css`, then
  `sudo systemctl restart beo-ui`. Nothing else needs touching.
- **Add a new color/size**: add a token with a functional name +
  one-line comment in the matching group, reference it with `var()`.
  Never put a literal back into a component stylesheet.
- **New theme**: the intended mechanism is overriding `:root` tokens
  (e.g. a second file loaded after theme.css, or a
  `:root[data-theme=…]` block). Keep alphas out of it.

## Branch note

The upstream-PR branch `theming` (on the `fork` remote) carries the
color tokenization adapted to upstream `main` (no `--lamp-on-rgb`,
since ha-lights is local-only). The font-size (`--fs-*`) commit exists
only on local `main` and must be ported when a PR becomes relevant.
