"""Sequential child agents with private working copies and explicit collection."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from pavlusha_core import Agent, AllowTools, TaskLoop
from pavlusha_core.model_backend import ProviderUnsupported, WorkerStreamInterrupted
from pavlusha_core.tools import Outcome, TEXT, declare, finish_tool
from pavlusha_core.types import AgentError
from .assembly import Contribution
from .sandbox import Workspace
from .workspace import _workspace, filesystem, shell


def transfer(workspace, child, operation, paths):
    # Both trees are untrusted. Do all traversal and copying inside Bubblewrap.
    seed = operation == "seed"
    mounts = ["--bind" if seed else "--ro-bind", str(child), "/child",
              "--ro-bind", str(Path(__file__).with_name("_transfer.py")), "/opt/transfer.py"]
    argv = workspace._command(not seed, ["/usr/bin/python3", "-IS", "/opt/transfer.py", operation], mounts=mounts)
    result = workspace._run(argv, json.dumps(paths).encode(), 60, 128000)
    if result["exit_code"] or result["timed_out"] or result["output_withheld"]:
        raise ValueError("Transfer interrupted. Inspect files before retrying.")
    return json.loads(result["stdout"])


class Orchestration:
    name = "orchestration"

    def __init__(self, context):
        self.workspace = _workspace(context)
        self.model = context.get("backend")
        self.allowed = frozenset(context.get("allow", ()))
        self.children = {}

    def close(self):
        for directory in self.children.values():
            directory.cleanup()
        self.children.clear()

    def on_event(self, event):
        if event.kind != "session_started":
            return
        paths = {"type": "array", "items": TEXT, "maxItems": 128, "uniqueItems": True}
        return Contribution(tools=(
            declare("delegate_agent", "Run one child with a separate history and working copy.",
                    {"task": TEXT, "inputs": paths}, ("task", "inputs"), self.delegate, programmatic=True),
            declare("collect_agent", "Apply selected child changes, including deletions, after conflict checks.",
                    {"child_id": TEXT, "paths": dict(paths, minItems=1)}, ("child_id", "paths"), self.collect, programmatic=True),
        ), system_instructions=(
            "Child agents only see their task and selected input paths relative to /work. Use [] for no inputs "
            "or ['.'] for the whole workspace. They can use permitted Files and Shell tools only. "
            "Review the summary, then collect_agent with the returned child_id and selected relative paths. "
            "Child IDs expire on restart."))

    def _run(self, root, task, ctx):
        context = {"workspace": Workspace(root / "work")}
        tools = [finish_tool()]
        for factory in (filesystem, shell):
            module = factory(settings={}, context=context)
            tools.extend(tool for tool in module.contribution.tools if tool.name in self.allowed)
        agent = Agent(self.model, loop=TaskLoop(), tools=tools, policy=AllowTools(*(t.name for t in tools)),
                      system="Work only on the delegated task in /work. Finish with a summary and changed paths.")
        snapshot = None
        kv = "history_only"
        try:
            if getattr(self.model, "ninfer_snapshots", False) is True:
                try:
                    snapshot = self.model.save_context()
                except ProviderUnsupported:
                    kv = "unsupported_history_only"
                except AgentError:
                    kv = "save_failed_history_only"
            try:
                summary = agent.chat(task, should_cancel=ctx.should_cancel)
                result = {"status": "finished", "summary": summary}
            except WorkerStreamInterrupted:
                result = {"status": "interrupted"}
            except Exception as exc:
                result = {"status": "failed", "error": type(exc).__name__}
        finally:
            agent.close()
            if snapshot is not None:
                try:
                    self.model.restore_context(snapshot)
                    kv = "restored"
                except AgentError:
                    kv = "restore_failed_history_only"
        return dict(result, kv_status=kv)

    def delegate(self, args, ctx):
        if self.model is None or len(self.children) >= 16:
            return Outcome({"error": "Backend unavailable or child limit reached"})
        child_id = uuid4().hex
        try:
            directory = TemporaryDirectory(prefix="pavdesk-child-")
            root = Path(directory.name)
            try:
                if root.is_relative_to(self.workspace.root):
                    return Outcome({"error": "Child storage must be outside the workspace"})
                seeded = transfer(self.workspace, root, "seed", args["inputs"])
                if "error" in seeded:
                    return Outcome(seeded)
                result = self._run(root, args["task"], ctx)
                if result["status"] == "finished":
                    self.children[child_id] = directory
                    result["child_id"] = child_id
                return Outcome(result)
            finally:
                if child_id not in self.children:
                    directory.cleanup()
        except (OSError, ValueError):
            return Outcome({"error": "Child workspace unavailable"})

    def collect(self, args, ctx):
        directory = self.children.get(args["child_id"])
        if directory is None:
            return Outcome({"error": "Unknown child ID"})
        try:
            result = transfer(self.workspace, Path(directory.name), "collect", args["paths"])
            return Outcome(dict(result, child_id=args["child_id"]))
        except (OSError, ValueError):
            return Outcome({"error": "Collection failed. Inspect files before retrying."})


def create_extension(*, settings, context):
    if settings:
        raise ValueError("Orchestration takes no settings")
    return Orchestration(context)
