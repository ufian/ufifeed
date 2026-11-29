from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ufifeed.digest import Digests
from ufifeed.timeutil import latest_slot, local_slot, next_slot, stamp


def test_seattle_dst_gap_and_repeated_hour():
    zone = "America/Los_Angeles"
    assert local_slot(date(2026, 3, 8), "02:30", zone) == datetime(2026, 3, 8, 10, tzinfo=UTC)
    assert local_slot(date(2026, 11, 1), "01:30", zone) == datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
    second_fold = datetime(2026, 11, 1, 9, 15, tzinfo=UTC)
    assert latest_slot(second_fold, ["01:30"], zone).hour == 8
    assert next_slot(second_fold, ["01:30"], zone).day == 2


async def test_scheduled_digest_uses_sqlite_even_during_reader_cooldown(
    store, config, credentials, monkeypatch
):
    now = datetime(2026, 11, 25, 20, tzinfo=UTC)
    monkeypatch.setattr("ufifeed.digest.utcnow", lambda: now)
    store.set("started", True)
    store.set("schedule", {"enabled": True, "times": ["09:00"], "timezone": "America/Los_Angeles"})
    start = now - timedelta(days=3)
    store.set("window_end", stamp(start))
    store.set("reader_retry_at", stamp(now + timedelta(minutes=20)))
    reader = SimpleNamespace(sync_all=AsyncMock(side_effect=AssertionError("Unexpected sync")))
    digests = Digests(config, credentials, store, reader)
    await digests.scheduled()
    await digests.scheduled()
    reader.sync_all.assert_not_awaited()
    assert store.conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert store.last_window_end() == datetime(2026, 11, 25, 17, tzinfo=UTC)


async def test_pause_during_build_prevents_sending(store, config, credentials, monkeypatch):
    now = datetime(2026, 11, 25, 20, tzinfo=UTC)
    monkeypatch.setattr("ufifeed.digest.utcnow", lambda: now)
    store.set("started", True)
    store.set("window_end", stamp(now - timedelta(days=1)))
    store.set("schedule", {"enabled": True, "times": ["09:00"], "timezone": "America/Los_Angeles"})

    async def pause(*args, **kwargs):
        schedule = store.get("schedule")
        schedule["enabled"] = False
        store.set("schedule", schedule)
        return ["Never queue this"]

    digests = Digests(config, credentials, store, None)
    digests.build = pause
    await digests.scheduled()
    assert not store.delivery_status()


async def test_schedule_reset_during_build_cannot_move_window_backwards(
    store,
    config,
    credentials,
    monkeypatch,
):
    now = datetime(2026, 11, 25, 20, tzinfo=UTC)
    monkeypatch.setattr("ufifeed.digest.utcnow", lambda: now)
    store.set("started", True)
    store.set("window_end", stamp(now - timedelta(days=1)))
    store.set("schedule", {"enabled": True, "times": ["09:00"], "timezone": "America/Los_Angeles"})

    async def reset(*args, **kwargs):
        store.set("window_end", stamp(now))
        return ["Never queue this"]

    digests = Digests(config, credentials, store, None)
    digests.build = reset
    await digests.scheduled()
    assert store.last_window_end() == now
    assert store.conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def test_late_post_moves_to_next_scheduled_window(store, monkeypatch):
    start = datetime(2026, 11, 25, 17, tzinfo=UTC)
    due = start + timedelta(hours=11)
    receipt = due + timedelta(minutes=8)
    later = due + timedelta(hours=13)
    monkeypatch.setattr("ufifeed.store.utcnow", lambda: receipt)
    source = store.sources()[0]["id"]
    store.upsert_live(source, {"id": 123, "date": due - timedelta(minutes=3), "text": "Late"})
    assert not store.candidates(start, due, scheduled=True)
    assert [row["text"] for row in store.candidates(due, later, scheduled=True)] == ["Late"]
    assert not store.candidates(later, later + timedelta(hours=11), scheduled=True)
    assert [row["text"] for row in store.candidates(start, due)] == ["Late"]
