"""Optional inexpensive backend for simple text tasks."""

from __future__ import annotations

import json

import httpx

from ufifeed.config import OpenRouter

URL = "https://openrouter.ai/api/v1/chat/completions"
ERRORS = {
    401: "OpenRouter rejected the API key",
    402: "OpenRouter account has insufficient credits",
    404: "No OpenRouter provider serves this model under the configured data policy",
    429: "OpenRouter rate limit reached",
}


class OpenRouterError(Exception):
    """A message safe to show and log: it never includes response bodies."""


async def complete(
    settings: OpenRouter, api_key: str, instructions: str, records: list[dict], schema: dict
) -> str:
    if not api_key:
        raise OpenRouterError("Set the OpenRouter API key with: ufifeed openrouter-key")
    # Not every model enforces response schemas, so the schema is also part of the prompt.
    system = f"{instructions}\nThe JSON must match this schema: {json.dumps(schema)}"
    payload = {
        "model": settings.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(records, ensure_ascii=False)},
        ],
        # Reasoning tokens count too: too small a limit cuts the answer off.
        "max_tokens": 16000,
        "response_format": {"type": "json_object"},
    }
    if settings.reasoning_effort:
        payload["reasoning"] = {"effort": settings.reasoning_effort}
    if settings.deny_data_collection:
        payload["provider"] = {"data_collection": "deny"}
    try:
        async with httpx.AsyncClient(
            timeout=settings.timeout_seconds, follow_redirects=False
        ) as client:
            response = await client.post(
                URL, headers={"Authorization": f"Bearer {api_key}"}, json=payload
            )
        if response.status_code != 200:
            raise OpenRouterError(
                ERRORS.get(response.status_code, f"OpenRouter returned {response.status_code}")
            )
        content = response.json()["choices"][0]["message"]["content"]
        # Some models wrap the object in a Markdown fence despite the response format.
        return content[content.index("{") : content.rindex("}") + 1]
    except OpenRouterError:
        raise
    except Exception as exc:
        raise OpenRouterError(f"OpenRouter request failed: {type(exc).__name__}") from None
