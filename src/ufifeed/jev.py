"""Categorize and merge news with Jev, a decision model that answers with probabilities.

Each post is labelled once and each pair of similar posts is judged once; both answers are
cached. Clear answers are used directly, so only the unsure pairs need a larger model.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import re
from collections.abc import Awaitable, Iterable
from datetime import timedelta

import httpx

from ufifeed.config import Config, Credentials
from ufifeed.openrouter import OpenRouterError
from ufifeed.ranking import scores
from ufifeed.store import Store
from ufifeed.timeutil import parse
from ufifeed.triage import MAX_DOUBTS, verify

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
MAX_CANDIDATES = 40
# The opening of a post is what the thresholds were measured on; longer text mostly adds cost.
TOPIC_TEXT = 300
PAIR_TEXT = 300
# Only posts that share some words and are close in time are worth asking about.
MIN_SHARED_STEMS = 3
MAX_GAP = timedelta(hours=48)
ROUNDUP = 0.7
SAME = 0.5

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
POST_QUESTIONS = {
    "topic": {
        "type": "choice",
        "instructions": (
            "What is the main topic of this post? Prefer the war or a focused topic over a "
            "country label when it is the main angle."
        ),
        "criteria": TOPIC_CRITERIA,
    },
    "roundup": {
        "type": "noul",
        "instructions": "Is this post a round-up that summarizes several separate news events?",
    },
}
SAME_QUESTION = "Does `other_post` report the same specific event as `post`?"
SAME_CRITERIA = {
    "true": (
        "Both report the same concrete event: the same incident, decision or statement, "
        "possibly in different words, languages or with new details"
    ),
    "false": (
        "They report different events, even if the theme, people, place or type of event are "
        "alike, or the events happened on different days"
    ),
}


class JevError(Exception):
    """A message safe to show and log: it never includes response bodies."""


async def request(
    client: httpx.AsyncClient, api_key: str, model: str, state: dict, questions: dict
) -> dict:
    """One request returning the answers and the billed input tokens."""
    payload = {"model": model, "state": state, "questions": questions}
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
        return {"answers": body["answers"], "tokens": int(body["usage"]["input_tokens"])}
    except JevError:
        raise
    except Exception as exc:
        raise JevError(f"TypeSafe request failed: {type(exc).__name__}") from None


def probability(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1:
        raise JevError("TypeSafe returned an invalid answer")
    return float(value)


class Session:
    """The cache, daily budget and connection shared by the requests of one digest."""

    def __init__(self, config: Config, credentials: Credentials, store: Store, client):
        self.settings, self.store, self.client = config.jev, store, client
        self.api_key = credentials.typesafe_api_key.get_secret_value()
        self.limit = asyncio.Semaphore(CONCURRENCY)
        self.requests = self.tokens = 0

    def key(self, *content: object) -> str:
        data = {"jev": 1, "model": self.settings.model, "content": content}
        return hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    async def ask(self, state: dict, questions: dict) -> dict:
        async with self.limit:
            if not self.store.reserve_ai_call(self.settings.daily_call_limit, bucket="jev"):
                raise JevError("The daily TypeSafe request limit is exhausted")
            result = await request(self.client, self.api_key, self.settings.model, state, questions)
        self.requests += 1
        self.tokens += result["tokens"]
        return result["answers"]

    async def label(self, row: dict) -> dict:
        """The topic of one post and whether it covers several events."""
        state = post(row, TOPIC_TEXT)
        key = self.key(state, POST_QUESTIONS)
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached[0]
        answers = await self.ask(state, POST_QUESTIONS)
        try:
            topic = answers["topic"]["choice"]
            roundup = answers["roundup"]["noul"]
        except (KeyError, TypeError):
            raise JevError("TypeSafe returned an invalid answer") from None
        if topic not in TOPIC_CRITERIA:
            raise JevError("TypeSafe returned an invalid answer")
        result = {"topic": topic, "roundup": probability(roundup)}
        self.store.cache_put(key, [result])
        return result

    async def compare(self, row: dict, others: dict[int, dict]) -> dict[int, float]:
        """The probability, per other post, that it reports the same event as `row`."""
        state = {"post": post(row, PAIR_TEXT)}
        result: dict[int, float] = {}
        questions, keys = {}, {}
        for number, other in others.items():
            candidate = post(other, PAIR_TEXT)
            key = self.key(state, candidate, SAME_QUESTION, SAME_CRITERIA)
            cached = self.store.cache_get(key)
            if cached is not None:
                result[number] = cached[0]["same"]
                continue
            keys[number] = key
            questions[str(number)] = {
                "type": "noul",
                "instructions": {"other_post": candidate, "question": SAME_QUESTION},
                "criteria": SAME_CRITERIA,
            }
        if questions:
            answers = await self.ask(state, questions)
            for number, key in keys.items():
                try:
                    value = answers[str(number)]["noul"]
                except (KeyError, TypeError):
                    raise JevError("TypeSafe returned an invalid answer") from None
                result[number] = probability(value)
                self.store.cache_put(key, [{"same": result[number]}])
        return result


async def together(jobs: Iterable[Awaitable]) -> list:
    """Like gather, but the first failure stops the remaining requests."""
    tasks = [asyncio.ensure_future(job) for job in jobs]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def post(row: dict, limit: int) -> dict:
    return {
        "channel": row["title"][:60],
        "published_utc": str(row["date"])[:16],
        "text": row["text"].strip()[:limit],
    }


def stems(text: str) -> set[str]:
    return {word[:5] for word in re.findall(r"\w{4,}", text.casefold()) if not word.isdigit()}


def candidate_pairs(rows: list[dict], indexes: list[int]) -> dict[int, list[int]]:
    """Later posts each post should be compared with, most shared words first."""
    words = {i: stems(rows[i]["text"][:PAIR_TEXT]) for i in indexes}
    dates = {i: parse(str(rows[i]["date"])) for i in indexes}
    found: dict[int, list[tuple[int, int]]] = {}
    for i, j in itertools.combinations(indexes, 2):
        shared = len(words[i] & words[j])
        if (
            shared >= MIN_SHARED_STEMS
            and abs(dates[i] - dates[j]) <= MAX_GAP
            # Deleted posts are never merged with retained ones.
            and bool(rows[i].get("deleted")) == bool(rows[j].get("deleted"))
        ):
            found.setdefault(i, []).append((-shared, j))
    return {i: [j for _, j in sorted(others)[:MAX_CANDIDATES]] for i, others in found.items()}


def link(indexes: list[int], same: dict[tuple[int, int], float]) -> dict[int, int]:
    """Average-linkage grouping: one stray match must not chain two stories together."""
    story = {i: i for i in indexes}
    members = {i: [i] for i in indexes}
    for (i, j), value in sorted(same.items(), key=lambda item: (-item[1], item[0])):
        if value < SAME:
            break
        a, b = story[i], story[j]
        if a == b:
            continue
        cross = [same.get((min(x, y), max(x, y)), 0.0) for x in members[a] for y in members[b]]
        if sum(cross) / len(cross) < SAME:
            continue
        for x in members.pop(b):
            story[x] = a
            members[a].append(x)
    return story


async def recheck(
    config: Config,
    credentials: Credentials,
    store: Store,
    rows: list[dict],
    same: dict[tuple[int, int], float],
) -> tuple[int, str | None]:
    """Let the OpenRouter verifier settle unsure pairs; returns how many and any warning."""
    low, high = config.jev.split_probability, config.jev.merge_probability
    unsure = sorted(
        (pair for pair, value in same.items() if low <= value < high),
        key=lambda pair: (-same[pair], pair),
    )[:MAX_DOUBTS]
    if not unsure or not (config.openrouter.enabled and config.openrouter.verify_model):
        return len(unsure), None
    shown = sorted({index for pair in unsure for index in pair})
    ref = {index: number for number, index in enumerate(shown, 1)}
    records = [
        {
            "ref": ref[i],
            "source": rows[i]["title"][:60],
            "date": str(rows[i]["date"])[:16],
            "text": rows[i]["text"].strip()[:PAIR_TEXT],
        }
        for i in shown
    ]
    checked = [[ref[i], ref[j]] for i, j in unsure]
    try:
        confirmed = await verify(config, credentials, store, records, checked)
    except OpenRouterError as exc:
        return len(unsure), f"Story recheck failed: {exc}"
    yes = {frozenset(refs) for refs in confirmed}
    for (i, j), group in zip(unsure, checked, strict=True):
        same[i, j] = 1.0 if frozenset(group) in yes else 0.0
    return len(unsure), None


async def triage(
    config: Config, credentials: Credentials, store: Store, rows: list[dict]
) -> tuple[list[dict], str | None]:
    """Annotate rows with `story` and `news_topic`, like the OpenRouter triage.

    Also returns a warning when the recheck failed and Jev's own answers were kept.
    """
    if not credentials.typesafe_api_key.get_secret_value():
        raise JevError("Put the TypeSafe API key into secrets/typesafe.key")
    score = scores(rows, "world")
    strongest = sorted(range(len(rows)), key=lambda i: (-score[i], i))
    indexes = sorted([i for i in strongest if rows[i]["text"].strip()][:MAX_POSTS])
    if not indexes:
        return rows, None
    async with httpx.AsyncClient(
        timeout=config.jev.timeout_seconds, follow_redirects=False
    ) as client:
        session = Session(config, credentials, store, client)
        labels = dict(
            zip(indexes, await together(session.label(rows[i]) for i in indexes), strict=True)
        )
        # A round-up shares its events with many posts and would pull them into one story.
        single = [i for i in indexes if labels[i]["roundup"] < ROUNDUP]
        wanted = candidate_pairs(rows, single)
        answers = await together(
            session.compare(rows[i], {j: rows[j] for j in others}) for i, others in wanted.items()
        )
    same = {
        (i, j): value
        for i, found in zip(wanted, answers, strict=True)
        for j, value in found.items()
    }
    unsure, warning = await recheck(config, credentials, store, rows, same)
    story = link(indexes, same)
    store.set(
        "last_triage",
        {
            "posts": len(indexes),
            "pairs": len(same),
            "unsure": unsure,
            "requests": session.requests,
            "input_tokens": session.tokens,
        },
    )
    result = list(rows)
    for i in indexes:
        result[i] = {**rows[i], "story": story[i], "news_topic": labels[i]["topic"]}
    return result, warning
