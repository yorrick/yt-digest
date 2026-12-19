import asyncio
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from youtube_transcript_api import RequestBlocked, YouTubeTranscriptApi

from yt_digest.pacing import pace_youtube

TIMEOUT_S = 30  # per HTTP request; the library sets none, so one stalled video held up the run (Codex r1)


class CaptionsBlocked(RuntimeError):
    """YouTube refused the request itself (not this video): stop fetching for the rest of the run."""


class _TimeoutSession(requests.Session):
    def send(self, request, **kwargs):
        pace_youtube(request)
        return super().send(request, **kwargs)

    def request(self, method, url, *args, **kwargs):  # type: ignore[override]
        kwargs.setdefault("timeout", TIMEOUT_S)
        return super().request(method, url, *args, **kwargs)


class YouTubeCaptions:
    """English captions straight from YouTube with youtube-transcript-api: no paid service.

    Witnessed 2026-12-03/04 (~/work/data/yt-digest/captions-exp): 25 of 25 fetches on the Ubuntu machine over four
    rounds three hours apart, 24 of 25 on the Mac (one RequestBlocked that cleared by the next round)."""

    def __init__(self, api: Any = None):
        self.api = api if api is not None else YouTubeTranscriptApi(http_client=_TimeoutSession())

    async def fetch(self, video_url: str) -> str:
        # VideoInfo constructs canonical watch URLs from RSS video IDs.
        url = urlsplit(video_url)
        video_id = parse_qs(url.query).get("v", [""])[0]
        if url.hostname not in {"youtube.com", "www.youtube.com"} or not re.fullmatch(r"[\w-]{11}", video_id):
            raise ValueError("Expected a YouTube watch URL with an 11-character video ID")
        try:
            snippets = await asyncio.to_thread(self.api.fetch, video_id, languages=["en"])
        except RequestBlocked as exc:  # IpBlocked is a RequestBlocked too
            raise CaptionsBlocked(f"YouTube blocked caption requests ({type(exc).__name__})") from exc
        text = " ".join(s.text.strip() for s in snippets if s.text.strip()).strip()
        if not text:
            raise RuntimeError("YouTube returned no usable English captions")
        return text
