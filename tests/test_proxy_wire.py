"""Exercise both Being WebSocket handshakes without opening a socket."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock

from aiohttp import WSServerHandshakeError

from being_cu.asr import Transcriber
from being_cu.config import UserError, normalized
from being_cu.wire import Wire

TOKEN = "synthetic_proxy-token_123"
LINK = f"https://example.test/alice/?token={TOKEN}"
CUA = "wss://101.132.86.87/skydive/alice/cua/ws/cua"
ASR = "wss://101.132.86.87/voice/alice/api/v3/sauc/bigmodel_async"


class ProxyWireTests(IsolatedAsyncioTestCase):
    async def attempt(self, service, config, failure=ConnectionError):
        # Stop at the upgrade. Wire enters aiohttp's context manager, while ASR awaits it.
        http = MagicMock()
        with self.assertRaises(UserError) as caught:
            if service == "fast":
                http.ws_connect.return_value.__aenter__.side_effect = failure
                async with Wire(http, config).connect():
                    self.fail("unexpected connection")
            else:
                http.ws_connect = AsyncMock(side_effect=failure)
                await Transcriber(http, config).stream(None)
        message = str(caught.exception)
        self.assertNotIn(TOKEN, message)
        self.assertNotIn("example.test", message)
        return http.ws_connect, message

    async def test_one_link_sends_only_the_same_bearer_to_both_exact_routes(self):
        config = normalized({"being_link": LINK})
        for service, url in (("fast", CUA), ("asr", ASR)):
            with self.subTest(service=service):
                connect, _ = await self.attempt(service, config)
                connect.assert_called_once()
                self.assertEqual(connect.call_args.args, (url,))
                self.assertFalse(connect.call_args.kwargs.get("params"))
                self.assertEqual(connect.call_args.kwargs["headers"], {"Authorization": f"Bearer {TOKEN}"})

    async def test_invalid_proxy_settings_never_reach_ws_connect(self):
        # Simulate stale settings at the transport boundary. The other service still has a key.
        config = normalized({"being_link": LINK})
        for service, url, crossed in (("fast", CUA, ASR), ("asr", ASR, CUA)):
            for invalid, key in (
                (url.replace("alice", ""), TOKEN),
                (url.replace("alice", "{being_id}"), TOKEN),
                (url.replace("alice", "a%2Fb"), TOKEN),
                (url.replace("alice", "a" * 129), TOKEN),
                (url + "/extra", TOKEN),
                (url + f"?token={TOKEN}", TOKEN),
                (crossed, TOKEN),
                (url, ""),
                (url, "x" * 15),
            ):
                with self.subTest(service=service, url=invalid, key_length=len(key)):
                    stale = {**config, f"{service}_url": invalid, f"{service}_key": key}
                    connect, _ = await self.attempt(service, stale)
                    connect.assert_not_called()

    async def test_custom_cua_gateway_keeps_both_auth_headers(self):
        url, key = "wss://gateway.example.test/ws/cua", "custom-key"
        connect, _ = await self.attempt("fast", normalized({"fast_url": url, "fast_key": key}))
        connect.assert_called_once()
        self.assertEqual(connect.call_args.args, (url,))
        self.assertEqual(connect.call_args.kwargs["headers"], {
            "Authorization": f"Bearer {key}", "X-API-Key": key,
        })

    async def test_proxy_auth_errors_point_to_being_link_without_echoing_server_details(self):
        config = normalized({"being_link": LINK})
        for service in ("fast", "asr"):
            for status in (401, 403):
                with self.subTest(service=service, status=status):
                    error = WSServerHandshakeError(
                        SimpleNamespace(real_url=LINK), (), status=status, message=f"rejected {TOKEN}"
                    )
                    connect, message = await self.attempt(service, config, error)
                    connect.assert_called_once()
                    self.assertIn(str(status), message)
                    self.assertRegex(message, r"Being\s*链接")
