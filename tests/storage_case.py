"""Isolate user state, including subprocesses spawned by lock tests."""
import os
import tempfile
import unittest
from unittest.mock import patch


class StorageCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, MINIAGENT_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
