"""Tests for the AliExpress smoke test.

The URL-builder and orchestration are tested hermetically (always run). The
actual live network hit is opt-in via RUN_SMOKE=1 and requires the real
curl_cffi to be installed (not the conftest stub).
"""

from __future__ import annotations

import os

import pytest

import smoke_aliexpress as smoke


def test_search_url_is_price_ascending_slug():
    url = smoke.search_url("moza racing steering wheel")
    assert url == (
        "https://www.aliexpress.com/w/"
        "wholesale-moza-racing-steering-wheel.html?SortType=price_asc"
    )


def test_run_reports_ok_on_moza_hit(monkeypatch, capsys):
    monkeypatch.setattr(smoke.pbs, "_do_request",
                        lambda *a, **k: "[GET] ...\nstatus: 200\nMOZA KS wheel $286")
    rc = smoke.run("moza ks wheel")
    assert rc == 0
    assert "SMOKE OK" in capsys.readouterr().err


def test_run_reports_soft_ok_without_moza(monkeypatch, capsys):
    monkeypatch.setattr(smoke.pbs, "_do_request",
                        lambda *a, **k: "[GET] ...\nstatus: 200\n(captcha wall)")
    rc = smoke.run("moza ks wheel")
    assert rc == 0
    assert "SOFT-OK" in capsys.readouterr().err


def test_run_reports_fail_on_error(monkeypatch, capsys):
    monkeypatch.setattr(smoke.pbs, "_do_request",
                        lambda *a, **k: "ERROR: GET ... failed: ConnectionError")
    rc = smoke.run("moza ks wheel")
    assert rc == 1
    assert "SMOKE FAIL" in capsys.readouterr().err


def test_main_raw_flag_selects_raw_extract(monkeypatch):
    seen = {}
    monkeypatch.setattr(smoke, "run",
                        lambda query, extract="auto": seen.update(q=query, e=extract) or 0)
    smoke.main(["--raw", "moza", "r9"])
    assert seen == {"q": "moza r9", "e": "raw"}


def test_main_default_query(monkeypatch):
    seen = {}
    monkeypatch.setattr(smoke, "run",
                        lambda query, extract="auto": seen.update(q=query) or 0)
    smoke.main([])
    assert seen["q"] == "moza racing steering wheel"


# --- live network smoke test (opt-in) ----------------------------------------

def _real_curl_cffi() -> bool:
    try:
        import curl_cffi
    except Exception:
        return False
    return getattr(curl_cffi, "__file__", None) is not None  # stub has no __file__


@pytest.mark.skipif(
    os.environ.get("RUN_SMOKE") != "1" or not _real_curl_cffi(),
    reason="live network test; set RUN_SMOKE=1 with real curl_cffi installed",
)
def test_live_aliexpress_moza():
    rc = smoke.run("moza racing steering wheel")
    assert rc == 0  # a real HTTP response came back without erroring
