import os
import re

import httpx


class KeyRefused(RuntimeError):
    """OpenRouter refused the key itself, not this video: 401 (bad key), 402 (no credit) or a 403 from a key limit.
    No video can be summarized until someone fixes the key, so the run stops without counting a try against any video
    (2026-12-12/13: the AURA key hit its $120 cap and every video burned a try while each run still said ok)."""


def _refusal(response: httpx.Response) -> KeyRefused | None:
    """A KeyRefused when the response refuses the key; None for anything about the request itself."""
    code = response.status_code
    if code not in (401, 402, 403):
        return None
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        error = {}
    error = error if isinstance(error, dict) else {}
    metadata = error.get("metadata") if isinstance(error.get("metadata"), dict) else {}
    if code == 403 and not metadata.get("limit_source"):
        return None  # a 403 without a key limit (a flagged input, say) is about this video only
    message = re.sub(r"https?://\S+", "<link>", " ".join(str(error.get("message") or "").split()))[:200]
    return KeyRefused(f"OpenRouter refused the key ({code})" + (f": {message}" if message else ""))


class OpenRouterClient:
    def __init__(
        self,
        model: str = "deepseek/deepseek-v4.1-flash",
        api_key: str | None = None,
        timeout: float = 90,
        provider: str = "deepinfra",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.model = model
        self.provider = provider
        self.api_key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY")
        if not self.api_key or not self.api_key.strip():
            raise ValueError("OPENROUTER_API_KEY is not set")
        self.timeout = timeout
        self.transport = transport

    async def complete(self, instructions: str, content: str) -> str:
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            response = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": instructions},
                        {"role": "user", "content": content},
                    ],
                    "max_tokens": 2048,
                    "reasoning": {"enabled": False},
                    "provider": {"only": [self.provider], "allow_fallbacks": False},
                },
            )
            refused = _refusal(response)
            if refused:
                raise refused
            response.raise_for_status()
        try:
            payload = response.json()
            choice = payload["choices"][0]
            text = choice["message"]["content"]
            if payload.get("error") or choice["finish_reason"] != "stop":
                raise ValueError("Incomplete completion")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Empty completion")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("OpenRouter returned an invalid or incomplete completion") from exc
        return text.strip()
