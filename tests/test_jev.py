import json

import httpx
import pytest
from pydantic import SecretStr

from ufifeed.config import Config, Credentials
from ufifeed.digest import NEWS_TOPICS, Digests
from ufifeed.jev import TOPIC_CRITERIA, JevError, categorize
from ufifeed.timeutil import utcnow


@pytest.fixture
def enabled(config, credentials, monkeypatch):
    config.ai.enabled, config.ai.provider = True, "codex"
    config.jev.enabled = True
    credentials.typesafe_api_key = SecretStr("ts-test")

    async def instant(delay):
        pass

    monkeypatch.setattr("ufifeed.jev.asyncio.sleep", instant)
    return config


CLIENT = httpx.AsyncClient


def serve(monkeypatch, handler):
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda **kwargs: CLIENT(transport=httpx.MockTransport(handler), **kwargs),
    )


def row(number, text, **extra):
    return {
        "id": number,
        "source_id": -number,
        "title": f"Wire {number}",
        "date": "2026-12-02T10:00:00+00:00",
        "text": text,
        **extra,
    }


def model(topic="economy", calls=None):
    def handler(request):
        assert request.headers["authorization"] == "Bearer ts-test"
        body = json.loads(request.content)
        assert body["model"] == "jev-1.14.0" and list(body["questions"]) == ["topic"]
        assert len(body["state"]["text"]) <= 300
        if calls is not None:
            calls.append(body)
        return httpx.Response(
            200, json={"answers": {"topic": {"choice": topic}}, "usage": {"input_tokens": 100}}
        )

    return handler


def test_every_news_topic_has_a_description():
    assert set(TOPIC_CRITERIA) == set(NEWS_TOPICS)


async def test_each_post_is_labelled_once(enabled, credentials, store, monkeypatch):
    calls = []
    serve(monkeypatch, model(calls=calls))
    rows = [row(1, "Rates went up " * 100), row(2, "  "), row(3, "Penguins")]
    assert await categorize(enabled, credentials, store, rows) == {0: "economy", 2: "economy"}
    assert store.get("last_categorization") == {"posts": 2, "requests": 2, "input_tokens": 200}
    await categorize(enabled, credentials, store, [*rows, row(4, "New post")])
    assert len(calls) == 3


async def test_errors_are_safe_and_busy_responses_retried(enabled, credentials, store, monkeypatch):
    statuses = [529, 429]
    answer = model()

    def handler(request):
        if statuses:
            return httpx.Response(statuses.pop(), headers={"retry-after": "1"})
        return answer(request)

    serve(monkeypatch, handler)
    assert await categorize(enabled, credentials, store, [row(1, "One")])
    serve(monkeypatch, model(topic="sports"))
    with pytest.raises(JevError, match="invalid answer"):
        await categorize(enabled, credentials, store, [row(2, "Two")])
    serve(monkeypatch, lambda request: httpx.Response(401, json={"detail": "secret"}))
    with pytest.raises(JevError, match="^TypeSafe rejected the API key$"):
        await categorize(enabled, credentials, store, [row(3, "Three")])
    enabled.jev.daily_call_limit = 1
    with pytest.raises(JevError, match="limit"):
        await categorize(enabled, credentials, store, [row(4, "Four")])


@pytest.mark.parametrize("broken", [None, "jev", "triage"])
async def test_jev_topics_join_the_openrouter_story_merging(
    enabled, credentials, store, item, monkeypatch, broken
):
    enabled.openrouter.enabled, enabled.openrouter.model = True, "vendor/small"
    credentials.openrouter_api_key = SecretStr("or-test")
    store.set("mode", "ai")
    store.sync_folder(
        [{"id": -1000000000123, "title": "Wire A"}, {"id": -1000000000456, "title": "Wire B"}],
        item["date"],
    )
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")
    store.upsert_live(-1000000000123, {**item, "text": "Rates went up"})
    store.upsert_live(-1000000000456, {**item, "text": "The regulator tightened policy"})
    answer = model()

    def handler(request):
        if request.url.host == "api.typesafe.ai":
            return httpx.Response(402) if broken == "jev" else answer(request)
        if broken == "triage":
            return httpx.Response(402)
        content = '{"stories":[{"topic":"us","refs":[1,2]}]}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    serve(monkeypatch, handler)
    records = []

    async def complete(ai, instructions, sent, schema):
        records.extend(sent)
        return json.dumps({"items": [{"title": "Rates", "text": "Up", "refs": [1]}]})

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    digests = Digests(enabled, credentials, store)
    assert await digests.build(item["date"], utcnow(), preview=True)
    # Merged into one record unless triage failed.
    assert len(records) == (2 if broken == "triage" else 1)
    assert records[0]["topic_hint"] == ("us" if broken == "jev" else "economy")
    error = {
        None: None,
        "jev": "TypeSafe account has insufficient credits",
        "triage": "OpenRouter account has insufficient credits",
    }[broken]
    assert store.get("triage_error") == error


def test_jev_needs_ai_mode_and_reads_its_key_file(config, tmp_path, monkeypatch):
    data = config.model_dump()
    data["jev"]["enabled"] = True
    with pytest.raises(ValueError, match="enable ai"):
        Config.model_validate(data)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    path = tmp_path / "credentials.json"
    path.write_text('{"api_id": 1, "api_hash": "h", "bot_token": "t"}')
    (tmp_path / "typesafe.key").write_text("ts-test\n")
    assert Credentials.load(path).typesafe_api_key.get_secret_value() == "ts-test"
