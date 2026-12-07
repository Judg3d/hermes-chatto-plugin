import asyncio
import sys

import pytest

import bridge as bridge_module
from bridge import BridgeError, SDKBridge


def child(body):
    prelude = """
import json, os, sys, time
def emit(value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req['method'] == 'init':
        emit({'id': req['id'], 'result': {'viewer': {'id': 'bot'}, 'rooms': []}})
    elif req['method'] == 'close':
        emit({'id': req['id'], 'result': {}})
        break
    else:
"""
    return [
        sys.executable,
        "-u",
        "-c",
        prelude + "\n".join("        " + line for line in body.splitlines()),
    ]


@pytest.mark.asyncio
async def test_real_child_correlates_out_of_order_replies_and_events():
    bridge = SDKBridge(
        child("""if req['method'] == 'first':
    first = req
elif req['method'] == 'second':
    emit({'event': 'message', 'data': {'id': 'incoming', 'body': 'hello'}})
    emit({'event': 'status', 'data': {'state': 'ready', 'gap': False}})
    emit({'id': req['id'], 'result': {'value': 2}})
    emit({'id': first['id'], 'result': {'value': 1}})
else:
    emit({'id': req['id'], 'result': {'value': 3}})""")
    )
    assert (await bridge.start("https://example.invalid", "secret"))["viewer"][
        "id"
    ] == "bot"
    try:
        assert await asyncio.gather(
            bridge.request("first"), bridge.request("second")
        ) == [{"value": 1}, {"value": 2}]
        messages = bridge.messages()
        assert (await anext(messages))["id"] == "incoming"
        # Handling an event can itself issue a command without blocking the reader.
        assert await bridge.request("third") == {"value": 3}
        await messages.aclose()
        statuses = bridge.statuses()
        assert (await anext(statuses))["state"] == "ready"
        await statuses.aclose()
    finally:
        await bridge.close()
    assert bridge._process.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["sys.exit(7)", "os.close(1); time.sleep(10)"])
async def test_exit_or_eof_fails_pending_and_reaps_child(action):
    bridge = SDKBridge(child(action))
    await bridge.start("https://example.invalid", "secret")
    try:
        with pytest.raises(BridgeError, match="PROCESS_EXITED"):
            await bridge.request("crash")
    finally:
        await bridge.close()
    assert bridge._process.returncode is not None


@pytest.mark.asyncio
async def test_timeout_cancel_and_late_reply_cleanup(monkeypatch):
    bridge = SDKBridge(
        child("""if req['method'] == 'slow':
    time.sleep(0.1)
emit({'id': req['id'], 'result': {}})"""),
    )
    await bridge.start("https://example.invalid", "secret")
    monkeypatch.setattr(bridge_module, "_TIMEOUT", 0.04)
    try:
        with pytest.raises(BridgeError, match="TIMEOUT"):
            await bridge.request("slow")
        task = asyncio.create_task(bridge.request("slow"))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not bridge._pending
        await asyncio.sleep(0.2)
        assert await bridge.request("ok") == {}
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_request_timeout_override(monkeypatch):
    bridge = SDKBridge(
        child("""if req['method'] == 'slow':
    time.sleep(0.1)
emit({'id': req['id'], 'result': {}})"""),
    )
    await bridge.start("https://example.invalid", "secret")
    monkeypatch.setattr(bridge_module, "_TIMEOUT", 0.04)
    try:
        assert await bridge.request("slow", timeout=5) == {}
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_stderr_logged_with_api_key_redacted(caplog):
    bridge = SDKBridge(
        child("""os.write(2, b'boom secret-key\\n' * 1000)
emit({'id': req['id'], 'error': {'code': 16, 'message': 'secret-key'}})""")
    )
    await bridge.start("https://example.invalid", "secret-key")
    try:
        with pytest.raises(BridgeError) as raised:
            await bridge.request("fail")
        assert raised.value.code == 16
        assert "secret-key" not in str(raised.value)
        async with asyncio.timeout(5):
            while "boom ***" not in caplog.text:
                await asyncio.sleep(0.01)
    finally:
        await bridge.close()
    assert "secret-key" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame",
    [
        "not-json",
        "[]",
        '{"wat":1}',
    ],
)
async def test_malformed_frames_fail_bridge(frame):
    bridge = SDKBridge(child(f"print({frame!r}, flush=True)"))
    await bridge.start("https://example.invalid", "secret")
    try:
        with pytest.raises(BridgeError, match="PROTOCOL_ERROR"):
            await bridge.request("bad")
    finally:
        await bridge.close()
    assert bridge._process.returncode is not None


@pytest.mark.asyncio
async def test_oversized_frame_is_rejected():
    bridge = SDKBridge(child("print('x' * (16 * 1024 * 1024 + 1), flush=True)"))
    await bridge.start("https://example.invalid", "secret")
    try:
        with pytest.raises(BridgeError, match="PROTOCOL_ERROR"):
            await bridge.request("large")
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_terminal_status_fails_requests_and_consumers():
    bridge = SDKBridge(
        child(
            "emit({'event':'status','data':{'state':'error','terminal':True,'details':'secret','error':{'code':16,'message':'secret'}}})"
        )
    )
    await bridge.start("https://example.invalid", "secret")
    try:
        with pytest.raises(BridgeError) as raised:
            await bridge.request("fail")
        assert raised.value.code == 16
        with pytest.raises(BridgeError):
            await anext(bridge.messages())
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_event_queue_is_bounded(monkeypatch):
    monkeypatch.setattr(bridge_module, "_EVENT_QUEUE", 2)
    bridge = SDKBridge(
        child("""if req['method'] == 'flood':
    for i in range(4):
        emit({'event':'message','data':{'id':str(i)}})""")
    )
    await bridge.start("https://example.invalid", "secret")
    try:
        with pytest.raises(BridgeError, match="RESOURCE_EXHAUSTED"):
            await bridge.request("flood")
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_close_kills_child_that_ignores_close(monkeypatch):
    monkeypatch.setattr(bridge_module, "_SHUTDOWN_TIMEOUT", 0.05)
    bridge = SDKBridge([sys.executable, "-u", "-c", "import time; time.sleep(30)"])
    monkeypatch.setattr(bridge_module, "_TIMEOUT", 0.05)
    with pytest.raises(BridgeError, match="TIMEOUT"):
        await bridge.start("https://example.invalid", "secret")
    assert bridge._process.returncode is not None
    await bridge.close()


@pytest.mark.asyncio
async def test_credentials_only_travel_in_init_frame(monkeypatch):
    monkeypatch.setenv("CHATTO_API_KEY", "parent-secret")
    script = """
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    result = {}
    if req['method'] == 'init':
        result = {'key':req['params']['apiKey'], 'realtime':req['params']['realtime'],
                  'envKey':os.environ.get('CHATTO_API_KEY'), 'argv':sys.argv[1:]}
    print(json.dumps({'id':req['id'],'result':result}),flush=True)
    if req['method'] == 'close':
        break
"""
    bridge = SDKBridge([sys.executable, "-u", "-c", script])
    try:
        assert await bridge.start(
            "https://example.invalid", "stdin-secret", realtime=False
        ) == {"key": "stdin-secret", "realtime": False, "envKey": None, "argv": []}
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_outbound_limit_and_serialization_errors_leave_bridge_usable():
    bridge = SDKBridge(child("emit({'id':req['id'],'result':{}})"))
    await bridge.start("https://example.invalid", "secret")
    try:
        with pytest.raises(BridgeError, match="RESOURCE_EXHAUSTED"):
            await bridge.request("large", {"body": "x" * (16 * 1024 * 1024)})
        with pytest.raises(BridgeError, match="PROTOCOL_ERROR"):
            await bridge.request("invalid", {"bad": object()})
        assert await bridge.request("ok") == {}
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_cancelled_start_reaps_child(monkeypatch):
    monkeypatch.setattr(bridge_module, "_SHUTDOWN_TIMEOUT", 0.05)
    bridge = SDKBridge([sys.executable, "-u", "-c", "import time; time.sleep(30)"])
    task = asyncio.create_task(bridge.start("https://example.invalid", "secret"))
    while bridge._process is None:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bridge._process.returncode is not None


@pytest.mark.asyncio
async def test_child_env_is_minimal(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "parent-secret")
    bridge = SDKBridge(
        child(
            "emit({'id': req['id'], 'result': {'v': os.environ.get('OPENAI_API_KEY')}})"
        )
    )
    try:
        await bridge.start("https://example.invalid", "key")
        assert await bridge.request("env") == {"v": None}
    finally:
        await bridge.close()
