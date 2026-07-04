"""Test bootstrap: make proxy_browser_server importable without its heavy native
dependencies, and provide shared fakes/fixtures.

`curl_cffi` ships a bundled libcurl and `mcp` pulls a large stack; neither is
needed to exercise the server's logic. We inject lightweight stand-ins into
`sys.modules` *before* importing the module so the top-level
`from curl_cffi import requests` succeeds on any machine.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

# Make the project root importable (tests/ lives one level down).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# --- Stub curl_cffi so `import proxy_browser_server` works without the real lib --
_fake_curl = types.ModuleType("curl_cffi")
_fake_curl_requests = types.ModuleType("curl_cffi.requests")


class _DummySession:  # only referenced by _get_session(); tests monkeypatch that.
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    def close(self):  # pragma: no cover - trivial
        pass


_fake_curl_requests.Session = _DummySession
_fake_curl.requests = _fake_curl_requests
sys.modules.setdefault("curl_cffi", _fake_curl)
sys.modules.setdefault("curl_cffi.requests", _fake_curl_requests)


# --- Fakes shared across tests ------------------------------------------------

class FakeResponse:
    """Minimal stand-in for a streamed curl_cffi response."""

    def __init__(self, status_code=200, headers=None, body=b"", url="https://ex/"):
        self.status_code = status_code
        # curl_cffi header lookups in the module are all lowercase.
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = body
        self.url = url
        self.closed = False

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    """Returns queued responses (or raises queued exceptions) per request()."""

    def __init__(self, queue):
        self._queue = list(queue)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        item = self._queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):  # pragma: no cover - trivial
        pass


@pytest.fixture
def pbs():
    """Freshly-importable module with global state reset between tests."""
    import proxy_browser_server as module

    module._session = None
    module._last_host_hit = {}
    # Timing behavior (throttle/jitter) is tested explicitly; disable it by
    # default so logic tests stay deterministic and fast.
    module.PER_HOST_DELAY = 0.0
    module.REQUEST_JITTER_MIN = 0.0
    module.REQUEST_JITTER_MAX = 0.0
    return module


@pytest.fixture
def no_sleep(monkeypatch):
    """Neutralize time.sleep and record the durations requested."""
    import proxy_browser_server as module

    slept = []
    monkeypatch.setattr(module.time, "sleep", lambda s: slept.append(s))
    return slept
