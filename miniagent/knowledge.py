"""Compatibility alias for optional miniagent.rag.knowledge."""

import sys
from .rag import knowledge as _impl

sys.modules[__name__] = _impl
