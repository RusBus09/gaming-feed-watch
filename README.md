# gaming-feed-watch

A tiny poller that watches official gaming news feeds (RSS and Atom) and sends new items to a webhook in small batches. Standard library Python only, run by a scheduled GitHub Actions workflow. State is committed back to this repo as `state.json`.

## Enabling the schedule (one-time)

The workflow file lives at `workflow-template/check.yml` because the tool that created this repo could not write to `.github/workflows/`. To switch the poller on, move it: open `workflow-template/check.yml` on GitHub, click the pencil (Edit), change the file path to `.github/workflows/check.yml`, and commit. Scheduled runs start within about 15 minutes.

## How it works

1. Every 15 minutes (`.github/workflows/check.yml`, once enabled, cron `*/15 * * * *`) the workflow runs `check.py`.
2. `check.py` fetches every feed in `feeds.json` and keeps a hash of each item it has seen in `state.json`, so each item is handled once.
3. The first time a feed is checked, all of its existing items are marked as seen and nothing is sent (no backlog).
4. New items are filtered for obvious noise (store sales and deals, maintenance and downtime notices, hotfix or minor or version-number-only patch posts, buybacks, guides, reviews, podcasts). Titles mentioning a season, expansion, DLC, launch, reveal or roadmap are always kept. Items published more than 48 hours ago are ignored.
5. Surviving items go into a pending queue. A POST is sent only between 07:00 and 22:00 SAST (UTC+2), any day of the week:
   - at most one POST per 30 minutes, at most 15 items per POST, official sources first, newest first;
   - if only trade-press (`"kind": "secondary"`) items are queued, at most one POST every 2 hours;
   - anything found overnight waits and goes out in the first run after 07:00 SAST;
   - queued items older than 36 hours are dropped;
   - if the poller has not run for over 3 hours (for example the schedule was paused), it re-baselines instead of sending a backlog.

GitHub can delay scheduled runs by several minutes, sometimes more. That is acceptable for this use.

## Webhook payload

```json
{
  "type": "gaming_news_leads",
  "note": "",
  "sent_at_sast": "2026-12-01 16:30 SAST",
  "count": 2,
  "items": [
    {"title": "...", "link": "https://...", "source": "Xbox Wire", "kind": "official",
     "published_sast": "2026-12-01 16:05 SAST", "summary": "first ~280 characters"}
  ]
}
```

The raw JSON body is signed with HMAC-SHA256 and sent as `X-Hub-Signature-256: sha256=<hex>`.

## Configuration

Repository secrets (Settings, Secrets and variables, Actions):

- `WEBHOOK_URL`: where to POST.
- `WEBHOOK_SECRET`: HMAC key for the signature.

Tunables at the top of `check.py`: send window, gaps, items per POST, max item age, noise patterns.

Add or remove a feed by editing `feeds.json` (`kind` is `official` or `secondary`). A new feed is baselined on its first run.

## Manual runs

Actions tab, `check-feeds`, Run workflow, with `mode`:

- `run`: normal behaviour.
- `dry`: fetch and print what would be new; no send, no state change.
- `test`: send the 2 newest non-noise official items right now, ignoring state.

Locally: `MODE=dry python3 check.py`.

## Keeping it alive

GitHub disables scheduled workflows in public repos after 60 days without repository activity. State commits normally keep it active; if it ever gets disabled, re-enable it from the Actions tab.
