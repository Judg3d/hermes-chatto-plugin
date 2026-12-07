"""Hermes-facing behavior with a fake SDK bridge; no live gateway/server."""

import asyncio
import logging
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


class FakeBridge:
    def __init__(self):
        self.calls = []
        self.inbound = asyncio.Queue()
        self.status_queue = asyncio.Queue()
        self.closed = False
        self.error = None
        self.result = {"ids": ["sent"]}
        self.timeouts = {}
        self.history = {}

    async def start(self, url, api_key, *, realtime=True):
        self.calls.append(
            ("init", {"url": url, "apiKey": api_key, "realtime": realtime})
        )
        if self.error:
            raise self.error
        return {
            "viewer": {"id": "bot", "login": "helper"},
            "rooms": [{"id": "room", "name": "General", "isDm": False}],
        }

    async def request(self, method, params=None, timeout=None):
        self.calls.append((method, params))
        self.timeouts[method] = timeout
        if self.error:
            raise self.error
        if method == "history":
            key = (params["roomId"], params["threadRootId"])
            return {"messages": self.history.get(key, [])}
        return self.result

    async def close(self):
        self.closed = True

    async def messages(self):
        while True:
            yield await self.inbound.get()

    async def statuses(self):
        while True:
            yield await self.status_queue.get()


def make_adapter(module, extra=None):
    bridge = FakeBridge()
    config = SimpleNamespace(
        extra={
            "url": "https://chat.example",
            "allow_all_users": True,
            **(extra or {}),
        }
    )
    adapter = module.ChattoAdapter(config, bridge=bridge)
    received = []

    async def handler(event):
        received.append(event)

    adapter.handle_message = handler
    adapter._viewer_login = "helper"
    return adapter, bridge, received


async def drain(adapter):
    """Wait for per-message tasks the receive loop spawned."""
    await asyncio.gather(*adapter._background)


def message(**kwargs):
    return {
        "id": "msg",
        "roomId": "room",
        "authorId": "user",
        "authorLogin": "alice",
        "authorName": "Alice",
        "body": "@helper hello",
        "threadRootId": "",
        "isDm": False,
        "reasons": ["mention"],
        "attachments": [],
        **kwargs,
    }


@pytest.mark.asyncio
async def test_connect_disconnect(adapter_module, monkeypatch):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    adapter, bridge, received = make_adapter(adapter_module)
    assert await adapter.connect()
    await bridge.inbound.put(message())
    await asyncio.sleep(0)
    assert received[0].source.thread_id == "msg"
    assert getattr(received[0].source, "user_id_alt", None) is None
    assert received[0].text == "hello"
    await bridge.inbound.put(message(id="cmd", body="@helper /new"))
    await asyncio.sleep(0)
    assert received[1].text == "/new"
    await adapter.disconnect()
    assert bridge.closed and not adapter._running


@pytest.mark.asyncio
async def test_connect_requires_api_key(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    assert not await adapter.connect()
    assert not bridge.calls


@pytest.mark.asyncio
async def test_filters_fail_closed(adapter_module):
    adapter, _, received = make_adapter(adapter_module)
    for change in (
        {"body": "hello", "reasons": []},
        {"body": "/new", "reasons": []},  # Shared room: commands need @bot.
    ):
        await adapter._dispatch(message(**change))
    assert received == []


@pytest.mark.asyncio
async def test_dm_thread_free_response_watch_and_duplicate(adapter_module):
    adapter, _, received = make_adapter(adapter_module)
    await adapter._dispatch(
        message(isDm=True, body="hello", reasons=[], threadRootId="ignored")
    )
    assert received[0].source.chat_type == "dm"
    assert received[0].source.thread_id is None
    await adapter._dispatch(message(isDm=True))
    assert len(received) == 1
    await adapter._dispatch(
        message(id="reply", reasons=["reply"], body="answer", threadRootId="root")
    )
    assert received[-1].source.thread_id == "root"
    adapter, _, received = make_adapter(adapter_module, {"allowed_channels": ["other"]})
    await adapter._dispatch(message())
    assert received == []
    # Free rooms reply in the room unless free_response_auto_thread is on (Discord).
    adapter, _, received = make_adapter(
        adapter_module, {"free_response_channels": ["room"]}
    )
    await adapter._dispatch(message(body="hello", reasons=[]))
    assert received[0].source.thread_id is None
    adapter, _, received = make_adapter(
        adapter_module,
        {"free_response_channels": ["room"], "free_response_auto_thread": True},
    )
    await adapter._dispatch(message(id="f", body="hello", reasons=[]))
    assert received[0].source.thread_id == "f"


@pytest.mark.asyncio
@pytest.mark.parametrize("rooms", [["room"], ["*"]])
async def test_no_thread_rooms(adapter_module, rooms):
    adapter, _, received = make_adapter(adapter_module, {"no_thread_channels": rooms})
    await adapter._dispatch(message(id="a"))
    assert received[0].source.thread_id is None
    await adapter._dispatch(message(id="b", body="hello", reasons=[]))
    assert len(received) == 1  # mention still required
    await adapter._dispatch(message(id="c", threadRootId="root"))
    assert received[-1].source.thread_id == "root"
    adapter, _, received = make_adapter(
        adapter_module,
        {
            "no_thread_channels": rooms,
            "free_response_channels": ["room"],
            "free_response_auto_thread": True,
        },
    )
    await adapter._dispatch(message(id="d", body="hello", reasons=[]))
    assert received[0].source.thread_id is None


@pytest.mark.asyncio
async def test_shared_session_rooms(adapter_module):
    adapter, _, received = make_adapter(
        adapter_module,
        {"shared_session_channels": ["room"], "no_thread_channels": ["room"]},
    )
    await adapter._dispatch(message(id="a", authorId="user"))
    await adapter._dispatch(message(id="b", authorId="other"))
    assert received[0].source.user_name == "Alice"
    assert [m.source.thread_id for m in received] == [None, None]
    assert [m.source.shared_session for m in received] == [True, True]
    assert [m.source.user_id for m in received] == ["user", "other"]
    await adapter._dispatch(message(id="c", isDm=True, body="hi", reasons=[]))
    assert not getattr(received[-1].source, "shared_session", False)
    for extra in (
        {"shared_session_channels": ["elsewhere"]},
        {},
        {"shared_session_channels": ["*"]},
    ):
        adapter, _, received = make_adapter(adapter_module, extra)
        await adapter._dispatch(message(id="d"))
        assert not getattr(received[0].source, "shared_session", False)
    for rooms, name in ((["room"], None), (["elsewhere"], "Alice")):
        extra = {"shared_session_channels": rooms, "shared_session_unlabeled": True}
        adapter, _, received = make_adapter(adapter_module, extra)
        await adapter._dispatch(message(id="e"))
        assert received[0].source.user_name == name
        assert received[0].source.user_id == "user"
        assert received[0].user_name == "Alice"
        assert received[0].user_id == "user"


def pairing(monkeypatch, approved):
    module = types.ModuleType("gateway.pairing")
    module.PairingStore = lambda: SimpleNamespace(
        is_approved=lambda platform, user: platform == "chatto" and user in approved
    )
    monkeypatch.setitem(sys.modules, "gateway.pairing", module)


@pytest.mark.asyncio
async def test_admission_allowlist(adapter_module, monkeypatch):
    pairing(monkeypatch, {"paired"})
    adapter, _, received = make_adapter(
        adapter_module, {"allowed_users": ["alice"], "allow_all_users": False}
    )
    for ident, user in (("a", "alice"), ("b", "mallory"), ("c", "paired")):
        await adapter._dispatch(
            message(id=ident, authorId=user, threadRootId="t" + ident)
        )
    assert [e.message_id for e in received] == ["a", "c"]
    assert "tb" not in adapter._threads  # dropped sender never marks a thread
    adapter, _, received = make_adapter(
        adapter_module, {"allowed_users": ["*"], "allow_all_users": False}
    )
    await adapter._dispatch(message())
    assert len(received) == 1


@pytest.mark.asyncio
async def test_fail_closed_warns_once_without_allowlist(
    adapter_module, monkeypatch, caplog
):
    pairing(monkeypatch, set())
    adapter, _, received = make_adapter(adapter_module, {"allow_all_users": False})
    for ident in ("a", "b"):
        await adapter._dispatch(message(id=ident))
    assert not received
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "CHATTO_ALLOWED_USERS" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_no_warning_when_sender_not_on_allowlist(
    adapter_module, monkeypatch, caplog
):
    pairing(monkeypatch, set())
    adapter, _, received = make_adapter(
        adapter_module, {"allowed_users": ["alice"], "allow_all_users": False}
    )
    await adapter._dispatch(message(authorId="mallory"))
    assert not received
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def ensure_env(
    adapter_module, monkeypatch, *, satisfied, npm, result=None, installs=True
):
    calls = []
    pm = types.ModuleType("pm")
    pm.lazy_installs_allowed = lambda: installs
    monkeypatch.setitem(sys.modules, "pm", pm)
    checks = iter(satisfied)
    monkeypatch.setattr(adapter_module, "check_requirements", lambda: next(checks))
    monkeypatch.setattr(
        adapter_module.shutil, "which", lambda *a, **k: "/bin/npm" if npm else None
    )

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=result)

    monkeypatch.setattr(adapter_module.subprocess, "run", run)
    return calls


def test_ensure_requirements_already_satisfied(adapter_module, monkeypatch):
    calls = ensure_env(adapter_module, monkeypatch, satisfied=[True], npm=True)
    assert adapter_module.ensure_requirements()
    assert not calls


def test_ensure_requirements_installs_disabled(adapter_module, monkeypatch, caplog):
    calls = ensure_env(
        adapter_module, monkeypatch, satisfied=[False], npm=True, installs=False
    )
    with caplog.at_level(logging.WARNING):
        assert not adapter_module.ensure_requirements()
    assert not calls
    assert "installs are disabled" in caplog.text


def test_ensure_requirements_npm_missing(adapter_module, monkeypatch):
    calls = ensure_env(adapter_module, monkeypatch, satisfied=[False], npm=False)
    assert not adapter_module.ensure_requirements()
    assert not calls


def test_ensure_requirements_npm_fails(adapter_module, monkeypatch):
    ensure_env(adapter_module, monkeypatch, satisfied=[False], npm=True, result=1)
    assert not adapter_module.ensure_requirements()


@pytest.mark.parametrize(
    "exc", [OSError("boom"), subprocess.TimeoutExpired("npm", 900)]
)
def test_ensure_requirements_npm_raises(adapter_module, monkeypatch, caplog, exc):
    ensure_env(adapter_module, monkeypatch, satisfied=[False], npm=True)

    def run(cmd, **kwargs):
        raise exc

    monkeypatch.setattr(adapter_module.subprocess, "run", run)
    with caplog.at_level(logging.WARNING):
        assert not adapter_module.ensure_requirements()
    assert type(exc).__name__ in caplog.text


def test_ensure_requirements_npm_succeeds(adapter_module, monkeypatch):
    calls = ensure_env(
        adapter_module, monkeypatch, satisfied=[False, True], npm=True, result=0
    )
    assert adapter_module.ensure_requirements()
    cmd, kwargs = calls[0]
    assert cmd[:2] == ["npm", "ci"]
    assert kwargs["cwd"] == Path(adapter_module.__file__).resolve().parent
    assert kwargs["timeout"] == 900


@pytest.mark.asyncio
async def test_admission_empty_allowlist(adapter_module, monkeypatch):
    pairing(monkeypatch, {"paired"})
    closed = {"allow_all_users": False}
    adapter, _, received = make_adapter(adapter_module, closed)
    await adapter._dispatch(message(id="dm", isDm=True, body="hi", reasons=[]))
    await adapter._dispatch(message(id="room"))
    assert received == []
    await adapter._dispatch(message(id="paired", authorId="paired", isDm=True))
    assert len(received) == 1
    adapter, _, received = make_adapter(
        adapter_module, {**closed, "allowed_channels": ["room"]}
    )
    await adapter._dispatch(message(id="room"))  # a watched room grants no access
    assert received == []
    monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
    adapter, _, received = make_adapter(adapter_module, closed)
    await adapter._dispatch(message())
    assert len(received) == 1


@pytest.mark.asyncio
async def test_gateway_allowed_users_not_honoured_like_discord(
    adapter_module, monkeypatch, caplog
):
    pairing(monkeypatch, set())
    monkeypatch.setenv("GATEWAY_ALLOWED_USERS", "alice")
    adapter, _, received = make_adapter(adapter_module, {"allow_all_users": False})
    with caplog.at_level(logging.WARNING):
        await adapter._dispatch(message(authorId="alice"))
    assert not received
    assert "no allowlist is configured" in caplog.text


@pytest.mark.parametrize("token", ["on", "off"])
def test_bool_rejects_on_off(adapter_module, token):
    assert adapter_module._bool(token, True) is True
    assert adapter_module._bool(token, False) is False


@pytest.mark.asyncio
async def test_allow_bots_skips_human_allowlist(adapter_module):
    adapter, _, received = make_adapter(
        adapter_module, {"allow_all_users": False, "allow_bots": "all"}
    )
    await adapter._dispatch(message(authorIsBot=True))
    assert len(received) == 1


@pytest.mark.asyncio
async def test_other_mentions_dropped(adapter_module):
    adapter, _, received = make_adapter(adapter_module)
    cases = {
        "bot": {"reasons": [], "mentionsOthers": True, "mentionsOtherBot": True},
        "human": {"reasons": [], "mentionsOthers": True},
        "self": {"mentionsOthers": True, "mentionsOtherBot": True},  # reasons: mention
        "dm": {"isDm": True, "reasons": [], "mentionsOthers": True},
        "none": {"reasons": ["reply"]},
    }
    for ident, change in cases.items():
        await adapter._dispatch(message(id=ident, **change))
    assert [e.message_id for e in received] == ["self", "dm", "none"]
    # Human mention of others passes in a joined thread, free room, or with the option off.
    adapter, _, received = make_adapter(
        adapter_module, {"free_response_channels": ["room"]}
    )
    await adapter._dispatch(message(reasons=[], mentionsOthers=True))
    assert len(received) == 1
    adapter, _, received = make_adapter(adapter_module, {"ignore_no_mention": False})
    await adapter._dispatch(message(reasons=["reply"], mentionsOthers=True))
    assert len(received) == 1
    adapter, _, received = make_adapter(adapter_module)
    await adapter._dispatch(message(id="a", threadRootId="t"))
    await adapter._dispatch(
        message(id="b", threadRootId="t", reasons=[], mentionsOthers=True)
    )
    assert [e.message_id for e in received] == ["a", "b"]


@pytest.mark.asyncio
async def test_reactions(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    await adapter._dispatch(message())
    event = received[0]
    await adapter.on_processing_start(event)
    await adapter._remove_reaction("room", "msg")
    await adapter._add_reaction("room", "msg", adapter._OK_EMOJI)
    assert bridge.calls == [
        (
            "react",
            {"roomId": "room", "eventId": "msg", "emoji": "eyes", "remove": False},
        ),
        (
            "react",
            {"roomId": "room", "eventId": "msg", "emoji": "eyes", "remove": True},
        ),
        (
            "react",
            {
                "roomId": "room",
                "eventId": "msg",
                "emoji": "white_check_mark",
                "remove": False,
            },
        ),
    ]
    bridge.error = adapter_module.BridgeError(1)
    await adapter.on_processing_start(event)  # failures never raise
    adapter, bridge, received = make_adapter(adapter_module, {"reactions": "false"})
    await adapter._dispatch(message())
    await adapter.on_processing_start(received[0])
    assert not adapter._reactions_enabled() and not bridge.calls


@pytest.mark.asyncio
async def test_participated_thread_skips_mention(adapter_module):
    adapter, _, received = make_adapter(adapter_module, {"auto_thread": False})
    follow = {"body": "more", "reasons": [], "threadRootId": "root"}
    await adapter._dispatch(message(id="a", **follow))
    assert received == []
    await adapter._dispatch(
        message(id="b", threadRootId="root", reasons=["reply"], body="hi")
    )
    await adapter._dispatch(message(id="c", **follow))
    assert [e.message_id for e in received] == ["b", "c"]
    await adapter._dispatch(message(id="d", **{**follow, "threadRootId": "other"}))
    assert len(received) == 2


@pytest.mark.asyncio
async def test_send_contract_and_sdk_owns_chunks(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    bridge.result = {"ids": ["first", "last"]}
    result = await adapter.send(
        "room", "x" * 9000, reply_to="anchor", metadata={"thread_id": "root"}
    )
    assert result.success and result.message_id == "last"
    assert result.continuation_message_ids == ("first",)
    assert bridge.calls[-1] == (
        "send",
        {
            "roomId": "room",
            "body": "x" * 9000,
            "inReplyTo": "anchor",
            "threadRootId": "root",
        },
    )


@pytest.mark.asyncio
async def test_send_breaks_room_pings(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    await adapter.send(
        "room",
        "@all @HERE @alice x@all.com @allison either/@all _@all_ __@here__ @All. https://h/@all",
    )
    assert bridge.calls[-1][1]["body"] == (
        "@\u2060all @\u2060HERE @alice x@\u2060all.com @allison either/@\u2060all "
        "_@\u2060all_ __@\u2060here__ @\u2060All. https://h/@\u2060all"
    )


@pytest.mark.asyncio
async def test_send_breaks_unicode_case_fold_pings(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    await adapter.send("room", "@all\u212a @here\u017f")
    assert bridge.calls[-1][1]["body"] == "@\u2060all\u212a @\u2060here\u017f"


@pytest.mark.asyncio
async def test_upload_caption_capped_to_edit_bytes(adapter_module, tmp_path):
    adapter, bridge, _ = make_adapter(adapter_module)
    path = tmp_path / "f"
    path.write_bytes(b"x")
    await adapter.send_document("room", str(path), caption="\u00e9" * 6000)
    body = bridge.calls[-1][1]["body"]
    assert 0 < len(body.encode()) <= 10000


@pytest.mark.asyncio
async def test_reply_never_auto_threads(adapter_module):
    adapter, _, received = make_adapter(adapter_module)
    await adapter._dispatch(message(inReplyTo="other"))
    assert received[0].source.thread_id is None


@pytest.mark.asyncio
async def test_star_wildcards(adapter_module):
    adapter, _, received = make_adapter(
        adapter_module, {"allowed_channels": ["*"], "free_response_channels": ["*"]}
    )
    await adapter._dispatch(message(roomId="any", body="hi", reasons=[]))
    assert received[0].source.thread_id is None  # free room: no auto-thread


@pytest.mark.asyncio
async def test_backfill_star_scans_every_known_room(adapter_module):
    adapter, bridge, _ = _backfill_adapter(
        adapter_module, missed_message_backfill_channels=["*"]
    )
    adapter._rooms = {"r1": {}, "r2": {}}
    await adapter._backfill()
    assert sorted(p["roomId"] for m, p in bridge.calls if m == "history") == [
        "r1",
        "r2",
    ]


@pytest.mark.asyncio
async def test_edit_maps_to_bridge_and_breaks_pings(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    result = await adapter.edit_message(
        "room", "ev", "hi @all", finalize=True, metadata={"thread_id": "t"}
    )
    assert result.success and result.message_id == "ev"
    assert bridge.calls[-1] == (
        "edit",
        {"roomId": "room", "eventId": "ev", "body": "hi @\u2060all"},
    )


@pytest.mark.asyncio
async def test_edit_midstream_oversize_truncates_and_dedups(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    big = "word " * 3000
    assert (await adapter.edit_message("room", "ev", big)).success
    assert len(bridge.calls[-1][1]["body"].encode()) <= 10000
    n = len(bridge.calls)
    assert (await adapter.edit_message("room", "ev", big + "more")).success
    assert len(bridge.calls) == n


@pytest.mark.asyncio
async def test_edit_fits_chatto_byte_limit(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    assert (await adapter.edit_message("room", "ev", "\u4e2d" * 5000)).success
    body = bridge.calls[-1][1]["body"]
    assert 0 < len(body.encode()) <= 10000 and len(body) < 5000


@pytest.mark.asyncio
async def test_edit_finalize_oversize_sends_remainder(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    bridge.result = {"ids": ["new"]}
    result = await adapter.edit_message(
        "room", "ev", "word " * 3000, finalize=True, metadata={"thread_id": "t"}
    )
    assert result.success and result.message_id == "new"
    assert result.continuation_message_ids == ("new",)
    assert bridge.calls[0][0] == "edit"
    assert bridge.calls[1][0] == "send"
    assert bridge.calls[1][1]["threadRootId"] == "t"
    assert bridge.calls[1][1]["inReplyTo"] == "ev"


@pytest.mark.asyncio
async def test_edit_finalize_partial_overflow_still_succeeds(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    edit_only = bridge.request

    async def request(method, params=None):
        if method == "send":
            raise adapter_module.BridgeError("TIMEOUT")
        return await edit_only(method, params)

    bridge.request = request
    result = await adapter.edit_message("room", "ev", "word " * 3000, finalize=True)
    # Like Discord: report what was delivered so Hermes does not resend everything.
    assert result.success and result.message_id == "ev"
    assert result.continuation_message_ids == ()
    assert result.raw_response == {
        "partial_overflow": True,
        "delivered_chunks": 1,
        "total_chunks": 2,
        "last_message_id": "ev",
        "continuation_message_ids": (),
    }


@pytest.mark.asyncio
async def test_edit_bridge_error_fails(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    bridge.error = adapter_module.BridgeError("TIMEOUT")
    assert not (await adapter.edit_message("room", "ev", "x")).success


@pytest.mark.asyncio
async def test_failed_send_is_not_retryable_success(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    bridge.error = adapter_module.BridgeError("TIMEOUT")
    result = await adapter.send("room", "hello")
    assert not result.success and not result.retryable
    assert "TIMEOUT" in result.error
    # Hermes must not resend an ambiguous write (SDK chunks can partly succeed).
    assert adapter._send_retry_is_final(result)


@pytest.mark.asyncio
async def test_standalone_hermes_signature_no_realtime(adapter_module, monkeypatch):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    bridge = FakeBridge()
    monkeypatch.setattr(adapter_module, "SDKBridge", lambda: bridge)
    config = SimpleNamespace(extra={"url": "https://chat.example"})
    result = await adapter_module._standalone_send(
        config, "room", "cron", thread_id="root"
    )
    assert result["success"] and result["message_id"] == "sent"
    assert bridge.calls[0][1]["realtime"] is False
    assert bridge.calls[-1] == (
        "send",
        {"roomId": "room", "body": "cron", "threadRootId": "root"},
    )
    assert bridge.closed


@pytest.mark.asyncio
async def test_status_and_invalid_init_cleanup(adapter_module, monkeypatch):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    adapter, bridge, _ = make_adapter(adapter_module)
    bridge.error = adapter_module.BridgeError("unauthenticated")
    assert not await adapter.connect()
    assert bridge.closed
    assert not adapter._running


def test_register_and_yaml_config_use_public_contract(adapter_module):
    registered = {}
    ctx = SimpleNamespace(register_platform=lambda **kwargs: registered.update(kwargs))
    adapter_module.register(ctx)
    assert registered["required_env"] == ["CHATTO_URL", "CHATTO_API_KEY"]
    assert registered["ensure_deps_fn"] is adapter_module.ensure_requirements
    assert registered["setup_fn"] is adapter_module.interactive_setup
    assert registered["standalone_sender_fn"] is adapter_module._standalone_send
    assert registered["max_message_length"] == 8000
    assert registered["allow_bots_env"] == "CHATTO_ALLOW_BOTS"
    merged = registered["apply_yaml_config_fn"](
        {}, {"extra": {"allow_all_users": False, "allowed_users": ["alice"]}}
    )
    assert merged == {"allow_all_users": False, "allowed_users": ["alice"]}
    split = registered["target_ref_syntax_fn"]
    room, thread = "R0123456789abcd", "E0123456789abcd"
    assert split(room) == (room, None)
    assert split(f"{room}:{thread}") == (room, thread)
    assert split(f" {room} ") == (room, None)
    assert split("reports") is None
    assert split(f"{room}:") is None
    assert split(f"{room}:x:y") is None
    dm = "abcdef01234567"
    assert split(dm) == (dm, None)
    assert split(f"{dm}:{thread}") == (dm, thread)
    assert split("ABCDEF01234567") is None


@pytest.mark.asyncio
async def test_reconnect_replaces_owned_closed_bridge(adapter_module, monkeypatch):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    bridges = []

    def factory():
        bridge = FakeBridge()
        bridges.append(bridge)
        return bridge

    monkeypatch.setattr(adapter_module, "SDKBridge", factory)
    adapter = adapter_module.ChattoAdapter(
        SimpleNamespace(extra={"url": "https://chat.example"})
    )
    assert await adapter.connect()
    await adapter.disconnect()
    assert bridges[0].closed
    assert await adapter.connect(is_reconnect=True)
    assert len(bridges) == 2 and not bridges[1].closed
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_typing_preserves_thread_scope(adapter_module):
    adapter, bridge, _ = make_adapter(adapter_module)
    await adapter.send_typing("room", metadata={"thread_id": "root"})
    assert bridge.calls[-1] == ("typing", {"roomId": "room", "threadRootId": "root"})


@pytest.mark.asyncio
async def test_cron_media_uploads_after_text(adapter_module, monkeypatch, tmp_path):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    bridge = FakeBridge()
    monkeypatch.setattr(adapter_module, "SDKBridge", lambda: bridge)
    f = tmp_path / "a.png"
    f.write_bytes(b"x")
    result = await adapter_module._standalone_send(
        SimpleNamespace(extra={"url": "https://chat.example"}),
        "room",
        "text",
        thread_id="root",
        media_files=[(str(f), False)],
    )
    assert result["success"] and result["message_ids"] == ["sent", "sent"]
    assert bridge.calls[0][1]["realtime"] is False
    assert [c[0] for c in bridge.calls[1:]] == ["send", "upload"]
    assert bridge.calls[2][1] == {
        "roomId": "room",
        "path": str(f),
        "filename": "a.png",
        "contentType": "image/png",
        "body": "",
        "threadRootId": "root",
    }
    assert bridge.closed


@pytest.mark.asyncio
async def test_inbound_unknown_media_kind_defaults_to_document(
    adapter_module, monkeypatch
):
    adapter, bridge, received = make_adapter(adapter_module)
    _download_bridge(bridge)

    async def cache(data, **kwargs):
        return SimpleNamespace(path="/cache/x", media_type="x/y", kind="sticker")

    monkeypatch.setattr(adapter_module, "cache_media_bytes_async", cache)
    att = {"id": "att", "filename": "a.png", "contentType": "image/png"}
    await adapter._dispatch(message(body="", isDm=True, reasons=[], attachments=[att]))
    await drain(adapter)
    assert received[0].message_type.name == "DOCUMENT"


@pytest.mark.asyncio
async def test_token_lock_release_and_failed_acquire(adapter_module, monkeypatch):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    adapter, bridge, _ = make_adapter(adapter_module)
    assert await adapter.connect()
    scope, identity, desc = adapter.lock_calls[0][1:]
    assert (scope, desc) == ("chatto", "Chatto bot key")
    assert identity == "https://chat.example\ntest-bot-key"
    await adapter.disconnect()
    assert adapter.lock_calls[-1] == ("release",)

    adapter, bridge, _ = make_adapter(adapter_module)
    adapter._acquire_platform_lock = lambda *args: False
    assert not await adapter.connect()
    assert not bridge.calls


@pytest.mark.asyncio
async def test_bot_messages_follow_allow_bots(adapter_module):
    adapter, _, received = make_adapter(adapter_module)
    await adapter._dispatch(message(id="a", authorIsBot=True))
    assert received == []
    await adapter._dispatch(message(id="h"))
    assert received[0].source.is_bot is False

    adapter, _, received = make_adapter(adapter_module, {"allow_bots": "mentions"})
    await adapter._dispatch(message(id="n", authorIsBot=True, body="hi", reasons=[]))
    await adapter._dispatch(message(id="r", authorIsBot=True, reasons=["reply"]))
    assert received == []
    await adapter._dispatch(message(id="m", authorIsBot=True))
    assert received[0].source.is_bot is True

    adapter, _, received = make_adapter(adapter_module, {"allow_bots": "all"})
    await adapter._dispatch(message(id="x", authorIsBot=True, reasons=["reply"]))
    await adapter._dispatch(message(id="y", authorIsBot=True, body="hi", reasons=[]))
    assert len(received) == 1 and received[0].source.is_bot is True

    # Once bots are listed, only listed bot IDs pass; unknown authors are dropped.
    adapter, _, received = make_adapter(
        adapter_module, {"allow_bots": "all", "allowed_bots": ["notifier"]}
    )
    await adapter._dispatch(message(id="o", authorId="other", authorIsBot=True))
    await adapter._dispatch(message(id="u", authorId="who", authorUnknown=True))
    await adapter._dispatch(message(id="l", authorId="notifier", authorIsBot=True))
    assert [e.message_id for e in received] == ["l"]


@pytest.mark.asyncio
async def test_channel_prompt_and_skills_attached(adapter_module):
    extra = {
        "allow_bots": "all",
        "channel_prompts": {"room": "P"},
        "channel_skill_bindings": [{"id": "room", "skills": ["s1"]}],
    }
    adapter, _, received = make_adapter(adapter_module, extra)
    await adapter._dispatch(message(id="a"))
    await adapter._dispatch(message(id="b", threadRootId="a", inReplyTo="a"))
    await adapter._dispatch(message(id="c", authorIsBot=True))
    await adapter._dispatch(message(id="d", roomId="other"))
    assert [e.message_id for e in received] == ["a", "b", "c", "d"]
    for event in received[:3]:
        assert (event.channel_prompt, event.auto_skill) == ("P", ["s1"])
    assert (received[3].channel_prompt, received[3].auto_skill) == (None, None)


def _download_bridge(bridge, **got):
    got = {"filename": "a.png", "contentType": "image/png", "data": "AAEC", **got}

    async def request(method, params=None, timeout=None):
        bridge.calls.append((method, params))
        bridge.timeouts[method] = timeout
        if bridge.error:
            raise bridge.error
        return got

    bridge.request = request


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime", "name", "kind", "cached"),
    [
        ("image/png", "a.png", "PHOTO", "/cache/image:3:a.png"),
        ("audio/ogg", "a.ogg", "AUDIO", "/cache/audio:3:a.ogg"),
        ("video/mp4", "a.mp4", "VIDEO", "/cache/video:3:a.mp4"),
        ("application/pdf", "a.pdf", "DOCUMENT", "/cache/document:3:a.pdf"),
    ],
)
async def test_inbound_attachment_cached_without_text(
    adapter_module, mime, name, kind, cached
):
    adapter, bridge, received = make_adapter(adapter_module)
    _download_bridge(bridge, filename=name, contentType=mime)
    att = {"id": "att", "filename": name, "contentType": mime}
    await adapter._dispatch(message(body="", isDm=True, reasons=[], attachments=[att]))
    await drain(adapter)
    event = received[0]
    assert event.text == "" and event.message_type.name == kind
    assert event.media_types == [mime] and event.media_urls == [cached]
    assert bridge.calls == [("download", {"roomId": "room", "attachmentId": "att"})]


@pytest.mark.asyncio
async def test_inbound_gate_runs_before_download(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    att = {"id": "att", "filename": "a.png", "contentType": "image/png"}
    await adapter._dispatch(message(reasons=[], attachments=[att]))
    assert received == [] and bridge.calls == []


@pytest.mark.asyncio
async def test_inbound_failed_download_keeps_text_and_drops_empty(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    _download_bridge(bridge)
    bridge.error = adapter_module.BridgeError("RESOURCE_EXHAUSTED")
    att = {"id": "att", "filename": "a.png", "contentType": "image/png"}
    await adapter._dispatch(message(id="a", attachments=[att]))
    await adapter._dispatch(message(id="b", body="", attachments=[att]))
    await drain(adapter)
    assert [e.message_id for e in received] == ["a"] and received[0].media_urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "kwargs", "name"),
    [
        ("send_image_file", {}, "f"),
        ("send_voice", {}, "f"),
        ("send_video", {}, "f"),
        ("send_document", {"file_name": "r.pdf"}, "r.pdf"),
    ],
)
async def test_send_media_maps_to_upload(
    adapter_module, tmp_path, method, kwargs, name
):
    adapter, bridge, _ = make_adapter(adapter_module)
    path = tmp_path / "f"
    path.write_bytes(b"x")
    result = await getattr(adapter, method)(
        "room",
        str(path),
        caption="hi @all",
        reply_to="anchor",
        metadata={"thread_id": "root"},
        **kwargs,
    )
    assert result.success and result.message_id == "sent"
    method_name, params = bridge.calls[-1]
    assert method_name == "upload" and bridge.timeouts["upload"] == 300
    assert params["body"] == "hi @⁠all" and params["inReplyTo"] == "anchor"
    assert params["threadRootId"] == "root" and params["path"] == str(path)
    assert params["filename"] == name


@pytest.mark.asyncio
async def test_send_media_rejects_missing_file(adapter_module, tmp_path):
    adapter, bridge, _ = make_adapter(adapter_module)
    missing = await adapter.send_image_file("room", str(tmp_path / "none.png"))
    assert not missing.success and bridge.calls == []


@pytest.mark.asyncio
async def test_attachment_lookup_happens_only_after_gating(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    live = message()
    del live["attachments"]  # live frames carry no attachment list
    await adapter._dispatch({**live, "id": "gated", "reasons": []})
    assert received == [] and bridge.calls == []
    bridge.result = {
        "attachments": [{"id": "att", "filename": "a.png", "contentType": "image/png"}]
    }
    await adapter._dispatch(live)
    await drain(adapter)
    assert [c[0] for c in bridge.calls[:2]] == ["attachments", "download"]
    assert bridge.calls[0][1] == {"roomId": "room", "messageId": "msg"}
    assert bridge.timeouts["attachments"] == 5 and bridge.timeouts["download"] == 35
    # A failed lookup keeps the text; no text and no media is dropped.
    bridge.error = adapter_module.BridgeError("RESOURCE_EXHAUSTED")
    await adapter._dispatch({**live, "id": "t"})
    await adapter._dispatch({**live, "id": "e", "body": ""})
    await drain(adapter)
    assert [e.message_id for e in received] == ["msg", "t"]


def _bot(ident, **kwargs):
    fields = {"id": ident, "authorId": "bot", "reasons": [], "body": "done", **kwargs}
    return message(**fields)


def _backfill_adapter(adapter_module, **extra):
    adapter, bridge, received = make_adapter(
        adapter_module,
        {"missed_message_backfill": True, "allowed_channels": ["room"], **extra},
    )
    adapter._viewer_id = "bot"
    return adapter, bridge, received


@pytest.mark.asyncio
async def test_backfill_disabled_by_default(adapter_module, monkeypatch):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    adapter, bridge, received = make_adapter(
        adapter_module, {"allowed_channels": ["room"]}
    )
    bridge.history[("room", "")] = [message()]
    assert adapter._ledger is None
    await adapter.connect()
    await bridge.status_queue.put({"state": "ready"})
    await asyncio.sleep(0.01)
    assert adapter._backfill_task is None and received == []
    assert not [c for c in bridge.calls if c[0] == "history"]
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_backfill_redispatches_unanswered_once_and_skips_the_rest(adapter_module):
    adapter, bridge, received = _backfill_adapter(
        adapter_module, missed_message_backfill_max_attempts=2
    )
    adapter._ledger.mark("complete", "responded")
    adapter._ledger.mark("spent", "queued", attempt=True)
    adapter._ledger.mark("spent", "failed", attempt=True)
    adapter._dedup.is_duplicate("live")
    bridge.history[("room", "")] = [
        message(id="complete"),
        message(id="spent"),
        message(id="live"),
        message(id="answered"),
        _bot("reply"),  # answers the room messages before it, not those after
        message(id="missed"),
        message(id="gated", reasons=[]),  # not mentioned: normal gates drop it
        message(id="thread-answered"),
        _bot("note", threadRootId="other"),  # another scope: no answer
    ]
    bridge.history[("room", "thread-answered")] = [_bot("t1")]
    bridge.history[("room", "missed")] = [
        _bot("n", body="The agent is down right now")  # a down notice is no answer
    ]
    await adapter._backfill()
    assert [e.message_id for e in received] == ["missed"]
    assert adapter._ledger.state("missed")[:2] == ("queued", 1)
    await adapter._backfill()  # live dedup now holds it
    assert [e.message_id for e in received] == ["missed"]
    assert adapter._ledger.state("gated") is None


@pytest.mark.asyncio
async def test_backfill_skips_when_ledger_unavailable(adapter_module):
    adapter, bridge, received = _backfill_adapter(adapter_module)
    adapter._ledger.available = lambda: False
    bridge.history[("room", "")] = [message(id="missed")]
    await adapter._backfill()
    assert received == []
    assert not [c for c in bridge.calls if c[0] == "history"]


@pytest.mark.asyncio
async def test_backfill_honours_max_dispatches_and_window_args(adapter_module):
    adapter, bridge, received = _backfill_adapter(
        adapter_module,
        missed_message_backfill_max_dispatches=1,
        missed_message_backfill_window_seconds=5,
        missed_message_backfill_limit=9999,
    )
    bridge.history[("room", "")] = [message(id="a"), message(id="b")]
    await adapter._backfill()
    assert [e.message_id for e in received] == ["a"]
    first = bridge.calls[0]
    assert first[0] == "history" and first[1]["windowSeconds"] == 60.0
    assert first[1]["limit"] == 500


@pytest.mark.asyncio
async def test_backfill_defaults_to_watched_rooms_and_starts_on_ready(
    adapter_module, monkeypatch
):
    monkeypatch.setenv("CHATTO_API_KEY", "test-bot-key")
    adapter, bridge, received = _backfill_adapter(adapter_module)
    bridge.history[("room", "")] = [message(id="m")]
    await adapter.connect()
    await bridge.status_queue.put({"state": "ready"})
    for _ in range(200):
        if received:
            break
        await asyncio.sleep(0.01)
    assert [e.message_id for e in received] == ["m"]
    await adapter.disconnect()
    assert adapter._backfill_task.done()


@pytest.mark.asyncio
async def test_ledger_marks_responded_on_success(adapter_module):
    adapter, bridge, received = _backfill_adapter(adapter_module)
    await adapter._dispatch(message())
    event = received[0]
    await adapter.on_processing_start(event)
    assert adapter._ledger.state("msg")[0] == "processing"
    outcome = adapter_module.ProcessingOutcome
    await adapter.on_processing_complete(event, outcome.FAILURE)
    assert adapter._ledger.state("msg")[0] == "processing"
    await adapter.on_processing_complete(event, outcome.SUCCESS)
    assert adapter._ledger.state("msg")[0] == "responded"
    assert [c[1]["remove"] for c in bridge.calls if c[0] == "react"][-2:] == [
        True,
        False,
    ]  # base reaction swap still runs


@pytest.mark.asyncio
async def test_backfill_skips_ambient_other_mentions_and_in_flight(adapter_module):
    adapter, bridge, received = _backfill_adapter(adapter_module, require_mention=False)
    adapter._ledger.mark("busy", "processing")
    adapter._ledger.mark("stale", "processing")
    old = "2020-01-01T00:00:00+00:00"
    adapter._ledger._call(
        lambda c: c.execute(
            "UPDATE chatto_messages SET updated_at=? WHERE message_id='stale'", (old,)
        )
    )
    bridge.history[("room", "")] = [
        message(id="other", reasons=[], mentionsOthers=True),  # live drops it too
        message(id="busy"),  # a live turn still owns it
        message(id="stale"),  # claim expired
        message(id="unknown", reasons=[], authorUnknown=True),  # fails closed
    ]
    await adapter._backfill()
    assert [e.message_id for e in received] == ["stale"]
    asked = [c[1]["threadRootId"] for c in bridge.calls if c[0] == "history"]
    assert asked == ["", "stale"]  # no thread fetch for dropped or claimed messages


@pytest.mark.asyncio
async def test_unknown_author_dropped_unless_allow_bots_all(adapter_module):
    adapter, _, received = make_adapter(adapter_module)
    await adapter._dispatch(message(authorUnknown=True))
    assert received == []
    adapter, _, received = make_adapter(adapter_module, {"allow_bots": "all"})
    await adapter._dispatch(message(authorUnknown=True))
    assert len(received) == 1


@pytest.mark.asyncio
async def test_slow_download_does_not_block_receive_loop(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    gate = asyncio.Event()

    async def request(method, params=None, timeout=None):
        await gate.wait()
        return {"data": "YWJj", "filename": "a.png", "contentType": "image/png"}

    bridge.request = request
    att = {"id": "att", "filename": "a.png", "contentType": "image/png"}
    live = message(attachments=[att])
    assert await adapter._dispatch(live)
    assert received == [] and len(adapter._background) == 1
    gate.set()
    await drain(adapter)
    assert len(received) == 1 and not adapter._background
    gate.clear()
    await adapter._dispatch({**live, "id": "again"})
    await adapter.disconnect()  # cancels what is still running
    assert not adapter._background


@pytest.mark.asyncio
async def test_failure_outcome_and_disabled_reactions(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    await adapter._dispatch(message())
    await adapter.on_processing_complete(
        received[0], adapter_module.ProcessingOutcome.FAILURE
    )
    assert [(c[1]["emoji"], c[1]["remove"]) for c in bridge.calls] == [
        ("eyes", True),
        ("x", False),
    ]
    adapter, bridge, received = make_adapter(adapter_module, {"reactions": "false"})
    await adapter._dispatch(message())
    await adapter.on_processing_complete(
        received[0], adapter_module.ProcessingOutcome.SUCCESS
    )
    assert bridge.calls == []


@pytest.mark.asyncio
async def test_preview_cache_is_bounded(adapter_module):
    adapter, _, _ = make_adapter(adapter_module)
    for i in range(300):
        await adapter.edit_message("room", f"ev{i}", "word " * 3000)
    assert len(adapter._last_preview) == 256


def test_ledger_file_is_private(adapter_module, tmp_path):
    store = adapter_module.RecoveryStore(tmp_path)
    store.mark("m", "queued")
    assert (
        tmp_path / "gateway/chatto_message_recovery.db"
    ).stat().st_mode & 0o777 == 0o600


def test_ledger_tightens_existing_file_mode(adapter_module, tmp_path):
    path = tmp_path / "gateway/chatto_message_recovery.db"
    path.parent.mkdir()
    path.touch(mode=0o644)
    path.chmod(0o644)
    adapter_module.RecoveryStore(tmp_path).mark("m", "queued")
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_leading_mention_strip_follows_chatto_handles(adapter_module):
    adapter, _, received = make_adapter(adapter_module)
    for ident, body in (
        ("a", "@helper. hi"),
        ("b", "@HELPER hi"),
        ("c", "@helper.x hi"),
        ("d", "@helper-x hi"),
    ):
        await adapter._dispatch(message(id=ident, body=body))
    assert [e.text for e in received] == [". hi", "hi", "@helper.x hi", "@helper-x hi"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "warns"),
    [
        ("http://chat.example", True),
        ("https://chat.example", False),
        ("http://localhost:3000", False),
        ("http://127.0.0.5", False),
        ("http://[::1]:3000", False),
    ],
)
async def test_plain_http_warns_for_non_loopback(adapter_module, caplog, url, warns):
    adapter, _, _ = make_adapter(adapter_module, {"url": url})
    adapter._api_key = "test-bot-key"
    await adapter.connect()
    await adapter.disconnect()
    assert ("plain http" in caplog.text) is warns
    assert "test-bot-key" not in caplog.text and url not in caplog.text


@pytest.mark.parametrize(
    ("url", "clear"),
    [
        ("https://x", False),
        ("http://127.0.0.1:8080", False),
        ("http://localhost", False),
        ("http://[::1]:80", False),
        ("http://chat.example.com", True),
        ("HTTP://chat.example.com", True),
        ("http://HOST\\@127.0.0.1", True),
        ("http://127.0.0.1 x", True),
        ("http://[::1", True),
    ],
)
def test_key_sent_in_clear(adapter_module, url, clear):
    assert adapter_module.key_sent_in_clear(url) is clear


@pytest.mark.asyncio
async def test_text_messages_keep_arrival_order(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    first, second = message(), message()
    for m, ident in ((first, "a"), (second, "b")):
        del m["attachments"]
        m["id"] = ident
    bridge.result = {"attachments": []}
    await adapter._dispatch(first)
    await adapter._dispatch(second)
    assert [e.message_id for e in received] == ["a", "b"] and not adapter._background


@pytest.mark.asyncio
async def test_downloads_are_limited_to_two_at_once(adapter_module):
    adapter, bridge, received = make_adapter(adapter_module)
    running = peak = 0

    async def request(method, params=None, timeout=None):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return {"data": "YWJj", "filename": "a.png", "contentType": "image/png"}

    bridge.request = request
    att = {"id": "att", "filename": "a.png", "contentType": "image/png"}
    for i in range(5):
        await adapter._dispatch(message(id=f"m{i}", attachments=[att]))
    await drain(adapter)
    assert len(received) == 5 and peak == 2


@pytest.mark.asyncio
async def test_backfill_cooldown(adapter_module, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter, bridge, _ = make_adapter(adapter_module, {"missed_message_backfill": True})
    runs = []

    async def backfill():
        runs.append(1)

    adapter._backfill = backfill
    monkeypatch.setattr(adapter_module, "_BACKFILL_COOLDOWN", 0.05)
    task = asyncio.create_task(adapter._statuses())
    for _ in range(3):  # later readies land inside the cooldown: one deferred scan
        bridge.status_queue.put_nowait({"state": "ready"})
        await asyncio.sleep(0.01)
    assert len(runs) == 1
    await asyncio.sleep(0.1)  # the deferred scan runs once the cooldown ends
    await drain(adapter)
    task.cancel()
    assert len(runs) == 2


@pytest.mark.asyncio
async def test_thread_check_requests_bare_history(
    adapter_module, monkeypatch, tmp_path
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter, bridge, _ = make_adapter(adapter_module, {"missed_message_backfill": True})
    adapter._viewer_id = "bot"
    await adapter._should_backfill(message(id="m1"), [], 1000.0, 3)
    sent = [p for method, p in bridge.calls if method == "history"]
    assert sent and sent[-1]["bare"] is True
