"""Completed runtime events and conversation history, independent of prompt policy."""
from copy import deepcopy
from dataclasses import asdict, dataclass
import json
from typing import Protocol

from .types import AgentError


@dataclass(frozen=True)
class CompletedTurn:
    """Facts from one committed runtime step, independent of the loop's decisions."""
    turn_id: int
    context_epoch: int
    user: str | None
    response: dict | None
    action: dict | None
    result: dict | None
    reply: str | None


class History(Protocol):
    def record(self, turn: CompletedTurn) -> None: ...
    def snapshot(self, after: int = 0) -> list[dict]: ...
    def restore(self, history: list[dict], turn_id: int) -> None: ...


class MemoryHistory:
    """All completed turns across context resets. Keep the v1 messages field for older readers."""
    def __init__(self):
        self._history = []

    def record(self, turn):
        messages = []
        if turn.user is not None:
            messages.append({"role": "user", "content": turn.user})
        if turn.action is not None:
            messages.append({"role": "assistant", "content": turn.response["content"]})
        if turn.result is not None:
            messages.append({"role": "user", "content": "RESULT:\n" + json.dumps(
                turn.result["value"], ensure_ascii=False, allow_nan=False)})
        elif turn.reply is not None:
            messages.append({"role": "assistant", "content": turn.reply})
        self._history.append(dict(asdict(turn), messages=messages))

    def snapshot(self, after=0):
        """Return detached records strictly after the supplied turn cursor."""
        return self.window(after, None)

    def window(self, after, limit):
        if type(after) is not int or after < 0:
            raise ValueError("Invalid history cursor")
        if not self._history:
            return []
        start = max(0, after + 1 - self._history[0]["turn_id"])
        return deepcopy(self._history[start:None if limit is None else start + limit])

    def restore(self, history, turn_id):
        # Original v1 records only have turn_id and messages.
        if not isinstance(history, list) or len(history) > turn_id:
            raise AgentError("Invalid session cursor")
        for number, record in enumerate(history, turn_id - len(history) + 1):
            if (not isinstance(record, dict) or type(record.get("turn_id")) is not int
                    or record["turn_id"] != number
                    or not isinstance(record.get("messages"), list)
                    or any(not isinstance(m, dict) or m.get("role") not in ("assistant", "user")
                           or not isinstance(m.get("content"), str) for m in record["messages"])):
                raise AgentError("Invalid session history")
            response = record.get("response")
            if response is not None and (not isinstance(response, dict)
                    or not isinstance(response.get("content"), str)
                    or not isinstance(response.get("reasoning_content", ""), str)):
                raise AgentError("Invalid model response in history")
        self._history = deepcopy(history)
