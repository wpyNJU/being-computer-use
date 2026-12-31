"""Localhost WebSocket IPC server for external UI shells (Web, Electron, desktop pets).

Binds strictly to 127.0.0.1 and requires a per-session bearer/query token so
unrelated browser tabs or processes cannot drive the desktop engine.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any

from aiohttp import WSMsgType, web

from .config import UserError
from .engine import Engine, public_settings


class IPCServer:
    """Expose an Engine over ws://127.0.0.1:<port>/ws?token=<token>."""

    def __init__(self, engine: Engine, *, host: str = "127.0.0.1", port: int = 8765, token: str | None = None):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("IPCServer must bind to loopback only.")
        self.engine = engine
        self.host = host
        self.port = port
        self.token = token or secrets.token_urlsafe(24)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._clients: set[web.WebSocketResponse] = set()
        self._unsubscribe = None
        self.bound_port: int = port

    def _authorized(self, request: web.Request) -> bool:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), self.token):
            return True
        query_token = request.query.get("token", "")
        return bool(query_token) and secrets.compare_digest(query_token, self.token)

    def _on_engine_event(self, event: dict[str, Any]) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        payload = json.dumps(event, ensure_ascii=False)
        self._loop.call_soon_threadsafe(self._broadcast, payload)

    def _broadcast(self, payload: str) -> None:
        for ws in list(self._clients):
            if ws.closed:
                self._clients.discard(ws)
                continue
            asyncio.create_task(self._safe_send(ws, payload))

    async def _safe_send(self, ws: web.WebSocketResponse, payload: str) -> None:
        try:
            await ws.send_str(payload)
        except Exception:
            self._clients.discard(ws)

    async def _ws_handler(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            return web.Response(status=401, text="Unauthorized")
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        self._clients.add(ws)
        try:
            await ws.send_json({"type": "hello", "settings": public_settings(self.engine.settings)})
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                req_id = None
                try:
                    data = json.loads(msg.data)
                    if not isinstance(data, dict):
                        raise UserError("消息必须是 JSON 对象。")
                    req_id = data.get("id")
                    result = self.engine.handle_command(data)
                    if req_id is not None:
                        await ws.send_json({"type": "ack", "id": req_id, **result})
                except (json.JSONDecodeError, ValueError, KeyError, UserError) as exc:
                    reply = {"type": "error", "error": str(exc)}
                    if req_id is not None:
                        reply["id"] = req_id
                    await ws.send_json(reply)
        finally:
            self._clients.discard(ws)
        return ws

    async def start(self) -> str:
        self._loop = asyncio.get_running_loop()
        app = web.Application()
        app.router.add_get("/ws", self._ws_handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        sockets = self._site._server.sockets if self._site._server else ()
        if sockets:
            self.bound_port = sockets[0].getsockname()[1]
        self._unsubscribe = self.engine.subscribe(self._on_engine_event)
        return f"ws://{self.host}:{self.bound_port}/ws?token={self.token}"

    async def stop(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        for ws in list(self._clients):
            await ws.close()
        self._clients.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None


async def serve_headless(
    engine: Engine,
    *,
    port: int = 8765,
    token: str | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Run Engine with no local UI, serving external shells over localhost WebSocket."""
    server = IPCServer(engine, port=port, token=token)
    url = await server.start()
    engine.start()
    print(json.dumps({"event": "ipc_ready", "url": url, "port": server.bound_port}, ensure_ascii=False), flush=True)
    done = stop_event if stop_event is not None else asyncio.Event()
    try:
        await done.wait()
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        await server.stop()
        engine.shutdown()
