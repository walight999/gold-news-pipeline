# Pipeline reference

Moved from `CLAUDE.md` on 2026-12-24, text unchanged. It mixes current behaviour with dated history, so check the code before relying on a detail.

---

# CLAUDE.md — gold-news-pipeline

Project memory for Claude. Read this first when working in this repo.

## What this is

Gold/XAUUSD news intelligence pipeline. RSS + X/Twitter + ForexFactory calendar
→ score/dedup/route → **Thai LINE Flex alerts** + a **social feed → X autopost**.
Runs on GitHub Actions, state in Google Sheets, output to LINE + X. Owner trades
gold; output language is **Thai**.

- **Repo:** github.com/walight999/gold-news-pipeline (PUBLIC, MIT)
- **Sheet (state + social_feed):** docs.google.com/spreadsheets/d/136Lsfx0OshKXBmi1PMXWNX1w66udrZuzKX7RSL5AONQ
- **Brand X account:** @tradetongkam

## Data flow

```
RSS (16 sources) + Apify X (7 accounts) + ForexFactory
        │  fetcher.py (conditional GET) / apify_source.py
        ▼
normalize → dedup.cluster → scorer.score → router.decide
        │
        ├─► LINE: breaking / alert / digest(=newsupdate) / eod_recap / health
        │     news_alert.classify_and_rewrite (Claude Sonnet 5 → Thai), line_flex, line_client
        │     → LINE_NEWS_TARGET = "U160…(1:1),C7b49469…(group 'News Update')"
        │     ⚠ Routing since 2026-07-18 (main._group_targets / _private_target):
        │       news cards (breaking/alert/digest/calendar/weekly) → group C… ONLY;
        │       1:1 U… carries private/ops only (eod_recap, scorecard, health).
        │       Reason: free-tier quota bills per recipient; dual-target news
        │       exhausted the 2026-07 quota mid-month (LINE 429 all pushes).
        │     ⚠ Quota gate (line_client.quota_allows): since 2026-09-28 the FULL
        │       monthly quota is used — no early shedding. Only a real 429 this
        │       month stops pushes (all but breaking/alert, which keep probing).
        │       Tune next month from delivery_daily. Telegram copies are
        │       INDEPENDENT — they still deliver when the LINE copy is shed.
        │
        └─► social_feed sheet tab: tweet_writer composes a @tradetongkam-voice
              draft → operator types `yes` in `approved` → social_post posts to X
```

Economic **calendar + upcoming** are owned by the pipeline again as of
2026-06-24 (MIGRATED back off the GAS `newsupdate-linebot`, which is now retired
— all its triggers removed). The move to GAS was only to beat GitHub's cron
throttle on the T-15 window; cron-job.org now drives `calendar_check` every
10 min reliably 24/7, so the pipeline hits T-15 on time without GAS.
- `calendar_check` is **active for BOTH pre- and post-release**
  (`calendar.pre_release_enabled: true`). Pre = T-15 upcoming card (window
  [15,25) min, broad `pre_release_currencies` + High/Medium, deduped by sent_log
  `precal:{id}`); post = Released News (actuals + XAU reaction).
- **Actuals since 2026-12-10 = official agencies** (`official_actuals.py`: BLS API
  v2 / Fed FOMC statement page / BEA API w/ optional `BEA_API_KEY`) → FRED →
  directional. The FF calendar PAGE 403s automated access since ~2026-12-02 —
  do NOT work around it; its scrape is off (`calendar.ff_actuals_scrape_enabled`).
  Exact reference-period freshness guard; High USD release with no actual
  >30 min → WARNING + ops Telegram (`calendar.official_actuals`). README has the
  coverage table.
- `calendar_daily` sends ONE card/day at 04:40 ICT (21:40 UTC, the "main" slot;
  the early 00:05 slot is unscheduled). Driven on time by a cron-job.org job.
- `ff_gas_thisweek`/`ff_gas_weekly` are **disabled** (they only fed the retired
  GAS; the pipeline fetches FF directly via `cal.fetch_calendar`).

## Working conventions (IMPORTANT)

- **Never push to `main` directly** — the harness blocks it. Always: branch →
  commit → `gh pr create` → `gh pr merge --squash --delete-branch` → back to main.
- **Run `python -m pytest tests/ -q` before every commit.** Keep it green.
- **One session per checkout.** Parallel Claude sessions must each use their
  own `git worktree` — a shared tree lets `git add -A` sweep another
  session's WIP into your commit (happened 2026-10-11). Stage by path.
- End commit messages with `Co-Authored-By: Claude Fable 5 <noreply@anthropic.com>`.
- Thai test strings: write test files with the Write tool (UTF-8), NOT bash
  heredocs (Windows cp874 mangles Thai).
- Best-effort side features (social_feed, apify, tweet_writer) must **never**
  crash the news run — wrap in try/except, return None/[] on failure.

## CLI modes (`python -m src.main --mode X`)

`cron` (default, RSS+Apify+route, every 5 min) · `event` (high-freq window) ·
`digest` · `eod_recap` (23:00 ICT) · `weekly_preview` (Sat) · `verify_sources`
(weekly health probe) · `maintain` (purge) · `watchdog` (self-monitor) ·
`social_post` (post approved drafts to X, cron */20) · `social_seed` (append one
test draft) · `squawk_mirror` (mirror @FirstSquawk's LIVE gold-relevant headlines
→ @tradetongkam Thai tweets, re-voiced by tweet_writer; realtime auto-post that
runs ALONGSIDE daily_brief, bypasses the score+approval gate; gold-only filter +
per-day cap + own `squawk_log` dedup tab; env-gated APIFY_TOKEN+ANTHROPIC+X creds;
cron */15; config `sources.yaml → squawk:` — see `docs/SQUAWK-MIRROR.md`) ·
`daily_brief` (one pool → 3 @tradetongkam artifacts [tweets/FB
article/video script] → one Notion review page, cron 07:30 ICT; env-gated on
`NOTION_TOKEN`+`NOTION_BRIEF_PARENT`, dry-run writes `snapshots/daily_brief_*.md`;
uses Sonnet `BRIEF_MODEL` for fluent Thai — see `docs/DAILY-BRIEF.md`) ·
`fb_post` (Phase 2: post the daily_brief FB article once its Notion approval
checkbox is ticked, hourly; env-gated on `FB_PAGE_ID`+`FB_PAGE_TOKEN`+`NOTION_TOKEN`,
reads `daily_brief_log` sheet, fail-closed) ·
`video_brief` (Phase 3: latest brief's video_script → JSON2Video faceless reel
[Thai TTS + karaoke subs + Pexels b-roll/cards]; 00:50 UTC; env-gated
`JSON2VIDEO_KEY`+opt `PEXELS_API_KEY`; dry-run writes video_payload snapshot;
stamps `daily_brief_log.video_url` + attaches MP4 to Notion) ·
`reel_post` (Phase 3b: post the rendered MP4 as a FB Reel once "อนุมัติบทพูด video"
is ticked, hourly; env-gated same as fb_post; `post_reel` UNVERIFIED-live) ·
`artwork` (OPTIONAL/dormant: auto OpenAI image gen → Drive host; the PRIMARY
artwork flow is manual — daily_brief embeds the calendar-poster prompt in the
Notion page, operator gens in ChatGPT web + drops the image, posters read it via
`fb_publish.get_page_image`; see `docs/ARTWORK.md`) ·
`tweet_post` (post approved daily-brief tweets to X once each 'Tweet N' Notion
checkbox is ticked, hourly; lead tweet carries the artwork; env-gated X creds +
`NOTION_TOKEN`; reads `daily_brief_log` tweets/tweets_posted, fail-closed) ·
`calendar_daily` (one card/day, 04:40 ICT) · `calendar_check` (**pre- T-15 + post Released News**) ·
`scorecard` (EOD directional-accuracy of calendar verdicts → **1:1 only**, 23:45 ICT) ·
`macro` (compute + POST the multi-factor macro state to the CHUM alert-bot worker, every 6h) ·
`content_review` (**weekly self-review → 1:1 only**: reads content_log fb_* +
sent_log + calibration_log, rule-generated "สิ่งที่อยากให้แก้" — every
suggestion cites its evidence; plus zero-cost **auto-QC** over the week's sent
Thai copy (untranslated headline / CJK leak / raw glossary name / em-dash /
wire-caps / empty body) so the card has findings even with zero human
feedback. **Primary delivery = Saturday ≥10:00 ICT piggyback inside run_once's
weekend-heartbeat branch** (the dispatcher already fires cron every 5 min on
weekends — no cron-job.org entry needed); the content_review workflow (Sat
03:30 UTC + dispatch) is the backup. Idempotent per ISO week).

## Macro push — feeding the CHUM alert-bot (Pillar C, 2026-06-28)

`--mode macro` (`macro_push.py`) computes the LIVE half of the alert-bot's
multi-factor model (the offline backtest is `backtest/multifactor.py` in the
CHUM alert-bot repo) and POSTs the latest per-asset state to the worker's
`/webhook/macro/<secret>`. The worker stores it in KV (48h TTL) and tags every
Pine signal with the macro context at alert time, so its Pillar B/C can learn
whether macro-aligned signals grade better.
- Factors fused with priors `WEIGHTS = macro .45 / tech .20 / risk .15 / news .20`
  (MUST match multifactor.py — Pillar C learns deviations FROM these). macro =
  real-yields/USD/breakeven/gold-silver; tech = EMA cross; risk = VIX/SPX; **news =
  the pipeline's edge** — net `direction_label` of recent `event_state` events
  (0 in the offline backtest, live here).
- **Env-gated + best-effort.** Inert until BOTH `MACRO_WEBHOOK_URL`
  (`https://api.justchum.com`) and `MACRO_WEBHOOK_SECRET` (= the worker's
  `TRADINGVIEW_SECRET`) are set as GH secrets. A sheet-read failure just leaves
  news=0; nothing here ever blocks the news run. Workflow: `.github/workflows/macro_push.yml`.

## Scorecard — did the verdict match the tape? (Phase 1, 2026-06-26)

Each Released-News card publishes a verdict (🟢 Bullish / 🔴 Bearish / ⚪ Neutral
for gold). `run_calendar_check` now persists that call to `calibration_log`
(`predicted_dir`, `predicted_verdict_th`, `title`, `country`, and — since
2026-08-13 — `actual`/`forecast`/`surprise` (beat/miss/in-line); key `cal:{id}`,
`first_seen_ts` = release time). The backfill fills `xau_base_price` (pre-print
bar) + returns at 5/15/30/60m in TWO stages (`_backfill_due`): 5/15/30m once
≥35 min old, 60m once ≥65 min; measured values are never recomputed
(fill-only-empty). ⚠ New calibration_log columns must be APPENDED at the END
of SCHEMAS (after `updated_at`) — inserting mid-schema shifts old rows'
trailing cells under the wrong header (the 2026-06-26 title-shift, 2826 rows). `--mode scorecard` (`scorecard.py`
pure logic) grades each call vs the actual 15m move (flat band 0.10%), writes the
daily aggregate to the `scorecard_daily` tab, and pushes a summary Flex to the
**1:1 chat only** (never the group — it's private model introspection). Accuracy =
correct/(correct+wrong); neutral calls + sub-band moves are ⚪ excluded. RSS/news
rows have no `predicted_dir` so they're naturally out of scope. Off-hours releases
with no 15m bar show as ⏳ pending, not wrong.

## Key modules

- `main.py::run_once` — the cron pipeline (fetch→normalize→cluster→score→route→send).
- `apify_source.py` — scrapes X accounts (config `x_accounts`), tweets become
  RSS-shaped entries (tier=2, role=trader_macro). Gated by `APIFY_TOKEN`.
  **2026-09-10 upgrades (see `docs/APIFY-UPGRADES.md`):** generic `run_actor`
  runner + `fetch_truth_social` (Trump posts, config `truth_social`, opt-in) +
  `fetch_url_via_proxy` (Cloudflare-recovery of blocked RSS like Benzinga →
  raw body → `parse_feed`, config `apify_recover`, opt-in). `main._collect_apify_entries`
  drives all three; **event mode bursts X to 3-min cadence + `event_extra_handles`**.
  Validate opt-in sources cheaply with `--mode apify_probe --target x|truth|recover:<id>`
  (one actor call; prints raw keys + mapped entries) BEFORE flipping `enabled: true`.
- `apify_budget.py` — **Apify spend pacing (2026-09-27)**: reads Apify's own
  usage counter (`/v2/users/me/limits`, free) every 30 min → `source_state`
  row `_apify_budget` → level ok / tight (intervals ×2) / exhausted (skip ALL
  Apify calls). Weekend (Sat 05:00→Mon 05:00 ICT) intervals ×3. Watchdog raises
  CRITICAL `apify_budget_exhausted` / routine `apify_budget_high`. Config
  `sources.yaml → apify_budget`. Rule (White): fit the fixed plan limit, never
  raise it. Truth Social is OFF (it was 83% of the 2026-09 spend for ~0 news).
  squawk_mirror reuses the news X scrape's @FirstSquawk tweets (no 2nd call). **2026-09-30 hot windows:** calendar_check publishes `_hot_windows`
  (High-impact USD releases T-10→T+45 + speech windows). Inside: base cadence
  even when tight; outside: ×`quiet_multiplier` (1.5) and the last
  `hot_reserve_pct` (25%) of the limit is reserved for hot windows only.
  FinancialJuice's own RSS (`financialjuice` source, free, browser UA, org
  x_financialjuice) keeps squawk headlines + speech quotes flowing when
  Apify is out.
- `news_alert.py` — Claude Sonnet 5 classify + Thai rewrite for LINE. **Do not
  repurpose for social** — keep LINE and social independent. Also owns
  `explain_calendar_release()` — short Thai "what this print means for gold"
  for Released-News cards (Claude Haiku → Gemini → None, cached in
  translation_cache `cl…` keys).
- **News Update (digest) — 6 windows, full detail (2026-06-22).** 6 rounds/day
  (04:30/08:30/12:30/16:30/20:30/00:30 ICT, `schedule.yaml::digest.slots_ict`).
  Each round scans the WHOLE 4h window from `event_state` via
  `digest.collect_window_events` (NOT just this run's fetch), sends at most
  `max_cards` (4) events, ONE full-detail Flex bubble each (headline + body
  bullets + source ref) via `line_flex.news_update_carousel`. `event_state`
  gained `title`/`summary`/`url` columns so a stored event renders without a
  re-fetch; re-classifying it is a translation_cache hit. `sent_log` digest
  rows dedup an event across rounds + against breaking/alert.
  `schedule.yaml::digest.exclude_buckets` (2026-08-13) keeps whole topic
  buckets out of the pool — ships as `["other"]`, which was 42% of the eligible
  rows and 0 of 342 digest sends. Digest pool only; breaking/alert unaffected.
- `tweet_writer.py` — separate Claude call composing the @tradetongkam-voice
  tweet (no emoji, analytical, `#ทองวันนี้ #ข่าวทอง #เทรดทอง #ทองคำ`).
- `social_feed.py` — append-only `social_feed` sheet writer + the approval-gated
  `post_pending` (posts via tweepy when `approved`=yes & `posted` empty).
- `daily_brief.py` — `--mode daily_brief`: reads the day's breaking/alert
  social_feed rows → ONE Sonnet call → 3 @tradetongkam artifacts (tweets / FB
  article / video script) → one Notion review page (one to_do per artifact).
  Env-gated (`NOTION_TOKEN`+`NOTION_BRIEF_PARENT`), dry-run = local snapshot.
  On Notion post it also appends a `daily_brief_log` row (page_id + artifacts).
  Docs: `docs/DAILY-BRIEF.md`.
- `fb_publish.py` — Phase 2 FB auto-publish (`--mode fb_post`): reads the FB
  approval checkbox off the brief's Notion page (`is_fb_approved`, fail-closed)
  and posts the stored `fb_article` to the FB Page via Graph API
  (`post_to_page`). Env-gated `FB_PAGE_ID`+`FB_PAGE_TOKEN`(+`NOTION_TOKEN`).
- `video_brief.py` — Phase 3 faceless reel (`--mode video_brief`): `parse_scenes`
  (`[ฉาก N: cue]`) → `resolve_visuals` (typographic card if cue quotes a number,
  else Pexels b-roll, else gradient text — NEVER gold charts) → `build_payload`
  (JSON2Video vertical movie: bg + Thai TTS voice + global karaoke subtitles) →
  `submit_and_wait` renders MP4. Env-gated `JSON2VIDEO_KEY`(+opt `PEXELS_API_KEY`);
  dry-run writes `snapshots/video_payload_*.json` (payload needs live-verify).
  Docs: `docs/VIDEO-BRIEF.md`.
- `pexels.py` — `search_broll(query)` → portrait stock-video URL for macro b-roll
  (central banks / trading floors), env-gated `PEXELS_API_KEY`, best-effort. Only
  macro nouns are ever queried — never gold/charts/internal imagery.
- `image_gen.py` — OpenAI post artwork (`--mode artwork`): `calendar_artwork_prompt`
  / `brief_artwork_prompt` (pure) + `generate()` (Images API, raw HTTP, gpt-image-1
  default / dall-e-3 via `IMAGE_MODEL`). Env-gated `OPENAI_API_KEY`. **`BRAND_STYLE`
  guardrail bans AI human faces** (no-ai-slop) — illustrative/infographic only.
  `--mode artwork` → gen → Drive host → stamp `daily_brief_log.artwork` + attach
  to Notion; `fb_post` posts it as a PHOTO (caption=article) when present.
  Workflow `artwork.yml` (00:55 UTC). Docs: `docs/ARTWORK.md`.
- `drive_upload.py` — Google Drive image host reusing the service account
  (`GSHEET_CREDS`, `drive` scope): `upload_png` (+ anyone-reader) → file id,
  `view_url` (Notion embed), `download` (authenticated bytes for FB/X upload —
  hotlinks are flaky). Best-effort. `fb_publish` gained `post_photo` (bytes →
  `/{page}/photos`) + `attach_image_to_notion`; `social_feed.x_post(text, media=)`
  now takes image bytes. `daily_brief_log` +`artwork` col. UNVERIFIED-live.
- `fb_publish.py` also owns Phase 3b: `is_approved(page,tok,label)` (generic
  checkbox read; `VIDEO_APPROVE_LABEL`), `attach_video_to_notion` (append MP4 to
  the brief page), `post_reel` (3-phase `/{page}/video_reels`, UNVERIFIED-live).
  `daily_brief_log` gained `video_url`+`reel_posted` columns.
- `store.py` — Google Sheets state. `flush()` clears+rewrites whole tabs (so the
  social feed uses `append_feed`/`set_feed_cell` instead, never clobbered).
  ⚠ `upsert()` **replaces** the row (rebuilt from `SCHEMAS`; absent keys become
  `""`) — to keep a column you didn't compute, read the stored row and carry it
  forward. It also has a **no-op guard**: an upsert identical to the loaded row
  doesn't dirty the tab, and `all_rows()` hands out **live references** into
  `store.data`, so mutating a row in place makes the guard see no change and
  `flush()` skips the whole tab (the silent 2026-07-15→08-13 backfill outage).
- `delivery_stats.py` — rolls `sent_log` up into the `delivery_daily` tab (one
  row per ICT day: sent / failed / per-route JSON) during `maintain`, **before**
  the 30-day purge, so delivery history doesn't expire with the ledger.
- `content_log.py` — append-only `content_log` tab (2026-08-13): every sent
  news card's full Thai copy + every classifier-rejected digest candidate
  (reason in `flags`), with operator feedback columns `fb_ok`/`fb_type`/
  `fb_fix`/`fb_note` (`fb_type=missed` = wrongly rejected). Uses `append_feed`
  like social_feed so `flush()` never clobbers the operator's edits. Impact
  outcome joins `event_id` → calibration_log; don't duplicate numbers here.
- `router.py` — ≥4.5 breaking, ≥3.5 alert (if official or ≥2 orgs), ≥2.5 digest.
- `speech_watch.py` — **speech / statement events with no number** (FOMC
  statement + presser, Fed Chair/members, President Trump, Treasury Sec,
  ECB/BOE/BOJ): calendar_check publishes listening windows (`_speech_windows`
  source_state row; same-currency CB events ≤45 min apart merge into one
  window), news-cron collects live quote headlines (`_speech:<id>` rows), then
  calendar_check sends a mid-way + final card (Sonnet reads the quotes + the
  official FOMC statement from the Fed RSS → Thai summary, tone, gold call).
  Final calls go to calibration_log (`routed_as=speech`, graded from SEND
  time). Config `schedule.yaml → speech:` (update `fed_chair` when it changes).
- `spot_feed.py` — **XAU spot is primary (2026-09-28).** Card XAU level =
  Swissquote spot (price_feed.get_xau_snapshot; day % still from GC=F).
  Graded calibration rows (predicted_dir set: calendar + speech calls) are
  backfilled on Dukascopy 1-min spot (closed hours only; wait ≤3h, then GC=F
  fallback); ungraded news rows stay on the one-fetch GC=F series. The live
  Live moves on cards are SPOT, in $: a Swissquote "spot tape" (source_state
  `_spot_tape`, stamped every news-cron / calendar-check run, 26 h kept) gives
  the price ≤6 min before a release / speech; card move = spot now − that
  (hidden if no base). History lines add the typical 15-min $ range
  (|move| p50–p80 × current spot). Thai-bar (สมาคม) price was removed — not used.
- `release_stats.py` + `research/` — learned release-reaction history and the
  gated composite call on calendar cards; see `docs/RELEASE-LEARNING.md`.

## Config

- `config/sources.yaml` — `sources:` (RSS) + `x_accounts:` (Apify handles,
  intervals, cost guard). `config/keywords.yaml` (topics/scoring),
  `config/schedule.yaml` (slots, rate limits, quiet hours).

## Secrets (GitHub Actions)

`GSHEET_ID`, `GSHEET_CREDS`, `LINE_CHANNEL_TOKEN`, `LINE_NEWS_TARGET`,
`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `FRED_API_KEY`, `APIFY_TOKEN`,
(optional `BLS_API_KEY`, `BEA_API_KEY` for official actuals),
`GAS_WEBAPP_URL`, `GAS_WEBAPP_TOKEN`, and X: `X_API_KEY` `X_API_SECRET`
`X_ACCESS_TOKEN` `X_ACCESS_TOKEN_SECRET` (OAuth 1.0a, @tradetongkam, Read+Write).

**Ops channel (`ops_alert.py`) — `OPS_TG_BOT_TOKEN` + `OPS_TG_CHAT_ID`:** a
direct Telegram DM to the operator, the ONLY delivery path that doesn't depend
on LINE. Critical health warnings + the `line_quota_high` early-warning mirror
here so a LINE outage (token/quota) can't swallow its own "LINE is down" alarm —
the 2026-07-18 silent-week incident. Env-gated no-op until both are set. May
reuse @FinisitNews_bot's token; the chat_id must be the operator's PRIVATE DM,
not the public subscriber group. Wired into news_cron / event_mode / watchdog.

**Classifier provider chain** (`news_alert.classify_and_rewrite`): Claude
**Sonnet 5** on BOTH routes since 2026-10-14 (`CLAUDE_CLASSIFY_MODEL` /
`CLAUDE_BREAKING_MODEL` override; adaptive thinking at effort low — beat
thinking-off on accuracy AND cost in a 60-headline A/B; `CLAUDE_CLASSIFY_THINKING=off`
disables it) → **Gemini `GEMINI_DEFAULT_MODEL` = `gemini-3.6-flash`**
(secondary, `GEMINI_API_KEY`; `gemini-2.0-flash` was shut down 2026-06-01, so the
tier was dead until this change) → literal Google-Translate fallback
(`category="Other"`, never cached). The ~5.9K-token static rules block (everything
above `INPUT:` in `_SYSTEM_PROMPT`) is sent as a **cached system block** — keep
per-call `{placeholders}` BELOW `INPUT:` or caching breaks. Monthly brake is in
**dollars**: `CLASSIFIER_MONTHLY_USD_CAP` (default $40, tracked as
`month_cost_usd` on `_classifier_health`); the token cap only applies when
`CLASSIFIER_MONTHLY_TOKEN_CAP` is set. After any model/provider change run the
**`llm-probe`** workflow (`--mode llm_probe`): one fixed headline per provider,
logs model/tokens/$, red if a provider fails.
⚠️ `LINE_CHANNEL_TOKEN` was pasted in chat 2026-06-11 — rotation pending.

## Cost model (~ a few $/month)

- GitHub Actions: free (public repo, but `schedule:` cron is throttled to ~1 run
  every 2-4h — don't rely on tight intervals). Real 5-min cadence comes from an
  **external scheduler hitting `workflow_dispatch`** (cron-job.org), NOT the
  `schedule:` block. If `gh run list` shows only `schedule` events and morning
  (22:00-06:00 UTC) coverage drops, the external dispatcher is dead — see
  **`docs/DISPATCHER-CRON.md`** (setup + the 2026-06-23 GAS-dispatcher outage).
- Claude classifier (Sonnet 5 + cached prompt): ~$0.006/item ≈ $11-15/mo at Oct-2026 volume (measured with `llm_probe`).
- Apify X scraper (kaitoeasyapi): ~$0.18/1k tweets, min-interval guard → ~$2-10/mo
  of the $30 budget.
- X API posting (pay-per-use since 2026-02): **$0.015/post WITHOUT a link**,
  $0.20 WITH a link → drafts are deliberately link-free + source-free.

## X autopost = classifier-approved events (2026-09-27)

`sources.yaml squawk.source: events` — @tradetongkam posts exactly the
breaking/alert stories the LINE classifier ACCEPTED in this run (any source,
RSS + X), composed by Sonnet from the classifier's Thai output
(`squawk_mirror.mirror_events`, called at the end of `run_once`). ONE editorial
brain for LINE and X. Caps: `cap_per_day` 20 / `cap_per_hour` 4 / `max_items`
per run; dedup `ev:<event_id>` + near-dup in `squawk_log`. Needs NO Apify, so X
keeps posting when the Apify budget is exhausted. `source: firstsquawk` = the
legacy FS-scrape+keyword path. **2026-10-02 tuning:** session quotas (asia 05-14 ICT 5 / europe 14-19 5 / us 19-05 10; cap_per_day 25 = safety ceiling only); story-level dedup (`_story_keys` speaker/place within `story_window_hours` 3); composer `autopost=True` adds no-guessed-rate-direction + title-anchor rules, returns `SKIP` for weak gold links or title/detail mismatch, avoids recent closings, rewrites (not clips) over-long posts. social_feed rows no longer carry a tweet draft
(`schedule.yaml social.compose_drafts: false`); `social-post` and
`squawk-mirror` workflows are dispatch-only.

## Social autopost loop (operator — LEGACY, drafts off since 2026-09-27)

News → draft lands in `social_feed` (tweet_text, @tradetongkam voice) → operator
reviews, types `yes` in `approved` for the ones to publish → `social-post` cron
(~20 min) posts to X at $0.015 and writes the tweet URL into `posted`. Nothing
posts without an explicit per-row `yes`. Docs: `docs/SOCIAL-FEED.md`.
⚠ Since 2026-08-13 drafts are **breaking/alert only**
(`schedule.yaml::social.draft_routes`) — 867 drafts / 2 approvals measured;
digest drafts were the bulk of the tweet_writer waste. Add `"digest"` back to
the list to restore the firehose.

## State as of 2026-10-11

Healthy: ~600 consecutive Actions runs with 0 failures (2026-10-09→11);
cron-job.org dispatch alive (news-cron */5, calendar-check */10);
release_pinger fires on release days; weekend skip works.

**Inert until secrets are set** (workflows run green but no-op):
- `fb_post` / `reel_post` — need `FB_PAGE_ID` + `FB_PAGE_TOKEN`.
- `video_brief` — dry-run only, needs `JSON2VIDEO_KEY` (+ opt `PEXELS_API_KEY`).
- Ops Telegram alarm (`ops_alert.py`) — needs `OPS_TG_BOT_TOKEN` +
  `OPS_TG_CHAT_ID`; without it a LINE outage can still swallow its own alarm.

**Open (2026-10-11):** scorecard honesty PRs #172 (calendar-day rolling
accuracy + public accuracy gate), #173 (log why a delivered Released card left
no calibration row), #174 (grade the 🎯 gated call at its own 5m horizon),
#175 (public accuracy = gated calls only; stacked on #172+#174), #176
(print → Released-card latency in sent_log/delivery_daily/weekly card).
Live 7-day accuracy was ~45% on ~11 calls when these were opened.

Still pending: rotate `LINE_CHANNEL_TOKEN` (pasted in chat 2026-06-11).
