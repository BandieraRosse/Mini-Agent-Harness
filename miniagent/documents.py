"""Compatibility alias for optional miniagent.rag.documents."""

import sys
from .rag import documents as _impl

sys.modules[__name__] = _impl
