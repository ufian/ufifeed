import json

import httpx
import pytest
from pydantic import SecretStr

from ufifeed.config import Config, Credentials
from ufifeed.digest import NEWS_TOPICS, Digests
from ufifeed.jev import TOPIC_CRITERIA, JevError, candidate_pairs, link, triage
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


def model(same, *, roundups=(), calls=None):
    """Answer like Jev; `same` maps pairs of post texts to a probability."""

    def handler(request):
        assert request.headers["authorization"] == "Bearer ts-test"
        body = json.loads(request.content)
        assert body["model"] == "jev-1.14.0"
        if calls is not None:
            calls.append(body)
        if "topic" in body["questions"]:
            noul = 0.9 if body["state"]["text"] in roundups else 0.1
            answers = {"topic": {"choice": "economy"}, "roundup": {"noul": noul}}
        else:
            first = body["state"]["post"]["text"]
            answers = {
                key: {
                    "noul": same.get(
                        frozenset((first, question["instructions"]["other_post"]["text"])), 0.01
                    )
                }
                for key, question in body["questions"].items()
            }
        return httpx.Response(200, json={"answers": answers, "usage": {"input_tokens": 100}})

    return handler


A = "central bank raised the interest rate today"
B = "interest rate raised by the central bank"
C = "central bank interest rate forecast published"
FAR = "penguins migrate across antarctic glaciers"


def test_every_news_topic_has_a_description():
    assert set(TOPIC_CRITERIA) == set(NEWS_TOPICS)


def test_only_similar_and_recent_posts_are_compared():
    rows = [
        row(1, A),
        row(2, B),
        row(3, FAR),
        row(4, A, date="2026-12-09T10:00:00+00:00"),
        row(5, A, deleted=1),
    ]
    assert candidate_pairs(rows, list(range(5))) == {0: [1]}


def test_one_stray_match_does_not_chain_stories():
    same = {(0, 1): 0.99, (2, 3): 0.99, (1, 2): 0.75}
    story = link([0, 1, 2, 3], same)
    assert story[0] == story[1] != story[2] == story[3]


async def test_posts_are_labelled_and_merged_once(enabled, credentials, store, monkeypatch):
    calls = []
    same = {frozenset((A, B)): 0.97}
    serve(monkeypatch, model(same, calls=calls))
    rows = [row(1, A), row(2, B), row(3, C), row(4, FAR)]
    result, warning = await triage(enabled, credentials, store, rows)
    assert warning is None
    assert result[0]["story"] == result[1]["story"]
    assert len({r["story"] for r in result}) == 3
    assert {r["news_topic"] for r in result} == {"economy"}
    # Four posts, and the two earlier of the three similar ones ask about later ones.
    assert len(calls) == 6
    assert store.get("last_triage")["pairs"] == 3
    await triage(enabled, credentials, store, rows)
    assert len(calls) == 6


async def test_roundups_stay_out_of_stories(enabled, credentials, store, monkeypatch):
    serve(monkeypatch, model({frozenset((A, B)): 0.99}, roundups=(B,)))
    result, _ = await triage(enabled, credentials, store, [row(1, A), row(2, B)])
    assert result[0]["story"] != result[1]["story"]


@pytest.mark.parametrize("verdict", ["yes", "no", "failed", "unavailable"])
async def test_only_unsure_pairs_go_to_the_verifier(
    enabled, credentials, store, monkeypatch, verdict
):
    if verdict != "unavailable":
        enabled.openrouter.enabled, enabled.openrouter.model = True, "vendor/small"
        enabled.openrouter.verify_model = "vendor/checker"
        credentials.openrouter_api_key = SecretStr("or-test")
    jev = model({frozenset((A, B)): 0.97, frozenset((A, C)): 0.6, frozenset((B, C)): 0.6})
    checked = []

    def handler(request):
        if request.url.host == "api.typesafe.ai":
            return jev(request)
        body = json.loads(request.content)
        assert body["model"] == "vendor/checker"
        checked.extend(json.loads(body["messages"][1]["content"]))
        if verdict == "failed":
            return httpx.Response(500)
        same = [[1, 3], [2, 3]] if verdict == "yes" else []
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps({"same": same})}}]}
        )

    serve(monkeypatch, handler)
    rows = [row(1, A), row(2, B), row(3, C)]
    result, warning = await triage(enabled, credentials, store, rows)
    assert len(checked) == (0 if verdict == "unavailable" else 2)
    merged = result[0]["story"] == result[2]["story"]
    assert merged == (verdict != "no")
    assert result[0]["story"] == result[1]["story"]
    assert bool(warning) == (verdict == "failed")


async def test_errors_are_safe_and_busy_responses_retried(enabled, credentials, store, monkeypatch):
    statuses = [529, 429]
    answer = model({})

    def handler(request):
        if statuses:
            return httpx.Response(statuses.pop(), headers={"retry-after": "1"})
        return answer(request)

    serve(monkeypatch, handler)
    assert (await triage(enabled, credentials, store, [row(1, A)]))[0][0]["news_topic"]
    serve(monkeypatch, lambda request: httpx.Response(401, json={"detail": "secret"}))
    with pytest.raises(JevError, match="^TypeSafe rejected the API key$"):
        await triage(enabled, credentials, store, [row(2, B)])
    enabled.jev.daily_call_limit = 1
    with pytest.raises(JevError, match="limit"):
        await triage(enabled, credentials, store, [row(3, C)])


@pytest.mark.parametrize("fails", [False, True])
async def test_digest_uses_jev_for_news(enabled, credentials, store, item, monkeypatch, fails):
    store.set("mode", "ai")
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")
    source = store.conn.execute("SELECT id FROM sources").fetchone()[0]
    store.upsert_live(source, {**item, "text": A})
    answer = model({})
    serve(monkeypatch, (lambda request: httpx.Response(402)) if fails else answer)
    records = []

    async def complete(ai, instructions, sent, schema):
        records.extend(sent)
        return json.dumps({"items": [{"title": "Rates", "text": "Up", "refs": [1]}]})

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    digests = Digests(enabled, credentials, store)
    assert await digests.build(item["date"], utcnow(), preview=True)
    assert records[0].get("topic_hint") == (None if fails else "economy")
    error = "TypeSafe account has insufficient credits" if fails else None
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
