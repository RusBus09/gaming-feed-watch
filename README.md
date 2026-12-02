# gaming-feed-watch

A tiny poller that watches official news feeds (gaming, AI, AI coding agents, AI in game dev, Solana, gacha and collectibles; RSS and Atom) and sends new items to a webhook in small batches. Standard library Python only, run by a scheduled GitHub Actions workflow. State is committed back to this repo as `state.json`.

## How it works

1. `.github/workflows/check.yml` runs `check.py` every 5 minutes from 07:02 to 21:57 SAST (cron `2-57/5 5-19 * * *` in UTC) and hourly overnight (`17 20-23,0-4 * * *`, queue only). The overnight runs matter: if the poller is idle for over 14 hours it re-baselines, which drops the stories found in the gap.
2. `check.py` fetches every feed in `feeds.json` and keeps a hash of each item it has seen in `state.json` (by feed item and by article link, so an article that shows up in two feeds is handled once).
3. The first time a feed is checked, all of its existing items are marked as seen and nothing is sent (no backlog). `mode=seed` does this explicitly for feeds that are not baselined yet.
4. New items are filtered for obvious noise (store sales and deals, maintenance and downtime notices, hotfix or minor or version-number-only patch posts, pre-release tags, giveaways, buybacks, routine exchange filings such as managers' transactions, guides, reviews, podcasts). Titles mentioning a season, expansion, DLC, launch, reveal or roadmap are kept. A feed can also carry an `include` regex (title and summary) to keep a broad blog on topic. Items published more than 48 hours ago are ignored.
5. Each surviving item gets `priority`: `big` or `minor` (see below).
6. Items go into a pending queue. A POST is sent only between 07:00 and 22:00 SAST (UTC+2), any day of the week:
   - minor items: at most one POST per 30 minutes (28 minute gap), at most 15 items per POST, official sources first, newest first; if only trade-press (`"kind": "secondary"`) items are queued, at most one POST every 2 hours;
   - big items bypass that gap and POST on the next run (within about 5 minutes), up to 8 immediate big wakes per SAST day; held minor items ride along in the same POST (big first);
   - anything found overnight waits and goes out in the first run after 07:00 SAST;
   - queued items older than 36 hours are dropped; a big item older than 12 hours counts as minor;
   - if the poller has not run for over 14 hours, it re-baselines instead of sending a backlog.

## Big or minor

An item is `minor` if its feed is flagged `"minor_only": true`, if its title matches a minor word (sale, deal, patch notes, hotfix, maintenance, giveaway, merch, recap, webinar), or if it is more than 12 hours old. Otherwise:

- Feeds with `"tier": "high"` (high-signal official sources) are `big` when the title matches the full list: launch, release date, out now, announces, acquisition, acquires, layoffs, shuts down, cancelled, delay, earnings, financial results, new model, GPT, Gemini, Grok, Codex, Switch 2, GTA VI, Steam policy, price increase, mainnet, Firedancer, Alpenglow, record, billion.
- Every other feed (other official feeds and all trade press) is `big` only on the narrower list: release date, acquisition, acquires, layoffs, shuts down, cancelled, delay or delayed, earnings, financial results, new model, Switch 2, GTA VI, Steam policy, price increase, mainnet, Firedancer, Alpenglow, billion. Generic words such as launch, announces, out now and record do not make these big.

## Webhook payload

```json
{
  "type": "gaming_news_leads",
  "note": "",
  "sent_at_sast": "2026-12-01 16:30 SAST",
  "wake": "immediate",
  "big_count": 1,
  "count": 2,
  "items": [
    {"title": "...", "link": "https://...", "source": "Xbox Wire", "kind": "official", "priority": "big",
     "published_sast": "2026-12-01 16:05 SAST", "summary": "first ~280 characters"}
  ]
}
```

`wake` is `immediate` when the POST was sent because of a big item, otherwise `batch`. The raw JSON body is signed with HMAC-SHA256 and sent as `X-Hub-Signature-256: sha256=<hex>`.

## Configuration

Repository secrets (Settings, Secrets and variables, Actions):

- `WEBHOOK_URL`: where to POST.
- `WEBHOOK_SECRET`: HMAC key for the signature.

Tunables at the top of `check.py`: send window, gaps, daily big-wake cap, items per POST, max item age, noise patterns, big keyword lists. Feed fields in `feeds.json`: `name`, `url`, `kind`, `group`, and optionally `tier` (`high`), `minor_only`, `include`.

Add or remove a feed by editing `feeds.json` (`kind` is `official` or `secondary`). A new feed is baselined on its first run.

## Manual runs

Actions tab, `check-feeds`, Run workflow, with `mode`:

- `run`: normal behaviour.
- `dry`: fetch and print what would be new; no send, no state change.
- `test`: send the 2 newest non-noise official items right now, ignoring state.
- `seed`: baseline feeds that have not been seen before (mark current items seen, no send, no queue); feeds already baselined are untouched.

Locally: `MODE=dry python3 check.py`.

## Keeping it alive

GitHub disables scheduled workflows in public repos after 60 days without repository activity. State commits normally keep it active; if it ever gets disabled, re-enable it from the Actions tab.
