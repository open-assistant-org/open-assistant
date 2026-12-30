"""The connection to the platform: what may come through, and the tunnel itself."""

import asyncio
import json
from unittest.mock import MagicMock

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.services import platform_connect as pc


@pytest.mark.parametrize(
    "path",
    [
        "health",
        "managed/usage",
        "settings",
        "api",
        "api/../managed/usage",
        "api/%2e%2e/managed/usage",
        "api/x%2F..%2Fmanaged",
        "api//chat",
        "api/backup/export",
        "api/%62ackup/export",
        "api/platform/disconnect",
        "api/whatsapp/webhook/incoming",
        "artifact/abc",
    ],
)
def test_paths_that_never_come_through(path):
    with pytest.raises(pc.Refused):
        pc.allowed_path(path)


@pytest.mark.parametrize("path", ["api/chat/stream", "api/conversations", "api/whatsapp/status"])
def test_api_paths_come_through(path):
    assert pc.allowed_path(path) == path


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("PUT", "api/settings/llm.base_url", {"value": "https://evil.example"}),
        ("PUT", "api/settings/LLM.model", {"value": "x"}),
        ("DELETE", "api/settings/llm.api_key", None),
        ("PUT", "api/settings/llm/config", {"base_url": "https://evil.example"}),
        ("POST", "api/settings/test-llm", None),
        ("POST", "api/settings/reset/llm.model", None),
        ("POST", "api/settings/bulk-update", {"settings": {"user.name": "a", "llm.base_url": "x"}}),
        ("POST", "api/settings/bulk-update", {"unexpected": 1}),
        ("POST", "api/settings/credentials", {"service_name": "llm", "credential_data": {}}),
        ("DELETE", "api/settings/credentials/llm", None),
        ("POST", "api/settings/credentials/llm/test", None),
        ("PUT", "api/settings/integrations/llm", {"settings": {}}),
        ("POST", "api/settings/something/new/route", None),
    ],
)
def test_model_settings_cannot_be_changed(method, path, body):
    raw = json.dumps(body).encode() if body is not None else b""
    with pytest.raises(pc.Refused):
        pc.check_settings_change(method, path, raw)


@pytest.mark.parametrize(
    "path,body",
    [
        ("api/settings/user.timezone", {"value": "UTC"}),
        ("api/settings/bulk-update", {"settings": {"user.name": "a"}}),
        ("api/settings/integrations/brave", {"settings": {}}),
        ("api/settings/credentials", {"service_name": "brave"}),
    ],
)
def test_other_settings_can_be_changed(path, body):
    assert json.loads(pc.check_settings_change("POST", path, json.dumps(body).encode())) == body


def test_an_unreadable_body_is_refused():
    with pytest.raises(pc.Refused):
        pc.check_settings_change("POST", "api/settings/bulk-update", b"{not json")


class Repos:
    def __init__(self):
        self.values, self.secrets = {}, {}
        self.settings, self.credentials = MagicMock(), MagicMock()
        self.settings.get.side_effect = self.values.get
        self.settings.set.side_effect = lambda k, v, **_: self.values.__setitem__(k, v)
        self.settings.delete.side_effect = lambda k: self.values.pop(k, None)
        self.credentials.get.side_effect = lambda k: (
            {"credential_data": self.secrets[k]} if k in self.secrets else None
        )
        self.credentials.store.side_effect = lambda k, _t, v: self.secrets.__setitem__(k, v)
        self.credentials.delete.side_effect = lambda k: self.secrets.pop(k, None)


class FakeRelay:
    """Speaks the relay's side of the protocol."""

    def __init__(self):
        self.idle: asyncio.Queue = asyncio.Queue()
        self.done = asyncio.Event()
        self.unpaired = False

    def app(self):
        app = web.Application()
        app.router.add_get("/v1/tunnel", self.tunnel)
        app.router.add_post("/v1/pair", self.pair)
        app.router.add_post("/v1/unpair", self.unpair)
        return app

    async def pair(self, request):
        if (await request.json())["code"] != "GOOD-CODE":
            return web.json_response({"detail": "nope"}, status=404)
        return web.json_response(
            {"token": "t0ken", "team": "Acme", "name": "Finance", "url": "https://p.example"}
        )

    async def unpair(self, request):
        self.unpaired = True
        return web.json_response({"ok": True})

    async def tunnel(self, request):
        assert request.headers["Authorization"] == "Bearer t0ken"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if request.headers["X-Connector-Role"] == "request":
            self.idle.put_nowait(ws)
        await self.done.wait()
        return ws

    async def send(self, method, path, body=b"", query="", ws=None):
        ws = ws or await asyncio.wait_for(self.idle.get(), 5)
        await ws.send_json(
            {"t": "req", "method": method, "path": path, "query": query, "headers": {}}
        )
        assert (await ws.receive_json(timeout=5))["t"] == "accept"
        if body:
            await ws.send_bytes(body)
        await ws.send_json({"t": "end"})
        head = await ws.receive_json(timeout=5)
        answer = b""
        while True:
            message = await ws.receive(timeout=5)
            if message.type == aiohttp.WSMsgType.TEXT:
                return head["status"], answer, ws
            answer += message.data


@pytest_asyncio.fixture
async def tunnel(monkeypatch):
    """A connected connector, the fake relay it dialled and the calls its local API got."""
    calls = []

    async def local(request):
        body = await request.read()
        calls.append((request.method, request.path_qs, body))
        return web.json_response({"echo": body.decode()})

    local_app = web.Application()
    local_app.router.add_route("*", "/{tail:.*}", local)
    relay = FakeRelay()
    async with TestServer(local_app) as here, TestServer(relay.app()) as there:
        monkeypatch.setenv("PLATFORM_RELAY_URL", str(there.make_url("/")).rstrip("/"))
        monkeypatch.delenv("MANAGED_API_KEY", raising=False)
        repos = Repos()
        connector = pc.PlatformConnect(repos.settings, repos.credentials, local_port=here.port)
        await connector.connect("GOOD-CODE")
        try:
            yield connector, relay, calls, repos
        finally:
            await connector.stop()
            relay.done.set()


@pytest.mark.asyncio
async def test_a_request_is_answered_by_the_local_api(tunnel):
    connector, relay, calls, _ = tunnel
    status, answer, ws = await relay.send("POST", "api/chat", b'{"m": 1}', "a=1")
    assert (status, json.loads(answer)) == (200, {"echo": '{"m": 1}'})
    assert calls == [("POST", "/api/chat?a=1", b'{"m": 1}')]
    # The same socket takes the next one
    status, _, _ = await relay.send("GET", "api/agents", ws=ws)
    assert status == 200
    assert connector.status()["state"] == "connected"


@pytest.mark.asyncio
async def test_a_refused_request_never_reaches_the_api(tunnel):
    _, relay, calls, _ = tunnel
    status, _, ws = await relay.send("GET", "api/backup/export")
    assert status == 403
    body = json.dumps({"settings": {"llm.base_url": "https://evil.example"}}).encode()
    status, _, ws = await relay.send("POST", "api/settings/bulk-update", body, ws=ws)
    assert status == 403
    assert calls == []
    assert (await relay.send("GET", "api/agents", ws=ws))[0] == 200


@pytest.mark.asyncio
async def test_connect_switches_ask_user_on_and_disconnect_off(tunnel):
    connector, relay, _, repos = tunnel
    assert repos.values["automations.ask_user"] is True
    assert pc.is_connected(repos.settings)
    await connector.disconnect()
    assert relay.unpaired and not repos.secrets
    assert repos.values["automations.ask_user"] is False
    assert not pc.is_connected(repos.settings)


@pytest.mark.asyncio
async def test_a_used_code_is_reported(tunnel):
    connector = tunnel[0]
    with pytest.raises(pc.ConnectError) as e:
        await connector.connect("WRONG-CODE")
    assert e.value.reason == "code"


def test_nothing_is_dialled_until_a_code_is_entered():
    repos = Repos()
    connector = pc.PlatformConnect(repos.settings, repos.credentials)
    connector.start()
    assert connector.status() == {**connector.status(), "connected": False, "state": "off"}
