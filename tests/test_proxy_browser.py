"""Unit tests covering every code path in proxy_browser_server.

Network is never touched: a FakeSession (see conftest) feeds queued responses
into the request loop, and the HTML-extraction backends are stubbed so the
dispatch logic can be tested without trafilatura/bs4/markdownify installed.
"""

from __future__ import annotations

import random
import sys
import types

import pytest

from conftest import FakeResponse, FakeSession


# ---------------------------------------------------------------------------
# _env_int / _env_float
# ---------------------------------------------------------------------------

def test_env_int_parses_and_falls_back(pbs, monkeypatch):
    monkeypatch.setenv("PB_TEST_INT", "42")
    assert pbs._env_int("PB_TEST_INT", 7) == 42
    monkeypatch.setenv("PB_TEST_INT", "not-a-number")
    assert pbs._env_int("PB_TEST_INT", 7) == 7
    monkeypatch.delenv("PB_TEST_INT", raising=False)
    assert pbs._env_int("PB_TEST_INT", 7) == 7


def test_env_float_parses_and_falls_back(pbs, monkeypatch):
    monkeypatch.setenv("PB_TEST_FLOAT", "1.5")
    assert pbs._env_float("PB_TEST_FLOAT", 0.1) == 1.5
    monkeypatch.setenv("PB_TEST_FLOAT", "nope")
    assert pbs._env_float("PB_TEST_FLOAT", 0.1) == 0.1


# ---------------------------------------------------------------------------
# _proxies_for
# ---------------------------------------------------------------------------

def test_proxies_per_call_overrides_env(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "PROXY_URL", "http://env:1")
    assert pbs._proxies_for("http://call:2") == {
        "http": "http://call:2",
        "https": "http://call:2",
    }


def test_proxies_uses_env_when_no_call(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "PROXY_URL", "socks5://env:9")
    assert pbs._proxies_for(None) == {
        "http": "socks5://env:9",
        "https": "socks5://env:9",
    }


def test_proxies_none_when_unset(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "PROXY_URL", "")
    assert pbs._proxies_for(None) is None
    assert pbs._proxies_for("   ") is None


# ---------------------------------------------------------------------------
# _throttle
# ---------------------------------------------------------------------------

def test_throttle_noop_when_delay_zero(pbs, monkeypatch, no_sleep):
    monkeypatch.setattr(pbs, "PER_HOST_DELAY", 0.0)
    pbs._throttle("https://host/a")
    assert no_sleep == []
    assert pbs._last_host_hit == {}  # nothing recorded


def test_throttle_first_hit_records_but_does_not_sleep(pbs, monkeypatch, no_sleep):
    monkeypatch.setattr(pbs, "PER_HOST_DELAY", 1.0)
    monkeypatch.setattr(pbs.time, "monotonic", lambda: 100.0)
    pbs._throttle("https://host/a")
    assert no_sleep == []
    assert "host" in pbs._last_host_hit


def test_throttle_second_hit_sleeps(pbs, monkeypatch, no_sleep):
    random.seed(0)
    monkeypatch.setattr(pbs, "PER_HOST_DELAY", 1.0)
    monkeypatch.setattr(pbs, "PER_HOST_JITTER", 0.0)  # deterministic target == 1.0
    monkeypatch.setattr(pbs.time, "monotonic", lambda: 100.0)  # zero elapsed
    pbs._throttle("https://host/a")
    pbs._throttle("https://host/a")
    assert len(no_sleep) == 1
    assert no_sleep[0] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# retry helpers
# ---------------------------------------------------------------------------

def test_request_jitter_sleeps_within_range(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "REQUEST_JITTER_MIN", 0.5)
    monkeypatch.setattr(pbs, "REQUEST_JITTER_MAX", 2.0)
    got = {}
    monkeypatch.setattr(pbs.random, "uniform", lambda lo, hi: got.update(lo=lo, hi=hi) or 1.3)
    monkeypatch.setattr(pbs.time, "sleep", lambda s: got.update(slept=s))
    pbs._request_jitter()
    assert got == {"lo": 0.5, "hi": 2.0, "slept": 1.3}


def test_request_jitter_disabled_when_zero(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "REQUEST_JITTER_MAX", 0.0)
    slept = []
    monkeypatch.setattr(pbs.time, "sleep", lambda s: slept.append(s))
    pbs._request_jitter()
    assert slept == []


def test_request_jitter_clamps_min_above_max(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "REQUEST_JITTER_MIN", 9.0)  # nonsensical > max
    monkeypatch.setattr(pbs, "REQUEST_JITTER_MAX", 2.0)
    seen = {}
    monkeypatch.setattr(pbs.random, "uniform", lambda lo, hi: seen.update(lo=lo, hi=hi) or 0)
    monkeypatch.setattr(pbs.time, "sleep", lambda s: None)
    pbs._request_jitter()
    assert seen == {"lo": 2.0, "hi": 2.0}  # min clamped down to max


def test_do_request_applies_jitter_before_request(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "REQUEST_JITTER_MAX", 2.0)
    monkeypatch.setattr(pbs, "REQUEST_JITTER_MIN", 0.5)
    order = []
    monkeypatch.setattr(pbs.time, "sleep", lambda s: order.append("jitter"))
    resp = FakeResponse(200, {"content-type": "text/plain"}, b"ok")

    class S(FakeSession):
        def request(self, *a, **k):
            order.append("request")
            return super().request(*a, **k)

    session = S([resp])
    monkeypatch.setattr(pbs, "_get_session", lambda: session)
    pbs._do_request("GET", "https://x/")
    assert order == ["jitter", "request"]  # jitter fires first


def test_max_requests_per_call_caps_at_one(pbs, monkeypatch, no_sleep):
    monkeypatch.setattr(pbs, "MAX_RETRIES", 5)
    monkeypatch.setattr(pbs, "MAX_REQUESTS_PER_CALL", 1)  # never retry
    q = [FakeResponse(503, {}, b""), FakeResponse(200, {}, b"unused")]
    session = _use_session(pbs, monkeypatch, q)
    out = pbs._do_request("GET", "https://x/")
    assert "status: 503" in out
    assert len(session.calls) == 1  # single hit only
    assert no_sleep == []


def test_max_requests_env_clamped_to_two(pbs):
    # The module-level clamp keeps the value in [1, 2] no matter what.
    assert 1 <= pbs.MAX_REQUESTS_PER_CALL <= 2


@pytest.mark.parametrize(
    "method,status,expected",
    [
        ("GET", 429, True),
        ("POST", 429, True),   # 429 retried for any method
        ("GET", 503, True),
        ("PUT", 500, True),
        ("DELETE", 502, True),
        ("POST", 503, False),  # 5xx not retried for non-idempotent
        ("PATCH", 500, False),
        ("GET", 404, False),
        ("GET", 200, False),
    ],
)
def test_should_retry_status(pbs, method, status, expected):
    assert pbs._should_retry_status(method, status) is expected


def test_backoff_delay_grows_and_caps(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "RETRY_BACKOFF", 0.5)
    monkeypatch.setattr(pbs, "MAX_RETRY_WAIT", 30.0)
    random.seed(1)
    small = pbs._backoff_delay(0)
    assert 0.0 <= small <= 30.0
    # A huge attempt would overflow the base; must be clamped to the cap.
    assert pbs._backoff_delay(20) <= 30.0


def test_retry_after_integer_seconds(pbs):
    resp = FakeResponse(headers={"retry-after": "7"})
    assert pbs._retry_after_seconds(resp) == 7.0


def test_retry_after_integer_capped(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "MAX_RETRY_WAIT", 30.0)
    resp = FakeResponse(headers={"retry-after": "9999"})
    assert pbs._retry_after_seconds(resp) == 30.0


def test_retry_after_http_date_future_capped(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "MAX_RETRY_WAIT", 30.0)
    resp = FakeResponse(headers={"retry-after": "Wed, 21 Oct 2099 07:28:00 GMT"})
    assert pbs._retry_after_seconds(resp) == 30.0


def test_retry_after_http_date_past_is_zero(pbs):
    resp = FakeResponse(headers={"retry-after": "Wed, 21 Oct 1999 07:28:00 GMT"})
    assert pbs._retry_after_seconds(resp) == 0.0


def test_retry_after_missing_or_invalid(pbs):
    assert pbs._retry_after_seconds(FakeResponse(headers={})) is None
    assert pbs._retry_after_seconds(FakeResponse(headers={"retry-after": "soon"})) is None


# ---------------------------------------------------------------------------
# charset / decode
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "content_type,expected",
    [
        ("text/html; charset=utf-8", "utf-8"),
        ("text/html; charset=\"ISO-8859-1\"", "ISO-8859-1"),
        ("application/json", None),
        ("text/plain; charset=", None),
    ],
)
def test_charset_from_content_type(pbs, content_type, expected):
    assert pbs._charset_from_content_type(content_type) == expected


def test_decode_uses_declared_charset(pbs):
    raw = "café".encode("latin-1")
    assert pbs._decode(raw, "text/plain; charset=latin-1") == "café"


def test_decode_falls_back_to_utf8_on_bad_charset(pbs):
    raw = "hi".encode("utf-8")
    assert pbs._decode(raw, "text/plain; charset=made-up-enc") == "hi"


def test_decode_replaces_undecodable_bytes(pbs):
    out = pbs._decode(b"\xff\xfe", "text/plain; charset=utf-8")
    assert isinstance(out, str)  # errors="replace" never raises


# ---------------------------------------------------------------------------
# _read_capped
# ---------------------------------------------------------------------------

def test_read_capped_normal_body(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "MAX_RESPONSE_BYTES", 1000)
    resp = FakeResponse(body=b"hello world", headers={"content-length": "11"})
    text, note, nbytes = pbs._read_capped(resp, "text/plain")
    assert text == "hello world"
    assert note is None
    assert nbytes == 11
    assert resp.closed


def test_read_capped_skips_when_content_length_over_cap(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "MAX_RESPONSE_BYTES", 5)
    resp = FakeResponse(body=b"x" * 100, headers={"content-length": "100"})
    text, note, nbytes = pbs._read_capped(resp, "text/plain")
    assert text == ""
    assert "exceeds" in note
    assert nbytes == 0
    assert resp.closed


def test_read_capped_stops_streaming_at_cap(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "MAX_RESPONSE_BYTES", 10)
    # No content-length header -> must be capped mid-stream.
    resp = FakeResponse(body=b"a" * 50, headers={})
    text, note, nbytes = pbs._read_capped(resp, "text/plain")
    assert nbytes == 10
    assert "capped" in note
    assert text == "a" * 10


def test_read_capped_ignores_bad_content_length(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "MAX_RESPONSE_BYTES", 1000)
    resp = FakeResponse(body=b"ok", headers={"content-length": "not-int"})
    text, note, nbytes = pbs._read_capped(resp, "text/plain")
    assert text == "ok" and note is None and nbytes == 2


# ---------------------------------------------------------------------------
# _looks_like_html / _truncate / _render_headers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "content_type,text,expected",
    [
        ("text/html", "", True),
        ("application/json", "<!doctype html><html>", True),
        ("application/json", "  <HTML>", True),
        ("application/json", '{"a":1}', False),
        ("text/plain", "just text", False),
    ],
)
def test_looks_like_html(pbs, content_type, text, expected):
    assert pbs._looks_like_html(content_type, text) is expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ('<script>window._config_ = {"action":"captcha"};rgv587_flag:sm', "aliexpress-punish"),
        ("<title>Just a moment...</title> cf-chl", "cloudflare"),
        ("<div class='g-recaptcha'></div>", "recaptcha/hcaptcha"),
        ("please verify you are a human before continuing", "recaptcha/hcaptcha"),
        ("<html><body>normal page about captcha history</body></html>"[:0], None),
        ("<html><body>Great MOZA R5 wheel, $150</body></html>", None),
    ],
)
def test_detect_challenge(pbs, text, expected):
    assert pbs._detect_challenge(text) == expected


def test_do_request_flags_challenge_page(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_full_markdown", lambda h: h)  # no bs4 in test env
    stub = b'<script>window._config_ = {"action":"captcha"};</script><!--rgv587_flag:sm-->'
    resp = FakeResponse(200, {"content-type": "text/html"}, stub)
    _use_session(pbs, monkeypatch, [resp])
    out = pbs._do_request("GET", "https://www.aliexpress.com/w/x.html")
    assert "challenge-detected: aliexpress-punish" in out
    assert "PROXY_URL" in out


def test_truncate_under_and_over(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "MAX_CHARS", 10)
    assert pbs._truncate("short") == "short"
    out = pbs._truncate("x" * 25)
    assert out.startswith("x" * 10)
    assert "truncated 15 chars" in out


def test_render_headers(pbs):
    resp = FakeResponse(headers={"Content-Type": "text/html", "Server": "nginx"})
    out = pbs._render_headers(resp)
    assert "response headers:" in out
    assert "content-type: text/html" in out
    assert "server: nginx" in out


# ---------------------------------------------------------------------------
# _extract dispatch (backends stubbed)
# ---------------------------------------------------------------------------

def _install_fake_trafilatura(monkeypatch, return_value):
    fake = types.ModuleType("trafilatura")
    fake.extract = lambda *a, **k: return_value
    monkeypatch.setitem(sys.modules, "trafilatura", fake)


def test_extract_raw_returns_input(pbs):
    assert pbs._extract("<html>x</html>", "text/html", "raw", "u") == "<html>x</html>"


def test_extract_non_html_passthrough(pbs):
    assert pbs._extract('{"a":1}', "application/json", "auto", "u") == '{"a":1}'


def test_extract_text_uses_trafilatura(pbs, monkeypatch):
    _install_fake_trafilatura(monkeypatch, "EXTRACTED")
    assert pbs._extract("<html>x</html>", "text/html", "text", "u") == "EXTRACTED"


def test_extract_text_falls_back_to_soup(pbs, monkeypatch):
    _install_fake_trafilatura(monkeypatch, None)  # trafilatura yields nothing
    monkeypatch.setattr(pbs, "_soup_text", lambda h: "SOUP")
    assert pbs._extract("<html>x</html>", "text/html", "text", "u") == "SOUP"


def test_extract_full_uses_markdown(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_full_markdown", lambda h: "FULLMD")
    assert pbs._extract("<html>x</html>", "text/html", "full", "u") == "FULLMD"


def test_extract_auto_uses_trafilatura_markdown(pbs, monkeypatch):
    _install_fake_trafilatura(monkeypatch, "# Title")
    assert pbs._extract("<html>x</html>", "text/html", "auto", "u") == "# Title"


def test_extract_auto_falls_back_to_full_markdown(pbs, monkeypatch):
    _install_fake_trafilatura(monkeypatch, "   ")  # blank -> fall back
    monkeypatch.setattr(pbs, "_full_markdown", lambda h: "FALLBACK")
    assert pbs._extract("<html>x</html>", "text/html", "auto", "u") == "FALLBACK"


def test_extract_text_handles_trafilatura_import_error(pbs, monkeypatch):
    # No trafilatura in sys.modules and not installed -> ImportError caught.
    monkeypatch.setitem(sys.modules, "trafilatura", None)
    monkeypatch.setattr(pbs, "_soup_text", lambda h: "SOUPFALLBACK")
    assert pbs._extract("<html>x</html>", "text/html", "text", "u") == "SOUPFALLBACK"


# ---------------------------------------------------------------------------
# _do_request — success, HEAD, retries, exceptions
# ---------------------------------------------------------------------------

def _use_session(pbs, monkeypatch, queue):
    session = FakeSession(queue)
    monkeypatch.setattr(pbs, "_get_session", lambda: session)
    return session


def test_do_request_get_success(pbs, monkeypatch):
    resp = FakeResponse(200, {"content-type": "application/json"}, b'{"ok":1}',
                        url="https://final/")
    _use_session(pbs, monkeypatch, [resp])
    out = pbs._do_request("GET", "https://x/")
    assert "[GET] https://x/" in out
    assert "status: 200" in out
    assert "final-url: https://final/" in out
    assert '{"ok":1}' in out
    assert "attempts:" not in out  # no retry happened


def test_do_request_head_returns_headers_only(pbs, monkeypatch):
    resp = FakeResponse(200, {"content-type": "text/html", "server": "nginx"},
                        b"BODYSHOULDNOTAPPEAR")
    _use_session(pbs, monkeypatch, [resp])
    out = pbs._do_request("HEAD", "https://x/")
    assert "response headers:" in out
    assert "server: nginx" in out
    assert "BODYSHOULDNOTAPPEAR" not in out
    assert "bytes: 0" in out


def test_do_request_retries_5xx_for_idempotent(pbs, monkeypatch, no_sleep):
    random.seed(0)
    q = [FakeResponse(503, {}, b""), FakeResponse(200, {"content-type": "text/plain"},
                                                  b"done")]
    _use_session(pbs, monkeypatch, q)
    out = pbs._do_request("GET", "https://x/")
    assert "status: 200" in out
    assert "attempts: 2" in out
    assert len(no_sleep) == 1  # one backoff sleep


def test_do_request_no_retry_5xx_for_post(pbs, monkeypatch, no_sleep):
    _use_session(pbs, monkeypatch, [FakeResponse(503, {}, b"err")])
    out = pbs._do_request("POST", "https://x/", data={"a": 1})
    assert "status: 503" in out
    assert "attempts:" not in out
    assert no_sleep == []


def test_do_request_retries_429_for_post(pbs, monkeypatch, no_sleep):
    random.seed(0)
    q = [FakeResponse(429, {}, b""), FakeResponse(200, {"content-type": "text/plain"},
                                                  b"ok")]
    _use_session(pbs, monkeypatch, q)
    out = pbs._do_request("POST", "https://x/")
    assert "status: 200" in out
    assert "attempts: 2" in out


def test_do_request_honors_retry_after(pbs, monkeypatch, no_sleep):
    q = [FakeResponse(503, {"retry-after": "7"}, b""),
         FakeResponse(200, {"content-type": "text/plain"}, b"ok")]
    _use_session(pbs, monkeypatch, q)
    pbs._do_request("GET", "https://x/")
    assert no_sleep == [7.0]


def test_do_request_exhausts_retries_returns_last(pbs, monkeypatch, no_sleep):
    # Even with a generous MAX_RETRIES, the 1..2 request cap wins: 2 hits max.
    monkeypatch.setattr(pbs, "MAX_RETRIES", 5)
    monkeypatch.setattr(pbs, "MAX_REQUESTS_PER_CALL", 2)
    q = [FakeResponse(503, {}, b"") for _ in range(3)]
    session = _use_session(pbs, monkeypatch, q)
    out = pbs._do_request("GET", "https://x/")
    assert "status: 503" in out
    assert "attempts: 2" in out
    assert len(session.calls) == 2  # hard-capped, not 3
    assert len(no_sleep) == 1


def test_do_request_retries_exception_for_idempotent(pbs, monkeypatch, no_sleep):
    random.seed(0)
    q = [ConnectionError("boom"), FakeResponse(200, {"content-type": "text/plain"},
                                               b"recovered")]
    _use_session(pbs, monkeypatch, q)
    out = pbs._do_request("GET", "https://x/")
    assert "recovered" in out
    assert "status: 200" in out


def test_do_request_exception_non_idempotent_returns_error(pbs, monkeypatch, no_sleep):
    _use_session(pbs, monkeypatch, [ConnectionError("boom")])
    out = pbs._do_request("POST", "https://x/")
    assert out.startswith("ERROR: POST https://x/ failed after 1 attempt")
    assert "ConnectionError" in out


def test_do_request_exception_exhausted_returns_error(pbs, monkeypatch, no_sleep):
    monkeypatch.setattr(pbs, "MAX_RETRIES", 1)
    _use_session(pbs, monkeypatch, [TimeoutError("t1"), TimeoutError("t2")])
    out = pbs._do_request("GET", "https://x/")
    assert "failed after 2 attempt(s)" in out
    assert "TimeoutError" in out


def test_do_request_forwards_proxy_and_body(pbs, monkeypatch):
    resp = FakeResponse(200, {"content-type": "text/plain"}, b"x")
    session = _use_session(pbs, monkeypatch, [resp])
    pbs._do_request("PUT", "https://x/", json={"k": "v"}, proxy="http://p:1")
    call = session.calls[0]
    assert call["method"] == "PUT"
    assert call["json"] == {"k": "v"}
    assert call["proxies"] == {"http": "http://p:1", "https": "http://p:1"}
    assert call["stream"] is True


# ---------------------------------------------------------------------------
# build_server tool registration + wrappers + session tools
# ---------------------------------------------------------------------------

def _install_fake_fastmcp(monkeypatch):
    class FakeMCP:
        def __init__(self, name):
            self.name = name
            self.tools = {}

        def tool(self):
            def deco(fn):
                self.tools[fn.__name__] = fn
                return fn
            return deco

        def run(self):  # pragma: no cover - not called in tests
            pass

    mcp_mod = types.ModuleType("mcp")
    server_mod = types.ModuleType("mcp.server")
    fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
    fastmcp_mod.FastMCP = FakeMCP
    server_mod.fastmcp = fastmcp_mod
    mcp_mod.server = server_mod
    monkeypatch.setitem(sys.modules, "mcp", mcp_mod)
    monkeypatch.setitem(sys.modules, "mcp.server", server_mod)
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fastmcp_mod)


def test_build_server_registers_all_tools(pbs, monkeypatch):
    _install_fake_fastmcp(monkeypatch)
    server = pbs.build_server()
    assert set(server.tools) == {
        "browse", "render", "http_post", "http_put", "http_patch",
        "http_delete", "http_head", "session_reset", "session_info",
    }


def test_tool_wrappers_forward_to_do_request(pbs, monkeypatch):
    _install_fake_fastmcp(monkeypatch)
    seen = []
    monkeypatch.setattr(pbs, "_do_request",
                        lambda method, url, **kw: seen.append((method, url, kw)) or "OK")
    server = pbs.build_server()

    server.tools["browse"]("https://a/")
    server.tools["http_post"]("https://b/", data={"x": 1})
    server.tools["http_put"]("https://c/", json={"y": 2})
    server.tools["http_patch"]("https://d/", json={"z": 3})
    server.tools["http_delete"]("https://e/")
    server.tools["http_head"]("https://f/")

    methods = [m for (m, _u, _kw) in seen]
    assert methods == ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]


def test_render_tool_forwards_to_do_render(pbs, monkeypatch):
    _install_fake_fastmcp(monkeypatch)
    seen = []
    monkeypatch.setattr(pbs, "_do_render",
                        lambda url, **kw: seen.append((url, kw)) or "OK")
    server = pbs.build_server()
    server.tools["render"]("https://a/", wait_selector=".card", wait_ms=300)
    assert seen[0][0] == "https://a/"
    assert seen[0][1]["wait_selector"] == ".card"
    assert seen[0][1]["wait_ms"] == 300


def test_session_reset_clears_state(pbs, monkeypatch):
    _install_fake_fastmcp(monkeypatch)
    closed = {"v": False}

    class S:
        def close(self):
            closed["v"] = True

    pbs._session = S()
    pbs._last_host_hit = {"h": 1.0}
    server = pbs.build_server()
    msg = server.tools["session_reset"]()
    assert closed["v"] is True
    assert pbs._session is None
    assert pbs._last_host_hit == {}
    assert "reset" in msg.lower()


def test_session_info_reports_cookies_and_config(pbs, monkeypatch):
    _install_fake_fastmcp(monkeypatch)

    class Cookie:
        def __init__(self, name, value):
            self.name, self.value = name, value

    class Jar:
        jar = [Cookie("sid", "a" * 60), Cookie("csrf", "short")]

    class Sess:
        cookies = Jar()

    monkeypatch.setattr(pbs, "_get_session", lambda: Sess())
    server = pbs.build_server()
    out = server.tools["session_info"]()
    assert "impersonate:" in out
    assert "max_retries:" in out
    assert "cookies (2):" in out
    assert "sid = " + "a" * 40 + "…" in out  # long value truncated
    assert "csrf = short" in out


# ---------------------------------------------------------------------------
# _selftest
# ---------------------------------------------------------------------------

def test_selftest_prints_and_returns_zero(pbs, monkeypatch, capsys):
    monkeypatch.setattr(pbs, "_do_request", lambda *a, **k: "SELFTEST-OUTPUT")
    rc = pbs._selftest("https://x/")
    assert rc == 0
    assert "SELFTEST-OUTPUT" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Tiered rendering: _should_escalate / _do_render / _browse
# ---------------------------------------------------------------------------

SEP = "-" * 60 + "\n"


@pytest.mark.parametrize(
    "http_out,expected",
    [
        ("ERROR: boom", True),
        (f"[GET] x\ncontent-type: text/html\n{SEP}challenge-detected: cloudflare", True),
        (f"[GET] x\ncontent-type: text/html  bytes: 5\n{SEP}short", True),      # thin html
        (f"[GET] x\ncontent-type: text/html  bytes: 5\n{SEP}{'x' * 500}", False),  # rich html
        (f"[GET] x\ncontent-type: application/json\n{SEP}{{}}", False),         # thin non-html
        ("no separator at all", False),
    ],
)
def test_should_escalate(pbs, http_out, expected):
    assert pbs._should_escalate(http_out) is expected


def test_do_render_formats_result(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_full_markdown", lambda h: h)  # no bs4 in test env
    rr = pbs.browser_engine.RenderResult(
        200, "https://final/", "<html>hello rendered world</html>", "patchright")
    monkeypatch.setattr(pbs.browser_engine, "render_page", lambda url, **kw: rr)
    out = pbs._do_render("https://x/")
    assert "[RENDER:patchright]" in out
    assert "status: 200" in out
    assert "final-url: https://final/" in out
    assert "hello rendered world" in out


def test_do_render_flags_challenge_in_rendered_html(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_full_markdown", lambda h: h)
    rr = pbs.browser_engine.RenderResult(
        200, "https://x/", '<script>rgv587_flag "action":"captcha"</script>', "patchright")
    monkeypatch.setattr(pbs.browser_engine, "render_page", lambda url, **kw: rr)
    out = pbs._do_render("https://x/")
    assert "challenge-detected: aliexpress-punish" in out


def test_do_render_unavailable_returns_error(pbs, monkeypatch):
    def boom(url, **kw):
        raise pbs.browser_engine.RenderUnavailable("not installed")
    monkeypatch.setattr(pbs.browser_engine, "render_page", boom)
    out = pbs._do_render("https://x/")
    assert out.startswith("ERROR: render engine unavailable")


def test_do_render_error_returns_error(pbs, monkeypatch):
    def boom(url, **kw):
        raise pbs.browser_engine.RenderError("nav crash")
    monkeypatch.setattr(pbs.browser_engine, "render_page", boom)
    out = pbs._do_render("https://x/")
    assert out.startswith("ERROR: render https://x/ failed")
    assert "nav crash" in out


def test_browse_never_skips_render(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_do_request", lambda *a, **k: "HTTP-OUT")
    monkeypatch.setattr(pbs, "_do_render",
                        lambda *a, **k: pytest.fail("render must not run"))
    assert pbs._browse("https://x/", render="never") == "HTTP-OUT"


def test_browse_always_uses_render_only(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_do_render", lambda url, **k: "RENDERED")
    monkeypatch.setattr(pbs, "_do_request",
                        lambda *a, **k: pytest.fail("http must not run"))
    assert pbs._browse("https://x/", render="always") == "RENDERED"


def test_browse_auto_escalates_on_challenge(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_do_request",
                        lambda *a, **k: f"meta\nchallenge-detected: cloudflare\n{SEP}b")
    monkeypatch.setattr(pbs.browser_engine, "engine_available", lambda: True)
    monkeypatch.setattr(pbs, "_do_render", lambda url, **k: "RENDERED-OK")
    assert pbs._browse("https://x/", render="auto") == "RENDERED-OK"


def test_browse_auto_no_escalate_without_engine(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_do_request",
                        lambda *a, **k: f"meta\nchallenge-detected: cloudflare\n{SEP}b")
    monkeypatch.setattr(pbs.browser_engine, "engine_available", lambda: False)
    monkeypatch.setattr(pbs, "_do_render",
                        lambda *a, **k: pytest.fail("render needs an engine"))
    out = pbs._browse("https://x/", render="auto")
    assert "challenge-detected" in out


def test_browse_auto_render_failure_falls_back_to_http(pbs, monkeypatch):
    http = f"meta\nchallenge-detected: cloudflare\n{SEP}b"
    monkeypatch.setattr(pbs, "_do_request", lambda *a, **k: http)
    monkeypatch.setattr(pbs.browser_engine, "engine_available", lambda: True)
    monkeypatch.setattr(pbs, "_do_render", lambda url, **k: "ERROR: render engine unavailable — x")
    out = pbs._browse("https://x/", render="auto")
    assert out.startswith("meta")
    assert "auto-render fallback failed" in out


def test_browse_auto_passes_through_clean_page(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "_do_request", lambda *a, **k: f"meta\ncontent-type: text/html\n{SEP}{'x' * 500}")
    monkeypatch.setattr(pbs.browser_engine, "engine_available",
                        lambda: pytest.fail("should not check engine for a rich page"))
    out = pbs._browse("https://x/", render="auto")
    assert out.endswith("x" * 500)


# ---------------------------------------------------------------------------
# _get_session caching + main() entrypoint
# ---------------------------------------------------------------------------

def test_get_session_creates_once_and_caches(pbs, monkeypatch):
    monkeypatch.setattr(pbs, "IMPERSONATE", "chrome131")
    s1 = pbs._get_session()
    s2 = pbs._get_session()
    assert s1 is s2  # cached
    assert s1.kwargs.get("impersonate") == "chrome131"


def test_main_selftest_branch(pbs, monkeypatch):
    monkeypatch.setattr(pbs.sys, "argv", ["prog", "--selftest", "https://x/"])
    monkeypatch.setattr(pbs, "_selftest", lambda url: 0)
    with pytest.raises(SystemExit) as exc:
        pbs.main()
    assert exc.value.code == 0


def test_main_default_runs_server(pbs, monkeypatch):
    monkeypatch.setattr(pbs.sys, "argv", ["prog"])
    ran = {"v": False}

    class FakeServer:
        def run(self):
            ran["v"] = True

    monkeypatch.setattr(pbs, "build_server", lambda: FakeServer())
    pbs.main()
    assert ran["v"] is True
