"""Opt-in offline prototype. The production registry and CLI remain unchanged."""
from miniagent.compaction import preview
from miniagent.history_preview import description
from miniagent.tools.registry import ToolRegistry, _schema


SEARCH = _schema(
    "search_history",
    "Find earlier calls by operation or argument before the last compact boundary. "
    "Use read_history(id) for the archived result. Read files again for current state.",
    {"query": {"type": "string", "description": "Literal text in the call description, e.g. orders.py"},
     "tool_name": {"type": "string", "description": "Exact tool name"},
     "before": {"type": "integer", "minimum": 1, "description": "Exclusive archive ID for the next page"},
     "limit": {"type": "integer", "minimum": 1, "maximum": 10}},
    [],
)


class HistoryExperiment(ToolRegistry):
    """Index the visible description of each original call, returning its result ID."""

    parallel_safe = ToolRegistry.parallel_safe | {"search_history"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._specs["search_history"] = SEARCH["function"]["parameters"]

    def permitted(self, name):
        if name == "search_history" and not super().permitted("read_history"):
            return False
        return super().permitted(name)

    @property
    def schemas(self):
        return super().schemas + ([SEARCH] if self._allowed("search_history") else [])

    def _matches(self, before, query, tool_name):
        if self.session is None:
            return
        end = self.session.data["context_start"]
        messages = self.session.messages
        pending = {}
        for pos in range(end, 0, -1):
            self._check_cancelled()
            message = messages[pos - 1]
            if message["role"] == "tool":
                pending[message["tool_call_id"]] = pos
                continue
            # Pair strictly within each archived call group, even when IDs recur.
            calls = message.get("tool_calls") or []
            for call in sorted(calls, key=lambda c: pending.get(c["id"], 0), reverse=True):
                result_id = pending.get(call["id"])
                if not result_id or (before is not None and result_id >= before):
                    continue
                name = call["function"]["name"]
                if name in {"search_history", "read_history", "read_tool_result"} or (tool_name and name != tool_name):
                    continue
                label = self.redact(description({"tool_calls": [call]}, name))
                if query.casefold() in label.casefold():
                    yield {"id": result_id, "tool": name, "preview": preview(label, 40)}
            pending.clear()

    def _search_history(self, query="", tool_name="", before=None, limit=5):
        rows = []
        for row in self._matches(before, query.strip(), tool_name):
            if len(rows) == limit:
                return {"ok": True, "items": rows, "next_before": rows[-1]["id"]}
            rows.append(row)
        return {"ok": True, "items": rows}
