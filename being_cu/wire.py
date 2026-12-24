"""A single WSS reader routes RPC replies separately from streamed CUA actions."""

import asyncio
import base64
import re
import secrets
import struct
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress

import aiohttp

from .config import UserError, being_cua_id, validate_being_token, validate_cua_url
from .diagnostics import trace, trace_error

HEADER = struct.Struct("!BBHHIH")
HANDSHAKE_SECONDS = 15
_TERMINAL = ("error", "task.fail")
_PLAN_KINDS = ("intent", "plan", "review", "zoom")


_REASONS = {
    "EXECUTION_TIMEOUT": "请求超时",
    "PLANNING_TIMEOUT": "请求超时",
    "UPSTREAM_HTTP_ERROR": "模型服务返回错误",
    "MODEL_TRUNCATED": "模型输出达到长度上限，结果被截断",
    "MODEL_FILTERED": "模型服务拦截了输出",
    "INVALID_MODEL_OUTPUT": "模型没有返回有效的 JSON 对象",
    "INVALID_ACTION": "模型返回了不支持的动作",
    "INVALID_FRAME": "网关未能读取画面或消息",
    "INVALID_PLAN": "规划请求参数无效",
    "FRAME_EXPIRED": "引用的画面已过期",
    "BUSY": "网关繁忙",
    "UNAUTHORIZED": "网关拒绝了凭证",
    "UNSUPPORTED_MESSAGE": "网关不支持当前消息类型",
    "EXECUTION_FAILED": "网关报告失败，未提供具体原因",
    "PLANNING_FAILED": "网关报告失败，未提供具体原因",
}


def _elapsed(start):
    return round((time.monotonic() - start) * 1000)


def _http_status(value):
    if isinstance(value, str) and re.fullmatch(r"[1-5][0-9]{2}", value):
        value = int(value)
    if type(value) is int and 100 <= value <= 599:
        return value


def _error_details(event, planning):
    """Inspect only bounded, known fields. Never return the gateway's free-form text."""
    detail = event.get("error")
    sources = (detail, event) if isinstance(detail, dict) else (event,)
    fields = ("code", "error_code", "message", "reason", "summary", "detail", "error")
    hint = " ".join(
        value[:500] for source in sources for key in fields
        if isinstance(value := source.get(key), str)
    ).lower().replace("_", " ")
    status = next((
        n for source in sources for key in ("status", "status_code", "http_status", "upstream_status")
        if (n := _http_status(source.get(key))) is not None
    ), None)
    status_source = "field" if status is not None else "none"
    if status is None and (match := re.search(r"\bhttp(?:/\d(?:\.\d)?)?\s*[:=]?\s*([45]\d\d)\b", hint)):
        status, status_source = int(match[1]), "message"
    for source in sources:
        for key in ("code", "error_code"):
            raw = source.get(key)
            code = raw[:64].upper() if isinstance(raw, str) else ""
            if code in _REASONS and code not in ("EXECUTION_FAILED", "PLANNING_FAILED"):
                return code, "service", status, status_source
    # An unspecified failure code may accompany a more specific legacy field.
    if status is not None and status >= 400:
        return "UPSTREAM_HTTP_ERROR", "inferred", status, status_source
    for source in sources:
        if source.get("finish_reason") == "length":
            return "MODEL_TRUNCATED", "inferred", status, status_source
        if source.get("finish_reason") == "content_filter":
            return "MODEL_FILTERED", "inferred", status, status_source
    categories = (
        ("UNSUPPORTED_MESSAGE", ("unknown message", "unsupported message", "unsupported interrupt",
                                 "unknown interrupt", "未知消息", "不支持的消息")),
        ("UNAUTHORIZED", ("unauthorized", "authentication failed", "鉴权失败")),
        ("FRAME_EXPIRED", ("frame expired", "frame not found", "帧已过期")),
        ("INVALID_FRAME", ("invalid frame", "invalid jpeg", "无效的消息或画面")),
        ("MODEL_TRUNCATED", ("truncated", "finish reason=length", "输出截断", "输出被截断", "输出达到长度上限")),
        ("INVALID_MODEL_OUTPUT", ("invalid json", "jsondecodeerror")),
        ("INVALID_ACTION", ("invalid action", "unsupported action", "无效动作")),
        ("BUSY", ("busy", "overload", "rate limit", "繁忙")),
        ("PLANNING_TIMEOUT" if planning else "EXECUTION_TIMEOUT", ("timeout", "timed out", "超时")),
    )
    matches = {key for key, words in categories if any(word in hint for word in words)}
    if len(matches) == 1:
        return matches.pop(), "inferred", status, status_source
    return ("PLANNING_FAILED" if planning else "EXECUTION_FAILED"), "unclassified", status, status_source


class GatewayError(UserError):
    """Report only known categories and numeric metadata, never raw upstream output."""

    def __init__(self, event, *, planning=False, elapsed=None):
        self.code, self.code_source, self.status, self.status_source = _error_details(event, planning)
        code, status = self.code, self.status
        self.transient = code in {
            "EXECUTION_TIMEOUT",
            "PLANNING_TIMEOUT",
            "EXECUTION_FAILED",
            "PLANNING_FAILED",
            "BUSY",
            "MODEL_TRUNCATED",
            "INVALID_MODEL_OUTPUT",
            "FRAME_EXPIRED",
        } or (
            code == "UPSTREAM_HTTP_ERROR" and type(status) is int and status in (408, 429, 500, 502, 503, 504)
        )
        reason = _REASONS[code]
        if code == "UPSTREAM_HTTP_ERROR" and type(status) is int and 100 <= status <= 599:
            reason += f"（HTTP {status}）"
        frame = event.get("frame_seq")
        stage = "规划" if planning else "执行"
        if type(frame) is int and 0 < frame <= 0xFFFFFFFF:
            stage += f" · 第 {frame} 帧"
        if elapsed is not None:
            stage += f" · {elapsed:.1f} 秒"
        super().__init__(f"{stage} · {reason}。")


def packet(frame, seq, force):
    jpeg, width, height = frame
    return HEADER.pack(1, int(force), width, height, seq, 0) + jpeg


def session(**kwargs):
    config = aiohttp.TraceConfig()

    async def reject_redirect(*args):
        raise UserError("拒绝重定向，请直接填写最终服务地址。")

    config.on_request_redirect.append(reject_redirect)
    return aiohttp.ClientSession(
        trace_configs=[config], timeout=aiohttp.ClientTimeout(connect=HANDSHAKE_SECONDS, total=None), **kwargs
    )


class Wire:
    def __init__(self, http, config):
        self.http = http
        self.config = config

    def endpoint(self):
        if not self.config["fast_url"]:
            raise UserError("请点击齿轮，粘贴完整的 Being 链接并保存。")
        return validate_cua_url(self.config["fast_url"])

    @asynccontextmanager
    async def connect(self):
        url = self.endpoint()
        key = self.config.get("fast_key", "")
        if being_cua_id(url):
            headers = {"Authorization": "Bearer " + validate_being_token(key)}
        else:
            headers = {"Authorization": "Bearer " + key, "X-API-Key": key} if key else {}
        started, ws = time.monotonic(), None
        trace("wire_connect")
        try:
            async with AsyncExitStack() as stack:
                # Bound both TLS and the HTTP upgrade, but never a running turn.
                opening = self.http.ws_connect(
                    url, headers=headers, heartbeat=20, max_msg_size=1024 * 1024, compress=0
                )
                try:
                    async with asyncio.timeout(HANDSHAKE_SECONDS):
                        ws = await stack.enter_async_context(opening)
                except TimeoutError as exc:
                    trace_error("wire_connect_error", exc, outcome="timeout", elapsed_ms=_elapsed(started))
                    raise UserError("连接网关超时，请检查网络后重试。") from None
                trace("wire_connected", elapsed_ms=_elapsed(started))
                link = Link(
                    ws,
                    self.config["model"],
                    self.config.get("thinking", "off"),
                    self.config.get("plan_model"),
                )
                reader = asyncio.create_task(link.read())
                try:
                    yield link
                finally:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
        except aiohttp.WSServerHandshakeError as exc:
            trace_error("wire_connect_error", exc, status=_http_status(exc.status), elapsed_ms=_elapsed(started))
            if being_cua_id(url) and exc.status in (401, 403):
                raise UserError(f"执行与规划鉴权失败（HTTP {exc.status}），请检查 Being 链接中的 ID 和 Token。") from None
            raise UserError(f"网关握手失败（HTTP {exc.status}），请检查路径和密钥。") from None
        except aiohttp.ClientConnectorCertificateError as exc:
            trace_error("wire_connect_error", exc, outcome="certificate", elapsed_ms=_elapsed(started))
            raise UserError("网关证书校验失败，请使用证书匹配的地址。") from None
        except (aiohttp.ClientError, ConnectionError, TimeoutError) as exc:
            trace_error("wire_connect_error" if ws is None else "wire_link_error", exc, elapsed_ms=_elapsed(started))
            raise UserError("网关连接失败，请检查网络。") from None
        finally:
            if ws is not None:
                code = getattr(ws, "close_code", None)
                close_code = int(code) if isinstance(code, int) and 1000 <= code <= 4999 else None
                trace("wire_disconnected", close_code=close_code, elapsed_ms=_elapsed(started))


def _trace_gateway_error(event, *, rpc, matched):
    # Record terminal packets before routing, even if a concurrent socket write fails.
    error = GatewayError(event, planning=rpc)
    detail = event.get("error")
    nested = detail if isinstance(detail, dict) else {}
    fields = {
        "has_" + key: key in event or key in nested
        for key in ("code", "error_code", "detail", "message", "summary", "reason", "finish_reason")
    }
    for key in ("goal_version", "frame_seq", "seq"):
        number = event.get(key)
        if type(number) is int and 0 <= number <= 0xFFFFFFFF:
            fields["version" if key == "goal_version" else key] = number
    if matched:
        fields["request_id"] = event["request_id"]  # Equal to a locally generated pending ID.
    trace("wire_error", event_type=event["type"], code=error.code, code_source=error.code_source,
          status=error.status, status_source=error.status_source, nested_error=bool(nested),
          stage="planning" if matched else "unmatched" if rpc else "execution", **fields)


class Link:
    def __init__(self, ws, model, thinking="off", plan_model=None):
        self.ws = ws
        self.model = model
        self.plan_model = plan_model or model
        self.thinking = "low" if str(thinking).strip().lower() == "low" else "off"
        self.pending = {}
        self.events = asyncio.Queue(maxsize=32)
        self.closed = False

    def _route(self, event):
        kind = event.get("type")
        rid = event.get("request_id")
        rpc = rid is not None and rid != ""
        future = self.pending.get(rid) if isinstance(rid, str) and rpc else None
        if kind in _TERMINAL:
            _trace_gateway_error(event, rpc=rpc, matched=future is not None)
        if future is not None and not future.done():
            future.set_result(event)
        elif rpc or kind == "plan_result":
            # Late or malformed replies must never enter the desktop action stream.
            trace("wire_rpc_ignored", outcome="late" if rpc else "missing_id",
                  event_type=kind if kind in (*_TERMINAL, "plan_result") else "unknown")
        else:
            if kind in ("ready", "session.ready"):
                trace("wire_ready")
            self.events.put_nowait(event)

    async def read(self):
        try:
            async for msg in self.ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type == aiohttp.WSMsgType.ERROR and isinstance(msg.data, BaseException):
                        trace_error("wire_read_error", msg.data)
                    else:
                        trace("wire_read_error", outcome="unexpected_frame")
                    break
                event = msg.json()
                if not isinstance(event, dict):
                    trace("wire_read_error", outcome="invalid_event")
                    break
                self._route(event)
        except Exception as exc:
            trace_error("wire_read_error", exc)
            raise
        finally:
            self.closed = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(UserError("网关已断开。"))
            terminal = []
            while not self.events.empty():
                event = self.events.get_nowait()
                if event.get("type") in _TERMINAL:
                    terminal.append(event)
            # A generic task.fail can follow a more useful error. Preserve their
            # order, but discard every queued action after disconnect.
            for event in terminal:
                self.events.put_nowait(event)
            if not self.events.full():
                self.events.put_nowait(None)

    async def receive(self):
        event = None if self.closed and self.events.empty() else await self.events.get()
        if event is None:
            raise UserError("网关已断开，已停止操作。")
        return event

    async def plan(self, kind, system, context, *images, frame_seqs=()):
        started = time.monotonic()
        meta = dict(kind=kind if kind in _PLAN_KINDS else "unknown", request_id=secrets.token_hex(12))
        if self.closed:
            trace("plan_error", outcome="disconnected", elapsed_ms=_elapsed(started), **meta)
            raise UserError("网关已断开。")
        rid = meta["request_id"]
        future = self.pending[rid] = asyncio.get_running_loop().create_future()
        try:
            refs = list(frame_seqs)
            trace("plan_request", image_count=sum(bool(im) for im in images), reference_count=len(refs), **meta)
            thinking_low = self.thinking == "low"
            payload = dict(
                type="plan",
                kind=kind,
                request_id=rid,
                model=self.plan_model,
                system=system,
                context=context,
                frame_seqs=refs,
                images=[base64.b64encode(im).decode("ascii") for im in images if im],
                enable_thinking=thinking_low,
            )
            if thinking_low:
                payload["reasoning_effort"] = "low"
            async with asyncio.timeout(15 if thinking_low else 10):
                await self.ws.send_json(payload)
                event = await future
            if event.get("type") in _TERMINAL:
                raise GatewayError(event, planning=True)
            if event.get("type") != "plan_result" or not isinstance(event.get("result"), dict):
                raise UserError("规划未返回有效结果，请核对网关协议。")
            trace("plan_response", outcome="ok", elapsed_ms=_elapsed(started), **meta)
            return event["result"]
        except GatewayError as exc:
            trace_error("plan_error", exc, elapsed_ms=_elapsed(started), code=exc.code, status=exc.status, **meta)
            raise
        except TimeoutError as exc:
            trace_error("plan_error", exc, code="PLANNING_TIMEOUT", elapsed_ms=_elapsed(started), **meta)
            raise UserError("规划请求超过 10 秒，未确认结果。") from None
        except asyncio.CancelledError:
            trace("plan_response", outcome="cancelled", elapsed_ms=_elapsed(started), **meta)
            raise
        except Exception as exc:
            trace_error("plan_error", exc, elapsed_ms=_elapsed(started), **meta)
            raise
        finally:
            self.pending.pop(rid, None)
            if future.cancelled() and not self.ws.closed:
                with suppress(Exception):
                    async with asyncio.timeout(0.3):
                        await self.ws.send_json(dict(type="cancel_plan", request_id=rid))
