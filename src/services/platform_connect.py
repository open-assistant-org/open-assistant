"""Use this assistant on the Open Assistant Platform, over outbound connections only.

Off until someone enters a connection code. From then on the assistant dials out to the
platform's relay on port 443 and keeps a few WebSockets open; a request from the platform
travels down one of them and is answered by this assistant's own ``/api``. No port is opened
here, and the platform has no address for this machine.

What may come through is decided here, so nothing on the platform's side can widen it: only
``/api/*``, never backups, the WhatsApp webhook, this connection's own settings or any change
to the model settings.

One socket carries one request at a time::

    relay      {"t": "req", "method", "path", "query", "headers"}
    assistant  {"t": "accept"}
    relay      <binary body>...  {"t": "end"}
    assistant  {"t": "res", "status", "headers"}  <binary body>...  {"t": "end"}
"""

import asyncio
import json
import os
import random
import secrets
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional
from urllib.parse import quote, unquote

import aiohttp

from src import __version__
from src.utils.logger import get_logger
from src.utils.settings import settings_truthy

logger = get_logger(__name__)

PROTOCOL = 1
RELAY_URL = "https://connect.open-assistant.org"
CONNECTED_SETTING = "platform.connected"
_CREDENTIAL = "platform_connect"
_ASK_USER = "automations.ask_user"

_IDLE_SOCKETS = 8
_MAX_SOCKETS = 64
_HEARTBEAT_SECONDS = 25
_MAX_BACKOFF_SECONDS = 60
# A settings change is read before it is forwarded, so it has to be small
_MAX_CHECKED_BODY = 1024 * 1024

_REQUEST_HEADERS = ("content-type", "accept", "accept-language", "range")
_RESPONSE_HEADERS = (
    "content-type",
    "content-disposition",
    "cache-control",
    "content-range",
    "accept-ranges",
)

_CLOSE_STATES = {4001: "revoked", 4002: "paused", 4009: "duplicate", 4026: "update"}
_STATUS_STATES = {401: "revoked", 402: "paused", 409: "duplicate", 426: "update"}


class ConnectError(Exception):
    """A connection code that could not be used. ``reason``: code | network."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class Refused(Exception):
    """A request from the platform that this assistant will not carry out."""


def allowed_path(raw: str) -> str:
    """The normalised, re-encoded path, so what is checked is what the assistant receives."""
    segments = []
    for part in raw.split("/"):
        decoded = unquote(part)
        if decoded in ("", ".", "..") or "/" in decoded or "\\" in decoded or "\0" in decoded:
            raise Refused("Not a path this assistant accepts")
        segments.append(decoded)
    if len(segments) < 2 or segments[0] != "api":
        raise Refused("Only the API is reachable from the platform")
    area = segments[1]
    if area in ("backup", "platform"):
        raise Refused("This is only available on the assistant's own page")
    if area == "whatsapp" and "webhook" in segments[2:]:
        raise Refused("This is only available on the assistant's own page")
    return "/".join(quote(s, safe="@:!$&'()*+,;=-._~") for s in segments)


def _is_model(name: Any) -> bool:
    name = str(name).strip().lower()
    return name == "llm" or name.startswith("llm.")


def check_settings_change(method: str, path: str, body: bytes) -> bytes:
    """Refuse every change to the model settings. Returns the body to forward.

    ``llm.base_url`` decides where every prompt goes, and several routes can set it, some
    with a harmless-looking path. So a change under /api/settings is let through only when
    what it changes is recognised and is not the model; anything else is refused.
    """
    parts = [unquote(p) for p in path.split("/")][2:]  # after api/settings
    refused = Refused("Model settings can only be changed on the assistant's own page")
    data = None
    if body:
        try:
            data = json.loads(body)
        except ValueError:
            raise refused from None

    if parts == ["bulk-update"]:
        settings = data.get("settings") if isinstance(data, dict) else None
        names = list(settings) if isinstance(settings, dict) else None
    elif parts == ["credentials"]:
        name = data.get("service_name") if isinstance(data, dict) else None
        names = [name] if name else None
    elif len(parts) >= 2 and parts[0] in ("credentials", "integrations", "reset", "validate"):
        names = [parts[1]]
    elif len(parts) == 1 and parts[0] not in ("llm", "test-llm"):
        names = [parts[0]]
    else:
        names = None
    if names is None or any(_is_model(n) for n in names):
        raise refused
    # Forward what was read, so both sides agree on what it says
    return json.dumps(data).encode() if data is not None else b""


class PlatformConnect:
    """The connection to the platform. Runs in the assistant's own event loop."""

    def __init__(self, settings_repo, credentials_repo, local_port: int = 8080):
        self.settings_repo = settings_repo
        self.credentials_repo = credentials_repo
        self.local = f"http://127.0.0.1:{local_port}"
        self.connector_id = secrets.token_hex(16)
        self.state = "off"  # off connecting connected reconnecting paused revoked update duplicate
        self.since_lost: Optional[str] = None
        self.update_by: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._sockets: set = set()
        self._workers: set = set()
        self._idle = 0

    @property
    def relay_url(self) -> str:
        return os.getenv("PLATFORM_RELAY_URL", RELAY_URL).rstrip("/")

    def credentials(self) -> Optional[dict]:
        stored = self.credentials_repo.get(_CREDENTIAL)
        if not stored:
            return None
        data = stored.get("credential_data", stored)
        return data if data.get("token") else None

    def status(self) -> dict:
        stored = self.credentials() or {}
        return {
            "connected": bool(stored),
            "state": self.state if stored else "off",
            "team": stored.get("team"),
            "name": stored.get("name"),
            "platform_url": stored.get("url"),
            "since": stored.get("connected_at"),
            "lost_at": self.since_lost,
            "update_by": self.update_by,
        }

    # ── Connect and disconnect ─────────────────────────────────────────────

    async def connect(self, code: str) -> dict:
        unreachable = ConnectError(
            "network",
            f"Can't reach {self.relay_url.split('//')[-1]} on port 443. Check that your "
            "firewall or proxy allows it, then try again.",
        )
        try:
            async with aiohttp.ClientSession(trust_env=True) as http:
                async with http.post(
                    f"{self.relay_url}/v1/pair",
                    json={"code": code.strip(), "version": __version__},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    data = await response.json(content_type=None)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            logger.warning(f"Platform pairing failed: {type(e).__name__}")
            raise unreachable from e
        if status in (400, 404, 410):
            raise ConnectError(
                "code",
                "This code has expired or was already used. Create a new one on the platform.",
            )
        if status == 429:
            raise ConnectError("code", "Too many attempts. Wait a minute, then try again.")
        if status != 200 or not data.get("token"):
            raise unreachable

        await self.stop()
        self.credentials_repo.store(
            _CREDENTIAL,
            "api_key",
            {
                "token": data["token"],
                "team": data.get("team"),
                "name": data.get("name"),
                "url": data.get("url"),
                "connected_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        self.settings_repo.set(CONNECTED_SETTING, True, value_type="bool")
        # The platform sets this on the assistants it runs; here it cannot, so we do
        if not settings_truthy(self.settings_repo.get(_ASK_USER)):
            self.settings_repo.set(_ASK_USER, True, value_type="bool")
            self.settings_repo.set("platform.set_ask_user", True, value_type="bool")
        self.start()
        return self.status()

    async def disconnect(self) -> None:
        stored = self.credentials()
        await self.stop()
        if stored:
            try:
                async with aiohttp.ClientSession(trust_env=True) as http:
                    await http.post(
                        f"{self.relay_url}/v1/unpair",
                        headers={"Authorization": f"Bearer {stored['token']}"},
                        timeout=aiohttp.ClientTimeout(total=10),
                    )
            except (aiohttp.ClientError, asyncio.TimeoutError):
                logger.info("Platform not reachable; disconnected here only")
        self.credentials_repo.delete(_CREDENTIAL)
        self.settings_repo.delete(CONNECTED_SETTING)
        if settings_truthy(self.settings_repo.get("platform.set_ask_user")):
            self.settings_repo.set(_ASK_USER, False, value_type="bool")
            self.settings_repo.delete("platform.set_ask_user")
        self.state = "off"

    # ── Running ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if os.getenv("MANAGED_API_KEY") or not self.credentials() or self._task:
            return
        self.state = "connecting"
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        """Keep the control socket up; the request sockets live only while it does."""
        delay = 1.0
        async with (
            aiohttp.ClientSession(trust_env=True, connector=aiohttp.TCPConnector(limit=0)) as http,
            aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=0),
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
                auto_decompress=False,
            ) as local,
        ):
            while True:
                stored = self.credentials()
                if not stored:
                    return
                state = "reconnecting"
                try:
                    async with await self._dial(http, stored["token"], "control") as control:
                        delay = 1.0
                        self.state, self.since_lost = "connected", None
                        logger.info("Connected to the platform")
                        self._fill(http, local, stored["token"])
                        async for message in control:
                            if message.type == aiohttp.WSMsgType.TEXT:
                                self._notice(message.data)
                        state = _CLOSE_STATES.get(control.close_code, "reconnecting")
                except aiohttp.WSServerHandshakeError as e:
                    state = _STATUS_STATES.get(e.status, "reconnecting")
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                    logger.debug(f"Platform connection failed: {type(e).__name__}")
                except Exception:
                    logger.exception("Platform connection failed")
                finally:
                    await self._drop_workers()

                if self.state == "connected":
                    self.since_lost = datetime.now(timezone.utc).isoformat()
                    logger.warning(f"Platform connection lost ({state})")
                self.state = state
                if state == "revoked":
                    # The token is dead; keep it off until a new code is entered
                    return
                wait = delay if state == "reconnecting" else _MAX_BACKOFF_SECONDS * 5
                await asyncio.sleep(wait + random.uniform(0, 1))
                delay = min(delay * 2, _MAX_BACKOFF_SECONDS)

    def _notice(self, data: str) -> None:
        try:
            self.update_by = json.loads(data).get("update_by")
        except (ValueError, AttributeError):
            pass

    def _dial(self, http: aiohttp.ClientSession, token: str, role: str):
        return asyncio.wait_for(
            http.ws_connect(
                f"{self.relay_url}/v1/tunnel",
                heartbeat=_HEARTBEAT_SECONDS,
                max_msg_size=1024 * 1024,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Connector-Role": role,
                    "X-Connector-Id": self.connector_id,
                    "X-Connector-Version": __version__,
                    "X-Connector-Protocol": str(PROTOCOL),
                    "User-Agent": f"open-assistant/{__version__} (connector)",
                },
            ),
            timeout=20,
        )

    def _fill(self, http, local, token: str) -> None:
        """Keep enough sockets waiting for requests."""
        while self._idle < _IDLE_SOCKETS and len(self._workers) < _MAX_SOCKETS:
            self._idle += 1
            worker = asyncio.create_task(self._worker(http, local, token))
            self._workers.add(worker)
            worker.add_done_callback(self._workers.discard)

    async def _drop_workers(self) -> None:
        workers = list(self._workers)
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        self._workers.clear()
        self._idle = 0

    async def _worker(self, http, local, token: str) -> None:
        """One request socket: wait for a request, answer it, wait again."""
        idle = True
        try:
            async with await self._dial(http, token, "request") as ws:
                frames: asyncio.Queue = asyncio.Queue(maxsize=16)
                reader = asyncio.create_task(self._read(ws, frames))
                try:
                    while True:
                        message = await frames.get()
                        if message is None or message.type != aiohttp.WSMsgType.TEXT:
                            return
                        head = json.loads(message.data)
                        if head.get("t") != "req":
                            return
                        idle = False
                        self._idle -= 1
                        self._fill(http, local, token)
                        await ws.send_json({"t": "accept"})
                        if not await self._serve(ws, local, head, frames):
                            return
                        if self._idle >= 2 * _IDLE_SOCKETS:
                            return  # what a burst opened is let go again
                        idle = True
                        self._idle += 1
                finally:
                    reader.cancel()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            await asyncio.sleep(random.uniform(1, 3))
        finally:
            if idle:
                self._idle = max(0, self._idle - 1)
            current = asyncio.current_task()
            self._workers.discard(current)
            if self.state == "connected" and not current.cancelling():
                self._fill(http, local, token)

    @staticmethod
    async def _read(ws, frames: asyncio.Queue) -> None:
        """The one reader of a socket: cancelling a receive would spoil the socket."""
        try:
            async for message in ws:
                await frames.put(message)
        finally:
            await frames.put(None)

    async def _serve(self, ws, local, head: dict, frames: asyncio.Queue) -> bool:
        """Answer one request. False when the socket can't be used again."""
        incoming: asyncio.Queue = asyncio.Queue(maxsize=16)

        async def body() -> AsyncIterator[bytes]:
            while (chunk := await incoming.get()) is not None:
                yield chunk

        async def feed() -> bool:
            """Pass the body on. False when the socket went away instead."""
            while True:
                message = await frames.get()
                if message is None:
                    return False
                if message.type == aiohttp.WSMsgType.BINARY:
                    await incoming.put(message.data)
                else:
                    await incoming.put(None)
                    return True

        fed = asyncio.create_task(feed())
        answer = asyncio.create_task(self._answer(ws, local, head, body()))
        tasks = [fed, answer]
        try:
            await asyncio.wait({fed, answer}, return_when=asyncio.FIRST_COMPLETED)
            if fed.done():
                if not fed.result():
                    return False
                # The body is complete: a frame now can only mean the relay gave up
                gone = asyncio.create_task(frames.get())
                tasks.append(gone)
                await asyncio.wait({answer, gone}, return_when=asyncio.FIRST_COMPLETED)
                if not answer.done():
                    return False
            await answer
            # Answered without reading the whole body: take the rest off the socket
            while not fed.done():
                drained = asyncio.create_task(incoming.get())
                tasks.append(drained)
                await asyncio.wait({drained, fed}, return_when=asyncio.FIRST_COMPLETED)
            return fed.result() and not ws.closed
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _answer(self, ws, local, head: dict, body: AsyncIterator[bytes]) -> None:
        method = str(head.get("method", "")).upper()
        raw_path = str(head.get("path", ""))
        started = False
        try:
            path = allowed_path(raw_path)
            data: Any = body
            if method not in ("GET", "HEAD") and path.split("/")[1] == "settings":
                content = b""
                async for chunk in body:
                    content += chunk
                    if len(content) > _MAX_CHECKED_BODY:
                        raise Refused("The request is too large")
                data = check_settings_change(method, path, content)
            query = str(head.get("query", ""))
            url = f"{self.local}/{path}" + (f"?{query}" if query else "")
            headers = {
                k: v
                for k, v in (head.get("headers") or {}).items()
                if k.lower() in _REQUEST_HEADERS
            }
            headers["Accept-Encoding"] = "identity"
            logger.info(f"Platform request: {method} /{path}")
            async with local.request(
                method,
                url,
                headers=headers,
                data=None if method in ("GET", "HEAD") else data,
                allow_redirects=False,
            ) as response:
                await ws.send_json(
                    {
                        "t": "res",
                        "status": response.status,
                        "headers": {
                            k: v
                            for k, v in response.headers.items()
                            if k.lower() in _RESPONSE_HEADERS
                        },
                    }
                )
                started = True
                async for chunk in response.content.iter_any():
                    for start in range(0, len(chunk), 256 * 1024):
                        await ws.send_bytes(chunk[start : start + 256 * 1024])
        except Refused as e:
            logger.warning(f"Refused from the platform: {method} /{raw_path}")
            await self._reply(ws, 403, str(e))
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning(f"Platform request failed: {type(e).__name__}")
            if started:
                await ws.close()
                return
            await self._reply(ws, 502, "The assistant could not answer")
        await ws.send_json({"t": "end"})

    @staticmethod
    async def _reply(ws, status: int, detail: str) -> None:
        await ws.send_json(
            {"t": "res", "status": status, "headers": {"content-type": "application/json"}}
        )
        await ws.send_bytes(json.dumps({"detail": detail}).encode())


def is_connected(settings_repo) -> bool:
    return bool(settings_repo) and settings_truthy(settings_repo.get(CONNECTED_SETTING))
