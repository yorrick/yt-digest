import json

import httpx
import pytest

from yt_digest.openrouter import KeyRefused, OpenRouterClient


@pytest.mark.asyncio
async def test_completion_uses_deepseek_and_keeps_instructions_separate():
    def handler(request):
        assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        assert body["model"] == "deepseek/deepseek-v4.1-flash"
        assert body["messages"] == [
            {"role": "system", "content": "Summarize only the supplied text."},
            {"role": "user", "content": "Full transcript"},
        ]
        assert body["provider"]["allow_fallbacks"] is False
        assert body["provider"]["only"] == ["deepinfra"]
        assert body["max_tokens"] == 2048
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": " A real summary. "}}
        ]})

    client = OpenRouterClient(api_key="test-key", transport=httpx.MockTransport(handler))
    assert await client.complete("Summarize only the supplied text.", "Full transcript") == "A real summary."


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"choices": []},
    {"choices": [{"finish_reason": "stop", "message": {"content": " "}}]},
    {"choices": [{"finish_reason": "length", "message": {"content": "Cut off"}}]},
    {"error": {"message": "provider failed"}},
    {"choices": [{"finish_reason": "stop", "message": {"content": None}}]},
])
async def test_invalid_completion_fails_visibly(payload):
    client = OpenRouterClient(api_key="test-key", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)))
    with pytest.raises(RuntimeError):
        await client.complete("Summarize", "Transcript")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_http_errors_are_not_summaries(status):
    client = OpenRouterClient(api_key="test-key", transport=httpx.MockTransport(
        lambda request: httpx.Response(status)))
    with pytest.raises(httpx.HTTPStatusError):
        await client.complete("Summarize", "Transcript")


# The 403 OpenRouter returned on 2026-12-13, when the AURA key hit its $120 cap (~/work/data/yt-digest/).
KEY_LIMIT_403 = {"error": {
    "message": "Key limit exceeded (total limit). Manage it using https://openrouter.ai/workspaces/default/keys/1f9b "
               "$120.10 of $120.00 used; does not reset. Limit: Per-API key limit.",
    "code": 403,
    "metadata": {"limit_source": "openrouter_key_limit", "remedy_hint": "Raise or remove this API key's usage limit"},
}}


@pytest.mark.asyncio
@pytest.mark.parametrize("status, payload, words", [
    (403, KEY_LIMIT_403, "Key limit exceeded"),
    (402, {"error": {"message": "Insufficient credits", "code": 402}}, "Insufficient credits"),
    (401, None, "401"),
])
async def test_a_refused_key_raises_key_refused(status, payload, words):
    client = OpenRouterClient(api_key="test-key", transport=httpx.MockTransport(
        lambda request: httpx.Response(status, json=payload) if payload else httpx.Response(status)))
    with pytest.raises(KeyRefused, match=words) as caught:
        await client.complete("Summarize", "Transcript")
    assert "https://" not in str(caught.value)  # the key's management link stays out of logs and the hub


@pytest.mark.asyncio
async def test_a_403_about_the_input_is_an_ordinary_failure():
    flagged = {"error": {"message": "Input flagged", "code": 403, "metadata": {"reasons": ["x"], "flagged_input": "y"}}}
    client = OpenRouterClient(api_key="test-key", transport=httpx.MockTransport(
        lambda request: httpx.Response(403, json=flagged)))
    with pytest.raises(httpx.HTTPStatusError):
        await client.complete("Summarize", "Transcript")


def test_missing_key_fails_before_network(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        OpenRouterClient()
