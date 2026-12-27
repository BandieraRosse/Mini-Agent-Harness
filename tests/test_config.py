import json
import getpass
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent.config import Config, Preferences, key_path, load_api_key, save_api_key


class ConfigTests(unittest.TestCase):
    def test_retry_after_limit_survives_profile_save(self):
        prefs = Preferences()
        prefs.data['max_retry_after'] = 30
        prefs.save(prefs.config())
        self.assertEqual(Preferences().config('openai').max_retry_after, 30)
        for invalid in (True, -1, 3601, '30'):
            with self.assertRaisesRegex(ValueError, 'max_retry_after'):
                Config(max_retry_after=invalid)

    def test_hidden_prompt_callback_is_used_only_when_no_saved_key_exists(self):
        config = Config(provider='openai', base_url='https://example.com/v1')
        prompt = Mock(return_value='private-key')
        with patch('getpass.getpass') as fallback:
            self.assertEqual(load_api_key(config, self.user_dir, prompt=prompt), 'private-key')
            fallback.assert_not_called()
        prompt.assert_called_once_with('openai API key (hidden)')
        save_api_key(config, 'stored-key')
        prompt.reset_mock()
        self.assertEqual(load_api_key(config, self.user_dir, prompt=prompt), 'stored-key')
        prompt.assert_not_called()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.user_dir = Path(temporary.name) / "user"
        patched = patch("miniagent.config.user_directory", return_value=self.user_dir)
        patched.start()
        self.addCleanup(patched.stop)

    def test_provider_defaults_and_endpoint(self):
        self.assertEqual(Config().model, "deepseek-flash")
        self.assertEqual(Config().endpoint, "https://api.deepseek.com/responses")
        chat = Config(base_url="https://api.deepseek.com/chat/completions")
        self.assertFalse(chat.uses_responses)
        self.assertEqual(key_path(chat), key_path(Config()))
        self.assertTrue(Config(model="deepseek-v4-pro").uses_responses)
        self.assertTrue(Config(model="legacy-model").uses_responses)
        self.assertEqual(Config(model="legacy-model", base_url=Config().endpoint).endpoint, Config().endpoint)
        config = Config(provider="openai")
        self.assertEqual(config.model, "gpt-6.3-astra")
        self.assertEqual(config.endpoint, "https://124.221.221.10:8443/v1/responses")
        self.assertEqual(Config(base_url="https://example.com/v1/chat/completions/").endpoint,
                         "https://example.com/v1/chat/completions")

    def test_openai_default_preserves_saved_and_explicit_models(self):
        prefs = Preferences()
        self.assertEqual(prefs.config("openai").model, "gpt-6.3-astra")
        prefs.save(Config(provider="openai", model="gpt-6-astra"))
        self.assertEqual(Preferences().config().model, "gpt-6-astra")
        self.assertEqual(Preferences().config(model="gpt-6.2-astra").model, "gpt-6.2-astra")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits require Linux/macOS")
    def test_first_key_save_creates_private_directories_and_file(self):
        previous = os.umask(0o022)
        try:
            save_api_key(Config(), "synthetic-key")
        finally:
            os.umask(previous)
        path = key_path(Config())
        self.assertEqual(stat.S_IMODE(self.user_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_preferences_survive_restart_and_cli_overrides_do_not_persist(self):
        saved = Preferences()
        saved.save(Config(provider="openai", model="saved-model"))
        saved.save(Config(model="deep-model"))
        restarted = Preferences()
        self.assertEqual(restarted.config().model, "deep-model")
        self.assertEqual(restarted.config(provider="openai").model, "saved-model")
        self.assertEqual(restarted.config(model="temporary").model, "temporary")
        self.assertEqual(Preferences().config().model, "deep-model")
        self.assertNotIn("account", restarted.data)

    def test_retry_limit_survives_model_changes_including_zero(self):
        prefs = Preferences()
        self.assertEqual(prefs.config().max_retries, 2)
        for limit in (0, 5):
            prefs.data.update(max_retries=limit, max_retry_after=30)
            prefs.save(prefs.config(model="other"))
            config = Preferences().config()
            self.assertEqual((config.max_retries, config.max_retry_after), (limit, 30))
        prefs.data["max_retries"] = False
        with self.assertRaisesRegex(ValueError, "max_retries"):
            prefs.config()

    def test_modes_persist_and_effort_is_per_model(self):
        prefs = Preferences()
        prefs.save(Config(model="first", reasoning_effort="high"))
        prefs.save(Config(model="second", reasoning_effort="low", api_mode="chat", thinking_display="summary"))
        prefs.save_search(True, "bing")
        restored = Preferences()
        self.assertEqual(restored.config().reasoning_effort, "low")
        self.assertEqual(restored.config(model="first").reasoning_effort, "high")
        self.assertEqual(restored.config(model="new").reasoning_effort, "auto")
        self.assertEqual(restored.config().api_mode, "chat")
        self.assertEqual(restored.config().thinking_display, "summary")
        self.assertEqual(restored.config().search_mode, "bing")
        self.assertTrue(restored.config(base_url="https://example.org/responses").uses_responses)

    def test_legacy_relay_luna_migrates_once(self):
        self.user_dir.mkdir()
        data = {"provider": "openai", "profiles": {"openai": {"model": "gpt-6-luna"}}}
        (self.user_dir / "config.json").write_text(json.dumps(data), encoding="utf-8")
        prefs = Preferences()
        self.assertEqual(prefs.config().reasoning_effort, "high")
        prefs.save(Config(provider="openai", model="gpt-6-luna"))
        self.assertEqual(Preferences().config().reasoning_effort, "auto")

    def test_luna_protocol_is_scoped_to_relay_and_can_be_overridden(self):
        relay = "https://124.221.221.10:8443"
        for base in (relay, relay + "/v1", relay + "/v1/responses"):
            config = Config(provider="openai", model="gpt-6-luna", base_url=base)
            self.assertEqual(config.endpoint, relay + "/v1/responses")
            chat = Config(provider="openai", model=config.model, base_url=relay + "/v1/chat/completions")
            self.assertFalse(chat.uses_responses)
            self.assertEqual(key_path(config), key_path(chat))
        other = Config(provider="openai", model="gpt-6-luna", base_url="https://example.com")
        self.assertFalse(other.uses_responses)
        self.assertNotEqual(key_path(other), key_path(config))
        explicit = Config(provider="openai", model="another-model", base_url="https://example.com/v1/responses")
        self.assertEqual(explicit.endpoint, explicit.base_url)

    def test_user_key_wins_and_endpoint_changes_cannot_reuse_it(self):
        config = Config()
        save_api_key(config, "user-secret")
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            (workspace / ".deepseek_api_key").write_text("legacy-secret", encoding="utf-8")
            self.assertEqual(load_api_key(config, workspace), "user-secret")
            changed = Config(base_url="https://another.example/v1")
            with patch("getpass.getpass", return_value="new-secret") as prompt:
                self.assertEqual(load_api_key(changed, workspace), "new-secret")
                prompt.assert_called_once()
        self.assertNotEqual(key_path(config), key_path(changed))
        self.assertEqual(key_path(config).read_text(encoding="utf-8").strip(), "user-secret")

    def test_invalid_preferences_fail_without_echoing_contents(self):
        self.user_dir.mkdir()
        (self.user_dir / "config.json").write_text('{"provider": "secret"}', encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            Preferences()
        self.assertNotIn("secret", str(caught.exception))

    def test_only_two_providers_and_gpt_root_url(self):
        from miniagent.config import PROVIDERS
        self.assertEqual(set(PROVIDERS), {"deepseek", "openai"})
        for provider in ("chatgpt", "custom"):
            with self.assertRaises(ValueError):
                Config(provider=provider)
        config = Config(provider="openai", base_url="https://example.com:8444/")
        self.assertEqual(config.endpoint, "https://example.com:8444/v1/chat/completions")

    def test_old_preferences_migrate_without_subscription_credentials(self):
        self.user_dir.mkdir()
        path = self.user_dir / "config.json"
        path.write_text(json.dumps({"provider": "custom", "account": "old", "profiles": {
            "custom": {"base_url": "https://example.com/v1", "model": "gateway-model"},
            "chatgpt": {"model": "old"}}}), encoding="utf-8")
        preferences = Preferences()
        self.assertEqual(preferences.config().provider, "openai")
        self.assertEqual(preferences.config().model, "gateway-model")
        preferences.save(preferences.config())
        self.assertNotIn("account", json.loads(path.read_text(encoding="utf-8")))
        path.write_text('{"provider":"chatgpt","profiles":{"chatgpt":{}}}', encoding="utf-8")
        self.assertEqual(Preferences().config().provider, "deepseek")

    def test_old_custom_key_import_matches_exact_endpoint(self):
        config = Config(provider="openai", base_url="https://example.com/v1")
        legacy = key_path(config).with_name(key_path(config).name.replace("openai-", "custom-", 1))
        legacy.parent.mkdir(parents=True)
        legacy.write_text("legacy-key", encoding="utf-8")
        self.assertEqual(load_api_key(config, self.user_dir), "legacy-key")
        self.assertEqual(key_path(config).read_text(encoding="utf-8").strip(), "legacy-key")

    def test_insecure_or_credential_urls_rejected_without_echo(self):
        urls = ["http://example.com", "https://user:secret@example.com", "https://example.com?api_key=secret",
                "https://example.com#secret", "https://example.com?", "file:///tmp/key", "https://",
                "https://example.com\nsecret", "https://localhost:0", "https://localhost:99999"]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(ValueError) as caught:
                Config(base_url=url)
            self.assertNotIn("secret", str(caught.exception))
        for url in ("http://127.0.0.1:1234", "http://[::1]:1234", "https://example.com:1234"):
            Config(base_url=url)

    def test_invalid_numbers_rejected(self):
        for kwargs in ({"timeout": 0}, {"timeout": float("nan")}, {"timeout": float("inf")},
                       {"max_retries": -1}, {"max_retries": 6}, {"max_retries": True}, {"max_tokens": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Config(**kwargs)

    def test_workspace_key_wins_and_never_enters_config(self):
        with tempfile.TemporaryDirectory() as root:
            workspace, install = Path(root) / "work", Path(root) / "install"
            workspace.mkdir()
            install.mkdir()
            (workspace / ".deepseek_api_key").write_text("\ufefftest-work-key\n", encoding="utf-8")
            (install / ".deepseek_api_key").write_text("test-install-key", encoding="utf-8")
            with patch("miniagent.config.INSTALL_ROOT", install), patch("getpass.getpass") as prompt:
                config = Config()
                self.assertEqual(load_api_key(config, workspace), "test-work-key")
                prompt.assert_not_called()
                self.assertNotIn("test-work-key", repr(config))
                self.assertEqual(key_path(config).read_text(encoding="utf-8").strip(), "test-work-key")

    def test_provider_key_isolation_and_install_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            workspace, install = Path(root) / "work", Path(root) / "install"
            workspace.mkdir()
            install.mkdir()
            (workspace / ".deepseek_api_key").write_text("test-deepseek-key", encoding="utf-8")
            (install / ".openai_api_key").write_text("test-openai-key", encoding="utf-8")
            with patch("miniagent.config.INSTALL_ROOT", install):
                official = Config(provider="openai", base_url="https://api.openai.com/v1")
                self.assertEqual(load_api_key(official, workspace), "test-openai-key")
                with patch("getpass.getpass", return_value="test-gateway-key") as prompt:
                    gateway = Config(provider="openai")
                    self.assertEqual(load_api_key(gateway, workspace), "test-gateway-key")
                    prompt.assert_called_once()
                self.assertNotEqual(key_path(official), key_path(gateway))
                with patch("getpass.getpass", return_value="test-custom-key") as prompt:
                    config = Config(provider="openai", model="local", base_url="http://localhost:9000/v1")
                    self.assertEqual(load_api_key(config, workspace), "test-custom-key")
                    prompt.assert_called_once()

    def test_environment_key_is_ignored_and_hidden_input_not_persisted(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            with patch("miniagent.config.INSTALL_ROOT", workspace), patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-env-key"}), patch("getpass.getpass", return_value="test-prompt-key"):
                self.assertEqual(load_api_key(Config(), workspace), "test-prompt-key")
            self.assertEqual(list(workspace.iterdir()), [])

    def test_visible_getpass_fallback_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("miniagent.config.INSTALL_ROOT", Path(root)), patch("getpass.getpass", side_effect=getpass.GetPassWarning):
                with self.assertRaisesRegex(ValueError, "Hidden input"):
                    load_api_key(Config(), Path(root))

    def test_bad_key_file_fails_without_echo(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            with patch("miniagent.config.INSTALL_ROOT", workspace):
                for value in ("", "secret\nsecond-line", "secret " * 9000):
                    (workspace / ".deepseek_api_key").write_text(value, encoding="utf-8")
                    with self.assertRaises(ValueError) as caught:
                        load_api_key(Config(), workspace)
                    self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
