"""Categorize news posts with Jev, a decision model that picks from fixed options.

Each post is labelled once and the answer is cached. Merging retellings of a story is left
to the OpenRouter triage.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Iterable

import httpx

from ufifeed.config import Config, Credentials
from ufifeed.ranking import scores
from ufifeed.store import Store

URL = "https://api.typesafe.ai/v1/systemone"
ERRORS = {
    401: "TypeSafe rejected the API key",
    402: "TypeSafe account has insufficient credits",
    429: "TypeSafe rate limit reached",
    529: "TypeSafe is overloaded",
}
RETRIED = {429, 503, 529}
ATTEMPTS = 3
CONCURRENCY = 8
# Bounds the cost of an unusually large window; the locally weakest posts are left unlabelled.
MAX_POSTS = 600
# The opening of a post is what quality was measured on; longer text mostly adds cost.
TEXT_LIMIT = 300

TOPIC_CRITERIA = {
    "russia_ukraine_war": (
        "Russia's war against Ukraine: fighting, strikes, casualties, and diplomacy directly "
        "about it"
    ),
    "russia": "Other news about Russia: politics, courts, repression, society",
    "us": "Other news about the United States: politics, courts, immigration, society",
    "economy": "Economic, business or market developments",
    "ai": "Artificial intelligence",
    "science": (
        "Research findings, scientific discoveries, advances in medicine, physics, astronomy "
        "and other sciences"
    ),
    "other": "Everything else",
}
QUESTIONS = {
    "topic": {
        "type": "choice",
        "instructions": (
            "What is the main topic of this post? Prefer the war or a focused topic over a "
            "country label when it is the main angle."
        ),
        "criteria": TOPIC_CRITERIA,
    }
}


class JevError(Exception):
    """A message safe to show and log: it never includes response bodies."""


async def request(
    client: httpx.AsyncClient, api_key: str, model: str, state: dict
) -> tuple[str, int]:
    """One request returning the chosen topic and the billed input tokens."""
    payload = {"model": model, "state": state, "questions": QUESTIONS}
    try:
        for attempt in range(1, ATTEMPTS + 1):
            response = await client.post(
                URL, headers={"Authorization": f"Bearer {api_key}"}, json=payload
            )
            if response.status_code not in RETRIED or attempt == ATTEMPTS:
                break
            try:
                delay = float(response.headers["retry-after"])
            except (KeyError, ValueError):
                delay = 2.0**attempt
            await asyncio.sleep(min(max(delay, 0), 20))
        if response.status_code != 200:
            raise JevError(
                ERRORS.get(response.status_code, f"TypeSafe returned {response.status_code}")
            )
        body = response.json()
        topic = body["answers"]["topic"]["choice"]
        if topic not in TOPIC_CRITERIA:
            raise JevError("TypeSafe returned an invalid answer")
        return topic, int(body["usage"]["input_tokens"])
    except JevError:
        raise
    except Exception as exc:
        raise JevError(f"TypeSafe request failed: {type(exc).__name__}") from None


async def together(jobs: Iterable[Awaitable]) -> list:
    """Like gather, but the first failure stops the remaining requests."""
    tasks = [asyncio.ensure_future(job) for job in jobs]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def categorize(
    config: Config, credentials: Credentials, store: Store, rows: list[dict]
) -> dict[int, str]:
    """The topic of each labelled row, by its position in `rows`."""
    api_key = credentials.typesafe_api_key.get_secret_value()
    if not api_key:
        raise JevError("Put the TypeSafe API key into secrets/typesafe.key")
    score = scores(rows, "world")
    strongest = sorted(range(len(rows)), key=lambda i: (-score[i], i))
    indexes = sorted([i for i in strongest if rows[i]["text"].strip()][:MAX_POSTS])
    if not indexes:
        return {}
    settings = config.jev
    limit = asyncio.Semaphore(CONCURRENCY)
    used = {"posts": len(indexes), "requests": 0, "input_tokens": 0}
    async with httpx.AsyncClient(
        timeout=settings.timeout_seconds, follow_redirects=False
    ) as client:

        async def label(row: dict) -> str:
            state = {
                "channel": row["title"][:60],
                "published_utc": str(row["date"])[:16],
                "text": row["text"].strip()[:TEXT_LIMIT],
            }
            content = {"model": settings.model, "state": state, "questions": QUESTIONS}
            key = hashlib.sha256(
                json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            cached = store.cache_get(key)
            if cached is not None:
                return cached[0]["topic"]
            async with limit:
                if not store.reserve_ai_call(settings.daily_call_limit, bucket="jev"):
                    raise JevError("The daily TypeSafe request limit is exhausted")
                topic, tokens = await request(client, api_key, settings.model, state)
            used["requests"] += 1
            used["input_tokens"] += tokens
            store.cache_put(key, [{"topic": topic}])
            return topic

        topics = await together(label(rows[i]) for i in indexes)
    store.set("last_categorization", used)
    return dict(zip(indexes, topics, strict=True))
