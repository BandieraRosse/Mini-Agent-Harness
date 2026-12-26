"""Compatibility alias for optional miniagent.rag.embedding."""

import sys
from .rag import embedding as _impl

sys.modules[__name__] = _impl
