"""Entry point.

Modes:
  cron              — */5m: respect each source's poll_min, normal routing.
  event             — Tier-0-only loop, 30m, sleep 60s. Triggered by dispatch.
  digest            — Build a digest if now_ict ∈ ±5m of a slot. Idempotent.
  calendar_daily    — Push today's economic calendar (06:30 ICT). Idempotent.
  calendar_check    — Check for events releasing in [15, 25) min. Push T-15 alerts.
  maintain          — Purge stale rows from event_state + sent_log. Daily.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time as _time
from pathlib import Path
from typing import Any

import yaml

from . import calendar as cal
from . import official_actuals
from . import content_log, daily_brief, speaker_burst, speech_watch, dedup, delivery_stats, digest, drive_upload, fb_publish, fred, health, image_gen, macro_push, news_alert, ops_alert, price_feed, scorecard, scorer, social_feed, telegram_news, translator, video_brief, weekly_report
from .fetcher import fetch_all, plan_fetch
from .line_client import (
    PRIORITY_BRIEFING,
    PRIORITY_CORE,
    PRIORITY_REDUNDANT,
    LineClient,
    quota_allows,
    record_line_outcome,
)
from .line_flex import (
    _pick_article_url,
    _source_label,
    alert_bubble,
    alt_text_for_digest,
    append_note,
    alt_text_for_event,
    alt_text_for_release,
    breaking_bubble,
    calendar_day_bubble,
    calendar_quiet_day_bubble,
    eod_recap_bubble,
    health_bubble,
    health_recovered_bubble,
    news_update_carousel,
    post_release_bubble,
    pre_release_bubble,
    score_to_impact,
    scorecard_bubble,
    weekly_preview_bubble,
    weekly_report_bubble,
)
from .normalizer import normalize
from .parser import parse_feed
from .router import Route, decide
from .store import Store
from .utils_time import (
    ICT,
    is_quiet_hours_ict,
    is_weekend_ict,
    iso_utc,
    now_ict,
    now_utc,
    parse_iso,
    to_ict,
    within_digest_slot,
)


def _quiet_hours_cfg(sched_cfg):
    return sched_cfg.get("quiet_hours") or {}


_UNSET = object()


def _persisted_first_seen(store, ev):
    """Earliest first-seen time for `ev`: this run's anchor, or an earlier one
    already recorded in event_state / calibration_log for the same event_id."""
    from .utils_time import parse_iso
    best = ev.first_seen_ts
    for tab in ("event_state", "calibration_log"):
        row = store.get(tab, (ev.event_id,)) or {}
        ts = parse_iso(row.get("first_seen_ts"))
        if ts is not None and ts < best:
            best = ts
    return best


_PROBE_TITLE = "Fed's Waller: more rate hikes may be needed if inflation stays sticky"


def run_llm_probe() -> int:
    """Classify one fixed headline on every configured provider, bypassing the
    cache and store, and log model / JSON-ok / tokens / $ (manual check after a
    model change — llm_probe.yml). Claude runs twice: the 2nd call should be far
    cheaper if prompt caching is hitting. Non-zero exit if a configured provider
    fails, so the Actions run goes red."""
    failed = []
    probes = [("claude-digest", lambda: news_alert._classify_claude_with_usage(
                   _PROBE_TITLE, "", "probe", "0.5")),
              ("claude-digest(2nd, cached)", lambda: news_alert._classify_claude_with_usage(
                   _PROBE_TITLE, "", "probe", "0.5")),
              ("claude-breaking", lambda: news_alert._classify_claude_with_usage(
                   _PROBE_TITLE, "", "probe", "0.5", high_quality=True))]
    if os.environ.get("GEMINI_API_KEY", "").strip():
        probes.append(("gemini", lambda: news_alert._classify_gemini_with_usage(
            _PROBE_TITLE, "", "probe", "0.5")))
    else:
        log.info("llm_probe: GEMINI_API_KEY unset — gemini skipped")
    for name, fn in probes:
        alert, tin, tout = fn()
        if alert is None:
            log.error("llm_probe %-26s FAILED (no parseable result)", name)
            failed.append(name)
            continue
        log.info("llm_probe %-26s ok model=%s action=%s bias=%s tokens=%d/%d cost=$%.5f | %s | %s",
                 name, alert.model, alert.action, alert.gold_bias, tin, tout, alert.cost_usd,
                 alert.headline_th, alert.impact_th)
    return 1 if failed else 0


def _enabled_source_ids(src_cfg: dict) -> set[str]:
    """Ids of everything the cron actually fetches: enabled RSS sources plus the
    apify_recover feeds when recovery is on (weekly dead-source check)."""
    ids = {str(x["id"]) for x in src_cfg.get("sources", []) if x.get("enabled")}
    rc = src_cfg.get("apify_recover") or {}
    if rc.get("enabled"):
        ids |= {str(f["id"]) for f in rc.get("feeds") or [] if f.get("id")}
    return ids


def _card_flags(alert, *parts: str) -> str:
    """content_log.flags for a card: pipeline markers + which model wrote it."""
    model = getattr(alert, "model", "") or ""
    return " ".join(p for p in (*parts, f"model={model}" if model else "") if p)


def _push_or_skip(line, target, alt, bubble, sched_cfg, label="", bypass_quiet=False,
                   store=None, priority=0):
    """LINE push wrapped in the quota + quiet-hours gates. Returns the response
    dict on actual push, or a synthetic {status: 0, body: '<reason>'} when
    suppressed so callers can keep idempotency logic clean.

    `bypass_quiet=True` skips the quiet-hours check — used for the daily
    calendar briefing at 04:40 ICT, which should fire even though it sits
    inside the 04:00-05:00 ICT market-close window.

    `priority` (line_client.PRIORITY_*) drives the quota gate: when LINE is
    exhausted (429 this month) or near the cap, lower-value cards are shed so
    breaking/alert keep their quota. Default 0 = never gated (existing callers
    unaffected). Requires `store` to read quota state.

    `store` is optional but recommended — passing it enables LINE
    quota + push-failure health tracking (watchdog detects 5xx streaks
    + 80% quota usage)."""
    if priority > 0 and store is not None:
        ok, reason = quota_allows(store, priority)
        if not ok:
            log.info("quota gate — skipping push (%s): %s", label or "", reason)
            return {"status": 0, "body": "quota_gated"}
    if not bypass_quiet and is_quiet_hours_ict(_quiet_hours_cfg(sched_cfg)):
        log.info("quiet hours — suppressing push (%s)", label or "")
        return {"status": 0, "body": "quiet_hours"}
    resp = line.push_flex(target, alt, bubble)
    # Health tracking — counts only ACTUAL push attempts (not quiet-hour
    # suppressions). Records success or failure on every push attempt
    # so the watchdog can spot a degrading channel before it goes silent.
    record_line_outcome(store, resp)   # pass full resp → counts per recipient
    return resp


def _delivered(resp: dict[str, Any]) -> bool:
    """True if the push reached at least one recipient. This is the correct
    sent_log idempotency gate for a multi-target broadcast (1:1 + group):
    marking sent only on ALL-targets-200 meant one failing target (a group 429)
    left the row unmarked, so the NEXT run re-sent the card to the target that
    already got it — a duplicate on the 1:1. The failing target forgoes a retry
    (best-effort), which beats a guaranteed duplicate on the one that succeeded."""
    if resp.get("status") == 200:
        return True
    results = resp.get("results")
    return bool(results) and any(r.get("status") == 200 for r in results)


log = logging.getLogger("gold-news")
CFG_DIR = Path(__file__).resolve().parent.parent / "config"

# A recovery ("✅ recovered") is only announced for a warning that was open at
# least this long — quick oscillations (cron jitter, a source briefly idle)
# resolve silently. Shared by BOTH recovery paths (run_once per-source health +
# run_watchdog pipeline health) so they stay symmetric.
MIN_OPEN_MIN_FOR_RECOVERY_PUSH = 30


def _load_yaml(name: str) -> dict[str, Any]:
    with (CFG_DIR / name).open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _load_configs() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    return _load_yaml("sources.yaml"), _load_yaml("keywords.yaml"), _load_yaml("schedule.yaml")


# --------------- Single-run pipeline ---------------

def _apify_due(store, key: str, interval_min: int) -> bool:
    """Cost guard: has `interval_min` passed since this Apify sub-source last
    ran? State tracked in source_state under a synthetic `key` (e.g. `_apify`)."""
    from .utils_time import parse_iso
    last = store.get("source_state", (key,)) or {}
    last_ts = parse_iso(last.get("last_attempt_ts"))
    return (last_ts is None) or (now_utc() - last_ts).total_seconds() >= interval_min * 60


def _mark_apify(store, key: str, n: int, last_item_ts=None) -> None:
    ts = iso_utc(now_utc())
    row = {"source_id": key, "last_attempt_ts": ts,
           "last_success_ts": ts, "items_last_hour": n}
    if last_item_ts is not None:          # apify_recover's newest-item cursor
        row["last_item_ts"] = iso_utc(last_item_ts)
    store.upsert("source_state", row)


def _collect_apify_entries(store, src_cfg, mode: str,
                           meta: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Every Apify-sourced entry for this run, RSS-shaped and ready for the
    normal pool: X/Twitter (with event-mode burst), Truth Social, and
    Cloudflare-recovered feeds. Each sub-source is independently cost-gated and
    best-effort — a failure returns [] and never blocks the news run.

    Event mode uses the shorter `event_min_interval_min` so the hot CPI/NFP/FOMC
    window actually bursts (X ~every 3 min) instead of sitting on the 12-min
    guard, and can widen to `event_extra_handles`. That concentrates the Apify
    spend on the minutes gold actually moves rather than smearing it flat."""
    meta = meta if meta is not None else {}
    token = os.environ.get("APIFY_TOKEN", "")
    if not token:
        return []
    from . import apify_budget, apify_source
    event = (mode == "event")
    out: list[dict[str, Any]] = []

    # Budget pacing (config `apify_budget`): fit the fixed monthly Apify limit.
    # exhausted ⇒ skip every call (it would only 403); tight/weekend ⇒ stretch
    # the intervals. Event bursts keep their cadence unless over pace — those
    # minutes are where the spend is worth it.
    bcfg = src_cfg.get("apify_budget") or {}
    level = apify_budget.current_level(store, token, bcfg)
    meta["budget_level"] = level
    if level == apify_budget.EXHAUSTED:
        log.warning("apify: budget exhausted for this billing cycle — skipping all Apify sources")
        return []
    hot = event or apify_budget.in_hot_window(store)
    meta["apify_hot"] = hot
    if apify_budget.hot_reserve_blocks(store, bcfg, hot):
        log.info("apify: outside hot windows and inside the reserved budget — skipping this run")
        return []
    mult = apify_budget.interval_multiplier(level, bcfg, hot=hot)

    # --- X / Twitter (the original source; kaitoeasyapi) ---
    xc = src_cfg.get("x_accounts") or {}
    if xc.get("enabled") and xc.get("handles"):
        # Hot windows (High USD release T-10→T+45, speech windows) get the
        # burst cadence + extra handles inside the normal news-cron
        # (2026-11-09). The separate event-mode workflow has had no trigger
        # since the GAS calendar bot was retired (last run 2026-06-22), and as
        # designed it fetched tier-0 RSS only while holding the gold-news lock
        # for 30 min — blocking calendar_check's Released card for that very
        # release. `hot_min_interval_min` sits just under the 5-min dispatcher
        # cadence so run-to-run jitter can't skip a scrape.
        if event:
            base_iv = xc.get("event_min_interval_min", 3)
        elif hot:
            base_iv = xc.get("hot_min_interval_min", xc.get("min_interval_min", 12))
        else:
            base_iv = xc.get("min_interval_min", 12)
        interval = int(round(int(base_iv) * mult))
        if _apify_due(store, "_apify", interval):
            handles = list(xc.get("handles") or [])
            if event or (hot and xc.get("hot_extra_handles", False)):
                handles += [h for h in (xc.get("event_extra_handles") or [])
                            if h not in handles]
            since = int(xc.get("event_since_minutes", interval + 2) if event
                        else xc.get("since_minutes", 20))
            # A stretched interval needs a matching lookback or tweets fall in the gap.
            since = max(since, interval + 2)
            tweets = apify_source.fetch_tweets(
                token, handles, since_minutes=since,
                max_per_handle=int(xc.get("max_per_handle", 8)),
                tier=int(xc.get("tier", 2)))
            out.extend(tweets)
            meta["x_scraped"] = True
            meta["x_handles"] = [h.lower() for h in handles]
            _mark_apify(store, "_apify", len(tweets))
            log.info("apify X: +%d entries (mode=%s interval=%dm handles=%d)",
                     len(tweets), mode, interval, len(handles))

    # --- Truth Social (opt-in; needs actor_id + one apify_probe validation) ---
    tc = src_cfg.get("truth_social") or {}
    if tc.get("enabled") and tc.get("actor_id") and tc.get("handles"):
        interval = int(round(int(tc.get("event_min_interval_min", 5) if event
                                 else tc.get("min_interval_min", 15)) * mult))
        if _apify_due(store, "_apify_truth", interval):
            posts = apify_source.fetch_truth_social(
                token, str(tc["actor_id"]), list(tc.get("handles") or []),
                max_per_handle=int(tc.get("max_per_handle", 6)),
                tier=int(tc.get("tier", 2)),
                per_handle=bool(tc.get("per_handle", True)),
                username_key=str(tc.get("username_key", "username")),
                input_key=str(tc.get("input_key", "profiles")),
                payload_extra=tc.get("payload_extra") or None,
                field_map=tc.get("field_map") or None,
                since_minutes=int(tc["since_minutes"]) if tc.get("since_minutes") else None)
            out.extend(posts)
            _mark_apify(store, "_apify_truth", len(posts))
            log.info("apify truth: +%d entries (mode=%s)", len(posts), mode)

    # --- Cloudflare-recovered RSS (parse_feed handles the recovered body) ---
    rc = src_cfg.get("apify_recover") or {}
    if rc.get("enabled") and rc.get("actor_id") and rc.get("feeds"):
        interval = int(round(int(rc.get("min_interval_min", 10)) * mult))
        for feed in rc.get("feeds") or []:
            if not feed.get("url"):
                continue
            key = f"_apify_recover:{feed.get('id') or feed['url']}"
            if not _apify_due(store, key, interval):
                continue
            body = apify_source.fetch_url_via_proxy(
                token, str(rc["actor_id"]), str(feed["url"]),
                input_key=str(rc.get("input_key", "url")),
                url_as_object=bool(rc.get("url_as_object", False)),
                url_as_list=bool(rc.get("url_as_list", False)),
                body_field=rc.get("body_field") or None,
                payload_extra=rc.get("payload_extra") or None)
            n = 0
            fresh = 0
            prev = store.get("source_state", (key,)) or {}
            cursor = parse_iso(prev.get("last_item_ts"))
            newest = cursor
            body = apify_source.unwrap_xml_viewer(body)
            if body:
                recovered = parse_feed(body, {
                    "id": feed.get("id", "apify_recover"),
                    "tier": int(feed.get("tier", 2)),
                    "role": feed.get("role", "trader_macro"),
                    "source_class": feed.get("source_class", "wire"),
                    "organization": feed.get("organization") or feed.get("id"),
                    "freshness_grace_min": int(feed.get("freshness_grace_min") or 0)})
                # Count only USABLE entries: normalize() drops items without a
                # URL, and counting the raw 30 hid that every one was unusable.
                usable = [e for e in recovered if e.get("url")]
                n = len(usable)
                if recovered and not n:
                    log.warning("apify recover %s: %d entries but none has a URL — "
                                "body format changed?", feed.get("id"), len(recovered))
                # Pass on only items NEWER than last poll's newest. The proxy
                # returns the whole feed every call (no conditional GET), and
                # re-feeding old items re-scores their events at a decayed
                # freshness, overwriting the first-sighting score in event_state.
                for e in usable:
                    pub = e.get("published_ts")
                    if cursor is None or pub is None or pub > cursor:
                        out.append(e)
                        fresh += 1
                    if pub is not None and (newest is None or pub > newest):
                        newest = pub
            _mark_apify(store, key, n, last_item_ts=newest)
            log.info("apify recover %s: +%d usable entries (%d new since last poll)",
                     feed.get("id"), n, fresh)

    return out


def _record_spot_tape(store) -> float | None:
    """Best-effort: stamp the current XAU spot on the tape (src/spot_feed.py)."""
    try:
        from . import spot_feed
        return spot_feed.record_tape(store, now_utc())
    except Exception:
        log.exception("spot tape record failed")
        return None


def _drop_noise(items, filters: list[dict[str, Any]]):
    """Drop headlines matching config `noise_filters` (see sources.yaml)."""
    import re
    compiled = []
    for f in filters:
        try:
            compiled.append((re.compile(str(f.get("pattern") or ""), re.I),
                             set(f.get("sources") or [])))
        except re.error:
            log.warning("noise filter ignored (bad regex): %r", f.get("pattern"))
    if not compiled:
        return items
    kept = [it for it in items
            if not any(rx.search(it.title or "") and (not srcs or it.source_id in srcs)
                       for rx, srcs in compiled)]
    if len(kept) != len(items):
        log.info("noise filter: dropped %d item(s)", len(items) - len(kept))
    return kept


async def run_once(mode: str, tier_filter: set[int] | None = None) -> int:
    src_cfg, kw_cfg, sched_cfg = _load_configs()

    # Skip ICT weekends. Forex/gold markets are closed Sat 04:00 ICT to
    # Mon 04:00 ICT — no point burning Sheets writes / cron minutes.
    #
    # BUT — still bump the heartbeat so the watchdog doesn't fire a
    # silence warning all weekend. The pipeline IS alive; it's just
    # idle. Caught live on 2026-05-23: 3 spam Health Check pushes
    # complained about silent cron when in fact cron was running every
    # 5 min and weekend-skipping correctly.
    if is_weekend_ict() and mode != "event":
        log.info("weekend (ICT) — skipping %s run", mode)
        try:
            store = Store.from_env()
            store.connect()
            store.load_all()
            health.write_heartbeat(store, items_seen=0)
            _record_spot_tape(store)
            # Weekly self-review rides the weekend heartbeat run: the review
            # window is Sat ≥10:00 ICT (+ Sunday catch-up), which is exactly
            # when this branch — not the main pipeline below — is what runs.
            # The dispatcher still fires the cron every 5 min on weekends, so
            # the card lands on time with no extra scheduler entry. Idempotent
            # per ISO week; the content_review workflow remains the backup.
            if mode == "cron":
                wk = _weekly_self_review_due(store)
                if wk:
                    _content_review_send(store, wk)
            store.flush()
        except Exception as e:
            log.warning("weekend heartbeat/self-review write failed: %s", e)
        return 0

    store = Store.from_env()
    store.connect()
    store.load_all()

    # Social-feed records collected during this run and appended once before
    # flush. Best-effort: never blocks the LINE push. Which routes get a draft
    # comes from schedule.yaml::social.draft_routes — shipped as breaking/alert
    # only (867 drafts / 2 approvals measured 2026-08-13; digest was the bulk
    # of the waste). The tweet_writer Claude call only fires for drafted rows.
    social_records: list[dict[str, Any]] = []
    draft_routes = {str(r).strip() for r in
                    (sched_cfg.get("social", {}) or {}).get(
                        "draft_routes", ["breaking", "alert", "digest"])}
    # Per-row tweet drafts (tweet_writer Claude call) — OFF since 2026-09-27:
    # 2 of 1,240 drafts were ever approved; X posting now runs off the same
    # classifier-approved events (x_candidates → squawk_mirror.mirror_events).
    # Rows are still written (daily_brief reads them), just without a draft.
    compose_drafts = bool((sched_cfg.get("social", {}) or {}).get("compose_drafts", False))
    # Classifier-ACCEPTED breaking/alert events this run → X autopost candidates
    # (squawk events mode). Collected whether or not the LINE push lands, so a
    # LINE quota/outage doesn't also silence X.
    x_candidates: list[dict[str, Any]] = []
    # Content-quality ledger rows (sent cards + classifier rejects) — appended
    # once at step 8b alongside the social feed. Best-effort by design.
    content_records: list[dict[str, Any]] = []

    sources = src_cfg["sources"]
    if tier_filter is not None:
        sources = [s for s in sources if int(s["tier"]) in tier_filter]

    # 1. Plan + fetch. Event mode FORCES the fetch every iteration — otherwise
    # the tier-0 poll_min gate makes the 60s hot-window loop a no-op (it would
    # only actually fetch once every poll_min, defeating the whole point of the
    # CPI/NFP fast window). Conditional GET (ETag/IMS) keeps forced polls cheap.
    plan = plan_fetch(sources, store, force=(mode == "event"))
    log.info("plan: fetch=%d skipped_disabled=%d skipped_poll=%d",
             len(plan.sources), len(plan.skipped_disabled), len(plan.skipped_polled_recently))
    results = await fetch_all(plan, store)

    # 2. Parse + normalize
    raw_entries: list[dict[str, Any]] = []
    for r in results:
        if r.body:
            raw_entries.extend(parse_feed(r.body, r.source))
            # update last_item_ts based on most recent published entry
            state = store.get("source_state", (r.source["id"],)) or {}
            most_recent = max((e.get("published_ts") for e in raw_entries if e.get("source_id") == r.source["id"] and e.get("published_ts")), default=None)
            if most_recent:
                state["last_item_ts"] = iso_utc(most_recent)
                state["source_id"] = r.source["id"]
                store.upsert("source_state", state)
            health.mark_validated(store, r.source["id"])
    # 2b. Apify fast-news — X/Twitter (+ event-mode burst), Truth Social, and
    # Cloudflare-recovered feeds. All best-effort + independently cost-gated;
    # see _collect_apify_entries. Feeds the SAME pool (reaches LINE + social).
    apify_meta: dict[str, Any] = {}
    apify_entries = _collect_apify_entries(store, src_cfg, mode, apify_meta)
    raw_entries.extend(apify_entries)

    items = normalize(raw_entries)
    log.info("items normalized: %d (from %d entries)", len(items), len(raw_entries))
    items = _drop_noise(items, src_cfg.get("noise_filters") or [])
    _record_spot_tape(store)
    # Speech / statement windows (FOMC, Fed Chair, Trump, ECB…): keep the live
    # quote headlines while a window is open — calendar_check reads them.
    try:
        n_q = speech_watch.collect(store, items, now_utc())
        if n_q:
            log.info("speech_watch: +%d live quote(s)", n_q)
    except Exception:
        log.exception("speech_watch collect failed")

    # 3. Cluster + score
    events = dedup.cluster(items, kw_cfg)
    scores: dict[str, float] = {ev.event_id: scorer.score_event(ev, kw_cfg) for ev in events}
    log.info("clustered events: %d", len(events))

    # 4. Route
    rl = sched_cfg.get("rate_limit", {})
    routing_cfg = sched_cfg.get("routing", {})
    decisions = decide(
        events, scores, store,
        rate_limit_window_min=int(rl.get("breaking_alert_window_minutes", 15)),
        rate_limit_max=int(rl.get("breaking_alert_max", 5)),
        require_breaking_confirmation=bool(routing_cfg.get("breaking_require_confirmation", False)),
    )

    # 5. Send + persist
    line = None
    # Off-GAS CHUM News Bot (Telegram) — env-gated; None until NEWS_BOT_WEBHOOK_URL
    # + NEWS_BOT_SECRET are set. Mirrors the LINE push; never blocks it.
    tg_news = telegram_news.TelegramNewsClient.from_env(store=store)
    breaking_alert_decisions = [d for d in decisions if d.route in (Route.BREAKING, Route.ALERT)]
    if breaking_alert_decisions:
        line = LineClient.from_env()
    news_target = _group_targets()
    health_target = os.environ.get("LINE_HEALTH_TARGET", "")

    xau_now: Any = _UNSET
    breaking_story_seen: list[str] | None = None   # lazy: titles sent recently
    # Central-bank speaker bursts → one card per speaker (src/speaker_burst.py).
    burst_extras: dict[str, list[str]] = {}
    burst_absorbed: dict[str, str] = {}
    burst_deferred: set[str] = set()
    ev_by_id = {d.event.event_id: d.event for d in decisions}
    if line and news_target:
        story_hours = float(sched_cfg["digest"].get("story_window_hours", 6))
        burst_cands = []
        for d in breaking_alert_decisions:
            ev = d.event
            if (store.get("sent_log", (ev.event_id, d.route.value))
                    or store.get("sent_log", (ev.event_id, speaker_burst.MERGED_ROUTE))):
                continue
            if breaking_story_seen is None:
                breaking_story_seen = digest.recent_sent_titles(store, now_utc(), story_hours)
            if digest.same_story(ev.representative_title, breaking_story_seen, near_only=True):
                continue
            burst_cands.append((ev.event_id, ev.representative_title))
        if burst_cands:
            cooldown = speaker_burst.recent_speaker_keys(
                store, now_utc(), float(rl.get("speaker_burst_cooldown_minutes", 15)))
            burst_extras, burst_absorbed, burst_deferred = speaker_burst.plan(burst_cands, cooldown)
    for d in decisions:
        ev = d.event
        # first_seen must survive across runs. normalize() stamps every item
        # with the CURRENT run's time, so without this carry-forward the
        # stored first_seen_ts was reset on every 5-min cron (measured: equal
        # to last_seen_ts on 2538/2538 rows) — defeating the classifier's
        # stale gate, the digest window and the calibration anchor.
        first_seen = _persisted_first_seen(store, ev)
        es_row = dedup.serialize_event_for_store(ev, d.score, d.route.value)
        es_row["first_seen_ts"] = iso_utc(first_seen)
        store.upsert("event_state", es_row)
        # calibration log: every event with score >= 2
        if d.score >= 2.0:
            cal = dict(es_row)
            # Carry measured columns forward instead of blanking them.
            # A live cluster keeps the SAME event_id for as long as new items
            # land in its 60-min bucket (dedup.cluster_key_for), so this line
            # re-runs on every 5-min cron for hours — and store.upsert REPLACES
            # the whole row (it rebuilds from SCHEMAS; absent keys become "").
            # Writing "" into xau_return_* would erase a backfill that had
            # already measured the move, which is exactly the data PR #78 just
            # got flowing again. Measured empirically before changing it: 1851
            # rows were re-upserted >35 min after first_seen and 1704 still
            # held a 30m return, so this has cost little historically — but the
            # loss is silent and permanent past the 5-day yfinance window, so
            # it's not worth leaving to timing luck.
            prev = store.get("calibration_log", (ev.event_id,)) or {}
            store.upsert("calibration_log", {
                **cal,
                "routed_as": d.route.value,
                **{c: prev.get(c, "") for c in
                   ("xau_return_5m", "xau_return_15m", "xau_return_30m",
                    "xau_return_60m", "xau_base_price")},
            })
        if d.route in (Route.BREAKING, Route.ALERT) and line and news_target:
            # idempotency
            existing = store.get("sent_log", (ev.event_id, d.route.value))
            if existing or store.get("sent_log", (ev.event_id, speaker_burst.MERGED_ROUTE)):
                continue
            # Near-identical headline already in the group within the story
            # window → don't push it again (near-dup only: a NEW remark from
            # the same speaker can be real breaking news).
            if breaking_story_seen is None:
                breaking_story_seen = digest.recent_sent_titles(
                    store, now_utc(),
                    float(sched_cfg["digest"].get("story_window_hours", 6)))
            why = digest.same_story(ev.representative_title, breaking_story_seen, near_only=True)
            if why:
                log.info("%s: same story already sent (%s) skipped event_id=%s: %s",
                         d.route.value, why, ev.event_id, ev.representative_title[:80])
                continue
            if ev.event_id in burst_deferred:
                log.info("%s: speaker already had a card in the cooldown — left for the digest event_id=%s: %s",
                         d.route.value, ev.event_id, ev.representative_title[:80])
                continue
            if ev.event_id in burst_absorbed:
                log.info("%s: bundled into speaker card %s event_id=%s: %s", d.route.value,
                         burst_absorbed[ev.event_id], ev.event_id, ev.representative_title[:80])
                continue
            burst_events = [ev_by_id[e] for e in burst_extras.get(ev.event_id, [])]
            # Classify + rewrite into a structured Thai market alert. Skips
            # the push entirely when the classifier rejects the item
            # (personal finance / evergreen / opinion / stale).
            earliest = first_seen if ev.items else None
            from datetime import timezone as _tz
            age_hours = None
            if earliest:
                age_hours = (now_utc() - earliest).total_seconds() / 3600.0
            alert_obj = news_alert.classify_and_rewrite(
                ev.representative_title,
                speaker_burst.merged_summary(
                    ev.classify_summary, [b.representative_title for b in burst_events]),
                source_id=",".join(ev.source_list[:2]),
                age_hours=age_hours,
                store=store,
                high_quality=(d.route == Route.BREAKING),
            )
            if not alert_obj.should_send:
                log.info("breaking/alert classifier rejected event_id=%s reason=%s",
                         ev.event_id, alert_obj.reason)
                # Ledger the reject so the filter is auditable from the sheet —
                # a high-score story that never appeared should be findable by
                # the operator, not only in Actions logs.
                try:
                    content_records.append(content_log.record_card(
                        route=d.route.value, decision="rejected",
                        event_id=ev.event_id, topic_bucket=ev.topic_bucket,
                        score=round(d.score, 2),
                        en_title=ev.representative_title,
                        source=_source_label(ev.source_list),
                        flags=f"rejected:{alert_obj.reason or 'unknown'}",
                    ))
                except Exception:
                    log.exception("content_log record (reject) failed event=%s", ev.event_id)
                continue
            x_candidates.append({
                "event_id": ev.event_id, "route": d.route.value,
                "en_title": ev.representative_title,
                "headline_th": alert_obj.headline_th, "body_th": alert_obj.body_th,
                "impact_th": alert_obj.impact_th, "category": alert_obj.category,
            })
            if xau_now is _UNSET:
                # One quote per run (lazy): only runs that actually push a
                # breaking/alert card pay the yfinance call.
                try:
                    snap = price_feed.get_xau_snapshot()
                except Exception:   # best-effort decoration — never blocks the push
                    log.exception("xau snapshot for news card failed")
                    snap = None
                # (level, $ change today) — $ reads as a range traders know;
                # None when the day change is unknown.
                xau_now = ((snap.last, (snap.last - snap.prev_close)
                            if snap.pct_change_day is not None else None) if snap else None)
            if d.route == Route.BREAKING:
                bubble = breaking_bubble(ev, d.score, kw_cfg, alert=alert_obj, xau_now=xau_now)
                alt = alt_text_for_event("⚡ BREAKING", ev, d.score, alert_obj.headline_th)
            else:
                bubble = alert_bubble(ev, d.score, kw_cfg, alert=alert_obj, xau_now=xau_now)
                alt = alt_text_for_event("🔔 ALERT", ev, d.score, alert_obj.headline_th)
            resp = _push_or_skip(line, news_target, alt, bubble, sched_cfg, label=d.route.value, store=store)
            if _delivered(resp):
                store.upsert("sent_log", {
                    "event_id": ev.event_id,
                    "route_type": d.route.value,
                    "sent_ts": iso_utc(now_utc()),
                    "line_status": resp["status"],
                })
                breaking_story_seen.append(ev.representative_title)
                for b in burst_events:
                    store.upsert("sent_log", speaker_burst.merged_row(
                        b.event_id, ev.event_id, iso_utc(now_utc())))
                    breaking_story_seen.append(b.representative_title)
                if burst_events:
                    log.info("%s: one card for %d remarks from the same speaker event_id=%s",
                             d.route.value, 1 + len(burst_events), ev.event_id)
                try:
                    if d.route.value in draft_routes:
                        social_records.append(social_feed.record_news_event(
                            route=d.route.value,
                            category=alert_obj.category,
                            tone=alert_obj.tone,
                            impact_level=score_to_impact(d.score)[0],
                            headline_th=alert_obj.headline_th,
                            body_th=alert_obj.body_th,
                            impact_th=alert_obj.impact_th,
                            source=_source_label(ev.source_list),
                            url=_pick_article_url(ev.items),
                            en_title=ev.representative_title,
                            en_summary=ev.representative_summary,
                            compose=compose_drafts,
                        ))
                except Exception:
                    log.exception("social_feed record (breaking/alert) failed event=%s", ev.event_id)
                try:
                    content_records.append(content_log.record_card(
                        route=d.route.value, decision="sent",
                        event_id=ev.event_id, topic_bucket=ev.topic_bucket,
                        score=round(d.score, 2),
                        category=alert_obj.category, tone=alert_obj.tone,
                        impact_level=score_to_impact(d.score)[0],
                        headline_th=alert_obj.headline_th,
                        body_th=alert_obj.body_th,
                        impact_th=alert_obj.impact_th,
                        en_title=ev.representative_title,
                        source=_source_label(ev.source_list),
                        flags=_card_flags(alert_obj, "fallback" if alert_obj.is_fallback else ""),
                    ))
                except Exception:
                    log.exception("content_log record (sent) failed event=%s", ev.event_id)
            else:
                log.warning("LINE push failed event=%s status=%s — not marking sent", ev.event_id, resp["status"])
            # CHUM News Bot (Telegram) is an INDEPENDENT channel — push regardless of
            # the LINE result (LINE quiet-hours / outage must not silence the global
            # bot). Worker dedups on (event_id, route) so re-runs never double-send.
            # Bundled remarks still go to Telegram one by one (English
            # headline product), carrying the primary's category / tone.
            for tev in ([ev] + burst_events) if tg_news else []:
                try:
                    tg_news.post(telegram_news.build_payload(
                        event_id=tev.event_id,
                        route=d.route.value,
                        category=alert_obj.category,
                        tone=alert_obj.tone,
                        impact_level=score_to_impact(d.score)[0],
                        # ENGLISH/global product — send the English original, not the Thai rewrite.
                        headline_th=tev.representative_title,
                        body_th=[],
                        impact_th=None,
                        source=_source_label(tev.source_list),
                        url=_pick_article_url(tev.items),
                    ))
                except Exception:
                    log.exception("telegram news push (breaking/alert) failed event=%s", tev.event_id)

    # 6. Health pass — first detect current warnings, then resolve any
    # open warnings whose triggering condition is no longer true, then push.
    health_cfg = sched_cfg.get("health", {})
    is_event_day = (mode == "event")
    current_warnings: list[tuple[str, str]] = []
    sources_checked: set[str] = set()
    for s in src_cfg["sources"]:
        if not s.get("enabled"):
            continue
        sources_checked.add(s["id"])
        current_warnings.extend(
            health.check_source_health(store, s, health_cfg, is_event_day=is_event_day)
        )
    current_set = set(current_warnings)

    # Recoveries: warnings open in store but no longer in current_set.
    # Only PUSH the recovery if the warning was actually open >= 30 min
    # (MIN_OPEN_MIN_FOR_RECOVERY_PUSH, module-level) — quick oscillations
    # resolve silently.
    recovered: list[tuple[str, str]] = []
    for row in list(store.all_rows("health_log")):
        if row.get("resolved_ts"):
            continue
        sid = row.get("source_id")
        wtype = row.get("warning_type")
        if sid not in sources_checked:
            continue
        if (sid, wtype) in current_set:
            continue
        if str(wtype or "").startswith("verify_"):
            continue    # raised + cleared only by the weekly verify_sources probe
        if health.resolve_and_should_announce(store, sid, wtype, MIN_OPEN_MIN_FOR_RECOVERY_PUSH):
            recovered.append((sid, wtype))

    # Record ALL current warnings to health_log (cooldown history + the daily
    # EoD digest reads them), but PUSH only the CRITICAL ones. Routine warnings
    # (tier2_no_item, source quiet, quota climbing) flapped and spammed flex
    # every cron — they now surface once/day in the recap instead.
    if current_warnings and health_target:
        cooldown = int(health_cfg.get("alert_cooldown_minutes", 60))
        emitted_critical: list[tuple[str, str]] = []
        for sid, wtype in current_warnings:
            emitted = health.raise_warning(store, sid, wtype, cooldown)
            if emitted and health.is_critical_warning(wtype):
                emitted_critical.append((sid, wtype))
        if emitted_critical:
            line = line or LineClient.from_env()
            bubble = health_bubble(emitted_critical)
            alt = f"🚨 Health Alert — {len(emitted_critical)} critical"
            _push_or_skip(line, health_target, alt, bubble, sched_cfg, label="health", store=store)
            # LINE-independent mirror (see run_watchdog) — reach the operator even
            # when LINE is the failing channel. No-op unless OPS_TG_* is set.
            if ops_alert.is_configured():
                ops_alert.mirror_health(emitted_critical, kind="alert")

    # Push recoveries — CRITICAL only (routine recover silently; the digest
    # already shows their current state once/day).
    if recovered and health_target:
        crit_recovered = [(s, w) for s, w in recovered if health.is_critical_warning(w)]
        if crit_recovered:
            line = line or LineClient.from_env()
            bubble = health_recovered_bubble(crit_recovered)
            alt = f"✅ Health Recovered — {len(crit_recovered)} item(s)"
            _push_or_skip(line, health_target, alt, bubble, sched_cfg, label="health_recovered", store=store)

    # 7. News Update round if in slot.
    #
    # 6 windows/day (04:30/08:30/12:30/16:30/20:30/00:30 ICT). Each round scans
    # the WHOLE 4h window from event_state — not just this run's fetch — so the
    # round covers every gold-relevant event first seen in the window. At most
    # `max_cards` events are sent, each as its own full-detail Flex bubble.
    if mode in ("cron", "digest"):
        slots_ict = sched_cfg["digest"]["slots_ict"]
        window = int(sched_cfg["digest"]["window_minutes"])
        catch_up = int(sched_cfg["digest"].get("catch_up_minutes", window))
        slot = within_digest_slot(slots_ict, window, catch_up_min=catch_up)
        if slot and not digest.already_sent(store, slot):
            digest_floor = float(sched_cfg["digest"].get("min_score", 0.5))
            max_events = int(sched_cfg["digest"].get("max_events", 12))
            max_cards = int(sched_cfg["digest"].get("max_cards", 4))
            window_hours = float(sched_cfg["digest"].get("window_hours", 4))
            # Buckets that never enter the pool. Default matches the shipped
            # config; see the schedule.yaml comment for the measurement behind it.
            excl = sched_cfg["digest"].get("exclude_buckets", ["other"])
            # Candidate pool from the full 4h window (event_state), score-ranked,
            # excluding anything already pushed (breaking/alert/prior round).
            candidates = digest.collect_window_events(
                store, now_utc(), window_hours, digest_floor, max_candidates=max_events,
                exclude_buckets={str(b).strip() for b in (excl or [])})
            # Classify down the ranked list until we have max_cards keepers.
            # Re-classifying a stored event is a translation_cache hit (keyed on
            # title+summary), so this is mostly free for events already seen.
            allow_fallback = bool(
                sched_cfg["digest"].get("allow_fallback_when_ai_down", True))
            cards: list[dict[str, Any]] = []
            kept_rows: list[dict[str, Any]] = []
            # Degraded pool: fallback (literal-translate) cards held back unless
            # the WHOLE round is fallback — i.e. both Claude AND Gemini are down.
            # A round with any real classification never touches this, so a
            # one-off transient rate-limit can't leak a machine-translated card.
            degraded_pool: list[tuple[dict[str, Any], dict[str, Any]]] = []
            # Content-dedup within THIS round: two events with an identical
            # headline but different event_ids (60-min bucket boundary) would
            # otherwise both classify + ship as separate cards. The persistent
            # `content:` marker only guards ACROSS rounds (it's written after the
            # push), so same-round dups need this in-memory guard.
            seen_sigs: set[str] = set()
            # Story dedup: vs what the group already got in the last few hours,
            # and vs cards already picked this round (digest.same_story).
            story_h = float(sched_cfg["digest"].get("story_window_hours", 6))
            story_seen = digest.recent_sent_titles(store, now_utc(), story_h)
            from .utils_time import parse_iso as _parse_iso
            for row in candidates:
                if len(cards) >= max_cards:
                    break
                title = str(row.get("title") or "")
                sig = digest.content_sig(title)
                if sig and sig in seen_sigs:
                    log.info("digest: in-round content dup skipped event_id=%s",
                             row.get("event_id"))
                    continue
                if sig:
                    seen_sigs.add(sig)
                why = digest.same_story(title, story_seen)
                if why:
                    log.info("digest: same story already sent (%s) skipped event_id=%s: %s",
                             why, row.get("event_id"), title[:80])
                    continue
                summary = str(row.get("summary") or "")
                src_list = [s for s in str(row.get("source_list") or "").split(",") if s]
                first_seen = _parse_iso(row.get("first_seen_ts"))
                age_hours = None
                if first_seen:
                    age_hours = (now_utc() - first_seen).total_seconds() / 3600.0
                a = news_alert.classify_and_rewrite(
                    title, summary,
                    source_id=",".join(src_list[:2]),
                    age_hours=age_hours,
                    store=store,
                )
                relevant = (a.relevance_to_gold or "none") in ("high", "medium")
                try:
                    score_val = float(row.get("score") or 0)
                except (TypeError, ValueError):
                    score_val = 0.0
                card = {
                    "alert": a, "score": score_val,
                    "source_list": src_list, "url": str(row.get("url") or ""),
                    "first_seen": first_seen,
                    "topic_bucket": str(row.get("topic_bucket") or "other"),
                }
                # Quality gate: a REAL classification (not the Google-translate
                # fallback) that is gold-relevant (high/medium).
                if a.should_send and not a.is_fallback and relevant:
                    cards.append(card)
                    kept_rows.append(row)
                    story_seen.append(title)
                elif a.should_send and a.is_fallback and relevant and allow_fallback:
                    # Hold for degraded mode — published only if no real card
                    # survives the whole round (see below).
                    degraded_pool.append((card, row))
                else:
                    log.info("news round dropped event_id=%s reason=%s relevance=%s fallback=%s",
                             row.get("event_id"), a.reason, a.relevance_to_gold, a.is_fallback)
                    # Ledger the drop. The classify call was already paid for;
                    # one sheet row makes the relevance gate auditable — the
                    # operator marks fb_type=missed on anything that SHOULD
                    # have gone out, and that list drives the next tuning pass.
                    try:
                        content_records.append(content_log.record_card(
                            route="digest", decision="rejected",
                            event_id=str(row.get("event_id") or ""),
                            topic_bucket=card["topic_bucket"],
                            score=round(score_val, 2),
                            headline_th=a.headline_th,
                            en_title=title,
                            source=_source_label(src_list),
                            flags=("rejected:%s relevance=%s%s" % (
                                a.reason or "unknown", a.relevance_to_gold,
                                " fallback" if a.is_fallback else "")),
                        ))
                    except Exception:
                        log.exception("content_log record (digest reject) failed event=%s", row.get("event_id"))
            degraded_mode = False
            if not cards and degraded_pool:
                # Full classifier outage: both Claude and Gemini were unavailable
                # for every candidate, so each fell back to literal translation.
                # Publish the top cards (already score-ranked) rather than leave
                # the channel silent for the whole outage — flagged "โหมดสำรอง"
                # so the reader knows the Thai is machine-translated.
                degraded_mode = True
                for card, row in degraded_pool[:max_cards]:
                    card["degraded"] = True
                    cards.append(card)
                    kept_rows.append(row)
                log.warning("news round %s: classifier outage — sending %d fallback "
                            "card(s) in degraded mode", slot, len(cards))
            log.info("news round %s: %d/%d candidates kept%s", slot, len(cards),
                     len(candidates), " (degraded)" if degraded_mode else "")
            # No cards this round: DON'T early-return — fall through to the
            # heartbeat (step 8) + social-feed flush (step 8b) + state flush.
            # A quiet digest window happens most of the day; early-returning
            # here starved the watchdog heartbeat (false silence alarms) and
            # dropped social drafts queued by breaking/alert pushes earlier in
            # THIS same run.
            carousel = news_update_carousel(cards, slot, degraded=degraded_mode) if cards else None
            if carousel and news_target:
                line = line or LineClient.from_env()
                alt = alt_text_for_digest(
                    slot, [c["alert"].headline_th or "" for c in cards], degraded_mode)
                # bypass_quiet: the 04:30 round sits inside the 04:00-05:00 ICT
                # quiet window. A scheduled once-per-window summary should land
                # on time regardless (same exemption as the 04:40 calendar
                # briefing) — otherwise quiet-hours silently eats the 04:30
                # round AND mark_sent records it as delivered.
                resp = _push_or_skip(line, news_target, alt, carousel, sched_cfg,
                                     label="digest", bypass_quiet=True, store=store,
                                     priority=PRIORITY_CORE)
                # Only mark the slot delivered once it reached ≥1 recipient.
                # Marking on a full failure (status 0/5xx/429 to all) silently
                # burns the whole round — the 210-min catch-up window would skip
                # it forever; leaving it unmarked lets the next run retry.
                if _delivered(resp):
                    digest.mark_sent(store, slot, resp["status"])
                # Per-event sent_log rows: mark each event as digest so the next
                # window round won't repeat it, and EOD top_topics counts only
                # events that actually reached the user.
                if _delivered(resp):
                    for card, row in zip(cards, kept_rows):
                        ev_id = str(row.get("event_id") or "")
                        store.upsert("sent_log", {
                            "event_id": ev_id,
                            "route_type": "digest",
                            "sent_ts": iso_utc(now_utc()),
                            "line_status": resp["status"],
                        })
                        # Content-signature marker: lets a LATER round skip the
                        # same headline if it resurfaces under a new event_id
                        # (60-min bucket boundary). route_type="content" so it is
                        # a dedup key only — delivery_stats ignores it.
                        csig = digest.content_sig(str(row.get("title") or ""))
                        if csig:
                            store.upsert("sent_log", {
                                "event_id": f"content:{csig}",
                                "route_type": "content",
                                "sent_ts": iso_utc(now_utc()),
                                "line_status": resp["status"],
                            })
                        try:
                            if "digest" in draft_routes:
                                a = card["alert"]
                                social_records.append(social_feed.record_news_event(
                                    route="digest",
                                    category=a.category,
                                    tone=a.tone,
                                    impact_level=score_to_impact(card["score"])[0],
                                    headline_th=a.headline_th,
                                    body_th=a.body_th,
                                    impact_th=a.impact_th,
                                    source=_source_label(card["source_list"]),
                                    url=card["url"],
                                    en_title=str(row.get("title") or ""),
                                    en_summary=str(row.get("summary") or ""),
                                    compose=compose_drafts,
                                ))
                        except Exception:
                            log.exception("social_feed record (digest) failed event=%s", row.get("event_id"))
                        try:
                            a = card["alert"]
                            content_records.append(content_log.record_card(
                                route="digest", decision="sent",
                                event_id=ev_id,
                                topic_bucket=card["topic_bucket"],
                                score=round(card["score"], 2),
                                category=a.category, tone=a.tone,
                                impact_level=score_to_impact(card["score"])[0],
                                headline_th=a.headline_th,
                                body_th=a.body_th,
                                impact_th=a.impact_th,
                                en_title=str(row.get("title") or ""),
                                source=_source_label(card["source_list"]),
                                flags=_card_flags(a, "degraded" if card.get("degraded") else ""),
                            ))
                        except Exception:
                            log.exception("content_log record (digest) failed event=%s", row.get("event_id"))
                # CHUM News Bot (Telegram) is INDEPENDENT of LINE — push every card
                # regardless of the LINE result (worker dedups on event_id+route).
                if tg_news:
                    for card, row in zip(cards, kept_rows):
                        ev_id = str(row.get("event_id") or "")
                        try:
                            _a = card["alert"]
                            tg_news.post(telegram_news.build_payload(
                                event_id=ev_id,
                                route="digest",
                                category=_a.category,
                                tone=_a.tone,
                                impact_level=score_to_impact(card["score"])[0],
                                # ENGLISH/global — prefer the English title (Thai rewrite is LINE-only).
                                headline_th=str(row.get("title") or _a.headline_th),
                                body_th=[],
                                impact_th=None,
                                source=_source_label(card["source_list"]),
                                url=card["url"],
                            ))
                        except Exception:
                            log.exception("telegram news push (digest) failed event=%s", ev_id)

    # 8. Heartbeat — stamp pipeline liveness before flush so the watchdog
    # can distinguish "cron stopped" from "cron ran but no news today".
    if mode in ("cron", "event"):
        health.write_heartbeat(store, items_seen=len(items))

    # 8b. Append social-feed + content-ledger rows (best-effort; never blocks)
    n_feed = social_feed.flush(store, social_records)
    if n_feed:
        log.info("social_feed: appended %d row(s)", n_feed)
    n_content = content_log.flush(store, content_records)
    if n_content:
        log.info("content_log: appended %d row(s)", n_content)

    # 8c. First Squawk live mirror — piggyback the 5-min news cron (which the
    # cron-job.org dispatcher already fires) so it needs NO separate dispatcher
    # job (same trick as the content_review weekend piggyback). Its own
    # min-interval guard (source_state `_squawk`) throttles it to
    # squawk.min_interval_min so it doesn't scrape on every 5-min tick. Best-effort
    # + env-gated; the standalone squawk_mirror.yml stays as the throttled fallback.
    # Gate on X creds too: without them the mirror would scrape (Apify $) +
    # compose (Sonnet $) and only THEN fail to post — pure waste. Skip up front.
    #
    # Shared scrape (2026-09-27, Apify budget): @FirstSquawk is ALREADY one of
    # the x_accounts handles, so when this tick's X scrape ran we hand its
    # FirstSquawk tweets to the mirror instead of paying for a second Apify call
    # on the same account. Only when the handle is NOT in the news scrape does
    # the mirror fall back to its own interval-gated scrape.
    sq_cfg = src_cfg.get("squawk") or {}
    sq_events = str(sq_cfg.get("source", "firstsquawk")) == "events"
    if (mode in ("cron", "event") and os.environ.get("X_API_KEY")
            and (sq_events or (os.environ.get("APIFY_TOKEN")
                               and apify_meta.get("budget_level") != "exhausted"))):
        sq_handle = str(sq_cfg.get("handle") or "FirstSquawk").lower()
        xc = src_cfg.get("x_accounts") or {}
        shared = bool(xc.get("enabled")) and sq_handle in [
            str(h).lower() for h in (xc.get("handles") or [])]
        run_sq, sq_entries = False, None
        if sq_cfg.get("enabled") is not False and sq_events:
            # events mode: post the classifier-approved stories (any source),
            # breaking before alert. No Apify here at all — the stories came
            # from this run's normal fetch.
            try:
                from . import squawk_mirror
                ordered = sorted(x_candidates, key=lambda c: c["route"] != "breaking")
                squawk_mirror.mirror_events(store, ordered, sq_cfg)
            except Exception:  # noqa: BLE001 — X autopost is best-effort
                log.exception("run_once: x_autopost (events) failed")
        elif sq_cfg.get("enabled") is not False:
            if shared:
                if apify_meta.get("x_scraped"):
                    run_sq = True
                    sq_entries = [e for e in apify_entries
                                  if e.get("source_id") == f"x_{sq_handle}"]
            elif _apify_due(store, "_squawk", int(sq_cfg.get("min_interval_min", 15))):
                run_sq = True
        if run_sq:
            try:
                from . import squawk_mirror
                n_sq = squawk_mirror.mirror(
                    store, token=os.environ.get("APIFY_TOKEN", ""), cfg=sq_cfg,
                    entries=sq_entries)
                _mark_apify(store, "_squawk", n_sq)
            except Exception:  # noqa: BLE001 — mirror is best-effort, never block the run
                log.exception("run_once: squawk_mirror piggyback failed")

    # Growth CTA (twice a week): invite X followers into Telegram / the Gold
    # Week Ahead email. Self-gated on day/hour/sent_log + X creds.
    if mode == "cron":
        try:
            from . import x_cta
            x_cta.maybe_post(store, (src_cfg.get("growth") or {}).get("cta"))
        except Exception:  # noqa: BLE001
            log.exception("run_once: x_cta failed")

    # 9. Flush state
    store.flush()
    cs = news_alert.run_cache_stats()
    log.info("done. sheets API calls=%d | classifier cache %d/%d hits (%s%%), "
             "%d fallback", store.api_calls, cs["hits"], cs["total"],
             cs["hit_pct"] if cs["hit_pct"] >= 0 else "n/a", cs["fallbacks"])

    # 10. External dead-man ping — ONLY after a successful flush. A liveness
    # signal must mean "a full iteration completed, state persisted"; pinging
    # before flush (the old order) marked the run healthy even when the Sheets
    # write crashed, so the external monitor never caught state-write failures.
    # If flush() raised above, we never reach here → the ping is withheld → the
    # missed-ping alert fires. This is the escalation path for a flush failure
    # that works even when the in-repo health log can't be written (it too needs
    # a flush). Env-gated; best-effort.
    if mode in ("cron", "event"):
        health.ping_deadman(os.environ.get("HEALTHCHECK_PING_URL"))
    return 0


# --------------- Event-mode loop ---------------

async def run_verify_sources() -> int:
    """Weekly probe — checks every enabled source URL + FF JSON + FF HTML
    parser. Pushes a health alert if anything broke (and the failure
    isn't already in health_log within cooldown)."""
    import asyncio as _aio
    import httpx
    src_cfg, _, sched_cfg = _load_configs()
    sources = [s for s in src_cfg.get("sources", []) if s.get("enabled")]

    store = Store.from_env()
    store.connect()
    store.load_all()
    failures: list[tuple[str, str]] = []

    async def _probe(s):
        url = s.get("url")
        if not url:
            return s["id"], "no_url"
        try:
            # Same UA the cron fetcher uses for this source — probing with a
            # different one could pass/fail for reasons the live fetch never sees.
            ua = s.get("user_agent") or "gold-news-pipeline/verify"
            async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                          headers={"User-Agent": ua}) as c:
                r = await c.get(url)
            if r.status_code >= 400:
                return s["id"], f"http_{r.status_code}"
            return s["id"], "ok"
        except Exception as e:
            return s["id"], f"err_{type(e).__name__}"

    results = await _aio.gather(*[_probe(s) for s in sources])
    for sid, status in results:
        if status != "ok":
            failures.append((sid, f"verify_{status}"))
        else:
            # verify_* warnings are owned by THIS weekly probe: only a passing
            # probe clears them (the cron recovery loop skips them — it used to
            # "resolve" FXStreet's 403 one cron after verify raised it).
            for row in store.all_rows("health_log"):
                wt = str(row.get("warning_type") or "")
                if row.get("source_id") == sid and wt.startswith("verify_") and not row.get("resolved_ts"):
                    health.resolve_warning(store, sid, wt)

    # FF JSON
    try:
        events = cal.fetch_calendar()
        if not events:
            failures.append(("forexfactory_json", "verify_empty"))
    except Exception as e:
        failures.append(("forexfactory_json", f"verify_err_{type(e).__name__}"))

    # FF HTML scraper
    try:
        from . import ff_scraper
        scraped = ff_scraper.scrape_ff_html()
        if not scraped:
            failures.append(("forexfactory_html", "verify_scrape_empty"))
    except Exception as e:
        failures.append(("forexfactory_html", f"verify_scrape_err_{type(e).__name__}"))

    log.info("verify_sources: %d sources checked, %d failures",
             len(sources) + 2, len(failures))

    health_target = os.environ.get("LINE_HEALTH_TARGET", "")
    if failures and health_target:
        cooldown = int(sched_cfg.get("health", {}).get("alert_cooldown_minutes", 60))
        emitted: list[tuple[str, str]] = []
        for sid, wtype in failures:
            if health.raise_warning(store, sid, wtype, cooldown):
                emitted.append((sid, wtype))
        if emitted:
            line = LineClient.from_env()
            bubble = health_bubble(emitted)
            alt = f"⚠️ Verify — {len(emitted)} source issue(s)"
            _push_or_skip(line, health_target, alt, bubble, sched_cfg, label="verify", store=store)
    store.flush()
    return 0


def _eod_recap_text(stats: dict, short_date: str) -> str:
    """Plain-text EoD recap for the ops Telegram fallback. The recap is a
    PRIVATE 1:1 card; when LINE can't deliver it (quota/429), the operator's
    private Telegram DM is the right home for it — so the daily summary isn't
    lost while LINE is down. Mirrors the eod_recap_bubble content."""
    lines = [f"🌙 สรุปสิ้นวัน {short_date}"]
    lines.append(
        f"Breaking {stats.get('breaking_n', 0)} · Alert {stats.get('alert_n', 0)} · "
        f"Digest {stats.get('digest_events_n', 0)} · "
        f"ปฏิทิน {stats.get('calendar_pre_n', 0)}+{stats.get('calendar_post_n', 0)}")
    tt = stats.get("top_topics") or []
    if tt:
        lines.append("หัวข้อเด่น: " + ", ".join(f"{t}({n})" for t, n, _ in tt[:5]))
    cl_total = stats.get("classifier_total", 0)
    if cl_total:
        lines.append(f"Classifier: kept {stats.get('classifier_kept', 0)}/{cl_total}, "
                     f"fallback {stats.get('classifier_fallback', 0)}")
    hw = stats.get("health_warnings") or []
    if hw:
        lines.append("⚠ สุขภาพระบบ:")
        lines.extend(f"  • {w}" for w in hw[:8])
    else:
        lines.append("✅ ระบบปกติ")
    return "\n".join(lines)


def _report_date_ict(ict_now):
    """ICT date an end-of-day report (eod_recap / scorecard) is FOR. Fired in
    the afternoon/evening → today; fired before noon (throttled cron slipped
    past midnight) → yesterday."""
    from datetime import timedelta
    return ict_now.date() if ict_now.hour >= 12 else (ict_now - timedelta(days=1)).date()


async def run_eod_recap() -> int:
    """End-of-day recap @ 23:00 ICT. Idempotent per ICT date that the
    recap is FOR (not the date the workflow happens to fire on).

    GitHub free-tier cron drops can delay this run past midnight ICT.
    When we fire at 01:xx ICT, the day we're summarising is yesterday,
    not "today" — so both the date label and the activity window
    must align on the recap's target day."""
    # Guard on the day being RECAPPED, not the wall clock: the 23:00 ICT Friday
    # run is routinely throttled past midnight into Saturday ICT, and a
    # wall-clock weekend guard then dropped every Friday recap.
    if _report_date_ict(now_ict()).weekday() >= 5:
        log.info("recap day is a weekend (ICT) — skipping eod_recap")
        return 0
    src_cfg, _, sched_cfg = _load_configs()
    store = Store.from_env()
    store.connect()
    store.load_all()

    from datetime import datetime, time as _t, timedelta, timezone as _tz
    from .utils_time import ICT

    ict = now_ict()
    # Heuristic: hour >= 12 means we're firing on the same day the
    # recap is FOR (the scheduled 23:00 ICT slot). Below 12 means the
    # cron dropped and we're now running on the next ICT day — recap
    # is for the day that just ended.
    recap_for_date = _report_date_ict(ict)
    recap_start_ict = datetime.combine(recap_for_date, _t.min, tzinfo=ICT)
    recap_end_ict   = recap_start_ict + timedelta(days=1)
    today_start = recap_start_ict.astimezone(_tz.utc)
    today_end   = recap_end_ict.astimezone(_tz.utc)

    target_key = recap_for_date.strftime("%Y-%m-%d")
    sent_key = f"eod:{target_key}"
    if store.get("sent_log", (sent_key, "eod_recap")):
        log.info("eod_recap already sent for %s — skipping", target_key)
        store.flush()
        return 0
    breaking_n = alert_n = cal_pre_n = cal_post_n = digest_n = 0
    from .utils_time import parse_iso
    for row in store.all_rows("sent_log"):
        ts = parse_iso(row.get("sent_ts"))
        if not ts or ts < today_start or ts >= today_end:
            continue
        rt = row.get("route_type", "")
        if rt == "breaking": breaking_n += 1
        elif rt == "alert": alert_n += 1
        elif rt == "calendar_pre": cal_pre_n += 1
        elif rt == "calendar_post": cal_post_n += 1
        # Count digest-routed EVENTS only — exclude the "digest:{slot}" per-round
        # marker rows (also route_type=digest). This is the true "Digest events"
        # figure; the old sum-over-topic_stats double-counted breaking+alert.
        elif rt == "digest" and not str(row.get("event_id", "")).startswith("digest:"):
            digest_n += 1

    # Top topics — only count events that were ACTUALLY PUSHED (not the
    # classifier-rejected ones). We intersect sent_log (filtered to the
    # recap window) with event_state to pick up topic_bucket per pushed
    # event. Pre-classifier this counted every clustered event regardless
    # of whether it reached the user, which was misleading.
    pushed_event_ids: set[str] = set()
    for row in store.all_rows("sent_log"):
        ts = parse_iso(row.get("sent_ts"))
        if not ts or ts < today_start or ts >= today_end:
            continue
        rt = row.get("route_type", "")
        if rt in ("breaking", "alert", "digest"):
            ev_id = row.get("event_id", "")
            if ev_id:
                pushed_event_ids.add(ev_id)

    topic_stats: dict[str, list[float]] = {}
    for row in store.all_rows("event_state"):
        if row.get("event_id") not in pushed_event_ids:
            continue
        topic = row.get("topic_bucket", "other")
        sc = float(row.get("score") or 0)
        topic_stats.setdefault(topic, []).append(sc)

    top_topics = [
        (topic, len(scores), max(scores))
        for topic, scores in topic_stats.items()
    ]
    top_topics.sort(key=lambda x: (-x[2], -x[1]))
    # digest-routed events only (top_topics above still spans all pushed events —
    # that's intentionally "what topics were hot today").
    digest_events_n = digest_n

    # Classifier counters — 24h rolling window (Batch O: was cumulative
    # forever, now resets so degradation alerts fire on recent activity).
    # Token totals are still monthly (separate field on the same row).
    cl = news_alert.get_classifier_counters(store, source_id=None)
    classifier_kept = cl.get("kept", 0)
    classifier_rejected = cl.get("rejected", 0)
    classifier_fallback = cl.get("fallback", 0)
    classifier_total = classifier_kept + classifier_rejected
    month_tokens_in = cl.get("month_tokens_in", 0)
    month_tokens_out = cl.get("month_tokens_out", 0)

    stats = {
        "breaking_n": breaking_n,
        "alert_n": alert_n,
        "digest_events_n": digest_events_n,
        "calendar_pre_n": cal_pre_n,
        "calendar_post_n": cal_post_n,
        "top_topics": top_topics,
        "classifier_total": classifier_total,
        "classifier_kept": classifier_kept,
        "classifier_rejected": classifier_rejected,
        "classifier_fallback": classifier_fallback,
        "month_tokens_in": month_tokens_in,
        "month_tokens_out": month_tokens_out,
        "month_label": cl.get("month", ""),
    }

    # Daily health digest — the once-a-day roll-up. Routine warnings no longer
    # push per-cron (that was the flex spam); they surface here instead. We
    # compute the CURRENT snapshot fresh (accurate "right now" state) plus the
    # 24h alert count. Best-effort — never blocks the recap.
    try:
        from . import line_flex as _lf
        hc = sched_cfg.get("health", {})
        health_labels: list[str] = []
        for s in src_cfg["sources"]:
            if s.get("enabled"):
                for sid, wt in health.check_source_health(store, s, hc):
                    health_labels.append(f"{_lf.SOURCE_NAMES.get(sid, sid)}: {_lf._format_warning(sid, wt)}")
        for _wt, msg in health.check_pipeline_health(store):
            health_labels.append(msg)
        stats["health_warnings"] = health_labels
        stats["health_alerts_24h"] = health.count_warnings_since(store, 24)
    except Exception:
        log.exception("eod health digest failed — recap still sent")

    # Daily recap is a private end-of-day summary — 1:1 chat ONLY, never the
    # group (same policy as the scorecard). Push to the first U-prefixed id.
    target = _private_target()
    if not target:
        log.warning("no 1:1 (U...) target in LINE_NEWS_TARGET — skipping eod_recap push")
        store.flush()
        return 0
    line = LineClient.from_env()
    short_date = f"{recap_for_date.day}/{recap_for_date.month}/{recap_for_date.year % 100}"
    bubble = eod_recap_bubble(stats, short_date)
    alt = (f"🌙 EoD — {breaking_n} breaking, {alert_n} alert, "
           f"{cal_pre_n}+{cal_post_n} calendar")
    # bypass_quiet: a cron-drop can push this run to 04:00-04:59 ICT (targeting
    # yesterday) — inside the quiet window. The recap is once/day and must not be
    # silently eaten there (it would never retry). 23:00 ICT is outside quiet anyway.
    resp = _push_or_skip(line, target, alt, bubble, sched_cfg, label="eod_recap",
                         bypass_quiet=True, store=store, priority=PRIORITY_CORE)
    if resp["status"] == 200:
        store.upsert("sent_log", {
            "event_id": sent_key, "route_type": "eod_recap",
            "sent_ts": iso_utc(now_utc()), "line_status": 200,
        })
        try:
            social_feed.flush(store, [social_feed.record_recap(stats, short_date)])
        except Exception:
            log.exception("social_feed recap record failed")
    elif ops_alert.is_configured():
        # LINE couldn't deliver (quota-gated / 429 / error). The recap is
        # private, so send the text to the operator's ops Telegram DM — the
        # daily summary shouldn't vanish just because LINE is exhausted. Mark
        # sent so a same-day catch-up run doesn't DM it twice.
        if ops_alert.send_ops_alert(_eod_recap_text(stats, short_date)):
            store.upsert("sent_log", {
                "event_id": sent_key, "route_type": "eod_recap",
                "sent_ts": iso_utc(now_utc()), "line_status": "ops",
            })
    store.flush()
    log.info("eod_recap done: %s", stats)
    return 0


async def run_social_seed() -> int:
    """Append one test draft to social_feed (creating the worksheet if needed).
    Lets you exercise the approve→post path without waiting for live news. The
    draft is clearly labelled as a test; delete the tweet from X afterwards."""
    store = Store.from_env()
    store.connect()
    rec = social_feed.record_news_event(
        route="test", category="Test", tone="neutral", impact_level="LOW",
        headline_th="ทดสอบระบบ social feed (ลบได้)",
        body_th=["draft ทดสอบจาก pipeline"],
        impact_th="ทดสอบการโพสต์อัตโนมัติขึ้น X",
        source="Pipeline", url="",
    )
    n = social_feed.flush(store, [rec])
    log.info("social_seed: appended %d test row(s) to social_feed", n)
    return 0


async def run_social_post() -> int:
    """Post approved social_feed drafts to X. Reads the social_feed worksheet,
    finds rows where `approved`=yes AND `posted` is empty, posts each via the X
    API, and stamps `posted` with the tweet URL. The operator gates every post
    by typing yes in the Sheet — nothing is posted automatically.

    Lightweight: no load_all / flush — it reads the feed tab and writes single
    cells directly. Per-tweet failures are logged and retried next run."""
    store = Store.from_env()
    store.connect()
    limit = int(os.environ.get("SOCIAL_POST_LIMIT", "5"))
    n = social_feed.post_pending(store, limit=limit)
    log.info("social_post: posted %d tweet(s)", n)
    return 0


async def run_squawk_mirror() -> int:
    """Mirror First Squawk's live gold-relevant headlines to @tradetongkam as
    Thai tweets (`--mode squawk_mirror`). Runs alongside daily_brief. Gold-only
    filter + per-day cap + auto-post. Env-gated on APIFY_TOKEN (scrape) +
    ANTHROPIC (re-voice) + X creds (post); any unset ⇒ safe no-op. Config lives
    under `squawk:` in sources.yaml."""
    from . import squawk_mirror
    cfg = (_load_yaml("sources.yaml") or {}).get("squawk") or {}
    if cfg.get("enabled") is False:
        log.info("squawk_mirror: disabled in sources.yaml — skipping")
        return 0
    if str(cfg.get("source", "firstsquawk")) == "events":
        log.info("squawk_mirror: source=events — X autopost runs inside the news "
                 "cron (run_once); standalone FirstSquawk scrape is off")
        return 0
    store = Store.from_env()
    store.connect()
    token = os.environ.get("APIFY_TOKEN", "")
    n = squawk_mirror.mirror(store, token=token, cfg=cfg)
    log.info("squawk_mirror: posted %d tweet(s)", n)
    return 0


async def run_daily_brief() -> int:
    """Daily brief: the day's curated social_feed events → 3 @tradetongkam
    artifacts (tweets / FB article / video script) → one Notion review page.

    Env-gated, best-effort. NOTION_TOKEN + NOTION_BRIEF_PARENT unset → DRY RUN:
    the markdown is written to snapshots/ and logged, nothing is posted. No
    ANTHROPIC key → logs and exits 0. Never crashes the schedule."""
    # In CI the snapshot is ephemeral, so a dry run there would burn a Sonnet
    # call every day for nothing. Skip BEFORE compose when running in GitHub
    # Actions without Notion configured; local runs still do the full dry run.
    if os.environ.get("GITHUB_ACTIONS") and not (
            os.environ.get("NOTION_TOKEN") and os.environ.get("NOTION_BRIEF_PARENT")):
        log.info("daily_brief: not configured (NOTION_TOKEN/NOTION_BRIEF_PARENT "
                 "unset) — skipping compose in CI to avoid spend. Set the secrets "
                 "to go live.")
        return 0
    store = Store.from_env()
    store.connect()

    # Idempotency: once a brief exists for today it must not be rebuilt. The
    # dispatcher (cron-job.org exact-time) can fire alongside the throttled
    # native schedule / a retry; without this guard that double-creates the
    # Notion page + log row. A row is only written after a successful Notion
    # post, so a failed run leaves no row and correctly retries next fire.
    date_label = to_ict(now_utc()).strftime("%d %b %Y")
    _, _log_rows = store.read_feed(daily_brief.LOG_TAB)
    if daily_brief.already_built_for(_log_rows, date_label):
        log.info("daily_brief: already built for %s — skipping (idempotent)",
                 date_label)
        return 0

    events = daily_brief.collect_brief_events(store)
    if not events:
        log.info("daily_brief: no breaking/alert events in window — nothing to do")
        return 0
    brief = daily_brief.compose_brief(events)
    if not brief or not brief.get("tweets"):
        log.warning("daily_brief: compose returned nothing — skipping")
        return 0

    title = f"{daily_brief.BRIEF_ICON} Gold Daily Brief — {date_label} (@tradetongkam)"
    n_ev = len(events)

    # Always write the local snapshot (audit trail + the dry-run deliverable).
    try:
        os.makedirs("snapshots", exist_ok=True)
        md = daily_brief.render_markdown(brief, date_label=date_label, event_count=n_ev)
        fname = f"snapshots/daily_brief_{to_ict(now_utc()).strftime('%Y%m%d')}.md"
        with open(fname, "w", encoding="utf-8") as f:
            f.write(md)
        log.info("daily_brief: wrote %s", fname)
    except Exception:  # noqa: BLE001 — snapshot is best-effort
        log.exception("daily_brief: snapshot write failed")

    token = os.environ.get("NOTION_TOKEN")
    parent = os.environ.get("NOTION_BRIEF_PARENT")
    if not token or not parent:
        log.info("daily_brief: DRY RUN (NOTION_TOKEN/NOTION_BRIEF_PARENT unset) — "
                 "%d tweets, article=%d chars, script=%d chars",
                 len(brief["tweets"]), len(brief.get("fb_article", "")),
                 len(brief.get("video_script", "")))
        return 0

    # Build the artwork prompt (the day's economic-calendar poster) to embed in
    # the Notion page — the operator gens it in ChatGPT (web, their subscription,
    # no API) and drops the image into the page for the posters to pick up.
    artwork_prompt = ""
    try:
        cal_hi = [e for e in cal.filter_today_ict(cal.fetch_calendar())
                  if e.impact in ("High", "Medium")]
        artwork_prompt = image_gen.calendar_artwork_prompt(cal_hi, date_label)
    except Exception:  # noqa: BLE001 — artwork prompt is best-effort
        log.exception("daily_brief: artwork prompt build failed")
    blocks = daily_brief.render_notion_blocks(brief, date_label=date_label,
                                              event_count=n_ev,
                                              artwork_prompt=artwork_prompt)
    page = daily_brief.post_to_notion(title=title, blocks=blocks,
                                      token=token, parent_id=parent)
    if page:
        log.info("daily_brief: posted Notion page %s", page["url"])
        # Persist page id + article so --mode fb_post can read approval later.
        daily_brief.log_brief(store, date_label=date_label, page_id=page["id"],
                              page_url=page["url"], brief=brief)
    else:
        log.warning("daily_brief: Notion post failed (snapshot kept)")
    return 0


async def run_video_brief() -> int:
    """Video brief (Phase 3): the latest daily_brief_log video_script → a
    faceless vertical reel (Thai TTS + karaoke subtitles) via JSON2Video.

    Env-gated + best-effort. Always writes the movie-JSON snapshot for review;
    JSON2VIDEO_KEY unset → DRY RUN (no render). The rendered MP4 then flows into
    the one-tick approval → reel_post (Phase 3b)."""
    store = Store.from_env()
    store.connect()
    headers, rows = store.read_feed(daily_brief.LOG_TAB)
    if not rows:
        log.info("video_brief: no daily_brief_log rows — nothing to do")
        return 0
    row = rows[-1]                                  # newest brief
    # Idempotency: if this row already has a rendered MP4, don't re-render (the
    # dispatcher may fire again alongside the throttled native schedule).
    if "video_url" in headers and str(row.get("video_url") or "").strip():
        log.info("video_brief: latest brief already rendered — skipping (idempotent)")
        return 0
    script = str(row.get("video_script") or "").strip()
    if not script:
        log.info("video_brief: latest brief has no video_script")
        return 0
    scenes = video_brief.parse_scenes(script)
    if not scenes:
        log.warning("video_brief: no scenes parsed from script")
        return 0

    date_label = str(row.get("date") or to_ict(now_utc()).strftime("%d %b %Y"))
    # Per-scene backgrounds: typographic card / Pexels b-roll / gradient text.
    # No key → all scenes fall back to gradient text (still a valid reel).
    visuals = video_brief.resolve_visuals(
        scenes, pexels_key=os.environ.get("PEXELS_API_KEY"))
    payload = video_brief.build_payload(
        scenes, title=f"Gold Daily Brief — {date_label}", visuals=visuals)

    try:
        os.makedirs("snapshots", exist_ok=True)
        fn = f"snapshots/video_payload_{to_ict(now_utc()).strftime('%Y%m%d')}.json"
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        log.info("video_brief: wrote %s (%d scenes)", fn, len(scenes))
    except Exception:  # noqa: BLE001 — snapshot is best-effort
        log.exception("video_brief: snapshot write failed")

    key = os.environ.get("JSON2VIDEO_KEY")
    if not key:
        log.info("video_brief: DRY RUN (JSON2VIDEO_KEY unset) — %d scenes parsed",
                 len(scenes))
        return 0
    url = video_brief.submit_and_wait(payload, api_key=key)
    if not url:
        log.warning("video_brief: render failed (payload snapshot kept)")
        return 0
    log.info("video_brief: rendered MP4 %s", url)
    # Stash the MP4 on the log row + attach it to the Notion page for review.
    if "video_url" in headers:
        try:
            store.set_feed_cell(daily_brief.LOG_TAB, row["_row"],
                                headers.index("video_url") + 1, url)
        except Exception:  # noqa: BLE001
            log.exception("video_brief: could not stamp video_url")
    notion_token = os.environ.get("NOTION_TOKEN")
    page_id = str(row.get("page_id") or "").strip()
    if notion_token and page_id:
        fb_publish.attach_video_to_notion(page_id, notion_token, url)
    return 0


async def run_fb_post() -> int:
    """Publish approved daily-brief FB articles (Phase 2). Reads
    `daily_brief_log`, and for the most recent not-yet-posted row, checks the
    Notion FB approval checkbox; if ticked, posts the stored article to the
    Facebook Page and stamps `fb_posted` with the post URL.

    Env-gated: FB_PAGE_ID/FB_PAGE_TOKEN unset → no-op; NOTION_TOKEN is needed to
    read the approval checkbox. Nothing posts without an explicit tick."""
    fb_page = os.environ.get("FB_PAGE_ID")
    fb_token = os.environ.get("FB_PAGE_TOKEN")
    notion_token = os.environ.get("NOTION_TOKEN")
    if not fb_page or not fb_token:
        log.info("fb_post: FB_PAGE_ID/FB_PAGE_TOKEN unset — no-op")
        return 0
    if not notion_token:
        log.info("fb_post: NOTION_TOKEN unset — cannot read approval, no-op")
        return 0

    store = Store.from_env()
    store.connect()
    headers, rows = store.read_feed(daily_brief.LOG_TAB)
    if not rows or "fb_posted" not in headers:
        return 0
    posted_col = headers.index("fb_posted") + 1

    n = 0
    for r in reversed(rows):                       # newest first
        if str(r.get("fb_posted") or "").strip():
            continue
        page_id = str(r.get("page_id") or "").strip()
        article = str(r.get("fb_article") or "").strip()
        if not page_id or not article:
            continue
        if not fb_publish.is_fb_approved(page_id, notion_token):
            continue
        # Prefer a photo post (artwork + caption). Artwork = the image the
        # operator dropped into the Notion page (ChatGPT-generated); fall back to
        # a Drive-hosted artwork (API path) if that's what's set.
        url = None
        img = fb_publish.get_page_image(page_id, notion_token)
        if not img:
            artwork_id = str(r.get("artwork") or "").strip()
            if artwork_id:
                img = drive_upload.download(artwork_id)
        if img:
            url = fb_publish.post_photo(img, page_id=fb_page, token=fb_token,
                                        message=article)
        if not url:                                # no artwork / photo failed
            url = fb_publish.post_to_page(article, page_id=fb_page, token=fb_token)
        if not url:
            continue                               # left unposted, retry next run
        try:
            store.set_feed_cell(daily_brief.LOG_TAB, r["_row"], posted_col, url)
        except Exception:  # noqa: BLE001
            log.exception("fb_post: mark-posted failed (post WAS made: %s)", url)
        log.info("fb_post: posted FB article %s", url)
        n += 1
        break                                      # one/day content — one per run
    log.info("fb_post: published %d article(s)", n)
    return n


async def run_artwork() -> int:
    """Generate the daily economic-calendar artwork (OpenAI) for social posts.

    Env-gated OPENAI_API_KEY: unset → DRY RUN (build + log the prompt, no spend).
    Best-effort — never crashes. Slice 2 will host it + attach to the FB/X posts
    and the Notion review page (see docs/ARTWORK.md)."""
    key = os.environ.get("OPENAI_API_KEY")
    date_label = to_ict(now_utc()).strftime("%d %b %Y")
    try:
        events = cal.filter_today_ict(cal.fetch_calendar())
        hi = [e for e in events if e.impact in ("High", "Medium")]
    except Exception:  # noqa: BLE001 — calendar is best-effort
        log.exception("artwork: calendar fetch failed")
        hi = []
    prompt = image_gen.calendar_artwork_prompt(hi, date_label)
    log.info("artwork: calendar prompt built (%d high/medium events)", len(hi))
    if not key:
        log.info("artwork: DRY RUN (OPENAI_API_KEY unset) — prompt: %s", prompt[:300])
        return 0
    data = image_gen.generate(prompt, api_key=key)
    if not data:
        log.warning("artwork: generation failed")
        return 0
    try:
        os.makedirs("snapshots", exist_ok=True)
        path = f"snapshots/artwork_{to_ict(now_utc()).strftime('%Y%m%d')}.png"
        image_gen.save_png(data, path)
        log.info("artwork: saved %s (%d bytes)", path, len(data))
    except Exception:  # noqa: BLE001
        log.exception("artwork: save failed")

    # Host on Drive → stamp the latest daily_brief_log row + show in Notion review.
    file_id = drive_upload.upload_png(data, name=f"artwork_{date_label}.png")
    if not file_id:
        log.info("artwork: Drive upload skipped/failed (local snapshot kept)")
        return 0
    log.info("artwork: uploaded to Drive %s", file_id)
    try:
        store = Store.from_env()
        store.connect()
        headers, rows = store.read_feed(daily_brief.LOG_TAB)
        if rows and "artwork" in headers:
            row = rows[-1]
            store.set_feed_cell(daily_brief.LOG_TAB, row["_row"],
                                headers.index("artwork") + 1, file_id)
            notion_token = os.environ.get("NOTION_TOKEN")
            page_id = str(row.get("page_id") or "").strip()
            if notion_token and page_id:
                fb_publish.attach_image_to_notion(page_id, notion_token,
                                                  drive_upload.view_url(file_id))
    except Exception:  # noqa: BLE001
        log.exception("artwork: stamp/attach failed")
    return 0


async def run_reel_post() -> int:
    """Publish approved daily-brief videos as FB Reels (Phase 3b). Reads
    `daily_brief_log`; for the newest row that has a rendered `video_url`, an
    empty `reel_posted`, and a ticked "อนุมัติบทพูด video" checkbox on its Notion
    page, posts the MP4 as a Reel and stamps `reel_posted`.

    Env-gated: FB_PAGE_ID/FB_PAGE_TOKEN unset → no-op; NOTION_TOKEN needed to read
    approval. Nothing posts without an explicit tick."""
    fb_page = os.environ.get("FB_PAGE_ID")
    fb_token = os.environ.get("FB_PAGE_TOKEN")
    notion_token = os.environ.get("NOTION_TOKEN")
    if not fb_page or not fb_token:
        log.info("reel_post: FB_PAGE_ID/FB_PAGE_TOKEN unset — no-op")
        return 0
    if not notion_token:
        log.info("reel_post: NOTION_TOKEN unset — cannot read approval, no-op")
        return 0

    store = Store.from_env()
    store.connect()
    headers, rows = store.read_feed(daily_brief.LOG_TAB)
    if not rows or "reel_posted" not in headers or "video_url" not in headers:
        return 0
    posted_col = headers.index("reel_posted") + 1

    n = 0
    for r in reversed(rows):                       # newest first
        if str(r.get("reel_posted") or "").strip():
            continue
        page_id = str(r.get("page_id") or "").strip()
        video_url = str(r.get("video_url") or "").strip()
        if not page_id or not video_url:
            continue
        if not fb_publish.is_approved(page_id, notion_token,
                                      fb_publish.VIDEO_APPROVE_LABEL):
            continue
        desc = f"บรีฟข่าวทองประจำวัน {r.get('date','')}".strip()
        url = fb_publish.post_reel(video_url, page_id=fb_page, token=fb_token,
                                   description=desc)
        if not url:
            continue                               # left unposted, retry next run
        try:
            store.set_feed_cell(daily_brief.LOG_TAB, r["_row"], posted_col, url)
        except Exception:  # noqa: BLE001
            log.exception("reel_post: mark-posted failed (reel WAS made: %s)", url)
        log.info("reel_post: posted Reel %s", url)
        n += 1
        break                                      # one/day content — one per run
    log.info("reel_post: published %d reel(s)", n)
    return n


async def run_tweet_post() -> int:
    """Post approved daily-brief tweets to X. Reads `daily_brief_log`; for the
    newest row, posts each ticked 'Tweet N' checkbox not already in
    `tweets_posted`, attaching the day's artwork to the LEAD tweet only. Tracks
    posted indices so incremental ticks work. Env-gated X creds + NOTION_TOKEN;
    nothing posts without a tick."""
    x_ready = all(os.environ.get(k) for k in (
        "X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"))
    notion_token = os.environ.get("NOTION_TOKEN")
    if not x_ready:
        log.info("tweet_post: X creds unset — no-op")
        return 0
    if not notion_token:
        log.info("tweet_post: NOTION_TOKEN unset — cannot read approval, no-op")
        return 0

    store = Store.from_env()
    store.connect()
    headers, rows = store.read_feed(daily_brief.LOG_TAB)
    if not rows or "tweets" not in headers or "tweets_posted" not in headers:
        return 0
    tp_col = headers.index("tweets_posted") + 1
    row = rows[-1]
    page_id = str(row.get("page_id") or "").strip()
    try:
        tweets = json.loads(str(row.get("tweets") or "[]"))
    except Exception:  # noqa: BLE001
        tweets = []
    if not page_id or not tweets:
        return 0

    posted = {int(t) for t in str(row.get("tweets_posted") or "").split(",")
              if t.strip().isdigit()}
    ticked = fb_publish.checked_tweet_indices(page_id, notion_token)
    to_post = sorted(ticked - posted)
    if not to_post:
        return 0
    artwork_id = str(row.get("artwork") or "").strip()
    lead_unposted = not posted                     # attach artwork to the 1st ever
    n = 0
    for idx in to_post:
        if idx < 1 or idx > len(tweets):
            posted.add(idx)
            continue
        media = None
        if lead_unposted and n == 0:               # lead tweet carries the artwork
            media = fb_publish.get_page_image(page_id, notion_token)
            if not media and artwork_id:           # fall back to Drive (API path)
                media = drive_upload.download(artwork_id)
        try:
            url = social_feed.x_post(tweets[idx - 1], media=media)
        except Exception:  # noqa: BLE001 — one bad tweet must not stop the rest
            log.exception("tweet_post: X post failed idx=%s", idx)
            continue
        posted.add(idx)
        n += 1
        log.info("tweet_post: posted tweet %d %s", idx, url)
    try:
        store.set_feed_cell(daily_brief.LOG_TAB, row["_row"], tp_col,
                            ",".join(str(i) for i in sorted(posted)))
    except Exception:  # noqa: BLE001
        log.exception("tweet_post: mark-posted failed")
    log.info("tweet_post: posted %d tweet(s)", n)
    return n


def _monthly_quota_report(store) -> bool:
    """On the 1st-3rd (ICT), send last month's LINE usage by card type to the
    1:1 chat, once. Runs inside maintain BEFORE sent_log's 30-day purge."""
    import json as _json
    from datetime import timedelta as _td
    from .line_client import LINE_PUSH_SOURCE_ID
    from .line_flex import quota_report_bubble
    ict = now_ict()
    if ict.day > 3:
        return False
    month = (ict.replace(day=1) - _td(days=1)).strftime("%Y-%m")
    key = f"quota_report:{month}"
    if store.get("sent_log", (key, "quota_report")):
        return False
    target = _private_target()
    if not target:
        return False
    row = store.get("source_state", (LINE_PUSH_SOURCE_ID,)) or {}
    try:
        blob = _json.loads(row.get("items_last_hour") or "{}")
    except ValueError:
        blob = {}
    if blob.get("prev_api_month") == month:
        usage, limit = int(blob.get("prev_api_usage") or 0), int(blob.get("prev_api_limit") or 0)
    elif blob.get("api_month") == month:
        usage, limit = int(blob.get("api_usage") or 0), int(blob.get("api_limit") or 0)
    else:
        log.info("quota report: no LINE reading for %s — skipped", month)
        return False
    pushes = delivery_stats.monthly_pushes(store.all_rows("sent_log"), month)
    if not pushes or not usage:
        return False
    g, rows = delivery_stats.quota_breakdown(pushes, usage)
    resp = LineClient.from_env().push_flex(
        target, f"📊 โควต้า LINE {month}: ใช้ {usage:,}/{limit:,}",
        quota_report_bubble(month, usage, limit, g, rows))
    if _delivered(resp):
        store.upsert("sent_log", {"event_id": key, "route_type": "quota_report",
                                  "sent_ts": iso_utc(now_utc()), "line_status": resp["status"]})
        return True
    return False


async def run_maintain() -> int:
    """Purge stale rows so the Sheet doesn't grow unbounded.

    Retention defaults:
        event_state:     7 days   (keep last week for context)
        sent_log:        30 days  (keep idempotency window long enough that
                                   the same dispatch can't slip past twice)
        calibration_log: kept forever — Phase 3 will backfill xau_return_* here.
        source_state, health_log: kept (small + per-source, not row-per-event).
    """
    _, _, sched_cfg = _load_configs()
    retention = sched_cfg.get("retention", {}) or {}
    days_event_state = int(retention.get("event_state_days", 7))
    days_sent_log    = int(retention.get("sent_log_days", 30))
    days_calibration = int(retention.get("calibration_log_days", 180))
    days_health      = int(retention.get("health_log_days", 90))

    store = Store.from_env()
    store.connect()
    store.load_all()

    removed_es = store.purge_older_than("event_state", days_event_state, ts_col="last_seen_ts")

    # Archive BEFORE the purge. sent_log is an idempotency ledger on a 30-day
    # retention, so "how much did we send in June, and how much of it landed?"
    # used to simply expire — the single most useful thing the months of
    # accumulated delivery data could have told us. calibration_log survives 180
    # days but records the ROUTING DECISION, not the delivery: a card the quota
    # gate shed still reads `alert` there. Rolls up to ~365 rows/year.
    from datetime import timedelta as _td
    try:
        _monthly_quota_report(store)
    except Exception:
        log.exception("monthly quota report failed")
    n_arch = 0
    for row in delivery_stats.aggregate(
            store.all_rows("sent_log"),
            cutoff=now_utc() - _td(days=days_sent_log)):
        store.upsert("delivery_daily", row)
        n_arch += 1

    removed_sl = store.purge_older_than("sent_log",    days_sent_log,    ts_col="sent_ts")
    # Bound the two formerly-unbounded tabs. calibration_log keeps ~6 months
    # (precision report needs the history); health_log keeps 90 days.
    removed_cl = store.purge_older_than("calibration_log", days_calibration, ts_col="first_seen_ts")
    removed_hl = store.purge_older_than("health_log",      days_health,      ts_col="warning_ts")

    # Translation cache — TTL 1 day + hard cap 2000 most-recent rows.
    # TTL keeps stale RSS titles from bloating Claude lookup; cap keeps
    # the Sheet small enough that load_all stays fast.
    #
    # 1 day is deliberate, re-checked 2026-08-13. Only two paths ever re-read a
    # cached row, and neither can be older than a day:
    #   - `a3…` classifier keys (title+summary): re-read when the digest
    #     re-classifies a stored event, and the digest window is 4h.
    #   - `cl…` calendar-explain keys: hashed over `event_id + actual`, so a
    #     monthly CPI print produces a NEW key every release — they never recur.
    #     Their only re-read is a same-day retry after a failed LINE push.
    # So a longer TTL would buy zero extra hits and only cost load_all time. The
    # tab is ~123 rows against a 2000 cap, so the cap isn't binding either.
    # If this is ever revisited, argue it from the `classifier cache N/M hits`
    # line that run_once now logs — NOT from the `hits` column, which counts
    # writes (see news_alert._cache_write) and therefore reads 1 on every row.
    removed_tc = store.purge_older_than("translation_cache", 1, ts_col="updated_at")
    removed_tc_cap = _cap_translation_cache(store, max_rows=2000)

    # Close the calibration feedback loop: fill xau_return_* for events that
    # just matured (35min-5day old). Reuses the already-loaded store; the
    # flush below writes the backfilled rows along with the purges.
    bf_attempted, bf_filled = _backfill_xau_on_store(store, now_utc())

    src_cfg, _, _ = _load_configs()
    disabled = {str(x["id"]) for x in src_cfg.get("sources", []) if not x.get("enabled")}
    n_stale_warn = health.resolve_disabled_source_warnings(store, disabled)
    if n_stale_warn:
        log.info("maintain: closed %d open warning(s) on disabled sources", n_stale_warn)

    store.flush()

    log.info(
        "maintain done: event_state purged=%d, sent_log purged=%d, "
        "calibration_log purged=%d, health_log purged=%d, "
        "translation_cache TTL purged=%d + capped=%d, delivery_daily archived=%d, "
        "xau backfilled=%d/%d, api_calls=%d",
        removed_es, removed_sl, removed_cl, removed_hl,
        removed_tc, removed_tc_cap, n_arch, bf_filled, bf_attempted, store.api_calls,
    )
    return 0


# ---------- calibration feedback loop (xau_return backfill + precision) ----------

def _backfill_due(row: dict[str, Any], now: datetime) -> bool:
    """True if a calibration_log row should be attempted for xau_return backfill.

    Two-stage (2026-08-13): stage 1 fills 5/15/30m once the row is ≥35 min old
    (30-min bar closed); stage 2 fills the 60m return once ≥65 min old. A row
    filled by stage 1 on one run comes back due for stage 2 on a later run.
    Either way the row must still be inside the yfinance 5-min intraday window
    (~5 days) or the bars are gone permanently."""
    from .utils_time import parse_iso
    ts = parse_iso(row.get("first_seen_ts"))
    if ts is None:
        return False
    age_min = (now - ts).total_seconds() / 60.0
    if age_min > 5 * 24 * 60.0:
        return False
    if not str(row.get("xau_return_30m") or "").strip() and age_min >= 35.0:
        return True
    return not str(row.get("xau_return_60m") or "").strip() and age_min >= 65.0


# A graded calibration row waits this long for Dukascopy spot (published per
# closed hour) before it is measured on GC=F futures instead.
SPOT_FALLBACK_H = 3.0


def _backfill_xau_on_store(store: "Store", now: datetime,
                           max_rows: int | None = None) -> tuple[int, int]:
    """Fill xau_return_5m/15m/30m for due rows on an already-loaded store.

    ONE yfinance fetch per run, shared by every due row — `_backfill_due` only
    admits rows inside the 5-day intraday window, so a single 5-day 5-min series
    prices all of them. The old code fetched that same series once PER ROW,
    which forced an 80-row/run cap; with ~120 new rows/day and one maintain run
    a day the backlog could never drain, and rows aged past 5 days unpriced —
    permanently, since yfinance won't serve 5-min bars that old. Uncapped now
    (`max_rows` kept for tests). Returns (attempted, filled). Does NOT flush —
    the caller owns that.
    """
    from . import price_feed
    from .utils_time import parse_iso

    due: list[tuple[dict[str, Any], datetime]] = []
    for r in store.all_rows("calibration_log"):
        if max_rows is not None and len(due) >= max_rows:
            break
        if not _backfill_due(r, now):
            continue
        ts = parse_iso(r.get("first_seen_ts"))
        if ts is None:
            continue
        due.append((r, ts))
    if not due:
        return 0, 0

    # Graded calls (calendar / speech verdicts carry predicted_dir) are measured
    # on SPOT 1-minute bars — the price the desk trades, and the one the
    # research model learned on. GC=F-5m disagreed with spot on direction in
    # 14/71 releases (2026-09-27), too noisy to grade against. Spot history
    # for today only exists for CLOSED hours, so a graded row waits for spot
    # and only falls back to futures once it is SPOT_FALLBACK_H old.
    # Ungraded news rows (the bulk, ~120/day) stay on the one-fetch futures
    # series: they are descriptive and per-row Dukascopy files would be slow.
    series = None
    series_fetched = False
    spot_used = 0

    attempted = 0
    filled = 0
    for r, ts in due:
        attempted += 1
        base, rets = None, {}
        graded = bool(str(r.get("predicted_dir") or "").strip())
        if graded:
            try:
                base, rets = price_feed.xau_spot_base_and_returns(ts, (5, 15, 30, 60), now=now)
            except Exception:
                log.exception("backfill: spot series failed for %s", r.get("event_id"))
            if base is not None:
                spot_used += 1
            elif (now - ts).total_seconds() < SPOT_FALLBACK_H * 3600:
                continue                       # wait for spot; retry next run
        if base is None:
            if not series_fetched:
                series = price_feed.fetch_intraday_series("GC=F", period="5d")
                series_fetched = True
            if not series:
                # yfinance down / rate-limited. Rows stay due and retry next run.
                continue
            base, rets = price_feed.base_and_returns_from_series(series, ts, (5, 15, 30, 60), now=now)
        # COPY before mutating. `r` is the live dict inside store.data (all_rows
        # hands out references), and upsert's no-op guard compares the incoming
        # row against that same object — mutating in place makes them identical,
        # so the row is never dirtied and flush() skips the whole tab. That is
        # the silent 2026-07-15→08-13 outage: logs said "backfilled=80/80" while
        # the sheet stayed empty for a month. Write to a copy so the guard sees
        # a real difference.
        upd = dict(r)
        wrote = False
        for m, col in ((5, "xau_return_5m"), (15, "xau_return_15m"),
                       (30, "xau_return_30m"), (60, "xau_return_60m")):
            # Fill-only-empty: a value measured on an earlier pass is never
            # recomputed — yfinance revises bars slightly between fetches and
            # rewriting near-identical numbers would churn the whole tab every
            # stage-2 (60m) visit. Empty + unavailable (off-hours gap / offset
            # still in the future) stays empty and retries while <=5d old.
            if str(upd.get(col) or "").strip():
                continue
            if rets.get(m) is not None:
                upd[col] = round(rets[m], 4)
                wrote = True
        # Base price (XAU at release) → lets the scorecard convert %→$ exactly.
        # Only stamp it when not already set, so a re-backfill doesn't churn it.
        if base is not None and not str(upd.get("xau_base_price") or "").strip():
            upd["xau_base_price"] = round(base, 2)
            wrote = True
        if not wrote:
            continue   # nothing new measurable this pass — leave undirtied
        store.upsert("calibration_log", upd)
        filled += 1
    if spot_used:
        log.info("backfill: %d graded row(s) priced on spot", spot_used)
    return attempted, filled


async def run_backfill_xau() -> int:
    """On-demand xau_return backfill (also runs daily inside maintain)."""
    store = Store.from_env()
    store.connect()
    store.load_all()
    attempted, filled = _backfill_xau_on_store(store, now_utc())
    if filled:
        store.flush()
    log.info("backfill_xau: attempted=%d filled=%d", attempted, filled)
    return 0


_OFFICIAL_SOURCE_IDS = {"fed", "bls", "ecb", "treasury"}


def _has_official_source(row: dict[str, Any]) -> bool:
    srcs = str(row.get("source_list") or "")
    return any(sid in srcs.split(",") for sid in _OFFICIAL_SOURCE_IDS)


def _source_count_bucket(row: dict[str, Any]) -> str | None:
    try:
        n = int(float(row.get("source_count") or 0))
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return "1" if n == 1 else ("2" if n == 2 else "3+")


def _precision_breakdown(rows: list[dict[str, Any]], key_fn, move_threshold_pct: float = 0.15,
                         key_label: str = "key") -> list[dict[str, Any]]:
    """Pure: group backfilled calibration rows by key_fn(row) and compute sample
    size, hit-rate (|15m move| >= threshold), avg |move|, avg signed move. Rows
    without a numeric xau_return_15m, or whose key_fn returns None, are ignored.

    This is measure-first instrumentation: it reveals whether a signal
    (direction / source-count / official-source) predicts the XAU move BEFORE any
    of them is wired into scoring — so coefficients come from data, not a guess
    (the same discipline that deferred freshness-decay tuning)."""
    def _f(v: Any) -> float | None:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    groups: dict[Any, list[float]] = {}
    for r in rows:
        r15 = _f(r.get("xau_return_15m"))
        if r15 is None:
            continue
        key = key_fn(r)
        if key is None:
            continue
        groups.setdefault(key, []).append(r15)
    table: list[dict[str, Any]] = []
    for key, vals in groups.items():
        n = len(vals)
        hits = sum(1 for v in vals if abs(v) >= move_threshold_pct)
        table.append({
            key_label: key, "n": n,
            "hit_pct": hits / n * 100.0,
            "avg_abs": sum(abs(v) for v in vals) / n,
            "avg_signed": sum(vals) / n,
        })
    table.sort(key=lambda d: -d["n"])
    return table


def _precision_table(rows: list[dict[str, Any]], move_threshold_pct: float = 0.15) -> list[dict[str, Any]]:
    """Group by (topic, route) — the original precision view. Backed by the
    generic _precision_breakdown; keeps the "topic"/"route" keys for callers."""
    table = _precision_breakdown(
        rows,
        lambda r: (r.get("topic_bucket") or "?", r.get("routed_as") or "?"),
        move_threshold_pct, key_label="_tr")
    for d in table:
        d["topic"], d["route"] = d.pop("_tr")
    table.sort(key=lambda d: (-d["n"], d["topic"]))
    return table


async def run_precision_report(min_samples: int = 5, move_threshold_pct: float = 0.15) -> int:
    """Log alert precision per (topic, route): did gold actually move after the
    alert? Reads backfilled calibration_log. Log-only — read via GHA logs."""
    store = Store.from_env()
    store.connect()
    store.load_all()
    table = _precision_table(store.all_rows("calibration_log"), move_threshold_pct)
    if not table:
        log.info("precision_report: no backfilled xau returns yet — run --mode backfill_xau first")
        return 0
    total_n = sum(d["n"] for d in table)
    log.info("=== PRECISION REPORT — %d events w/ returns | hit = |move|>=%.2f%% within 15m ===",
             total_n, move_threshold_pct)
    log.info("%-14s %-9s %5s %7s %9s %11s", "topic", "route", "n", "hit%", "avg|mv|", "avg_signed")
    for d in table:
        flag = "" if d["n"] >= min_samples else "  (low-n)"
        log.info("%-14s %-9s %5d %5.0f%% %+9.3f %+10.3f%s",
                 d["topic"], d["route"], d["n"], d["hit_pct"], d["avg_abs"], d["avg_signed"], flag)

    # Measure-first breakdowns for the signals NOT yet in scoring. These reveal
    # whether each predicts the XAU move, so a future scoring change is
    # data-driven, not a guess (per the deferred-freshness-decay discipline):
    #   direction_label → does the tone predict the SIGN of the move? (avg_signed)
    #   source_count    → does confirmation predict a BIGGER move? (avg|mv|, hit%)
    #   official source → does a tier-0 source predict a different move profile?
    rows = store.all_rows("calibration_log")
    breakdowns: dict[str, list[dict[str, Any]]] = {}
    for label, key_fn in (
        ("direction", lambda r: r.get("direction_label") or None),
        ("source_count", _source_count_bucket),
        # Exclude calendar rows (no source_list) so this stays a NEWS-source
        # signal, not diluted by economic-release rows.
        ("source_class", lambda r: (None if not str(r.get("source_list") or "").strip()
                                    else ("official" if _has_official_source(r) else "other"))),
    ):
        bd = _precision_breakdown(rows, key_fn, move_threshold_pct, key_label="k")
        breakdowns[label] = bd
        if not bd:
            continue
        log.info("--- by %s ---", label)
        log.info("%-14s %5s %7s %9s %11s", label, "n", "hit%", "avg|mv|", "avg_signed")
        for d in bd:
            flag = "" if d["n"] >= min_samples else "  (low-n)"
            log.info("%-14s %5d %5.0f%% %+9.3f %+10.3f%s",
                     str(d["k"]), d["n"], d["hit_pct"], d["avg_abs"], d["avg_signed"], flag)

    # Push a concise summary to the ops Telegram DM. The precision report is
    # private model-introspection (like the scorecard), and the ops channel is
    # LINE-independent so it lands even while LINE's quota is exhausted. This
    # closes the measure-first loop: wire a monthly cron-job.org trigger for
    # `--mode precision_report` and the findings arrive without reading GHA logs.
    # Best-effort + no-op when OPS_TG_* is unset.
    if ops_alert.is_configured():
        ops_alert.send_ops_alert(_precision_report_text(table, breakdowns, total_n,
                                                        move_threshold_pct, min_samples))
    return 0


def _precision_report_text(table: list[dict[str, Any]], breakdowns: dict[str, list[dict[str, Any]]],
                           total_n: int, move_threshold_pct: float, min_samples: int) -> str:
    """Concise Thai-labelled precision summary for the ops DM. Shows the
    top (topic, route) rows by average |move| — 'what actually moves gold' —
    plus the direction / source-count / source-class signal one-liners."""
    lines = [f"📊 Precision report — {total_n} events (hit=|move|≥{move_threshold_pct:.2f}% ใน 15m)"]
    top = sorted((d for d in table if d["n"] >= min_samples),
                 key=lambda d: -d["avg_abs"])[:6]
    if top:
        lines.append("แรงสุด (avg|move|):")
        for d in top:
            lines.append(f"  {d['topic']}/{d['route']} n={d['n']} "
                         f"hit {d['hit_pct']:.0f}% |mv| {d['avg_abs']:.2f}% "
                         f"signed {d['avg_signed']:+.2f}%")
    for label in ("direction", "source_count", "source_class"):
        bd = [d for d in breakdowns.get(label, []) if d["n"] >= min_samples]
        if not bd:
            continue
        parts = [f"{d['k']}(n{d['n']},{d['avg_signed']:+.2f}%)" for d in bd]
        lines.append(f"{label}: " + " · ".join(parts))
    if len(lines) == 1:
        lines.append("(ยังไม่พอ sample — รอ backfill สะสม)")
    return "\n".join(lines)


def _private_target() -> str:
    """The 1:1 LINE target — the first U-prefixed id in LINE_NEWS_TARGET.
    The scorecard is a private model-introspection card; it must NOT go to the
    C... group. Returns "" when no user id is configured."""
    raw = os.environ.get("LINE_NEWS_TARGET", "")
    for part in raw.split(","):
        p = part.strip()
        if p.startswith("U"):
            return p
    return ""


def _group_targets() -> str:
    """News-broadcast targets — the group/room (C.../R...) ids in
    LINE_NEWS_TARGET, excluding the 1:1 (U...) chat.

    Since 2026-07-18 news cards (breaking/alert/digest, calendar, weekly
    preview) go to the group ONLY; the 1:1 chat carries private/ops cards
    (eod_recap, scorecard, health). LINE bills the free-tier quota per
    recipient, so dropping the duplicate 1:1 copy halves the news burn —
    the quota exhausted mid-month of 2026-07 with both recipients on.

    Falls back to the full LINE_NEWS_TARGET when it contains no group id,
    so a group-less config degrades to the old behaviour instead of going
    silent."""
    raw = os.environ.get("LINE_NEWS_TARGET", "")
    groups = [p.strip() for p in raw.split(",")
              if p.strip() and not p.strip().startswith("U")]
    return ",".join(groups) if groups else raw


async def run_scorecard() -> int:
    """EOD directional-accuracy scorecard (Phase 1 — calendar verdicts).

    Grades each calendar release's published verdict against the actual 15m XAU
    move, writes the daily aggregate to scorecard_daily, and pushes a summary to
    the 1:1 chat ONLY (never the group). Idempotent per ICT day via sent_log."""
    # Same as eod_recap: guard on the GRADED day. The 16:45 UTC schedule is
    # throttled to ~19:30-20:40 UTC, i.e. Saturday ICT on Fridays — so every
    # Friday (incl. NFP days) was skipped by a wall-clock weekend guard.
    if _report_date_ict(now_ict()).weekday() >= 5:
        log.info("scorecard day is a weekend (ICT) — skipping scorecard")
        return 0
    store = Store.from_env()
    store.connect()
    store.load_all()

    from datetime import datetime, time as _t, timedelta, timezone as _tz
    from .utils_time import ICT, parse_iso

    ict = now_ict()
    # Same drop-tolerant heuristic as eod_recap: fired in the afternoon/evening
    # → score TODAY; fired after midnight (cron dropped) → score yesterday.
    for_date = _report_date_ict(ict)
    start_ict = datetime.combine(for_date, _t.min, tzinfo=ICT)
    win_start = start_ict.astimezone(_tz.utc)
    win_end = (start_ict + timedelta(days=1)).astimezone(_tz.utc)

    date_key = for_date.strftime("%Y-%m-%d")
    sent_key = f"scorecard:{date_key}"
    if store.get("sent_log", (sent_key, "scorecard")):
        log.info("scorecard already sent for %s — skipping", date_key)
        store.flush()
        return 0

    # Make sure today's calendar rows have their 15m returns + base price before
    # we grade. Backfill is idempotent and capped; this fills any due rows.
    try:
        _backfill_xau_on_store(store, now_utc())
    except Exception:
        log.exception("scorecard pre-grade backfill failed — grading with what's filled")

    # Today's gradeable rows: a directional verdict + release inside the window.
    todays: list[dict] = []
    for r in store.all_rows("calibration_log"):
        if not (r.get("predicted_dir") or "").strip():
            continue
        ts = parse_iso(r.get("first_seen_ts"))
        if ts is None or ts < win_start or ts >= win_end:
            continue
        todays.append(r)

    # Grading window + flat band are config-driven (schedule.yaml::scorecard) so
    # they can be tuned from the gradeability diagnostic below — no code change.
    sc_cfg = (_load_configs()[2].get("scorecard") or {})
    flat_pct = float(sc_cfg.get("flat_pct", scorecard.DEFAULT_FLAT_PCT))
    sc_window = str(sc_cfg.get("window", "15m"))
    # Diagnostic: the flat-band EXCLUSION RATE at each window, so a future
    # band/window change is data-backed. (2026-08-13 concern: band excluded most
    # samples — this measures whether that's still true post the #78 backfill fix.)
    grad = scorecard.gradeability(todays, flat_pct=flat_pct)
    log.info("scorecard gradeability (flat=%.2f%%, using %s): %s", flat_pct, sc_window,
             {w: f"{d['graded']}g/{d['flat']}f/{d['pending']}p" for w, d in grad.items()})

    # One grade per release minute (see scorecard.collapse_minutes).
    # The 🎯 gated call is graded on its own horizon (gate = 5m); hand-rule pills
    # stay on sc_window — see scorecard.collapse_minutes.
    from .release_stats import minute_gated_xau_call
    todays = scorecard.collapse_minutes(
        todays, gated_call=lambda g: minute_gated_xau_call(
            [(x.get("country"), x.get("title"), x.get("actual"), x.get("forecast")) for x in g]))
    card = scorecard.build_scorecard(todays, flat_pct=flat_pct, window=sc_window)

    # Persist the daily aggregate (source of truth for the rolling trend).
    store.upsert("scorecard_daily", {
        "date_ict": date_key,
        "n_correct": card["n_correct"], "n_wrong": card["n_wrong"],
        "n_flat": card["n_flat"], "n_pending": card["n_pending"],
        "n_graded": card["n_graded"],
        "accuracy_pct": round(card["accuracy_pct"], 1),
        "sum_up_usd": card["sum_up_usd"], "sum_down_usd": card["sum_down_usd"],
        "n_gated_correct": card["n_gated_correct"], "n_gated_graded": card["n_gated_graded"],
    })
    sc_rows = store.all_rows("scorecard_daily")
    rolling = scorecard.rolling_accuracy_detail(sc_rows, days=7, as_of=for_date)

    target = _private_target()
    if not target:
        log.warning("no 1:1 (U...) target in LINE_NEWS_TARGET — scorecard logged to Sheet only")
        store.flush()
        log.info("scorecard %s (sheet-only): %s", date_key,
                 {k: card[k] for k in ("n_correct", "n_wrong", "n_flat", "n_pending")})
        return 0

    short_date = f"{for_date.day}/{for_date.month}/{for_date.year % 100}"
    bubble = scorecard_bubble(card, short_date, rolling=rolling)
    alt = f"🎯 ความแม่นยำ {short_date}: ถูก {card['n_correct']}/{card['n_graded']}"
    line = LineClient.from_env()
    ok, reason = quota_allows(store, PRIORITY_CORE)
    if not ok:
        # The rolling-accuracy Telegram card below still goes out (independent
        # channel), so the scorecard isn't lost — only its LINE copy is shed.
        log.info("quota gate — skipping scorecard LINE push: %s", reason)
    else:
        resp = line.push_flex(target, alt, bubble)
        record_line_outcome(store, resp)   # count against the LINE monthly quota
        if resp.get("status") == 200:
            store.upsert("sent_log", {
                "event_id": sent_key, "route_type": "scorecard",
                "sent_ts": iso_utc(now_utc()), "line_status": 200,
            })
        else:
            log.warning("scorecard push failed status=%s body=%s",
                        resp.get("status"), str(resp.get("body"))[:200])
    # Surface the rolling accuracy publicly: push to the free news bot, which shows it
    # on the weekly track-record card (T0-1 — the strongest free->paid credibility line).
    # Best-effort + env-gated; never affects the scorecard run.
    # Gated: only a sample big enough to mean something AND a rate worth
    # advertising goes public (scorecard.public_accuracy_ok).
    tg_news = telegram_news.TelegramNewsClient.from_env(store=store)
    if tg_news:
        # Public = the 🎯 gated calls only (graded at their own horizon), the
        # call the card advertises with a backtest %. Rule pills stay private.
        detail = scorecard.rolling_accuracy_detail(
            sc_rows, days=int(sc_cfg.get("public_window_days", 180)), as_of=for_date,
            gated_only=bool(sc_cfg.get("public_gated_only", True)))
        publish, why = scorecard.public_accuracy_ok(
            detail,
            min_calls=int(sc_cfg.get("public_min_calls", scorecard.DEFAULT_PUBLIC_MIN_CALLS)),
            min_accuracy=float(sc_cfg.get("public_min_accuracy",
                                          scorecard.DEFAULT_PUBLIC_MIN_ACCURACY)))
        if not publish:
            log.info("scorecard public accuracy withheld: %s", why)
        else:
            try:
                tg_news.post_accuracy(detail)
            except Exception as e:  # noqa: BLE001
                log.warning("scorecard news-bot push failed: %s", e)

    store.flush()
    log.info("scorecard %s done: %s graded | last 7 calendar days=%s", date_key,
             card.get("n_graded"),
             f"{rolling['correct']}/{rolling['total']}" if rolling else "no calls")
    return 0


def _weekly_self_review_due(store: "Store") -> str | None:
    """The ISO-week key when the weekly self-review should fire NOW, else None.

    Fires from Saturday 10:00 ICT and catches up through Sunday (same ISO week
    — ISO weeks start Monday), gated by the sent_log idempotency key. This is
    what lets the ordinary news cron deliver the card on time WITHOUT a
    dedicated cron-job.org entry: the dispatcher already drives run_once every
    5 min, so the first Saturday run after 10:00 sends it. The content_review
    workflow (Sat 03:30 UTC native cron + workflow_dispatch) stays as backup."""
    ict = now_ict()
    if ict.weekday() not in (5, 6):            # Sat / Sun only
        return None
    if ict.weekday() == 5 and ict.hour < 10:
        return None
    iso = ict.isocalendar()
    week_key = f"{iso[0]}-W{iso[1]:02d}"
    if store.get("sent_log", (f"content_review:{week_key}", "content_review")):
        return None
    return week_key


def _content_review_send(store: "Store", week_key: str) -> None:
    """Build + push the weekly self-review card on an already-loaded store.
    Assumes the caller checked idempotency. Does NOT flush — caller owns it."""
    from . import content_review
    from .line_flex import content_review_bubble

    sent_key = f"content_review:{week_key}"
    _, feed_rows = store.read_feed(content_log.CONTENT_TAB)
    summary = content_review.analyze(
        feed_rows, store.all_rows("sent_log"), store.all_rows("calibration_log"),
        now=now_utc())
    log.info("content_review %s: cards=%d reviewed=%d issues=%s suggestions=%d",
             week_key, summary["n_cards"], summary["n_reviewed"],
             summary["issues_by_type"], len(summary["suggestions"]))

    target = _private_target()
    if not target:
        log.warning("no 1:1 (U...) target in LINE_NEWS_TARGET — self-review logged only")
        return

    from datetime import timedelta as _td
    ict = now_ict()
    start = (ict - _td(days=6)).strftime("%d/%m")
    week_label = f"{start}-{ict.strftime('%d/%m')}"
    bubble = content_review_bubble(summary, week_label)
    alt = (f"🪞 รีวิวตัวเองประจำสัปดาห์ {week_label}: "
           f"{len(summary['suggestions'])} ข้อเสนอ")
    line = LineClient.from_env()
    ok, reason = quota_allows(store, PRIORITY_CORE)
    if not ok:
        # Private card; nothing to mirror elsewhere. Leaving the slot unmarked
        # lets a later run retry if quota recovers — better than losing it.
        log.info("quota gate — skipping content_review LINE push: %s", reason)
        return
    resp = line.push_flex(target, alt, bubble)
    record_line_outcome(store, resp)
    if resp.get("status") == 200:
        store.upsert("sent_log", {
            "event_id": sent_key, "route_type": "content_review",
            "sent_ts": iso_utc(now_utc()), "line_status": 200,
        })
    else:
        log.warning("content_review push failed status=%s body=%s",
                    resp.get("status"), str(resp.get("body"))[:200])


async def run_content_review() -> int:
    """Weekly self-review → 1:1 chat ONLY (never the group). BACKUP path —
    the primary on-time path is the Saturday piggyback inside run_once (see
    _weekly_self_review_due); this mode covers manual dispatch + the native
    Sat cron. Idempotent per ISO week either way."""
    store = Store.from_env()
    store.connect()
    store.load_all()

    iso = now_ict().isocalendar()
    week_key = f"{iso[0]}-W{iso[1]:02d}"
    if store.get("sent_log", (f"content_review:{week_key}", "content_review")):
        log.info("content_review already sent for %s — skipping", week_key)
        store.flush()
        return 0
    _content_review_send(store, week_key)
    store.flush()
    return 0


def _cap_translation_cache(store: Store, max_rows: int) -> int:
    """Drop oldest rows from translation_cache when over max_rows. Sorts
    by updated_at DESC — most recent kept, oldest evicted (LRU)."""
    rows = store.all_rows("translation_cache")
    if len(rows) <= max_rows:
        return 0
    rows.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    keepers = rows[:max_rows]
    keeper_keys = {r["cache_key"] for r in keepers}
    removed = 0
    for row in list(store.data.get("translation_cache", {}).values()):
        if row["cache_key"] not in keeper_keys:
            rk = row["cache_key"]
            store.data["translation_cache"].pop(rk, None)
            removed += 1
    if removed:
        store.dirty.setdefault("translation_cache", set()).add("__cap__")
    return removed


def _ff_next_week_via_apify(store) -> list:
    """Last resort for the Week Ahead data: FF's Cloudflare 403s GitHub runner
    IPs on every impersonation some weekends (2026-12-05) while a home IP gets
    200. Fetch the next-week page through the apify_recover unblocker actor
    (same one FXStreet uses, ~$0.0015/call). [] when Apify is unset, the
    budget is exhausted, or the page didn't parse."""
    token = os.environ.get("APIFY_TOKEN", "")
    src_cfg, _, _ = _load_configs()
    rc = src_cfg.get("apify_recover") or {}
    if not token or not rc.get("actor_id"):
        return []
    from . import apify_budget, apify_source, ff_scraper
    if apify_budget.read_cached(store)[0] == apify_budget.EXHAUSTED:
        log.warning("FF via Apify skipped — Apify budget exhausted")
        return []
    try:
        body = apify_source.fetch_url_via_proxy(
            token, str(rc["actor_id"]), ff_scraper.CALENDAR_URL,
            input_key=str(rc.get("input_key", "url")),
            url_as_object=bool(rc.get("url_as_object", False)),
            url_as_list=bool(rc.get("url_as_list", False)),
            body_field=rc.get("body_field") or None,
            payload_extra=rc.get("payload_extra") or None)
        if not body:
            return []
        events = cal.parse_ff_payload(ff_scraper.parse_ff_html(body.decode("utf-8", "replace")))
        next_week = cal.filter_next_week_ict(events)
        log.info("FF via Apify: %d events, %d in next week", len(events), len(next_week))
        return next_week
    except Exception:
        log.exception("FF via Apify failed")
        return []


async def run_weekly_preview() -> int:
    """Saturday-morning preview of next week's economic releases.

    One Flex bubble per ISO week, sectioned by day, with per-event
    forecast-vs-previous Effect emoji. Idempotent per ISO week via sent_log.
    """
    _, _, sched_cfg = _load_configs()
    cal_cfg = sched_cfg.get("calendar", {})

    store = Store.from_env()
    store.connect()
    store.load_all()

    # Idempotency: key on the TARGET Monday so Sat/Sun/Mon retries all
    # collapse to a single send once FF JSON has the next-week data.
    target_mon = cal.next_workweek_monday_ict().strftime("%Y-%m-%d")
    sent_key = f"weekly:{target_mon}"
    from . import newsletter
    line_done = bool(store.get("sent_log", (sent_key, "weekly_preview")))
    # The Gold Week Ahead email rides the same run; a slot that already sent
    # LINE still retries an email that failed (Resend down) — and vice versa.
    if line_done and (not newsletter.enabled() or newsletter.already_sent(store, target_mon)):
        log.info("weekly_preview already sent for week-of %s — skipping", target_mon)
        store.flush()
        return 0

    try:
        events = cal.fetch_calendar(cal_cfg.get("source_url", cal.FF_URL))
    except Exception as e:
        log.exception("fetch_calendar failed: %s", e)
        store.flush()
        return 1

    next_week = cal.filter_next_week_ict(events)

    # FF JSON only ships ISO-week-current; Sat-morning runs find nothing.
    # Fall back to HTML scrape (curl_cffi bypasses Cloudflare) so the
    # Saturday preview actually works.
    if not next_week:
        log.info("FF JSON has no next-week data — trying HTML scrape fallback")
        try:
            from . import ff_scraper
            scraped_raw = ff_scraper.scrape_ff_html()
            if scraped_raw:
                scraped_events = cal.parse_ff_payload(scraped_raw)
                next_week = cal.filter_next_week_ict(scraped_events)
                log.info("HTML scrape yielded %d events, %d in next week",
                         len(scraped_events), len(next_week))
        except Exception as e:
            log.warning("FF HTML scrape failed: %s", e)
    if not next_week:
        next_week = _ff_next_week_via_apify(store)

    countries = tuple(cal_cfg.get("daily_currencies", cal.DEFAULT_DAILY_COUNTRIES))
    impacts   = tuple(cal_cfg.get("daily_impacts",    cal.DEFAULT_DAILY_IMPACTS))
    filtered = cal.filter_by_impact(cal.filter_by_country(next_week, countries), impacts)
    log.info("weekly_preview: %d total, %d in next week, %d after filter",
             len(events), len(next_week), len(filtered))

    if not filtered:
        store.flush()
        return 0

    effects = {ev.event_id: cal.forecast_vs_previous_effect(ev) for ev in filtered}
    from datetime import timedelta
    start = min(e.dt_ict for e in filtered)
    end = max(e.dt_ict for e in filtered)
    # Short DD/M/YY range — gets folded into the title by the
    # weekly_preview_bubble header (e.g. "Week Ahead (25/5/26 – 29/5/26)").
    def _short(dt):
        return f"{dt.day}/{dt.month}/{dt.year % 100}"
    week_label = f"{_short(start)} – {_short(end)}"

    newsletter.send_week_ahead(store, filtered, target_mon,
                               f"{_short(start)}-{_short(end)}")
    if line_done:
        store.flush()
        return 0

    bubble = weekly_preview_bubble(filtered, effects, week_label)
    if bubble is None:
        store.flush()
        return 0
    target = _group_targets()
    if not target:
        log.warning("LINE_NEWS_TARGET not set — skipping push")
        store.flush()
        return 0
    line = LineClient.from_env()
    # bypass_quiet: the Monday "last chance" fallback slot fires at 04:00 ICT
    # (Sun 21:00 UTC) — inside the quiet window. That slot exists precisely for
    # when Saturday's run found no data; quiet-suppressing it here means the
    # fallback is dead exactly when it's needed (and it never retries).
    resp = _push_or_skip(line, target, f"📅 Week Ahead — {len(filtered)} events",
                          bubble, sched_cfg, label="weekly_preview",
                          bypass_quiet=True, store=store, priority=PRIORITY_BRIEFING)
    if _delivered(resp):
        store.upsert("sent_log", {
            "event_id": sent_key, "route_type": "weekly_preview",
            "sent_ts": iso_utc(now_utc()), "line_status": resp["status"],
        })

    # Also deliver the week-ahead to the free CHUM News Bot (T0-5). Best-effort +
    # env-gated; never affects the LINE push. The bot owns its own dedup (event_id).
    tg_news = telegram_news.TelegramNewsClient.from_env(store=store)
    if tg_news:
        try:
            tg_news.post_weekly(telegram_news.build_weekly_payload(sent_key, week_label, filtered))
        except Exception as e:  # noqa: BLE001
            log.warning("weekly_preview news-bot push failed: %s", e)

    store.flush()
    return 0


async def run_calendar_daily() -> int:
    """Push today's economic calendar to LINE_NEWS_TARGET.

    Two pushes per ICT day, idempotent per slot:
      `early` at 00:05 ICT — start-of-day briefing. Catches events that
                              fire between 00:00 and the 04:40 push that
                              would otherwise have only ~minutes warning
                              from calendar_check.
      `main`  at 04:40 ICT — pre-session briefing (the existing one).
                              Sits inside the 04:00-05:00 quiet window
                              but bypasses it.
    Slot is detected from the ICT hour so the same code handles both."""
    if is_weekend_ict():
        log.info("weekend (ICT) — skipping calendar_daily")
        return 0
    _, _, sched_cfg = _load_configs()
    cal_cfg = sched_cfg.get("calendar", {})

    store = Store.from_env()
    store.connect()
    store.load_all()

    hour_ict = now_ict().hour
    slot = "early" if hour_ict < 4 else "main"
    today_key = now_ict().strftime("%Y-%m-%d")
    sent_key = f"cal_daily:{today_key}:{slot}"
    if store.get("sent_log", (sent_key, "calendar_daily")):
        log.info("calendar_daily (%s) already sent for %s — skipping", slot, today_key)
        store.flush()
        return 0

    try:
        events = cal.fetch_calendar(cal_cfg.get("source_url", cal.FF_URL))
    except Exception as e:
        log.exception("fetch_calendar failed: %s", e)
        store.flush()
        return 1

    today = cal.filter_today_ict(events)
    countries = tuple(cal_cfg.get("daily_currencies", cal.DEFAULT_DAILY_COUNTRIES))
    impacts   = tuple(cal_cfg.get("daily_impacts",    cal.DEFAULT_DAILY_IMPACTS))
    filtered = cal.filter_by_impact(cal.filter_by_country(today, countries), impacts)
    log.info("calendar_daily: %d total, %d today, %d after filter", len(events), len(today), len(filtered))

    target = _group_targets()
    if not target:
        log.warning("LINE_NEWS_TARGET not set — skipping push")
        store.flush()
        return 0

    date_label = now_ict().strftime("%a %d %b %Y")
    # Market pulse — yfinance call wrapped in retry (price_feed handles
    # 3-attempt backoff). Any failure renders as a missing cell.
    def _to_tuple(snap):
        return (snap.last, snap.pct_change_day) if snap else None
    xau_tuple = _to_tuple(price_feed.get_xau_snapshot())
    dxy_tuple = _to_tuple(price_feed.get_dxy_snapshot())
    hui_tuple = _to_tuple(price_feed.get_hui_snapshot())
    gld_tuple = _to_tuple(price_feed.get_gld_snapshot())
    thb_tuple = _to_tuple(price_feed.get_thb_snapshot())
    snaps = dict(xau_snapshot=xau_tuple, dxy_snapshot=dxy_tuple, hui_snapshot=hui_tuple,
                 gld_snapshot=gld_tuple, thb_snapshot=thb_tuple)
    if filtered:
        bubble = calendar_day_bubble(filtered, date_label, **snaps)
        alt = f"📅 Calendar — {len(filtered)} events today"
    else:
        # No High/Medium release today: still send the morning card (prices +
        # "nothing scheduled" + bank holidays) so the group sees it every
        # weekday (2026-11-04, White's call).
        holidays = [e for e in cal.filter_by_country(today, countries) if e.impact == "Holiday"]
        bubble = calendar_quiet_day_bubble(date_label, holidays, **snaps)
        alt = "📅 Calendar — วันนี้ไม่มีตัวเลขสำคัญ"
    line = LineClient.from_env()
    # Daily briefing is the ONE push that's allowed through the
    # 04:00-05:00 ICT quiet window (it's the wake-up email of the day).
    resp = _push_or_skip(line, target, alt,
                          bubble, sched_cfg, label="calendar_daily",
                          bypass_quiet=True, store=store, priority=PRIORITY_BRIEFING)
    if _delivered(resp):
        store.upsert("sent_log", {
            "event_id": sent_key, "route_type": "calendar_daily",
            "sent_ts": iso_utc(now_utc()), "line_status": resp["status"],
        })
        # Persist the ledger NOW, not at the end of the job: this also runs as
        # calendar_check's catch-up, and a job killed between the push and a
        # later flush would re-send the day's card on the next run.
        try:
            store.flush()
        except Exception:
            log.exception("calendar_daily: immediate sent_log flush failed (retried at end)")
    # Off-GAS CHUM News Bot (Telegram) — the daily brief is the bot's backbone.
    # Env-gated + best-effort; worker dedups on event_id=sent_key. Never blocks LINE.
    tg_news = telegram_news.TelegramNewsClient.from_env(store=store)
    if tg_news and filtered:   # the worker's calendar card expects events
        try:
            tg_news.post_calendar(telegram_news.build_calendar_payload(sent_key, date_label, filtered))
        except Exception:
            log.exception("telegram calendar push failed for %s", sent_key)
    store.flush()
    return 0


_CAROUSEL_MAX = 12   # LINE Flex carousel hard limit
# LINE also caps a carousel at 50 KB; a rich Released bubble is ~4.6 KB
# compact / ~6 KB as sent (Thai escaped), so 12 of them can exceed it — and
# one rejected push would drop every card in the group. Budget by size.
_CAROUSEL_BYTES = 40_000


def _carousel_chunks(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    size = 0
    for it in items:
        b = len(json.dumps(it["bubble"], ensure_ascii=True, separators=(",", ":")))
        if cur and (len(cur) >= _CAROUSEL_MAX or size + b > _CAROUSEL_BYTES):
            chunks.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += b
    if cur:
        chunks.append(cur)
    return chunks


# Released-card dedup by NAME, not just event_id (2026-11-03). event_id hashes
# the release time, and FF re-times some decisions after the fact: BOJ Policy
# Rate / Outlook Report were listed at 02:30 UTC on 2026-10-30, carded at
# 02:32 + 02:43, then moved to 03:02 — a new event_id — and carded AGAIN at
# 03:52. One marker row per (currency, title, ICT date) stops the second card.
# Filed under route "content" — the existing dedup-marker route, already left
# out of delivery_daily and the monthly push count.
POST_NAME_ROUTE = "content"


def _post_name_key(ev) -> str:
    return f"postname:{ev.country}|{ev.title}|{ev.dt_ict.date().isoformat()}"


def _push_calendar_groups(line, target, pending, sched_cfg, store, *,
                          route_type: str, priority: int) -> int:
    """Push collected calendar cards grouped by release time — one bubble when
    alone, one carousel when several events print at the same minute. On
    delivery every card in the group gets its sent_log row (and its
    calibration row, if it made a directional call). Returns cards delivered."""
    groups: dict[Any, list[dict[str, Any]]] = {}
    for item in pending:
        groups.setdefault(item["ev"].dt_utc, []).append(item)
    delivered = 0
    for _, items in sorted(groups.items(), key=lambda kv: kv[0]):
        # Learned composite call for everything that printed this minute
        # (src/release_stats.py) — only when its confidence gate passes.
        prints = [i["print"] for i in items if i.get("print")]
        if prints:
            try:
                from .release_stats import minute_call_line_th
                note = minute_call_line_th(prints)
            except Exception:   # best-effort decoration — never blocks the card
                log.exception("release_stats minute call failed")
                note = None
            if note:
                for i in items:
                    append_note(i["bubble"], note)
        for chunk in _carousel_chunks(items):
            if len(chunk) == 1:
                contents, alt = chunk[0]["bubble"], chunk[0]["alt"]
            else:
                contents = {"type": "carousel", "contents": [c["bubble"] for c in chunk]}
                alt = f"{chunk[0]['alt']} +{len(chunk) - 1}"
            resp = _push_or_skip(line, target, alt, contents, sched_cfg, label="calendar",
                                 store=store, priority=priority)
            if not _delivered(resp):
                continue
            sent_at = now_utc()
            for c in chunk:
                row = {
                    "event_id": c["sent_key"], "route_type": route_type,
                    "sent_ts": iso_utc(sent_at), "line_status": resp["status"],
                }
                if route_type == "calendar_post":
                    # print → card latency (delivery_stats.release_latency)
                    row["release_ts"] = iso_utc(c["ev"].dt_utc)
                    log.info("calendar_post latency %ds: %s", int((sent_at - c["ev"].dt_utc).total_seconds()),
                             getattr(c["ev"], "title", c["sent_key"]))
                store.upsert("sent_log", row)
                if c.get("name_key"):
                    store.upsert("sent_log", {
                        "event_id": c["name_key"], "route_type": POST_NAME_ROUTE,
                        "sent_ts": iso_utc(sent_at), "line_status": "marker",
                    })
                if c["on_delivered"]:
                    store.upsert("calibration_log", c["on_delivered"])
                elif c.get("ungraded"):
                    log.info("calendar card delivered, not graded (%s): %s %s",
                             c["ungraded"], c["ev"].country, c["ev"].title)
                delivered += 1
    return delivered


from datetime import timedelta as _timedelta   # noqa: E402

_ACTUAL_WAIT = _timedelta(minutes=8)


# --- official actuals (2026-12-10) -----------------------------------------
# FF's calendar page now 403s every automated request, so Released-card actuals
# come from the publishing agencies (src/official_actuals.py). These helpers
# keep run_calendar_check readable; all are best-effort.
ACTUAL_ROUTE = POST_NAME_ROUTE          # marker rows, out of delivery stats
_MISSING_ACTUAL_ALERT_MIN = 30
_MISSING_ACTUAL_CURRENCIES = ("USD",)


def _official_provider(cal_cfg: dict) -> "official_actuals.OfficialActuals | None":
    oc = cal_cfg.get("official_actuals") or {}
    if not oc.get("enabled", True):
        return None
    try:
        return official_actuals.OfficialActuals(
            timeout=float(oc.get("timeout_s", official_actuals.DEFAULT_TIMEOUT_S)))
    except Exception:
        log.exception("official_actuals provider init failed")
        return None


def _ff_scrape_disabled_mark(store) -> None:
    """The FF page scrape no longer runs for actuals, so its failure streak in
    source_state would stay frozen at its last (403) value and keep
    `ff_scraper_dead` open forever. Reset it once, labelled 'disabled'."""
    try:
        from . import ff_scraper
        row = store.get("source_state", (ff_scraper.FF_SCRAPER_SOURCE_ID,)) or {}
        if row and str(row.get("consecutive_errors") or "0") != "0":
            row = dict(row)
            row.update({"consecutive_errors": "0", "items_last_hour": "disabled",
                        "updated_at": iso_utc(now_utc())})
            store.upsert("source_state", row)
            log.info("FF page scrape disabled for actuals — reset its health streak")
    except Exception:
        log.exception("ff scrape streak reset failed")


def _actual_marker_key(ev) -> str:
    return f"actual:{ev.event_id}"


def _mark_actual_resolved(store, ev) -> None:
    try:
        if not store.get("sent_log", (_actual_marker_key(ev), ACTUAL_ROUTE)):
            store.upsert("sent_log", {"event_id": _actual_marker_key(ev),
                                      "route_type": ACTUAL_ROUTE,
                                      "sent_ts": iso_utc(now_utc()), "line_status": "marker"})
    except Exception:
        log.exception("actual marker write failed")


def _warn_missing_actuals(store, events, cal_cfg: dict) -> list[str]:
    """High-impact gold-currency releases still without an actual more than
    `missing_actual_alert_min` after the print. The 2026-12 FF-403 outage was
    silent (green workflows, cards held then sent blank); this makes it loud.
    Logs one WARNING per event and, for events that HAVE an official/FRED
    mapping (i.e. a real failure, not a known gap like ISM), pings the ops
    Telegram channel once. Returns the warned event titles."""
    oc = cal_cfg.get("official_actuals") or {}
    after_min = int(oc.get("missing_actual_alert_min", _MISSING_ACTUAL_ALERT_MIN))
    ccys = {c.upper() for c in oc.get("missing_actual_alert_currencies",
                                       _MISSING_ACTUAL_CURRENCIES)}
    now = now_utc()
    warned: list[str] = []
    for ev in events:
        if ev.impact != "High" or ev.country.upper() not in ccys:
            continue
        if not (ev.forecast or "").strip():
            continue                     # no number expected (speech / statement)
        age_min = (now - ev.dt_utc).total_seconds() / 60.0
        if not (after_min <= age_min <= 24 * 60):
            continue
        if store.get("sent_log", (_actual_marker_key(ev), ACTUAL_ROUTE)):
            continue
        alert_key = f"actual_missing:{ev.event_id}"
        if store.get("sent_log", (alert_key, ACTUAL_ROUTE)):
            continue
        mapped = official_actuals.has_mapping(ev) or (
            ev.country.upper() == "USD" and fred.find_series_for_event(ev.title) is not None)
        msg = (f"No actual for High-impact {ev.country} '{ev.title}' {int(age_min)} min after "
               f"release ({iso_utc(ev.dt_utc)}) — "
               + ("official/FRED source mapped but returned nothing (stale or down)"
                  if mapped else "no official source mapped (known gap)"))
        log.warning("calendar_check: %s", msg)
        if mapped:
            try:
                ops_alert.send_ops_alert("⚠️ calendar actual missing\n" + msg)
            except Exception:
                log.exception("ops alert for missing actual failed")
        store.upsert("sent_log", {"event_id": alert_key, "route_type": ACTUAL_ROUTE,
                                  "sent_ts": iso_utc(now), "line_status": "marker"})
        warned.append(ev.title)
    return warned
_PING_AHEAD = _timedelta(minutes=30)


def _record_pinger_spot_base(store) -> None:
    """release_pinger passes XAU spot ~25 s before the print; put it on the
    spot tape so the Released card's $ move starts right at the release."""
    price, ts = os.environ.get("SPOT_BASE", "").strip(), os.environ.get("SPOT_BASE_TS", "").strip()
    if not price or not ts:
        return
    try:
        from datetime import datetime
        from . import spot_feed
        spot_feed.record_tape(store, datetime.fromisoformat(ts.replace("Z", "+00:00")),
                              price=float(price))
    except Exception:
        log.exception("pinger spot base ignored (%r @ %r)", price, ts)


def _dispatch_release_pingers(store, relevant) -> int:
    """One release_pinger per upcoming release minute (numeric releases with a
    forecast, due within 30 min). Marker in sent_log so each minute is pinged
    once. Needs GH_TOKEN (actions: write) — silently off without it."""
    token, repo = os.environ.get("GH_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        return 0
    now = now_utc()
    minutes = sorted({e.dt_utc for e in relevant
                      if (e.forecast or "").strip() and now < e.dt_utc <= now + _PING_AHEAD})
    sent = 0
    for dt in minutes:
        key = f"ping:{dt.strftime('%Y-%m-%dT%H:%MZ')}"
        if store.get("sent_log", (key, "ping")):
            continue
        import httpx
        r = httpx.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/release_pinger.yml/dispatches",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            json={"ref": "main", "inputs": {"release_ts": dt.strftime("%Y-%m-%dT%H:%M:%SZ")}},
            timeout=15)
        if r.status_code == 204:
            store.upsert("sent_log", {"event_id": key, "route_type": "ping",
                                      "sent_ts": iso_utc(now), "line_status": "dispatched"})
            sent += 1
            log.info("release pinger dispatched for %s", key)
        else:
            log.warning("release pinger dispatch HTTP %s: %s", r.status_code, r.text[:200])
    return sent


def _speech_plan(store, events, sched_cfg) -> None:
    """Publish speech listening windows (see speech_watch). Previously
    published windows are kept until their cards are due; buffers of windows
    that have aged out are deleted so source_state doesn't grow forever."""
    from datetime import datetime, timedelta
    sp_cfg = speech_watch.cfg_from(sched_cfg)
    if not sp_cfg.get("enabled", True):
        return
    now_ = now_utc()
    fresh = {w["id"]: w for w in speech_watch.plan_windows(events, now_, sp_cfg)}
    for w in speech_watch.stored_windows(store):
        if w["id"] in fresh:
            continue
        if now_ <= datetime.fromisoformat(w["end"]) + timedelta(hours=3):
            fresh[w["id"]] = w
        else:
            speech_watch.drop_buffer(store, w["id"])
    speech_watch.publish_windows(store, list(fresh.values()))


def _speech_send(store, sched_cfg, target) -> None:
    sp_line = LineClient.from_env()
    n_sp = speech_watch.run(
        store, sp_line, target, sched_cfg, now_utc(),
        push=lambda alt, bubble: _push_or_skip(sp_line, target, alt, bubble, sched_cfg,
                                               label="speech", store=store,
                                               priority=PRIORITY_CORE),
        delivered=_delivered)
    if n_sp:
        log.info("speech_watch: sent %d card(s)", n_sp)


async def _speech_only_run() -> int:
    _, _, sched_cfg = _load_configs()
    target = _group_targets()
    if not target or not speech_watch.cfg_from(sched_cfg).get("enabled", True):
        return 0
    store = Store.from_env()
    store.connect()
    store.load_all()
    try:
        events = cal.fetch_calendar(sched_cfg.get("calendar", {}).get("source_url", cal.FF_URL))
        _speech_plan(store, events, sched_cfg)
        _speech_send(store, sched_cfg, target)
    except Exception:
        log.exception("speech-only (Friday UTC evening) run failed")
    store.flush()
    return 0


async def run_calendar_check() -> int:
    """Single sweep that does BOTH pre-release and post-release alerts.

    Pre-release: events in [pre_lo, pre_hi) minutes ahead.
    Post-release: events released in [post_lo, post_hi) minutes — currently
    (-15, 0]. Both gated by sent_log idempotency per event_id.
    """
    if is_weekend_ict():
        # Saturday ICT starts Friday 17:00 UTC — US-afternoon Fed / Trump
        # speeches still happen then. Run ONLY the speech step on UTC Friday.
        rc = 0
        if now_utc().weekday() == 4:
            rc = await _speech_only_run()
        else:
            log.info("weekend (ICT) — skipping calendar_check")
        await _weekly_preview_catchup(now_ict())
        return rc
    _, _, sched_cfg = _load_configs()
    cal_cfg = sched_cfg.get("calendar", {})

    store = Store.from_env()
    store.connect()
    store.load_all()

    try:
        events = cal.fetch_calendar(cal_cfg.get("source_url", cal.FF_URL))
    except Exception as e:
        log.exception("fetch_calendar failed: %s", e)
        store.flush()
        return 1

    _record_pinger_spot_base(store)
    spot_now = _record_spot_tape(store)
    countries = tuple(cal_cfg.get("pre_release_currencies", cal.DEFAULT_PRE_COUNTRIES))
    impacts   = tuple(cal_cfg.get("pre_release_impacts",    cal.DEFAULT_PRE_IMPACTS))
    pre_lo = int(cal_cfg.get("pre_release_window_low_min",  cal.DEFAULT_PRE_WINDOW_LOW))
    pre_hi = int(cal_cfg.get("pre_release_window_high_min", cal.DEFAULT_PRE_WINDOW_HIGH))
    post_lo = int(cal_cfg.get("post_release_window_low_min",  -15))
    post_hi = int(cal_cfg.get("post_release_window_high_min", 0))

    relevant = cal.filter_by_impact(cal.filter_by_country(events, countries), impacts)

    # Speech / statement windows: publish what to listen for (news-cron
    # collects the quotes).
    try:
        _speech_plan(store, events, sched_cfg)
    except Exception:
        log.exception("speech_watch planning failed")
    try:
        from . import apify_budget
        apify_budget.publish_hot_windows(store, apify_budget.hot_windows_from_events(
            events, speech_watch.stored_windows(store)))
    except Exception:
        log.exception("hot-window publish failed")

    # News-event entry gate: push the soonest HIGH-impact release to the alert-bot so it
    # suppresses NEW entries around the print. Env-gated (MACRO_WEBHOOK_*), best-effort,
    # independent of LINE → never blocks the calendar run.
    try:
        macro_push.push_next_event_window(relevant, now_utc())
    except Exception:
        log.exception("event-window push failed")

    # Speeches / statements with no number (Lagarde Speaks, FOMC Press
    # Conference, …) are covered by the speech watcher's own cards; a T-15 /
    # Released card for them has nothing to show but "Actual ——". Rate
    # decisions carry a forecast and keep their cards.
    try:
        _sp_cfg = speech_watch.cfg_from(sched_cfg)
        if _sp_cfg.get("enabled", True):
            relevant = [e for e in relevant
                        if not (speech_watch.is_speech_event(e, _sp_cfg) and not (e.forecast or "").strip())]
    except Exception:
        log.exception("speech filter failed — keeping all calendar events")
    try:
        _dispatch_release_pingers(store, relevant)
    except Exception:
        log.exception("release pinger dispatch failed")
    upcoming = cal.filter_upcoming(relevant, pre_lo, pre_hi)
    # Pre-release is owned by the GAS newsupdate-linebot since 2026-06-11
    # (precise T-15 one-shot triggers). When disabled here, this mode sends
    # POST-release (Released News) only — re-enabling pre here would double
    # up with the GAS cards.
    if not cal_cfg.get("pre_release_enabled", True):
        if upcoming:
            log.info("calendar_check: pre-release disabled (GAS owns it) — skipping %d event(s)", len(upcoming))
        upcoming = []
    just_released = cal.filter_upcoming(relevant, post_lo, post_hi)
    log.info("calendar_check: pre=%d in [%d,%d) min, post=%d in [%d,%d) min",
             len(upcoming), pre_lo, pre_hi, len(just_released), post_lo, post_hi)

    target = _group_targets()
    if not target:
        log.warning("LINE_NEWS_TARGET not set — skipping push")
        store.flush()
        return 0

    pre_pushed = 0
    post_pushed = 0
    if upcoming or just_released:
        line = LineClient.from_env()
        # Off-GAS CHUM News Bot (Telegram) — the trust loop (pre T-15 + post).
        tg_news = telegram_news.TelegramNewsClient.from_env(store=store)

        # Cards are collected first and pushed per release time: events that
        # print at the same minute (US 19:30 ICT CPI m/m + core + y/y + claims)
        # go out as ONE carousel push instead of one push each. Same cards,
        # 1 quota unit per recipient instead of N.
        pending_pre: list[dict[str, Any]] = []
        pending_post: list[dict[str, Any]] = []
        deferred_minutes: set = set()

        # Pre-release alerts
        for ev in upcoming:
            sent_key = f"precal:{ev.event_id}"
            if store.get("sent_log", (sent_key, "calendar_pre")):
                continue
            mins_to = cal.minutes_until(ev)
            impact_info = cal.gold_impact_directional(ev)
            effect_info = cal.forecast_vs_previous_effect(ev)
            bubble = pre_release_bubble(ev, mins_to, impact_info, effect_info)
            alt = f"⏰ T-{mins_to}min · {ev.country} {ev.title}"
            pending_pre.append({"ev": ev, "sent_key": sent_key, "bubble": bubble,
                                "alt": alt, "on_delivered": None})
            # Telegram is independent of LINE — push regardless of the LINE result
            # (worker dedups on event_id+phase).
            if tg_news:
                try:
                    tg_news.post_event(telegram_news.build_event_payload(
                        event_id=sent_key, phase="pre", ev=ev, mins_to=mins_to))
                except Exception:
                    log.exception("telegram pre-release push failed %s", sent_key)

        # Post-release alerts. Priority order for actual values:
        #   1. Official agencies (official_actuals: BLS / Fed / BEA) — the
        #      publisher's own number, same minute, exact reference-period check.
        #   2. FRED — US series the official provider doesn't map (claims,
        #      retail sales, durables, housing) or when the agency is slow.
        #   3. FF calendar-page scrape — OFF by default since 2026-12-10: FF
        #      answers automated requests with 403 and we don't work around it
        #      (`calendar.ff_actuals_scrape_enabled`).
        #   4. Directional-only when nothing has the number.
        fred_key = fred.fred_api_key()
        ff_scrape_on = bool(cal_cfg.get("ff_actuals_scrape_enabled", False))
        official = _official_provider(cal_cfg)
        ff_actuals_cache: dict[str, str] | None = None   # lazy, once per run
        if just_released:
            log.info("calendar_check: actual sources = %sFRED%s",
                     "official (BLS/Fed/BEA) → " if official is not None
                     else "[official provider DISABLED] ",
                     " → FF page scrape" if ff_scrape_on else " (FF page scrape disabled)")
            if official is not None:
                try:
                    official.prefetch(e for e in just_released
                                      if not store.get("sent_log", (f"postcal:{e.event_id}", "calendar_post")))
                except Exception:
                    log.exception("official_actuals prefetch failed")
            if not ff_scrape_on:
                _ff_scrape_disabled_mark(store)
        for ev in just_released:
            sent_key = f"postcal:{ev.event_id}"
            if store.get("sent_log", (sent_key, "calendar_post")):
                continue
            if store.get("sent_log", (_post_name_key(ev), POST_NAME_ROUTE)):
                log.info("calendar_check: %s %s already has a Released card today under an "
                         "earlier time (FF re-timed it) — skipping", ev.country, ev.title)
                continue
            impact_info = cal.gold_impact_directional(ev)
            actual_text = surprise = verdict = None
            actual_value: float | None = None
            surprise_floor = 0.0
            if official is not None:
                if official_actuals.has_mapping(ev):
                    oa = official.fetch(ev)
                    if oa is not None:
                        actual_text, actual_value = oa.actual_text, oa.actual_value
                        surprise_floor = oa.surprise_floor
                        log.info("calendar_check: official actual %s %s = %s (%s %s, ref %s)",
                                 ev.country, ev.title, oa.actual_text, oa.source,
                                 oa.series_id, oa.ref_period)
                else:
                    log.info("calendar_check: no official mapping for %s %s — "
                             "FRED/directional fallback", ev.country, ev.title)
            if actual_text is None and fred_key:
                # Pass the release time so a stale FRED observation (not yet
                # updated for this print) is rejected → FF/directional fallback.
                result = fred.fetch_actual(ev.title, fred_key, release_dt=ev.dt_utc,
                                           country=ev.country)
                if result:
                    actual_text = result.actual_text
                    actual_value = result.actual_value
                    surprise_floor = result.surprise_floor
            # FF HTML actuals fallback — opt-in only (see above).
            if actual_text is None and ff_scrape_on:
                if ff_actuals_cache is None:
                    try:
                        from . import ff_scraper
                        ff_actuals_cache = ff_scraper.scrape_current_week_actuals()
                    except Exception as e:
                        log.warning("FF actuals scrape failed: %s", e)
                        ff_actuals_cache = {}
                    # Health tracking — empty dict = scrape failed or all
                    # actuals empty. Watchdog promotes 3 in a row to LINE.
                    from . import ff_scraper
                    ff_scraper.record_scrape_result(store, len(ff_actuals_cache))
                from . import ff_scraper
                ff_actual = ff_scraper.lookup_actual_for_event(ev, ff_actuals_cache)
                if ff_actual:
                    actual_text = ff_actual
                    actual_value = fred.parse_forecast_value(ff_actual)
            if actual_text is not None:
                _mark_actual_resolved(store, ev)
            if (actual_text is None and (ev.forecast or "").strip()
                    and now_utc() - ev.dt_utc < _ACTUAL_WAIT):
                # A numeric release whose actual isn't published yet: wait for
                # the next run (release_pinger fires at +60/+150/+270 s) rather
                # than lock in an "Actual ——" card. After _ACTUAL_WAIT it goes
                # out with whatever there is.
                deferred_minutes.add(ev.dt_utc)
                log.info("calendar_check: actual not yet out for %s — holding the card", ev.title)
                continue
            if actual_text is not None and actual_value is not None:
                forecast_val = fred.parse_forecast_value(ev.forecast)
                if forecast_val is not None:
                    surprise = fred.compute_surprise_label(
                        actual_value, forecast_val, abs_tol=surprise_floor)
                    verdict = fred.reconcile_with_impact(surprise, impact_info)
            # XAU reaction since release (Phase 3 — when intraday data is
            # available; off-hours / 429s gracefully return None).
            # Move since the print on SPOT, in $: tape point ≤6 min before the
            # release → spot now. None (line hidden) when there's no honest base.
            from . import spot_feed
            xau_move = spot_feed.move_since(store, ev.dt_utc, now_utc(), spot_now)
            effect_info = cal.forecast_vs_previous_effect(ev)
            # Thai explanation of what the print means for gold (Claude Haiku,
            # cached). Best-effort — None degrades to the directional-only card.
            detail_th = None
            try:
                detail_th = news_alert.explain_calendar_release(
                    event_id=ev.event_id, title=ev.title, country=ev.country,
                    impact=ev.impact, actual=actual_text,
                    forecast=ev.forecast, previous=ev.previous,
                    surprise=surprise, verdict=verdict,
                    xau_reaction_pct=None, store=store,
                    xau_move_text=(f"{'+' if xau_move['usd'] >= 0 else '-'}${abs(xau_move['usd']):,.1f} "
                                   f"over {xau_move['minutes']} min since the release (spot)")
                    if xau_move else None,
                )
            except Exception:
                log.exception("calendar explainer failed event=%s", ev.event_id)
            bubble = post_release_bubble(ev, impact_info,
                                         actual_text=actual_text,
                                         surprise=surprise, verdict=verdict,
                                         xau_move=xau_move,
                                         effect=effect_info,
                                         detail_th=detail_th)
            alt = alt_text_for_release(ev, actual_text, verdict)
            # Scorecard (Phase 1): persist the directional verdict so the EOD
            # scorecard can grade it against the actual 15m XAU move. Keyed on
            # cal:{event_id}; first_seen_ts = RELEASE time so the backfill
            # measures returns from the print. Only when we actually made a
            # directional call (verdict present), and only once delivered.
            cal_row = None
            pred_dir = scorecard.verdict_to_dir(verdict)
            if pred_dir:
                cal_row = {
                    "event_id": f"cal:{ev.event_id}",
                    "first_seen_ts": iso_utc(ev.dt_utc),
                    "topic_bucket": "calendar",
                    "routed_as": "calendar_post",
                    "title": (ev.title or "")[:300],
                    "country": ev.country or "",
                    "predicted_dir": pred_dir,
                    "predicted_verdict_th": verdict or "",
                    "xau_return_5m": "", "xau_return_15m": "", "xau_return_30m": "",
                    "xau_base_price": "",
                    # Release-reaction dataset: what printed vs what was
                    # expected, and how it surprised (beat/miss/in-line) —
                    # lets the evaluation slice returns BY surprise class.
                    "actual": actual_text or "",
                    "forecast": ev.forecast or "",
                    "surprise": surprise or "",
                    "xau_return_60m": "",
                }
            # Why a delivered card leaves nothing for the scorecard — logged on
            # delivery so "cards went out, 0 graded" is explainable from the run.
            ungraded = None
            if not pred_dir:
                if actual_text is None or actual_value is None:
                    ungraded = "no actual"
                elif fred.parse_forecast_value(ev.forecast) is None:
                    ungraded = "no numeric forecast"
                else:
                    ungraded = f"verdict has no gold direction ({(verdict or '')[:40]!r})"
            pending_post.append({"ev": ev, "sent_key": sent_key, "name_key": _post_name_key(ev),
                                 "bubble": bubble,
                                 "alt": alt, "on_delivered": cal_row,
                                 "ungraded": ungraded,
                                 "print": (ev.country, ev.title, actual_text or "",
                                           ev.forecast or ""),
                                 "actual": actual_text, "surprise": surprise,
                                 "xau_move": xau_move})
            # Telegram is independent of LINE — push regardless of the LINE result.
            # detail_th (Thai LINE rewrite) is omitted; the worker renders English.
            if tg_news:
                try:
                    tg_news.post_event(telegram_news.build_event_payload(
                        event_id=sent_key, phase="post", ev=ev,
                        actual=actual_text, detail_th=None))
                except Exception:
                    log.exception("telegram post-release push failed %s", sent_key)

        # Everything printed in the same minute goes out together (one
        # carousel + one composite call): if any of them is still waiting for
        # its actual, hold the whole minute.
        pending_post = [i for i in pending_post if i["ev"].dt_utc not in deferred_minutes]
        pre_pushed = _push_calendar_groups(
            line, target, pending_pre, sched_cfg, store,
            route_type="calendar_pre", priority=PRIORITY_REDUNDANT)
        post_pushed = _push_calendar_groups(
            line, target, pending_post, sched_cfg, store,
            route_type="calendar_post", priority=PRIORITY_CORE)
        # X: the released numbers as one tweet per release minute. Independent
        # of the LINE result (quota shedding must not silence X); deduped in
        # squawk_log by release minute. Best-effort.
        try:
            from . import x_release
            src_cfg, _, _ = _load_configs()
            x_release.post_release_minutes(
                store, pending_post, (src_cfg.get("squawk") or {}).get("release_posts"))
        except Exception:
            log.exception("x_release failed")

    try:
        _warn_missing_actuals(store, relevant, cal_cfg)
    except Exception:
        log.exception("missing-actual check failed")

    # Speech / statement cards (mid-way + final) from the collected quotes.
    try:
        _speech_send(store, sched_cfg, target)
    except Exception:
        log.exception("speech_watch run failed")

    log.info("calendar_check pushes: pre=%d post=%d", pre_pushed, post_pushed)
    store.flush()
    if _calendar_daily_needs_catchup(store, now_ict(), events, cal_cfg):
        # The 04:40 ICT daily card is driven by ONE dispatch; when that run is
        # cancelled (shared-lock pile-up — 2026-09-22/23/24) or fails, the day
        # used to go without a calendar card. calendar_check fires every 10 min,
        # so it re-attempts the send inside the catch-up window. Idempotent: the
        # daily run re-checks sent_log itself.
        log.info("calendar_daily main slot not sent yet — catching up from calendar_check")
        try:
            await run_calendar_daily()
        except Exception:
            log.exception("calendar_daily catch-up failed")
    return 0


# calendar_daily's main slot is 04:40 ICT; start catching up a little after so
# the normal run gets its chance first, and stop before the card is pointless.
_CAL_DAILY_CATCHUP_START = (4, 55)
_CAL_DAILY_CATCHUP_END = (11, 0)


def _calendar_daily_needs_catchup(store, ict_now, events, cal_cfg) -> bool:
    """True when today's main daily card should have gone out but hasn't.
    Mirrors the daily run's own skip condition (quota gate shedding
    briefings) so a legitimately-skipped day doesn't make every
    calendar_check re-run the whole daily job until 11:00. A day with no
    qualifying events still gets its (quiet-day) card since 2026-11-04."""
    hm = (ict_now.hour, ict_now.minute)
    if not (_CAL_DAILY_CATCHUP_START <= hm < _CAL_DAILY_CATCHUP_END):
        return False
    sent_key = f"cal_daily:{ict_now.strftime('%Y-%m-%d')}:main"
    if store.get("sent_log", (sent_key, "calendar_daily")):
        return False
    ok, _ = quota_allows(store, PRIORITY_BRIEFING)
    return ok


# weekly_preview's main slot is Sat 06:00 ICT (one dispatch). Catch up from
# Sat 06:20 for the rest of the weekend; the Mon 04:00 cron stays as backup.
_WEEKLY_CATCHUP_START = (6, 20)


def _weekly_preview_catchup_due(ict_now) -> bool:
    """Time gate only: weekend, after the main slot, and only the calendar_check
    in minutes :20-:29 of each hour (first try 06:20) — a weekend where FF has
    no next-week data must not re-fetch FF every 10 min."""
    if ict_now.weekday() not in (5, 6) or not 20 <= ict_now.minute < 30:
        return False
    if ict_now.weekday() == 5 and (ict_now.hour, ict_now.minute) < _WEEKLY_CATCHUP_START:
        return False
    return True


def _weekly_preview_needs_catchup(store, ict_now) -> bool:
    """True when this weekend's Week Ahead card hasn't been delivered.
    Mirrors run_weekly_preview's own skip condition (LINE sent + email sent
    or disabled) and the quota gate it pushes under."""
    from . import newsletter
    target_mon = cal.next_workweek_monday_ict(ict_now).strftime("%Y-%m-%d")
    line_done = bool(store.get("sent_log", (f"weekly:{target_mon}", "weekly_preview")))
    if line_done and (not newsletter.enabled() or newsletter.already_sent(store, target_mon)):
        return False
    ok, _ = quota_allows(store, PRIORITY_BRIEFING)
    return ok


async def _weekly_preview_catchup(ict_now) -> None:
    """The Sat 06:00 ICT preview is ONE dispatch in the shared gold-news
    concurrency group; a newer queued run (eod-recap at the same minute,
    2026-12-05) cancels it before it starts. Re-attempt from calendar_check.
    Idempotent: run_weekly_preview re-checks sent_log itself."""
    if not _weekly_preview_catchup_due(ict_now):
        return
    try:
        store = Store.from_env()
        store.connect()
        store.load_all()
        if not _weekly_preview_needs_catchup(store, ict_now):
            return
        log.info("weekly_preview not sent yet — catching up from calendar_check")
        await run_weekly_preview()
    except Exception:
        log.exception("weekly_preview catch-up failed")


def _watchdog_source_id(warning_type: str) -> str:
    """Map a watchdog warning_type to the source_state row it's about.
    Pipeline-level warnings go under _pipeline_heartbeat; per-subsystem
    warnings (FF scraper, classifier health, per-source noise) go under
    their own row id so they raise / resolve independently."""
    if warning_type == "ff_scraper_dead":
        return "_ff_scraper"
    if warning_type == "classifier_degraded":
        return "_classifier_health"
    if warning_type in ("workflow_failure", "workflow_disabled"):
        return "_workflow_failures"
    if warning_type == "macro_push_dead":
        return "_macro_health"
    if warning_type in ("line_push_failing", "line_quota_high"):
        return "_line_push"
    if warning_type == "telegram_push_failing":
        return "_telegram_health"
    if warning_type in ("apify_budget_exhausted", "apify_budget_high"):
        return "_apify_budget"
    if warning_type in ("x_post_blocked", "x_post_stale"):
        return "_x_autopost"
    if warning_type.startswith("source_noisy:"):
        return f"_class:{warning_type.split(':', 1)[1][:30]}"
    return health.HEARTBEAT_SOURCE_ID


async def run_watchdog() -> int:
    """Pipeline-level self-monitor. Runs every 30 min (via watchdog.yml).
    Reads the heartbeat written by run_once and the FF scraper streak;
    pushes a LINE health alert when:
      - pipeline silent (cron stopped or Sheet writes broken)
      - all sources returned 0 items for hours (network/scraper issue)
      - FF HTML scraper hit 3 consecutive empties (Cloudflare/HTML change)

    Cooldown-aware: won't repeat the same warning inside 120 min. Pushes a
    `recovered` bubble when each individual warning clears."""
    store = Store.from_env()
    store.connect()
    store.load_all()

    # Refresh the AUTHORITATIVE LINE quota (real plan cap + usage from LINE's own
    # API) before the health check reads it — otherwise line_quota_high compares a
    # local per-recipient estimate against a hardcoded 500 and false-alarms (it
    # read 708/500 = 141% while LINE's API said ~68% of a 35,000 plan). Best-effort;
    # get_line_quota_status falls back to the local estimate if this didn't run.
    from .line_client import refresh_line_quota_from_api
    refresh_line_quota_from_api(store, os.environ.get("LINE_CHANNEL_TOKEN", ""))

    warnings = health.check_pipeline_health(store)

    # Surface classifier token cost in the run log (no card) so model spend is
    # observable without Sheet access — monthly total vs the high-quality
    # (Sonnet/breaking) split.
    try:
        from . import news_alert as _na
        _ch = store.get("source_state", ("_classifier_health",)) or {}
        _blob = _na._parse_blob(_ch.get("items_last_hour"))
        log.info("classifier cost %s: tokens_in=%s out=%s | hq/sonnet in=%s out=%s",
                 _blob.get("month"), _blob.get("month_tokens_in", 0),
                 _blob.get("month_tokens_out", 0),
                 _blob.get("month_hq_tokens_in", 0), _blob.get("month_hq_tokens_out", 0))
    except Exception as e:  # never let observability break the watchdog
        log.debug("classifier cost log skipped: %s", e)

    # Workflow failure check — read GH Actions API for recent failed
    # runs. Requires GITHUB_TOKEN (auto-provided inside the workflow) +
    # GITHUB_REPOSITORY. Silent no-op when either is missing.
    wf_failures = health.check_recent_workflow_failures(hours=24)
    if wf_failures:
        # Bundle into ONE warning so the bubble doesn't spam — show
        # count + first failure as preview.
        first = wf_failures[0]
        if len(wf_failures) > 1:
            msg = f"{len(wf_failures)} workflow runs failed in 24h. Latest: {first}"
        else:
            msg = f"Workflow failed: {first}"
        warnings.append(("workflow_failure", msg))

    # Disabled-workflow check — catches a critical workflow silently sitting
    # `disabled_manually` (produces no runs AND no failures, so the failure
    # check above can't see it). This is the 2026-06-26 15-day calendar_daily
    # outage class.
    wf_disabled = health.check_disabled_workflows()
    if wf_disabled:
        warnings.append(("workflow_disabled",
                         f"{len(wf_disabled)} critical workflow(s) disabled: "
                         + "; ".join(wf_disabled[:3])))

    # Apify spend pacing (cached by run_once) — the 2026-09-25 budget blow-out
    # silenced the squawk mirror for days behind green workflows.
    warnings.extend(health.check_apify_budget(store))

    # X autopost breaker / staleness — the 2026-10-31 → 11-23 silent outage.
    warnings.extend(health.check_x_autopost(store))

    warning_types = {wt for wt, _ in warnings}

    line = None
    health_target = os.environ.get("LINE_HEALTH_TARGET", "")

    # Resolve any open warnings that are no longer firing — one row per
    # (source_id, warning_type) so each clears independently. Static
    # warning types are listed here; dynamic source_noisy:* warnings
    # auto-resolve via the scan below.
    recovered: list[tuple[str, str]] = []
    static_types = ("watchdog_silence", "watchdog_no_items", "ff_scraper_dead",
                    "classifier_degraded", "workflow_failure", "workflow_disabled",
                    "macro_push_dead", "line_push_failing", "line_quota_high",
                    "telegram_push_failing", "apify_budget_exhausted",
                    "apify_budget_high", "x_post_blocked", "x_post_stale")
    for warning_type in static_types:
        if warning_type in warning_types:
            continue
        sid = _watchdog_source_id(warning_type)
        # Same 30-min gate as run_once (was missing here — the asymmetry that let
        # a brief watchdog flap push a "✅ recovered" the cron path suppressed).
        if health.resolve_and_should_announce(store, sid, warning_type,
                                              MIN_OPEN_MIN_FOR_RECOVERY_PUSH):
            recovered.append((sid, warning_type))
    # Source-noise auto-resolve: any open source_noisy:* warning whose
    # current ratio fell back below the threshold should be cleared.
    for row in store.all_rows("health_log"):
        wt = row.get("warning_type", "")
        if not wt.startswith("source_noisy:") or row.get("resolved_ts"):
            continue
        if wt not in warning_types:
            sid = _watchdog_source_id(wt)
            health.resolve_warning(store, sid, wt)
            recovered.append((sid, wt))

    # Raise fresh warnings (cooldown-gated, per (source_id, warning_type)).
    fresh: list[tuple[str, str, str]] = []  # (source_id, warning_type, message)
    for warning_type, message in warnings:
        sid = _watchdog_source_id(warning_type)
        new_row = health.raise_warning(store, sid, warning_type, cooldown_min=120)
        if new_row:
            fresh.append((sid, warning_type, message))

    # PUSH only CRITICAL fresh warnings (routine ones — line_quota_high,
    # source_noisy, self-healing workflow_failure — are recorded and surface in
    # the daily EoD digest). All fresh warnings are still logged for the record.
    for sid, wt, msg in fresh:
        log.warning("watchdog: %s/%s — %s", sid, wt, msg)
    fresh_critical = [(sid, wt) for sid, wt, _ in fresh if health.is_critical_warning(wt)]
    if fresh_critical and health_target:
        line = line or LineClient.from_env()
        # health_bubble takes (source_id, warning_type) pairs — labels come
        # from SOURCE_NAMES + WARNING_MESSAGES tables in line_flex.py.
        bubble = health_bubble(fresh_critical)
        alt = f"🚨 Pipeline alert — {len(fresh_critical)} issue(s)"
        # Route through the quota counter — health pushes count against the same
        # 500/mo LINE free tier as everything else.
        record_line_outcome(store, line.push_flex(health_target, alt, bubble))

    # LINE-independent mirror. The LINE push above CANNOT deliver a "LINE is
    # failing / quota exhausted" alert (the channel it uses is the thing that's
    # down — the 2026-07-18 silent week). Fan critical + quota warnings out to a
    # direct Telegram DM instead; no-op when OPS_TG_* is unset. Also carries the
    # `line_quota_high` 80% early-warning, which is ROUTINE on LINE (must not burn
    # a flex at 80%) but free and high-value on Telegram.
    if ops_alert.is_configured():
        ops_pairs = [(sid, wt, msg) for sid, wt, msg in fresh if ops_alert.should_mirror(wt)]
        if ops_pairs:
            ops_alert.mirror_health(ops_pairs, kind="alert")

    # Recovery push — CRITICAL only (routine recover silently).
    crit_recovered = [(sid, wt) for sid, wt in recovered if health.is_critical_warning(wt)]
    if crit_recovered and health_target:
        line = line or LineClient.from_env()
        bubble = health_recovered_bubble(crit_recovered)
        alt = f"✅ Pipeline recovered — {len(crit_recovered)} item(s)"
        record_line_outcome(store, line.push_flex(health_target, alt, bubble))

    log.info("watchdog: fresh=%d (critical=%d) recovered=%d", len(fresh),
             len(fresh_critical), len(recovered))
    store.flush()

    # Independent liveness ping for the WATCHDOG itself. The in-repo watchdog
    # shares GitHub Actions + the cron-job.org dispatcher's lifeline with the
    # main cron, and its own check_disabled_workflows() can't see the watchdog
    # sitting disabled_manually (it runs INSIDE the watchdog — catch-22, the
    # exact 2026-06-26 calendar_daily class of outage). A SEPARATE deadman check
    # (WATCHDOG_PING_URL, distinct from the cron's HEALTHCHECK_PING_URL so the
    # cron's pings can't mask a watchdog-only death) alerts when these pings stop.
    # After flush, so a persistence failure withholds the healthy signal.
    health.ping_deadman(os.environ.get("WATCHDOG_PING_URL"))
    return 0


async def run_macro_push() -> int:
    """--mode macro: compute the latest multi-factor macro state per asset and
    POST it to the CHUM alert-bot worker (Pillar C). Env-gated + best-effort —
    no-op when MACRO_WEBHOOK_URL/MACRO_WEBHOOK_SECRET are unset; never raises.

    The live `news` factor (≈20% weight) is the pipeline's edge: net asset-direction
    of recent classified events, read best-effort from event_state.direction_label.
    A failure to read tone just leaves news=0 (the offline-backtest value).
    """
    from . import macro_push

    news_dirs: dict[str, list[str]] = {}
    store = None
    try:
        from datetime import timedelta

        store = Store.from_env()
        store.connect()
        store.load_all()  # connect() only opens the sheet; load_all() fills self.data
        # Most-recent direction_labels within 48h (event_state retains 7 days, so a
        # naive tail would mix week-old events). Vocab (hawkish/dovish/risk_off/
        # risk_on/neutral) == macro_push news_map keys.
        cutoff = iso_utc(now_utc() - timedelta(hours=48))
        dirs = macro_push.recent_news_directions(store.all_rows("event_state"), cutoff)
        if dirs:
            news_dirs["XAUUSD"] = dirs
            # Visibility: how much of the window is signed vs neutral. If the signed
            # fraction is ~0, the news factor isn't moving conviction (classifier may
            # need more direction keywords).
            signed = sum(1 for d in dirs if d not in ("", "neutral"))
            log.info("macro news window: %d events, %d signed (%.0f%%), %d neutral",
                     len(dirs), signed, 100 * signed / len(dirs), len(dirs) - signed)
    except Exception as e:  # best-effort — macro still pushes with news=0
        log.warning("macro: news-direction read failed (continuing news=0): %s", e)

    results = macro_push.compute_and_push(news_directions_by_asset=news_dirs)
    log.info("macro push: %s", results)

    # Liveness heartbeat — stamp source_state so the watchdog can alarm if the macro
    # push silently stops (else signals tag macro_aligned=null invisibly). Re-load
    # first to minimize clobbering concurrent gold-news source_state writes; flush
    # only writes the (now-dirty) source_state tab. Best-effort.
    pushed_ok = any(isinstance(r.get("push"), dict) and r["push"].get("status") == 200 for r in results)
    if pushed_ok and store is not None:
        try:
            store.load_all()
            health.write_macro_heartbeat(store)
            store.flush()
        except Exception as e:
            log.warning("macro heartbeat write failed: %s", e)
    return 0


async def run_weekly_report() -> int:
    """Weekly performance/tuning dashboard → weekly_report tab + detailed run log
    + a 1:1 LINE card. Idempotent per ISO week. Complements content_review (which
    covers content feedback); this is the routing/scorecard/delivery/cost side +
    evidence-cited tuning candidates. Private introspection — 1:1 only."""
    store = Store.from_env()
    store.connect()
    store.load_all()

    ict = now_ict()
    iso_year, iso_week, _ = ict.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"
    sent_key = f"weekly_report:{week_key}"
    if store.get("sent_log", (sent_key, "weekly_report")):
        log.info("weekly_report already sent for %s — skipping", week_key)
        return 0

    # flat_pct from the scorecard config so the gradeability rows agree with it.
    flat_pct = float((_load_configs()[2].get("scorecard") or {}).get("flat_pct", 0.10))
    rep = weekly_report.build_weekly_report(
        now_utc(),
        delivery_rows=store.all_rows("delivery_daily"),
        scorecard_rows=store.all_rows("scorecard_daily"),
        calibration_rows=store.all_rows("calibration_log"),
        source_rows=store.all_rows("source_state"),
        classifier_health_row=store.get("source_state", ("_classifier_health",)),
        flat_pct=flat_pct,
        sent_rows=store.all_rows("sent_log"),
        enabled_source_ids=_enabled_source_ids(_load_configs()[0]),
    )

    # Detailed breakdown to the run log (readable via `gh run view --log`).
    d, sc = rep["delivery"], rep["scorecard"]
    log.info("=== WEEKLY REPORT %s (%dd) ===", week_key, rep["window_days"])
    log.info("delivery: sent=%d failed=%d (%.0f%%) | by_route=%s",
             d["n_sent"], d["n_failed"], d["fail_rate"] * 100, d["by_route"])
    log.info("scorecard: accuracy=%s over %d graded (%d flat)",
             sc.get("accuracy_pct"), sc.get("graded", 0), sc.get("flat", 0))
    log.info("gradeability: %s", {w: f"{g['graded']}g/{g['flat']}f"
                                  for w, g in rep["gradeability"].items()})
    log.info("routing (top by n): %s", [f"{r['topic']}·{r['route']} n={r['n']} "
             f"hit={r['hit_pct']}% mv={r['avg_abs_move']}%" for r in rep["routing"][:8]])
    log.info("classifier cost: %s | sources: %s", rep["classifier_cost"], rep["sources"])
    log.info("release card latency (print → LINE): %s", rep["release_latency"] or "no data yet")
    for c in rep["tuning_candidates"]:
        log.info("TUNING CANDIDATE: %s", c)
    if not rep["tuning_candidates"]:
        log.info("no tuning candidates this week — metrics within band")

    # Persist the week's row (headline cols + full JSON).
    store.upsert("weekly_report", {
        "week": week_key, "sent": d["n_sent"], "failed": d["n_failed"],
        "accuracy_pct": sc.get("accuracy_pct") if sc.get("accuracy_pct") is not None else "",
        "n_tuning_candidates": len(rep["tuning_candidates"]),
        "report_json": json.dumps(rep, ensure_ascii=False),
    })

    target = _private_target()
    if not target:
        log.warning("no 1:1 target — weekly_report logged to Sheet only")
        store.flush()
        return 0
    bubble = weekly_report_bubble(rep, week_key)
    alt = (f"📊 Weekly Monitor {week_key}: แม่น {sc.get('accuracy_pct', '—')}% · "
           f"ส่ง {d['n_sent']} · ปรับ {len(rep['tuning_candidates'])} ข้อ")
    line = LineClient.from_env()
    ok, reason = quota_allows(store, PRIORITY_CORE)
    if not ok:
        log.info("quota gate — skipping weekly_report LINE push: %s", reason)
    else:
        resp = line.push_flex(target, alt, bubble)
        record_line_outcome(store, resp)
        if resp.get("status") == 200:
            store.upsert("sent_log", {"event_id": sent_key, "route_type": "weekly_report",
                                      "sent_ts": iso_utc(now_utc()), "line_status": 200})
        else:
            log.warning("weekly_report push failed status=%s", resp.get("status"))
    store.flush()
    return 0


def run_apify_probe(target: str) -> int:
    """Cheap one-shot validation of an Apify source before you enable it.

    `target`: `x` | `truth` | `recover:<feed_id>` (or `recover` for the first
    feed). Runs exactly ONE actor call (a few cents), needs APIFY_TOKEN set
    locally, and prints the raw records plus what the mapper extracted — so a
    wrong actor_id / field name is visible here instead of failing silently in
    production. Fix the config, re-probe, then flip `enabled: true`."""
    src_cfg, _, _ = _load_configs()
    token = os.environ.get("APIFY_TOKEN", "")
    if not token:
        print("apify_probe: APIFY_TOKEN not set in the environment.")
        return 1
    from . import apify_source

    if target == "x":
        xc = src_cfg.get("x_accounts") or {}
        entries = apify_source.fetch_tweets(
            token, list(xc.get("handles") or []),
            since_minutes=int(xc.get("since_minutes", 20)),
            max_per_handle=int(xc.get("max_per_handle", 8)))
        print(f"[x] {len(entries)} entries. Sample:")
        for e in entries[:5]:
            print(f"  {e['source_id']}: {e['title'][:100]}")
        return 0

    if target == "truth":
        tc = src_cfg.get("truth_social") or {}
        actor = str(tc.get("actor_id") or "")
        if not actor:
            print("apify_probe truth: set truth_social.actor_id first."); return 1
        handles = list(tc.get("handles") or [])
        per_handle = bool(tc.get("per_handle", True))
        # Dump ONE raw call so you can see the actor's real field names.
        if per_handle and handles:
            payload = {str(tc.get("username_key", "username")): handles[0],
                       "maxPosts": int(tc.get("max_per_handle", 6)), "cleanContent": True}
        else:
            payload = {str(tc.get("input_key", "profiles")): handles,
                       "maxPosts": int(tc.get("max_per_handle", 6)) * max(len(handles), 1)}
        payload.update(tc.get("payload_extra") or {})
        raw = apify_source.run_actor(token, actor, payload)
        print(f"[truth] actor={actor} per_handle={per_handle} raw_records={len(raw)}")
        if raw and isinstance(raw[0], dict):
            print(f"  record[0] keys: {list(raw[0].keys())}")
        entries = apify_source.fetch_truth_social(
            token, actor, handles,
            max_per_handle=int(tc.get("max_per_handle", 6)),
            per_handle=per_handle,
            username_key=str(tc.get("username_key", "username")),
            input_key=str(tc.get("input_key", "profiles")),
            payload_extra=tc.get("payload_extra") or None,
            field_map=tc.get("field_map") or None)
        print(f"  mapped {len(entries)} entries. Sample:")
        for e in entries[:5]:
            print(f"    {e['source_id']}: {e['title'][:100]}")
        if raw and not entries:
            print("  ⚠ actor returned records but the mapper extracted 0 — "
                  "adjust truth_social.field_map to match the keys above.")
        return 0

    if target.startswith("recover"):
        rc = src_cfg.get("apify_recover") or {}
        actor = str(rc.get("actor_id") or "")
        if not actor:
            print("apify_probe recover: set apify_recover.actor_id first."); return 1
        feeds = rc.get("feeds") or []
        fid = target.split(":", 1)[1] if ":" in target else ""
        feed = next((f for f in feeds if f.get("id") == fid), feeds[0] if feeds else None)
        if not feed:
            print("apify_probe recover: no feed configured."); return 1
        body = apify_source.fetch_url_via_proxy(
            token, actor, str(feed["url"]),
            input_key=str(rc.get("input_key", "url")),
            url_as_object=bool(rc.get("url_as_object", False)),
            url_as_list=bool(rc.get("url_as_list", False)),
            body_field=rc.get("body_field") or None,
            payload_extra=rc.get("payload_extra") or None)
        if not body:
            print(f"[recover] {feed.get('id')}: no body returned — check actor_id / "
                  "input_key / body_field against the actor's docs."); return 1
        print(f"[recover] {feed.get('id')}: {len(body)} bytes. First 300 chars:")
        print("  " + body[:300].decode("utf-8", "replace"))
        parsed = parse_feed(body, {"id": feed.get("id", "recover"),
                                   "tier": int(feed.get("tier", 2)),
                                   "role": feed.get("role", "trader_macro"),
                                   "source_class": feed.get("source_class", "wire"),
                                   "organization": feed.get("organization")})
        print(f"  parse_feed → {len(parsed)} entries")
        for e in parsed[:5]:
            print(f"    {e['title'][:100]}")
        return 0

    print(f"apify_probe: unknown target '{target}'. Use x | truth | recover[:<id>].")
    return 1


async def run_event_mode(duration_min: int = 30, sleep_sec: int = 60) -> int:
    deadline = _time.time() + duration_min * 60
    iteration = 0
    while _time.time() < deadline:
        iteration += 1
        log.info("event-mode iteration #%d", iteration)
        try:
            await run_once(mode="event", tier_filter={0})
        except Exception as e:  # noqa: BLE001 — one bad iteration (e.g. a gspread
            # APIError or httpx error) must not kill the whole 30-min hot-window
            # loop around a CPI/NFP print; log and continue to the next tick.
            log.exception("event-mode iteration failed: %s", e)
        await asyncio.sleep(sleep_sec)
    return 0


# --------------- CLI ---------------

def main(argv: list[str] | None = None) -> int:
    # Load a local .env for developer/CLI runs (probe, manual modes) so secrets
    # like APIFY_TOKEN work locally without exporting them by hand. Best-effort +
    # no-op in GitHub Actions: .env is gitignored (not committed) so load_dotenv
    # finds nothing there, and it never overrides an already-set env var, so the
    # workflow-injected secrets always win. Silent if python-dotenv isn't installed.
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:  # noqa: BLE001 — dev convenience only, never block a run
        pass
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
    )
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=(
        "cron", "event", "digest", "calendar_daily", "calendar_check",
        "weekly_preview", "eod_recap", "verify_sources", "maintain",
        "watchdog", "social_post", "social_seed", "daily_brief", "fb_post",
        "video_brief", "reel_post", "artwork", "tweet_post", "backfill_xau",
        "precision_report", "scorecard", "macro", "content_review", "apify_probe",
        "weekly_report", "squawk_mirror", "llm_probe",
    ), default="cron")
    p.add_argument("--event-duration-min", type=int, default=30)
    p.add_argument("--event-sleep-sec", type=int, default=60)
    p.add_argument("--target", default="x",
                   help="apify_probe target: x | truth | recover[:<feed_id>]")
    args = p.parse_args(argv)
    if args.mode == "apify_probe":
        return run_apify_probe(args.target)
    if args.mode == "llm_probe":
        return run_llm_probe()
    if args.mode == "event":
        return asyncio.run(run_event_mode(args.event_duration_min, args.event_sleep_sec))
    if args.mode == "calendar_daily":
        return asyncio.run(run_calendar_daily())
    if args.mode == "calendar_check":
        return asyncio.run(run_calendar_check())
    if args.mode == "weekly_preview":
        return asyncio.run(run_weekly_preview())
    if args.mode == "eod_recap":
        return asyncio.run(run_eod_recap())
    if args.mode == "verify_sources":
        return asyncio.run(run_verify_sources())
    if args.mode == "maintain":
        return asyncio.run(run_maintain())
    if args.mode == "watchdog":
        return asyncio.run(run_watchdog())
    if args.mode == "social_post":
        return asyncio.run(run_social_post())
    if args.mode == "squawk_mirror":
        return asyncio.run(run_squawk_mirror())
    if args.mode == "social_seed":
        return asyncio.run(run_social_seed())
    if args.mode == "daily_brief":
        return asyncio.run(run_daily_brief())
    if args.mode == "fb_post":
        return asyncio.run(run_fb_post())
    if args.mode == "video_brief":
        return asyncio.run(run_video_brief())
    if args.mode == "reel_post":
        return asyncio.run(run_reel_post())
    if args.mode == "artwork":
        return asyncio.run(run_artwork())
    if args.mode == "tweet_post":
        return asyncio.run(run_tweet_post())
    if args.mode == "backfill_xau":
        return asyncio.run(run_backfill_xau())
    if args.mode == "precision_report":
        return asyncio.run(run_precision_report())
    if args.mode == "scorecard":
        return asyncio.run(run_scorecard())
    if args.mode == "macro":
        return asyncio.run(run_macro_push())
    if args.mode == "content_review":
        return asyncio.run(run_content_review())
    if args.mode == "weekly_report":
        return asyncio.run(run_weekly_report())
    return asyncio.run(run_once(mode=args.mode))


if __name__ == "__main__":
    sys.exit(main())
