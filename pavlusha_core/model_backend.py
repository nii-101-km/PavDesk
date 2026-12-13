"""Backend-independent model contract and errors used by the controller."""
from __future__ import annotations
from typing import Any, Callable, Protocol
from .types import AgentError, ProviderTurn


class ProviderContextOverflow(AgentError):
    """Confirmed context-capacity rejection; the controller may cold-recover."""


class ProviderUnsupported(AgentError):
    """The selected backend cannot safely perform this operation."""


class WorkerStreamInterrupted(AgentError):
    """Observer cancelled a response; its partial turn must never be executed."""
    def __init__(self, turn: ProviderTurn | None):
        super().__init__("Worker stream interrupted by observer")
        self.turn = turn


class ContextSnapshots:
    """Narrow shared capability for saving and restoring a Worker's KV state.

    Dialog history belongs to the controller and is not part of a snapshot.
    The loader deep-copies module contexts, but a capability must keep referring
    to the live backend rather than copying it.
    """
    __slots__ = ('__save', '__restore', '__reference')

    def __init__(self, backend):
        self.__save = backend.save_context
        self.__restore = backend.restore_context
        self.__reference = backend.context_snapshot_reference

    def __deepcopy__(self, memo):
        return self

    def save(self):
        return self.__save()

    def restore(self, snapshot):
        self.__restore(snapshot)

    def reference(self, snapshot):
        return self.__reference(snapshot)


class ModelBackend(Protocol):
    """Minimal interface required by Agent. Model discovery and KV management are optional."""

    def worker_completion(self, messages: list[dict[str, Any]], *,
                          on_delta: Callable | None = None, **options: Any) -> ProviderTurn: ...
