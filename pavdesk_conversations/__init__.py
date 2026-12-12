"""Independent text conversations for local PavDesk clients."""
from .conversation import Conversation, POLICIES
from .manager import Conversations

__all__ = ["Conversation", "Conversations", "POLICIES"]
