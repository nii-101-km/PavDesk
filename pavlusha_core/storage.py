"""Optional synchronous persistence boundary for a single conversation."""
from os import PathLike
from typing import Literal, Protocol

Boundary = Literal["before_action", "turn_completed", "context_reset"]


class SessionStorage(Protocol):
    def load(self) -> dict | None:
        """Return a snapshot or None for a new conversation."""
        ...

    def save(self, state: dict, boundary: Boundary, turn: dict | None) -> None:
        """Persist a detached snapshot before returning. Raise on failure."""
        ...


def resolve_storage(storage: SessionStorage | str | PathLike | None) -> SessionStorage | None:
    if isinstance(storage, (str, PathLike)):
        # Compatibility for the original Agent(storage=directory) API.
        from pavdesk_storage import JsonStorage
        return JsonStorage(storage)
    return storage
