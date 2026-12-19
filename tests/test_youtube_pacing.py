"""Exercise the real pipeline and transcript client with offline HTTP responses."""
import time
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest
import requests

from yt_digest.__main__ import run_pipeline
from yt_digest.config import AppConfig, OpenRouterConfig
from yt_digest.models import ChannelInfo, VideoInfo


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_at", ["feed", "player"])
async def test_spaces_requests_and_stops_on_first_429(db, tmp_path, blocked_at):
    now = datetime.now(timezone.utc)
    for i in range(3):
        db.insert_channel(ChannelInfo(name=f"Channel {i}", youtube_handle=f"@channel{i}", channel_id=f"UC{i}"))
    pk = db.get_active_channels()[0]["id"]
    db.insert_video(VideoInfo(channel_pk=pk, video_id="queued00001", title="Queued", published_at=now))
    feed = f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
        <entry><yt:videoId>recent00001</yt:videoId><title>New</title>
        <published>{now.isoformat()}</published></entry></feed>"""
    elapsed = 0
    sent = []

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def rss(self, request):
        sent.append(("feed", elapsed))
        if len(sent) == 2 and blocked_at == "feed":
            return httpx.Response(429)
        return httpx.Response(200, text=feed if len(sent) == 1 else "<feed/>")

    def captions(self, request, **kwargs):
        sent.append((request.method, elapsed))
        response = requests.Response()
        response.request, response.url = request, request.url
        response.status_code = 429 if request.method == "POST" else 200
        response._content = b'"INNERTUBE_API_KEY": "fixture"'
        return response

    cfg = AppConfig(db_path=str(tmp_path / "test.db"), openrouter=OpenRouterConfig())
    with (
        patch.object(time, "sleep", advance),
        patch.object(httpx.HTTPTransport, "handle_request", rss),
        patch.object(requests.adapters.HTTPAdapter, "send", captions),
        patch("yt_digest.__main__.OpenRouterClient"),
        pytest.raises(RuntimeError),
    ):
        await run_pipeline(cfg, db, now=now)

    expected = ["feed", "feed"] if blocked_at == "feed" else ["feed"] * 3 + ["GET", "POST"]
    assert [kind for kind, _ in sent] == expected
    assert all(b[1] - a[1] >= 5 for a, b in zip(sent, sent[1:]))
    for video in ("queued00001", "recent00001"):
        row = db.get_video(video)
        assert row["processed_at"] is None and row["summarization_fail_count"] == 0
    with db._connect() as con:
        run = con.execute("SELECT * FROM runs").fetchone()
    assert run["ok"] == 0 and run["new"] == 1 and run["failed"] == 0
    assert ("429" if blocked_at == "feed" else "IpBlocked") in run["error"]
