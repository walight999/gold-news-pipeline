"""Official-source actuals (src/official_actuals.py) — 2026-12-10.

ForexFactory's calendar page 403s every automated request since ~2026-12-02,
so Released-card actuals now come from BLS / the Fed / BEA. All offline: the
fixtures under tests/fixtures/official/ mirror the real response shapes
(BLS v2 JSON and the federalreserve.gov press-release page were recorded
2026-12-10; BEA is the documented NIPA GetData shape — no key to record)."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import calendar as cal
from src import main as m
from src import official_actuals as oa
from src import store as store_mod

FIX = Path(__file__).parent / "fixtures" / "official"

CPI_RELEASE = datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc)   # Nov CPI
NFP_RELEASE = datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc)    # Nov jobs
FOMC = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)
GDP_FINAL = datetime(2026, 12, 23, 13, 30, tzinfo=timezone.utc)     # Q3 third estimate
PCE_RELEASE = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)    # Oct PCE


class _Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _json(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _html(name):
    return (FIX / name).read_text(encoding="utf-8")


def _ev(title, when, forecast="0.3%", country="USD", impact="High", previous="0.2%"):
    return cal.CalEvent(event_id=cal._make_event_id(title, when.isoformat(), country),
                        title=title, country=country, impact=impact,
                        forecast=forecast, previous=previous, dt_utc=when)


def _bls(monkeypatch, fixture):
    calls = []

    def post(url, payload, *, timeout):
        calls.append(payload)
        return _Resp(body=_json(fixture))
    monkeypatch.setattr(oa, "_http_post_json", post)
    return calls


# --- mapping coverage --------------------------------------------------------

COVERAGE = [
    ("CPI m/m", "bls", "CUSR0000SA0"),
    ("Core CPI m/m", "bls", "CUSR0000SA0L1E"),
    ("CPI y/y", "bls", "CUUR0000SA0"),
    ("Core CPI y/y", "bls", "CUUR0000SA0L1E"),
    ("PPI m/m", "bls", "WPSFD4"),
    ("Core PPI m/m", "bls", "WPSFD49104"),
    ("Non-Farm Employment Change", "bls", "CES0000000001"),
    ("Unemployment Rate", "bls", "LNS14000000"),
    ("Average Hourly Earnings m/m", "bls", "CES0500000003"),
    ("Federal Funds Rate", "fed", "FOMC"),
    ("Core PCE Price Index m/m", "bea", "T20807"),
    ("PCE Price Index m/m", "bea", "T20807"),
    ("Personal Spending m/m", "bea", "T20600"),
    ("Personal Income m/m", "bea", "T20600"),
    ("Advance GDP q/q", "bea", "T10101"),
    ("Prelim GDP q/q", "bea", "T10101"),
    ("Final GDP q/q", "bea", "T10101"),
    ("Advance GDP Price Index q/q", "bea", "T10107"),
    ("Final GDP Price Index q/q", "bea", "T10107"),
]

NO_OFFICIAL = [
    ("USD", "ADP Non-Farm Employment Change"),   # private survey
    ("USD", "Unemployment Claims"),              # DOL data lags the release → FRED ICSA
    ("USD", "ISM Manufacturing PMI"),
    ("USD", "ISM Services PMI"),
    ("USD", "Prelim UoM Consumer Sentiment"),
    ("USD", "Retail Sales m/m"),                 # Census (FRED path)
    ("USD", "Core Retail Sales m/m"),
    ("USD", "Durable Goods Orders m/m"),
    ("USD", "JOLTS Job Openings"),
    ("USD", "FOMC Statement"),
    ("USD", "FOMC Press Conference"),
    ("EUR", "CPI y/y"),
    ("GBP", "CPI y/y"),
    ("CAD", "Unemployment Rate"),
    ("JPY", "BOJ Policy Rate"),
    ("EUR", "Main Refinancing Rate"),
]


@pytest.mark.parametrize("title,source,series", COVERAGE)
def test_mapping_coverage(title, source, series):
    mp = oa.find_mapping(title, "USD")
    assert mp is not None, title
    assert (mp.source, mp.series.split("|")[0]) == (source, series)


@pytest.mark.parametrize("country,title", NO_OFFICIAL)
def test_unmapped_events(country, title):
    assert oa.find_mapping(title, country) is None


def test_coverage_table_lists_every_mapping():
    labels = {row[0] for row in oa.coverage_table()}
    assert {"CPI m/m", "Federal Funds Rate", "Non-Farm Employment Change"} <= labels


# --- transforms / formatting --------------------------------------------------

@pytest.mark.parametrize("x,dp,text", [
    (0.25, 1, "0.3%"), (0.24999, 1, "0.2%"), (-0.05, 1, "-0.1%"), (-0.04, 1, "0.0%"),
    (2.875, 1, "2.9%"), (4.25, 2, "4.25%"), (4, 2, "4.00%"), (0, 1, "0.0%"),
])
def test_fmt_pct(x, dp, text):
    assert oa.fmt_pct(x, dp)[0] == text


@pytest.mark.parametrize("x,text,val", [(64, "64K", 64.0), (-6, "-6K", -6.0),
                                         (227.5, "228K", 228.0), (0, "0K", 0.0)])
def test_fmt_k(x, text, val):
    assert oa.fmt_k(x) == (text, val)


@pytest.mark.parametrize("s,v", [("4", 4), ("4-1/4", 4.25), ("3-3/4", 3.75),
                                 ("1/4", 0.25), ("5.5", 5.5)])
def test_parse_fraction(s, v):
    assert float(oa.parse_fraction(s)) == v


@pytest.mark.parametrize("release,ref", [
    (CPI_RELEASE, (2026, 11)),
    (datetime(2027, 1, 8, 13, 30, tzinfo=timezone.utc), (2026, 12)),    # Jan NFP → Dec
    (datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc), (2026, 10)),     # 22:00 ET Nov 30
])
def test_expected_month(release, ref):
    assert oa.expected_month(release) == ref


@pytest.mark.parametrize("release,ref", [
    (datetime(2026, 10, 29, 12, 30, tzinfo=timezone.utc), (2026, 3)),
    (GDP_FINAL, (2026, 3)),
    (datetime(2027, 1, 28, 13, 30, tzinfo=timezone.utc), (2026, 4)),
    (datetime(2027, 3, 25, 12, 30, tzinfo=timezone.utc), (2026, 4)),
])
def test_expected_quarter(release, ref):
    assert oa.expected_quarter(release) == ref


# --- BLS -------------------------------------------------------------------

@pytest.mark.parametrize("title,release,text,value,ref", [
    ("CPI m/m", CPI_RELEASE, "0.2%", 0.2, "2026-11"),              # 338.300/337.476
    ("Core CPI m/m", CPI_RELEASE, "0.3%", 0.3, "2026-11"),
    ("CPI y/y", CPI_RELEASE, "3.0%", 3.0, "2026-11"),              # NSA vs Nov 2025
    ("Core CPI y/y", CPI_RELEASE, "2.9%", 2.9, "2026-11"),
    ("PPI m/m", datetime(2026, 12, 11, 13, 30, tzinfo=timezone.utc), "0.1%", 0.1, "2026-11"),
    ("Core PPI m/m", datetime(2026, 12, 11, 13, 30, tzinfo=timezone.utc), "-0.1%", -0.1, "2026-11"),
    ("Non-Farm Employment Change", NFP_RELEASE, "64K", 64.0, "2026-11"),
    ("Unemployment Rate", NFP_RELEASE, "4.1%", 4.1, "2026-11"),
    ("Average Hourly Earnings m/m", NFP_RELEASE, "0.3%", 0.3, "2026-11"),
])
def test_bls_values(monkeypatch, title, release, text, value, ref):
    _bls(monkeypatch, "bls_nov2026.json")
    got = oa.OfficialActuals().fetch(_ev(title, release))
    assert got is not None
    assert (got.source, got.actual_text, got.actual_value, got.ref_period) == ("BLS", text, value, ref)


def test_bls_stale_reference_month_rejected(monkeypatch):
    """Release day, BLS not updated yet: latest = October → never posts."""
    _bls(monkeypatch, "bls_oct2026_stale.json")
    p = oa.OfficialActuals()
    for title in ("CPI m/m", "Core CPI m/m", "CPI y/y", "Core CPI y/y"):
        assert p.fetch(_ev(title, CPI_RELEASE)) is None


def test_bls_newer_than_expected_also_rejected(monkeypatch):
    """A Nov print matched against an event dated in November (expects Oct)
    is a calendar/period mismatch, not this release → rejected."""
    _bls(monkeypatch, "bls_nov2026.json")
    ev = _ev("CPI m/m", datetime(2026, 11, 13, 13, 30, tzinfo=timezone.utc))
    assert oa.OfficialActuals().fetch(ev) is None


def test_bls_uses_official_calculation_when_keyed(monkeypatch):
    calls = _bls(monkeypatch, "bls_with_calculations.json")
    got = oa.OfficialActuals(bls_key="k").fetch(_ev("CPI m/m", CPI_RELEASE))
    assert got.actual_text == "0.3%"           # BLS's own figure, not our 0.2 recompute
    assert calls[0]["registrationkey"] == "k" and calls[0]["calculations"] is True


def test_bls_keyless_request_has_no_key(monkeypatch):
    calls = _bls(monkeypatch, "bls_nov2026.json")
    oa.OfficialActuals().fetch(_ev("CPI m/m", CPI_RELEASE))
    assert "registrationkey" not in calls[0] and calls[0]["startyear"] == "2025"


def test_bls_prefetch_batches_series_in_one_request(monkeypatch):
    calls = _bls(monkeypatch, "bls_nov2026.json")
    p = oa.OfficialActuals()
    evs = [_ev(t, CPI_RELEASE) for t in ("CPI m/m", "Core CPI m/m", "CPI y/y", "Core CPI y/y")]
    evs.append(_ev("ISM Services PMI", CPI_RELEASE))
    p.prefetch(evs)
    assert len(calls) == 1 and len(calls[0]["seriesid"]) == 4
    assert [p.fetch(e).actual_text for e in evs[:4]] == ["0.2%", "0.3%", "3.0%", "2.9%"]
    assert len(calls) == 1                     # served from the per-run cache


def test_bls_threshold_reached_returns_none(monkeypatch, caplog):
    _bls(monkeypatch, "bls_threshold.json")
    with caplog.at_level(logging.WARNING):
        assert oa.OfficialActuals().fetch(_ev("CPI m/m", CPI_RELEASE)) is None
    assert "BLS fetch failed" in caplog.text


def test_annual_average_period_ignored():
    pts = oa.parse_bls_response(_json("bls_nov2026.json"))["LNS14000000"]
    assert max(pts) == (2026, 11) and all(m <= 12 for _, m in pts)


# --- provider failure → None -------------------------------------------------

@pytest.mark.parametrize("title,when", [("CPI m/m", CPI_RELEASE), ("Federal Funds Rate", FOMC),
                                        ("Final GDP q/q", GDP_FINAL)])
def test_network_failure_returns_none(title, when):
    # conftest makes every request raise
    assert oa.OfficialActuals(bea_key="k").fetch(_ev(title, when)) is None


def test_unmapped_event_makes_no_request(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no request expected")
    monkeypatch.setattr(oa, "_http_get", boom)
    monkeypatch.setattr(oa, "_http_post_json", boom)
    assert oa.OfficialActuals().fetch(_ev("ISM Manufacturing PMI", CPI_RELEASE)) is None
    assert oa.OfficialActuals().fetch(_ev("CPI y/y", CPI_RELEASE, country="EUR")) is None


def test_garbage_json_returns_none(monkeypatch):
    monkeypatch.setattr(oa, "_http_post_json", lambda *a, **k: _Resp(body={"weird": 1}))
    assert oa.OfficialActuals().fetch(_ev("CPI m/m", CPI_RELEASE)) is None


# --- Federal Reserve ---------------------------------------------------------

def _fed(monkeypatch, pages: dict):
    seen = []

    def get(url, *, params=None, timeout):
        seen.append(url)
        for suffix, (status, name) in pages.items():
            if url.endswith(f"{suffix}.htm"):
                return _Resp(status=status, text=_html(name) if name else "")
        return _Resp(status=404)
    monkeypatch.setattr(oa, "_http_get", get)
    return seen


def test_fomc_statement_upper_bound(monkeypatch):
    seen = _fed(monkeypatch, {"20261209a": (200, "fed_statement_20261209.html")})
    got = oa.OfficialActuals().fetch(_ev("Federal Funds Rate", FOMC, forecast="4.00%"))
    assert (got.source, got.actual_text, got.actual_value, got.ref_period) == \
        ("FED", "4.25%", 4.25, "2026-12-09")
    assert seen == ["https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm"]


def test_fomc_falls_back_to_implementation_note(monkeypatch):
    _fed(monkeypatch, {"20261209a": (404, None),
                       "20261209a1": (200, "fed_implementation_note_20261209.html")})
    got = oa.OfficialActuals().fetch(_ev("Federal Funds Rate", FOMC))
    assert got.actual_text == "4.25%"


def test_fomc_not_published_yet(monkeypatch):
    _fed(monkeypatch, {})
    assert oa.OfficialActuals().fetch(_ev("Federal Funds Rate", FOMC)) is None


def test_fomc_page_for_another_day_rejected():
    html = _html("fed_statement_20261209.html")
    assert oa.parse_fomc_upper(html, date(2026, 12, 9)) == 4.25
    assert oa.parse_fomc_upper(html, date(2027, 1, 27)) is None


def test_fomc_hold_ignores_dissent_range():
    html = _html("fed_statement_hold_with_dissent.html")
    assert oa.parse_fomc_upper(html, date(2026, 3, 18)) == 4


# --- BEA -------------------------------------------------------------------

def _bea(monkeypatch, name):
    seen = []

    def get(url, *, params=None, timeout):
        seen.append(params)
        return _Resp(body=_json(name))
    monkeypatch.setattr(oa, "_http_get", get)
    return seen


def test_bea_without_key_returns_none_without_request(monkeypatch):
    seen = _bea(monkeypatch, "bea_t10101_gdp.json")
    assert oa.OfficialActuals().fetch(_ev("Final GDP q/q", GDP_FINAL)) is None
    assert seen == []


def test_bea_gdp_final_estimate(monkeypatch):
    seen = _bea(monkeypatch, "bea_t10101_gdp.json")
    got = oa.OfficialActuals(bea_key="k").fetch(_ev("Final GDP q/q", GDP_FINAL, forecast="4.3%"))
    assert (got.source, got.series_id, got.actual_text, got.ref_period) == \
        ("BEA", "T10101", "4.3%", "2026Q3")
    assert seen[0]["TableName"] == "T10101" and seen[0]["Frequency"] == "Q"


def test_bea_revision_with_old_last_revised_rejected(monkeypatch):
    """Same quarter, but the table was last revised before today → it's the
    previous estimate, not this release."""
    _bea(monkeypatch, "bea_t10101_gdp.json")
    later = GDP_FINAL + timedelta(days=1)          # note says Dec 23 < Dec 24
    assert oa.OfficialActuals(bea_key="k").fetch(_ev("Final GDP q/q", later)) is None


def test_bea_pce_monthly(monkeypatch):
    _bea(monkeypatch, "bea_t20807_pce.json")
    p = oa.OfficialActuals(bea_key="k")
    assert p.fetch(_ev("Core PCE Price Index m/m", PCE_RELEASE)).actual_text == "0.3%"
    assert p.fetch(_ev("PCE Price Index m/m", PCE_RELEASE)).actual_text == "0.2%"


def test_bea_stale_month_rejected(monkeypatch):
    _bea(monkeypatch, "bea_t20807_pce.json")
    ev = _ev("Core PCE Price Index m/m", datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc))
    assert oa.OfficialActuals(bea_key="k").fetch(ev) is None     # needs Nov, has Oct


def test_bea_api_error_returns_none(monkeypatch):
    _bea(monkeypatch, "bea_error.json")
    assert oa.OfficialActuals(bea_key="k").fetch(_ev("Final GDP q/q", GDP_FINAL)) is None


# --- calendar_check integration ----------------------------------------------

def _store():
    s = store_mod.Store(sheet_id="x", creds_json="{}")
    for tab in store_mod.SCHEMAS:
        s.data[tab] = {}
        s.dirty[tab] = set()
    return s


def _run_check(monkeypatch, s, events, now, ops=None):
    pushed = []

    class _Line:
        def push_flex(self, target, alt, bubble):
            pushed.append(alt)
            return {"status": 200}

    from src import ff_scraper, spot_feed

    def no_scrape(*a, **k):
        raise AssertionError("FF page scrape must not run by default")

    src_cfg, kw_cfg, sched_cfg = m._load_configs()
    monkeypatch.setattr(m, "_load_configs", lambda: (src_cfg, kw_cfg, sched_cfg))
    monkeypatch.setattr(m, "is_weekend_ict", lambda *a, **k: False)
    monkeypatch.setattr(m, "is_quiet_hours_ict", lambda *a, **k: False)
    monkeypatch.setattr(m.Store, "from_env", classmethod(lambda cls: s))
    monkeypatch.setattr(s, "connect", lambda: None)
    monkeypatch.setattr(s, "load_all", lambda: None)
    monkeypatch.setattr(s, "flush", lambda *a, **k: None)
    monkeypatch.setattr(m, "now_utc", lambda: now)
    monkeypatch.setattr(cal, "now_utc", lambda: now)
    monkeypatch.setattr(cal, "fetch_calendar", lambda *a, **k: events)
    for name in ("_record_pinger_spot_base", "_record_spot_tape", "_speech_plan",
                 "_dispatch_release_pingers", "record_line_outcome", "_speech_send"):
        monkeypatch.setattr(m, name, lambda *a, **k: None)
    monkeypatch.setattr(m.macro_push, "push_next_event_window", lambda *a, **k: None)
    monkeypatch.setattr(m.LineClient, "from_env", classmethod(lambda cls: _Line()))
    monkeypatch.setattr(m, "_group_targets", lambda: "C1")
    monkeypatch.setattr(m.telegram_news.TelegramNewsClient, "from_env", classmethod(lambda cls, **k: None))
    monkeypatch.setattr(m.fred, "fetch_actual", lambda *a, **k: None)
    monkeypatch.setattr(ff_scraper, "scrape_current_week_actuals", no_scrape)
    monkeypatch.setattr(spot_feed, "move_since", lambda *a, **k: None)
    monkeypatch.setattr(m.news_alert, "explain_calendar_release", lambda **k: None)
    monkeypatch.setattr(m, "_calendar_daily_needs_catchup", lambda *a, **k: False)
    monkeypatch.setattr(m.ops_alert, "send_ops_alert",
                        lambda text: (ops.append(text) if ops is not None else None) or True)
    monkeypatch.setattr("src.x_release.post_release_minutes", lambda *a, **k: None)
    assert asyncio.run(m.run_calendar_check()) == 0
    return pushed


def test_calendar_check_posts_official_actual(monkeypatch, caplog):
    _bls(monkeypatch, "bls_nov2026.json")
    s = _store()
    ev = _ev("CPI m/m", CPI_RELEASE, forecast="0.3%")
    with caplog.at_level(logging.INFO):
        pushed = _run_check(monkeypatch, s, [ev], now=CPI_RELEASE + timedelta(minutes=2))
    assert len(pushed) == 1 and "0.2%" in pushed[0]
    assert s.get("sent_log", (f"postcal:{ev.event_id}", "calendar_post"))
    assert s.get("sent_log", (f"actual:{ev.event_id}", m.ACTUAL_ROUTE))
    row = s.get("calibration_log", (f"cal:{ev.event_id}",))
    assert row and row["actual"] == "0.2%" and row["surprise"] == "miss"
    assert "official (BLS/Fed/BEA)" in caplog.text and "FF page scrape disabled" in caplog.text


def test_calendar_check_holds_when_official_value_is_stale(monkeypatch, caplog):
    _bls(monkeypatch, "bls_oct2026_stale.json")
    s = _store()
    ev = _ev("CPI m/m", CPI_RELEASE)
    with caplog.at_level(logging.INFO):
        pushed = _run_check(monkeypatch, s, [ev], now=CPI_RELEASE + timedelta(minutes=2))
    assert pushed == []
    assert "holding the card" in caplog.text
    assert s.get("sent_log", (f"postcal:{ev.event_id}", "calendar_post")) is None


def test_calendar_check_logs_unmapped_event(monkeypatch, caplog):
    s = _store()
    ev = _ev("ISM Services PMI", CPI_RELEASE, forecast="52.1", previous="51.0")
    with caplog.at_level(logging.INFO):
        _run_check(monkeypatch, s, [ev], now=CPI_RELEASE + timedelta(minutes=10))
    assert "no official mapping for USD ISM Services PMI" in caplog.text


def test_missing_actual_warning_after_30_min(monkeypatch, caplog):
    """The FF-403 outage was silent: cards went out blank, workflow green.
    Now a High USD release with no actual 30+ min later is a WARNING and (when
    a source is mapped) one ops ping — not repeated on the next run."""
    s = _store()
    cpi = _ev("CPI m/m", CPI_RELEASE)                         # mapped → ops ping
    ism = _ev("ISM Services PMI", CPI_RELEASE, forecast="52.1")  # known gap → log only
    eur = _ev("CPI y/y", CPI_RELEASE, country="EUR")           # not an alert currency
    ops: list[str] = []
    with caplog.at_level(logging.WARNING):
        _run_check(monkeypatch, s, [cpi, ism, eur], now=CPI_RELEASE + timedelta(minutes=40), ops=ops)
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
             and "No actual for High-impact" in r.getMessage()]
    assert len(warns) == 2
    assert any("CPI m/m" in w and "mapped but returned nothing" in w for w in warns)
    assert any("ISM Services PMI" in w and "known gap" in w for w in warns)
    assert len(ops) == 1 and "CPI m/m" in ops[0]

    caplog.clear()
    ops.clear()
    with caplog.at_level(logging.WARNING):
        _run_check(monkeypatch, s, [cpi, ism, eur], now=CPI_RELEASE + timedelta(minutes=50), ops=ops)
    assert ops == [] and "No actual for High-impact" not in caplog.text


def test_no_missing_actual_warning_when_resolved(monkeypatch, caplog):
    _bls(monkeypatch, "bls_nov2026.json")
    s = _store()
    ev = _ev("CPI m/m", CPI_RELEASE)
    _run_check(monkeypatch, s, [ev], now=CPI_RELEASE + timedelta(minutes=2))
    ops: list[str] = []
    with caplog.at_level(logging.WARNING):
        _run_check(monkeypatch, s, [ev], now=CPI_RELEASE + timedelta(minutes=45), ops=ops)
    assert ops == [] and "No actual for High-impact" not in caplog.text


def test_ff_scraper_streak_reset_when_scrape_disabled(monkeypatch):
    from src import ff_scraper
    s = _store()
    s.upsert("source_state", {"source_id": ff_scraper.FF_SCRAPER_SOURCE_ID,
                              "consecutive_errors": "57", "last_success_ts": "2026-12-01T00:00:00Z"})
    _run_check(monkeypatch, s, [_ev("ISM Services PMI", CPI_RELEASE, forecast="52.1")],
               now=CPI_RELEASE + timedelta(minutes=10))
    row = s.get("source_state", (ff_scraper.FF_SCRAPER_SOURCE_ID,))
    assert row["consecutive_errors"] == "0" and row["items_last_hour"] == "disabled"
