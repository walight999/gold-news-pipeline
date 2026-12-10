# Gold News Intelligence Pipeline

RSS news + ForexFactory economic calendar + FRED actuals →
LINE Flex Messages, scored, deduped, rate-limited, and **translated to Thai**.

Runs on **GitHub Actions** (free for public repos), stores state in
**Google Sheets**, pushes to **LINE Messaging API**. ~$0 / month at current
scale; Claude translation costs ~$1–3 / month if enabled (optional).

> **Output language:** Thai 🇹🇭. Flex bubble labels and inline translations
> are hard-coded Thai. If you need English / another language, fork and
> i18n `src/line_flex.py`. Source headlines themselves stay original.

## Run modes

```
python -m src.main --mode cron              # */5 min — RSS fetch + cluster + score
python -m src.main --mode event             # Tier-0 hot loop (30 min) — fired by Calendar Bot
python -m src.main --mode digest            # build digest if now_ict ∈ ±5m of a slot
python -m src.main --mode calendar_daily    # push today's economic calendar (06:30 ICT)
python -m src.main --mode calendar_check    # T-15min pre + post-release sweep (every 10 min Mon-Fri)
python -m src.main --mode weekly_preview    # push next week's calendar (Sat 06:30 ICT)
python -m src.main --mode eod_recap         # daily recap (22:00 ICT)
python -m src.main --mode watchdog          # self-monitor — alert on silent failure
python -m src.main --mode verify_sources    # manual health audit of all sources
python -m src.main --mode maintain          # daily — purge stale event_state / sent_log
```

## Workflows (UTC schedules)

| Workflow | Cron | Purpose |
|---|---|---|
| `news-cron` | `*/5 * * * *` | RSS fetch + cluster + Flex push |
| `event-mode` | `repository_dispatch` type=`news-event-mode` | Tier-0 hot poll (30 min, fired ~5 min before CPI/NFP/FOMC) |
| `calendar-daily` | `5 17 * * *` (= 00:05 ICT) + `40 21 * * *` (= 04:40 ICT) | Today's calendar Flex with XAU/DXY snapshot — pushed twice/day (start-of-day + pre-session) so you never miss 00:00-04:00 events |
| `calendar-check` | `*/10 * * * 1-5` | Pre-release (T-15) + post-release alerts with FRED actuals |
| `weekly-preview` | `30 23 * * 5` (= Sat 06:30 ICT) | Next week's high-impact calendar |
| `eod-recap` | `0 15 * * 1-5` (= 22:00 ICT) | Daily news + price summary |
| `watchdog` | `*/30 * * * *` | Pipeline self-monitor — alerts on silent failure |
| `maintain` | `0 16 * * *` (= 23:00 ICT) | Purge old `event_state` + `sent_log` |

GitHub free-tier cron drops ~96% of `*/5 * * * *` slots — if you need
reliable cron, drive `news-cron` from a Google Apps Script trigger via
`workflow_dispatch`. See [docs/INTEGRATION_CALENDAR_BOT.md](docs/INTEGRATION_CALENDAR_BOT.md).

## Repository secrets

| Secret | Required | Purpose |
|---|---|---|
| `LINE_CHANNEL_TOKEN` | yes | LINE Messaging API channel token |
| `LINE_NEWS_TARGET` | yes | userId / groupId for news + calendar pushes |
| `LINE_HEALTH_TARGET` | yes | userId / groupId for health warnings + recoveries |
| `GSHEET_ID` | yes | Google Sheet ID for state tabs |
| `GSHEET_CREDS` | yes | Service-account JSON (full file pasted in) |
| `FRED_API_KEY` | optional | Enables actual values + surprise calc in post-release alerts. Free signup at https://fred.stlouisfed.org/docs/api/api_key.html |
| `BLS_API_KEY` | optional | Official BLS actuals (CPI/PPI/jobs) work WITHOUT a key at BLS's keyless daily limit; a free key (https://data.bls.gov/registrationEngine/) raises the limit and uses BLS's own percent-change figures. |
| `BEA_API_KEY` | optional | Official BEA actuals (GDP q/q, GDP price index, PCE price index, personal income/spending). Without it those events get no official actual (FRED/directional fallback). Free key: https://apps.bea.gov/API/signup/ — add it under Settings → Secrets and variables → Actions → New repository secret `BEA_API_KEY`. |
| `ANTHROPIC_API_KEY` | optional | Claude Haiku for higher-quality Thai translation (finance jargon + correct proper-noun forms like ทรัมป์ / ปูติน / สี จิ้นผิง). Falls back to free Google Translate when unset. |

## Google Sheet tabs (auto-created on first run)

- `source_state` — per-source fetch timestamps + ETags + pipeline heartbeat + FF scraper health
- `event_state` — clustered news events with scores
- `sent_log` — idempotency for LINE pushes (30-day retention)
- `delivery_daily` — one row per ICT day: cards sent, cards that failed to land,
  and the per-route split. Rolled up from `sent_log` by `--mode maintain`
  **before** the purge, so the delivery history outlives the 30-day ledger
  (~365 rows/year). `by_route` is a JSON blob, so a new route type never needs a
  schema migration on a tab that already carries history.
- `calibration_log` — every score ≥ 2 event + every calendar verdict (180-day
  retention). Per release: XAU base price (pre-print bar), returns at +5m /
  +15m / +30m / **+1h**, and — for calendar rows — `actual` vs `forecast` with
  the `surprise` label (beat / miss / in-line), so reactions can be sliced by
  surprise class. Returns are backfilled in two stages (5/15/30m at ≥35 min,
  60m at ≥65 min) and never recomputed once measured.
- `health_log` — per-(source, warning_type) warning records, incl. watchdog
- `translation_cache` — SHA-keyed Thai translation cache (TTL 24h, 2000-row cap).
  The `hits` column counts **writes**, not reads — the cache hit *rate* is in the
  `classifier cache N/M hits` line each run logs, not in this tab.
- `content_log` — **append-only** quality ledger: one row per news card sent
  (full Thai copy) *and* per digest candidate the classifier rejected (with the
  reason in `flags`). The operator reviews rows and fills the `fb_*` columns —
  `fb_ok` y/n, `fb_type` (typo / translation / tone / display / impact /
  irrelevant / **missed** for wrongly-rejected), `fb_fix`, `fb_note`. Never
  touched by `flush()`, so feedback is never clobbered. Impact outcome lives in
  `calibration_log` (join on `event_id`), not here.

Detailed setup: [docs/SETUP_SHEETS.md](docs/SETUP_SHEETS.md).
LINE channel setup: [docs/SETUP_LINE.md](docs/SETUP_LINE.md).
Contributing: [CONTRIBUTING.md](CONTRIBUTING.md).

## Sources

| Tier | Source | Role | Status |
|---|---|---|---|
| 0 | `fed` | Federal Reserve policy | ✅ enabled |
| 0 | `bls` | BLS data releases (CPI/NFP/PPI) | ✅ enabled |
| 0 | `ecb` | ECB policy | ✅ enabled |
| 0 | `treasury` | US Treasury yields | ❌ no public RSS endpoint |
| 1 | `bbc_world` | Geopolitics | ✅ enabled |
| 1 | `aljazeera` | Geopolitics | ✅ enabled |
| 1 | `cnbc` | Macro | ✅ enabled |
| 1 | `marketwatch` | Macro | ✅ enabled |
| 1 | `yahoo_finance` | Macro | ✅ enabled |
| 1 | `investing_general` | Macro | ✅ enabled |
| 1 | `investing_cb` | Central banks | ✅ enabled |
| 1 | `investing_commodities` | Commodities | ✅ enabled |
| 2 | `benzinga` | Fast newsflow | ❌ Cloudflare 403 since 2026-06-19 |
| 2 | `forexlive` | Trader-macro | ✅ enabled |
| 2 | `fxstreet` | Gold-bias commentary | ✅ enabled |
| 3 | `kitco` | Gold context | ❌ Kitco discontinued free RSS |

Edit `config/sources.yaml` to flip `enabled: true/false`.

A source that keeps failing is polled less often, not forever at its configured
cadence: after 5 consecutive errors `fetcher.effective_poll_min` doubles the
interval per additional 5-error streak, capped at 6h. The streak resets to 0 on
the first success, so a source recovering from a transient outage returns to
full cadence on its own.

## Phase 1 invariants (locked)

- `event_id = hash(topic_bucket + entity + direction_label + 15m_bucket)` —
  headline NOT in the key.
- Rate-limit 5 BREAKING+ALERT / 15 min; overflow downgrades to digest
  (never dropped).
- Always-pass: Tier 0 official scheduled (CPI/NFP/FOMC) + score-5 confirmed.
- One state load per run; batch flush only changed rows; `updated_at` on
  every row.
- Freshness anchor uses earliest `published_ts` (not `first_seen_ts`) to
  prevent false breaking on cold start.
- Quiet hours 04:00–05:00 ICT — pushes (except daily calendar at 04:40)
  are suppressed during the market-close window.

## Opt-in tightening

If single-source BREAKING (typically ForexLive) is too noisy:

```yaml
# config/schedule.yaml
routing:
  breaking_require_confirmation: true   # default false
```

When true, score ≥ 4.5 events that aren't from an official source AND
don't have source_count ≥ 2 are downgraded to ALERT (still pushed but
visually less alarming).

## Thai translation

Breaking / Alert / Digest events carry inline Thai title + summary so the
trader gets full context without clicking through.

Two-backend waterfall:

1. **Claude Haiku** (when `ANTHROPIC_API_KEY` is set) — best quality.
   Explicit in-prompt glossary covers 25+ proper nouns (Trump → ทรัมป์,
   Xi Jinping → สี จิ้นผิง, Putin → ปูติน, Powell → พาวเวลล์, Lagarde →
   ลาการ์ด, etc.), countries (จีน / รัสเซีย / สหรัฐ / ยุโรป), and 40+
   finance terms (เงินเฟ้อ, ภาวะถดถอย, อัตราผลตอบแทน, สินทรัพย์ปลอดภัย,
   ท่าทีเข้มงวด/ผ่อนคลาย, ลด/ขึ้นดอกเบี้ย, ฯลฯ).
2. **Google Translate** (free, fallback) — kicks in when Claude fails or
   the API key isn't set. Post-process regex catches the most common
   English-name leaks (Trump / Putin / Powell / etc.) since Google
   doesn't follow our prompt.

**CJK leak validator**: rejects any translation that contains Chinese /
Japanese / Korean script characters. Reuters-style sources sometimes
carry Chinese names verbatim (习近平) — Claude transliterates them
properly; Google passes them through unchanged, so the validator forces
fallback to ensure pure Thai output.

## FRED-backed post-release

When `FRED_API_KEY` is set, post-release alerts upgrade from directional
guidance to a specific verdict using the released number:

```
📊 Released — Watch              Just released
─────────────────────────────────
🕐 21:30 ICT · [High] · USD
Core CPI m/m
Actual    Forecast    Previous
+0.5%      0.3%        0.4%
─────────────────────────────────
🟢 BEAT vs forecast
Gold Impact: 🔴 Bearish gold
Higher inflation lifts USD/yields
```

16 series supported — CPI / Core CPI / PCE / Core PCE / PPI / Core PPI /
Retail Sales / Durable Goods / NFP / Unemployment Rate / Initial Claims /
Continuing Claims / Building Permits / Housing Starts / GDP q/q /
Fed Funds.

## Official-source actuals (since 2026-12-10)

The ForexFactory calendar **web page** answers every automated request with
HTTP 403 since ~2026-12-02 — FF refuses automated access and the pipeline does
not try to get around it. The FF weekly JSON feed (schedule + forecast) is a
separate published feed and is unaffected. Released-card actuals now come from
the publishing agency (`src/official_actuals.py`), in this order:

1. **Official** — BLS Public Data API v2, the Fed's FOMC statement page, BEA API.
2. **FRED** — series the official provider doesn't map (claims, retail sales,
   durables, housing) or when the agency hasn't updated yet.
3. FF page scrape — kept in the code, **off** (`calendar.ff_actuals_scrape_enabled: false`).
4. Directional-only card.

| FF title (USD) | Source | Series / page | Shown as |
|---|---|---|---|
| CPI m/m · Core CPI m/m | BLS | CUSR0000SA0 · CUSR0000SA0L1E (SA, m/m 1dp) | `0.3%` |
| CPI y/y · Core CPI y/y | BLS | CUUR0000SA0 · CUUR0000SA0L1E (NSA vs 12 mo earlier) | `2.9%` |
| PPI m/m · Core PPI m/m | BLS | WPSFD4 · WPSFD49104 (final demand / less foods & energy) | `0.1%` |
| Non-Farm Employment Change | BLS | CES0000000001 (monthly diff, thousands) | `64K` |
| Unemployment Rate | BLS | LNS14000000 | `4.1%` |
| Average Hourly Earnings m/m | BLS | CES0500000003 | `0.3%` |
| Federal Funds Rate | Fed | pressreleases/monetaryYYYYMMDDa.htm (→ a1 implementation note), upper bound | `4.25%` |
| Advance/Prelim/Final GDP q/q | BEA* | NIPA T10101 line "Gross domestic product" | `4.3%` |
| GDP Price Index q/q | BEA* | NIPA T10107 | `2.1%` |
| PCE / Core PCE Price Index m/m | BEA* | NIPA T20807 | `0.2%` |
| Personal Income / Spending m/m | BEA* | NIPA T20600 (m/m of levels) | `0.4%` |

\* needs the optional `BEA_API_KEY` secret; without it these return nothing.

**No official mapping** (FRED or blank): Unemployment Claims (DOL's official
ETA-539 data lags the Thursday release by weeks → stays on FRED ICSA), ISM,
UoM, ADP, JOLTS, Retail Sales, Durables, housing, and every non-USD event.
calendar_check logs `no official mapping for <ccy> <title>` for each.

**Freshness guard:** a value is accepted only if its reference period is the
one this release covers (monthly → the month before the release month, GDP →
the last completed quarter + BEA's "Last Revised" date for 2nd/3rd estimates,
FOMC → page dated the decision day). A stale value never posts; the card is
held and falls back as before.

**Missing-actual alarm:** a High-impact USD release still without an actual
30 min after the print logs a `WARNING` and, when a source is mapped, sends one
ops Telegram DM (`OPS_TG_BOT_TOKEN`/`OPS_TG_CHAT_ID`, env-gated). Config:
`calendar.official_actuals` in `config/schedule.yaml`.

## Self-monitoring

The `watchdog` workflow runs every 30 min and reads two health signals
written by `run_once` and `ff_scraper`. It pushes a LINE health alert
when:

- **`watchdog_silence`** — heartbeat hasn't ticked in >25 min. Cron stopped
  firing, OR Sheet writes failed, OR the runner crashed.
- **`watchdog_no_items`** — heartbeat is fresh but 0 items have been
  fetched across all sources for >180 min. All scrapers dead simultaneously
  (network down, Cloudflare blocking, RSS endpoints all dead at once).
- **`ff_scraper_dead`** — FF HTML scraper returned 0 events 3 times in
  a row. Cloudflare tightened, or FF changed the HTML schema — post-release
  actuals for non-FRED events (PMI, BoC/BoE/SNB decisions) go silent.

Cooldown-gated (120 min) so it won't spam during an extended outage. A
recovered bubble is pushed automatically when each warning clears.

## Robustness

- **Sheets API retry** — `gspread` calls (open, worksheet, get_records,
  update, clear) auto-retry on 429/5xx with exponential backoff. Captured
  live on 2026-05-22 — a single 503 was failing the calendar workflow
  entirely until this was added.
- **yfinance retry** — price snapshots retry 3× with 1.5s/3s backoff on
  any exception (Yahoo backend is famously flaky).
- **Translation cache** — `translation_cache` tab keyed by SHA-256 of the
  source text. Same RSS title across multiple cron runs gets translated
  exactly once. Reduces Claude API spend ~70% at current scale.
- **FF scraper health row** — `_ff_scraper` row in `source_state` tracks
  scrape success / failure streak; watchdog promotes 3 in a row to a
  LINE alert.

## Calendar Bot v2.6 integration

Event-mode is fired by `repository_dispatch`. To wire your existing
GoldBot Calendar V2 (GAS) to fire it ~5 min before high-impact releases,
see [docs/INTEGRATION_CALENDAR_BOT.md](docs/INTEGRATION_CALENDAR_BOT.md).

## Roadmap

- **Phase 3 (deferred):** Backfill `xau_return_5m / 15m / 30m` in
  `calibration_log` from a price feed → calibrate `base_impact` and
  per-source weights from real reaction data. Needs ~2 months of data.
- **Phase 4 (deferred):** Benzinga websocket / webhook for sub-minute
  newsflow; LINE webhook commands (requires Cloudflare Workers hosting);
  Apify Twitter relay.

## Limitations

- **Output is Thai-locked** — Flex labels in `src/line_flex.py` are
  hard-coded Thai. Fork + i18n to localize.
- **LINE setup is non-trivial** — you need a LINE Messaging API
  channel + a userId / groupId to push to. See
  https://developers.line.biz/.
- **Google Sheets quota** — Sheets API allows 60 reads + 60 writes per
  minute per user. At current scale (1 cron / 5 min, batched writes) this
  is comfortably within limits, but if you fork and add high-frequency
  modes, watch for 429s.
- **GitHub Actions cron drops** — free-tier `*/5` cron drops ~96% of
  slots during peak hours. Use a GAS dispatcher (see above) for reliable
  triggering.
- **No price-feed bar cache** — yfinance retries 3× then renders "no
  data". A small in-memory snapshot cache would smooth this further.

## Local development

```
git clone https://github.com/walight999/gold-news-pipeline
cd gold-news-pipeline
pip install -r requirements.txt
cp .env.example .env       # fill in values
pytest -q                  # 81 tests
python -m src.main --mode cron
```

## License

MIT — see [LICENSE](LICENSE). Use, modify, redistribute freely; just
keep the copyright notice. PRs welcome.
