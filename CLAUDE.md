# gold-news-pipeline

Gold/XAUUSD news pipeline: RSS, X and the ForexFactory calendar are scored and routed to Thai LINE cards, Telegram and @tradetongkam on X. It runs live on GitHub Actions with state in Google Sheets, so mistakes reach real subscribers. Output language is Thai. This repo is public.

Module notes, CLI modes, secrets, costs and history are in `docs/PIPELINE-REFERENCE.md`. Read the section you need, and trust the code where they differ.

## Working here
- Test: `python -m pytest tests/ -q`. Run it before every commit.
- Work on a branch and merge through a PR (`gh pr merge --squash --delete-branch`). Nothing on GitHub enforces the PR, because three workflows (`snapshot_headlines`, `prediction_odds_observe`, `release_learning`) commit straight to `main`. Don't turn on "require a pull request" without changing those first.
- Use one `git worktree` per session and stage files by path. On 2026-10-11 a shared tree let `git add -A` sweep another session's work into a commit.
- Write Thai test strings with the Write tool, not a bash heredoc, because the Windows cp874 code page mangles them.
- After changing a model or provider, run the `llm-probe` workflow.

## Google Sheets state
- Add new `calibration_log` columns at the end of `SCHEMAS`. Inserting one mid-schema shifts old rows under the wrong headers (2,826 rows on 2026-06-26).
- `store.upsert()` replaces the whole row, so carry forward any column you didn't compute.
- `all_rows()` returns live references. Changing a row in place makes the no-op guard skip the write, which silently stopped backfills from 2026-07-15 to 08-13.
- `flush()` clears and rewrites tabs. For tabs the operator edits (`social_feed`, `content_log`), use `append_feed` / `set_feed_cell`.

## Delivery
- News cards go to the LINE group only. The 1:1 chat is for private and ops messages (recap, scorecard, health), because LINE bills per recipient.
- Use the full monthly LINE quota. Report usage, but don't propose sending less.
- Side features (social feed, Apify, tweet writer) must never crash the news run: catch the failure, log it and return empty.
- Approval-gated posting (Facebook, reels, brief tweets) stays fail-closed: if the approval can't be read, don't post.
- Keep `news_alert.py` (LINE) and `tweet_writer.py` (social) separate.
- Real 5-minute timing comes from cron-job.org calling `workflow_dispatch`, since GitHub's own `schedule:` is throttled. See `docs/DISPATCHER-CRON.md`.

## Data and cost
- The ForexFactory calendar page has blocked automated access since about 2026-12-02. Don't work around it. Actuals come from official agencies, then FRED.
- Keep Apify within its fixed plan limit; never raise the limit.
- In `_SYSTEM_PROMPT`, keep per-call placeholders below `INPUT:` or prompt caching breaks.
- `WEIGHTS` in `macro_push.py` must match `backtest/multifactor.py` in the CHUM alert-bot repo.
- X posts carry no links, because a post with a link costs $0.20 instead of $0.015.

## Content
- For Thai copy, check `docs/THAI-AI-TELLS.md`.
- No AI-generated human faces in artwork, and never show gold price charts in videos.

## Open
- `LINE_CHANNEL_TOKEN` was pasted in chat on 2026-06-11 and was still waiting to be rotated when last recorded (2026-10-11).
