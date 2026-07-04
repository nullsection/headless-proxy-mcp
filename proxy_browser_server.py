#!/usr/bin/env python3
"""
Proxy Browser MCP Server
========================

An MCP (Model Context Protocol) server that lets Claude browse the web and make
GET / POST / PUT / PATCH / DELETE / HEAD requests while looking like a real Chrome
browser at the network layer.

Why this beats "requests + a Chrome User-Agent string":
    Modern anti-bot systems (Cloudflare, Akamai, AliExpress, etc.) fingerprint the
    TLS handshake (JA3/JA4) and HTTP/2 frame ordering. A stock Python HTTP client is
    trivially distinguishable from Chrome no matter what UA header it sends. We use
    `curl_cffi`, which drives libcurl with a *real Chrome TLS + HTTP/2 fingerprint*,
    so the connection itself looks like Chrome — not just the headers.

Design:
    * One persistent curl_cffi Session (shared cookie jar) so multi-step browsing
      looks like one continuous Chrome session instead of many cookieless hits.
    * HTML is converted to compact markdown by default to save context tokens;
      raw HTML / plain text are available per request.
    * Response bodies are read with a hard byte cap (streamed) so an oversized or
      binary response can't blow up memory before truncation.
    * Transient failures (429 / 5xx / network errors) are retried with exponential
      backoff + jitter, honoring `Retry-After`, for idempotent methods.
    * Per-host throttling is jittered so a constant request cadence isn't itself a
      bot signal.
    * Optional upstream proxy (residential/rotating) via PROXY_URL env or per-call.

Run as an MCP server (default):
    python proxy_browser_server.py

Run a quick engine self-test (no MCP client needed):
    python proxy_browser_server.py --selftest https://tls.peet.ws/api/all
"""

from __future__ import annotations

import os
import random
import sys
import time
from typing import Any, Optional
from urllib.parse import urlparse

from curl_cffi import requests as cffi_requests

import browser_engine

# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------

# Chrome build to impersonate. curl_cffi ships several; keep this recent — mimicking
# an old Chrome build is itself a mild anti-bot signal and only gets staler.
IMPERSONATE = os.environ.get("IMPERSONATE", "chrome131")

# Optional upstream proxy, e.g. "http://user:pass@host:port" or "socks5://host:port".
# Empty => direct connection.
PROXY_URL = os.environ.get("PROXY_URL", "").strip()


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


# Max characters of the *extracted* body returned to the model (protects context).
MAX_CHARS = _env_int("MAX_CHARS", 60000)

# Hard cap on *raw response bytes* read off the wire. Guards memory against huge or
# binary responses: the body is streamed and reading stops once this is exceeded.
MAX_RESPONSE_BYTES = _env_int("MAX_RESPONSE_BYTES", 10_000_000)

# Minimum seconds between requests to the *same host* (politeness / anti-flag).
PER_HOST_DELAY = _env_float("PER_HOST_DELAY", 0.0)

# Randomize the per-host delay by ±(this fraction) so the cadence isn't perfectly
# constant (a constant interval is itself a bot tell). 0 => no jitter.
PER_HOST_JITTER = _env_float("PER_HOST_JITTER", 0.3)

# Retry policy for transient failures. MAX_RETRIES is the number of *additional*
# attempts after the first (so 2 => up to 3 total). RETRY_BACKOFF is the base
# backoff in seconds, grown exponentially (base * 2**attempt) with ±25% jitter.
MAX_RETRIES = _env_int("MAX_RETRIES", 2)
RETRY_BACKOFF = _env_float("RETRY_BACKOFF", 0.5)

# Never sleep longer than this between retries, even if Retry-After asks for more.
MAX_RETRY_WAIT = _env_float("MAX_RETRY_WAIT", 30.0)

# Unconditional randomized "think time" before EVERY request (seconds, uniform in
# [min, max]). Unlike PER_HOST_DELAY this fires even on the first/only hit to a
# host, so a single call never goes out with bot-like zero latency. 0 disables.
REQUEST_JITTER_MIN = _env_float("REQUEST_JITTER_MIN", 0.5)
REQUEST_JITTER_MAX = _env_float("REQUEST_JITTER_MAX", 2.0)

# Hard ceiling on total HTTP requests per tool call (initial attempt + retries),
# to stay under anti-bot "unusual traffic" thresholds. Clamped to 1..2.
MAX_REQUESTS_PER_CALL = min(2, max(1, _env_int("MAX_REQUESTS_PER_CALL", 2)))

# Headless-browser fallback policy for browse():
#   "auto"   = HTTP first, escalate to a real headless browser when the page
#              looks challenged/JS-rendered AND an engine is installed (default),
#   "never"  = HTTP only,
#   "always" = go straight to the browser.
RENDER_MODE = os.environ.get("RENDER_MODE", "auto").strip().lower()

# In auto mode, an HTML response whose extracted body is shorter than this is
# treated as a JS-rendered shell and escalated to the browser.
RENDER_MIN_CONTENT_CHARS = _env_int("RENDER_MIN_CONTENT_CHARS", 200)

# Statuses worth retrying. 429 is retried for any method (the request wasn't
# processed); 5xx only for idempotent methods to avoid duplicate side effects.
RETRY_STATUSES = {500, 502, 503, 504}
IDEMPOTENT_METHODS = {"GET", "HEAD", "PUT", "DELETE", "OPTIONS", "TRACE"}

# Realistic default headers to accompany the Chrome fingerprint. curl_cffi's
# impersonate already sets UA + sec-ch-ua; we add language/accept niceties.
DEFAULT_HEADERS = {
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

# ---------------------------------------------------------------------------
# Persistent browsing session
# ---------------------------------------------------------------------------

_session: Optional["cffi_requests.Session"] = None
_last_host_hit: dict[str, float] = {}


def _get_session() -> "cffi_requests.Session":
    """Return the shared curl_cffi session, creating it on first use."""
    global _session
    if _session is None:
        _session = cffi_requests.Session(impersonate=IMPERSONATE)
    return _session


def _proxies_for(proxy: Optional[str]) -> Optional[dict[str, str]]:
    """Resolve the proxy to use: per-call override > PROXY_URL env > none."""
    chosen = (proxy or PROXY_URL or "").strip()
    if not chosen:
        return None
    return {"http": chosen, "https": chosen}


def _throttle(url: str) -> None:
    """Sleep just enough to honor PER_HOST_DELAY (jittered) for this host."""
    if PER_HOST_DELAY <= 0:
        return
    host = urlparse(url).netloc
    now = time.monotonic()
    last = _last_host_hit.get(host)
    if last is not None:
        target = PER_HOST_DELAY * (1.0 + PER_HOST_JITTER * random.uniform(-1.0, 1.0))
        wait = target - (now - last)
        if wait > 0:
            time.sleep(wait)
    _last_host_hit[host] = time.monotonic()


def _request_jitter() -> None:
    """Sleep a random human-like think-time before an outbound request.

    Applies to every request (including the first/only hit to a host), so a
    single call never fires with the tell-tale zero latency of a bot.
    """
    hi = REQUEST_JITTER_MAX
    if hi <= 0:
        return
    lo = min(max(0.0, REQUEST_JITTER_MIN), hi)
    time.sleep(random.uniform(lo, hi))


# ---------------------------------------------------------------------------
# Retry helpers
# ---------------------------------------------------------------------------

def _should_retry_status(method: str, status: int) -> bool:
    """Whether a completed response with this status is worth retrying."""
    if status == 429:
        return True
    if status in RETRY_STATUSES:
        return method.upper() in IDEMPOTENT_METHODS
    return False


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with ±25% jitter, capped at MAX_RETRY_WAIT."""
    base = RETRY_BACKOFF * (2 ** attempt)
    jittered = base * (1.0 + 0.25 * random.uniform(-1.0, 1.0))
    return max(0.0, min(jittered, MAX_RETRY_WAIT))


def _retry_after_seconds(resp: Any) -> Optional[float]:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    val = resp.headers.get("retry-after")
    if not val:
        return None
    val = val.strip()
    try:
        return max(0.0, min(float(int(val)), MAX_RETRY_WAIT))
    except ValueError:
        pass
    try:
        from datetime import datetime
        from email.utils import parsedate_to_datetime

        when = parsedate_to_datetime(val)
        if when is not None:
            now = datetime.now(when.tzinfo)
            delta = (when - now).total_seconds()
            return max(0.0, min(delta, MAX_RETRY_WAIT))
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Body reading (streamed, byte-capped)
# ---------------------------------------------------------------------------

def _charset_from_content_type(content_type: str) -> Optional[str]:
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("charset="):
            return part.split("=", 1)[1].strip().strip('"').strip("'") or None
    return None


def _decode(raw: bytes, content_type: str) -> str:
    charset = _charset_from_content_type(content_type)
    for candidate in (charset, "utf-8"):
        if not candidate:
            continue
        try:
            return raw.decode(candidate, errors="replace")
        except (LookupError, TypeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _read_capped(resp: Any, content_type: str) -> tuple[str, Optional[str], int]:
    """Stream the response body, stopping at MAX_RESPONSE_BYTES.

    Returns (decoded_text, note_or_None, bytes_read). If the declared
    Content-Length already exceeds the cap, the body is skipped entirely.
    """
    declared = resp.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_RESPONSE_BYTES:
                try:
                    resp.close()
                except Exception:
                    pass
                note = (
                    f"[body not read: content-length {declared} exceeds "
                    f"MAX_RESPONSE_BYTES {MAX_RESPONSE_BYTES}]"
                )
                return "", note, 0
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    capped = False
    try:
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= MAX_RESPONSE_BYTES:
                capped = True
                break
    finally:
        try:
            resp.close()
        except Exception:
            pass

    raw = b"".join(chunks)[:MAX_RESPONSE_BYTES]
    text = _decode(raw, content_type)
    note = (
        f"[body capped at MAX_RESPONSE_BYTES {MAX_RESPONSE_BYTES}]" if capped else None
    )
    return text, note, len(raw)


def _render_headers(resp: Any) -> str:
    lines = ["response headers:"]
    try:
        for key, value in resp.headers.items():
            lines.append(f"  {key}: {value}")
    except Exception:
        pass
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML -> text/markdown extraction
# ---------------------------------------------------------------------------

def _looks_like_html(content_type: str, text: str) -> bool:
    if "html" in content_type.lower():
        return True
    head = text[:512].lstrip().lower()
    return head.startswith("<!doctype html") or "<html" in head


# Signatures of anti-bot interstitials. These pages return HTTP 200 with a tiny
# JS challenge body instead of real content, so status code alone won't reveal
# them — we sniff the body and surface a clear warning to the caller.
_CHALLENGE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("aliexpress-punish", ("_____tmd_____/punish", "rgv587_flag",
                           '"action":"captcha"', "x5secdata")),
    ("cloudflare", ("cf-chl", "cf_chl_opt", "just a moment",
                    "attention required! | cloudflare")),
    ("perimeterx", ("px-captcha", "/captcha/", "perimeterx")),
    ("datadome", ("geo.captcha-delivery.com", "datadome")),
    ("recaptcha/hcaptcha", ("g-recaptcha", "h-captcha",
                            "please verify you are a human")),
)


def _detect_challenge(text: str) -> Optional[str]:
    """Return an anti-bot vendor label if `text` looks like a challenge page."""
    sample = text[:8000].lower()
    for label, markers in _CHALLENGE_MARKERS:
        if any(marker in sample for marker in markers):
            return label
    return None


def _challenge_note(label: str) -> str:
    return (
        f"challenge-detected: {label} — this is an anti-bot wall, NOT real "
        f"content. The fingerprint passed but the IP is flagged; retry with "
        f"render=always (headless browser) and/or a residential PROXY_URL."
    )


def _extract(text: str, content_type: str, mode: str, base_url: str) -> str:
    """Turn a response body into the requested representation."""
    mode = (mode or "auto").lower()

    if mode == "raw":
        return text

    if not _looks_like_html(content_type, text):
        # Non-HTML (JSON, plain text, XML...) — return as-is regardless of mode.
        return text

    if mode == "text":
        try:
            import trafilatura

            out = trafilatura.extract(
                text, url=base_url, include_comments=False, include_tables=True
            )
            if out:
                return out
        except Exception:
            pass
        # Fallback to BeautifulSoup text.
        return _soup_text(text)

    if mode == "full":
        return _full_markdown(text)

    # mode == "auto": main-content extraction as markdown, fall back to full page.
    try:
        import trafilatura

        out = trafilatura.extract(
            text,
            url=base_url,
            output_format="markdown",
            include_comments=False,
            include_tables=True,
            include_links=True,
        )
        if out and out.strip():
            return out
    except Exception:
        pass
    return _full_markdown(text)


def _soup_text(html: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def _full_markdown(html: str) -> str:
    """Strip noise from the whole DOM and convert everything to markdown."""
    from bs4 import BeautifulSoup
    from markdownify import markdownify as md

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "svg", "iframe"]):
        tag.decompose()
    return md(str(soup), heading_style="ATX", strip=["img"]).strip()


def _truncate(body: str) -> str:
    if len(body) <= MAX_CHARS:
        return body
    return body[:MAX_CHARS] + f"\n\n... [truncated {len(body) - MAX_CHARS} chars]"


# ---------------------------------------------------------------------------
# Core request routine (shared by all HTTP verbs)
# ---------------------------------------------------------------------------

def _do_request(
    method: str,
    url: str,
    *,
    extract: str = "auto",
    headers: Optional[dict[str, str]] = None,
    data: Any = None,
    json: Any = None,
    proxy: Optional[str] = None,
    timeout: float = 30.0,
) -> str:
    """Perform an HTTP request (with retries) and return metadata + extracted body."""
    method = method.upper()
    session = _get_session()
    merged_headers = dict(DEFAULT_HEADERS)
    if headers:
        merged_headers.update(headers)

    _throttle(url)
    _request_jitter()

    # Cap total HTTP hits per call to MAX_REQUESTS_PER_CALL (1..2), regardless of
    # how permissive MAX_RETRIES is — anti-bot friendliness wins over retries.
    effective_retries = min(MAX_RETRIES, MAX_REQUESTS_PER_CALL - 1)

    attempt = 0
    resp = None
    while True:
        try:
            resp = session.request(
                method,
                url,
                headers=merged_headers,
                data=data,
                json=json,
                proxies=_proxies_for(proxy),
                timeout=timeout,
                allow_redirects=True,
                stream=True,
            )
        except Exception as exc:  # network / TLS / proxy failure
            retriable = method in IDEMPOTENT_METHODS and attempt < effective_retries
            if retriable:
                time.sleep(_backoff_delay(attempt))
                attempt += 1
                continue
            return (
                f"ERROR: {method} {url} failed after {attempt + 1} attempt(s): "
                f"{type(exc).__name__}: {exc}"
            )

        if _should_retry_status(method, resp.status_code) and attempt < effective_retries:
            wait = _retry_after_seconds(resp)
            if wait is None:
                wait = _backoff_delay(attempt)
            try:
                resp.close()
            except Exception:
                pass
            time.sleep(wait)
            attempt += 1
            continue

        break

    content_type = resp.headers.get("content-type", "")

    if method == "HEAD":
        try:
            resp.close()
        except Exception:
            pass
        body, note, nbytes = _render_headers(resp), None, 0
        challenge = None
    else:
        text, note, nbytes = _read_capped(resp, content_type)
        challenge = _detect_challenge(text)
        body = _truncate(_extract(text, content_type, extract, resp.url))

    meta_lines = [
        f"[{method}] {url}",
        f"status: {resp.status_code}  final-url: {resp.url}",
        f"content-type: {content_type or 'unknown'}  bytes: {nbytes}  "
        f"impersonate: {IMPERSONATE}  proxy: {'yes' if _proxies_for(proxy) else 'no'}",
    ]
    if attempt > 0:
        meta_lines.append(f"attempts: {attempt + 1}")
    if challenge:
        meta_lines.append(_challenge_note(challenge))
    if note:
        meta_lines.append(note)
    meta_lines.append("-" * 60)
    return "\n".join(meta_lines) + "\n" + body


# ---------------------------------------------------------------------------
# Headless-browser fallback (tiered rendering)
# ---------------------------------------------------------------------------

def _should_escalate(http_out: str) -> bool:
    """Decide whether an HTTP result warrants a headless-browser retry."""
    if http_out.startswith("ERROR:") or "challenge-detected:" in http_out:
        return True
    meta, sep, body = http_out.partition("-" * 60 + "\n")
    if not sep or "html" not in meta.lower():
        return False  # only escalate thin *HTML* (JS shells), not JSON/etc.
    return len(body.strip()) < RENDER_MIN_CONTENT_CHARS


def _do_render(
    url: str,
    *,
    extract: str = "auto",
    proxy: Optional[str] = None,
    wait_selector: Optional[str] = None,
    wait_ms: Optional[int] = None,
    timeout: Optional[float] = None,
    press: Optional[list[str]] = None,
    scrolls: int = 0,
    warm: Optional[list[str]] = None,
) -> str:
    """Fetch a URL through a real headless browser and format like _do_request."""
    try:
        result = browser_engine.render_page(
            url,
            proxy=(proxy or PROXY_URL or None),
            wait_selector=wait_selector,
            wait_ms=wait_ms,
            timeout=timeout,
            press=press,
            scrolls=scrolls,
            warm=warm,
        )
    except browser_engine.RenderUnavailable as exc:
        return f"ERROR: render engine unavailable — {exc}"
    except browser_engine.RenderError as exc:
        return f"ERROR: render {url} failed: {exc}"

    challenge = _detect_challenge(result.html)
    body = _truncate(_extract(result.html, "text/html", extract, result.url))
    meta_lines = [
        f"[RENDER:{result.engine}] {url}",
        f"status: {result.status}  final-url: {result.url}",
        f"engine: {result.engine}  proxy: "
        f"{'yes' if (proxy or PROXY_URL) else 'no'}",
    ]
    if challenge:
        meta_lines.append(_challenge_note(challenge))
    meta_lines.append("-" * 60)
    return "\n".join(meta_lines) + "\n" + body


def _browse(
    url: str,
    *,
    extract: str = "auto",
    headers: Optional[dict[str, str]] = None,
    proxy: Optional[str] = None,
    timeout: float = 30.0,
    render: Optional[str] = None,
) -> str:
    """GET a URL, escalating to a headless browser per the render policy."""
    mode = (render or RENDER_MODE).lower()
    if mode == "always":
        return _do_render(url, extract=extract, proxy=proxy, timeout=timeout)

    http_out = _do_request(
        "GET", url, extract=extract, headers=headers, proxy=proxy, timeout=timeout
    )
    if mode == "never":
        return http_out

    # auto: only escalate when the page looks blocked/thin and an engine exists.
    if _should_escalate(http_out) and browser_engine.engine_available():
        rendered = _do_render(url, extract=extract, proxy=proxy, timeout=timeout)
        if not rendered.startswith("ERROR:"):
            return rendered
        return http_out + f"\n\n[auto-render fallback failed: {rendered.splitlines()[0]}]"
    return http_out


# ---------------------------------------------------------------------------
# MCP server + tools
# ---------------------------------------------------------------------------

def build_server():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("proxy-browser")

    @mcp.tool()
    def browse(
        url: str,
        extract: str = "auto",
        headers: Optional[dict[str, str]] = None,
        proxy: Optional[str] = None,
        timeout: float = 30.0,
        render: Optional[str] = None,
    ) -> str:
        """Fetch a URL with an HTTP GET, disguised as real Chrome.

        Use this to read/browse web pages and APIs. Cookies persist across calls
        within a session, so multi-step navigation (consent pages, search then
        product page, etc.) works naturally.

        For JS-rendered or anti-bot-walled sites, the `render` policy controls a
        headless-browser fallback (a real Chromium that executes JavaScript):

        Args:
            url: The full URL to fetch (must include http:// or https://).
            extract: How to return the body:
                "auto" (default) = main content as markdown (best for pages),
                "full" = whole page converted to markdown,
                "text" = plain text only,
                "raw" = exact HTML/response bytes as received.
            headers: Optional extra request headers (merged over sane defaults).
            proxy: Optional per-request proxy URL (http://... or socks5://...);
                overrides the PROXY_URL env for this call only.
            timeout: Request timeout in seconds.
            render: Fallback policy — "auto" (HTTP first, escalate to a headless
                browser if the page looks challenged/JS-rendered; the default),
                "never" (HTTP only), or "always" (headless browser only). The
                browser engine must be installed for auto/always to render.
        """
        return _browse(
            url, extract=extract, headers=headers, proxy=proxy,
            timeout=timeout, render=render,
        )

    @mcp.tool()
    def render(
        url: str,
        extract: str = "auto",
        wait_selector: Optional[str] = None,
        wait_ms: Optional[int] = None,
        proxy: Optional[str] = None,
        timeout: float = 45.0,
        press: Optional[list[str]] = None,
        scrolls: int = 0,
        warm: Optional[list[str]] = None,
    ) -> str:
        """Load a URL in a REAL headless browser (executes JavaScript).

        Use for single-page apps, infinite-scroll/XHR-driven content, or sites
        that serve a JS anti-bot challenge (Cloudflare, DataDome, AliExpress).
        Heavier than `browse` — only reach for it when plain HTTP comes back
        thin or challenge-walled. See docs/anti-bot-bypass.md for the playbook.

        Args:
            url: The full URL to load.
            extract: Body representation: "auto" | "full" | "text" | "raw".
            wait_selector: Optional CSS selector to wait for before capturing
                (e.g. a product-card class) so late-loading content is present.
            wait_ms: Optional extra fixed wait (milliseconds) after load.
            proxy: Optional per-request proxy URL (residential recommended for
                aggressive anti-bot sites).
            timeout: Navigation timeout in seconds.
            press: Keys to tap after load, e.g. ["Escape"] to dismiss a login
                modal (works on Facebook Marketplace's login overlay).
            scrolls: Number of lazy-load scrolls before capture (infinite feeds).
            warm: URLs to visit BEFORE the target (organic step-down navigation),
                e.g. ["https://site/", "https://site/category/"] to mature an
                anti-bot cookie so the deep page isn't cold-linked. Pair with a
                persistent profile (RENDER_USER_DATA_DIR) + RENDER_CHANNEL=chrome
                to get past PerimeterX-class walls.
        """
        return _do_render(
            url, extract=extract, proxy=proxy, wait_selector=wait_selector,
            wait_ms=wait_ms, timeout=timeout, press=press, scrolls=scrolls, warm=warm,
        )

    @mcp.tool()
    def http_post(
        url: str,
        data: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        extract: str = "auto",
        proxy: Optional[str] = None,
        timeout: float = 30.0,
    ) -> str:
        """Send an HTTP POST request, disguised as real Chrome.

        Provide EITHER `data` (sent as form-encoded body) OR `json` (sent as a
        JSON body with the right content-type). Cookies persist across calls.
        Not retried automatically (POST is not idempotent).

        Args:
            url: The full URL to POST to.
            data: Form fields to send as application/x-www-form-urlencoded.
            json: A JSON-serializable object to send as the request body.
            headers: Optional extra request headers.
            extract: Body representation: "auto" | "full" | "text" | "raw".
            proxy: Optional per-request proxy URL.
            timeout: Request timeout in seconds.
        """
        return _do_request(
            "POST", url, extract=extract, headers=headers,
            data=data, json=json, proxy=proxy, timeout=timeout,
        )

    @mcp.tool()
    def http_put(
        url: str,
        data: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        extract: str = "auto",
        proxy: Optional[str] = None,
        timeout: float = 30.0,
    ) -> str:
        """Send an HTTP PUT request, disguised as real Chrome.

        Provide EITHER `data` (form-encoded) OR `json` (JSON body). Idempotent, so
        transient 5xx/network failures are retried automatically.

        Args:
            url: The full URL to PUT to.
            data: Form fields to send as application/x-www-form-urlencoded.
            json: A JSON-serializable object to send as the request body.
            headers: Optional extra request headers.
            extract: Body representation: "auto" | "full" | "text" | "raw".
            proxy: Optional per-request proxy URL.
            timeout: Request timeout in seconds.
        """
        return _do_request(
            "PUT", url, extract=extract, headers=headers,
            data=data, json=json, proxy=proxy, timeout=timeout,
        )

    @mcp.tool()
    def http_patch(
        url: str,
        data: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        extract: str = "auto",
        proxy: Optional[str] = None,
        timeout: float = 30.0,
    ) -> str:
        """Send an HTTP PATCH request, disguised as real Chrome.

        Provide EITHER `data` (form-encoded) OR `json` (JSON body). Not retried
        automatically (PATCH is not guaranteed idempotent).

        Args:
            url: The full URL to PATCH.
            data: Form fields to send as application/x-www-form-urlencoded.
            json: A JSON-serializable object to send as the request body.
            headers: Optional extra request headers.
            extract: Body representation: "auto" | "full" | "text" | "raw".
            proxy: Optional per-request proxy URL.
            timeout: Request timeout in seconds.
        """
        return _do_request(
            "PATCH", url, extract=extract, headers=headers,
            data=data, json=json, proxy=proxy, timeout=timeout,
        )

    @mcp.tool()
    def http_delete(
        url: str,
        data: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        extract: str = "auto",
        proxy: Optional[str] = None,
        timeout: float = 30.0,
    ) -> str:
        """Send an HTTP DELETE request, disguised as real Chrome.

        Optionally include a `data` (form-encoded) or `json` body. Idempotent, so
        transient 5xx/network failures are retried automatically.

        Args:
            url: The full URL to DELETE.
            data: Optional form fields (application/x-www-form-urlencoded).
            json: Optional JSON-serializable request body.
            headers: Optional extra request headers.
            extract: Body representation: "auto" | "full" | "text" | "raw".
            proxy: Optional per-request proxy URL.
            timeout: Request timeout in seconds.
        """
        return _do_request(
            "DELETE", url, extract=extract, headers=headers,
            data=data, json=json, proxy=proxy, timeout=timeout,
        )

    @mcp.tool()
    def http_head(
        url: str,
        headers: Optional[dict[str, str]] = None,
        proxy: Optional[str] = None,
        timeout: float = 30.0,
    ) -> str:
        """Send an HTTP HEAD request and return the response headers only.

        Cheap way to check whether a URL is alive, what its content-type / size is,
        or where it redirects — without downloading the body. Idempotent, so
        transient failures are retried automatically.

        Args:
            url: The full URL to check.
            headers: Optional extra request headers.
            proxy: Optional per-request proxy URL.
            timeout: Request timeout in seconds.
        """
        return _do_request(
            "HEAD", url, headers=headers, proxy=proxy, timeout=timeout
        )

    @mcp.tool()
    def session_reset() -> str:
        """Start a fresh browsing identity (clears all cookies).

        Use this when you want to look like a brand-new visitor, e.g. after being
        rate-limited or to drop a login session.
        """
        global _session, _last_host_hit
        if _session is not None:
            try:
                _session.close()
            except Exception:
                pass
        _session = None
        _last_host_hit = {}
        return "Session reset: cookies cleared, new browsing identity created."

    @mcp.tool()
    def session_info() -> str:
        """Report current session state: impersonation target, proxy, and cookies."""
        session = _get_session()
        try:
            cookies = {c.name: c.value for c in session.cookies.jar}
        except Exception:
            try:
                cookies = dict(session.cookies)
            except Exception:
                cookies = {}
        lines = [
            f"impersonate: {IMPERSONATE}",
            f"proxy (env PROXY_URL): {PROXY_URL or '(none — direct connection)'}",
            f"max_chars: {MAX_CHARS}   max_response_bytes: {MAX_RESPONSE_BYTES}",
            f"per_host_delay: {PER_HOST_DELAY}s   per_host_jitter: {PER_HOST_JITTER}",
            f"request_jitter: {REQUEST_JITTER_MIN}-{REQUEST_JITTER_MAX}s   "
            f"max_requests_per_call: {MAX_REQUESTS_PER_CALL}",
            f"max_retries: {MAX_RETRIES}   retry_backoff: {RETRY_BACKOFF}s",
            f"render_mode: {RENDER_MODE}   render_engine: "
            f"{browser_engine.engine_name() or '(none installed)'}",
            f"cookies ({len(cookies)}):",
        ]
        for name, value in cookies.items():
            shown = (value[:40] + "…") if value and len(value) > 40 else value
            lines.append(f"  {name} = {shown}")
        return "\n".join(lines)

    return mcp


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _selftest(url: str) -> int:
    """Fetch a URL directly (bypassing MCP) and print the result. For debugging."""
    print(f"Self-test fetching: {url}\n", file=sys.stderr)
    out = _do_request("GET", url, extract="raw")
    print(out)
    return 0


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "--selftest":
        target = sys.argv[2] if len(sys.argv) >= 3 else "https://tls.peet.ws/api/all"
        raise SystemExit(_selftest(target))

    server = build_server()
    server.run()  # stdio transport by default


if __name__ == "__main__":
    main()
