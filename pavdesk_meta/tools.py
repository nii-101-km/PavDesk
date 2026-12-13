"""Private maintenance capabilities. These are never registered in the profile catalog."""
from uuid import uuid4

from pavdesk_memory import Conflict
from pavdesk_modules.memory import OFFSET, read_tools
from pavlusha_core.tools import Outcome, TEXT, declare


SCOPE = {"type": "string", "pattern": "^(global|meta|chat:[0-9a-f]{32})$"}
VERSION = dict(OFFSET, minimum=1)
TITLE = dict(TEXT, maxLength=256)
BODY = {"type": "string", "maxLength": 32000}
REFS = {"type": "array", "items": dict(TEXT, maxLength=256), "maxItems": 64, "uniqueItems": True}
EDIT = dict(id=TEXT, expected=VERSION)
SPECS = {
    "memory_create": ("Create a note or section. Links are IDs in this scope.",
                      dict(title=TITLE, content=BODY, parent_id=TEXT, links=REFS, sources=REFS), ("title",)),
    "memory_update": ("Replace supplied fields only. Read the full note before replacing content.",
                      dict(EDIT, title=TITLE, content=BODY, sources=REFS), tuple(EDIT)),
    "memory_move": ("Move an entry. Use null for root.",
                    dict(EDIT, parent_id={"type": ["string", "null"]}), (*EDIT, "parent_id")),
    "memory_link": ("Replace links with existing entry IDs in this scope.",
                    dict(EDIT, links=REFS), (*EDIT, "links")),
    "memory_archive": ("Archive a subtree.", EDIT, tuple(EDIT)),
    "memory_restore": ("Clear this entry's archive flag. Archived parents still hide descendants.", EDIT, tuple(EDIT)),
    "memory_delete": ("Soft-delete one leaf. Retain its revisions.", EDIT, tuple(EDIT)),
    "memory_versions": ("List up to 50 revisions, newest first.", dict(id=TEXT, offset=OFFSET), ("id",)),
    "memory_revert": ("Restore a previous live revision as a new version.",
                      dict(EDIT, version=VERSION), (*EDIT, "version")),
    "context_read": ("Read the latest published core or a specific version.", dict(version=OFFSET), ()),
    "context_prepare": ("Stage a core replacement until shutdown or superseded. Use expected=0 for an empty core.",
                        dict(content=BODY, expected=OFFSET), ("content", "expected")),
    "context_validate": ("Check the draft size and base revision.", dict(draft=TEXT), ("draft",)),
    "context_commit": ("Validate and publish a draft for future context epochs.", dict(draft=TEXT), ("draft",)),
}


class MaintenanceTools:
    def __init__(self, store, *, core_limit=2048, count_tokens=None):
        if type(core_limit) is not int or core_limit < 1:
            raise ValueError("Invalid core limit")
        self.scopes = {"global": store.scope("global"), "meta": store.scope("meta")}
        self.drafts = {}
        self.limit = core_limit
        self.count = count_tokens or (lambda text: len(text.encode("utf-8")))
        self.unit = "tokens" if count_tokens else "UTF-8 bytes"
        self.tools = read_tools(self.scopes, SCOPE, revisions=True) + tuple(
            declare(name, description, dict(scope=SCOPE, **fields), ("scope", *required),
                    lambda args, ctx, kind=name: self.invoke(kind, args))
            for name, (description, fields, required) in SPECS.items())

    def invoke(self, kind, args):
        args = dict(args)
        label = args.pop("scope")
        scope = self.scopes.get(label)
        if scope is None:
            return Outcome({"error": "No conversation selected"})
        try:
            if kind.startswith("context_"):
                return Outcome(self._core(scope, kind, args))
            if kind == "memory_create":
                item = scope.create(**args)
            else:
                entry = args.pop("id")
                if kind == "memory_versions":
                    start = int(args.get("offset", 0))
                    return Outcome({"versions": scope.versions(entry)[start:start+50]})
                expected = args.pop("expected")
                if kind == "memory_delete":
                    item = scope.delete(entry, expected)
                elif kind == "memory_revert":
                    item = scope.revert(entry, expected, args["version"])
                else:
                    if kind in ("memory_archive", "memory_restore"):
                        args["archived"] = kind == "memory_archive"
                    item = scope.update(entry, expected, **args)
            return Outcome({k: item[k] for k in ("id", "title", "version", "archived", "deleted")})
        except Conflict:
            return Outcome({"error": "Revision changed. Reread before editing."})
        except KeyError:
            return Outcome({"error": "Unknown entry, parent or version in this scope"})
        except ValueError as exc:
            return Outcome({"error": str(exc)})

    def _core(self, scope, kind, args):
        if kind == "context_read":
            return scope.core(args.get("version"))
        if kind == "context_prepare":
            self.drafts[scope.name] = (uuid4().hex, args["expected"], args["content"])
        draft = self.drafts.get(scope.name)
        if not draft or (kind != "context_prepare" and args["draft"] != draft[0]):
            return {"error": "Unknown or superseded draft"}
        identity, expected, content = draft
        size = self.count(content)
        if type(size) is not int or size < 0:
            raise ValueError("Invalid token count")
        current = scope.core()["version"]
        valid = size <= self.limit and expected == current
        if kind == "context_commit" and valid:
            version = scope.publish(content, expected)["version"]
            del self.drafts[scope.name]
            return {"published": version}
        return dict(draft=identity, valid=valid, current=current, size=size, limit=self.limit, unit=self.unit)
