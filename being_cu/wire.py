"""A single WSS reader routes RPC replies separately from streamed CUA actions."""

import asyncio
import base64
import secrets
import struct
from contextlib import asynccontextmanager, suppress

import aiohttp

from .config import UserError, validate_url

HEADER = struct.Struct("!BBHHIH")


def packet(frame, seq, force):
    jpeg, width, height = frame
    return HEADER.pack(1, int(force), width, height, seq, 0) + jpeg


def session(**kwargs):
    trace = aiohttp.TraceConfig()

    async def reject_redirect(*args):
        raise UserError("拒绝重定向，请直接填写最终服务地址。")

    trace.on_request_redirect.append(reject_redirect)
    return aiohttp.ClientSession(
        trace_configs=[trace], timeout=aiohttp.ClientTimeout(connect=6, total=None), **kwargs
    )


class Wire:
    def __init__(self, http, config):
        self.http = http
        self.config = config

    def endpoint(self):
        if not self.config["fast_url"]:
            raise UserError("请点击齿轮设置 Qwen4 网关。")
        return validate_url(self.config["fast_url"])

    @asynccontextmanager
    async def connect(self):
        key = self.config["fast_key"]
        headers = {"Authorization": "Bearer " + key, "X-API-Key": key} if key else {}
        try:
            async with self.http.ws_connect(
                self.endpoint(), headers=headers, heartbeat=20, max_msg_size=1024 * 1024, compress=0
            ) as ws:
                link = Link(ws, self.config["model"])
                reader = asyncio.create_task(link.read())
                try:
                    yield link
                finally:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
        except aiohttp.WSServerHandshakeError as exc:
            raise UserError(f"网关握手失败（HTTP {exc.status}），请检查路径和密钥。") from None
        except aiohttp.ClientConnectorCertificateError:
            raise UserError("网关证书校验失败，请使用证书匹配的地址。") from None
        except (aiohttp.ClientError, ConnectionError, TimeoutError):
            raise UserError("网关连接失败，请检查网络。") from None


class Link:
    def __init__(self, ws, model):
        self.ws = ws
        self.model = model
        self.pending = {}
        self.events = asyncio.Queue(maxsize=32)
        self.closed = False

    async def read(self):
        try:
            async for msg in self.ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                event = msg.json()
                if not isinstance(event, dict):
                    break
                rid = event.get("request_id")
                if rid is not None:
                    future = self.pending.get(rid)
                    if future and not future.done():
                        future.set_result(event)
                elif event.get("type") != "plan_result":
                    self.events.put_nowait(event)
        finally:
            self.closed = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(UserError("网关已断开。"))
            while not self.events.empty():
                self.events.get_nowait()
            self.events.put_nowait(None)

    async def receive(self):
        event = await self.events.get()
        if event is None:
            raise UserError("网关已断开，已停止操作。")
        return event

    async def plan(self, kind, system, context, *images, frame_seqs=()):
        if self.closed:
            raise UserError("网关已断开。")
        rid = secrets.token_hex(12)
        future = self.pending[rid] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(10):
                await self.ws.send_json(
                    dict(
                        type="plan",
                        kind=kind,
                        request_id=rid,
                        model=self.model,
                        system=system,
                        context=context,
                        frame_seqs=list(frame_seqs),
                        images=[base64.b64encode(im).decode("ascii") for im in images if im],
                    )
                )
                event = await future
            if event.get("type") != "plan_result" or not isinstance(event.get("result"), dict):
                raise UserError("慢脑未返回有效结果。请核对统一网关协议。")
            return event["result"]
        except TimeoutError:
            raise UserError("慢脑请求超过 10 秒，未确认结果。") from None
        finally:
            self.pending.pop(rid, None)
            if future.cancelled() and not self.ws.closed:
                with suppress(Exception):
                    async with asyncio.timeout(0.3):
                        await self.ws.send_json(dict(type="cancel_plan", request_id=rid))
