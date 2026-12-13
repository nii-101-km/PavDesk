"""Optional synchronous persistence boundary for a single conversation."""
from typing import Literal, Protocol

Boundary = Literal["before_action", "turn_completed", "context_reset"]


class SessionStorage(Protocol):
    def load(self) -> dict | None:
        """Return a snapshot or None for a new conversation."""
        ...

    def save(self, state: dict, boundary: Boundary, turn: dict | None) -> None:
        """Persist a detached snapshot before returning. Raise on failure."""
        ...
