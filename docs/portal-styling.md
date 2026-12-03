# Portal styling: how it is built

This page is for contributors who change the portal's styling. It explains how
the styling in `portal/` is wired and how to make the common changes. What the
portal should look like, and why, is in `DESIGN.md` at the repository root; the
worked reference with rendered examples is the portal's own `/design/` page (see
[The design reference page](#the-design-reference-page)).

## Foundations

Where the styling lives, and the tokens, themes, accent, branding and fonts
that every page shares.

### 📋 Where things live

| File | What it holds |
| --- | --- |
| `portal/src/styles/global.css` | The Tailwind v4 entrypoint and the only place token values are defined: colours, shadows, fonts, type scale and radii in `@theme`; spacing, control heights and motion in `:root`; dark overrides in `.dark`. It also imports Basecoat per component and holds the token bridge. |
| `portal/src/styles/components.css` | The `af-` classes for what Basecoat does not ship, and the `af-` extensions on Basecoat classes, in `@layer components`. They use only tokens. |
| `portal/src/components/ui/` | Shared Vue components built on Basecoat and those classes (`StatusMark`, `PageMessage`, `CopyField`, `ConfirmDialog`, `AsyncState`, `BarChart`, ...). |
| `portal/src/components/Fonts.astro` | The `@font-face` rules. |
| `portal/src/lib/theme.ts`, `themeInitScript.js` | Theme resolution, persistence and the pre-paint bootstrap. |
| `portal/src/lib/accent.ts` | The optional facility accent. |

### 📖 Tokens

Tailwind 4 is CSS-first; there is no `tailwind.config`. A token declared in the
`@theme` block becomes both a utility class (`--color-af-border` gives
`border-af-border`, `text-af-text`, ...) and a CSS custom property, so scoped
`<style>` blocks in `.vue` and `.astro` files use `var(--color-af-border)`.

Spacing (`--space-*`), control heights (`--control-s/m/l`, 32, 36 and 40px: the
heights of Basecoat's `data-size="sm"`, default and `"lg"` buttons) and motion
(`--time-*`, `--ease`) are plain `:root` custom properties rather than `@theme`
entries: they are consumed through `var()`, not as utilities.

Literal colours are allowed only in `global.css`. Elsewhere use the token,
`rgb(from var(--color-af-*) r g b / a)`, or
`color-mix(in srgb, var(--color-af-*) N%, var(--color-af-bg))`. The design
contract test enforces this (see
[The design contract test](#the-design-contract-test)).

### 🔧 Add a token

1. Add the light value to the `@theme` block in `global.css` (or to `:root` for
   a spacing, control or motion token).
2. If it is a colour or shadow that differs in dark, add the dark value to the
   `.dark` block in the same change. A token that is the same in both themes
   (the banner fills) is not repeated there.
3. If it is a text, status or banner colour, add it to the lists in
   `portal/src/lib/__tests__/globalCssContrast.test.ts` so its contrast is
   checked.
4. If it is a shadow or a font family, add it to the matching rule in
   `portal/src/lib/__tests__/designContract.test.ts`: the `box-shadow` rule
   accepts only `var(--shadow-af-1)` and `var(--shadow-af-2)` by name, and the
   `font-family` rule only `var(--font-sans)` and `var(--font-mono)`. A type
   size must be named `--text-<n>` and a radius `--radius-<name>`; a `var()`
   that names any other token is rejected for that property. The `alias-token`
   rule rejects the alias names in every form, so a colour token must not be
   named `--color-af-` followed by one of them (see
   [The design contract test](#the-design-contract-test)).
5. Record the token in `DESIGN.md`.

### 📖 Light and dark themes

The `@theme` block holds the light values as the unconditional default. A
`.dark { ... }` block holds the dark overrides for the same custom properties.
It is **unlayered**: `@theme` compiles into a `@layer`, and an unlayered rule
beats any layered rule regardless of specificity or source order. Because every
`var(--color-af-*)` reference re-resolves against the cascade, adding or
removing `.dark` on `<html>` is the only thing that changes.

`.dark` must be on `<html>` and nowhere else. Basecoat's stylesheet declares
`@custom-variant dark (&:is(html.dark *))`, so the AF tokens and any `dark:`
utility key off the same class in the same place.

Two pieces of code toggle that class:

- `portal/src/lib/theme.ts` owns the logic and is unit-tested. It resolves the
  mode (`auto`, `dark`, `light`) against `prefers-color-scheme`, toggles
  `.dark`, sets `color-scheme` on the root so native controls follow, and
  dispatches an `af-themechange` event on the root. In `auto` it follows a live
  change of the system preference.
- `portal/src/lib/themeInitScript.js` is the bootstrap that prevents a flash of
  the wrong theme. It runs inline in `<head>` before any stylesheet, in both
  `Base.astro` and `PublicBase.astro`. It has to run synchronously, and an ES
  module script is deferred, so it cannot import `theme.ts`; it duplicates the
  small resolve-and-apply slice by hand. Any change to `resolveTheme()` or
  `applyResolvedTheme()` must be mirrored there.

The choice is stored in `localStorage` under `themeMode`. `auto` is stored as
the **absence** of the key, not as a literal value. `localStorage` rather than
the `sessionStorage` used for tokens in `auth.ts`: a theme preference is not a
secret, and `sessionStorage` would lose it in every new tab.

Basecoat's chart script also watches the `class` attribute on `<html>`, so a
chart redraws with the new colours on its own.

The control is `portal/src/components/ThemeToggle.astro`, a three-option
`role="radiogroup"` (Auto, Dark, Light) with its own script. It is rendered at
the top of the sidebar in `Base.astro`, under the brand (under 860px that
is the top of the navigation drawer), and in the top bar of `PublicBase.astro`.

#### The particle-track canvas

A canvas cannot resolve CSS custom properties in `fillStyle` or `strokeStyle`.
`portal/src/lib/particleTracks.ts` therefore reads the resolved
`--af-canvas-*` values from `global.css` ("R G B" channel triplets, plus an
alpha floor and span per theme) and composes `rgb(<triplet> / alpha)` strings
at draw time. A `MutationObserver` on the root's `class` attribute re-reads
them when the theme changes. Under `prefers-reduced-motion` it draws one static
frame.

#### The gateway diagram

`portal/src/lib/gatewayPulse.ts` drives the landing page diagram with a GSAP
timeline. Box highlights are a CSS class (`is-pulse-active`) with a CSS
transition rather than a JavaScript tween. The loop is skipped under
`prefers-reduced-motion` and plays only while on screen (GSAP ScrollTrigger).

### 📖 The facility accent

The default accent is ink, defined in `global.css` as `--color-af-accent` and
`--color-af-on-accent` for each theme. A deployment opts in to its own colour
through the Helm values:

```yaml
portal:
  branding:
    accentColor: "#800000"   # "#rrggbb" (this value is the reference deployment's); empty keeps the ink default
    accentColorDark: ""      # optional; empty derives it from accentColor
```

The chart writes both values into the `branding` block of `/config.json` (see
[Portal branding](#portal-branding)). At runtime `Footer.astro`, which every
layout renders, loads that block and calls `watchAccent()` from
`portal/src/lib/accent.ts`, which:

- ignores a value that is not a `#rrggbb` hex, with a `console.warn`, and
  keeps the ink default. The chart schema does not check the format of
  `accentColor` or `accentColorDark`, so a malformed value passes `helm lint`
  and shows only as that browser console warning;
- in light, uses `accentColor` as given;
- in dark, uses `accentColorDark` if set, otherwise mixes `accentColor` toward
  white in 10% steps (at most 20) until it reaches 3:1 against the dark page
  background (`#0f0f10`);
- picks on-accent text: white if white reaches 4.5:1 against the accent,
  otherwise `#0a0a0a`;
- writes `--color-af-accent` and `--color-af-on-accent` as inline properties on
  `<html>`, and re-applies them on every `af-themechange` event.

With nothing configured no inline property is written and the stylesheet
defaults apply. The light-theme colour is not adjusted: the accent is only ever
a fill or the nav marker, never text, so its contrast against the page is not
load-bearing for reading.

The `/design/` page has an accent switcher that reuses this derivation, which
lets you try a colour before configuring it.

### 📖 Portal branding

The per-deployment branding values under `portal.branding` in the Helm values,
including `accentColor`, `accentColorDark` and `facilityUrl`, reach the browser
through the `branding` block of `/config.json`, which the chart writes
(`charts/af-mcp-platform/templates/configmap-portal-config.yaml`). The same
portal build serves every deployment, so these values are read at runtime, not
compiled in. `Footer.astro`, which every layout renders, loads the block and
passes it to `applyBranding()` (`portal/src/lib/branding.ts`) and to
`watchAccent()` (see [The facility accent](#the-facility-accent)); `Base.astro`
also calls `applyBranding()`, for the brand elements and logo links of the
signed-in layout. The full set of `portal.branding` keys is in
[Chart Values Reference](values-reference.md#portal).

`portal.branding.facilityUrl` (an `http://` or `https://` URL, empty by default)
turns the facility name in the footer into a link to the facility's website. An
empty value leaves it plain text, and the chart schema and the portal both
refuse any other scheme (`javascript:`, `data:`).

### 📖 Fonts

IBM Plex Sans (400, 500, 600) and IBM Plex Mono (400, 500) are self-hosted as
`woff2` files in `portal/public/fonts/`, declared in `Fonts.astro` with
`font-display: swap`. Self-hosting is required by the Content Security Policy
(`default-src 'self'`, `font-src 'self'`), which does not allow a font CDN.
`--font-sans` and `--font-mono` in `global.css` name those families with system
fallbacks.

## Components

How Basecoat and the portal's own components are styled, and how to add one.

### 📖 Basecoat

The portal follows one rule: **Basecoat-class-first**. If
[Basecoat](https://basecoatui.com) ships the component, use its class and
attributes (`btn`, `badge`, `alert`, `table`, `dialog`, ...), re-theme it through
the token bridge, and extend it with a separate `af-` class. Never redefine a
Basecoat class. The reason for Basecoat is that its components are plain CSS
classes that work the same in `.astro` pages and `.vue` components. What the
portal looks like is `DESIGN.md`; this section is how it is wired.

`global.css` does not import `basecoat-css` as a whole, which would bring in
every component the package ships. It imports the package's `base/base.css`,
then one line per component the portal uses, then `styles/vega`, which gives the
structure its look:

```css
@import 'basecoat-css/base/base.css';
@import 'basecoat-css/components/alert';
@import 'basecoat-css/components/chart';
/* ... */
@import 'basecoat-css/styles/vega';
```

#### The token bridge

Basecoat is written against shadcn's variable set (`--background`, `--primary`,
`--border`, `--ring`, `--chart-1` ...). A `:root:root { ... }` block in
`global.css` sets each from an AF token, so Basecoat supplies structure and the
portal's tokens supply identity. The bridge is one-directional: AF tokens are
the source of truth, and every bridged value is a `var()` reference that follows
the theme without being repeated under `.dark`. Basecoat's own `:root` and
`.dark` blocks are unlayered like the bridge, so `@layer` cannot decide between
them; `:root:root` (two pseudo-classes) outranks Basecoat's single-class
`.dark { --primary: ... }` by specificity whatever the import order.

Two names do not mean what they suggest. shadcn's `--accent` is a hover surface,
not the AF accent; the AF accent reaches Basecoat only as `--primary` (primary
button, checked controls, links). `--radius` is 10px so that Basecoat's
`rounded-md` (`--radius` minus 2px) is 8px for controls and `rounded-lg` is
10px for alerts and fields.

#### Tailwind theme values Basecoat resolves through

Basecoat's styles are written with Tailwind utilities (`text-lg`, `shadow-xs`,
`backdrop-blur-xs`, `tracking-tight`), so the `@theme` block overrides what they
resolve to, keeping them inside the contract: `--text-lg` is 20px, `--shadow-xs`
and `--shadow-sm` are none, `--shadow-xl` (the chart tooltip) is
`--shadow-af-1`, `--blur-xs` is 0 and `--tracking-tight` is normal. `text-xs`,
`text-sm` and `text-base` already resolve to 12, 14 and 16px.

#### Focus

Basecoat's controls set `outline-none` and draw their own focus indication from
`--ring` (a border plus a 3px halo). The portal's own interactive elements
(links, nav items, summaries) get a 2px outline in `--ring`, offset 2px, from
one `:focus-visible` rule in `@layer base` in `global.css`. No element shows
both.

#### Extending Basecoat

A selector in `components.css` may name a Basecoat class only together with an
`af-` class (`.btn.af-danger`, `.alert.af-banner.warn`, `.af-box .table`). Where
the extension must beat a Basecoat rule that has `dark:` variants, the selector
is prefixed with `:root` for the extra specificity.

#### Where the portal does not use Basecoat

- **Tooltips.** `PopoverTooltip.vue` is built on the native Popover API (see
  [Tooltips](#tooltips)), because Basecoat's `data-tooltip` is clipped by
  scrolling ancestors.
- **The shell sidebar.** `Base.astro` builds it (`af-sidebar`, `af-nav`): a
  fixed, grouped list with count badges and a drawer under 860px.
- **Pieces with no Basecoat equivalent.** The status mark, key-value list,
  stats, copy field, page header and section, nav and the table extensions are
  `af-` classes in `components.css`.

### 🔧 Add a Basecoat component

1. Add its `@import 'basecoat-css/components/<name>';` line to the list in
   `global.css`, before the `styles/vega` import.
2. If its class is not already in `BASECOAT_CLASSES` in
   `portal/src/lib/__tests__/designContract.test.ts`, add it, so the test keeps
   `components.css` from redefining it.
3. If the component has behaviour (chart, popover, select, ...), the package
   also ships a script for it. Import that script only in the component that
   needs it, as `BarChart.vue` does for the chart (see
   [Add a chart](#add-a-chart)).

### 📖 Tooltips

`portal/src/components/PopoverTooltip.vue` is built on the native Popover API
(`popover="hint"`, shown and hidden from script). A shown popover is promoted
to the browser's top layer, so it is not clipped by an ancestor with
`overflow: hidden` or `auto` and does not add to that ancestor's scrollable
overflow. `InfoTip.vue` wraps it for the icon-only "more information" button.

- **Positioning.** The bubble is `position: fixed`, placed from
  `getBoundingClientRect()` when shown (`portal/src/lib/tooltipPosition.ts`).
  It clamps to the viewport and flips to the opposite side when the requested
  side has no room. CSS anchor positioning is not used.
- **Accessibility.** A closed popover computes to `display: none`, so
  `aria-describedby` cannot point at it. Each tooltip's text also lives in a
  separate, always-present `sr-only` span with `role="tooltip"`, and the
  trigger points at that.
- **Show and hide.** The Popover API has no declarative hover trigger, so the
  component tracks hover and focus separately and shows while either holds. It
  releases focus on click so a mouse click does not leave the bubble open.

`sr-only` is Tailwind's own utility; the portal does not define its own.

### 📖 Dialogs

Dialogs are native `<dialog class="dialog af-modal">` elements opened with
`showModal()`, which supplies the focus trap, the inert page behind and Escape
to close. Tailwind's Preflight resets `margin: 0` on every element, which also
removes the `margin: auto` that centres a modal dialog. `global.css` restores it
once with an unlayered `dialog:modal { margin: auto; }` rule instead of patching
each dialog. `af-modal` swaps Basecoat's backdrop for the `--color-af-scrim`
token and gives the panel `--shadow-af-2`.

Every `af-` class that sets `display` would override the `hidden` attribute, so
one rule at the end of `components.css` re-applies `display: none` to those
classes when they carry `hidden`.

### 🔧 Add an icon

Icons are Lucide, imported from `@lucide/vue` in `.vue` files and
`@lucide/astro` in `.astro` files; both packages are declared in
`portal/package.json`.

```vue
<script setup lang="ts">
import { Copy } from '@lucide/vue';
</script>

<template>
  <Copy class="af-icon" :size="16" aria-hidden="true" />
</template>
```

The `af-icon` class fixes the size and stroke and lets the icon inherit the
text colour. Give an icon-only button an accessible name. Do not paste SVG
markup or type a glyph character: the contract test rejects glyphs such as
check marks and arrows.

### 🔧 Add a chart

`portal/src/components/ui/BarChart.vue` draws a bar chart on Basecoat's `chart`
component, which wraps Chart.js. Basecoat's chart script attaches `chart()` to
`window.basecoat` and takes the Chart.js `Chart` class in its config; it
registers nothing itself.

1. Use `BarChart` (props `labels`, `series`, `ariaLabel`, optional
   `formatValue`), or copy its structure for another type. Both libraries are
   imported dynamically inside the component, so pages without a chart do not
   load them, and Chart.js is registered piece by piece (named imports, not
   `chart.js/auto`) so the bundler can drop the chart types that are unused.
2. Pass colours as CSS variables (`var(--chart-1)`, `var(--border)`,
   `var(--muted-foreground)`). Basecoat resolves them to computed colours when
   it draws, and again from the config it kept when `<html>`'s class changes.
   The font family is read from `--font-sans`, because Chart.js takes a name.
   A chart colour is a neutral step, never a status colour.
3. Keep the chart accessible: `role="img"` with an `aria-label` on the `.chart`
   element, and the values as text in a visually hidden table beside it.
4. Respect `prefers-reduced-motion` (`animation: false`).

The chart's runtime code uses only the CSSOM (`element.style.x = ...`), so it
fits the CSP (see
[Content Security Policy and inline code](#content-security-policy-and-inline-code)).

## Constraints and checks

What the Content Security Policy allows, what the style tests assert, and the
design reference page.

### 📖 Content Security Policy and inline code

The portal ships a strict Content Security Policy (CSP) with hashes rather than
`'unsafe-inline'`.

- Astro's built-in CSP (`security.csp` in `portal/astro.config.mjs`) hashes the
  scripts and styles it bundles.
- Two blocks are `is:inline`, which opts them out of Astro's pipeline, so
  `astro.config.mjs` hashes them itself: the auth-splash `<style is:inline>` in
  `Base.astro` (it must be present before the bundled stylesheet loads) and the
  theme bootstrap script (hashed straight from the `THEME_INIT_SCRIPT`
  constant).
- `portal/scripts/sync-csp-hashes.mjs` runs after `astro build`. It re-hashes
  every inline script and style left in `dist/**/*.html`, fails the build if
  one is not covered by a declared hash, and writes the hash union into the
  nginx CSP header (`nginx.conf.generated`).

Chart.js and Basecoat's chart script set styles through the CSSOM only (no
`<style>` element, no `setAttribute('style', ...)`, no `eval` or
`new Function`), which the CSP allows.

Consequences for styling: put styles in a component `<style>` block or in the
shared stylesheets, not in a new `is:inline` block, unless you also add its
hash. The runtime accent is applied with `style.setProperty` from script, not
as inline markup.

### 📋 Contrast checks

`portal/src/lib/__tests__/globalCssContrast.test.ts` parses the `@theme` and
`.dark` blocks straight out of `global.css` (dark falls back to light for any
token it does not override) and asserts, in both themes:

| Pair | Minimum |
| --- | --- |
| `af-text`, `af-text-secondary`, `af-bad-text` on `af-bg` and on `af-bg-subtle` | 4.5:1 |
| `af-on-accent` on `af-accent` | 4.5:1 |
| `af-on-banner-*` on its `af-banner-*` fill | 4.5:1 |
| `af-ok`, `af-warn`, `af-bad`, `af-info` on `af-bg` | 3:1 |

It checks the stylesheet defaults. A facility accent is not covered by it; the
derivation in `accent.ts` (tested in `accent.test.ts`) keeps on-accent text at
4.5:1.

### 📋 The design contract test

`portal/src/lib/__tests__/designContract.test.ts` scans every `.vue`, `.astro`
and `.css` file under `portal/src` (comments stripped) and fails with the file,
line and fix for each of these:

| Rule | Rejects |
| --- | --- |
| `hex-colour`, `colour-function` | A literal colour outside `global.css`. |
| `alias-token` | The alias token names `void`, `surface`, `muted`, `dim`, `label`, `teal`, `amber`, `red`, `green` and `panel-shadow`, in place of the semantic tokens. |
| `font-size` | Anything other than `var(--text-<n>)`, `inherit` or `0`, including a `var()` that names another token (`var(--space-2)`) and `text-[11px]`-style utilities. |
| `font-family` | Anything other than `var(--font-sans)`, `var(--font-mono)` or `inherit`. |
| `uppercase`, `letter-spacing` | `text-transform: uppercase`, the `uppercase` utility, a `letter-spacing` other than `0`, `0px`, `normal`, `inherit`, `initial` or `unset`, `tracking-*`. |
| `backdrop-filter` | Any background blur. |
| `box-shadow` | Anything other than `var(--shadow-af-1)`, `var(--shadow-af-2)`, `none` or an inset ring in a token colour. |
| `border-radius` | Any value other than `var(--radius-<name>)`, `0`, `50%` or `inherit`, alone or as the parts of a shorthand, including a `var()` that names another token (`components.css` may also use `1px` and `2px` for the status-mark shapes). |
| `icon-glyph`, `arrow-glyph` | Text glyphs used as icons. |
| `retired-class:*` | A hand-rolled class that a Basecoat class replaces (`af-btn`, `af-input`, `af-tbl`, `af-tag`, `af-dialog`, `af-empty`, `af-seg`, ...), used or defined. |
| `basecoat-redefined` | A CSS selector that names a Basecoat class without an `af-` class beside it. |

A genuine exception goes in the test's `ALLOWLIST` with a reason. A second test
fails if an allowlist entry is no longer needed.

### 📖 The design reference page

`/design/` (`portal/src/pages/design.astro`) is the worked reference for
`DESIGN.md`: one section per term and component, each with a definition,
tokens, rendered examples and do and don't pairs. It is public
(`PublicBase.astro`), holds only fictional example data, and has a quiet
"Design" link in the footer.

**The examples are the real thing.** Buttons, fields, tables, badges, alerts and
empty states are Basecoat classes with the `af-` extensions the pages use;
status marks, banners, hints, copy fields, segmented controls, disclosures,
tooltips, the dialog, the async-state ladder and the bar chart are the shared
Vue components, and the page pattern is composed from the real page classes. An
example therefore cannot differ from what ships. Where the contract bans
something, a "don't" says so in words or draws it in
`components/design/DontExamples.astro`, the one file whose deliberate violations
are allowlisted in `designContract.test.ts` (each line carries a
`wrong:<rule>` marker, so a stray violation there still fails).

**Layout.** The page is `components/design/`: presentational pieces
(`DesignSection`, `Stage`, `DoDont`, `SpecTable`, `SectionNav`), one file per
section group under `sections/`, and the sections listed once in
`sectionList.ts`, from which the in-page navigation is generated;
`portal/src/components/__tests__/designSections.test.ts` fails if the list and
the rendered sections differ. Tailwind does not scan this directory
(`@source not` in `global.css`), so its prose cannot add utilities to the
stylesheet every page loads.

**Live token tables.** `TokenTable.vue` renders token names and uses on the
server and fills the "Value now" column and the specimens on the client from the
computed style of the page's accent scope, again on every `af-themechange`, on
a change of the page-local accent and when the configured accent lands on
`<html>` (`lib/designTokens.ts`). Values are shown as the stylesheet reports
them, so a minified `#fff` stands for `#ffffff`.

**The accent switcher.** `AccentSwitcher.vue` lets a reader try a facility
colour on this page only (`lib/designAccent.ts`). The choice is written on the
page's `#design-scope` element, never on `<html>`, so it beats the configured
accent that the footer's `watchAccent` writes there, "Default" removes it and
the configured accent shows again, and nothing is stored. It uses
`resolveAccent` from `accent.ts` (on-accent by contrast, lightening in dark) and
re-derives on a theme change. The scope redeclares Basecoat's `--primary` and
Tailwind's `--color-primary` (see `design.css`), because a custom property
defined from another is resolved where it is declared and would otherwise stay
on the `<html>` accent. Under the design preview, the `?accent=` URL parameter
sets the configured accent, and this switcher overrides it on this page.

### 🔧 Run the checks and the preview

```bash
pixi run -e portal portal-test     # vitest, including the contrast and design contract tests
pixi run -e portal portal-check    # format + lint + astro check + tests
pixi run -e portal design-preview  # build, then serve every page with example data
```

The preview's options, its URL parameters and the screenshot script are in
[Preview every page with example data](local-development.md#preview-every-page-with-example-data).
