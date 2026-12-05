"""calendar_check re-attempts a missed Sat 06:00 ICT Week Ahead card (the
2026-12-05 dispatch was cancelled in the gold-news queue by eod-recap)."""
from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from src import main
from src import store as store_mod
from src.main import _weekly_preview_catchup_due, _weekly_preview_needs_catchup
from src.utils_time import ICT, UTC

SAT = datetime(2026, 12, 5, 8, 20, tzinfo=ICT)    # Saturday
SUN = datetime(2026, 12, 6, 15, 25, tzinfo=ICT)   # Sunday
MON = datetime(2026, 12, 7, 8, 0, tzinfo=ICT)    # Monday
TARGET_KEY = "weekly:2026-12-07"


@pytest.fixture(autouse=True)
def _no_newsletter(monkeypatch):
    from src import newsletter
    monkeypatch.setattr(newsletter, "enabled", lambda: False)


def _store(sent_keys=()):
    s = store_mod.Store(sheet_id="x", creds_json="{}")
    for tab in store_mod.SCHEMAS:
        s.data[tab] = {}
    for k in sent_keys:
        row = {"event_id": k, "route_type": "weekly_preview", "line_status": "200"}
        s.data["sent_log"][store_mod._row_key("sent_log", row)] = row
    return s


def test_due_on_weekend_first_run_of_hour():
    assert _weekly_preview_catchup_due(SAT)
    assert _weekly_preview_catchup_due(SUN)
    assert _weekly_preview_catchup_due(SAT.replace(hour=6, minute=20))


def test_not_due_before_main_slot_off_hour_or_weekday():
    assert not _weekly_preview_catchup_due(SAT.replace(hour=6, minute=5))
    assert not _weekly_preview_catchup_due(SAT.replace(hour=2, minute=0))
    assert not _weekly_preview_catchup_due(SAT.replace(minute=10))  # throttle
    assert not _weekly_preview_catchup_due(SAT.replace(minute=30))
    assert not _weekly_preview_catchup_due(SUN.replace(minute=40))
    assert not _weekly_preview_catchup_due(MON)


def test_needs_catchup_when_missing():
    assert _weekly_preview_needs_catchup(_store(), SAT)
    assert _weekly_preview_needs_catchup(_store(), SUN)


def test_no_catchup_when_sent_for_target_week():
    assert not _weekly_preview_needs_catchup(_store([TARGET_KEY]), SAT)
    assert not _weekly_preview_needs_catchup(_store([TARGET_KEY]), SUN)
    # Last week's key doesn't count.
    assert _weekly_preview_needs_catchup(_store(["weekly:2026-11-30"]), SAT)


def test_catchup_when_line_sent_but_email_pending(monkeypatch):
    from src import newsletter
    monkeypatch.setattr(newsletter, "enabled", lambda: True)
    monkeypatch.setattr(newsletter, "already_sent", lambda store, mon: False)
    assert _weekly_preview_needs_catchup(_store([TARGET_KEY]), SAT)


def test_no_catchup_when_quota_sheds_briefings(monkeypatch):
    monkeypatch.setattr(main, "quota_allows", lambda store, prio: (False, "shed"))
    assert not _weekly_preview_needs_catchup(_store(), SAT)


def _wire(monkeypatch, store, now):
    calls = []

    async def fake_weekly():
        calls.append("weekly")
        return 0

    async def fake_speech():
        calls.append("speech")
        return 0

    monkeypatch.setattr(main, "run_weekly_preview", fake_weekly)
    monkeypatch.setattr(main, "_speech_only_run", fake_speech)
    monkeypatch.setattr(main.Store, "from_env", classmethod(lambda cls: store))
    monkeypatch.setattr(store, "connect", lambda: None)
    monkeypatch.setattr(store, "load_all", lambda: None)
    monkeypatch.setattr(main, "is_weekend_ict", lambda: True)
    monkeypatch.setattr(main, "now_ict", lambda: now)
    monkeypatch.setattr(main, "now_utc", lambda: now.astimezone(UTC))
    return calls


def test_calendar_check_weekend_runs_catchup(monkeypatch):
    calls = _wire(monkeypatch, _store(), SAT)
    assert asyncio.run(main.run_calendar_check()) == 0
    assert calls == ["weekly"]


def test_calendar_check_friday_utc_runs_speech_then_catchup(monkeypatch):
    # Sat 06:25 ICT = Fri 23:25 UTC → speech-only branch, then catch-up.
    calls = _wire(monkeypatch, _store(), SAT.replace(hour=6, minute=25))
    asyncio.run(main.run_calendar_check())
    assert calls == ["speech", "weekly"]


def test_calendar_check_weekend_skips_when_sent(monkeypatch):
    calls = _wire(monkeypatch, _store([TARGET_KEY]), SAT)
    asyncio.run(main.run_calendar_check())
    assert calls == []


def test_catchup_error_does_not_break_calendar_check(monkeypatch):
    s = _store()
    calls = _wire(monkeypatch, s, SAT)

    def boom():
        raise RuntimeError("sheets down")
    monkeypatch.setattr(s, "load_all", boom)
    assert asyncio.run(main.run_calendar_check()) == 0
    assert calls == []


# --- FF next-week via Apify (FF 403s GitHub runners, 2026-12-05) -----------

def _ff_page():
    from tests.test_ff_scraper import _event_row
    rows = (_event_row("MonDec 7", "8:30am", "USD", "Test Print", new_day=True)
            + _event_row("TueDec 8", "10:00am", "USD", "Other Print", new_day=True))
    return f'<html><body><table class="calendar__table">{rows}</table></body></html>'


def _apify_env(monkeypatch, body, level="ok"):
    from src import apify_budget, apify_source
    calls = []

    def fake_fetch(token, actor, url, **kw):
        calls.append(url)
        return body
    monkeypatch.setenv("APIFY_TOKEN", "t")
    monkeypatch.setattr(apify_source, "fetch_url_via_proxy", fake_fetch)
    monkeypatch.setattr(apify_budget, "read_cached", lambda store: (level, {}))
    monkeypatch.setattr(main.cal, "filter_next_week_ict", lambda evs: list(evs))
    return calls


def test_apify_fallback_parses_next_week_page(monkeypatch):
    calls = _apify_env(monkeypatch, _ff_page().encode())
    out = main._ff_next_week_via_apify(_store())
    assert calls == ["https://www.forexfactory.com/calendar?week=next"]
    assert sorted(e.title for e in out) == ["Other Print", "Test Print"]


def test_apify_fallback_skipped_without_token_or_when_exhausted(monkeypatch):
    from src import apify_budget
    calls = _apify_env(monkeypatch, _ff_page().encode(), level=apify_budget.EXHAUSTED)
    assert main._ff_next_week_via_apify(_store()) == []
    monkeypatch.delenv("APIFY_TOKEN")
    assert main._ff_next_week_via_apify(_store()) == []
    assert calls == []


def test_apify_fallback_empty_on_blocked_or_bad_page(monkeypatch):
    _apify_env(monkeypatch, None)
    assert main._ff_next_week_via_apify(_store()) == []
    _apify_env(monkeypatch, b"<html>Just a moment...</html>")
    assert main._ff_next_week_via_apify(_store()) == []
