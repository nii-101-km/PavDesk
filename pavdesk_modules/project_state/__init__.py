"""One project per conversation, reconstructed from committed tool results."""
import json

from pavlusha_core.tools import Control, Outcome
from pavlusha_core.types import AgentError
from ..assembly import Contribution
from . import model
from .schema import declarations


class ProjectState:
    name = "project_state"

    def __init__(self, review_every=10, combined_review=True):
        if type(review_every) is not int or review_every < 0 or type(combined_review) is not bool:
            raise ValueError("Invalid project review settings")
        self.every = review_every
        self.combined = combined_review
        self.tools = declarations(self.invoke, combined_review=combined_review)
        self.project = model.empty_project_state()
        self.operations = 0
        self.handoff = ""

    def _apply(self, action, result):
        name = action.get("action")
        if name in ("project_init", "project_update", "project_review_complete"):
            if not isinstance(result, dict):
                raise AgentError("Invalid project result")
            if result.get("status") == "accepted":
                project = result.get("project_state")
                model.validate_persisted_project_state(project)
                if project["last_review_operation"] > self.operations:
                    raise AgentError("Invalid project review cursor")
                if name == "project_review_complete":
                    handoff = model.validate_handoff(action.get("handoff"))
                    if not handoff:
                        raise AgentError("Missing review handoff")
                    self.handoff = handoff
                self.project = project
        elif name not in (None, "finish", "ask_user"):
            self.operations += 1

    def restore(self, history):
        self.project = model.empty_project_state()
        self.operations = 0
        self.handoff = ""
        for record in history:
            if record.get("action"):
                self._apply(record["action"], (record.get("result") or {}).get("value"))

    def review_due(self):
        return model.review_due(self.project, operation_count=self.operations, every=self.every)

    def on_event(self, event):
        if event.kind == "turn_completed":
            turn = event.data["turn"]
            if turn.action:
                self._apply(turn.action, turn.result["value"])
            return None
        if event.kind not in ("session_started", "prepare_turn", "prepare_reset"):
            return None
        if not self.project["initialized"]:
            return Contribution(tools=tuple(self.tools.values()), allowed_tools=("project_init",), exclusive=True,
                                system_instructions="Plan at least two concrete work items. Start exactly one ACTIVE and leave the rest PLANNED.")
        review = self.review_due()
        allowed = ("project_update", "finish")
        if review:
            allowed = ("project_review_complete",) if self.combined else ("project_update", "project_review_complete")
        message = "Current project state:\n" + json.dumps(self.project, ensure_ascii=False, separators=(",", ":"))
        if self.handoff:
            message += "\nLatest review handoff (may be stale): " + self.handoff
        if review:
            message += "\nReview required. Commit a short handoff with the next action before ordinary work resumes."
        return Contribution(tools=tuple(self.tools.values()), allowed_tools=allowed, exclusive=review,
                            system_instructions=(
                                "Maintain one ACTIVE item while planned work remains. Record evidence with updates. "
                                "BLOCKED requires a reason. SUPERSEDED requires a valid deviation ID. "
                                "Only finish when all work is DONE or SUPERSEDED. Add work for new objectives."),
                            message=message)

    def invoke(self, name, args):
        # Propose a new value. The module adopts it only on turn_completed,
        # after the runtime has committed both the action and its result.
        try:
            if name == "finish":
                if self.review_due() or not self.project["initialized"]:
                    raise AgentError("A plan or review is required")
                remaining = [w["id"] for w in self.project["work"] if w["status"] not in ("DONE", "SUPERSEDED")]
                if remaining:
                    return Outcome({"error": "unfinished_work", "work_ids": remaining})
                summary = args["summary"].strip()
                if not summary:
                    raise AgentError("Provide a nonempty summary")
                return Outcome({"status": "finished", "summary": summary}, (Control("stop", summary, True),))
            _, values = model.validate_project_action(dict(args, action=name))
            project = self.project
            if name == "project_init":
                project = model.initialize_project_state(project, values, operation_count=self.operations)
            elif name == "project_update":
                project = model.apply_project_changes(project, values["changes"])
            elif name == "project_review_complete":
                if not self.review_due() or not values["handoff"]:
                    raise AgentError("A pending review and nonempty handoff are required")
                if values.get("changes"):
                    project = model.apply_project_changes(project, values["changes"])
                project = model.complete_review(project, operation_count=self.operations)
            model.validate_persisted_project_state(project)
            return Outcome({"status": "accepted", "project_state": project})
        except AgentError as exc:
            return Outcome({"error": "project_state_rejected", "detail": str(exc)})


def create_extension(*, settings, context):
    if set(settings) - {"review_every", "combined_review"}:
        raise ValueError("Unknown Project State setting")
    return ProjectState(**settings)
