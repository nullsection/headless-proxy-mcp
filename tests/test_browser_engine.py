"""Hermetic tests for browser_engine — no real browser is launched.

A fake Playwright object (matching the sync API surface we use) is injected so
every branch of the render logic is exercised offline: engine selection,
launch/context options, stealth injection, waits, proxy, errors, and — crucially
— that render_page works when called from inside an asyncio event loop.
"""

from __future__ import annotations

import asyncio
import os
import sys
import types

import pytest

import browser_engine as be


# ---------------------------------------------------------------------------
# Fake Playwright sync API
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status):
        self.status = status


class _FakeKeyboard:
    def __init__(self, rec):
        self._rec = rec

    def press(self, key):
        self._rec.setdefault("keys", []).append(key)


class _FakeMouse:
    def __init__(self, rec):
        self._rec = rec

    def wheel(self, dx, dy):
        self._rec.setdefault("wheel", []).append((dx, dy))

    def move(self, x, y):
        self._rec.setdefault("move", []).append((x, y))


class _FakePage:
    def __init__(self, rec, html, status, final_url):
        self._rec, self._html, self._status, self._final = rec, html, status, final_url
        self.url = final_url or ""
        self.keyboard = _FakeKeyboard(rec)
        self.mouse = _FakeMouse(rec)

    def goto(self, url, wait_until=None, timeout=None):
        self._rec.setdefault("gotos", []).append(url)
        self._rec["goto"] = {"url": url, "wait_until": wait_until, "timeout": timeout}
        if self._final is None:
            self.url = url
        if self._rec.get("goto_raises"):
            raise self._rec["goto_raises"]
        return None if self._rec.get("no_response") else _FakeResp(self._status)

    def wait_for_selector(self, selector, timeout=None):
        self._rec["wait_selector"] = {"selector": selector, "timeout": timeout}

    def wait_for_timeout(self, ms):
        self._rec.setdefault("waits", []).append(ms)

    def evaluate(self, expr):
        return self._rec.get(
            "ua",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) HeadlessChrome/131.0.0.0 Safari/537.36",
        )

    def content(self):
        return self._html


class _FakeContext:
    def __init__(self, rec, page):
        self._rec, self._page = rec, page
        self.pages = []  # empty -> code calls new_page()

    def add_init_script(self, js):
        self._rec["init_script"] = js

    def new_page(self):
        return self._page

    def close(self):
        self._rec["context_closed"] = True


class _FakeBrowser:
    def __init__(self, rec, context):
        self._rec, self._context = rec, context

    def new_context(self, **kwargs):
        self._rec["context_kwargs"] = kwargs
        return self._context

    def close(self):
        self._rec["browser_closed"] = True


class _FakeChromium:
    def __init__(self, rec, browser):
        self._rec, self._browser = rec, browser

    def launch(self, **kwargs):
        self._rec["launch_kwargs"] = kwargs
        return self._browser

    def launch_persistent_context(self, user_data_dir, **kwargs):
        self._rec["persistent_dir"] = user_data_dir
        self._rec["persistent_kwargs"] = kwargs
        return self._browser._context


class _FakeCM:
    def __init__(self, pw):
        self._pw = pw

    def __enter__(self):
        return self._pw

    def __exit__(self, *exc):
        return False


def make_fake_sync_playwright(rec, html="<html>rendered</html>", status=200, final_url=None):
    page = _FakePage(rec, html, status, final_url)
    ctx = _FakeContext(rec, page)
    browser = _FakeBrowser(rec, ctx)
    chromium = _FakeChromium(rec, browser)
    pw = types.SimpleNamespace(chromium=chromium)
    return lambda: _FakeCM(pw)


def use_fake_engine(monkeypatch, name="patchright", needs_stealth=False, rec=None, **kw):
    rec = {} if rec is None else rec
    engine = be._Engine(make_fake_sync_playwright(rec, **kw), name, needs_stealth)
    monkeypatch.setattr(be, "_select_engine", lambda: engine)
    return rec


# ---------------------------------------------------------------------------
# render_page — happy paths
# ---------------------------------------------------------------------------

def test_render_page_returns_result(monkeypatch):
    use_fake_engine(monkeypatch, name="patchright",
                    html="<html>hi</html>", status=200, final_url="https://final/")
    res = be.render_page("https://x/")
    assert res == be.RenderResult(200, "https://final/", "<html>hi</html>", "patchright")


def test_render_page_sets_launch_and_context_opts(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/")
    launch = rec["launch_kwargs"]
    assert launch["headless"] is True
    assert "--disable-blink-features=AutomationControlled" in launch["args"]
    ctx = rec["context_kwargs"]
    assert ctx["locale"] == be.RENDER_LOCALE
    assert ctx["timezone_id"] == be.RENDER_TIMEZONE
    assert ctx["viewport"] == {"width": 1280, "height": 800}
    assert "Accept-Language" in ctx["extra_http_headers"]
    assert rec["browser_closed"] and rec["context_closed"]


def test_render_page_passes_proxy(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/", proxy="http://p:8000")
    assert rec["launch_kwargs"]["proxy"] == {"server": "http://p:8000"}


def test_render_page_no_proxy_key_when_absent(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/")
    assert "proxy" not in rec["launch_kwargs"]


def test_render_page_channel_from_env(monkeypatch):
    monkeypatch.setattr(be, "RENDER_CHANNEL", "chrome")
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/")
    assert rec["launch_kwargs"]["channel"] == "chrome"


def test_render_page_wait_selector(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/", wait_selector=".product-card")
    assert rec["wait_selector"]["selector"] == ".product-card"


def test_render_page_wait_ms(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/", wait_ms=500)
    assert 500 in rec["waits"]


def test_render_page_user_agent(monkeypatch):
    monkeypatch.setattr(be, "RENDER_UA", "")
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/", user_agent="Custom UA")
    assert rec["context_kwargs"]["user_agent"] == "Custom UA"


def test_render_page_strips_headless_from_probed_ua(monkeypatch):
    monkeypatch.setattr(be, "RENDER_UA", "")
    rec = use_fake_engine(monkeypatch)  # fake evaluate() returns a HeadlessChrome UA
    be.render_page("https://x/")
    ua = rec["context_kwargs"]["user_agent"]
    assert "Headless" not in ua
    assert "Chrome/131.0.0.0" in ua


def test_render_page_prefers_render_ua_env(monkeypatch):
    monkeypatch.setattr(be, "RENDER_UA", "Fixed/1.0")
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/")
    assert rec["context_kwargs"]["user_agent"] == "Fixed/1.0"


def test_sanitize_ua():
    assert "Headless" not in be._sanitize_ua("x HeadlessChrome/1 y")
    assert be._sanitize_ua("plain Chrome") == "plain Chrome"


def test_render_page_final_url_defaults_to_requested(monkeypatch):
    use_fake_engine(monkeypatch, final_url=None)
    res = be.render_page("https://x/page")
    assert res.url == "https://x/page"


def test_render_page_status_zero_when_no_response(monkeypatch):
    use_fake_engine(monkeypatch, rec={"no_response": True})
    res = be.render_page("https://x/")
    assert res.status == 0


# ---------------------------------------------------------------------------
# Interaction: press keys, scroll, organic warm-up navigation
# ---------------------------------------------------------------------------

def test_render_page_presses_keys(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/", press=["Escape", "Escape"])
    assert rec["keys"] == ["Escape", "Escape"]


def test_render_page_scrolls(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/", scrolls=3)
    assert len(rec.get("wheel", [])) == 3


def test_render_page_warm_navigation_order(monkeypatch):
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://target/", warm=["https://home/", "https://cat/"])
    assert rec["gotos"] == ["https://home/", "https://cat/", "https://target/"]


def test_launch_args_includes_extra(monkeypatch):
    monkeypatch.setattr(be, "RENDER_EXTRA_ARGS", "--use-angle=d3d11,--mute-audio")
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/")
    args = rec["launch_kwargs"]["args"]
    assert "--use-angle=d3d11" in args and "--mute-audio" in args


# ---------------------------------------------------------------------------
# Persistent profile (the PerimeterX-bypass mode)
# ---------------------------------------------------------------------------

def test_render_page_persistent_context(monkeypatch):
    monkeypatch.setattr(be, "RENDER_UA", "")
    rec = use_fake_engine(monkeypatch)  # fake evaluate() returns HeadlessChrome UA
    be.render_page("https://x/", user_data_dir="C:/profiles/carsales")
    assert rec["persistent_dir"] == "C:/profiles/carsales"
    pk = rec["persistent_kwargs"]
    assert pk["locale"] == be.RENDER_LOCALE            # context opts merged in
    assert "Headless" not in pk["user_agent"]          # probed UA, tell stripped
    assert rec["context_closed"] is True                # persists the profile


def test_render_page_uses_user_data_dir_env(monkeypatch):
    monkeypatch.setattr(be, "RENDER_USER_DATA_DIR", "C:/envprofile")
    monkeypatch.setattr(be, "RENDER_UA", "UA/1")
    rec = use_fake_engine(monkeypatch)
    be.render_page("https://x/")
    assert rec["persistent_dir"] == "C:/envprofile"
    assert rec["persistent_kwargs"]["user_agent"] == "UA/1"  # RENDER_UA, no probe


# ---------------------------------------------------------------------------
# Stealth injection
# ---------------------------------------------------------------------------

def test_vanilla_playwright_gets_stealth_script(monkeypatch):
    rec = use_fake_engine(monkeypatch, name="playwright", needs_stealth=True)
    be.render_page("https://x/")
    assert "navigator" in rec["init_script"]
    assert "webdriver" in rec["init_script"]


def test_patchright_skips_stealth_script(monkeypatch):
    rec = use_fake_engine(monkeypatch, name="patchright", needs_stealth=False)
    be.render_page("https://x/")
    assert "init_script" not in rec


# ---------------------------------------------------------------------------
# asyncio safety — the whole reason we use a worker thread
# ---------------------------------------------------------------------------

def test_render_page_works_inside_event_loop(monkeypatch):
    use_fake_engine(monkeypatch, html="<html>async-ok</html>")

    async def main():
        return be.render_page("https://x/")

    res = asyncio.run(main())
    assert res.html == "<html>async-ok</html>"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

def test_render_page_propagates_navigation_error(monkeypatch):
    use_fake_engine(monkeypatch, rec={"goto_raises": RuntimeError("nav boom")})
    with pytest.raises(be.RenderError) as exc:
        be.render_page("https://x/")
    assert "nav boom" in str(exc.value)


def test_render_page_raises_unavailable(monkeypatch):
    def _boom():
        raise be.RenderUnavailable("nope")

    monkeypatch.setattr(be, "_select_engine", _boom)
    with pytest.raises(be.RenderUnavailable):
        be.render_page("https://x/")


# ---------------------------------------------------------------------------
# Engine selection + helpers
# ---------------------------------------------------------------------------

def _inject(monkeypatch, pkg, sync_playwright):
    """Inject (or block, if sync_playwright is None) a fake engine package."""
    if sync_playwright is None:
        monkeypatch.setitem(sys.modules, pkg, None)
        monkeypatch.setitem(sys.modules, pkg + ".sync_api", None)
        return
    parent = types.ModuleType(pkg)
    sub = types.ModuleType(pkg + ".sync_api")
    sub.sync_playwright = sync_playwright
    parent.sync_api = sub
    monkeypatch.setitem(sys.modules, pkg, parent)
    monkeypatch.setitem(sys.modules, pkg + ".sync_api", sub)


def test_select_engine_prefers_patchright(monkeypatch):
    _inject(monkeypatch, "patchright", lambda: None)
    _inject(monkeypatch, "playwright", lambda: None)
    engine = be._select_engine()
    assert engine.name == "patchright"
    assert engine.needs_stealth is False


def test_select_engine_falls_back_to_playwright(monkeypatch):
    _inject(monkeypatch, "patchright", None)  # block patchright
    _inject(monkeypatch, "playwright", lambda: None)
    engine = be._select_engine()
    assert engine.name == "playwright"
    assert engine.needs_stealth is True


def test_select_engine_unavailable(monkeypatch):
    _inject(monkeypatch, "patchright", None)
    _inject(monkeypatch, "playwright", None)
    with pytest.raises(be.RenderUnavailable):
        be._select_engine()
    assert be.engine_available() is False
    assert be.engine_name() is None


def test_engine_available_and_name_when_present(monkeypatch):
    _inject(monkeypatch, "patchright", lambda: None)
    assert be.engine_available() is True
    assert be.engine_name() == "patchright"


@pytest.mark.parametrize(
    "spec,expected",
    [
        ("1920x1080", {"width": 1920, "height": 1080}),
        ("800X600", {"width": 800, "height": 600}),
        ("garbage", {"width": 1280, "height": 800}),
        ("", {"width": 1280, "height": 800}),
    ],
)
def test_parse_viewport(spec, expected):
    assert be._parse_viewport(spec) == expected


# --- live render (opt-in; needs a real browser installed) --------------------

@pytest.mark.skipif(
    os.environ.get("RUN_RENDER") != "1" or not be.engine_available(),
    reason="live browser render; set RUN_RENDER=1 with patchright+chromium installed",
)
def test_live_render_executes_js_and_returns_html():
    res = be.render_page("https://example.com/", timeout=45)
    assert res.status == 200
    assert "Example Domain" in res.html
    assert res.engine in ("patchright", "playwright")
