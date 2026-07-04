# Anti-bot bypass playbook

Field notes on getting past bot walls with this MCP, ordered from the walls the
HTTP engine handles alone up to the hard ones that need the render tier's
persistent-profile mode. Everything here was verified live against real sites.

> **Scope / ethics.** This is for legitimate automation on sites you're allowed
> to use — personal research, your own accounts, permitted scraping. Respect
> `robots.txt`, Terms of Service, and rate limits. The built-in per-host throttle,
> request jitter, and 1–2 request cap exist to keep you polite; don't defeat them
> to hammer a site.

---

## The wall tiers (what beats what)

| Wall type | Example sites | What it does | Beaten by |
| --- | --- | --- | --- |
| **None / server-rendered** | most APIs, niche sites (my105) | serves HTML directly | `browse` (HTTP engine) |
| **JS-rendered content** | SPAs, AliExpress product grid | content painted by JS after load | `render` (headless browser) |
| **JS challenge (passable)** | AliExpress `_tmd_/punish`, some Cloudflare | serves a JS puzzle the browser can solve | `render` — a real browser runs the JS |
| **Soft login wall** | Facebook Marketplace | page loads (200) under a login overlay | `render(press=["Escape"])` |
| **Hard bot manager** | Carsales/Gumtree (**PerimeterX**), DataDome, Kasada | `403` before any HTML, fingerprints for automation | persistent profile + organic nav (below), or a Tier-3 unblocker |

The HTTP engine flags a detected wall as `challenge-detected: <vendor>` instead of
returning the stub as content (see `_detect_challenge`).

---

## Why plain headless loses to hard walls

A fresh, automated, headless browser is a **measurably sparser environment** than
a real one. Bot managers score the whole picture, not one flag:

| Signal | Real Chrome | Naive headless | This tool |
| --- | --- | --- | --- |
| `navigator.webdriver` | `false` | `true` | patched → `false` |
| User-Agent | Chrome | `HeadlessChrome/…` | **stripped** to `Chrome` |
| WebGL renderer | real GPU (ANGLE) | **SwiftShader** (software) | real GPU w/ `channel=chrome` + `--use-angle=d3d11` |
| `window.outerWidth/Height` | non-zero | `0` | closed by new-headless (chrome channel) |
| CDP `Runtime.enable` leak | n/a | detectable | avoided (patchright) |
| Human input entropy | months of it | none | partial (`press`/`scrolls` + warm nav) |
| Banked anti-bot cookie | **yes** | **no** | **yes, via persistent profile** |

The last two rows are what PerimeterX weights hardest — which is why fingerprint
fixes alone still `403`, and why the persistent profile is the decisive lever.

---

## The PerimeterX recipe (verified on Carsales)

Cold, bundled-Chromium, old-headless, no profile → `403`. This combination →
`200` on the deep inventory pages:

1. **`RENDER_CHANNEL=chrome`** — the real Chrome binary uses *new* headless: real
   GPU, real window metrics, and (once UA is fixed) no `HeadlessChrome` tell.
2. **Clean UA** — the engine probes the browser's real UA and strips
   `HeadlessChrome` automatically. (A raw `HeadlessChrome` UA is an instant PX block.)
3. **`RENDER_EXTRA_ARGS=--use-angle=d3d11`** (Windows) — forces real-GPU WebGL,
   killing the SwiftShader signal.
4. **Persistent profile** (`RENDER_USER_DATA_DIR`) — banks the `_px3` cookie and
   any logins across runs, so you show up as a returning human, not a naked session.
5. **Organic step-down navigation** (`warm=[...]`) — visit homepage → category →
   subcategory, *then* the deep page. Cold-linking a deep URL with a fresh cookie
   trips PX even when everything else is right.
6. **Residential IP** — running locally on your own machine already gives you this
   (`PROXY_URL` empty = your home connection). Datacenter IPs get flagged regardless.
7. **Pace deep pages** — high-value routes throttle after a burst; space detail-page
   hits (6–10 s) or the session gets re-challenged. `PER_HOST_DELAY` + jitter help.

### Reproducing it through the MCP

```jsonc
// server config (env)
RENDER_CHANNEL=chrome
RENDER_USER_DATA_DIR=C:/Users/you/pb-profile   // a dedicated dir, not your live one
RENDER_EXTRA_ARGS=--use-angle=d3d11            // Windows; real-GPU WebGL
PER_HOST_DELAY=6
```

```jsonc
// tool call — organic step-down into the deep page
render({
  url: "https://www.carsales.com.au/cars/nissan/skyline/25gt-t-badge/r34-series/",
  warm: [
    "https://www.carsales.com.au/",
    "https://www.carsales.com.au/cars/nissan/",
    "https://www.carsales.com.au/cars/nissan/skyline/r34-series/"
  ],
  scrolls: 4,
  extract: "full"
})
```

First run warms and banks the cookie; later runs reuse it. **It's fragile**: bursts
of deep-page hits re-trip PX, so keep pacing and expect the occasional cooldown.

---

## The Facebook Marketplace trick

FB is a *soft* wall — the search page returns `200` under a login modal. Dismiss it:

```jsonc
render({
  url: "https://www.facebook.com/marketplace/melbourne/search?query=r34%20skyline",
  press: ["Escape", "Escape"],   // close the login overlay
  scrolls: 4,                     // lazy-load the results grid
  extract: "full"
})
```

Notes:
- The `marketplace/<city>` slug must be a city FB recognizes. Unknown slugs (e.g.
  `canberra`) silently fall back to a **US** location — check the results' locations.
- For a logged-in experience (item details, messaging), use a persistent profile
  that's signed into FB instead of the Escape hack.

---

## When DIY isn't enough

For hard walls at scale, or headless on a server (no residential IP, no warmed
profile), the reliable answer is a **managed unblocker** (Bright Data Web Unlocker,
Zyte API, ScrapingBee, ZenRows, Oxylabs, Scrapfly) — you POST a URL, they return
HTML, and they maintain the bypass. A future `RENDER_UNBLOCKER_URL` hook could route
the render tier through one. Reverse-engineering the sensor JS to mint cookies
without a browser (Tier 5) is fastest but a full-time cat-and-mouse job.

---

## Quick reference — new knobs

| Env / param | Purpose |
| --- | --- |
| `RENDER_CHANNEL=chrome` | use the real Chrome binary (new headless, real GPU) |
| `RENDER_USER_DATA_DIR` | persistent profile — banks anti-bot cookies + logins |
| `RENDER_EXTRA_ARGS` | extra Chromium flags, e.g. `--use-angle=d3d11` |
| `render(warm=[...])` | organic step-down navigation before the target |
| `render(press=[...])` | tap keys after load (e.g. `["Escape"]` for FB) |
| `render(scrolls=N)` | lazy-load scrolls before capture |
