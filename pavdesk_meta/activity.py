"""Read-only views for the system chat. The activity log never enters the chat automatically."""
from bisect import bisect_left
from copy import deepcopy
import json
import sqlite3

PAGE = 15


class Activity:
    def __init__(self, store, scopes, list_chats):
        self.store = store
        self.scopes = scopes
        self.list_chats = list_chats
        self.unavailable = False

    def record(self, kind, scope="meta", **details):
        # A diagnostic write must never invalidate a committed tool action.
        try:
            self.store.record_activity(kind, scope, details)
        except (sqlite3.Error, OSError):
            self.unavailable = True

    def completed(self, call, result, usage):
        name = call["action"]
        if name in ("finish", "activity_read"):
            return
        scope = call.get("scope", "meta")
        fields = {k: result[k] for k in ("id", "title", "version", "published", "error", "valid") if k in result}
        if name == "memory_update":
            fields["changed"] = sorted(set(call) - {"action", "scope", "expected", "id"})
        if name == "context_commit" and "published" not in result and "error" not in result:
            fields["error"] = "Draft expired or exceeds the core limit."
        if "entries" in result:
            fields["matches"] = len(result["entries"])
        self.record(name, scope, **fields, **{k: usage.get(k) for k in
                    ("prompt_tokens", "completion_tokens", "reasoning_tokens", "seconds")})

    def log(self, before=None):
        if before is not None and (type(before) is not int or not 1 <= before < 2**63):
            raise ValueError("Invalid cursor")
        names = {"global": "Global memory", "meta": "MetaPavlusha"}
        names.update({"chat:" + c["id"]: c["title"] for c in self.list_chats() if c["id"] != "meta"})
        rows = self.store.activity(before, PAGE + 1)
        items = []
        for row in rows[:PAGE]:
            details = json.loads(row["details"])
            if row["batch"] is not None:
                details.update(after=row["after_turn"], through=row["through_turn"], partial=row["partial"],
                               version=row["core_version"], summary=row["summary"])
                details.update(json.loads(row["metrics"] or "{}"))
            items.append(dict(id=row["id"], kind=row["kind"], scope=row["scope"],
                              title=names.get(row["scope"], "Unavailable"), time=row["created_at"] // 1000000,
                              details=details))
        return dict(items=items, before=items[-1]["id"] if len(rows) > PAGE else None)

    def memory(self, scope, parent=None, offset=0, query=""):
        if (not isinstance(scope, str) or scope not in self.scopes or type(offset) is not int
                or not 0 <= offset < 2**31 or not isinstance(query, str) or len(query) > 256
                or (parent is not None and not isinstance(parent, str))):
            raise ValueError("Invalid memory request")
        target = self.scopes[scope]
        with self.store.transaction():
            try:
                entry = target.read(parent) if parent else None
            except KeyError:
                raise RuntimeError("This entry is no longer available. Refresh memory.") from None
            rows = target.browse(parent_id=parent, query=query.strip() or None,
                                 area="all", limit=PAGE + 1, offset=offset)
            return dict(core=target.core(), entry=entry, items=rows[:PAGE], more=len(rows) > PAGE,
                        size=PAGE)

    @staticmethod
    def archive(chat, before=None):
        end = bisect_left(chat.turns, chat.epoch, key=lambda turn: turn["epoch"])
        if before is not None:
            if type(before) is not int or not 0 < before <= end:
                raise ValueError("Invalid archive page")
            end = before
        start = max(0, end - PAGE)
        return dict(items=deepcopy(chat.turns[start:end][::-1]), before=start or None)
