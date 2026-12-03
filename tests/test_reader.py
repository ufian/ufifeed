from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import types

from ufifeed.reader import Reader, ReaderError, folder_peers, message_data
from ufifeed.timeutil import utcnow


def make_message(msg_id, date, text="post", **kwargs):
    return types.Message(
        id=msg_id, peer_id=types.PeerChannel(123), date=date, message=text, **kwargs
    )


def test_folder_pins_exclusions_and_duplicates():
    a, b = types.InputPeerChannel(123, 1), types.InputPeerChannel(456, 2)
    folder = types.DialogFilter(2, types.TextWithEntities("Read", []), [a], [a, b], [b])
    assert folder_peers(folder) == [a]
    folder.broadcasts = True
    with pytest.raises(ReaderError):
        folder_peers(folder)


def test_protected_and_disappearing_messages_are_not_collected():
    assert message_data(make_message(1, utcnow(), noforwards=True)) is None
    assert message_data(make_message(2, utcnow(), ttl_period=60)) is None
    assert message_data(make_message(3, utcnow(), text=""))["text"] == ""


def history_client(messages, calls):
    """A synthetic channel: newest-first latest page, oldest-first backfill, lookup by ID."""

    async def iter_messages(entity, **kwargs):
        calls.append(kwargs)
        if kwargs.get("reverse"):
            for message in sorted(messages.values(), key=lambda m: m.id):
                if kwargs.get("min_id", 0) < message.id < kwargs["max_id"]:
                    if "offset_date" not in kwargs or message.date >= kwargs["offset_date"]:
                        yield message
        else:
            for msg_id in sorted(messages, reverse=True)[: kwargs["limit"]]:
                yield messages[msg_id]

    async def get_messages(entity, *, ids):
        calls.append({"ids": ids})
        return [messages.get(msg_id) for msg_id in ids]

    return SimpleNamespace(iter_messages=iter_messages, get_messages=get_messages)


def channel_reader(config, credentials, store, messages, calls):
    reader = Reader(config, credentials, store)
    reader.entities[-1000000000123] = SimpleNamespace(noforwards=False)
    reader.client = history_client(messages, calls)
    return reader


async def test_empty_initial_window_never_imports_old_history(store, config, credentials):
    old = make_message(50, utcnow() - timedelta(days=10))
    calls = []
    reader = channel_reader(config, credentials, store, {50: old}, calls)
    await reader.reconcile(store.sources()[0])
    await reader.reconcile(store.sources()[0])
    assert store.sources()[0]["cursor"] == 50
    assert calls == [{"limit": 100}, {"limit": 100}]
    assert store.journal_stats()["messages"] == 0


async def test_quiet_source_costs_one_request_and_a_gap_is_backfilled(store, config, credentials):
    date = utcnow() - timedelta(minutes=5)
    messages = {i: make_message(i, date, str(i)) for i in range(1, 11)}
    calls = []
    reader = channel_reader(config, credentials, store, messages, calls)
    await reader.reconcile(store.sources()[0])
    assert calls == [{"limit": 100}]

    messages.update({i: make_message(i, date, str(i)) for i in range(11, 261)})
    calls.clear()
    await reader.reconcile(store.sources()[0])
    assert len(calls) == 2
    assert calls[1]["min_id"] == 10 and calls[1]["max_id"] == 161
    assert store.sources()[0]["cursor"] == 260
    assert store.journal_stats() == {"messages": 260, "deleted": 0, "events": 260}


async def test_only_posts_missing_from_the_latest_page_are_verified(store, config, credentials):
    date = utcnow() - timedelta(minutes=5)
    messages = {i: make_message(i, date, str(i)) for i in (10, 20, 30)}
    calls = []
    reader = channel_reader(config, credentials, store, messages, calls)
    await reader.reconcile(store.sources()[0])
    del messages[20]
    calls.clear()
    await reader.reconcile(store.sources()[0])
    assert calls == [{"limit": 100}, {"ids": [20]}]
    assert store.journal_stats()["deleted"] == 1


async def test_live_event_during_backfill_does_not_skip_middle_messages(store, config, credentials):
    date = utcnow() - timedelta(minutes=5)
    messages = {i: make_message(i, date, str(i)) for i in range(1, 151)}
    live = make_message(500, date, "live")
    calls = []
    reader = channel_reader(config, credentials, store, messages, calls)
    original = reader.client.iter_messages
    seen = []

    async def interrupted(entity, **kwargs):
        async for message in original(entity, **kwargs):
            if kwargs.get("reverse") and not seen:
                seen.append(True)
                await reader.on_message(
                    SimpleNamespace(chat_id=-1000000000123, message=live, id=500)
                )
            yield message

    reader.client.iter_messages = interrupted
    await reader.reconcile(store.sources()[0])
    assert store.sources()[0]["cursor"] == 150
    assert store.journal_stats()["messages"] == 151


async def test_recently_read_sources_are_not_requested_again(store, config, credentials):
    store.set("folder_id", 214)
    reader = Reader(config, credentials, store)
    reader.refresh_folder = AsyncMock()

    async def reconcile(source):
        store.synced(source["id"], utcnow())

    reader.reconcile = AsyncMock(side_effect=reconcile)
    assert await reader.sync_all()
    assert await reader.sync_all()
    reader.reconcile.assert_awaited_once()
    assert await reader.sync_all(0)
    assert reader.reconcile.await_count == 2
    assert 6 * 3600 - 60 < reader.next_catchup_delay() <= 6 * 3600


async def test_editing_the_selected_folder_wakes_the_reader(store, config, credentials):
    store.set("folder_id", 214)
    reader = Reader(config, credentials, store)
    await reader.on_raw(types.UpdateDialogFilter(id=7))
    assert not reader.wake.is_set()
    await reader.on_raw(types.UpdateDialogFilter(id=214))
    assert reader.wake.is_set()


async def test_changed_folder_requires_its_own_successful_sync(store, config, credentials):
    reader = Reader(config, credentials, store)
    store.change_folder(3)
    # Simulate an in-flight refresh for the previous folder noticing the change and returning.
    reader.refresh_folder = AsyncMock(return_value=None)
    assert not await reader.sync_all()


async def test_persisted_flood_pause_prevents_requests_after_restart(store, config, credentials):
    from ufifeed.timeutil import stamp

    store.set("folder_id", 214)
    store.set("reader_retry_at", stamp(utcnow() + timedelta(seconds=60)))
    reader = Reader(config, credentials, store)
    reader.refresh_folder = AsyncMock()
    reader.reconcile = AsyncMock()
    assert not await reader.sync_all()
    reader.refresh_folder.assert_not_awaited()
    store.set("reader_retry_at", stamp(utcnow() - timedelta(seconds=1)))
    assert await reader.sync_all()
    reader.refresh_folder.assert_awaited_once()
    assert store.get("reader_retry_at") is None


async def test_concurrent_collection_requests_share_the_completed_pass(store, config, credentials):
    import asyncio

    store.set("folder_id", 214)
    reader = Reader(config, credentials, store)
    gate = asyncio.Event()

    async def refresh():
        await gate.wait()

    async def reconcile(source):
        store.synced(source["id"], utcnow())

    reader.refresh_folder = AsyncMock(side_effect=refresh)
    reader.reconcile = AsyncMock(side_effect=reconcile)
    first = asyncio.create_task(reader.sync_all())
    await asyncio.sleep(0)
    second = asyncio.create_task(reader.sync_all())
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(first, second) == [True, True]
    reader.reconcile.assert_awaited_once()


@pytest.mark.parametrize("recipient_id", [None, 456])
async def test_forwarded_public_channel_is_joined_muted_and_added(
    store, config, credentials, recipient_id
):
    from telethon import functions
    from telethon.tl import types

    from ufifeed.reader import Reader
    from ufifeed.timeutil import utcnow

    store.set("folder_id", 214)
    reader = Reader(config, credentials, store)
    existing = types.InputPeerChannel(999, 1)
    existing_source = {"id": -1000000000999, "title": "Existing"}
    store.sync_folder([existing_source], utcnow())
    for user_id in (456, 789):
        assert store.join(user_id, store.create_invite({existing_source["id"]}))
    folder = types.DialogFilter(214, types.TextWithEntities("Ufifeed", []), [], [existing], [])
    reader.folders = AsyncMock(return_value=[{"id": 214, "filter": folder}])
    entity = types.Channel(
        123,
        "Forwarded",
        types.ChatPhotoEmpty(),
        utcnow(),
        left=True,
        broadcast=True,
        username="forwarded",
        access_hash=42,
    )
    reader.client = AsyncMock(return_value=True)
    reader.client.get_entity.return_value = entity
    response = await reader.add_forwarded_channel(
        -1000000000123, "forwarded", recipient_id=recipient_id
    )
    assert "Notifications are muted" in response
    requests = [call.args[0] for call in reader.client.await_args_list]
    assert [type(r) for r in requests] == [
        functions.channels.JoinChannelRequest,
        functions.account.UpdateNotifySettingsRequest,
        functions.messages.UpdateDialogFilterRequest,
    ]
    assert requests[1].settings.mute_until.year == 2038
    assert requests[2].filter.include_peers == [existing, types.InputPeerChannel(123, 42)]
    assert reader.wake.is_set()
    entity.left = False
    await reader.add_forwarded_channel(-1000000000123, "forwarded", recipient_id=recipient_id)
    store.sync_folder([existing_source, {"id": -1000000000123, "title": "Forwarded"}], utcnow())
    assert (-1000000000123 in store.selected_sources(456)) == (recipient_id == 456)
    assert -1000000000123 not in store.selected_sources(789)
    assert reader.client.await_count == 3


async def test_subscriber_cannot_add_private_forward(store, config, credentials):
    store.set("folder_id", 214)
    assert store.join(456, store.create_invite({-1000000000123}))
    reader = Reader(config, credentials, store)
    reader.client = AsyncMock()
    with pytest.raises(ReaderError, match="public channels"):
        await reader.add_forwarded_channel(-1000000000999, None, recipient_id=456)
    reader.client.assert_not_awaited()


async def test_live_reader_reconnects_and_persists_posts_before_backfill(
    store, config, credentials, monkeypatch
):
    import asyncio

    reader = Reader(config, credentials, store)
    loop = asyncio.get_running_loop()
    reader.client = SimpleNamespace(disconnect=AsyncMock())
    second_pass = asyncio.Event()
    wait = asyncio.Event()
    attempts = 0

    async def connect():
        nonlocal attempts
        attempts += 1
        reader.client.disconnected = loop.create_future()
        if attempts == 1:
            reader.client.disconnected.set_result(None)

    async def collect():
        if attempts == 2:
            message = make_message(17, utcnow())
            await reader.on_message(SimpleNamespace(chat_id=-1000000000123, message=message, id=17))
            second_pass.set()
        await wait.wait()

    monkeypatch.setattr("ufifeed.reader.RECONNECT_INITIAL_SECONDS", 0)
    monkeypatch.setattr(reader, "connect", connect)
    monkeypatch.setattr(reader, "reconcile_forever", collect)
    worker = asyncio.create_task(reader.run())
    try:
        await asyncio.wait_for(second_pass.wait(), timeout=2)
        assert store.get("reader_connection") == "online"
        assert [row["id"] for row in store.candidates(utcnow() - timedelta(hours=1), utcnow())] == [
            17
        ]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert store.get("reader_connection") == "offline"
    assert reader.client.disconnect.await_count == 2
