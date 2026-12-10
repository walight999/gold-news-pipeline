"""Official-source actuals for Released-News cards (BLS / Federal Reserve / BEA).

Why: calendar_check used to read actuals off the ForexFactory calendar web page
(ff_scraper.scrape_current_week_actuals). Since ~2026-12-02 FF answers every
automated request with HTTP 403 — FF refuses automated access, and we do NOT
try to get around that. The FF weekly JSON (nfs.faireconomy.media) that feeds
the schedule / forecast is a separate published feed and is unaffected.

This module reads the number from the agency that publishes it, with plain
unauthenticated (or free-key) GETs/POSTs to documented public endpoints:

  BLS   Public Data API v2  https://api.bls.gov/publicAPI/v2/timeseries/data/
        Works without a key (lower daily limit); BLS_API_KEY raises the limit
        and turns on BLS's own percent-change calculations.
  Fed   FOMC statement press release on federalreserve.gov
        (/newsevents/pressreleases/monetaryYYYYMMDDa.htm, implementation note
        ...a1.htm as fallback) -> upper bound of the target range.
  BEA   NIPA API (GDP, GDP price index, PCE prices, personal income/spending)
        — needs the free BEA_API_KEY; without it those events return None.

Weekly Unemployment Claims are NOT served here: DOL's official data endpoint
(oui.doleta.gov/unemploy/wkclaims/report.asp, ETA-539 national XML) lags the
Thursday press release by ~2-3 weeks (checked 2026-12-10: latest week 11/14),
so it can never be fresh at release time. Claims stay on the FRED ICSA path.

Freshness guard (mirrors fred.py's lag logic, but exact): an observation is
accepted only if its reference period is THE period this release covers —
monthly releases cover the month before the release month (CPI released
2026-12-10 -> November), GDP covers the last completed quarter, the FOMC page
must be dated the decision day. Anything else is stale -> None, the card is
held / falls back exactly as before. Never raises into calendar_check: every
failure is a logged warning and a None.

Display format matches FF's actual column: "0.3%", "-0.1%", "2.9%", "64K",
"-6K", "4.1%", "4.25%".
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

BLS_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
FED_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary{ymd}{suffix}.htm"
BEA_URL = "https://apps.bea.gov/api/data/"

DEFAULT_TIMEOUT_S = 8.0
_UA = "gold-news-pipeline/1.0 (+https://github.com/walight999/gold-news-pipeline)"

# Absolute in-line band per transform (same idea + values as fred._SURPRISE_FLOOR).
_SURPRISE_FLOOR: dict[str, float] = {
    "mom_pct": 0.05, "yoy_pct": 0.05, "level_pct1": 0.05, "fed_upper": 0.05,
    "bea_pct": 0.05, "bea_mom_pct": 0.05,
    "diff_k": 10.0,
}


@dataclass(frozen=True)
class OfficialActual:
    source: str           # "BLS" | "FED" | "BEA"
    series_id: str
    actual_text: str      # FF display format, e.g. "0.3%", "64K", "4.25%"
    actual_value: float   # same unit as actual_text (sans suffix)
    ref_period: str       # "2026-11" | "2026Q3" | "2026-12-09"
    surprise_floor: float = 0.0


@dataclass(frozen=True)
class Mapping:
    pattern: re.Pattern[str]
    source: str       # "bls" | "fed" | "bea"
    series: str       # BLS series id | "FOMC" | BEA "TABLE|line-description regex"
    transform: str    # mom_pct | yoy_pct | diff_k | level_pct1 | fed_upper | bea_pct | bea_mom_pct
    freq: str         # "M" | "Q" | "D"
    label: str        # canonical FF title, for the coverage table


def _m(rx: str, source: str, series: str, transform: str, freq: str, label: str) -> Mapping:
    return Mapping(re.compile(rx, re.I), source, series, transform, freq, label)


# Order matters: core / specific variants before the headline regexes.
# Series ids checked against data.bls.gov/timeseries/<id> titles 2026-12-10:
#   WPSFD4      PPI Final demand, SA
#   WPSFD49104  PPI Final demand less foods and energy, SA   (FF "Core PPI")
#   CES0500000003  Avg hourly earnings, all employees, total private, SA
_MAPPINGS: list[Mapping] = [
    # --- BLS: CPI ---------------------------------------------------------
    _m(r"\bcore cpi m/m\b", "bls", "CUSR0000SA0L1E", "mom_pct", "M", "Core CPI m/m"),
    _m(r"\bcpi m/m\b",      "bls", "CUSR0000SA0",    "mom_pct", "M", "CPI m/m"),
    _m(r"\bcore cpi y/y\b", "bls", "CUUR0000SA0L1E", "yoy_pct", "M", "Core CPI y/y"),
    _m(r"\bcpi y/y\b",      "bls", "CUUR0000SA0",    "yoy_pct", "M", "CPI y/y"),
    # --- BLS: PPI ---------------------------------------------------------
    _m(r"\bcore ppi m/m\b", "bls", "WPSFD49104", "mom_pct", "M", "Core PPI m/m"),
    _m(r"\bppi m/m\b",      "bls", "WPSFD4",     "mom_pct", "M", "PPI m/m"),
    # --- BLS: Employment Situation ----------------------------------------
    # (?!adp): ADP's private survey is not the BLS payrolls number.
    _m(r"^(?!adp\b).*\b(non[- ]?farm (employment change|payrolls?)|nfp)\b",
       "bls", "CES0000000001", "diff_k", "M", "Non-Farm Employment Change"),
    _m(r"^unemployment rate$", "bls", "LNS14000000", "level_pct1", "M", "Unemployment Rate"),
    _m(r"\baverage hourly earnings m/m\b", "bls", "CES0500000003", "mom_pct", "M",
       "Average Hourly Earnings m/m"),
    # --- Federal Reserve --------------------------------------------------
    _m(r"^(federal funds rate|fed funds rate)$", "fed", "FOMC", "fed_upper", "D",
       "Federal Funds Rate"),
    # --- BEA (needs BEA_API_KEY) -----------------------------------------
    _m(r"\bcore pce price index m/m\b", "bea", r"T20807|pce excluding food and energy",
       "bea_pct", "M", "Core PCE Price Index m/m"),
    _m(r"\bpce price index m/m\b", "bea", r"T20807|^personal consumption expenditures",
       "bea_pct", "M", "PCE Price Index m/m"),
    _m(r"\bpersonal spending m/m\b", "bea", r"T20600|^personal consumption expenditures",
       "bea_mom_pct", "M", "Personal Spending m/m"),
    _m(r"\bpersonal income m/m\b", "bea", r"T20600|^personal income$",
       "bea_mom_pct", "M", "Personal Income m/m"),
    _m(r"\bgdp price index q/q\b", "bea", r"T10107|^gross domestic product",
       "bea_pct", "Q", "Advance/Prelim/Final GDP Price Index q/q"),
    _m(r"^(advance |prelim |final )?gdp q/q$", "bea", r"T10101|^gross domestic product",
       "bea_pct", "Q", "Advance/Prelim/Final GDP q/q"),
]


def find_mapping(title: str, country: str | None) -> Mapping | None:
    """Official series for an FF event, or None. US statistics only."""
    if (country or "").strip().upper() != "USD":
        return None
    t = (title or "").strip()
    for mp in _MAPPINGS:
        if mp.pattern.search(t):
            return mp
    return None


def has_mapping(ev) -> bool:
    return find_mapping(getattr(ev, "title", ""), getattr(ev, "country", "")) is not None


def coverage_table() -> list[tuple[str, str, str]]:
    """(FF title, source, series) — for docs / tests."""
    return [(mp.label, mp.source.upper(), mp.series) for mp in _MAPPINGS]


# --- reference-period logic (freshness) -----------------------------------

def release_date_et(release_dt) -> date:
    if isinstance(release_dt, datetime):
        if release_dt.tzinfo is None:
            from datetime import timezone
            release_dt = release_dt.replace(tzinfo=timezone.utc)
        return release_dt.astimezone(ET).date()
    return release_dt


def expected_month(release_dt) -> tuple[int, int]:
    """Monthly US releases (CPI, PPI, jobs, PCE) cover the month BEFORE the
    release month: CPI on 2026-12-10 -> (2026, 11); NFP on 2027-01-08 -> (2026, 12)."""
    d = release_date_et(release_dt)
    return (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)


def expected_quarter(release_dt) -> tuple[int, int]:
    """GDP (advance, second, third estimate) covers the last quarter completed
    before the release date: late Jan/Feb/Mar -> prior-year Q4, late Oct -> Q3."""
    d = release_date_et(release_dt)
    q = (d.month - 1) // 3 + 1          # current quarter
    return (d.year - 1, 4) if q == 1 else (d.year, q - 1)


def _prev_month(y: int, m: int, n: int = 1) -> tuple[int, int]:
    idx = y * 12 + (m - 1) - n
    return idx // 12, idx % 12 + 1


# --- formatting -----------------------------------------------------------

def _round(x: float | Decimal, dp: int) -> Decimal:
    q = Decimal(1).scaleb(-dp)
    v = Decimal(str(x)).quantize(q, rounding=ROUND_HALF_UP)
    return v if v != 0 else Decimal(0).quantize(q)   # no "-0.0"


def fmt_pct(x: float | Decimal, dp: int = 1) -> tuple[str, float]:
    v = _round(x, dp)
    return f"{v}%", float(v)


def fmt_k(x: float | Decimal) -> tuple[str, float]:
    v = _round(x, 0)
    return f"{int(v)}K", float(v)


def pct_change(cur: Decimal, prev: Decimal) -> Decimal | None:
    if prev == 0:
        return None
    return (cur / prev - 1) * 100


def _dec(s: Any) -> Decimal | None:
    try:
        return Decimal(str(s).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


# --- HTTP indirection (tests replace these; conftest blocks the network) ---

def _http_get(url: str, *, params: dict | None = None, timeout: float) -> httpx.Response:
    with httpx.Client(timeout=timeout, headers={"User-Agent": _UA}, follow_redirects=True) as c:
        return c.get(url, params=params)


def _http_post_json(url: str, payload: dict, *, timeout: float) -> httpx.Response:
    with httpx.Client(timeout=timeout, headers={"User-Agent": _UA}) as c:
        return c.post(url, json=payload)


# --- BLS ------------------------------------------------------------------

def bls_api_key() -> str:
    return os.environ.get("BLS_API_KEY", "").strip()


def parse_bls_response(body: dict) -> dict[str, dict[tuple[int, int], dict]]:
    """BLS v2 JSON -> {series_id: {(year, month): {"value": Decimal, "calc": {...}}}}.
    Annual averages (M13) are dropped. Raises ValueError on a non-success status."""
    status = (body or {}).get("status", "")
    if status != "REQUEST_SUCCEEDED":
        raise ValueError(f"BLS status={status!r} message={body.get('message')!r}")
    out: dict[str, dict[tuple[int, int], dict]] = {}
    for s in (body.get("Results") or {}).get("series") or []:
        sid = s.get("seriesID", "")
        pts: dict[tuple[int, int], dict] = {}
        for d in s.get("data") or []:
            per = d.get("period", "")
            if not re.fullmatch(r"M(0[1-9]|1[0-2])", per):
                continue
            v = _dec(d.get("value"))
            if v is None:
                continue
            try:
                key = (int(d.get("year")), int(per[1:]))
            except (TypeError, ValueError):
                continue
            pts[key] = {"value": v,
                        "calc": ((d.get("calculations") or {}).get("pct_changes") or {})}
        out[sid] = pts
    return out


def bls_value(mp: Mapping, pts: dict[tuple[int, int], dict],
              ref: tuple[int, int]) -> tuple[str, float] | None:
    """Apply the mapping's transform at reference month `ref`. Returns None when
    the needed observations aren't there (= stale / not yet published)."""
    if not pts:
        return None
    if ref not in pts:
        return None                     # reference month not published yet -> stale
    if max(pts) != ref:
        return None                     # newer than this release: period mismatch -> never post
    cur = pts[ref]
    if mp.transform == "level_pct1":
        return fmt_pct(cur["value"], 1)
    if mp.transform == "mom_pct":
        official = _dec(cur["calc"].get("1")) if cur["calc"] else None
        if official is not None:
            return fmt_pct(official, 1)
        prev = pts.get(_prev_month(*ref, 1))
        ch = pct_change(cur["value"], prev["value"]) if prev else None
        return fmt_pct(ch, 1) if ch is not None else None
    if mp.transform == "yoy_pct":
        official = _dec(cur["calc"].get("12")) if cur["calc"] else None
        if official is not None:
            return fmt_pct(official, 1)
        prev = pts.get(_prev_month(*ref, 12))
        ch = pct_change(cur["value"], prev["value"]) if prev else None
        return fmt_pct(ch, 1) if ch is not None else None
    if mp.transform == "diff_k":
        prev = pts.get(_prev_month(*ref, 1))
        return fmt_k(cur["value"] - prev["value"]) if prev else None
    return None


# --- Federal Reserve --------------------------------------------------------

_NUM = r"(\d+-\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)"
_STATEMENT_RX = re.compile(
    r"decided to (?:raise|lower|reduce|increase|maintain|keep)\s+the\s+target\s+range\s+"
    r"for\s+the\s+federal\s+funds\s+rate\b.{0,120}?\b(?:to|at)\s+" + _NUM
    + r"\s+to\s+" + _NUM + r"\s+percent", re.I | re.S)
_IMPL_NOTE_RX = re.compile(r"target\s+range\s+of\s+" + _NUM + r"\s+to\s+" + _NUM + r"\s+percent",
                           re.I | re.S)


def parse_fraction(s: str) -> Decimal | None:
    """'4' -> 4, '4-1/4' -> 4.25, '1/4' -> 0.25, '3.75' -> 3.75."""
    s = (s or "").strip()
    m = re.fullmatch(r"(\d+)-(\d+)/(\d+)", s)
    if m:
        return Decimal(m.group(1)) + Decimal(m.group(2)) / Decimal(m.group(3))
    m = re.fullmatch(r"(\d+)/(\d+)", s)
    if m:
        return Decimal(m.group(1)) / Decimal(m.group(2))
    return _dec(s)


def _page_text(html: str) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    node = soup.find(id="article") or soup.find(id="content") or soup.body or soup
    return re.sub(r"[\s  ]+", " ", node.get_text(" ", strip=True))


def _date_strings(d: date) -> tuple[str, ...]:
    return (d.strftime("%B %d, %Y"), f"{d.strftime('%B')} {d.day}, {d.year}")


def parse_fomc_upper(html: str, decision_day: date, *, implementation_note: bool = False
                     ) -> Decimal | None:
    """Upper bound of the target range from the statement (or implementation
    note) page, only if the page is dated the decision day."""
    text = _page_text(html)
    if not any(ds in text for ds in _date_strings(decision_day)):
        return None                                  # not this meeting's page
    rx = _IMPL_NOTE_RX if implementation_note else _STATEMENT_RX
    m = rx.search(text)
    if not m:
        return None
    lo, hi = parse_fraction(m.group(1)), parse_fraction(m.group(2))
    if lo is None or hi is None or not (0 < hi - lo <= Decimal("0.5")) or hi > 25:
        return None
    return hi


# --- BEA --------------------------------------------------------------------

def bea_api_key() -> str:
    return os.environ.get("BEA_API_KEY", "").strip()


_LAST_REVISED_RX = re.compile(r"last\s*revised(?:\s*on)?\s*:?\s*([A-Z][a-z]+\.? \d{1,2}, \d{4})", re.I)


def _bea_last_revised(body: dict) -> date | None:
    notes = ((body.get("BEAAPI") or {}).get("Results") or {}).get("Notes") or []
    for n in notes if isinstance(notes, list) else [notes]:
        m = _LAST_REVISED_RX.search(str((n or {}).get("NoteText", "")))
        if m:
            for fmt in ("%B %d, %Y", "%b. %d, %Y", "%b %d, %Y"):
                try:
                    return datetime.strptime(m.group(1), fmt).date()
                except ValueError:
                    continue
    return None


def _bea_period(tp: str) -> tuple[int, int, str] | None:
    m = re.fullmatch(r"(\d{4})([MQ])(\d{1,2})", (tp or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(3)), m.group(2)


def bea_value(mp: Mapping, body: dict, ref: tuple[int, int], release_day: date,
              title: str) -> tuple[str, float] | None:
    """BEA NIPA GetData JSON -> value at `ref` for the mapping's line."""
    res = (body.get("BEAAPI") or {}).get("Results") or {}
    if isinstance(res, list):
        res = res[0] if res else {}
    if res.get("Error") or (body.get("BEAAPI") or {}).get("Error"):
        raise ValueError(f"BEA error: {res.get('Error') or body['BEAAPI'].get('Error')}")
    _table, line_rx = mp.series.split("|", 1)
    lrx = re.compile(line_rx, re.I)
    pts: dict[tuple[int, int], Decimal] = {}
    for row in res.get("Data") or []:
        if not lrx.search(str(row.get("LineDescription", "")).strip()):
            continue
        per = _bea_period(row.get("TimePeriod", ""))
        v = _dec(row.get("DataValue"))
        if per is None or v is None:
            continue
        key = (per[0], per[1])
        pts.setdefault(key, v)          # first matching line wins (line 1 before subtotals)
    if not pts or max(pts) != ref:
        return None
    # A second / third GDP estimate covers the SAME quarter as the previous
    # one, so the period check can't tell a stale table from today's revision.
    # Require BEA's "Last Revised" note to be the release day in that case.
    revised = _bea_last_revised(body)
    is_first_estimate = mp.freq == "M" or title.strip().lower().startswith("advance")
    if revised is not None and revised < release_day:
        return None
    if revised is None and not is_first_estimate:
        log.warning("official_actuals: BEA %s has no 'Last Revised' note — can't confirm "
                    "this is the %s estimate, skipping", mp.series, title)
        return None
    if mp.transform == "bea_pct":
        return fmt_pct(pts[ref], 1)
    if mp.transform == "bea_mom_pct":
        prev = pts.get(_prev_month(*ref, 1))
        ch = pct_change(pts[ref], prev) if prev is not None else None
        return fmt_pct(ch, 1) if ch is not None else None
    return None


# --- provider ---------------------------------------------------------------

class OfficialActuals:
    """Per-run provider. fetch() never raises; BLS series are fetched in one
    batched POST per run (prefetch) to stay inside the keyless daily limit."""

    def __init__(self, timeout: float = DEFAULT_TIMEOUT_S,
                 bls_key: str | None = None, bea_key: str | None = None):
        self.timeout = float(timeout)
        self.bls_key = bls_api_key() if bls_key is None else bls_key
        self.bea_key = bea_api_key() if bea_key is None else bea_key
        self._bls: dict[str, dict[tuple[int, int], dict]] = {}
        self._bls_failed: set[str] = set()
        self._bea_warned = False

    # BLS ------------------------------------------------------------------
    def _bls_fetch(self, series: Iterable[str], ref_year: int) -> None:
        want = sorted({s for s in series if s not in self._bls and s not in self._bls_failed})
        if not want:
            return
        payload: dict[str, Any] = {"seriesid": want, "startyear": str(ref_year - 1),
                                   "endyear": str(ref_year)}
        if self.bls_key:
            payload["registrationkey"] = self.bls_key
            payload["calculations"] = True
        try:
            r = _http_post_json(BLS_URL, payload, timeout=self.timeout)
            r.raise_for_status()
            parsed = parse_bls_response(r.json())
        except Exception as e:   # network / HTTP / quota / JSON — warn, never raise
            log.warning("official_actuals: BLS fetch failed for %s: %s", ",".join(want), e)
            self._bls_failed.update(want)
            return
        for sid in want:
            if sid in parsed:
                self._bls[sid] = parsed[sid]
            else:
                self._bls_failed.add(sid)

    def prefetch(self, events: Iterable[Any]) -> None:
        """Batch every BLS series the given events need into one request."""
        by_year: dict[int, set[str]] = {}
        for ev in events:
            mp = find_mapping(getattr(ev, "title", ""), getattr(ev, "country", ""))
            if mp and mp.source == "bls":
                by_year.setdefault(expected_month(ev.dt_utc)[0], set()).add(mp.series)
        for y, sids in by_year.items():
            try:
                self._bls_fetch(sids, y)
            except Exception as e:   # pragma: no cover - _bls_fetch already guards
                log.warning("official_actuals: prefetch failed: %s", e)

    # Fed -------------------------------------------------------------------
    def _fed(self, ev) -> tuple[str, float, str] | None:
        day = release_date_et(ev.dt_utc)
        ymd = day.strftime("%Y%m%d")
        for suffix, impl in (("a", False), ("a1", True)):
            url = FED_URL.format(ymd=ymd, suffix=suffix)
            try:
                r = _http_get(url, timeout=self.timeout)
            except Exception as e:
                log.warning("official_actuals: Fed page fetch failed %s: %s", url, e)
                continue
            if r.status_code == 404:
                continue                       # not published (yet)
            if r.status_code != 200:
                log.warning("official_actuals: Fed page %s HTTP %s", url, r.status_code)
                continue
            upper = parse_fomc_upper(r.text, day, implementation_note=impl)
            if upper is not None:
                text, val = fmt_pct(upper, 2)
                return text, val, day.isoformat()
        return None

    # BEA -------------------------------------------------------------------
    def _bea(self, mp: Mapping, ev) -> tuple[str, float, str] | None:
        if not self.bea_key:
            if not self._bea_warned:
                log.info("official_actuals: BEA_API_KEY not set — BEA events (GDP/PCE) "
                         "have no official actual")
                self._bea_warned = True
            return None
        table = mp.series.split("|", 1)[0]
        if mp.freq == "Q":
            ref = expected_quarter(ev.dt_utc)
            ref_s = f"{ref[0]}Q{ref[1]}"
        else:
            ref = expected_month(ev.dt_utc)
            ref_s = f"{ref[0]}-{ref[1]:02d}"
        params = {"UserID": self.bea_key, "method": "GetData", "DataSetName": "NIPA",
                  "TableName": table, "Frequency": mp.freq,
                  "Year": f"{ref[0] - 1},{ref[0]}", "ResultFormat": "JSON"}
        try:
            r = _http_get(BEA_URL, params=params, timeout=self.timeout)
            r.raise_for_status()
            got = bea_value(mp, r.json(), ref, release_date_et(ev.dt_utc), ev.title)
        except Exception as e:
            log.warning("official_actuals: BEA %s fetch failed: %s", table, e)
            return None
        if got is None:
            log.info("official_actuals: BEA %s has no fresh %s value yet for %s",
                     table, ref_s, ev.title)
            return None
        return got[0], got[1], ref_s

    # public ----------------------------------------------------------------
    def fetch(self, ev) -> OfficialActual | None:
        try:
            return self._fetch(ev)
        except Exception as e:      # defensive: never raise into calendar_check
            log.warning("official_actuals: unexpected error for %s: %s",
                        getattr(ev, "title", "?"), e)
            return None

    def _fetch(self, ev) -> OfficialActual | None:
        mp = find_mapping(ev.title, ev.country)
        if mp is None:
            return None
        floor = _SURPRISE_FLOOR.get(mp.transform, 0.0)
        if mp.source == "bls":
            ref = expected_month(ev.dt_utc)
            self._bls_fetch([mp.series], ref[0])
            pts = self._bls.get(mp.series)
            if not pts:
                return None
            got = bls_value(mp, pts, ref)
            if got is None:
                why = ("comparison month missing at BLS" if max(pts) == ref
                       else "not published yet (stale rejected)")
                log.info("official_actuals: BLS %s latest=%s, need %d-%02d for %s — %s",
                         mp.series, "%d-%02d" % max(pts), ref[0], ref[1], ev.title, why)
                return None
            return OfficialActual("BLS", mp.series, got[0], got[1],
                                  f"{ref[0]}-{ref[1]:02d}", floor)
        if mp.source == "fed":
            got3 = self._fed(ev)
            if got3 is None:
                return None
            return OfficialActual("FED", "FOMC", got3[0], got3[1], got3[2], floor)
        if mp.source == "bea":
            got3 = self._bea(mp, ev)
            if got3 is None:
                return None
            return OfficialActual("BEA", mp.series.split("|", 1)[0], got3[0], got3[1],
                                  got3[2], floor)
        return None
