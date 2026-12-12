"""Optional PavDesk conversation storage using Pavlusha's v1 journal."""
from pathlib import Path

from pavlusha_agent.session import Session


class JsonStorage:
    def __init__(self, directory):
        self._session = Session(Path(directory) / "pavdesk-v1", "pavdesk-conversation")

    def load(self):
        return {key: self._session.state[key] for key in
                ("session_id", "turn_id", "context_epoch", "history", "pending")}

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
        session.state.update(state)
        session.save()
