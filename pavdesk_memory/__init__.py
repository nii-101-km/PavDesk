"""Persistent knowledge, independent of model sessions and inference caches."""
from .store import MemoryStore, Conflict

__all__ = ["MemoryStore", "Conflict"]
