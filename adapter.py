"""Hermes platform adapter; all Chatto transport belongs to the official SDK."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from gateway.config import Platform
from gateway.platforms._shared import (
    apply_yaml_bridge,
    extra_or_secret,
    get_scoped_secret,
)
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    ProcessingOutcome,
    SendResult,
    cache_media_bytes_async,
    resolve_channel_prompt,
    resolve_channel_skills,
)
from gateway.platforms.helpers import (
    MessageDeduplicator,
    ThreadParticipationTracker,
    bounded_put,
)

from .bridge import BridgeError, SDKBridge, child_env
from .onboarding import interactive_setup
from .recovery import RecoveryStore

logger = logging.getLogger(__name__)
_MEDIA_TYPES = {
    "image": MessageType.PHOTO,
    "audio": MessageType.AUDIO,
    "video": MessageType.VIDEO,
    "document": MessageType.DOCUMENT,
}
# Discord's active-claim window: a queued/processing row this fresh is still in flight.
_CLAIM_SECONDS = 600
_PREVIEW_CAP = 256
_BACKFILL_COOLDOWN = (
    60.0  # seconds between backfill starts, so reconnect storms do not rescan
)
# Chatto's `MaxMessageBodyLength` is 10000 UTF-8 bytes, not characters.
_MAX_EDIT_BYTES = 10000
# Uploads and history lookups outlast the bridge's default 30 s. Downloads do not use this:
# the SDK caps them at 10 MiB and times them out at 30 s itself.
_TRANSFER_TIMEOUT = 300
# Like Discord: only explicit outage notices do not count as an answer.
_DOWN_NOTICE = re.compile(
    r"\b(?:hermes|the agent|agent|the gateway|gateway)\s+"
    r"(?:is|was|appears to be|is currently|was currently)\s+"
    r"(?:down|offline|unavailable|not running)\b",
    re.IGNORECASE,
)
# Channel rooms are R+14 (core/ids.go), DM rooms 14 hex (core/dm.go); names fall through to the directory.
_SEND_TARGET_RE = re.compile(
    r"\s*(R[0-9A-Za-z]{14}|[0-9a-f]{14})(?::([0-9A-Za-z]{15}))?\s*"
)
_CONFIG = (
    ("url", "CHATTO_URL", "str"),
    ("allowed_channels", "CHATTO_ALLOWED_CHANNELS", "csv"),
    ("home_channel", "CHATTO_HOME_CHANNEL", "str"),
    ("allowed_users", "CHATTO_ALLOWED_USERS", "csv"),
    ("allow_all_users", "CHATTO_ALLOW_ALL_USERS", "lower"),
    ("require_mention", "CHATTO_REQUIRE_MENTION", "lower"),
    ("auto_thread", "CHATTO_AUTO_THREAD", "lower"),
    ("free_response_channels", "CHATTO_FREE_RESPONSE_CHANNELS", "csv"),
    ("free_response_auto_thread", "CHATTO_FREE_RESPONSE_AUTO_THREAD", "lower"),
    ("no_thread_channels", "CHATTO_NO_THREAD_CHANNELS", "csv"),
    ("shared_session_channels", "CHATTO_SHARED_SESSION_CHANNELS", "csv"),
    ("shared_session_unlabeled", "CHATTO_SHARED_SESSION_UNLABELED", "lower"),
    ("allow_bots", "CHATTO_ALLOW_BOTS", "lower"),
    ("allowed_bots", "CHATTO_ALLOWED_BOTS", "csv"),
    ("ignore_no_mention", "CHATTO_IGNORE_NO_MENTION", "lower"),
    ("reactions", "CHATTO_REACTIONS", "lower"),
    ("missed_message_backfill", "CHATTO_MISSED_MESSAGE_BACKFILL", "lower"),
    (
        "missed_message_backfill_channels",
        "CHATTO_MISSED_MESSAGE_BACKFILL_CHANNELS",
        "csv",
    ),
    (
        "missed_message_backfill_window_seconds",
        "CHATTO_MISSED_MESSAGE_BACKFILL_WINDOW_SECONDS",
        "str",
    ),
    ("missed_message_backfill_limit", "CHATTO_MISSED_MESSAGE_BACKFILL_LIMIT", "str"),
    (
        "missed_message_backfill_max_dispatches",
        "CHATTO_MISSED_MESSAGE_BACKFILL_MAX_DISPATCHES",
        "str",
    ),
    (
        "missed_message_backfill_max_attempts",
        "CHATTO_MISSED_MESSAGE_BACKFILL_MAX_ATTEMPTS",
        "str",
    ),
)


def _bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    token = str(value).strip().lower()
    if token in {"true", "1", "yes"}:
        return True
    if token in {"false", "0", "no"}:
        return False
    return default


# Python's urlsplit and Node's URL parse these differently (`http://a\\@127.0.0.1`).
UNSAFE_URL_CHARS = re.compile(r"[\s\\\x00-\x1f\x7f]")


def key_sent_in_clear(url: str) -> bool:
    """True when the API key would travel over plain http to a non-loopback host."""
    if url.lower().startswith("https://"):
        return False
    if UNSAFE_URL_CHARS.search(url):
        return True
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return True
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host != "localhost"


def _items(value: Any) -> set[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(item).strip() for item in value if str(item).strip()}


def _break_pings(content: str) -> str:
    # Break every @all/@here not followed by a letter or digit. Chatto still pings for
    # `either/@all`, `_@all_` and `__@here__`, so no lookbehind; over-breaking a URL is cosmetic.
    return re.sub(
        r"@(?=(?:all|here)(?![A-Za-z0-9]))",
        "@\u2060",
        content,
        flags=re.IGNORECASE | re.ASCII,  # else Kelvin sign etc. match [A-Za-z]
    )


def _credentials(config) -> tuple[str, str]:
    extra = getattr(config, "extra", {}) or {}
    url = str(extra_or_secret(extra, "url", "CHATTO_URL", "")).strip()
    key = str(get_scoped_secret("CHATTO_API_KEY", "") or "").strip()
    return url, key


def _send_result(result: dict) -> SendResult:
    ids = result.get("ids")
    if (
        not isinstance(ids, list)
        or not ids
        or not all(isinstance(i, str) and i for i in ids)
    ):
        return SendResult(success=False, error="Chatto SDK returned no message receipt")
    return SendResult(
        success=True, message_id=ids[-1], continuation_message_ids=tuple(ids[:-1])
    )


class ChattoAdapter(BasePlatformAdapter):
    """Room policy and Hermes events over a supervised SDK subprocess."""

    MAX_MESSAGE_LENGTH = 8000
    splits_long_messages = True  # SDK postMessage owns its 8,000-codepoint splitting.
    supports_code_blocks = True
    # Chatto reactions are shortcode names without colons; base on_processing_complete swaps them.
    _ACK_EMOJI = "eyes"
    _OK_EMOJI = "white_check_mark"
    _FAIL_EMOJI = "x"

    def __init__(self, config, *, bridge: SDKBridge | None = None):
        super().__init__(config=config, platform=Platform("chatto"))
        self._extra = getattr(config, "extra", {}) or {}
        self._url, self._api_key = _credentials(config)
        self._channels = _items(self._setting("allowed_channels", ""))
        self._free_rooms = _items(self._setting("free_response_channels", ""))
        self._no_thread_rooms = _items(self._setting("no_thread_channels", ""))
        self._shared_rooms = _items(self._setting("shared_session_channels", ""))
        self._shared_unlabeled = _bool(
            self._setting("shared_session_unlabeled", False), False
        )
        self._require_mention = _bool(self._setting("require_mention", True), True)
        self._auto_thread = _bool(self._setting("auto_thread", True), True)
        self._free_auto_thread = _bool(
            self._setting("free_response_auto_thread", False), False
        )
        mode = str(self._setting("allow_bots", "none")).lower()
        self._allow_bots = mode if mode in ("mentions", "all") else "none"
        # Optional: once bots are listed, only those bot user IDs pass the allow_bots mode.
        self._allowed_bots = _items(self._setting("allowed_bots", ""))
        self._ignore_no_mention = _bool(self._setting("ignore_no_mention", True), True)
        self._reactions = _bool(self._setting("reactions", True), True)
        self._owns_bridge = bridge is None
        self._bridge = bridge if bridge is not None else SDKBridge()
        self._bridge_closed = False
        self._viewer_login = ""
        self._viewer_id = ""
        # Like Discord: the ledger exists only while missed-message backfill is enabled.
        self._ledger = (
            RecoveryStore()
            if _bool(self._setting("missed_message_backfill", False), False)
            else None
        )
        self._backfill_task: asyncio.Task | None = None
        self._last_backfill = float("-inf")
        self._downloads = asyncio.Semaphore(
            2
        )  # bounds memory: a download is ~60 MB in Node
        self._rooms: dict[str, dict] = {}
        self._dedup = MessageDeduplicator()
        self._threads = ThreadParticipationTracker("chatto")
        self._tasks: list[asyncio.Task] = []
        self._background: set[asyncio.Task] = set()  # backfill and per-message tasks
        self._last_preview: dict[tuple[str, str], str] = {}
        self._warned_fail_closed = False

    def _setting(self, key: str, default: Any) -> Any:
        env = next(env for name, env, _ in _CONFIG if name == key)
        return extra_or_secret(self._extra, key, env, default)

    def _is_allowed_user(self, user_id: str) -> bool:
        """Mirror Discord: pairing grant, else allowlist, else allow-all."""
        try:
            from gateway.pairing import PairingStore

            if PairingStore().is_approved("chatto", user_id):
                return True
        except Exception:  # noqa: BLE001 - pairing is optional; fail closed.
            logger.debug("Chatto pairing lookup unavailable")
        allowed = _items(self._setting("allowed_users", ""))
        if allowed:
            return "*" in allowed or user_id in allowed
        return _bool(self._setting("allow_all_users", False), False) or _bool(
            get_scoped_secret("GATEWAY_ALLOW_ALL_USERS", ""), False
        )

    def _warn_if_fail_closed_default(self) -> None:
        """Log once when senders are denied and no allowlist is configured."""
        if (
            self._warned_fail_closed
            or _items(self._setting("allowed_users", ""))
            or _bool(self._setting("allow_all_users", False), False)
            or _bool(get_scoped_secret("GATEWAY_ALLOW_ALL_USERS", ""), False)
        ):
            return
        self._warned_fail_closed = True
        logger.warning(
            "Chatto messages are being denied because no allowlist is configured. "
            "Set CHATTO_ALLOWED_USERS (Chatto user IDs) or "
            "CHATTO_ALLOW_ALL_USERS=true for open access."
        )

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self._tasks:
            await self.disconnect()
        if self._bridge_closed and self._owns_bridge:
            self._bridge = SDKBridge()
            self._bridge_closed = False
        if not self._url or not self._api_key:
            logger.error("Chatto requires CHATTO_URL and CHATTO_API_KEY")
            return False
        if key_sent_in_clear(self._url):
            logger.warning(
                "Chatto API key is sent over plain http to a non-loopback host"
            )
        # Hermes hashes the identity itself; the lock file stores only the hash.
        identity = f"{self._url}\n{self._api_key}"
        if not self._acquire_platform_lock("chatto", identity, "Chatto bot key"):
            return False
        try:
            result = await self._bridge.start(self._url, self._api_key)
            self._viewer_login = result["viewer"].get("login", "")
            self._viewer_id = result["viewer"].get("id", "")
            self._rooms = {room["id"]: room for room in result.get("rooms", [])}
            self._mark_connected()
            self._tasks = [
                asyncio.create_task(self._receive()),
                asyncio.create_task(self._statuses()),
            ]
            return True
        except (BridgeError, AttributeError, KeyError, TypeError, ValueError):
            logger.error(
                "Chatto SDK connection failed; check bot key, URL and SDK build"
            )
            await self._bridge.close()
            self._bridge_closed = True
            self._release_platform_lock()
            self._mark_disconnected()
            return False
        except asyncio.CancelledError:
            await self._bridge.close()
            self._bridge_closed = True
            self._release_platform_lock()
            raise

    async def disconnect(self) -> None:
        tasks = [*self._tasks, *self._background]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        await self._bridge.close()
        self._bridge_closed = True
        self._release_platform_lock()
        self._mark_disconnected()

    async def _receive(self) -> None:
        try:
            async for data in self._bridge.messages():
                try:
                    await self._dispatch(data)
                except (KeyError, TypeError, ValueError):
                    logger.warning("Dropped malformed Chatto message")
                except Exception:  # noqa: BLE001 - isolate Hermes handler failures.
                    # Never include inbound text, file paths, or credential-bearing errors.
                    logger.error("Chatto message dispatch failed")
        except BridgeError as exc:
            self._set_fatal_error(
                str(exc.code), str(exc), retryable=exc.code not in (7, 16)
            )
        finally:
            self._mark_disconnected()

    async def _statuses(self) -> None:
        try:
            async for data in self._bridge.statuses():
                state = data.get("state")
                if state == "ready":
                    self._mark_connected()
                    if self._ledger and (
                        self._backfill_task is None or self._backfill_task.done()
                    ):
                        # A ready inside the cooldown defers the scan instead of dropping it.
                        delay = (
                            self._last_backfill + _BACKFILL_COOLDOWN - time.monotonic()
                        )
                        # Tracked so disconnect cancels it; it never blocks connect.
                        self._backfill_task = self._track(self._backfill_after(delay))
                elif state in {"connecting", "reconnecting"}:
                    self._mark_degraded()
        except BridgeError:
            pass  # _receive owns terminal error reporting.
        finally:
            self._mark_disconnected()

    async def _backfill_after(self, delay: float) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        self._last_backfill = time.monotonic()
        await self._backfill()

    def _track(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def _is_free(self, room: str) -> bool:
        return "*" in self._free_rooms or room in self._free_rooms

    def _admits(self, data: dict) -> bool:
        """Policy gates shared by live dispatch and backfill; only side effect is a one-time warning."""
        room, author = data["roomId"], data["authorId"]
        if self._channels and "*" not in self._channels and room not in self._channels:
            return False
        is_dm = data.get("isDm") is True
        reasons = data.get("reasons", [])
        is_bot = data.get("authorIsBot") is True
        # Fail closed: an unresolved author could be a bot.
        if data.get("authorUnknown") is True and (
            self._allow_bots != "all" or self._allowed_bots
        ):
            return False
        if is_bot and (
            self._allow_bots == "none"
            or (self._allowed_bots and author not in self._allowed_bots)
            or (self._allow_bots == "mentions" and "mention" not in reasons)
        ):
            return False
        root = data.get("threadRootId") or None
        if not is_dm and "mention" not in reasons:
            # Like Discord: ignore messages addressed to other bots, or to other users
            # outside a joined thread or free-response room.
            if data.get("mentionsOtherBot") is True:
                return False
            if (
                self._ignore_no_mention
                and data.get("mentionsOthers") is True
                and not (root and root in self._threads)
                and not self._is_free(room)
            ):
                return False
        if (
            self._require_mention
            and not is_dm
            and not (root and root in self._threads)
            and not self._is_free(room)
            and not reasons
        ):
            return False
        # Last: the pairing store reads from disk.
        if not is_bot and not self._is_allowed_user(author):
            logger.debug("Chatto message dropped: sender not allowed")
            self._warn_if_fail_closed_default()
            return False
        return True

    async def _dispatch(self, data: dict, *, recovered: bool = False) -> bool:
        room, ident, author = data["roomId"], data["id"], data["authorId"]
        login = data.get("authorLogin", "")
        if not self._admits(data) or self._dedup.is_duplicate(ident):
            return False
        body = data["body"]
        is_dm = data.get("isDm") is True
        is_bot = data.get("authorIsBot") is True
        root = data.get("threadRootId") or None
        if self._viewer_login:
            body = re.sub(
                r"^\s*@"
                + re.escape(self._viewer_login)
                + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])\s*",
                "",
                body,
                count=1,
                flags=re.ASCII | re.IGNORECASE,  # Chatto lowercases mention handles
            )
        # Like Matrix: gate above, look up and download only for messages that will be dispatched.
        # The lookup is inline so text messages reach Hermes in arrival order.
        attachments = data.get("attachments")
        if attachments is None:
            try:
                got = await self._bridge.request(
                    "attachments",
                    {"roomId": room, "messageId": ident},
                    timeout=5,  # inline lookup must not stall later messages
                )
                attachments = got.get("attachments")
            except BridgeError:
                logger.warning("Chatto attachment lookup failed")

        async def deliver() -> bool:
            nonlocal root
            media_urls: list[str] = []
            media_types: list[str] = []
            message_type = MessageType.TEXT
            for att in attachments or []:
                try:
                    async with self._downloads:
                        got = await self._bridge.request(
                            "download",
                            {"roomId": room, "attachmentId": att["id"]},
                            timeout=35,  # outlast the SDK's 30 s read so its error arrives first
                        )
                    cached = await cache_media_bytes_async(
                        base64.b64decode(got["data"], validate=True),
                        filename=got.get("filename") or "",
                        mime_type=got.get("contentType") or "",
                    )
                    if cached is None:
                        raise ValueError("invalid image")
                except Exception:  # noqa: BLE001 - a bad attachment must not drop the message.
                    logger.warning("Chatto attachment could not be cached")
                    continue
                media_urls.append(cached.path)
                media_types.append(cached.media_type)
                if message_type is MessageType.TEXT:
                    message_type = _MEDIA_TYPES.get(cached.kind, MessageType.DOCUMENT)
            if not body and not media_urls:
                return False
            if is_dm:
                root = None
            elif (
                root is None
                and self._auto_thread
                and not data.get("inReplyTo")  # like Discord, replies never auto-thread
                and (not self._is_free(room) or self._free_auto_thread)
                and "*" not in self._no_thread_rooms
                and room not in self._no_thread_rooms
            ):
                root = ident
            timestamp = datetime.now(UTC)
            with contextlib.suppress(ValueError, TypeError):
                timestamp = datetime.fromisoformat(data.get("occurredAt", ""))
            name = data.get("authorName") or login or author
            source = self.build_source(
                chat_id=room,
                chat_name=self._rooms.get(room, {}).get("name", room),
                chat_type="dm" if is_dm else "group",
                user_id=author,
                user_name=name,
                thread_id=root,
                is_bot=is_bot,
            )
            if not is_dm and room in self._shared_rooms:
                # One session for every sender in this room; user_id stays for admission.
                source.shared_session = True
                if self._shared_unlabeled:
                    source.user_name = None  # Hermes labels shared messages "[name] "
            event = MessageEvent(
                text=body,
                message_type=message_type,
                user_id=author,
                user_name=name,
                source=source,
                message_id=ident,
                timestamp=timestamp,
                raw_message=data,
                media_urls=media_urls,
                media_types=media_types,
                channel_prompt=resolve_channel_prompt(self.config.extra, room, None),
                auto_skill=resolve_channel_skills(self.config.extra, room, None),
            )
            # Track participation so follow-ups in this thread don't need a mention.
            if root:
                await self._threads.mark_async(root)
            if recovered:
                await asyncio.to_thread(
                    self._ledger.mark, ident, "queued", attempt=True
                )
            await self.handle_message(event)
            return True

        if not attachments:
            return await deliver()

        async def guarded() -> None:
            try:
                await deliver()
            except Exception:  # noqa: BLE001 - never include inbound text, paths, or credentials.
                logger.error("Chatto message dispatch failed")

        # Downloads can take a while; keep the receive loop free for other rooms.
        self._track(guarded())
        return True

    async def _react(
        self, chat_id: str, message_id: str, emoji: str, remove: bool
    ) -> None:
        try:
            await self._bridge.request(
                "react",
                {
                    "roomId": chat_id,
                    "eventId": message_id,
                    "emoji": emoji,
                    "remove": remove,
                },
            )
        except BridgeError:
            logger.debug("Chatto reaction unavailable")  # never breaks message flow

    def _reactions_enabled(self) -> bool:
        return self._reactions

    async def _add_reaction(self, chat_id: str, message_id: str, emoji: str) -> None:
        await self._react(chat_id, message_id, emoji, False)

    async def _remove_reaction(self, chat_id: str, message_id: str) -> None:
        await self._react(chat_id, message_id, self._ACK_EMOJI, True)

    async def on_processing_start(self, event: MessageEvent) -> None:
        if self._ledger:
            await asyncio.to_thread(self._ledger.mark, event.message_id, "processing")
        if self._reactions:
            await self._add_reaction(
                event.source.chat_id, event.message_id, self._ACK_EMOJI
            )

    async def on_processing_complete(
        self, event: MessageEvent, outcome: ProcessingOutcome
    ) -> None:
        if self._ledger and outcome == ProcessingOutcome.SUCCESS:
            await asyncio.to_thread(self._ledger.mark, event.message_id, "responded")
        await super().on_processing_complete(event, outcome)

    def _number(self, key: str, default: Any, cast, lo, hi=None):
        """Clamped numeric setting, like Discord's missed-message backfill."""
        try:
            value = cast(self._setting(key, default))
        except (TypeError, ValueError):
            value = cast(default)
        return max(lo, value) if hi is None else max(lo, min(value, hi))

    async def _backfill(self) -> None:
        """Re-dispatch recent messages the bot never answered (missed while it was down)."""
        # Like Discord: without a readable ledger the attempt cap is blind; do not scan.
        if not self._ledger or not await asyncio.to_thread(self._ledger.available):
            logger.error("Chatto missed-message backfill skipped: ledger unavailable")
            return
        rooms = (
            _items(self._setting("missed_message_backfill_channels", ""))
            or self._channels | self._free_rooms
        )
        if "*" in rooms:
            rooms = set(self._rooms)
        window = self._number(
            "missed_message_backfill_window_seconds", 21600, float, 60.0
        )
        limit = self._number("missed_message_backfill_limit", 100, int, 1, 500)
        max_dispatches = self._number(
            "missed_message_backfill_max_dispatches", 10, int, 1, 100
        )
        max_attempts = self._number(
            "missed_message_backfill_max_attempts", 3, int, 1, 100
        )
        dispatched = 0
        for room in sorted(rooms):
            try:
                frames = await self._history(room, "", window, limit)
                for i, data in enumerate(frames):
                    if dispatched >= max_dispatches:
                        return
                    if await self._should_backfill(
                        data, frames[i + 1 :], window, max_attempts
                    ) and await self._dispatch(data, recovered=True):
                        dispatched += 1
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad room must not stop the scan; never log content.
                logger.warning("Chatto missed-message backfill failed for a room")

    async def _history(
        self, room: str, thread: str, window: float, limit: int, *, bare: bool = False
    ) -> list[dict]:
        got = await self._bridge.request(
            "history",
            {
                "roomId": room,
                "threadRootId": thread,
                "windowSeconds": window,
                "limit": limit,
                "bare": bare,
            },
            timeout=_TRANSFER_TIMEOUT,  # per-message lookups under one signal
        )
        return got["messages"]

    async def _should_backfill(
        self, data: dict, following: list[dict], window: float, max_attempts: int
    ) -> bool:
        ident, root = data["id"], data.get("threadRootId") or ""
        if data["authorId"] == self._viewer_id or self._dedup.contains(ident):
            return False
        if not self._admits(data):
            return False  # ambient messages never cost a history call
        status, attempts, updated = await asyncio.to_thread(
            self._ledger.state, ident
        ) or ("", 0, "")
        if status == "responded" or attempts >= max_attempts:
            return False
        if status in ("queued", "processing"):
            # Like Discord's active claim: a fresh row means a live turn still owns it.
            with contextlib.suppress(ValueError):
                age = datetime.now(UTC) - datetime.fromisoformat(updated)
                if age.total_seconds() < _CLAIM_SECONDS:
                    return False

        def replied(messages: list[dict]) -> bool:
            # Only the next 25 events count; a down notice is not an answer.
            return any(
                m["authorId"] == self._viewer_id and not _DOWN_NOTICE.search(m["body"])
                for m in messages[:25]
            )

        if replied([m for m in following if (m.get("threadRootId") or "") == root]):
            return False
        # The bot answers in the message's thread, which the room timeline does not list.
        thread = await self._history(
            data["roomId"], root or ident, window, 100, bare=True
        )
        ids = [m["id"] for m in thread]
        return not replied(
            thread[ids.index(ident) + 1 :] if ident in ids else ([] if root else thread)
        )

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict | None = None,
    ) -> SendResult:
        content = _break_pings(content)
        params: dict[str, Any] = {"roomId": chat_id, "body": content}
        if reply_to:
            params["inReplyTo"] = reply_to
        if metadata and metadata.get("thread_id"):
            params["threadRootId"] = metadata["thread_id"]
        try:
            return _send_result(await self._bridge.request("send", params))
        except BridgeError as exc:
            return SendResult(success=False, error=str(exc))

    async def _upload(
        self,
        chat_id: str,
        path: str,
        caption: str | None,
        reply_to: str | None,
        metadata: dict | None,
        file_name: str | None = None,
    ) -> SendResult:
        try:
            os.stat(path)  # the server enforces the size limit
        except OSError:
            return SendResult(success=False, error="Chatto upload: file not readable")
        name = file_name or os.path.basename(path)
        params: dict[str, Any] = {
            "roomId": chat_id,
            "path": path,
            "filename": name,
            "contentType": mimetypes.guess_type(name)[0] or "application/octet-stream",
            "body": self.truncate_message(
                _break_pings(caption or ""),
                _MAX_EDIT_BYTES,
                len_fn=lambda text: len(text.encode()),
            )[0],
        }
        if reply_to:
            params["inReplyTo"] = reply_to
        if metadata and metadata.get("thread_id"):
            params["threadRootId"] = metadata["thread_id"]
        try:
            return _send_result(
                await self._bridge.request("upload", params, timeout=_TRANSFER_TIMEOUT)
            )
        except BridgeError as exc:
            return SendResult(success=False, error=str(exc))

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: dict | None = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload(chat_id, image_path, caption, reply_to, metadata)

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: dict | None = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload(chat_id, audio_path, caption, reply_to, metadata)

    async def send_video(
        self,
        chat_id: str,
        video_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: dict | None = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload(chat_id, video_path, caption, reply_to, metadata)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: str | None = None,
        file_name: str | None = None,
        reply_to: str | None = None,
        metadata: dict | None = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload(
            chat_id, file_path, caption, reply_to, metadata, file_name
        )

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
        metadata: dict | None = None,
    ) -> SendResult:
        content = _break_pings(content)
        key = (chat_id, message_id)
        chunks = self.truncate_message(
            content, _MAX_EDIT_BYTES, len_fn=lambda text: len(text.encode())
        )
        if finalize:
            self._last_preview.pop(key, None)
        elif len(chunks) > 1:
            # Past the cap every mid-stream edit is the same preview; skip until finalize.
            if self._last_preview.get(key) == chunks[0]:
                return SendResult(success=True, message_id=message_id)
            bounded_put(self._last_preview, key, chunks[0], _PREVIEW_CAP)
        else:
            self._last_preview.pop(key, None)
        try:
            await self._bridge.request(
                "edit", {"roomId": chat_id, "eventId": message_id, "body": chunks[0]}
            )
        except BridgeError as exc:
            self._last_preview.pop(key, None)
            return SendResult(success=False, error=str(exc))
        if not finalize or len(chunks) < 2:
            return SendResult(success=True, message_id=message_id)
        # Finalize overflow: chunk 1 edits in place, the rest are new messages.
        # Like Discord: a failed continuation still reports what was delivered, so Hermes
        # does not resend (and duplicate) the whole reply.
        ids: list[str] = []
        for chunk in chunks[1:]:
            # Like Discord: each chunk replies to the one before, so they stay with the edit.
            sent = await self.send(
                chat_id,
                chunk,
                reply_to=ids[-1] if ids else message_id,
                metadata=metadata,
            )
            if not sent.success:
                logger.warning(
                    "Chatto overflow edit stopped after a failed continuation"
                )
                last = ids[-1] if ids else message_id
                return SendResult(
                    success=True,
                    message_id=last,
                    continuation_message_ids=tuple(ids),
                    raw_response={
                        "partial_overflow": True,
                        "delivered_chunks": 1 + len(ids),
                        "total_chunks": len(chunks),
                        "last_message_id": last,
                        "continuation_message_ids": tuple(ids),
                    },
                )
            ids += [*sent.continuation_message_ids, sent.message_id]
        return SendResult(
            success=True,
            message_id=ids[-1],
            continuation_message_ids=tuple(ids),
        )

    def _send_retry_is_final(self, result: SendResult) -> bool:
        # SDK chunk writes can partly succeed; Hermes must not resend on ambiguity.
        return True

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        # Typing expires server-side; Hermes refreshes it during processing.
        params = {"roomId": chat_id}
        if metadata and metadata.get("thread_id"):
            params["threadRootId"] = metadata["thread_id"]
        try:
            await self._bridge.request("typing", params)
        except BridgeError:
            logger.debug("Chatto typing indicator unavailable")

    async def get_chat_info(self, chat_id: str) -> dict:
        room = await self._bridge.request("info", {"roomId": chat_id})
        return {
            "id": room["id"],
            "name": room.get("name", chat_id),
            "type": "dm" if room.get("isDm") else "group",
        }


def check_requirements() -> bool:
    """Passive dependency probe; Hermes runs `npm ci`, whose prepare script builds the helper."""
    root = Path(__file__).resolve().parent
    return bool(
        shutil.which("node", path=child_env().get("PATH"))
        and (root / "sidecar/dist/main.js").is_file()
        and (root / "node_modules/@chatto/client/package.json").is_file()
    )


def ensure_requirements() -> bool:
    """Active installer; blocking, and Hermes calls it on every adapter creation while the helper is unbuilt."""
    if check_requirements():
        return True
    from pm import lazy_installs_allowed

    if not lazy_installs_allowed():
        logger.warning(
            "Chatto helper is not built and installs are disabled; "
            "run npm ci in the plugin directory"
        )
        return False
    root = Path(__file__).resolve().parent
    env = child_env()
    failure = None
    if not shutil.which("npm", path=env.get("PATH")):
        failure = "npm not found"
    else:
        try:
            result = subprocess.run(
                ["npm", "ci", "--no-audit", "--no-fund"],
                cwd=root,
                env=env,
                capture_output=True,
                check=False,
                timeout=900,
            )
            if result.returncode:
                failure = f"npm exit code {result.returncode}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            failure = type(exc).__name__
    if failure:
        logger.warning(
            "Chatto helper install failed (%s); run npm ci in the plugin directory",
            failure,
        )
        return False
    return check_requirements()


def validate_config(config) -> bool:
    return all(_credentials(config))


def _apply_yaml_config(yaml_cfg: dict, platform_cfg: dict) -> dict | None:
    return apply_yaml_bridge(platform_cfg.get("extra") or {}, _CONFIG)


def _env_enablement() -> dict | None:
    url = str(get_scoped_secret("CHATTO_URL", "") or "").strip()
    if not url:
        return None
    result: dict[str, Any] = {"extra": {"url": url}}
    home = str(get_scoped_secret("CHATTO_HOME_CHANNEL", "") or "").strip()
    if home:
        result["home_channel"] = {"chat_id": home, "name": "Chatto"}
    return result


async def _standalone_send(
    pconfig,
    chat_id: str,
    message: str,
    *,
    thread_id: str | None = None,
    media_files: list | None = None,
    force_document: bool = False,
) -> dict:
    """Hermes cron contract: a short-lived SDK client without realtime."""
    adapter = ChattoAdapter(pconfig)
    if not adapter._url or not adapter._api_key:
        return {
            "success": False,
            "error": "Chatto requires CHATTO_URL and CHATTO_API_KEY",
        }
    metadata = {"thread_id": thread_id} if thread_id else None
    if not message and not media_files:
        return {"success": False, "error": "No message supplied"}
    try:
        await adapter._bridge.start(adapter._url, adapter._api_key, realtime=False)
        results = []
        if message:
            results.append(await adapter.send(chat_id, message, metadata=metadata))
        # Hermes passes media_files as (path, is_voice) pairs; Chatto has no voice kind.
        for path, _ in media_files or []:
            results.append(await adapter._upload(chat_id, path, None, None, metadata))
        for result in results:
            if not result.success:
                return {"success": False, "error": result.error}
        last = results[-1]
        return {
            "success": True,
            "message_id": last.message_id,
            "message_ids": [
                i for r in results for i in (*r.continuation_message_ids, r.message_id)
            ],
        }
    except BridgeError as exc:
        return {"success": False, "error": str(exc)}
    finally:
        await adapter._bridge.close()


def register(ctx) -> None:
    ctx.register_platform(
        name="chatto",
        label="Chatto",
        adapter_factory=ChattoAdapter,
        check_fn=check_requirements,
        ensure_deps_fn=ensure_requirements,
        setup_fn=interactive_setup,
        validate_config=validate_config,
        is_connected=validate_config,
        required_env=["CHATTO_URL", "CHATTO_API_KEY"],
        install_hint="In the Chatto plugin directory run npm ci, which also builds the helper (Node 22+ required).",
        apply_yaml_config_fn=_apply_yaml_config,
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="CHATTO_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        target_ref_syntax_fn=lambda ref: (
            (m.group(1), m.group(2)) if (m := _SEND_TARGET_RE.fullmatch(ref)) else None
        ),
        allowed_users_env="CHATTO_ALLOWED_USERS",
        allow_bots_env="CHATTO_ALLOW_BOTS",
        allow_all_env="CHATTO_ALLOW_ALL_USERS",
        max_message_length=ChattoAdapter.MAX_MESSAGE_LENGTH,
        emoji="💬",
        pii_safe=False,
        platform_hint=(
            "You are chatting in Chatto. Markdown is supported. Reply within the current room or thread. "
            "You can send files natively: include MEDIA:/absolute/path/to/file in your response and it "
            "is uploaded as an attachment."
        ),
    )
