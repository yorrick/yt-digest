import pytest
from youtube_transcript_api import IpBlocked, RequestBlocked, TranscriptsDisabled

from yt_digest.transcripts import CaptionsBlocked, YouTubeCaptions


class Snippet:
    def __init__(self, text: str):
        self.text = text


class FakeApi:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def fetch(self, video_id, languages):
        self.calls.append((video_id, languages))
        if self.error:
            raise self.error
        return self.result


@pytest.mark.asyncio
async def test_fetch_joins_english_caption_snippets():
    api = FakeApi([Snippet(" Hello "), Snippet("world"), Snippet("")])
    text = await YouTubeCaptions(api=api).fetch("https://www.youtube.com/watch?v=R1ObuFuCFZs")
    assert text == "Hello world"
    assert api.calls == [("R1ObuFuCFZs", ["en"])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    ["https://evil.example/watch?v=R1ObuFuCFZs", "https://www.youtube.com/watch?v=short", "not a url"],
)
async def test_fetch_refuses_anything_but_a_watch_url(url):
    api = FakeApi([Snippet("x")])
    with pytest.raises(ValueError):
        await YouTubeCaptions(api=api).fetch(url)
    assert api.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RequestBlocked("R1ObuFuCFZs"), IpBlocked("R1ObuFuCFZs")])
async def test_a_youtube_block_is_its_own_error(error):
    with pytest.raises(CaptionsBlocked):
        await YouTubeCaptions(api=FakeApi(error=error)).fetch("https://www.youtube.com/watch?v=R1ObuFuCFZs")


@pytest.mark.asyncio
async def test_missing_captions_are_an_ordinary_failure():
    with pytest.raises(TranscriptsDisabled):
        await YouTubeCaptions(api=FakeApi(error=TranscriptsDisabled("R1ObuFuCFZs"))).fetch(
            "https://www.youtube.com/watch?v=R1ObuFuCFZs"
        )


@pytest.mark.asyncio
async def test_empty_captions_are_a_failure_not_an_empty_summary():
    with pytest.raises(RuntimeError, match="no usable"):
        await YouTubeCaptions(api=FakeApi([Snippet("  ")])).fetch("https://www.youtube.com/watch?v=R1ObuFuCFZs")


def test_every_caption_request_has_a_timeout():
    # Codex r1 P2: requests without a timeout let one stalled video hold up the whole run
    from yt_digest.transcripts import TIMEOUT_S, YouTubeCaptions

    session = YouTubeCaptions().api._fetcher._http_client
    seen = {}

    def fake_request(self, method, url, **kw):
        seen.update(kw)
        raise RuntimeError("stop")

    import requests

    original = requests.Session.request
    requests.Session.request = fake_request
    try:
        with pytest.raises(RuntimeError):
            session.get("https://www.youtube.com/watch?v=R1ObuFuCFZs")
    finally:
        requests.Session.request = original
    assert seen.get("timeout") == TIMEOUT_S
