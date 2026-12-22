"""Replace this adapter when the actual speech API contract is available."""

import asyncio

import aiohttp

from .config import UserError, validate_asr_url


class Transcriber:
    """Direct client-side HTTP transport. No audio goes through /ws/cua."""

    def __init__(self, http, config):
        self.http = http
        self.config = config

    def check(self):
        url = self.config["asr_url"]
        if not url:
            raise UserError("请在设置中填写直连 ASR 接口地址。")
        return validate_asr_url(url)

    async def transcribe(self, wav):
        headers = {}
        if self.config["asr_key"]:
            headers["Authorization"] = "Bearer " + self.config["asr_key"]
        form = aiohttp.FormData()
        form.add_field("file", wav, filename="utterance.wav", content_type="audio/wav")
        form.add_field("model", self.config["asr_model"])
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
