"""Exercise Python IPC and the installed SDK against a local Connect fixture.

This is a transport integration test, not a live Chatto compatibility test.
"""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from bridge import BridgeError, SDKBridge


@pytest.fixture
def connect_server():
    calls = []
    state = {"reject_auth": False, "fail_send_at": 0, "sends": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body, self.headers.get("Authorization")))
            if state["reject_auth"]:
                status, response = (
                    401,
                    {
                        "code": "unauthenticated",
                        "message": "fixture-sensitive-remote-message",
                    },
                )
            elif self.path.endswith("/GetViewer"):
                status, response = (
                    200,
                    {
                        "user": {
                            "profile": {
                                "id": "bot-1",
                                "login": "hermes",
                                "displayName": "Hermes",
                            }
                        }
                    },
                )
            elif self.path.endswith("/CreateMessage"):
                state["sends"] += 1
                if state["sends"] == state["fail_send_at"]:
                    status, response = (
                        503,
                        {
                            "code": "unavailable",
                            "message": "fixture-sensitive-remote-message",
                        },
                    )
                else:
                    status, response = (
                        200,
                        {"message": {"id": f"sent-{state['sends']}"}},
                    )
            else:
                status, response = 404, {"code": "unimplemented"}
            payload = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def test_installed_sdk_stateless_auth_and_threaded_send(connect_server):
    assert Path("sidecar/dist/main.js").is_file(), "Run npm run build before pytest"
    url, calls, _state = connect_server
    bridge = SDKBridge()
    try:
        init = await bridge.start(url, "fixture-bot-key", realtime=False)
        assert init["viewer"]["id"] == "bot-1"
        result = await bridge.request(
            "send",
            {
                "roomId": "room-1",
                "threadRootId": "root-1",
                "inReplyTo": "ask-1",
                "body": "Reply from Hermes",
            },
        )
        assert result["ids"] == ["sent-1"]
        sends = [body for path, body, _auth in calls if path.endswith("/CreateMessage")]
        assert sends[0]["threadRootEventId"] == "root-1"
        assert sends[0]["inReplyTo"] == "ask-1"
        assert sends[0]["body"] == "Reply from Hermes"
        assert sends[0]["idempotencyKey"]
        assert all(auth == "Bearer fixture-bot-key" for _path, _body, auth in calls)
        assert not any(path.endswith("/ListRooms") for path, _body, _auth in calls)
    finally:
        await bridge.close()


async def test_installed_sdk_rejected_key_is_sanitized(connect_server):
    url, calls, state = connect_server
    state["reject_auth"] = True
    bridge = SDKBridge()
    with pytest.raises(BridgeError) as raised:
        await asyncio.wait_for(
            bridge.start(url, "fixture-bot-key", realtime=False), timeout=15
        )
    await bridge.close()
    assert calls
    assert "fixture-bot-key" not in str(raised.value)
    assert "fixture-sensitive-remote-message" not in str(raised.value)


async def test_installed_sdk_partial_send_fails_without_retry(connect_server):
    url, calls, state = connect_server
    state["fail_send_at"] = 2
    bridge = SDKBridge()
    try:
        await bridge.start(url, "fixture-bot-key", realtime=False)
        with pytest.raises(BridgeError):
            await bridge.request("send", {"roomId": "room-1", "body": "x" * 8001})
        sends = [body for path, body, _auth in calls if path.endswith("/CreateMessage")]
        assert [len(body["body"]) for body in sends] == [8000, 1]
        assert state["sends"] == 2
    finally:
        await bridge.close()
