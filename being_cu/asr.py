"""Direct ASR only. No audio goes to the Qwen control gateway or dialogue model."""

import asyncio
import gzip
import io
import json
import struct
import uuid
import zlib
from contextlib import suppress
from urllib.parse import urlsplit

import aiohttp

from .config import UserError, being_asr_id, resolve_asr_model, validate_asr_url, validate_being_token

MAX_RESPONSE = 1024 * 1024
ASR_CONNECT_TIMEOUTS = (5, 8)
ASR_CONTEXT_MAX_ITEMS = 8
ASR_CONTEXT_MAX_ITEM_CHARS = 200
ASR_CONTEXT_MAX_CHARS = 800


def _recent_context(provider):
    """Collect bounded newest-first dialogue turns from an optional context provider."""
    if not callable(provider):
        return []
    items = provider() or ()
    kept = []
    total = 0
    for raw in items:
        if not isinstance(raw, str):
            continue
        line = " ".join(raw.split())
        if not line:
            continue
        if len(line) > ASR_CONTEXT_MAX_ITEM_CHARS:
            line = line[:ASR_CONTEXT_MAX_ITEM_CHARS]
        if kept and total + len(line) > ASR_CONTEXT_MAX_CHARS:
            break
        kept.append(line)
        total += len(line)
        if len(kept) >= ASR_CONTEXT_MAX_ITEMS:
            break
    return kept


class ASRError(UserError):
    """A safe message and machine-readable facts, never the gateway's raw response."""

    def __init__(self, message, *, stage, code, transient=False, service_code=None, status=None):
        super().__init__(message)
        self.transient = transient
        self.details = {"stage": stage, "code": code, "transient": transient,
                        "service_code": service_code, "status": status}


def _service_error(code):
    reasons = {
        45000001: "请求参数无效，请核对转写配置",
        45000081: "等待音频包超时",
        45000091: "本次识别已经结束",
        45000151: "音频格式不正确",
        55000031: "服务繁忙",
    }
    server_error = code // 100000 == 550
    reason = reasons.get(code, "服务内部错误" if server_error else "识别失败")
    return ASRError(f"转写{reason}（服务码 {code}）。", stage="receive", code="service",
                    transient=server_error or code in (45000081, 45000091), service_code=code)


def _packet(kind, payload, *, last=False):
    # SAUC v1. No sequence field on upload. Audio is raw PCM, config is JSON.
    body = gzip.compress(payload, compresslevel=1)
    return struct.pack(">BBBBI", 0x11, kind << 4 | (2 if last else 0),
                       0x11 if kind == 1 else 0x01, 0, len(body)) + body


def _response(frame):
    """Only final, complete recognition results can become desktop instructions."""
    try:
        if len(frame) < 8 or frame[0] >> 4 != 1:
            raise ValueError
        offset = 4 * (frame[0] & 15)
        kind, flags = divmod(frame[1], 16)
        codec, compression = divmod(frame[2], 16)
        if offset < 4 or offset + 4 > len(frame):
            raise ValueError
        if kind == 15:
            code = struct.unpack_from(">I", frame, offset)[0]
            if code == 45000002:  # No recognizable audio, even after local voice detection.
                return ""
            raise _service_error(code)
        if kind != 9 or flags > 3 or codec != 1 or compression not in (0, 1):
            raise ValueError
        if flags & 1:
            offset += 4  # Server sequence is optional, and may be signed.
        size = struct.unpack_from(">I", frame, offset)[0]
        body = frame[offset + 4:]
        if len(body) != size or size > MAX_RESPONSE:
            raise ValueError
        if compression:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as f:
                body = f.read(MAX_RESPONSE + 1)
            if len(body) > MAX_RESPONSE:
                raise ValueError
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError
        if not flags & 2:
            return None
        # SAUC may finish with just audio metadata when it did not detect words.
        # Never promote an earlier partial or infer a command from utterances.
        if "error" in data or data.get("code", 20000000) not in (0, 20000000):
            raise ValueError
        result = data.get("result")
        if result == [] or (result is None and "audio_info" in data):
            return ""
        if not isinstance(result, dict):
            raise ValueError
        text = result.get("text", "")
        if not isinstance(text, str):
            raise ValueError
        return text.strip()
    except (ValueError, struct.error, OSError, EOFError, zlib.error, RecursionError):
        raise ASRError("转写响应格式错误，请确认服务支持豆包 SAUC 二进制协议。",
                       stage="receive", code="invalid_frame", transient=True) from None


async def _receive(ws):
    async for message in ws:
        if message.type == aiohttp.WSMsgType.ERROR:
            raise ASRError("转写连接异常。", stage="receive", code="ws_error", transient=True)
        if message.type != aiohttp.WSMsgType.BINARY:
            raise ASRError("未收到 SAUC 二进制转写结果，请检查服务地址。",
                           stage="receive", code="invalid_protocol")
        final = _response(message.data)
        if final is not None:
            return final
    raise ASRError("转写连接提前断开。", stage="receive", code="disconnected", transient=True)


class Transcriber:

    def __init__(self, http, config, *, context=None):
        self.http = http
        self.config = config
        self.context = context

    @property
    def streaming(self):
        return self.config["asr_url"].startswith(("ws://", "wss://"))

    def check(self):
        url = self.config["asr_url"]
        if not url:
            raise UserError("请在设置中填写直连 ASR 接口地址。")
        validate_asr_url(url)
        if being_asr_id(url):
            validate_being_token(self.config.get("asr_key"))
        if urlsplit(url).hostname == "openspeech.bytedance.com" and not self.config.get("asr_key"):
            raise UserError("请在设置中填写豆包语音识别的 API Key。")
        return url

    async def stream(self, packets):
        """One socket per locally detected utterance. Never open a dialogue session."""
        url = self.check()
        if not self.streaming:
            raise UserError("流式转写需要 WSS 地址。")
        if being_asr_id(url):
            # Being supplies the upstream resource ID, request IDs and vendor credentials.
            headers = {"Authorization": "Bearer " + self.config["asr_key"]}
        else:
            headers = {
                "X-Api-Resource-Id": resolve_asr_model(url, self.config.get("asr_model", "")),
                "X-Api-Connect-Id": str(uuid.uuid4()),
                "X-Api-Request-Id": str(uuid.uuid4()),
                "X-Api-Sequence": "-1",
            }
            if self.config.get("asr_key"):
                headers["X-Api-Key"] = self.config["asr_key"]
        request = {
            "model_name": "bigmodel",
            "result_type": "full",
            "enable_punc": True,
            "enable_itn": True,
            "enable_ddc": True,
            "enable_nonstream": True,
        }
        recent = _recent_context(self.context)
        if recent:
            request["corpus"] = {
                "context": json.dumps(
                    {
                        "context_type": "dialog_ctx",
                        "context_data": [{"text": item} for item in recent],
                    },
                    ensure_ascii=False,
                )
            }
        settings = {
            "user": {"uid": "being-computer-use"},
            "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
            "request": request,
        }
        ws = None
        reader = None
        stage = "connect"
        try:
            for attempt, timeout in enumerate(ASR_CONNECT_TIMEOUTS):
                stage = "connect"
                try:
                    async with asyncio.timeout(timeout):
                        ws = await self.http.ws_connect(url, headers=headers, max_msg_size=MAX_RESPONSE, compress=0)
                        stage = "configure"
                        await ws.send_bytes(_packet(1, json.dumps(settings).encode()))
                    break
                except TimeoutError:
                    if ws is not None:
                        with suppress(TimeoutError, aiohttp.ClientError, ConnectionError):
                            await asyncio.wait_for(ws.close(), 1)
                        ws = None
                    if attempt + 1 >= len(ASR_CONNECT_TIMEOUTS):
                        raise
                    if not being_asr_id(url):
                        headers["X-Api-Connect-Id"] = str(uuid.uuid4())
                        headers["X-Api-Request-Id"] = str(uuid.uuid4())
            reader = asyncio.create_task(_receive(ws))
            stage = "send_audio"
            async for pcm, last in packets:
                if reader.done():
                    if reader.result() == "":
                        return ""
                    raise ASRError("转写服务过早结束。", stage="receive", code="early_final", transient=True)
                async with asyncio.timeout(3):
                    await ws.send_bytes(_packet(2, pcm, last=last))
                if last:
                    stage = "wait_final"
                    return await asyncio.wait_for(reader, 10)
            raise ASRError("语音输入不完整，本句未执行。", stage=stage, code="incomplete")
        except aiohttp.WSServerHandshakeError as exc:
            reason = "，请检查转写密钥和资源 ID" if exc.status in (401, 403) else ""
            if reason and being_asr_id(url):
                reason = "，请检查 Being 链接中的 ID 和 Token"
            raise ASRError(f"转写连接失败（HTTP {exc.status}）{reason}。", stage=stage, code="handshake",
                           status=exc.status, transient=exc.status in (408, 429) or 500 <= exc.status < 600) from None
        except TimeoutError:
            raise ASRError("流式转写超时。", stage=stage, code="timeout", transient=True) from None
        except aiohttp.ClientSSLError:
            raise ASRError("转写服务证书校验失败。", stage=stage, code="tls") from None
        except (aiohttp.ClientConnectionError, ConnectionError):
            if reader is not None and reader.done() and not reader.cancelled():
                reader.result()  # Prefer the original service error over a subsequent send failure.
            raise ASRError("流式转写网络连接中断。", stage=stage, code="network", transient=True) from None
        except (aiohttp.ClientError, ValueError):
            raise ASRError("无法连接流式转写服务，请检查转写地址和网络。", stage=stage, code="connection") from None
        finally:
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            if ws is not None:
                with suppress(TimeoutError, aiohttp.ClientError, ConnectionError):
                    await asyncio.wait_for(ws.close(), 1)

    async def transcribe(self, wav):
        if self.streaming:
            raise UserError("WSS 转写需要流式 PCM 输入。")
        headers = {}
        if self.config["asr_key"]:
            headers["Authorization"] = "Bearer " + self.config["asr_key"]
        form = aiohttp.FormData()
        form.add_field("file", wav, filename="utterance.wav", content_type="audio/wav")
        form.add_field("model", self.config["asr_model"])
        recent = _recent_context(self.context)
        if recent:
            form.add_field("prompt", " ".join(reversed(recent))[:400])
        try:
            async with (
                asyncio.timeout(15),
                self.http.post(self.check(), data=form, headers=headers, allow_redirects=False) as response,
            ):
                if response.status != 200:
                    raise UserError(f"转写失败（HTTP {response.status}），请检查 ASR 接口。")
                data = await response.json()
                if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                    raise UserError("ASR 未返回 text 字段。")
                return data["text"].strip()
        except (aiohttp.ClientError, ValueError, TimeoutError):
            raise UserError("语音转写服务不可用，请检查地址、协议和密钥。") from None
