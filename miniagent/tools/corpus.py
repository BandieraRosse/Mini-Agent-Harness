"""Compatibility alias for optional miniagent.rag.tools."""

import sys
from ..rag import tools as _impl

sys.modules[__name__] = _impl
