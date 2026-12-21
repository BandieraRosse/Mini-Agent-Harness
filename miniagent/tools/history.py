from ..compaction import preview
from ..history_preview import description


class HistorySearch:
    history_search_enabled = False

    def _history_matches(self, before, query, tool_name):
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
        for row in self._history_matches(before, query.strip(), tool_name):
            if len(rows) == limit:
                return {"ok": True, "items": rows, "next_before": rows[-1]["id"]}
            rows.append(row)
        return {"ok": True, "items": rows}
