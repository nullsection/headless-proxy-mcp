#!/usr/bin/env python3
"""Live smoke test: drive the real server against AliExpress.

Unlike the hermetic unit tests (tests/test_proxy_browser.py), this hits the
network for real — it exercises the full curl_cffi Chrome-impersonation path,
the retry loop, the streamed byte cap, and the HTML->markdown extraction against
a genuinely anti-bot-defended site.

Requires the runtime deps to be installed (curl_cffi, trafilatura, bs4,
markdownify) — i.e. run it from the same env the MCP server runs in:

    python tests/smoke_aliexpress.py
    python tests/smoke_aliexpress.py "moza r9 wheelbase"     # custom query
    python tests/smoke_aliexpress.py --raw "moza ks wheel"    # raw HTML instead

Exit code 0 = a real HTTP response came back (regardless of how many products
AliExpress chose to show a headless client); non-zero = the request errored.
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import quote_plus

# Import the server module from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import proxy_browser_server as pbs  # noqa: E402


def search_url(query: str) -> str:
    """AliExpress keyword search, sorted cheapest-first."""
    slug = quote_plus(query).replace("+", "-")
    return f"https://www.aliexpress.com/w/wholesale-{slug}.html?SortType=price_asc"


def run(query: str, extract: str = "auto") -> int:
    url = search_url(query)
    print(f"Smoke test → {url}\n", file=sys.stderr)

    out = pbs._do_request("GET", url, extract=extract)
    print(out)

    first_line = out.splitlines()[0] if out else ""
    if out.startswith("ERROR:"):
        print(f"\nSMOKE FAIL: request errored — {first_line}", file=sys.stderr)
        return 1

    hit = "moza" in out.lower()
    print(
        f"\nSMOKE {'OK' if hit else 'SOFT-OK'}: response received"
        f"{' and mentions MOZA' if hit else ' (no MOZA text — likely a JS/anti-bot wall)'}",
        file=sys.stderr,
    )
    return 0


def main(argv: list[str]) -> int:
    extract = "auto"
    args = list(argv)
    if args and args[0] == "--raw":
        extract = "raw"
        args = args[1:]
    query = " ".join(args) if args else "moza racing steering wheel"
    return run(query, extract=extract)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
