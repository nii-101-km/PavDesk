"""PavDesk adapters for independently managed model servers."""
from ._chat import ChatProvider
from .ninfer import NInferAdapter

__all__ = ["ChatProvider", "NInferAdapter"]
