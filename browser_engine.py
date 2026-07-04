#!/usr/bin/env python3
"""Headless browser rendering engine — the "be a real browser" tier.

The HTTP engine in ``proxy_browser_server`` mimics Chrome's *network identity*
(TLS/HTTP2 fingerprint) but cannot execute JavaScript, so JS-rendered pages and
JS challenge walls (Cloudflare, DataDome, AliExpress's ``_tmd_/punish``) defeat
it. This module adds the missing tier: it drives a **real headless Chromium**
with anti-detection patches, so those pages load exactly as they would in a
normal browser.

Engine preference (all share the Playwright API, so the rest of the code is
engine-agnostic):
    1. **patchright** — a patched, undetected drop-in for Playwright. Strongly
       preferred: it removes the ``navigator.webdriver`` tell and the
       ``Runtime.enable`` / CDP leaks that stock Playwright exposes.
    2. **playwright** — vanilla fallback. We inject a best-effort stealth
       init-script, but it is weaker than patchright; a warning is surfaced.

The dependency is **optional and lazily imported**. If neither engine is
installed, :func:`render_page` raises :class:`RenderUnavailable` and the HTTP
path is entirely unaffected.

Concurrency: Playwright's *sync* API raises if called from a thread with a
running asyncio event loop (which the MCP server has). We therefore run every
render inside a fresh worker thread that has no loop of its own.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class RenderUnavailable(RuntimeError):
    """No headless browser engine is installed."""


class RenderError(RuntimeError):
    """The render was attempted but failed (navigation/timeout/crash)."""


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RenderResult:
    status: int
    url: str
    html: str
    engine: str


# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


# Seconds to allow for navigation + waits before giving up.
RENDER_TIMEOUT = _env_float("RENDER_TIMEOUT", 45.0)

# Playwright load state to wait for: "load" | "domcontentloaded" | "networkidle".
RENDER_WAIT_UNTIL = os.environ.get("RENDER_WAIT_UNTIL", "domcontentloaded")

# Extra fixed wait (ms) after load — lets late XHR-driven content settle.
RENDER_WAIT_MS = _env_int("RENDER_WAIT_MS", 0)

# Headless on by default. Set RENDER_HEADLESS=0 for a headful window (strongest
# stealth, needs a display) when a site is especially aggressive.
RENDER_HEADLESS = os.environ.get("RENDER_HEADLESS", "1") != "0"

# Browser channel: "" = engine's bundled Chromium; "chrome"/"msedge" = the real
# installed browser (best stealth, requires it to be present).
RENDER_CHANNEL = os.environ.get("RENDER_CHANNEL", "").strip()

# Realistic context defaults so the browser doesn't look freshly minted.
RENDER_LOCALE = os.environ.get("RENDER_LOCALE", "en-US")
RENDER_TIMEZONE = os.environ.get("RENDER_TIMEZONE", "America/New_York")
RENDER_VIEWPORT = os.environ.get("RENDER_VIEWPORT", "1280x800")
RENDER_UA = os.environ.get("RENDER_UA", "").strip()

# Persistent Chrome profile dir (user-data-dir). Reusing a warmed profile banks
# anti-bot cookies (e.g. PerimeterX's _px3) and logins across runs — the single
# most effective way past hard walls when running on your own machine. Combine
# with RENDER_CHANNEL=chrome. Empty = ephemeral throwaway profile each run.
RENDER_USER_DATA_DIR = os.environ.get("RENDER_USER_DATA_DIR", "").strip()

# Extra Chromium launch flags (comma-separated), appended to the defaults. On
# Windows, "--use-angle=d3d11" forces real-GPU WebGL and kills the SwiftShader
# renderer tell that anti-bot systems flag on headless.
RENDER_EXTRA_ARGS = os.environ.get("RENDER_EXTRA_ARGS", "").strip()

# Launch flags that reduce automation tells without breaking rendering.
_LAUNCH_ARGS = (
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
)

# Best-effort stealth patch for the *vanilla* Playwright fallback. Patchright
# does this (and much more) natively, so we skip it there.
_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || {runtime: {}};
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
"""


# ---------------------------------------------------------------------------
# Engine selection (lazy, import-error tolerant)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Engine:
    sync_playwright: Callable[[], Any]
    name: str
    needs_stealth: bool


def _select_engine() -> _Engine:
    """Return the best available engine, preferring patchright."""
    try:
        from patchright.sync_api import sync_playwright  # type: ignore

        return _Engine(sync_playwright, "patchright", needs_stealth=False)
    except ImportError:
        pass
    try:
        from playwright.sync_api import sync_playwright  # type: ignore

        return _Engine(sync_playwright, "playwright", needs_stealth=True)
    except ImportError:
        pass
    raise RenderUnavailable(
        "No headless browser engine installed. Recommended:\n"
        "  pip install patchright && patchright install chromium\n"
        "(or: pip install playwright && playwright install chromium)"
    )


def engine_available() -> bool:
    """True if a headless browser engine can be loaded."""
    try:
        _select_engine()
        return True
    except RenderUnavailable:
        return False


def engine_name() -> Optional[str]:
    try:
        return _select_engine().name
    except RenderUnavailable:
        return None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _parse_viewport(spec: str) -> dict[str, int]:
    try:
        w, h = spec.lower().split("x", 1)
        return {"width": int(w), "height": int(h)}
    except (ValueError, AttributeError):
        return {"width": 1280, "height": 800}


def _context_kwargs(user_agent: Optional[str]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "locale": RENDER_LOCALE,
        "timezone_id": RENDER_TIMEZONE,
        "viewport": _parse_viewport(RENDER_VIEWPORT),
        "extra_http_headers": {"Accept-Language": f"{RENDER_LOCALE},en;q=0.9"},
    }
    if user_agent:
        kwargs["user_agent"] = user_agent
    return kwargs


def _launch_args() -> list[str]:
    """Default launch flags plus any comma-separated RENDER_EXTRA_ARGS."""
    args = list(_LAUNCH_ARGS)
    if RENDER_EXTRA_ARGS:
        args += [a.strip() for a in RENDER_EXTRA_ARGS.split(",") if a.strip()]
    return args


def _sanitize_ua(ua: str) -> str:
    """Strip the 'HeadlessChrome' tell so the UA matches a normal Chrome."""
    return ua.replace("HeadlessChrome", "Chrome") if ua else ua


def _probe_clean_ua(pw: Any, launch_kwargs: dict[str, Any]) -> Optional[str]:
    """Launch a throwaway browser to read its real UA, headless tell stripped.

    Needed for persistent-context launches, where there's no separate browser
    handle to probe after the context exists.
    """
    browser = pw.chromium.launch(**launch_kwargs)
    try:
        ua = browser.new_context().new_page().evaluate("() => navigator.userAgent")
    finally:
        browser.close()
    return _sanitize_ua(ua) if ua else None


def _resolve_user_agent(browser: Any, explicit: Optional[str]) -> Optional[str]:
    """Pick the context UA: explicit > RENDER_UA > the engine's real UA with the
    headless tell removed. Probing keeps it aligned with the actual browser
    version instead of a hardcoded string that drifts out of date."""
    if explicit:
        return explicit
    if RENDER_UA:
        return RENDER_UA
    probe = browser.new_context()
    try:
        ua = probe.new_page().evaluate("() => navigator.userAgent")
    finally:
        probe.close()
    return _sanitize_ua(ua) if ua else None


def _render_sync(
    engine: _Engine,
    url: str,
    *,
    proxy: Optional[str],
    wait_selector: Optional[str],
    wait_until: str,
    wait_ms: int,
    timeout: float,
    user_agent: Optional[str],
    press: Optional[list[str]],
    scrolls: int,
    warm: Optional[list[str]],
    user_data_dir: Optional[str],
) -> RenderResult:
    """The actual Playwright work. MUST run in a thread with no asyncio loop."""
    timeout_ms = int(timeout * 1000)
    with engine.sync_playwright() as pw:
        launch_kwargs: dict[str, Any] = {
            "headless": RENDER_HEADLESS,
            "args": _launch_args(),
        }
        if RENDER_CHANNEL:
            launch_kwargs["channel"] = RENDER_CHANNEL
        if proxy:
            launch_kwargs["proxy"] = {"server": proxy}

        udir = user_data_dir or RENDER_USER_DATA_DIR
        browser = None
        if udir:
            # Persistent profile: reuse a warmed user-data-dir (banked cookies).
            ua = user_agent or RENDER_UA or _probe_clean_ua(pw, launch_kwargs)
            context = pw.chromium.launch_persistent_context(
                udir, **launch_kwargs, **_context_kwargs(ua)
            )
            if engine.needs_stealth:
                context.add_init_script(_STEALTH_JS)
            page = context.pages[0] if context.pages else context.new_page()
        else:
            browser = pw.chromium.launch(**launch_kwargs)
            ua = _resolve_user_agent(browser, user_agent)
            context = browser.new_context(**_context_kwargs(ua))
            if engine.needs_stealth:
                context.add_init_script(_STEALTH_JS)
            page = context.new_page()

        try:
            # Organic step-down navigation matures anti-bot cookies before the
            # target — cold-linking a deep/high-value URL trips PerimeterX etc.
            for step in warm or []:
                page.goto(step, wait_until=wait_until, timeout=timeout_ms)
                page.wait_for_timeout(2500)
                try:
                    page.mouse.wheel(0, 1600)
                except Exception:
                    pass
                page.wait_for_timeout(1500)

            resp = page.goto(url, wait_until=wait_until, timeout=timeout_ms)
            # Dismiss overlays (e.g. Facebook's login modal) by pressing keys.
            for key in press or []:
                page.keyboard.press(key)
                page.wait_for_timeout(600)
            if wait_selector:
                page.wait_for_selector(wait_selector, timeout=timeout_ms)
            if wait_ms:
                page.wait_for_timeout(wait_ms)
            # Scroll to trigger lazy-loaded / infinite-scroll content.
            for _ in range(max(0, scrolls)):
                page.mouse.wheel(0, 2200)
                page.wait_for_timeout(900)
            html = page.content()
            status = resp.status if resp is not None else 0
            final_url = page.url
            return RenderResult(status, final_url, html, engine.name)
        finally:
            context.close()  # persists the profile when persistent
            if browser is not None:
                browser.close()


def render_page(
    url: str,
    *,
    proxy: Optional[str] = None,
    wait_selector: Optional[str] = None,
    wait_until: Optional[str] = None,
    wait_ms: Optional[int] = None,
    timeout: Optional[float] = None,
    user_agent: Optional[str] = None,
    press: Optional[list[str]] = None,
    scrolls: int = 0,
    warm: Optional[list[str]] = None,
    user_data_dir: Optional[str] = None,
) -> RenderResult:
    """Render ``url`` in a real headless browser and return the final HTML.

    Runs the sync Playwright API inside a dedicated worker thread so it is safe
    to call from an asyncio context (as the MCP server is).

    `press` is a list of keys tapped after load (e.g. ["Escape"] to dismiss a
    login modal); `scrolls` triggers that many lazy-load scrolls before capture.
    `warm` is a list of URLs to visit *before* the target (organic step-down
    navigation) to mature anti-bot cookies; `user_data_dir` reuses a persistent
    Chrome profile. See docs/anti-bot-bypass.md for the full playbook.

    Raises RenderUnavailable if no engine is installed, or RenderError on
    navigation/timeout failure.
    """
    engine = _select_engine()
    timeout = RENDER_TIMEOUT if timeout is None else timeout
    wait_until = wait_until or RENDER_WAIT_UNTIL
    wait_ms = RENDER_WAIT_MS if wait_ms is None else wait_ms

    box: dict[str, Any] = {}

    def _work() -> None:
        try:
            box["result"] = _render_sync(
                engine,
                url,
                proxy=proxy,
                wait_selector=wait_selector,
                wait_until=wait_until,
                wait_ms=wait_ms,
                timeout=timeout,
                user_agent=user_agent,
                press=press,
                scrolls=scrolls,
                warm=warm,
                user_data_dir=user_data_dir,
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced to caller below
            box["error"] = exc

    worker = threading.Thread(target=_work, name="render", daemon=True)
    worker.start()
    worker.join(timeout + 15.0)  # hard wall beyond Playwright's own timeout

    if worker.is_alive():
        raise RenderError(f"render timed out after ~{timeout + 15:.0f}s: {url}")
    if "error" in box:
        err = box["error"]
        if isinstance(err, RenderUnavailable):
            raise err
        raise RenderError(f"{type(err).__name__}: {err}") from err
    return box["result"]
