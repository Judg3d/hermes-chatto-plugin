"""Bounded, private JSON-lines transport to the official Chatto SDK helper."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

_MAX_FRAME = 16 * 1024 * 1024
_TIMEOUT = 30
_EVENT_QUEUE = 256
_SHUTDOWN_TIMEOUT = 2
_END = object()
logger = logging.getLogger(__name__)


def child_env() -> dict[str, str]:
    """Minimal helper env: the multiplex gateway's os.environ holds another profile's secrets."""
    env = {
        key: os.environ[key]
        for key in (
            *("PATH", "HOME", "LANG", "TZ", "SYSTEMROOT"),
            # Machine network setup a self-hosted Chatto may need (proxy, private CA).
            *("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS"),
        )
        if key in os.environ
    }
    try:
        from hermes_constants import with_hermes_node_path
    except ImportError:
        return env
    return with_hermes_node_path(env)


class BridgeError(Exception):
    """An SDK/transport failure; the message never includes remote error text."""

    def __init__(self, code: object):
        self.code: str | int = code if isinstance(code, (str, int)) else "SDK_ERROR"
        super().__init__(f"Chatto SDK failure ({self.code})")


class SDKBridge:
    def __init__(self, command: Sequence[str] | None = None):
        self._command = (
            list(command)
            if command is not None
            else ["node", str(Path(__file__).resolve().parent / "sidecar/dist/main.js")]
        )
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._messages: asyncio.Queue[Any] = asyncio.Queue(_EVENT_QUEUE)
        self._statuses: asyncio.Queue[Any] = asyncio.Queue(_EVENT_QUEUE)
        self._process: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._failure: BridgeError | None = None
        self._started = False
        self._closing = False
        self._next_id = 0
        self._write_lock = asyncio.Lock()

    async def start(
        self, url: str, api_key: str, *, realtime: bool = True
    ) -> dict[str, Any]:
        if self._started or self._closing:
            raise BridgeError("CLOSED")
        self._started = True
        try:
            # Credentials are supplied only in the init frame, not argv/environment.
            env = child_env()
            self._process = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_MAX_FRAME + 1,
                env=env,
            )
            self._tasks = [
                asyncio.create_task(self._read()),
                asyncio.create_task(self._log_stderr(api_key)),
            ]
            return await self.request(
                "init", {"url": url, "apiKey": api_key, "realtime": realtime}
            )
        except OSError:
            await self.close()
            raise BridgeError("START_FAILED") from None
        except BaseException:
            await self.close()
            raise

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self._request(method, params, timeout=timeout)

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        closing: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._failure is not None:
            raise self._failure
        if self._closing and not closing:
            raise BridgeError("CLOSED")
        if self._process is None or self._process.stdin is None:
            raise BridgeError("NOT_STARTED")
        self._next_id += 1
        request_id = self._next_id
        try:
            frame = (
                json.dumps(
                    {"id": request_id, "method": method, "params": params or {}},
                    allow_nan=False,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode()
        except (TypeError, ValueError, UnicodeError):
            raise BridgeError("PROTOCOL_ERROR") from None
        if len(frame) > _MAX_FRAME:
            raise BridgeError("RESOURCE_EXHAUSTED")
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = future
        try:
            async with asyncio.timeout(
                _SHUTDOWN_TIMEOUT if closing else timeout or _TIMEOUT
            ):
                async with self._write_lock:
                    if self._failure is not None:
                        raise self._failure
                    self._process.stdin.write(frame)
                    await self._process.stdin.drain()
                return await future
        except TimeoutError:
            raise BridgeError("TIMEOUT") from None
        except (BrokenPipeError, ConnectionError):
            self._fail(BridgeError("PROCESS_EXITED"))
            assert self._failure is not None
            raise self._failure from None
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # Also observe a failure racing with a cancelled write.

    def _fail(self, error: BridgeError) -> None:
        if self._failure is not None:
            return
        self._failure = error
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        for queue in (self._messages, self._statuses):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(_END)
        if not self._closing:
            self._kill()

    async def _read(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            while True:
                frame = await self._process.stdout.readline()
                if not frame:
                    self._fail(
                        BridgeError("CLOSED" if self._closing else "PROCESS_EXITED")
                    )
                    return
                if len(frame) > _MAX_FRAME or not frame.endswith(b"\n"):
                    raise ValueError
                value = json.loads(frame)
                self._receive(value)
                if self._failure is not None:
                    return
        except (
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
            UnicodeError,
            RecursionError,
        ):
            self._fail(BridgeError("PROTOCOL_ERROR"))
        except (OSError, ConnectionError):
            self._fail(BridgeError("PROCESS_EXITED"))
        finally:
            # Keep pipes flowing so the child never blocks on a full pipe.
            while await self._process.stdout.read(65536):
                pass

    def _receive(self, value: Any) -> None:
        if not isinstance(value, dict):
            raise TypeError
        if "id" in value:
            future = self._pending.get(value["id"])
            if future is None or future.done():
                return  # Late replies after timeout/cancellation are expected.
            if "error" in value:
                future.set_exception(BridgeError(value["error"].get("code")))
            else:
                future.set_result(value["result"])
            return
        data = value["data"]
        event = value["event"]
        queue = self._messages if event == "message" else self._statuses
        if queue.full():
            self._fail(BridgeError("RESOURCE_EXHAUSTED"))
            return
        queue.put_nowait(data)
        if event == "status" and data.get("terminal") is True:
            self._fail(BridgeError(data.get("error", {}).get("code")))

    async def _log_stderr(self, api_key: str) -> None:
        assert self._process is not None and self._process.stderr is not None
        while True:
            try:
                line = await self._process.stderr.readline()
            except ValueError:
                continue  # Over-long line was discarded; keep draining.
            if not line:
                return
            text = line.decode(errors="replace").rstrip()
            if api_key:
                text = text.replace(api_key, "***")
            logger.warning("Chatto helper: %s", text[:1000])

    async def _events(self, queue: asyncio.Queue[Any]) -> AsyncIterator[dict[str, Any]]:
        while True:
            if self._failure is not None and queue.empty():
                if self._closing:
                    return
                raise self._failure
            value = await queue.get()
            if value is _END:
                if self._closing:
                    return
                assert self._failure is not None
                raise self._failure
            yield value

    def messages(self) -> AsyncIterator[dict[str, Any]]:
        return self._events(self._messages)

    def statuses(self) -> AsyncIterator[dict[str, Any]]:
        return self._events(self._statuses)

    def _kill(self) -> None:
        if self._process is not None and self._process.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass

    async def close(self) -> None:
        first = not self._closing
        self._closing = True
        try:
            if first and self._process is not None and self._failure is None:
                try:
                    await self._request("close", {}, closing=True)
                except BridgeError:
                    pass
        finally:
            self._fail(BridgeError("CLOSED"))
            if self._process is not None:
                try:
                    await asyncio.wait_for(self._process.wait(), _SHUTDOWN_TIMEOUT)
                except TimeoutError:
                    self._kill()
                    await self._process.wait()
            for task in self._tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
