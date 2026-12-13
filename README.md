# yt-digest

Monitors YouTube channel RSS feeds, downloads English captions straight from YouTube (youtube-transcript-api, no paid service), and uses DeepSeek V4.1 Flash through OpenRouter to summarize and group videos. Summaries go to an outbox in its database, which the agent hub reads; nothing is posted to Slack anymore.

Each video gets a viewing preview: three short sentences, up to 65 words, covering the topic, a concrete detail, and what the viewer can learn. The goal is to quickly decide which videos to watch.

## Setup

```fish
uv sync --all-extras --frozen
```

The daily service sources `~/.ssh/openrouter-yorrick.sh` (Yorrick's own OpenRouter key; AURA's key must not be used here), which must export `OPENROUTER_API_KEY`. Restrict it to the account owner with `chmod 600`. Never commit credentials.

```fish
uv run python -m yt_digest --init
./scripts/run-digest.sh --dry-run
```

`--dry-run` prints summaries and stores none of them; it still inserts newly found videos and calls OpenRouter. For isolated QA, pass `--config` pointing at a config with a copied database.

## Configuration

`config.yaml` selects the OpenRouter model and request timeout, and the database path. Channels live in SQLite, with initial channels defined in `yt_digest/init_channels.py`.

Captions come from YouTube's own caption track, English only, through youtube-transcript-api. On 2026-12-03/04 it fetched 25 of 25 test videos on the Ubuntu machine over four rounds three hours apart (24 of 25 on a Mac, one block that cleared by the next round). The summary model is explicitly `deepseek/deepseek-v4.1-flash`, served by DeepInfra with OpenRouter provider failover disabled; the same model groups summaries by topic.

## Each run

1. New videos from the channels' RSS feeds are inserted.
2. Pending videos published more than 14 days ago are skipped (kept, never deleted): they are not news anymore, and skipping them comes before any caption fetch.
3. At most 30 pending videos, newest first, get captions and a summary. A failed caption or summary counts one try; the third skips the video in the same statement. Each caption request times out after 30 s. If YouTube blocks the requests themselves, captions stop for the rest of the run, no try is counted, and the run ends unsuccessfully.
4. Summarized videos are grouped by topic and delivered in one transaction: `processed_at`, `cluster` and `delivered_seq` (a number that only rises, one per video) are set together. The agent hub reads rows with `delivered_seq` above its cursor over ssh, read-only; rows are never deleted.
5. A row in `runs` records each run's counts, whether it succeeded, and its error, so the hub can tell a failing or dead job.

Full transcripts are sent without silent truncation; a transcript above 500,000 characters counts as a failed try.

## Ubuntu deployment

The app runs on `ssh ubuntu-desktop` in `~/work/yt-digest`; its database is `~/.yt-digest/data.db`. Install the service after placing the credential script on that host:

```fish
chmod +x scripts/run-digest.sh
mkdir -p ~/.config/systemd/user
cp deploy/yt-digest.service ~/.config/systemd/user/yt-digest.service
systemctl --user daemon-reload
systemctl --user enable --now yt-digest.timer
systemctl --user list-timers yt-digest.timer
```

Keep the existing daily timer. The service pulls its checked-out branch using `git pull --ff-only` before each run. If deploying a reviewed PR branch before merge, keep it tracking that remote branch; after the PR is merged, explicitly return the checkout to `main`:

```fish
cd ~/work/yt-digest
git switch main
git pull --ff-only
```

Logs are in `journalctl --user -u yt-digest.service` and `~/.yt-digest/yt-digest.log`. The one-hour service timeout is far above a capped run. Check that a run is inactive before changing its checkout.

## Testing

```fish
uv run pytest -q
```
