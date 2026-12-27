"""Isolate user state, including subprocesses spawned by lock tests."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class StorageCase(unittest.TestCase):
    def terminal_app(self, root, *options):
        """Initialize an offline CLI controller without a browser or a live TTY."""
        from miniagent.cli import Application, parse_options
        from miniagent.security import Redactor
        from miniagent.skills import SkillLibrary
        from miniagent.ui import Terminal

        args = parse_options(["-C", str(root), *options])
        ui = Terminal(Redactor(), approval="trust" if args.trust else "ask", plain=True)
        ui.tty = False
        ui._write = lambda fragments: None
        app = Application(args, ui)
        self.addCleanup(app.close)
        app.skills = SkillLibrary(args.workspace, auto=not args.no_auto_skills)
        with patch("miniagent.cli.load_saved_api_key", return_value=None):
            app.configure()
            app.initialize(True, saved_only=True)
        app.manager.idle()
        return app

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Session storage and user configuration use different roots. Keep both
        # isolated for the whole test, including reloads and spawned workers.
        config = str(Path(tmp.name) / "config")
        env = patch.dict(os.environ, MINIAGENT_HOME=tmp.name, LOCALAPPDATA=config, XDG_CONFIG_HOME=config)
        env.start()
        self.addCleanup(env.stop)
