"""Minimal Hermes contract doubles, only when Hermes is not installed.

These tests do not prove live Hermes gateway compatibility. The field/signature
shape was checked against public Hermes main.
"""

import importlib.util
import os
import sys
import types
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def adapter_module(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for key in tuple(os.environ):
        if key.startswith("CHATTO_"):
            monkeypatch.delenv(key)
    if importlib.util.find_spec("gateway") is None:
        gateway = types.ModuleType("gateway")
        gateway.__path__ = []
        platforms = types.ModuleType("gateway.platforms")
        platforms.__path__ = []
        base = types.ModuleType("gateway.platforms.base")
        config = types.ModuleType("gateway.config")
        shared = types.ModuleType("gateway.platforms._shared")
        helpers = types.ModuleType("gateway.platforms.helpers")

        @dataclass
        class SendResult:
            success: bool
            message_id: str | None = None
            error: str | None = None
            raw_response: object = None
            retryable: bool = False
            continuation_message_ids: tuple = ()

        @dataclass
        class MessageEvent:
            text: str
            message_type: object = None
            user_id: str | None = None
            user_name: str | None = None
            source: object = None
            message_id: str | None = None
            timestamp: object = None
            raw_message: object = None
            media_urls: list = field(default_factory=list)
            media_types: list = field(default_factory=list)
            channel_prompt: str | None = None
            auto_skill: object = None

        class MessageType(Enum):
            TEXT = "text"
            PHOTO = "photo"
            VIDEO = "video"
            AUDIO = "audio"
            DOCUMENT = "document"

        class ProcessingOutcome(Enum):
            SUCCESS = "success"
            FAILURE = "failure"

        class BasePlatformAdapter:
            def __init__(self, config, platform):
                self.config = config
                self.platform = platform
                self._running = False
                self._message_handler = None
                self.lock_calls = []

            @staticmethod
            def truncate_message(content, max_length=4096, len_fn=None):
                size = len_fn or len
                chunks, i = [], 0
                while i < len(content):
                    j = min(len(content), i + max_length)
                    while size(content[i:j]) > max_length:
                        j -= 1
                    chunks.append(content[i:j])
                    i = j
                return chunks or [content]

            def build_source(self, **kwargs):
                return SimpleNamespace(platform=self.platform, **kwargs)

            async def handle_message(self, event):
                if self._message_handler:
                    await self._message_handler(event)

            _OK_EMOJI = None
            _FAIL_EMOJI = None

            async def on_processing_complete(self, event, outcome):
                # Mirrors base.py: swap the in-progress reaction for the outcome one.
                if self._OK_EMOJI is None and self._FAIL_EMOJI is None:
                    return
                enabled = getattr(self, "_reactions_enabled", None)
                if callable(enabled) and not enabled():
                    return
                await self._remove_reaction(event.source.chat_id, event.message_id)
                emoji = {
                    ProcessingOutcome.SUCCESS: self._OK_EMOJI,
                    ProcessingOutcome.FAILURE: self._FAIL_EMOJI,
                }.get(outcome)
                if emoji:
                    await self._add_reaction(
                        event.source.chat_id, event.message_id, emoji
                    )

            def _mark_connected(self):
                self._running = True

            def _mark_disconnected(self):
                self._running = False

            def _mark_degraded(self):
                pass

            def _acquire_platform_lock(self, scope, identity, desc):
                self.lock_calls.append(("acquire", scope, identity, desc))
                return True

            def _release_platform_lock(self):
                self.lock_calls.append(("release",))

            def _set_fatal_error(self, code, message, *, retryable):
                self._running = False

        def get_scoped_secret(name, default=None, **kwargs):
            return os.environ.get(name, default)

        def extra_or_secret(extra, key, env, default="", **kwargs):
            return os.environ.get(env) or extra.get(key, default)

        def apply_yaml_bridge(cfg, spec):
            return {key: cfg[key] for key, _, _ in spec if key in cfg} or None

        class MessageDeduplicator:
            def __init__(self, max_size=2000, ttl_seconds=300):
                self._seen = set()

            def contains(self, msg_id):
                return msg_id in self._seen

            def is_duplicate(self, msg_id):
                if not msg_id:
                    return False
                if msg_id in self._seen:
                    return True
                self._seen.add(msg_id)
                return False

        class ThreadParticipationTracker:
            def __init__(self, platform_name, max_tracked=500):
                self._threads = set()

            def __contains__(self, thread_id):
                return thread_id in self._threads

            async def mark_async(self, thread_id):
                self._threads.add(thread_id)

        async def cache_media_bytes_async(data, *, filename="", mime_type=""):
            kind = mime_type.split("/")[0]
            kind = kind if kind in ("image", "audio", "video") else "document"
            return SimpleNamespace(
                path=f"/cache/{kind}:{len(data)}:{filename}",
                media_type=mime_type or "application/octet-stream",
                kind=kind,
            )

        def resolve_channel_prompt(config_extra, channel_id, parent_id=None):
            prompts = config_extra.get("channel_prompts") or {}
            if not isinstance(prompts, dict):
                return None
            for key in (channel_id, parent_id):
                prompt = prompts.get(key) if key else None
                if prompt is not None and (prompt := str(prompt).strip()):
                    return prompt
            return None

        def resolve_channel_skills(config_extra, channel_id, parent_id=None):
            bindings = config_extra.get("channel_skill_bindings") or []
            if not isinstance(bindings, list) or not bindings:
                return None
            for wanted in (str(key) for key in (channel_id, parent_id) if key):
                for entry in bindings:
                    if (
                        not isinstance(entry, dict)
                        or str(entry.get("id", "")) != wanted
                    ):
                        continue
                    skills = entry.get("skills") or entry.get("skill")
                    if isinstance(skills, str):
                        return [skills.strip()] if skills.strip() else None
                    if isinstance(skills, list) and skills:
                        seen = dict.fromkeys(
                            nm
                            for name in skills
                            if isinstance(name, str) and (nm := name.strip())
                        )
                        return list(seen) or None
            return None

        base.resolve_channel_prompt = resolve_channel_prompt
        base.resolve_channel_skills = resolve_channel_skills
        base.cache_media_bytes_async = cache_media_bytes_async
        helpers.MessageDeduplicator = MessageDeduplicator
        helpers.ThreadParticipationTracker = ThreadParticipationTracker

        def bounded_put(store, key, value, cap):
            store.pop(key, None)
            store[key] = value
            while len(store) > cap:
                del store[next(iter(store))]

        helpers.bounded_put = bounded_put
        base.BasePlatformAdapter = BasePlatformAdapter
        base.SendResult = SendResult
        base.ProcessingOutcome = ProcessingOutcome
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: Path(os.environ["HERMES_HOME"])
        constants.mkdir_under_hermes_home = lambda path: (
            Path(path).mkdir(parents=True, exist_ok=True) or Path(path)
        )
        base.MessageEvent = MessageEvent
        base.MessageType = MessageType
        config.Platform = str
        shared.get_scoped_secret = get_scoped_secret
        shared.extra_or_secret = extra_or_secret
        shared.apply_yaml_bridge = apply_yaml_bridge
        for module in (gateway, platforms, base, config, shared, helpers, constants):
            monkeypatch.setitem(sys.modules, module.__name__, module)
    package = types.ModuleType("chatto_plugin_test")
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    spec = importlib.util.spec_from_file_location(
        "chatto_plugin_test.adapter", Path(package.__path__[0]) / "adapter.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module
