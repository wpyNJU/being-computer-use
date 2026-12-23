"""Offline compatibility checks for Portal Desktop's Being connection links."""

import json
import os
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from being_cu.config import ASR_WS_MODEL, Preferences, UserError, account, parse_being_link


class BeingLinkTests(TestCase):
    def assert_invalid(self, link):
        with self.assertRaises(UserError) as caught:
            parse_being_link(link)
        message = str(caught.exception)
        for private in (link, "fixture-token-1234", "other-token-1234", "relay-key", "fixture-pass"):
            self.assertNotIn(private, message)

    def test_extracts_only_being_and_token(self):
        for link in (
            "  https://echo.example/Alice_42-x/?token=fixture-token-1234&relay_secret=relay-key  ",
            "https://echo.example:9443/Alice_42-x?secret=relay-key&token=fixture-token-1234",
            "http://127.0.0.1:9876/Alice_42-x/?token=fixture-token-1234",
            "http://localhost/Alice_42-x?token=fixture-token-1234",
        ):
            with self.subTest(link=link):
                self.assertEqual(parse_being_link(link), ("Alice_42-x", "fixture-token-1234"))

    def test_id_and_url_safe_token_boundaries(self):
        for being_id, token in (("a", "t" * 16), ("a" * 128, "Aa9._~-" + "x" * 2041)):
            with self.subTest(length=len(token)):
                link = f"https://echo.example/{being_id}/?token={token}"
                self.assertEqual(parse_being_link(link), (being_id, token))

    def test_save_and_reload_keeps_only_proxy_url_and_stores_token_in_vault(self):
        link = "https://echo.example/alice/?token=fixture-token-1234&relay_secret=relay-key"
        url = "wss://101.132.86.87/voice/alice/api/v3/sauc/bigmodel_async"
        with TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            vault = Mock()
            prefs = Preferences(folder, vault)
            saved = prefs.save({"being_link": link, "asr_model": "whisper-1"}, {})
            self.assertEqual(saved["asr_url"], url)
            self.assertEqual(saved["fast_url"], "wss://101.132.86.87/skydive/alice/cua/ws/cua")
            self.assertEqual(saved["fast_key"], saved["asr_key"])
            self.assertEqual(saved["asr_model"], ASR_WS_MODEL)
            self.assertNotIn("being_link", saved)
            public = prefs.path.read_text(encoding="utf-8")
            self.assertIn(url, public)
            for private in ("echo.example", "fixture-token-1234", "relay-key", "being_link", "asr_key"):
                self.assertNotIn(private, public)
            key = ("being-computer-use", account("asr", url))
            vault.set_password.assert_called_once_with(*key, "fixture-token-1234")
            vault.get_password.return_value = "fixture-token-1234"
            self.assertEqual(Preferences(folder, vault).load(), saved)
            vault.get_password.assert_called_once_with(*key)

    def test_rejects_invalid_origins_and_userinfo(self):
        for origin in (
            "file://", "https://", "https://[broken", "https://echo.example:bad",
            "http://echo.example", "http://localhost.example", "wss://echo.example",
            "https://user@echo.example", "https://user:fixture-pass@echo.example",
        ):
            with self.subTest(origin=origin):
                self.assert_invalid(f"{origin}/alice/?token=fixture-token-1234")

    def test_rejects_missing_or_ambiguous_being_id(self):
        for path in ("/", "//", "/alice/extra/", "/alice//", "/alice%2Fextra", "/..", "/" + "a" * 129):
            with self.subTest(path=path):
                self.assert_invalid(f"https://echo.example{path}?token=fixture-token-1234")

    def test_rejects_missing_duplicate_or_malformed_tokens(self):
        for suffix in (
            "", "?secret=relay-key", "?token=" + "t" * 15, "?token=", "?token=&token=other-token-1234",
            "?token=fixture-token-1234&token=other-token-1234", "?token=fixture-token-1234&%74oken=other-token-1234",
            "?token=fixture-token-1234%26b", "?token=fixture-token-1234+extra", "?token=fixture-token-1234%0D%0A",
            "?token=" + "x" * 2049,
        ):
            with self.subTest(suffix=suffix[:50]):
                self.assert_invalid(f"https://echo.example/alice/{suffix}")


class ProxyUpgradeTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.vault = Mock()
        self.p = Preferences(self.enterContext(TemporaryDirectory()), self.vault)
        self.token = "synthetic-loom-token"
        self.voice = "wss://101.132.86.87/voice/alice/api/v3/sauc/bigmodel_async"
        self.fast = "wss://101.132.86.87/skydive/alice/cua/ws/cua"
        self.legacy = "wss://115.190.110.32/cua/ws/cua"
        self.vault.get_password.return_value = self.token

    def test_legacy_direct_url_never_uses_its_old_key_and_no_disk_change_on_load(self):
        for url in ("", self.legacy):
            with self.subTest(url=url):
                self.vault.reset_mock()
                stored = json.dumps(dict(fast_url=url, asr_url=self.voice, stored=["fast", "asr"],
                                         control_enabled=True))
                self.p.path.write_text(stored)
                cfg = self.p.load()
                self.assertEqual((cfg["fast_url"], cfg["asr_url"]), (self.fast, self.voice))
                self.assertEqual((cfg["fast_key"], cfg["asr_key"]), (self.token, self.token))
                self.assertTrue(cfg["control_enabled"])
                self.assertEqual(self.p.path.read_text(), stored)
                self.vault.get_password.assert_called_once_with("being-computer-use", account("asr", self.voice))
                self.vault.set_password.assert_not_called()
                self.vault.delete_password.assert_not_called()

    def test_app_startup_persists_only_public_proxy_settings_once(self):
        for url in ("", self.legacy):
            with self.subTest(url=url):
                saved = dict(fast_url=url, asr_url=self.voice, stored=["asr"],
                             control_enabled=True, model="previous-model")
                self.p.path.write_text(json.dumps(saved))
                cfg = self.p.load(migrate=True)
                public = json.loads(self.p.path.read_text())
                self.assertEqual(public, dict(saved, fast_url=self.fast, stored=["fast", "asr"]))
                self.assertNotIn(self.token, self.p.path.read_text())
                with patch.object(self.p, "_write_public") as write:
                    self.assertEqual(self.p.load(migrate=True), cfg)
                    write.assert_not_called()
        self.vault.set_password.assert_not_called()
        self.vault.delete_password.assert_not_called()

    def test_startup_keeps_custom_addresses_and_environment_overrides_off_disk(self):
        for url, env, key in (
            (self.legacy, {"BEING_ASR_URL": self.voice, "BEING_ASR_KEY": self.token}, self.token),
            (self.legacy, {"BEING_FAST_URL": "wss://other.test/ws"}, self.token),
            (self.legacy, {"BEING_ID": "alice", "BEING_TOKEN": self.token}, self.token),
            ("wss://custom.test/ws", {}, self.token),
            (self.legacy, {}, None),
            (self.legacy, {}, "invalid"),
        ):
            with self.subTest(url=url, overrides=list(env)), patch.dict(os.environ, env):
                original = json.dumps(dict(fast_url=url, asr_url=self.voice, stored=["asr"]))
                self.p.path.write_text(original)
                self.vault.get_password.return_value = key
                self.p.load(migrate=True)
                self.assertEqual(self.p.path.read_text(), original)

    def test_migration_respects_concurrent_saves_and_read_only_settings(self):
        original = json.dumps(dict(fast_url=self.legacy, asr_url=self.voice, stored=["asr"]))
        self.p.path.write_text(original)
        with patch.object(self.p, "_write_public", side_effect=PermissionError):
            self.assertEqual(self.p.load(migrate=True)["fast_url"], self.fast)
        self.assertTrue(self.p.asr_warning)
        self.assertEqual(self.p.path.read_text(), original)
        other = json.dumps(dict(fast_url="wss://custom.test/ws"))

        def user_save(*args):
            self.p.path.write_text(other)
            return self.token

        self.vault.get_password.side_effect = user_save
        self.p.load(migrate=True)
        self.assertEqual(self.p.path.read_text(), other)
        self.assertEqual(list(self.p.path.parent.iterdir()), [self.p.path])

    def test_custom_gateway_and_env_override_keep_separate_credentials(self):
        custom = "wss://example.test/ws/cua"
        self.p.save(dict(fast_url=custom, fast_key="custom", asr_url=self.voice, asr_key=self.token), {})
        self.vault.get_password.side_effect = lambda app, key: "custom" if key == account("fast", custom) else self.token
        cfg = self.p.load()
        self.assertEqual((cfg["fast_url"], cfg["fast_key"], cfg["asr_key"]), (custom, "custom", self.token))
        os.environ.update(BEING_FAST_URL="wss://other.test/ws", BEING_FAST_KEY="explicit")
        self.assertEqual(self.p.load()["fast_key"], "explicit")
        del os.environ["BEING_FAST_KEY"]
        self.assertEqual(self.p.load()["fast_key"], "")

    def test_environment_pair_without_settings_and_shared_secret_when_one_url_changes(self):
        os.environ.update(BEING_ID="alice", BEING_TOKEN=self.token)
        cfg = self.p.load()
        self.assertEqual((cfg["fast_url"], cfg["asr_url"]), (self.fast, self.voice))
        self.assertEqual((cfg["fast_key"], cfg["asr_key"]), (self.token, self.token))
        self.vault.get_password.assert_not_called()
        self.p.save(dict(cfg, asr_url="https://example.test/asr", asr_key="custom"), cfg)
        self.vault.delete_password.assert_not_called()
        os.environ.clear()
        self.vault.get_password.side_effect = ["custom", self.token]
        reloaded = self.p.load()
        self.assertEqual((reloaded["fast_key"], reloaded["asr_key"]), (self.token, "custom"))

    def test_mixed_proxy_identities_or_conflicting_credentials_rejected_before_save(self):
        cfg = dict(fast_url=self.fast, asr_url=self.voice, fast_key=self.token, asr_key=self.token)
        for change in (dict(fast_url=self.fast.replace("alice", "bob")), dict(fast_key="different-token-123")):
            with self.subTest(change=change), self.assertRaises(UserError):
                self.p.save({**cfg, **change}, {})
        self.vault.set_password.assert_not_called()
        self.assertFalse(self.p.path.exists())
