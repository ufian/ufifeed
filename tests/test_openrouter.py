import json

import httpx
import pytest
from pydantic import SecretStr

from ufifeed.codex_provider import CodexError
from ufifeed.config import Config
from ufifeed.digest import DigestError, Digests
from ufifeed.timeutil import utcnow

CHANNELS = (-1000000000123, -1000000000456)
GROUP = -42


@pytest.fixture
def setup(store, config, credentials, item):
    config.ai.enabled, config.ai.provider = True, "codex"
    config.openrouter.enabled, config.openrouter.model = True, "vendor/small"
    credentials.openrouter_api_key = SecretStr("or-test")
    store.set("mode", "ai")
    store.sync_folder(
        [
            {"id": CHANNELS[0], "title": "Wire A"},
            {"id": CHANNELS[1], "title": "Wire B"},
            {"id": GROUP, "title": "Chat", "kind": "group", "peer_type": "chat"},
        ],
        item["date"],
    )
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")
    store.upsert_live(CHANNELS[0], {**item, "text": "Rates went up"})
    store.upsert_live(CHANNELS[1], {**item, "text": "The regulator tightened policy"})
    store.upsert_live(GROUP, {**item, "text": "Shall we meet on Friday?"})
    return Digests(config, credentials, store, None)


def serve(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(
        "ufifeed.openrouter.httpx.AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs),
    )


def reply(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def codex(monkeypatch):
    calls = []

    async def complete(ai, instructions, records, schema):
        calls.append(records)
        refs = records[0].get("refs", [records[0].get("ref")])
        return json.dumps({"items": [{"title": "News", "text": "Rates", "refs": refs}]})

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    return calls


async def test_triage_merges_news_and_groups_use_openrouter(setup, item, monkeypatch):
    requests = []

    def handler(request):
        assert request.headers["authorization"] == "Bearer or-test"
        body = json.loads(request.content)
        assert body["model"] == "vendor/small"
        assert body["provider"] == {"data_collection": "deny"}
        assert body["reasoning"] == {"effort": "low"}
        requests.append(body)
        if "into stories" in body["messages"][0]["content"]:
            posts = json.loads(body["messages"][1]["content"])
            assert all(post["date"] == item["date"].isoformat()[:16] for post in posts)
            return reply('{"stories":[{"topic":"economy","refs":[1,2,77]}]}')
        # Oversized output and a Markdown fence are tolerated.
        summary = {"items": [{"title": "T" * 300, "text": "Friday " * 200, "refs": [1]}]}
        return reply("```json\n" + json.dumps(summary) + "\n```")

    serve(monkeypatch, handler)
    calls = codex(monkeypatch)
    parts = await setup.build(item["date"], utcnow(), preview=True)
    assert len(requests) == 2 and len(calls) == 1
    (record,) = calls[0]
    assert record["topic_hint"] == "economy" and len(record["refs"]) == 2
    assert record["also_reported_by"]
    assert any("Friday" in part for part in parts)
    await setup.build(item["date"], utcnow(), preview=True)
    assert len(requests) == 2 and len(calls) == 1
    usage = dict(tuple(r) for r in setup.store.conn.execute("SELECT day,calls FROM ai_usage"))
    assert sorted(usage.values()) == [1, 2]


async def test_failed_triage_keeps_the_digest_on_local_ranking(setup, item, monkeypatch):
    setup.config.openrouter.tasks = ["triage"]
    serve(monkeypatch, lambda request: httpx.Response(402, json={"error": "secret body"}))
    calls = codex(monkeypatch)
    assert await setup.build(item["date"], utcnow(), preview=True)
    assert len(calls) == 2
    assert setup.store.get("triage_error") == "OpenRouter account has insufficient credits"


async def test_failed_summary_does_not_fall_back_to_the_main_provider(setup, item, monkeypatch):
    setup.config.openrouter.tasks = ["world"]
    serve(monkeypatch, lambda request: reply('{"items":[{"text":"x","refs":[999]}]}'))
    calls = codex(monkeypatch)
    with pytest.raises(DigestError):
        await setup.build(item["date"], utcnow(), preview=True)
    assert not calls


def broken_codex(monkeypatch):
    async def complete(ai, instructions, records, schema):
        raise CodexError("Codex exited with status 1; check CLI login status")

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)


def summarizer(request):
    records = json.loads(json.loads(request.content)["messages"][1]["content"])
    ref = records[0].get("refs", [records[0].get("ref")])[0]
    return reply(json.dumps({"items": [{"title": "Fallback", "text": "Rates", "refs": [ref]}]}))


async def test_summary_falls_back_when_the_main_provider_fails(setup, item, monkeypatch):
    setup.config.openrouter.tasks, setup.config.openrouter.fallback = ["groups"], True
    serve(monkeypatch, summarizer)
    broken_codex(monkeypatch)
    parts = await setup.build(item["date"], utcnow(), preview=True)
    assert "Fallback" in "".join(parts)
    assert setup.store.get("summary_fallback").startswith("Codex exited")

    # A recovered main provider is used again and clears the notice.
    calls = codex(monkeypatch)
    assert "News" in "".join(await setup.build(item["date"], utcnow(), preview=True))
    assert calls and setup.store.get("summary_fallback") is None


async def test_both_providers_failing_reports_both_reasons(setup, item, monkeypatch):
    setup.config.openrouter.tasks, setup.config.openrouter.fallback = ["groups"], True
    serve(monkeypatch, lambda request: httpx.Response(402, json={"error": "secret body"}))
    broken_codex(monkeypatch)
    with pytest.raises(DigestError, match="Codex exited.*insufficient credits") as caught:
        await setup.build(item["date"], utcnow(), preview=True)
    assert "secret" not in str(caught.value)


def test_openrouter_requires_a_model_and_ai_mode(config):
    data = config.model_dump()
    data["openrouter"].update(enabled=True, model="vendor/small")
    with pytest.raises(ValueError, match="enable ai"):
        Config.model_validate(data)
    data["ai"].update(enabled=True, provider="codex")
    data["openrouter"]["model"] = ""
    with pytest.raises(ValueError, match="openrouter.model"):
        Config.model_validate(data)


def test_key_is_saved_privately_without_touching_other_credentials(tmp_path, monkeypatch):
    from ufifeed.cli import openrouter_key

    path = tmp_path / "credentials.json"
    path.write_text('{"api_id": 1, "bot_token": "keep"}')
    monkeypatch.setattr("getpass.getpass", lambda prompt: " or-test ")
    openrouter_key(path)
    assert json.loads(path.read_text()) == {
        "api_id": 1,
        "bot_token": "keep",
        "openrouter_api_key": "or-test",
    }
    assert path.stat().st_mode & 0o777 == 0o600


def test_key_can_come_from_its_own_file(tmp_path, monkeypatch):
    from ufifeed.config import Credentials

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = tmp_path / "credentials.json"
    path.write_text('{"api_id": 1, "api_hash": "h", "bot_token": "t"}')
    assert not Credentials.load(path).openrouter_api_key.get_secret_value()
    (tmp_path / "openrouter.key").write_text("or-test\n")
    assert Credentials.load(path).openrouter_api_key.get_secret_value() == "or-test"


async def test_a_story_lumping_many_posts_together_is_ignored(setup, monkeypatch):
    from ufifeed.digest import NEWS_TOPICS
    from ufifeed.triage import triage

    rows = [
        {"id": i, "source_id": -1, "title": "Wire", "date": "2026-12-02", "text": f"Post {i}"}
        for i in range(1, 15)
    ]
    stories = [{"topic": "us", "refs": list(range(1, 12))}, {"topic": "ai", "refs": [12, 13]}]
    serve(monkeypatch, lambda request: reply(json.dumps({"stories": stories})))
    result, _ = await triage(
        setup.config, setup.credentials, setup.store, rows, topics=NEWS_TOPICS, guide=""
    )
    assert all("story" not in row and "news_topic" not in row for row in result[:11])
    assert result[11]["story"] == result[12]["story"] and result[11]["news_topic"] == "ai"


@pytest.mark.parametrize("fails", [False, True])
async def test_only_doubtful_merges_are_rechecked_by_the_second_model(setup, monkeypatch, fails):
    from ufifeed.digest import NEWS_TOPICS
    from ufifeed.triage import triage

    setup.config.openrouter.verify_model = "vendor/checker"
    rows = [
        {"id": i, "source_id": -i, "title": "Wire", "date": "2026-12-02", "text": f"Post {i}"}
        for i in range(1, 8)
    ]
    first = {
        "stories": [
            {"topic": "us", "refs": [1, 2], "sure": True},
            {"topic": "ai", "refs": [3, 4], "sure": False},
            {"topic": "us", "refs": [5], "sure": True},
            {"topic": "other", "refs": [6]},
            {"topic": "other", "refs": [7]},
        ],
        "maybe": [[2, 5]],
    }

    def handler(request):
        body = json.loads(request.content)
        if body["model"] == "vendor/small":
            return reply(json.dumps(first))
        assert body["model"] == "vendor/checker"
        groups = json.loads(body["messages"][1]["content"])
        shown = sorted(sorted(post["ref"] for post in g["posts"]) for g in groups)
        assert shown == [[2, 5], [3, 4]]
        # The verdict across groups is ignored.
        return httpx.Response(500) if fails else reply('{"same":[[2,5],[4,5]]}')

    serve(monkeypatch, handler)
    result, warning = await triage(
        setup.config, setup.credentials, setup.store, rows, topics=NEWS_TOPICS, guide=""
    )
    story = [row["story"] for row in result]
    assert story[0] == story[1]
    if fails:
        assert warning and story[2] == story[3] and story[4] != story[1]
    else:
        assert warning is None and story[2] != story[3] and story[4] == story[1]
    assert story[5] != story[6]


def test_invented_references_are_removed_without_failing_supported_points():
    from ufifeed.digest import fit_output

    answer = {"items": [{"text": "Kept", "refs": [1, 107]}, {"text": "Invented", "refs": [109]}]}
    items = json.loads(fit_output(json.dumps(answer), 3, 320, {1, 2}))["items"]
    assert [(item["text"], item["refs"]) for item in items] == [("Kept", [1])]
    assert json.loads(fit_output('{"items":[]}', 3, 320, {1})) == {"items": []}
    with pytest.raises(ValueError):
        fit_output('{"items":[{"text":"x","refs":[9]}]}', 3, 320, {1})
