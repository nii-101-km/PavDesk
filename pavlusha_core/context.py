"""Loop-independent context contract and working history policies."""
from copy import deepcopy
from dataclasses import asdict, dataclass
import json
from typing import Protocol

from .types import AgentError


@dataclass(frozen=True)
class CompletedTurn:
    """Facts from one successful runtime step, independent of the loop's decisions."""
    turn_id: int
    context_epoch: int
    user: str | None
    response: dict | None
    action: dict | None
    result: dict | None
    reply: str | None


class Context(Protocol):
    def build(self, instructions: tuple[str, ...], user: str | None) -> list[dict]: ...
    def record(self, turn: CompletedTurn) -> None: ...
    def snapshot(self) -> list[dict]: ...
    def restore(self, history: list[dict], turn_id: int) -> None: ...
    def reset(self) -> None: ...
    def end_request(self) -> None: ...


class ChatContext:
    """Own completed turns. Only project visible messages into model requests."""
    def __init__(self):
        self._history = []

    def build(self, instructions, user):
        system = "\n\n".join(filter(None, instructions))
        messages = [{"role": "system", "content": system}] if system else []
        for record in self._history:
            messages.extend(self._render(record))
        if user is not None:
            messages.append({"role": "user", "content": user})
        return messages

    def _render(self, record):
        return [{"role": m["role"], "content": m["content"]} for m in record["messages"]]

    def record(self, turn):
        messages = []
        if turn.user is not None:
            messages.append({"role": "user", "content": turn.user})
        if turn.action is not None:
            messages.append({"role": "assistant", "content": turn.response["content"]})
            messages.append({"role": "user", "content": "RESULT:\n" + json.dumps(
                turn.result["value"], ensure_ascii=False, allow_nan=False)})
        elif turn.reply is not None:
            messages.append({"role": "assistant", "content": turn.reply})
        self._history.append(dict(asdict(turn), messages=messages))

    def snapshot(self):
        return deepcopy(self._history)

    def restore(self, history, turn_id):
        # Original v1 records only have turn_id and messages.
        if not isinstance(history, list) or len(history) > turn_id:
            raise AgentError("Invalid session cursor")
        for number, record in enumerate(history, turn_id - len(history) + 1):
            if (not isinstance(record, dict) or record.get("turn_id") != number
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

    def reset(self):
        self._history.clear()

    def end_request(self):
        pass


class FullContext(ChatContext):
    """For adapters supporting native assistant reasoning_content, including NInfer."""
    def _render(self, record):
        messages = super()._render(record)
        response = record.get("response") or {}
        reasoning = response.get("reasoning_content")
        if reasoning:
            for message in messages:
                # A custom loop may have replaced the model output with a local reply.
                if message["role"] == "assistant" and message["content"] == response["content"]:
                    message["reasoning_content"] = reasoning
        return messages


class RequestContext(ChatContext):
    """Keep intermediate tool results only for the duration of one chat() call."""
    def snapshot(self):
        return []

    def restore(self, history, turn_id):
        if history != []:
            raise AgentError("Use a new session for stateless requests")

    def end_request(self):
        self.reset()
