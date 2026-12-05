# yt_digest/db.py
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from yt_digest.models import ChannelInfo, VideoInfo

MAX_SUMMARIZATION_ATTEMPTS = 3
# A video whose captions or summary failed this many times is skipped (kept, never deleted), so a video that keeps
# failing cannot hold up new ones (approved plan, 2026-12-03). A YouTube block is not counted: it is not the video's
# fault (pipeline).


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def init(self) -> None:
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    youtube_handle TEXT UNIQUE NOT NULL,
                    channel_id TEXT NOT NULL,
                    rss_url TEXT NOT NULL,
                    active BOOLEAN NOT NULL DEFAULT 1,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS videos (
                    video_id TEXT PRIMARY KEY,
                    channel_pk INTEGER NOT NULL REFERENCES channels(id),
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    published_at TIMESTAMP NOT NULL,
                    summary TEXT,
                    cluster TEXT,
                    summarizer TEXT,
                    processed_at TIMESTAMP
                );
            """)
            # Migration: add summarization_fail_count if missing
            try:
                conn.execute(
                    "ALTER TABLE videos ADD COLUMN summarization_fail_count INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass  # column already exists
            # Skipped videos are kept, never deleted: too old to be news, or failed too many times.
            # delivered_seq: a number that only rises, one per delivered video; the hub's cursor (a wall-clock
            # timestamp can step back and hide a delivery behind the cursor for good, Codex r1)
            for column in ("skipped_at TIMESTAMP", "skip_reason TEXT", "delivered_seq INTEGER"):
                try:
                    conn.execute(f"ALTER TABLE videos ADD COLUMN {column}")
                except sqlite3.OperationalError:
                    pass  # column already exists
            # One row per run, read by the agent hub (over ssh, read-only) to tell a dead or failing job.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TIMESTAMP NOT NULL,
                    finished_at TIMESTAMP,
                    ok BOOLEAN,
                    new INTEGER NOT NULL DEFAULT 0,
                    skipped INTEGER NOT NULL DEFAULT 0,
                    summarized INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    error TEXT
                )
            """)

    def insert_channel(self, channel: ChannelInfo) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO channels (name, youtube_handle, channel_id, rss_url, active) VALUES (?, ?, ?, ?, ?)",
                (
                    channel.name,
                    channel.youtube_handle,
                    channel.channel_id,
                    channel.rss_url,
                    channel.active,
                ),
            )

    def get_active_channels(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM channels WHERE active = 1").fetchall()

    def video_exists(self, video_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM videos WHERE video_id = ?", (video_id,)
            ).fetchone()
            return row is not None

    def insert_video(self, video: VideoInfo) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, channel_pk, title, url, published_at) VALUES (?, ?, ?, ?, ?)",
                (
                    video.video_id,
                    video.channel_pk,
                    video.title,
                    video.url,
                    video.published_at.isoformat(),
                ),
            )

    def get_video(self, video_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM videos WHERE video_id = ?", (video_id,)
            ).fetchone()

    def increment_fail_count(self, video_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE videos SET summarization_fail_count = summarization_fail_count + 1 WHERE video_id = ?",
                (video_id,),
            )

    def get_unprocessed_videos(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                """SELECT v.*, c.name as channel_name
                   FROM videos v JOIN channels c ON v.channel_pk = c.id
                   WHERE v.processed_at IS NULL AND v.skipped_at IS NULL
                   ORDER BY v.published_at, v.video_id""",
            ).fetchall()

    def get_exhausted_videos(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                """SELECT v.*, c.name as channel_name
                   FROM videos v JOIN channels c ON v.channel_pk = c.id
                   WHERE v.processed_at IS NULL
                   AND v.summarization_fail_count >= ?""",
                (MAX_SUMMARIZATION_ATTEMPTS,),
            ).fetchall()

    def store_summary(self, video_id: str, summary: str, summarizer: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE videos SET summary = ?, summarizer = ? WHERE video_id = ?",
                (summary, summarizer, video_id),
            )

    def mark_processed(self, video_ids: list[str], cluster: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.executemany(
                "UPDATE videos SET processed_at = ?, cluster = ? WHERE video_id = ?",
                [(now, cluster, vid) for vid in video_ids],
            )

    def deliver(self, clusters: list[tuple[str, str]]) -> None:
        """Hand summarized videos to the agent hub in one transaction: processed_at, topic and a delivered_seq that
        only rises. The hub reads rows with delivered_seq above its cursor (over ssh, read-only); rows are never
        deleted."""
        now = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            seq = conn.execute("SELECT COALESCE(MAX(delivered_seq), 0) FROM videos").fetchone()[0]
            for vid, cluster in clusters:
                cur = conn.execute(
                    "UPDATE videos SET processed_at = ?, cluster = ?, delivered_seq = ? "
                    "WHERE video_id = ? AND processed_at IS NULL",
                    (now, cluster, seq + 1, vid),
                )
                seq += cur.rowcount
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def skip_published_before(self, cutoff: datetime, reason: str) -> int:
        """Mark pending videos published before `cutoff` as skipped (kept, not deleted); returns how many."""
        old = [
            v["video_id"]
            for v in self.get_unprocessed_videos()
            if datetime.fromisoformat(v["published_at"]) < cutoff
        ]
        self._skip(old, reason)
        return len(old)

    def record_failure(self, video_id: str) -> int:
        """Count one failed caption or summary attempt; at MAX_SUMMARIZATION_ATTEMPTS the video is skipped in the
        same statement (two commits let a crash between them allow a fourth try, Codex r1). Returns the new count."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """UPDATE videos SET summarization_fail_count = summarization_fail_count + 1,
                       skipped_at = CASE WHEN summarization_fail_count + 1 >= ?1 THEN ?2 ELSE skipped_at END,
                       skip_reason = CASE WHEN summarization_fail_count + 1 >= ?1
                           THEN 'failed ' || (summarization_fail_count + 1) || ' times' ELSE skip_reason END
                   WHERE video_id = ?3
                   RETURNING summarization_fail_count""",
                (MAX_SUMMARIZATION_ATTEMPTS, now, video_id),
            ).fetchone()
        return int(row[0]) if row else 0

    def _skip(self, video_ids: list[str], reason: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.executemany(
                "UPDATE videos SET skipped_at = ?, skip_reason = ? WHERE video_id = ? AND processed_at IS NULL",
                [(now, reason, vid) for vid in video_ids],
            )

    def start_run(self) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs (started_at) VALUES (?)", (datetime.now(timezone.utc).isoformat(),)
            )
            return int(cur.lastrowid or 0)

    def finish_run(self, run_id: int, ok: bool, counts: dict[str, int], error: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE runs SET finished_at = ?, ok = ?, new = ?, skipped = ?, summarized = ?, failed = ?,
                   delivered = ?, error = ? WHERE id = ?""",
                (
                    datetime.now(timezone.utc).isoformat(),
                    ok,
                    counts.get("new", 0),
                    counts.get("skipped", 0),
                    counts.get("summarized", 0),
                    counts.get("failed", 0),
                    counts.get("delivered", 0),
                    (error or "")[:500] or None,
                    run_id,
                ),
            )
