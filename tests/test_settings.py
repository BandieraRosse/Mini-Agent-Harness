import io
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent.api import APIError
from miniagent.cli import main
from miniagent.model_menu import (KNOWN, MODEL_GROUPS, NEW, SWITCH_SOURCE, choose_effort, choose_model, effort_levels,
                                  model_families, model_menu, pick_model, resolve_model_argument)
from miniagent.config import Config, Preferences, key_path, save_api_key
from miniagent.security import Redactor
from miniagent.settings import credentials, select_source
from miniagent.ui import Terminal


class SettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patched = patch("miniagent.config.user_directory", return_value=self.root / "profile")
        patched.start()
        self.addCleanup(patched.stop)

    def test_back_from_key_save_and_input_leaves_settings_unchanged(self):
        from miniagent.commands import settings
        from miniagent.input import MenuBack

        app = Mock(config=Config(), exa_key="existing")
        app.ui.choose.side_effect = ["exa", MenuBack(), None]
        app.ui.ask.side_effect = ["discarded", MenuBack()]
        settings(app, "/settings", "")
        self.assertEqual(app.exa_key, "existing")
        self.assertEqual(app.ui.ask.call_count, 2)
        self.assertEqual(app.ui.choose.call_args.kwargs["default"], "exa")
        self.assertFalse((self.root / "profile/keys/exa.key").exists())

    def test_settings_has_no_duplicate_model_actions_and_terminal_back_preserves_preferences(self):
        from miniagent.commands import settings
        from miniagent.input import MenuBack

        app = Mock(config=Config(), preferences=Preferences())
        app.ui.choose.side_effect = ["terminal", "heartbeat", MenuBack(), None]
        app.ui.ask.side_effect = MenuBack()
        settings(app, "/settings", "")
        self.assertEqual([k for k, _ in app.ui.choose.call_args.args[1]],
                         ["credentials", "api", "thinking", "exa", "terminal", "location"])
        self.assertEqual([call.kwargs.get("default") for call in app.ui.choose.call_args_list],
                         [None, None, "heartbeat", "terminal"])
        app.new_session.assert_not_called()
        self.assertFalse(app.preferences.path.exists())

    def test_source_escape_and_unchanged_url_preserve_session_and_selection(self):
        from miniagent.commands import model_picker
        from miniagent.input import MenuBack

        config = Config(provider="openai", base_url="https://custom.example/v1")
        app = Mock(config=config, preferences=Preferences(), known_models=model_menu(config))
        app.ui.choose.side_effect = [SWITCH_SOURCE, "openai", MenuBack(), SWITCH_SOURCE, "openai", None]
        app.ui.ask.side_effect = [MenuBack(), ""]
        self.assertIsNone(model_picker(app))
        self.assertEqual([call.kwargs["default"] for call in app.ui.choose.call_args_list],
                         [config.model, "openai", "openai", SWITCH_SOURCE, "openai", SWITCH_SOURCE])
        app.refresh_models.assert_called_once_with(force=False)
        app.new_session.assert_not_called()
        self.assertFalse(app.preferences.path.exists())

    def test_model_switches_source_and_reopens_new_catalog_without_old_key(self):
        from miniagent.cli import Application, parse_options
        from miniagent.skills import SkillLibrary

        ui = Terminal(Redactor(), plain=True)
        ui.tty = True
        app = Application(parse_options(["-C", str(self.root), "--no-save"]), ui)
        self.addCleanup(app.close)
        app.skills = SkillLibrary(self.root)
        app.configure()
        with patch("miniagent.cli.load_saved_api_key", return_value=None), redirect_stdout(io.StringIO()):
            app.initialize(True)
            old = app.session
            app.key = "old-key"
            with patch.object(ui, "choose", side_effect=[SWITCH_SOURCE, "openai", "gpt-6-sol", "high"]) as choose, \
                    patch.object(ui, "ask", return_value="https://custom.example/v1"), \
                    patch("miniagent.cli.credentials") as prompt:
                app.change_model("")
            prompt.assert_not_called()
        self.assertIsNot(app.session, old)
        self.assertIsNone(app.key)
        self.assertEqual(choose.call_args_list[2].args[0], "模型 · openai")
        self.assertIn("gpt-6-sol", dict(choose.call_args_list[2].args[1]))
        saved = Preferences().config()
        self.assertEqual((saved.provider, saved.base_url, saved.model, saved.reasoning_effort),
                         ("openai", "https://custom.example/v1", "gpt-6-sol", "high"))

    def test_cancel_source_and_invalid_endpoint_leave_preferences_unchanged(self):
        preferences = Preferences()
        preferences.save(Config())
        before = preferences.path.read_bytes()
        ui = Mock()
        ui.choose.return_value = None
        self.assertIsNone(select_source(ui, preferences, Config()))
        ui.ask.side_effect = ["https://user:secret@example.com", "model"]
        with self.assertRaises(ValueError):
            select_source(ui, preferences, Config(), "openai")
        self.assertEqual(preferences.path.read_bytes(), before)

    def test_plain_key_prompt_defaults_to_memory(self):
        ui = Terminal(Redactor(), plain=True)
        ui.tty = True
        with (patch.object(ui, 'ask', return_value='simulated-input'), patch('builtins.input', return_value=''),
              patch('miniagent.settings.load_api_key', return_value='simulated-input'),
              patch('miniagent.settings.save_api_key') as save, redirect_stdout(io.StringIO())):
            for edit in (False, True):
                credentials(ui, Config(), self.root, ui.redact, edit=edit)
            save.assert_not_called()

    def test_key_save_and_memory_choice_never_put_secrets_in_preferences(self):
        ui = Mock()
        redact = Redactor()
        config = Config()
        ui.choose.return_value = "memory"
        ui.ask.return_value = "private-key"
        key = credentials(ui, config, self.root, redact, edit=True)
        ui.ask.assert_called_once_with('API key (hidden)', secret=True, back=True)
        self.assertEqual(key, "private-key")
        self.assertFalse(key_path(config).exists())
        self.assertEqual(redact(key), "[REDACTED]")
        ui.choose.return_value = "save"
        ui.ask.return_value = "saved-key"
        credentials(ui, config, self.root, redact, edit=True)
        Preferences().save(config)
        self.assertEqual(key_path(config).read_text(encoding="utf-8").strip(), "saved-key")
        self.assertNotIn("saved-key", Preferences().path.read_text(encoding="utf-8"))

    def test_source_menu_has_only_two_options_and_gpt_accepts_url(self):
        ui = Mock(tty=True)
        ui.choose.return_value = "openai"
        ui.ask.return_value = "https://example.com:8444/"
        config = select_source(ui, Preferences(), Config())
        self.assertEqual([value for value, _ in ui.choose.call_args.args[1]], ["deepseek", "openai"])
        self.assertEqual(config.endpoint, "https://example.com:8444/v1/chat/completions")

    def test_gpt_saved_address_can_be_reset_to_shared_default(self):
        preferences = Preferences()
        preferences.save(Config(provider='openai', base_url='https://api.openai.com/v1'))
        ui = Mock(tty=True)
        ui.ask.return_value = ''
        self.assertEqual(select_source(ui, preferences, Config(), 'openai').base_url,
                         'https://api.openai.com/v1')
        ui.ask.return_value = 'default'
        selected = select_source(ui, preferences, Config(), 'openai')
        self.assertEqual(selected.base_url, 'https://124.221.221.10:8443/v1')
        preferences.save(selected)
        self.assertEqual(Preferences().config(provider='openai').base_url, selected.base_url)

    def test_changed_endpoint_without_saved_key_still_prompts(self):
        from miniagent.cli import Application, parse_options
        original = Config(provider="openai")
        save_api_key(original, "gateway-key")
        Preferences().save(Config(provider="openai", base_url="https://other.example/v1"))
        app = Application(parse_options(["-C", str(self.root)]), Terminal(Mock(), plain=True))
        self.addCleanup(app.close)
        app.configure()
        with patch("miniagent.cli.select_source", return_value=None) as select:
            app.initial_source()
        select.assert_called_once()
        self.assertIsNone(app.key)

    def test_openai_model_pickers_discover_gateway_models_with_saved_key(self):
        for startup in (True, False):
            with self.subTest(startup=startup):
                config = Config(provider="openai")
                Preferences().save(config)
                save_api_key(config, "gateway-key")
                original_init = Terminal.__init__

                def terminal_init(ui, *args, **kwargs):
                    original_init(ui, *args, **kwargs)
                    ui.tty = True

                arguments = [] if startup else ["--provider", "openai"]
                prompts = ["/quit"] if startup else ["/model", "/quit"]
                opus = "claude-opus-5-5-high"
                selections = [] if startup else [opus]
                output = io.StringIO()
                with patch.object(Terminal, "__init__", terminal_init), \
                        patch.object(Terminal, "read", side_effect=prompts), \
                        patch.object(Terminal, "choose", side_effect=selections) as choose, \
                        patch.object(Terminal, "ask", return_value=""), \
                        patch("miniagent.cli.ChatClient") as client, redirect_stdout(output), redirect_stderr(output):
                    catalog = client.return_value.list_models
                    catalog.return_value = ["gemini-4-neon-xhigh", "gpt-6.2-sol", "partner-model",
                                            opus, "gpt-6.2-astra", "gpt-6.2-sol",
                                            "gemini-3-flash", "gpt-5.6-sol"]
                    code = main(["--plain", "--no-save", "--no-update-check", "-C", str(self.root), *arguments])
                self.assertEqual(code, 0, output.getvalue())
                client.assert_any_call(config, "gateway-key")
                if startup:
                    catalog.assert_not_called()
                    choose.assert_not_called()
                    self.assertEqual(Preferences().config(), config)
                    continue
                catalog.assert_called_once_with()
                self.assertEqual([value for value, _ in choose.call_args_list[-1].args[1]], [
                    SWITCH_SOURCE, "partner-model", "gpt-6.2-astra", "gpt-6.2-sol", "gemini-4-neon-xhigh",
                    opus, "gpt-5.6-sol", "gemini-3-flash", config.model,
                    "__miniagent_manual_model__",
                ])
                self.assertEqual(choose.call_args_list[-1].kwargs["default"], config.model)
                self.assertEqual(Preferences().config().model, opus)
                self.assertEqual(Preferences().config().reasoning_effort, "auto")

    def test_suffix_variants_collapse_and_map_without_duplicate_effort(self):
        config = Config(provider="openai", model="claude-opus-5-5-high")
        available = [
            "gpt-6.3-astra",
            "gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-neon-low", "gemini-4-neon",
            "claude-opus-5-5-high", "claude-opus-5-5-medium", "claude-opus-5-5-low", "claude-opus-5-5",
            "claude-haiku-5-5",
            "gpt-image-2",
        ]
        menu = model_menu(config, available)
        families = model_families(config, menu)
        self.assertEqual(list(families), [
            "gpt-6.3-astra", "gemini-4-neon", "claude-opus-5-5", "claude-haiku-5-5", "gpt-image-2",
        ])

        from miniagent.model_menu import thinking
        app = Mock(config=config, known_models=menu)
        thinking(app, 'low')
        app.change_model.assert_called_once_with('claude-opus-5-5-low auto')
        with self.assertRaises(ValueError):
            thinking(app, 'max')

        # Multi-variant suffix family: menu highlights base entry, second step shows real tiers only.
        ui = Mock()
        ui.choose.side_effect = ["claude-opus-5-5", "medium"]
        picked = pick_model(ui, config, menu, lambda _: "auto")
        self.assertEqual(picked, ("claude-opus-5-5-medium", "auto"))
        self.assertEqual(ui.choose.call_args_list[0].kwargs["default"], "claude-opus-5-5")
        labels = dict(ui.choose.call_args_list[0].args[1])
        self.assertIn("当前 · high", labels["claude-opus-5-5"])
        self.assertEqual([v for v, _ in ui.choose.call_args_list[1].args[1]], ["auto", "low", "medium", "high"])
        self.assertEqual(ui.choose.call_args_list[1].kwargs["default"], "high")

        # Cancelling the effort step aborts the switch.
        ui = Mock()
        ui.choose.side_effect = ["gemini-4-neon", None]
        self.assertIsNone(pick_model(ui, config, menu, lambda _: "auto"))

        # Fixed/non-thinking models skip the effort picker.
        for fixed in ("claude-haiku-5-5", "gpt-image-2"):
            ui = Mock()
            ui.choose.return_value = fixed
            self.assertEqual(pick_model(ui, config, menu, lambda _: "high"), (fixed, "auto"))
            self.assertEqual(ui.choose.call_count, 1)

        # Parameter-controlled models still prompt for reasoning_effort.
        ui = Mock()
        ui.choose.side_effect = ["gpt-6.3-astra", "high"]
        self.assertEqual(pick_model(ui, config, menu, lambda _: "medium"), ("gpt-6.3-astra", "high"))
        self.assertEqual(ui.choose.call_args_list[1].kwargs["default"], "medium")

        # Direct `/model <base> <effort>` maps to the suffix variant without duplicating effort.
        self.assertEqual(resolve_model_argument(config, menu, "claude-opus-5-5", "low"), ("claude-opus-5-5-low", "auto"))
        self.assertEqual(resolve_model_argument(config, menu, "claude-opus-5-5-high", ""), ("claude-opus-5-5-high", "auto"))
        self.assertEqual(resolve_model_argument(config, menu, "gpt-6.3-astra", "high"), ("gpt-6.3-astra", "high"))
        self.assertEqual(resolve_model_argument(config, menu, "gpt-6.3-astra", "max"), ("gpt-6.3-astra", "max"))

    def test_effort_levels_max_and_auto_annotations(self):
        # DeepSeek: native 4 levels + auto (default high)
        ds_ui = Mock()
        ds_ui.choose.return_value = "max"
        self.assertEqual(choose_effort(ds_ui, Config(provider="deepseek"), "deepseek-flash", "auto"), "max")
        ds_options = dict(ds_ui.choose.call_args.args[1])
        self.assertEqual(list(ds_options), ["auto", "none", "low", "high", "max"])
        self.assertIn("默认 high", ds_options["auto"])
        self.assertIn("耗时/消耗高", ds_options["max"])

        # Known always-reasoning GPT-6: Responses includes max and hides none; Chat hides max too.
        resp_cfg = Config(provider="openai", model="gpt-6.3-astra")
        chat_cfg = Config(provider="openai", model="gpt-6.3-astra", api_mode="chat")
        self.assertEqual(effort_levels(resp_cfg, "gpt-6.3-astra"), ("auto", "low", "medium", "high", "xhigh", "max"))
        self.assertEqual(effort_levels(chat_cfg, "gpt-6.3-astra"), ("auto", "low", "medium", "high", "xhigh"))
        self.assertEqual(effort_levels(resp_cfg, "gpt-6.2-sol"), ("auto", "low", "medium", "high", "xhigh", "max"))
        gpt_ui = Mock()
        gpt_ui.choose.return_value = "max"
        self.assertEqual(choose_effort(gpt_ui, resp_cfg, "gpt-6.3-astra", "none"), "max")
        gpt_options = dict(gpt_ui.choose.call_args.args[1])
        self.assertIn("默认 medium", gpt_options["auto"])
        self.assertEqual(gpt_ui.choose.call_args.kwargs["default"], "auto")

        # Known optional-reasoning GPT-6 (Luna / Sol): keeps none; Responses includes max, Chat hides max.
        self.assertEqual(effort_levels(resp_cfg, "gpt-6-luna"),
                         ("auto", "none", "low", "medium", "high", "xhigh", "max"))
        self.assertEqual(effort_levels(chat_cfg, "gpt-6-luna"),
                         ("auto", "none", "low", "medium", "high", "xhigh"))

        # Unknown / custom OpenAI-compatible model falls back to the full effort set without guessing auto default.
        custom_cfg = Config(provider="openai", base_url="https://example.org/v1", model="custom-reasoning")
        self.assertEqual(effort_levels(custom_cfg, "custom-reasoning"),
                         ("auto", "none", "low", "medium", "high", "xhigh", "max"))
        custom_ui = Mock()
        custom_ui.choose.return_value = "auto"
        choose_effort(custom_ui, custom_cfg, "custom-reasoning", "auto")
        self.assertEqual(dict(custom_ui.choose.call_args.args[1])["auto"], "跟随模型默认 · auto")

        # Gateway suffix folding supports -max and annotates known Gemini auto defaults without guessing Claude.
        available = [
            "gemini-4-neon-max", "gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-neon",
            "gemini-4-carbon-high", "gemini-4-carbon",
            "claude-opus-5-5-high", "claude-opus-5-5",
        ]
        menu = model_menu(resp_cfg, available)
        self.assertEqual(resolve_model_argument(resp_cfg, menu, "gemini-4-neon", "max"), ("gemini-4-neon-max", "auto"))
        for base, expected_levels, note in (
            ("gemini-4-neon", ["auto", "high", "xhigh", "max"], "通常 high"),
            ("gemini-4-carbon", ["auto", "high"], "通常 medium"),
            ("claude-opus-5-5", ["auto", "high"], ""),
        ):
            ui = Mock()
            ui.choose.side_effect = [base, expected_levels[-1]]
            picked = pick_model(ui, resp_cfg, menu, lambda _: "auto")
            self.assertEqual(picked, (f"{base}-{expected_levels[-1]}", "auto"))
            opts = dict(ui.choose.call_args_list[1].args[1])
            self.assertEqual(list(opts), expected_levels)
            if note:
                self.assertIn(note, opts["auto"])
            else:
                self.assertEqual(opts["auto"], "跟随模型默认 · auto")

    def test_fixed_groups_and_new_ids(self):
        self.assertEqual(len(KNOWN), sum(len(names) for _, names in MODEL_GROUPS))
        config = Config(provider="openai")
        names = ["claude-sonnet-4-6", "gpt-image-2", "gpt-6.1-sol", "claude-sonnet-5-5",
                 "gpt-6.2-sol", "gemini-4-neon-xhigh", "gpt-6.3-astra", "gpt-6.2-sol",
                 "other", "claude-new", "gemini-new", "gpt-6.3-astra-new", "gpt-6.3-astra-new"]
        menu = model_menu(config, names)
        self.assertEqual(list(menu), [
            "gpt-6.3-astra-new", "gemini-new", "claude-new", "other", "gpt-6.3-astra",
            "gpt-6.2-sol", "gemini-4-neon-xhigh", "claude-sonnet-5-5", "gpt-6.1-sol",
            "gpt-image-2", "claude-sonnet-4-6"])
        self.assertEqual(list(menu.values())[:4], [NEW] * 4)
        self.assertEqual(menu[config.model], "ChatGPT · 最新代")
        absent = Config(provider="openai", model="gpt-6-astra")
        self.assertNotIn(absent.model, model_menu(absent, names))
        other = Config(provider="openai", model="claude-sonnet-5-5")
        self.assertEqual(list(menu), list(model_menu(other, reversed(names))))
        self.assertEqual(model_menu(other, ["gpt-6.3-astra"]), {"gpt-6.3-astra": "ChatGPT · 最新代"})

    def test_offline_gateway_and_custom_catalog(self):
        from miniagent.images import supported

        sonnet = "claude-sonnet-5-5-high"
        config = Config(provider="openai", model=sonnet)
        self.assertTrue(supported(config, "auto"))
        self.assertTrue(supported(Config(provider="openai", model="claude-sonnet-5-5"), "auto"))
        self.assertTrue(supported(Config(provider="openai", model="gemini-helium-high"), "auto"))
        self.assertEqual(config.endpoint, "https://124.221.221.10:8443/v1/responses")
        offline = model_menu(Config(provider="openai", model="manual"))
        self.assertIn(sonnet, offline)
        self.assertIn("claude-opus-5-5-high", offline)
        self.assertNotIn("claude-sonnet-5-5", offline)
        self.assertIn("manual", offline)
        self.assertNotIn(NEW, offline.values())
        self.assertIn("gemini-4-neon-xhigh", offline)
        self.assertIn("gemini-helium-xhigh", offline)
        custom = Config(provider="openai", base_url="https://example.org")
        self.assertNotIn(sonnet, model_menu(custom))
        for source in (custom, Config()):
            menu = model_menu(source, ["z", "a", "gpt-6.3-astra", "a"])
            self.assertEqual(list(menu), ["z", "a", "gpt-6.3-astra"])
            self.assertEqual(set(menu.values()), {""})

    def test_gemini_models_available_by_discovery_or_explicit_selection(self):
        from miniagent.images import supported

        optional = {"gemini-4-argon-high": "Gemini · 最新代", "gemini-3.8-flash-high": "Gemini · 上一代"}
        config = Config(provider="openai")
        self.assertEqual(model_menu(config, optional), optional)
        for model in optional:
            selected = Config(provider="openai", model=model)
            self.assertIn(model, model_menu(selected))
            self.assertTrue(supported(selected, "auto"))
            ui = Mock()
            ui.choose.return_value = "__miniagent_manual_model__"
            ui.ask.return_value = model
            self.assertEqual(choose_model(ui, config, model_menu(config)), model)
        for base in (config.base_url, "https://example.org"):
            offline = model_menu(Config(provider="openai", base_url=base))
            self.assertTrue(optional.keys().isdisjoint(offline))
            self.assertTrue({"gemini-4-neon-xhigh", "gemini-4-hydrogen-xhigh", "gemini-4-carbon-high",
                             "gemini-3.8-flash-tiered", "gemini-3.5-flash-lite"} <= offline.keys())

    def test_default_model_works_in_both_menus(self):
        config = Config(model="custom-model")
        ui = Terminal(Redactor(), plain=True)
        ui.tty = True
        menu = {"first": "", config.model: ""}
        with redirect_stdout(io.StringIO()), patch("builtins.input", return_value=""):
            self.assertEqual(choose_model(ui, config, menu), config.model)
        ui.editor = object()
        with patch("miniagent.terminal_app.request_input", return_value=config.model) as picker:
            choose_model(ui, config, menu)
            self.assertEqual(picker.call_args.kwargs["index"], 1)

    def test_model_headings_are_not_choices(self):
        config = Config(provider="openai", model="claude-sonnet-5-5")
        menu = model_menu(config, [config.model, "gpt-new", "gemini-4-neon-xhigh"])
        ui = Terminal(Redactor(), plain=True)
        ui.tty = True
        output = io.StringIO()
        with redirect_stdout(output), patch("builtins.input", return_value="3"):
            self.assertEqual(choose_model(ui, config, menu), config.model)
        text = output.getvalue()
        self.assertIn("1. gpt-new  NEW", text)
        self.assertIn("2. gemini-4-neon-xhigh", text)
        self.assertIn("3. claude-sonnet-5-5（当前）", text)
        self.assertIn("4. 输入其他模型名称", text)
        self.assertNotIn("ChatGPT · 最新代", text)
        self.assertIn("── 新增模型 ──", text)

    def test_openai_catalog_failure_keeps_local_and_manual_choices(self):
        output = io.StringIO()
        with patch("miniagent.cli.load_api_key", return_value="gateway-key"), \
                patch("miniagent.cli.ChatClient") as client, \
                patch.object(Terminal, "choose", side_effect=["__miniagent_manual_model__", "auto"]) as choose, \
                patch.object(Terminal, "ask", return_value="gemini-manual"), \
                patch("sys.stdin", io.StringIO("/model\n/quit\n")), redirect_stdout(output), redirect_stderr(output):
            client.return_value.list_models.side_effect = APIError("API HTTP 404: missing", 404)
            code = main(["--plain", "--no-save", "--provider", "openai", "-C", str(self.root)])
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("API HTTP 404", output.getvalue())
        self.assertIn("gpt-6.2-sol", [value for value, _ in choose.call_args_list[-2].args[1]])
        self.assertIn("claude-opus-5-5-high", [value for value, _ in choose.call_args_list[-2].args[1]])
        self.assertEqual(Preferences().config().model, "gemini-manual")

    def test_plain_menu_accepts_number_and_blank_cancels(self):
        ui = Terminal(Redactor(), plain=True)
        ui.tty = True
        with redirect_stdout(io.StringIO()), patch("builtins.input", side_effect=["2", ""]):
            self.assertEqual(ui.choose("choose", [("a", "A"), ("b", "B")]), "b")
            self.assertIsNone(ui.choose("choose", [("a", "A")]))

    def test_temporary_replacement_does_not_overwrite_saved_key(self):
        from miniagent.config import save_api_key, load_api_key
        config = Config(provider="openai", base_url="https://example.com/v1")
        save_api_key(config, "stored-key")
        ui = Mock()
        ui.choose.return_value = "memory"
        ui.ask.return_value = "temporary-key"
        self.assertEqual(credentials(ui, config, self.root, Redactor(), edit=True), "temporary-key")
        self.assertEqual(load_api_key(config, self.root), "stored-key")

    def test_interactive_start_without_key_switch_and_restart(self):
        original_init = Terminal.__init__
        def terminal_init(ui, *args, **kwargs):
            original_init(ui, *args, **kwargs)
            ui.tty = True
        prompts = ["/settings", "/provider openai", "/model", "/model persisted-model", "/status", "/quit"]
        output = io.StringIO()
        with patch.object(Terminal, "__init__", terminal_init), \
                patch.object(Terminal, "read", side_effect=prompts), \
                patch.object(Terminal, "choose", side_effect=[None, None, "gpt-6-sol", "auto"]) as choose, \
                patch.object(Terminal, "ask", return_value=""), \
                patch("miniagent.cli.load_api_key") as loader, \
                patch("miniagent.cli.credentials") as connect, \
                patch("miniagent.cli.DisconnectedClient.list_models") as catalog, \
                redirect_stdout(output), redirect_stderr(output):
            code = main(["--plain", "--no-save", "--no-update-check", "-C", str(self.root)])
        self.assertEqual(code, 0, output.getvalue())
        loader.assert_not_called()
        connect.assert_not_called()
        catalog.assert_not_called()
        self.assertIn('gpt-6-sol', [value for value, _ in choose.call_args_list[-2].args[1]])
        self.assertTrue({'gpt-6.2-astra', 'gpt-6.2-sol'} <=
                        {value for value, _ in choose.call_args_list[-2].args[1]})
        self.assertIn("openai/persisted-model", output.getvalue())
        self.assertNotIn("未知命令", output.getvalue())
        self.assertEqual(Preferences().config().provider, "openai")
        self.assertEqual(Preferences().config().model, "persisted-model")

    def test_switch_source_resets_conversation_and_credentials(self):
        calls = []
        class Client:
            def __init__(self, config, key):
                self.config, self.key = config, key
            def complete(self, messages, tools=None, **kwargs):
                calls.append((self.config.provider, self.key, messages))
                return {"choices": [{"message": {"role": "assistant", "content": "done",
                                                 "phase": "final_answer"}, "finish_reason": "stop"}]}
        output = io.StringIO()
        with patch("miniagent.cli.ChatClient", Client), \
                patch("miniagent.cli.load_api_key", return_value="old-key"), \
                patch("miniagent.cli.credentials", return_value="new-key"), \
                patch.object(Terminal, "ask", return_value=""), \
                patch("sys.stdin", io.StringIO("first question\n/provider openai\nsecond question\n/quit\n")), \
                redirect_stdout(output), redirect_stderr(output):
            code = main(["--plain", "--no-save", "-C", str(self.root)])
        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual([call[:2] for call in calls], [("deepseek", "old-key"), ("openai", "new-key")])
        self.assertNotIn("first question", str(calls[1][2]))

    def test_user_directory_is_protected_even_inside_workspace(self):
        from miniagent.tools import ToolRegistry
        from miniagent.tool_errors import ToolError
        config = Config()
        from miniagent.config import save_api_key
        save_api_key(config, "private-key")
        registry = ToolRegistry(self.root, Mock(), Mock(), Redactor())
        with self.assertRaises(ToolError):
            registry._path(str(key_path(config)))

    def test_failed_credentials_keep_current_client_usable(self):
        # Editing credentials must not discard a working connection on cancellation/failure.
        output = io.StringIO()
        with patch("miniagent.cli.load_api_key", return_value="old-key"), \
                patch("miniagent.cli.credentials", side_effect=ValueError("login failed")), \
                patch.object(Terminal, "choose", return_value="credentials"), \
                patch("sys.stdin", io.StringIO("/settings\n/status\n/quit\n")), \
                redirect_stdout(output), redirect_stderr(output):
            code = main(["--plain", "--no-save", "-C", str(self.root)])
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("login failed", output.getvalue())
        self.assertIn("deepseek/deepseek-flash", output.getvalue())
        self.assertFalse(Preferences().path.exists())


if __name__ == "__main__":
    unittest.main()
