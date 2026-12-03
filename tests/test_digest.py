from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ufifeed.digest import (
    DigestError,
    Digests,
    escaped_clip,
    message_link,
    render_parts,
    select_items,
    summarize,
    units,
)
from ufifeed.timeutil import utcnow


def test_selection_removes_ads_and_duplicate_posts():
    rows = [
        {"text": "Product release", "date": "2026-11-24", "id": 1},
        {"text": "PRODUCT   release", "date": "2026-11-25", "id": 2},
        {"text": "Release #ad", "date": "2026-11-25", "id": 3},
        {"text": "Weather", "date": "2026-11-25", "id": 4},
    ]
    assert [row["id"] for row in select_items(rows, ["release"], ["#ad"], 10)] == [1]


def test_html_and_emoji_parts_stay_below_telegram_limit():
    escaped = escaped_clip('<a href="bad">&🚀' * 1000, 1500)
    assert "<a" not in escaped
    assert units(escaped) <= 1500
    entries = [escaped + "\n" + '<a href="https://t.me/source/1">Source</a>'] * 30
    parts = render_parts("<b>Digest</b>", entries)
    assert len(parts) > 1
    assert all(units(part) <= 3500 for part in parts)


def test_only_telegram_source_links_are_constructed():
    assert message_link({"source_id": -1000000000123, "id": 5}) == "https://t.me/c/123/5"
    assert message_link({"source_id": -42, "id": 5}) is None
    assert message_link({"source_id": -100123, "id": 5}) is None
    assert message_link({"username": 'x" onload="bad', "source_id": -42, "id": 5}) is None


async def test_ai_sources_filtered_before_provider_request(
    store, config, credentials, item, monkeypatch
):
    config.ai.enabled, config.ai.model = True, "test-model"
    store.set("mode", "ai")
    store.upsert_live(-1000000000123, {**item, "text": "private forbidden source"})
    store.sync_folder(
        [
            {"id": -1000000000123, "title": "Forbidden"},
            {"id": -1000000000456, "title": "Allowed"},
        ],
        item["date"],
    )
    store.conn.execute("UPDATE sources SET ai_allowed=1 WHERE id=-1000000000456")
    store.conn.commit()
    store.upsert_live(-1000000000456, {**item, "text": "allowed post"})
    requests = []

    def handler(request):
        requests.append(request.content.decode())
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"items":[{"text":"Brief summary","refs":[1]}]}',
                        }
                    }
                ]
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        "ufifeed.digest.httpx.AsyncClient",
        lambda **kwargs: client(
            transport=httpx.MockTransport(handler),
            **kwargs,
        ),
    )
    digests = Digests(
        config, credentials, store, SimpleNamespace(sync_all=AsyncMock(return_value=True))
    )
    parts = await digests.build(item["date"], utcnow(), preview=True)
    assert "Brief summary" in parts[0]
    assert len(requests) == 1
    assert "allowed post" in requests[0]
    assert "forbidden" not in requests[0]


async def test_ai_rejects_unknown_citations_and_does_not_enqueue(
    store,
    config,
    credentials,
    item,
    monkeypatch,
):
    config.ai.enabled, config.ai.model = True, "test-model"
    store.set("mode", "ai")
    store.conn.execute("UPDATE sources SET ai_allowed=1")
    store.conn.commit()
    store.upsert_live(-1000000000123, item)
    client = httpx.AsyncClient
    monkeypatch.setattr(
        "ufifeed.digest.httpx.AsyncClient",
        lambda **kwargs: client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"message": {"content": '{"items":[{"text":"Summary","refs":[999]}]}'}}
                        ],
                    },
                )
            ),
            **kwargs,
        ),
    )
    digests = Digests(
        config, credentials, store, SimpleNamespace(sync_all=AsyncMock(return_value=True))
    )
    before = store.last_window_end()
    with pytest.raises(DigestError):
        await digests.manual()
    assert not store.delivery_status()
    assert store.last_window_end() == before


async def test_ai_permission_check_and_daily_budget(store, config, credentials):
    config.ai.enabled, config.ai.model = True, "test-model"
    with pytest.raises(DigestError, match="AI access"):
        await summarize(config, credentials, store, [{"ai_allowed": False}])
    assert store.reserve_ai_call(1)
    assert not store.reserve_ai_call(1)


async def test_manual_digest_keeps_automatic_window(store, config, credentials, item):
    store.upsert_live(-1000000000123, item)
    before = store.last_window_end()
    reader = SimpleNamespace(sync_all=AsyncMock(return_value=True))
    await Digests(config, credentials, store, reader).manual()
    assert store.last_window_end() == before
    assert store.claim()["payload"].startswith("<b>Other news</b>\n")


async def test_busy_chat_cannot_hide_other_sources_from_ai_input(
    store,
    config,
    credentials,
    item,
    monkeypatch,
):
    import json
    from datetime import timedelta

    config.ai.enabled, config.ai.model = True, "test-model"
    config.ai.max_input_chars = 2000
    config.ai.daily_call_limit = 1000
    config.digest.max_items = 1  # Output count must not limit input coverage.
    store.set("mode", "ai")
    store.sync_folder(
        [
            {"id": -1000000000123, "title": "Busy chat"},
            {"id": -1000000000456, "title": "Quiet channel"},
        ],
        item["date"] - timedelta(hours=1),
    )
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")
    for index in range(20):
        store.upsert_live(
            -1000000000123,
            {**item, "id": index + 1, "text": f"Busy {index}: " + 'quote "value" ' * 500},
        )
    store.upsert_live(
        -1000000000456,
        {
            **item,
            "id": 100,
            "date": item["date"] - timedelta(minutes=30),
            "text": 'Quiet "release" ' * 500,
        },
    )
    requests = []

    def handler(request):
        data = json.loads(request.content)
        records_json = data["messages"][1]["content"]
        assert len(records_json) <= config.ai.max_input_chars
        records = json.loads(records_json)
        requests.extend(records)
        ref = records[0].get("refs", [records[0].get("ref")])[0]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"items": [{"text": "Summary", "refs": [ref]}]}),
                        }
                    }
                ]
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        "ufifeed.digest.httpx.AsyncClient",
        lambda **kwargs: client(
            transport=httpx.MockTransport(handler),
            **kwargs,
        ),
    )
    digests = Digests(
        config, credentials, store, SimpleNamespace(sync_all=AsyncMock(return_value=True))
    )
    await digests.build(item["date"] - timedelta(hours=1), utcnow(), preview=True)
    assert {record["source"] for record in requests if "source" in record} == {
        "Busy chat",
        "Quiet channel",
    }
    assert store.get("last_ai_input")["sources"] == 2


def ranked_row(i, text, source=-1, **extra):
    return {
        "id": i,
        "source_id": source,
        "title": f"Source {source}",
        "date": "2026-11-25T10:00:00+00:00",
        "text": text,
        "ai_allowed": True,
        **extra,
    }


def pick(rows, profile="world", budget=1500):
    from ufifeed.digest import ai_record
    from ufifeed.ranking import select

    return select(rows, lambda r, t: ai_record(r, t, profile), profile=profile, budget=budget)


def test_ranking_keeps_the_significant_posts_within_one_request():
    import json

    rows = [ranked_row(i, f"Routine note number {i} " + "filler " * 20) for i in range(200)]
    rows[150] = ranked_row(150, "Major announcement " + "detail " * 20, reaction_count=500)
    rows[170] = ranked_row(170, "Retracted statement " + "quote " * 20, deleted=1)
    selected = pick(rows)
    assert len(json.dumps([record for record, _ in selected], ensure_ascii=False)) <= 1500
    assert {150, 170} <= {cited[0]["id"] for _, cited in selected}
    assert len(selected) < 10


def test_retellings_of_one_story_are_merged_and_cite_each_source():
    story = "Central bank raised interest rates sharply after inflation accelerated again"
    rows = [ranked_row(1, story, -1), ranked_row(2, story + " today", -2)]
    rows.append(ranked_row(3, "Astronomers observed a distant exoplanet atmosphere", -3))
    selected = pick(rows, budget=60000)
    assert len(selected) == 2
    merged = next((record, cited) for record, cited in selected if len(cited) == 2)
    assert merged[0]["also_reported_by"]
    assert {row["source_id"] for row in merged[1]} == {-1, -2}


def test_group_selection_brings_the_question_along_with_its_answer():
    rows = [ranked_row(i, f"Small talk {i} " + "words " * 30) for i in range(1, 60)]
    rows[4] = ranked_row(5, "Which route should we take?")
    rows[30] = ranked_row(
        31, "The northern one, decided " + "why " * 30, reply_to=5, reaction_count=90
    )
    assert {5, 31} <= {cited[0]["id"] for _, cited in pick(rows, "group", 2000)}


async def test_world_and_each_group_have_isolated_summaries_with_reactions_and_context(
    store, config, credentials, item, monkeypatch
):
    import json
    from datetime import timedelta

    config.ai.enabled, config.ai.provider = True, "codex"
    store.set("mode", "ai")
    sources = [
        {"id": -1000000000123, "title": "World A"},
        {"id": -1000000000456, "title": "World B"},
        {"id": -42, "title": "Chat A", "kind": "group", "peer_type": "chat"},
        {"id": -43, "title": "Chat B", "kind": "group", "peer_type": "chat"},
    ]
    store.sync_folder(sources, item["date"])
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")
    for source in sources:
        store.upsert_live(
            source["id"],
            {
                **item,
                "text": source["title"],
                "sender_id": 42,
                "reply_to": 9 if source["id"] == -42 else None,
                "reactions": [],
                "reaction_count": 80,
            },
        )
    store.upsert_live(
        -42,
        {**item, "id": 9, "date": item["date"] - timedelta(days=2), "text": "Original question"},
    )
    store.delete_messages(-1000000000456, [item["id"]])
    calls = []

    async def complete(ai, instructions, records, schema):
        calls.append((instructions, records))
        ref = next(r["ref"] for r in records if not r.get("context_only"))
        return json.dumps({"items": [{"text": "Summary", "refs": [ref]}]})

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    parts = await Digests(config, credentials, store, None).build(
        item["date"], utcnow(), preview=True
    )
    assert len(calls) == 3
    assert {r["source"] for r in calls[0][1]} == {"World A", "World B"}
    assert "overall picture" in calls[0][0]
    assert any(r.get("deleted") for r in calls[0][1])
    chats = {records[0]["source"]: (prompt, records) for prompt, records in calls[1:]}
    prompt, records = chats["Chat A"]
    assert "organic reactions" in prompt and records[-1]["reactions"] == 80
    assert any(r["text"] == "Original question" and r["context_only"] for r in records)
    assert {r["source"] for r in records} == {"Chat A"}
    assert {r["source"] for r in chats["Chat B"][1]} == {"Chat B"}
    assert len(parts) == 3 and "Other news" in parts[0]
    assert store.get("last_ai_input")["messages"] == 4


async def test_large_stream_uses_one_request_and_caches_it_encrypted(
    store, config, credentials, item, monkeypatch
):
    import json

    config.ai.enabled, config.ai.provider = True, "codex"
    config.ai.max_input_chars = 1500
    rows = [
        {
            **item,
            "id": i,
            "date": item["date"].isoformat(),
            "title": "Source",
            "source_id": -42,
            "ai_allowed": True,
            "text": str(i) + "x" * 1500,
        }
        for i in range(300)
    ]
    calls = []

    async def complete(ai, instructions, records, schema):
        assert len(json.dumps(records, ensure_ascii=False)) <= ai.max_input_chars
        calls.append(records)
        return json.dumps({"items": [{"text": "Finding", "refs": [records[0]["ref"]]}]})

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    assert await summarize(config, credentials, store, rows)
    assert await summarize(config, credentials, store, rows)
    assert len(calls) == 1
    assert store.conn.execute("SELECT calls FROM ai_usage").fetchone()[0] == 1
    assert all(
        b"Finding" not in row[0] for row in store.conn.execute("SELECT payload FROM analysis_cache")
    )


async def test_group_briefings_are_brief_and_details_are_collapsible(
    store, config, credentials, item, monkeypatch
):
    import json

    config.ai.enabled, config.ai.provider = True, "codex"
    store.set("mode", "ai")
    store.sync_folder(
        [{"id": -42, "title": "Discussion", "kind": "group", "peer_type": "chat"}], item["date"]
    )
    store.upsert_live(-42, item)
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")

    async def complete(ai, instructions, records, schema):
        assert "No introductory framing" in instructions
        assert schema["properties"]["items"]["maxItems"] <= 3
        assert schema["$defs"]["AISummary"]["properties"]["text"]["maxLength"] == 320
        return json.dumps(
            {
                "items": [
                    {
                        "title": "Transit changes divided the group",
                        "text": "Evening frequency mattered most; "
                        "residents disagreed about the proposed route.",
                        "refs": [1],
                    }
                ]
            }
        )

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    parts = await Digests(config, credentials, store, None).build(
        item["date"], utcnow(), preview=True
    )
    assert "<b>Transit changes divided the group</b>\n<blockquote expandable>" in parts[0]
    assert "</blockquote>" in parts[0]


async def test_manual_preview_reads_sqlite_during_telegram_cooldown(
    store, config, credentials, item
):
    from datetime import timedelta

    from ufifeed.timeutil import stamp

    store.upsert_live(-1000000000123, item)
    store.set("reader_retry_at", stamp(utcnow() + timedelta(seconds=20)))
    reader = SimpleNamespace(sync_all=AsyncMock(side_effect=AssertionError("Unexpected sync")))
    before = store.last_window_end()
    run = await Digests(config, credentials, store, reader).manual()
    assert run and "Important" in store.claim()["payload"]
    reader.sync_all.assert_not_awaited()
    assert store.last_window_end() == before


async def test_channel_topics_are_localized_and_weights_use_observed_history(
    store, config, credentials, item, monkeypatch
):
    import json
    from datetime import timedelta

    now = utcnow()
    since = now - timedelta(days=2)
    slow, busy, science = -1000000000123, -1000000000456, -1000000000789
    store.sync_folder(
        [
            {"id": slow, "title": "Blog"},
            {"id": busy, "title": "Wire"},
            {"id": science, "title": "Observatory"},
        ],
        since,
    )
    store.conn.execute("UPDATE sources SET since=?,ai_allowed=1", (since.isoformat(),))
    store.conn.commit()
    for i in range(50):
        store.upsert_live(busy, {**item, "id": i + 100, "date": now - timedelta(days=1)})
    for i in range(5):
        store.upsert_live(
            science,
            {
                **item,
                "id": i + 100,
                "date": now - timedelta(days=1),
                "text": f"Observatory archives: telescope measurements {i}",
            },
        )
    for source, body in [
        (slow, "A useful model release"),
        (busy, "US election update"),
        (science, "A telescope observed an exoplanet"),
    ]:
        store.upsert_live(source, {**item, "date": now - timedelta(minutes=1), "text": body})
    config.ai.enabled = True
    config.ai.provider = "codex"
    store.set("mode", "ai")
    store.set("language", "ru")

    async def complete(ai, instructions, records, schema):
        assert schema["$defs"]["AISummary"]["properties"]["topic"]["enum"] == [
            "russia",
            "russia_ukraine_war",
            "us",
            "economy",
            "ai",
            "science",
            "other",
        ]
        rows = {record["source"]: record for record in records}
        assert rows["Blog"]["posts_per_day"] == 0.5
        assert rows["Blog"]["editorial_weight"] > rows["Wire"]["editorial_weight"]
        assert rows["Wire"]["posts_per_day"] == 25.5
        assert rows["Observatory"]["source_topics"] == ["science"]
        assert "source_topics" not in rows["Blog"]
        assert all("Observatory archives" not in record["text"] for record in records)
        return json.dumps(
            {
                "items": [
                    {
                        "title": "Model release",
                        "text": "Model",
                        "topic": "ai",
                        "refs": [rows["Blog"]["ref"]],
                    },
                    {
                        "title": "Election update",
                        "text": "Election",
                        "topic": "us",
                        "refs": [rows["Wire"]["ref"]],
                    },
                    {
                        "title": "An exoplanet was observed",
                        "text": "The telescope made an observation.",
                        "topic": "science",
                        "refs": [rows["Observatory"]["ref"]],
                    },
                ]
            }
        )

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    parts = await Digests(config, credentials, store, None).build(
        now - timedelta(hours=2), now, preview=True
    )
    assert len(parts) == 3
    assert parts[0].startswith("<b>США</b>\n") and "Model release" not in parts[0]
    assert parts[1].startswith("<b>AI</b>\n") and "Model release" in parts[1]
    assert parts[2].startswith("<b>Новости науки</b>\n")
    assert all("AI-сводка" not in part for part in parts)
    assert all("<b>Другие новости</b>" not in part for part in parts)


async def test_dated_digest_reads_retained_posts_without_advancing_schedule(
    store, config, credentials, item
):
    from datetime import timedelta

    end = utcnow() - timedelta(days=3)
    start = end - timedelta(days=1)
    source = -1000000000123
    store.upsert_live(source, {**item, "date": start, "text": "Inside the requested day"})
    store.upsert_live(
        source,
        {
            **item,
            "id": 91,
            "date": start - timedelta(seconds=1),
            "edited_at": start,
            "text": "Earlier item edited during the day",
        },
    )
    reader = SimpleNamespace(sync_all=AsyncMock(return_value=True))
    digests = Digests(config, credentials, store, reader)
    window_end = store.last_window_end()
    await digests.manual((start, end))
    reader.sync_all.assert_not_awaited()
    assert store.last_window_end() == window_end
    assert digests.preparation_started_at is None
    payload = store.claim()["payload"]
    assert "Inside the requested day" in payload
    assert "Earlier item edited" not in payload


async def test_calendar_week_uses_one_request_and_rechecks_edits(
    store, config, credentials, item, monkeypatch
):
    import json
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from ufifeed.timeutil import local_slot

    zone = ZoneInfo("America/Los_Angeles")
    today = utcnow().astimezone(zone).date()
    first, second, end = [
        local_slot(today - timedelta(days=offset), "00:00", zone.key) for offset in (3, 2, 1)
    ]
    source = -1000000000123
    config.ai.enabled, config.ai.provider = True, "codex"
    store.set("mode", "ai")
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")
    store.upsert_live(source, {**item, "date": first, "text": "First day economy"})
    store.upsert_live(source, {**item, "id": 2, "date": second, "text": "Second day economy"})
    calls = []

    async def complete(ai, instructions, records, schema):
        calls.append([record["text"] for record in records])
        return json.dumps(
            {
                "items": [
                    {
                        "title": record["text"],
                        "text": record["text"],
                        "topic": "economy",
                        "refs": record["refs"] if "refs" in record else [record["ref"]],
                    }
                    for record in records
                ]
            }
        )

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    reader = SimpleNamespace(sync_all=AsyncMock(side_effect=AssertionError("Unexpected sync")))
    digests = Digests(config, credentials, store, reader)
    await digests.manual((second, end))
    assert calls == [["Second day economy"]]

    await digests.manual((first, end))
    assert calls == [["Second day economy"], ["First day economy", "Second day economy"]]
    await digests.manual((first, end))
    assert len(calls) == 2

    store.upsert_live(
        source,
        {
            **item,
            "id": 2,
            "date": second,
            "edited_at": utcnow(),
            "text": "Changed second day economy",
        },
    )
    await digests.manual((first, end))
    assert calls[2:] == [["First day economy", "Changed second day economy"]]
    reader.sync_all.assert_not_awaited()


def test_source_history_breaks_topic_ties_without_overriding_a_clear_match():
    from ufifeed.digest import extractive_topic, recurring_topics

    profile = recurring_topics(["Inflation fell"] * 4 + ["Weekly note"])
    assert profile == ["economy"]
    assert recurring_topics(["Inflation fell"] * 4) == []
    assert extractive_topic("The AI industry faces inflation", profile) == "economy"
    assert extractive_topic("Astronomers observed an exoplanet", profile) == "science"
