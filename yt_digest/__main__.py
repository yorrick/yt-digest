# yt_digest/__main__.py
import argparse
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loguru import logger

from yt_digest.config import AppConfig, load_config
from yt_digest.db import Database
from yt_digest.fetcher import FeedRateLimited, fetch_new_videos
from yt_digest.clusterer import cluster_summaries
from yt_digest.models import VideoSummary
from yt_digest.openrouter import KeyRefused, OpenRouterClient
from yt_digest.pacing import pace_video
from yt_digest.transcripts import CaptionsBlocked, YouTubeCaptions
from yt_digest.summarizer.openrouter import OpenRouterSummarizer


def setup_logging() -> None:
    log_dir = Path("~/.yt-digest").expanduser()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "yt-digest.log"

    logger.remove()
    logger.add(sys.stderr, level="INFO")
    logger.add(log_file, level="INFO", rotation="1 day", retention=7)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="yt-digest: Daily YouTube channel monitor"
    )
    parser.add_argument(
        "--init", action="store_true", help="Initialize DB and seed channels"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print summaries to stdout; nothing is stored or delivered",
    )
    parser.add_argument("--config", default="config.yaml", help="Path to config file")
    return parser.parse_args()


MAX_AGE = timedelta(days=14)  # older videos are not news anymore: skipped (kept), never fetched
MAX_PER_RUN = 30  # bounds each run; ~65 new videos a week fit easily


async def run_pipeline(
    config: AppConfig, db: Database, dry_run: bool = False, now: datetime | None = None
) -> None:
    """Fetch new videos, summarize at most MAX_PER_RUN recent ones, and deliver them to the agent hub's outbox.

    Approved by Yorrick 2026-12-03 (plan in ~/work/data/yt-digest/plan-2026-12-03.md): captions straight from YouTube,
    no paid service; Slack posting stops, the hub reads delivered rows and tells him what matters."""
    llm = OpenRouterClient(
        model=config.openrouter.model, provider=config.openrouter.provider,
        timeout=config.openrouter.timeout,
    )
    summarizer = OpenRouterSummarizer(llm, YouTubeCaptions())
    now = now or datetime.now(timezone.utc)
    counts = {"new": 0, "skipped": 0, "summarized": 0, "failed": 0, "delivered": 0}
    run_id = 0 if dry_run else db.start_run()
    try:
        blocked = await _run(db, llm, summarizer, counts, dry_run, now)
    except Exception as exc:
        if not dry_run:
            db.finish_run(run_id, False, counts, f"{type(exc).__name__}: {exc}")
        raise
    if not dry_run:
        db.finish_run(run_id, blocked is None, counts, blocked)
    logger.info("Run done: {}", ", ".join(f"{k} {v}" for k, v in counts.items()))
    if blocked:
        raise RuntimeError(blocked)


async def _run(
    db: Database, llm: OpenRouterClient, summarizer: OpenRouterSummarizer, counts: dict[str, int],
    dry_run: bool, now: datetime,
) -> str | None:
    """One run; returns why it stopped early (YouTube blocking captions, or OpenRouter refusing the key), or None."""
    logger.info("Fetching new videos...")
    feed_error = None
    try:
        new_videos = fetch_new_videos(db)
    except FeedRateLimited as exc:
        # Keep discoveries from earlier feeds even if they age out before tomorrow.
        new_videos = exc.videos
        feed_error = str(exc)
    for video in new_videos:
        db.insert_video(video)
    counts["new"] = len(new_videos)
    logger.info("Inserted {} new videos", len(new_videos))

    if feed_error:
        logger.warning("Stopping this run: {}", feed_error)
        return feed_error

    # The age skip comes before any caption fetch, so an old backlog costs nothing.
    if not dry_run:
        counts["skipped"] = db.skip_published_before(now - MAX_AGE, "older than 14 days")
        logger.info("Skipped {} videos older than 14 days", counts["skipped"])

    cutoff = now - MAX_AGE
    pending = [
        v for v in db.get_unprocessed_videos()
        if v["summary"] is None and datetime.fromisoformat(v["published_at"]) >= cutoff
    ]  # in a dry run nothing was skipped above: the age limit still holds (Codex r1)
    pending.sort(key=lambda v: (v["published_at"], v["video_id"]), reverse=True)  # newest first
    blocked = None
    previous_start = None
    for i, video_row in enumerate(pending[:MAX_PER_RUN], 1):
        previous_start = await pace_video(previous_start)
        video_id = video_row["video_id"]
        try:
            summary = await summarizer.summarize(video_row["url"])
        except (CaptionsBlocked, KeyRefused) as exc:
            # YouTube refuses the requests themselves, or OpenRouter the key: stop for today, and do not count it
            # against the video (the run is recorded as failed, which the agent hub reports)
            blocked = str(exc)
            logger.warning("Stopping this run: {}", exc)
            break
        except Exception as exc:  # noqa: BLE001 - one video must not hold up the others
            counts["failed"] += 1
            if dry_run:
                logger.warning("Failed to summarize {}: {}", video_id, exc)
            else:
                tries = db.record_failure(video_id)
                logger.warning("Failed to summarize {} (try {}): {}", video_id, tries, exc)
            continue
        counts["summarized"] += 1
        if dry_run:
            print(f"{video_row['title']} ({video_row['url']})\n{summary}\n")
        else:
            db.store_summary(video_id, summary, summarizer.backend_name)
            logger.info("Summarized {} via {} ({}/{})", video_id, summarizer.backend_name, i, len(pending[:MAX_PER_RUN]))

    if dry_run:
        return blocked
    ready = [v for v in db.get_unprocessed_videos() if v["summary"] is not None]
    if ready:
        summaries = [
            VideoSummary(
                video_id=v["video_id"], title=v["title"], url=v["url"], summary=v["summary"],
                summarizer=v["summarizer"] or "none", channel_name=v["channel_name"],
            )
            for v in ready
        ]
        result = await cluster_summaries(summaries, llm=llm)
        topic: dict[str, str] = {}
        for cluster in result.clusters:
            for vi in cluster.video_indices:
                topic.setdefault(ready[vi]["video_id"], cluster.name)
        db.deliver([(v["video_id"], topic.get(v["video_id"], "Other")) for v in ready])
        counts["delivered"] = len(ready)
        logger.info("Delivered {} videos to the hub outbox", len(ready))
    return blocked


def main() -> None:
    setup_logging()
    args = parse_args()
    config = load_config(args.config)
    db = Database(config.db_path)

    if args.init:
        from yt_digest.init_channels import init_channels

        db.init()
        init_channels(db)
        logger.info("Database initialized and channels seeded")
        return

    db.init()
    asyncio.run(run_pipeline(config, db, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
