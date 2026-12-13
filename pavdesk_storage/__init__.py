"""Optional PavDesk conversation storage using Pavlusha's v1 journal."""
from os import PathLike
from pathlib import Path

from pavlusha_core.storage import SessionStorage

from .session import Session


class JsonStorage:
    def __init__(self, directory):
        self._session = Session(Path(directory) / "pavdesk-v1", "pavdesk-conversation")

    def load(self):
        state = self._session.state
        return dict(session_id=state["session_id"], turn_id=state["turn_id"],
                    context_epoch=state["context_epoch"], pending=state["pending"],
                    context_start=state["turn_id"] - len(state["history"]),
                    history=state.get("archived_history", []) + state["history"])

    def save(self, state, boundary, turn):
        session = self._session
        if boundary == "turn_completed":
            session.journal("turn_completed", **turn, status="completed", stop=False)
        elif boundary == "context_reset":
            session.journal("history_archived", context_epoch=session.state["context_epoch"],
                            history=session.state["history"])
            session.state["reset_reason"] = "explicit"
        elif boundary != "before_action":
            raise ValueError(f"Unknown session boundary: {boundary}")
        # Keep v1 task metadata private to this adapter. On restart Session
        # discards journal turns beyond the last atomically published turn_id.
        # Keep the v1 history field safe to replay even for older readers.
        snapshot = state.copy()
        history = snapshot.pop("history")
        active = snapshot["turn_id"] - snapshot.pop("context_start")
        split = len(history) - active
        session.state.update(snapshot, archived_history=history[:split], history=history[split:])
        session.save()


def resolve_storage(storage: SessionStorage | str | PathLike | None) -> SessionStorage | None:
    """Accept a directory at PavDesk entry points or pass through a custom store."""
    return JsonStorage(storage) if isinstance(storage, (str, PathLike)) else storage
