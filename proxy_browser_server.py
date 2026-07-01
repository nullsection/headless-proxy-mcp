#!/usr/bin/env python3
"""
Proxy Browser MCP Server
========================

An MCP (Model Context Protocol) server that lets Claude browse the web and make
GET / POST / PUT requests while looking like a real Chrome browser at the network
layer.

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
    * Optional upstream proxy (residential/rotating) via PROXY_URL env or per-call.

Run as an MCP server (default):
    python proxy_browser_server.py

Run a quick engine self-test (no MCP client needed):
    python proxy_browser_server.py --selftest https://tls.peet.ws/api/all
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any, Optional
from urllib.parse import urlparse

from curl_cffi import requests as cffi_requests

# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------

# Chrome build to impersonate. curl_cffi ships several; a recent Chrome is best.
IMPERSONATE = os.environ.get("IMPERSONATE", "chrome124")

# Optional upstream proxy, e.g. "http://user:pass@host:port" or "socks5://host:port".
# Empty => direct connection.
PROXY_URL = os.environ.get("PROXY_URL", "").strip()

# Max characters of body returned to the model (keeps context from blowing up).
try:
    MAX_CHARS = int(os.environ.get("MAX_CHARS", "60000"))
except ValueError:
    MAX_CHARS = 60000

# Minimum seconds between requests to the *same host* (politeness / anti-flag).
try:
    PER_HOST_DELAY = float(os.environ.get("PER_HOST_DELAY", "0.0"))
except ValueError:
    PER_HOST_DELAY = 0.0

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
    """Sleep just enough to honor PER_HOST_DELAY for this host."""
    if PER_HOST_DELAY <= 0:
        return
    host = urlparse(url).netloc
    now = time.monotonic()
    last = _last_host_hit.get(host)
    if last is not None:
        wait = PER_HOST_DELAY - (now - last)
        if wait > 0:
            time.sleep(wait)
    _last_host_hit[host] = time.monotonic()


# ---------------------------------------------------------------------------
# HTML -> text/markdown extraction
# ---------------------------------------------------------------------------

def _looks_like_html(content_type: str, text: str) -> bool:
    if "html" in content_type.lower():
        return True
    head = text[:512].lstrip().lower()
    return head.startswith("<!doctype html") or "<html" in head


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
    """Perform an HTTP request and return a metadata header + extracted body."""
    session = _get_session()
    merged_headers = dict(DEFAULT_HEADERS)
    if headers:
        merged_headers.update(headers)

    _throttle(url)

    try:
        resp = session.request(
            method.upper(),
            url,
            headers=merged_headers,
            data=data,
            json=json,
            proxies=_proxies_for(proxy),
            timeout=timeout,
            allow_redirects=True,
        )
    except Exception as exc:  # network / TLS / proxy failure
        return f"ERROR: {method.upper()} {url} failed: {type(exc).__name__}: {exc}"

    content_type = resp.headers.get("content-type", "")
    try:
        text = resp.text
    except Exception:
        text = ""

    body = _truncate(_extract(text, content_type, extract, resp.url))

    meta = (
        f"[{method.upper()}] {url}\n"
        f"status: {resp.status_code}  final-url: {resp.url}\n"
        f"content-type: {content_type or 'unknown'}  bytes: {len(resp.content)}  "
        f"impersonate: {IMPERSONATE}  proxy: {'yes' if _proxies_for(proxy) else 'no'}\n"
        f"{'-' * 60}\n"
    )
    return meta + body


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
    ) -> str:
        """Fetch a URL with an HTTP GET request, disguised as real Chrome.

        Use this to read/browse web pages and APIs. Cookies persist across calls
        within a session, so multi-step navigation (consent pages, search then
        product page, etc.) works naturally.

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
        """
        return _do_request(
            "GET", url, extract=extract, headers=headers, proxy=proxy, timeout=timeout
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

        Provide EITHER `data` (form-encoded) OR `json` (JSON body).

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
            f"max_chars: {MAX_CHARS}   per_host_delay: {PER_HOST_DELAY}s",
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
