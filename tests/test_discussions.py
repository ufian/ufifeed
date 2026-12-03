import json
from datetime import timedelta

import pytest

from ufifeed.digest import Digests
from ufifeed.timeutil import stamp, utcnow

GROUP = -42


@pytest.fixture
def digests(store, config, credentials, item):
    config.ai.enabled, config.ai.provider = True, "codex"
    store.set("mode", "ai")
    store.sync_folder(
        [{"id": GROUP, "title": "Chat", "kind": "group", "peer_type": "chat"}],
        item["date"] - timedelta(days=10),
    )
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")
    return Digests(config, credentials, store, None)


def post(store, item, msg_id, text, age, **extra):
    date = utcnow() - age
    store.upsert_live(GROUP, {**item, "id": msg_id, "date": date, "text": text, **extra})
    with store.conn:
        store.conn.execute("UPDATE messages SET received_at=? WHERE id=?", (stamp(date), msg_id))


def model(monkeypatch, answer):
    calls = []

    async def complete(ai, instructions, records, schema):
        calls.append(records)
        return json.dumps({"items": answer(records)})

    monkeypatch.setattr("ufifeed.digest.codex_complete", complete)
    return calls


def point(records, text):
    ref = next(r["ref"] for r in records if text in r.get("text", ""))
    return {"title": text, "text": text, "refs": [ref]}


async def test_old_posts_with_new_reactions_are_not_news(digests, store, item, monkeypatch):
    day = timedelta(days=1)
    post(store, item, 1, "Opening post", 3 * day, reactions=[], reaction_count=1)
    post(store, item, 2, "Old popular photo", 3 * day, reactions=[], reaction_count=1)
    post(store, item, 3, "A fresh reply", timedelta(hours=1), reply_to=1)
    for msg_id, text, reply in ((1, "Opening post", None), (2, "Old popular photo", None)):
        store.upsert_live(
            GROUP,
            {
                **item,
                "id": msg_id,
                "date": utcnow() - 3 * day,
                "text": text,
                "reply_to": reply,
                "reactions": [],
                "reaction_count": 500,
            },
        )
    # The model tries to retell the opening post as well.
    calls = model(monkeypatch, lambda r: [point(r, "Opening post"), point(r, "A fresh reply")])
    parts = await digests.build(utcnow() - timedelta(hours=12), utcnow(), preview=True)
    records = calls[0]
    assert [r["text"] for r in records] == ["Opening post", "A fresh reply"]
    assert records[0]["context_only"] and "reactions" not in records[0]
    assert "A fresh reply" in parts[0] and "Opening post" not in parts[0]

    quiet = await digests.build(
        utcnow() - timedelta(minutes=1), utcnow(), preview=False, scheduled=False
    )
    assert quiet == [] and len(calls) == 1


async def test_a_long_discussion_only_reports_what_is_new(digests, store, item, monkeypatch):
    post(store, item, 1, "Route debate begins", timedelta(hours=3))
    store.set("window_end", stamp(utcnow() - timedelta(hours=5)))
    calls = model(monkeypatch, lambda r: [point(r, "Route debate begins")])
    end = utcnow() - timedelta(hours=2)
    await digests._schedule_run(store.last_window_end(), end, store.input_signature())
    assert "already_reported" not in json.dumps(calls[0])
    assert all(
        "Route" not in row[0]
        for row in store.conn.execute("SELECT value FROM meta WHERE key LIKE 'reported:%'")
    )

    post(store, item, 2, "Route is decided", timedelta(hours=1))
    calls = model(monkeypatch, lambda r: [])
    # Previews see the history without adding to it; a section with nothing new is left out.
    parts = await digests.build(end, utcnow(), preview=True)
    assert calls[0][-1] == {
        "already_reported": [{"title": "Route debate begins", "text": "Route debate begins"}]
    }
    assert len(parts) == 1 and "Chat" not in parts[0]
    assert len(store.reported(None, GROUP)) == 1
    assert store.reported(456, GROUP) == []

    store.redact(GROUP, 1)
    assert store.reported(None, GROUP) == []


async def test_news_that_continues_only_reports_what_is_new(digests, store, item, monkeypatch):
    channel = -1000000000999
    store.sync_folder([{"id": channel, "title": "Wire"}], item["date"] - timedelta(days=10))
    with store.conn:
        store.conn.execute("UPDATE sources SET ai_allowed=1")

    def publish(msg_id, text, age):
        date = utcnow() - age
        store.upsert_live(channel, {**item, "id": msg_id, "date": date, "text": text})
        with store.conn:
            store.conn.execute(
                "UPDATE messages SET received_at=? WHERE id=?", (stamp(date), msg_id)
            )

    publish(1, "Talks begin " + "detail " * 100, timedelta(hours=3))
    store.set("window_end", stamp(utcnow() - timedelta(hours=5)))
    long = "Talks begin " + "detail " * 100
    calls = model(monkeypatch, lambda r: [{"title": "Talks", "text": long, "refs": [r[0]["ref"]]}])
    end = utcnow() - timedelta(hours=2)
    await digests._schedule_run(store.last_window_end(), end, store.input_signature())
    (kept,) = store.reported(None, 0)
    assert kept["title"] == "Talks" and len(kept["text"]) == 300

    publish(2, "Talks continue", timedelta(hours=1))
    calls = model(monkeypatch, lambda r: [])
    runs = store.conn.execute("SELECT count(*) FROM runs").fetchone()[0]
    await digests._schedule_run(end, utcnow(), store.input_signature())
    assert calls[0][-1] == {"already_reported": [kept]}
    # Nothing new: the window still advances, with no message to deliver.
    assert store.conn.execute("SELECT count(*) FROM runs").fetchone()[0] == runs + 1
    assert store.conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1

    # A requested calendar period is reported in full.
    calls = model(monkeypatch, lambda r: [])
    await digests.manual((utcnow() - timedelta(days=1), utcnow()))
    assert "already_reported" not in json.dumps(calls[0])
