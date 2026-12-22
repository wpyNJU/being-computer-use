"""Authenticated adapter. Upstream endpoints and model IDs come only from the host."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .stream import GatewayError, error_packet, run_stream


@dataclass(frozen=True, repr=False)
class Config:
    token: str
    base_url: str
    model: str = "qwen4-35b-a3b"
    key: str = ""

    @classmethod
    def load(cls):
        env = os.environ
        return cls(
            env.get("GATEWAY_TOKEN", "").strip(),
            env.get("QWEN_BASE_URL", ""),
            env.get("QWEN_MODEL", "qwen4-35b-a3b"),
            env.get("QWEN_API_KEY", ""),
        )

    def __post_init__(self):
        if not self.token or not self.token.isascii():
            raise ValueError("Set GATEWAY_TOKEN to a nonempty ASCII secret")
        endpoint = urlsplit(self.base_url)
        if (
            not endpoint.hostname
            or endpoint.scheme not in {"http", "https"}
            or endpoint.username
            or endpoint.password
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("Set QWEN_BASE_URL to an HTTP(S) API root")


def object_result(content):
    if not isinstance(content, str):
        raise ValueError("model output")
    value = content.strip()
    if value.startswith("```") and value.endswith("```"):
        value = value[3:-3].removeprefix("json").strip()
    result = json.loads(value)
    if not isinstance(result, dict):
        raise ValueError("model output")
    return result


class Backend:
    def __init__(self, config, http):
        self.cfg, self.http = config, http
        self.model = config.model
        self.fast = asyncio.Semaphore(4)
        self.slow = asyncio.Semaphore(2)

    async def _post(self, url, key, **kwargs):
        headers = {"Authorization": "Bearer " + key} if key else {}
        async with self.http.post(url, allow_redirects=False, headers=headers, **kwargs) as response:
            if response.status != 200:
                raise GatewayError("UPSTREAM_HTTP_ERROR", status=response.status)
            try:
                return await response.json()
            except (aiohttp.ContentTypeError, ValueError, RecursionError):
                raise GatewayError("INVALID_MODEL_OUTPUT") from None

    async def complete(self, system, context, images, *, fast=False):
        # Legacy clients embed a snapshot of the planner context in goal.
        # Keep its initial strategy only until a live instruction replaces it.
        if fast and context.get("guidance") and isinstance(context.get("goal"), str):
            try:
                goal = json.loads(context["goal"])
            except (ValueError, RecursionError):
                goal = None
            if isinstance(goal, dict) and "directive" in goal:
                goal["directive"] = ""
                context = dict(context, goal=json.dumps(goal, ensure_ascii=False))
        text = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        if len(text) > 128000 or len(system) > 32000:
            raise GatewayError("EXECUTION_FAILED" if fast else "INVALID_PLAN")
        parts = [{"type": "text", "text": text}]
        parts.extend(
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + im}} for im in images
        )
        payload = dict(
            model=self.model,
            temperature=0.1,
            max_tokens=192 if fast else 768,
            chat_template_kwargs={"enable_thinking": False},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": parts}],
            response_format={"type": "json_object"},
        )
        # Include queueing time so a busy model cannot strand a client.
        async with asyncio.timeout(8 if fast else 10), self.fast if fast else self.slow:
            raw = await self._post(
                self.cfg.base_url.rstrip("/") + "/chat/completions", self.cfg.key, json=payload
            )
        try:
            choice = raw["choices"][0]
            if not isinstance(choice, dict):
                raise ValueError("choice")
            if choice.get("finish_reason") == "length":
                raise GatewayError("MODEL_TRUNCATED")
            if choice.get("finish_reason") == "content_filter":
                raise GatewayError("MODEL_FILTERED")
            return object_result(choice["message"]["content"])
        except GatewayError:
            raise
        except (KeyError, IndexError, TypeError, ValueError, RecursionError):
            raise GatewayError("INVALID_MODEL_OUTPUT") from None


def make_app(config: Config):
    app = web.Application()
    backend = None

    async def setup(_):
        nonlocal backend
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            backend = Backend(config, session)
            yield

    async def handler(req):
        bearer = req.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(bearer, ("Bearer " + config.token).encode()):
            raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=13 * 1024**2, compress=False)
        await ws.prepare(req)
        try:
            await run_stream(ws, backend)
        except (ConnectionError, asyncio.TimeoutError):
            pass
        except Exception as error:
            if not ws.closed:
                await ws.send_json(error_packet(error))
        finally:
            await ws.close()
        return ws

    app.cleanup_ctx.append(setup)
    app.router.add_get("/ws/cua", handler)
    return app
