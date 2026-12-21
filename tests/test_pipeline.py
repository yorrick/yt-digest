# tests/test_pipeline.py
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from yt_digest.config import AppConfig, OpenRouterConfig
from yt_digest.db import Database
from yt_digest.models import ChannelInfo, ClusterGroup, ClusterResult, VideoInfo
from yt_digest.openrouter import KeyRefused
from yt_digest.transcripts import CaptionsBlocked

NOW = datetime(2026, 12, 6, 13, 0, tzinfo=timezone.utc)


def _channel(db: Database) -> int:
    db.insert_channel(ChannelInfo(name="Fireship", youtube_handle="@Fireship", channel_id="UCsBjURrPoezykLs9EqgamOA"))
    return db.get_active_channels()[0]["id"]


def _video(pk: int, vid: str, days_old: float = 1) -> VideoInfo:
    return VideoInfo(video_id=vid, channel_pk=pk, title=f"Video {vid}", published_at=NOW - timedelta(days=days_old))


def _config(tmp_path) -> AppConfig:
    return AppConfig(db_path=str(tmp_path / "test.db"), openrouter=OpenRouterConfig())


def _summarizer(side_effect=None):
    s = AsyncMock(backend_name="openrouter/deepseek/deepseek-v4.1-flash")
    s.summarize = AsyncMock(side_effect=side_effect or (lambda url: f"summary of {url[-11:]}"))
    return s


def _clusters(n: int, name: str = "AI") -> ClusterResult:
    return ClusterResult(clusters=[ClusterGroup(name=name, video_indices=list(range(n)))])


@contextmanager
def _patched(new_videos, summarizer, cluster=None):
    cluster = cluster or AsyncMock(side_effect=lambda summaries, llm: _clusters(len(summaries)))
    with patch("yt_digest.__main__.fetch_new_videos", return_value=new_videos), \
         patch("yt_digest.__main__.YouTubeCaptions"), \
         patch("yt_digest.__main__.OpenRouterClient"), \
         patch("yt_digest.__main__.OpenRouterSummarizer", return_value=summarizer), \
         patch("yt_digest.__main__.cluster_summaries", cluster):
        yield cluster


def _runs(db: Database) -> list[sqlite3.Row]:
    with db._connect() as conn:
        return conn.execute("SELECT * FROM runs ORDER BY id").fetchall()


async def _run(db, tmp_path, **kw):
    from yt_digest.__main__ import run_pipeline

    await run_pipeline(_config(tmp_path), db, now=NOW, **kw)


@pytest.fixture(autouse=True)
def video_clock():
    clock = [0.0]

    async def advance(delay):
        clock[0] += delay

    with patch("yt_digest.pacing.monotonic", lambda: clock[0]), \
         patch("yt_digest.pacing.sleep", advance):
        yield clock


@pytest.mark.asyncio
async def test_video_starts_count_processing_time_and_failures(db, tmp_path, video_clock):
    starts = []

    def attempt(url):
        starts.append(video_clock[0])
        if len(starts) == 1:
            video_clock[0] += 17
            raise RuntimeError("no captions")
        if len(starts) == 2:
            video_clock[0] += 75
        return "summary"

    pk = _channel(db)
    videos = [_video(pk, f"v{i:010d}") for i in range(4)]
    with _patched(videos, _summarizer(attempt)):
        await _run(db, tmp_path)
    assert starts == [0, 60, 135, 195]
    assert video_clock[0] == 195  # no sleep after the final video
    assert _runs(db)[0]["delivered"] == 3


@pytest.mark.asyncio
async def test_summaries_are_delivered_with_their_topic_and_the_run_is_recorded(db, tmp_path):
    pk = _channel(db)
    with _patched([_video(pk, "vid00000001"), _video(pk, "vid00000002")], _summarizer()):
        await _run(db, tmp_path)
    for vid in ("vid00000001", "vid00000002"):
        row = db.get_video(vid)
        assert row["processed_at"] is not None and row["cluster"] == "AI"
        assert row["summary"] == f"summary of {vid}"
    (run,) = _runs(db)
    assert run["ok"] == 1 and run["finished_at"] is not None
    assert (run["new"], run["summarized"], run["failed"], run["delivered"]) == (2, 2, 0, 2)


@pytest.mark.asyncio
async def test_videos_older_than_14_days_are_skipped_before_any_caption_fetch(db, tmp_path):
    pk = _channel(db)
    summarizer = _summarizer()
    with _patched([_video(pk, "old00000001", days_old=15), _video(pk, "new00000001", days_old=13)], summarizer):
        await _run(db, tmp_path)
    assert [c.args[0][-11:] for c in summarizer.summarize.call_args_list] == ["new00000001"]
    old = db.get_video("old00000001")
    assert old["skipped_at"] is not None and old["skip_reason"] == "older than 14 days"
    assert old["processed_at"] is None  # kept, never delivered
    assert _runs(db)[0]["skipped"] == 1


@pytest.mark.asyncio
async def test_at_most_30_videos_a_run_newest_first(db, tmp_path):
    pk = _channel(db)
    videos = [_video(pk, f"v{i:010d}", days_old=i / 10) for i in range(35)]  # v0000000000 is the newest
    summarizer = _summarizer()
    with _patched(videos, summarizer):
        await _run(db, tmp_path)
    done = [c.args[0][-11:] for c in summarizer.summarize.call_args_list]
    assert done == [f"v{i:010d}" for i in range(30)]
    assert len(db.get_unprocessed_videos()) == 5  # the 5 oldest wait for the next run


@pytest.mark.asyncio
async def test_a_failing_video_counts_a_try_per_run_and_is_skipped_after_three(db, tmp_path):
    pk = _channel(db)

    def flaky(url):
        if url.endswith("bad00000001"):
            raise RuntimeError("captions disabled")
        return "ok"

    with _patched([_video(pk, "bad00000001"), _video(pk, "good0000001")], _summarizer(flaky)):
        await _run(db, tmp_path)  # one failure must not raise or hold up the good video
    assert db.get_video("good0000001")["processed_at"] is not None
    assert db.get_video("bad00000001")["summarization_fail_count"] == 1
    for _ in range(2):
        with _patched([], _summarizer(flaky)):
            await _run(db, tmp_path)
    bad = db.get_video("bad00000001")
    assert bad["skipped_at"] is not None and bad["skip_reason"] == "failed 3 times"
    assert [r["failed"] for r in _runs(db)] == [1, 1, 1]
    summarizer = _summarizer(flaky)
    with _patched([], summarizer):
        await _run(db, tmp_path)
    summarizer.summarize.assert_not_called()  # given up: no fourth try


@pytest.mark.asyncio
async def test_a_youtube_block_stops_captions_counts_no_try_and_fails_the_run(db, tmp_path):
    pk = _channel(db)
    calls = []

    def blocked_after_first(url):
        calls.append(url)
        if len(calls) > 1:
            raise CaptionsBlocked("YouTube blocked caption requests (RequestBlocked)")
        return "ok"

    videos = [_video(pk, f"v{i:010d}", days_old=i) for i in range(4)]
    with _patched(videos, _summarizer(blocked_after_first)), pytest.raises(RuntimeError, match="blocked"):
        await _run(db, tmp_path)
    assert len(calls) == 2  # stopped at the block
    assert db.get_video("v0000000000")["processed_at"] is not None  # what was summarized is still delivered
    assert all(db.get_video(f"v{i:010d}")["summarization_fail_count"] == 0 for i in range(4))
    (run,) = _runs(db)
    assert run["ok"] == 0 and "blocked" in run["error"] and run["delivered"] == 1


@pytest.mark.asyncio
async def test_a_refused_key_stops_the_run_counts_no_try_and_fails_the_run(db, tmp_path):
    # 2026-12-12/13: the key hit its cap, every video burned a try and the run still said ok, so nothing alarmed
    pk = _channel(db)
    calls = []

    def refused(url):
        calls.append(url)
        raise KeyRefused("OpenRouter refused the key (403): Key limit exceeded (total limit)")

    videos = [_video(pk, f"v{i:010d}", days_old=i) for i in range(4)]
    with _patched(videos, _summarizer(refused)), pytest.raises(RuntimeError, match="refused the key"):
        await _run(db, tmp_path)
    assert len(calls) == 1  # stopped at the first refusal
    assert all(db.get_video(f"v{i:010d}")["summarization_fail_count"] == 0 for i in range(4))
    (run,) = _runs(db)
    assert run["ok"] == 0 and "refused the key" in run["error"] and run["failed"] == 0


@pytest.mark.asyncio
async def test_a_key_refused_while_grouping_keeps_the_summaries_and_fails_the_run(db, tmp_path):
    pk = _channel(db)
    cluster = AsyncMock(side_effect=KeyRefused("OpenRouter refused the key (403): Key limit exceeded"))
    with _patched([_video(pk, "v0000000001")], _summarizer(), cluster), pytest.raises(KeyRefused):
        await _run(db, tmp_path)
    video = db.get_video("v0000000001")
    assert video["summary"] is not None and video["processed_at"] is None  # kept, delivered by a later run
    assert video["summarization_fail_count"] == 0
    (run,) = _runs(db)
    assert run["ok"] == 0 and "refused the key" in run["error"] and run["finished_at"] is not None


@pytest.mark.asyncio
async def test_a_summary_stored_before_a_crash_is_delivered_without_a_new_fetch(db, tmp_path):
    pk = _channel(db)
    db.insert_video(_video(pk, "saved000001"))
    db.store_summary("saved000001", "kept summary", "openrouter/x")
    summarizer = _summarizer()
    with _patched([], summarizer):
        await _run(db, tmp_path)
    summarizer.summarize.assert_not_called()
    assert db.get_video("saved000001")["processed_at"] is not None


@pytest.mark.asyncio
async def test_a_grouping_failure_delivers_nothing_keeps_the_summaries_and_records_the_error(db, tmp_path):
    pk = _channel(db)
    cluster = AsyncMock(side_effect=RuntimeError("OpenRouter down"))
    with _patched([_video(pk, "vid00000001")], _summarizer(), cluster), pytest.raises(RuntimeError, match="down"):
        await _run(db, tmp_path)
    row = db.get_video("vid00000001")
    assert row["processed_at"] is None and row["summary"] is not None
    (run,) = _runs(db)
    assert run["ok"] == 0 and "OpenRouter down" in run["error"]


@pytest.mark.asyncio
async def test_a_video_in_two_topics_is_delivered_once_under_the_first(db, tmp_path):
    pk = _channel(db)
    cluster = AsyncMock(
        return_value=ClusterResult(
            clusters=[ClusterGroup(name="A", video_indices=[0, 1]), ClusterGroup(name="B", video_indices=[0])]
        )
    )
    with _patched([_video(pk, "vid00000001"), _video(pk, "vid00000002")], _summarizer(), cluster):
        await _run(db, tmp_path)
    assert db.get_video("vid00000001")["cluster"] == "A"
    assert _runs(db)[0]["delivered"] == 2


@pytest.mark.asyncio
async def test_dry_run_stores_and_delivers_nothing(db, tmp_path, capsys):
    pk = _channel(db)
    with _patched([_video(pk, "vid00000001")], _summarizer()):
        await _run(db, tmp_path, dry_run=True)
    row = db.get_video("vid00000001")
    assert row["summary"] is None and row["processed_at"] is None
    assert _runs(db) == []
    assert "summary of vid00000001" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_each_delivery_gets_a_rising_sequence_whatever_the_clock_says(db, tmp_path):
    # Codex r1 P1: a wall-clock cursor misses rows delivered after the clock steps back
    pk = _channel(db)
    with _patched([_video(pk, "vid00000001"), _video(pk, "vid00000002")], _summarizer()):
        await _run(db, tmp_path)
    with patch("yt_digest.db.datetime") as fake:
        fake.now.return_value = datetime(2020, 1, 1, tzinfo=timezone.utc)  # the clock went back years
        fake.fromisoformat = datetime.fromisoformat
        with _patched([_video(pk, "vid00000003")], _summarizer()):
            await _run(db, tmp_path)
    seqs = {v: db.get_video(v)["delivered_seq"] for v in ("vid00000001", "vid00000002", "vid00000003")}
    assert sorted(seqs.values()) == [1, 2, 3] and seqs["vid00000003"] == 3


@pytest.mark.asyncio
async def test_dry_run_never_summarizes_a_video_older_than_14_days(db, tmp_path):
    # Codex r1 P2: dry-run skipped nothing and summarized a 90-day-old video
    pk = _channel(db)
    summarizer = _summarizer()
    with _patched([_video(pk, "old00000001", days_old=90)], summarizer):
        await _run(db, tmp_path, dry_run=True)
    summarizer.summarize.assert_not_called()
    assert db.get_video("old00000001")["skipped_at"] is None  # and dry-run writes no skip either
