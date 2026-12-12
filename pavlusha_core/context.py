"""Prompt policies consume detached history and never own the conversation."""
from typing import Callable, Protocol

ReadHistory = Callable[[int], list[dict]]


class Context(Protocol):
    def build(self, instructions: tuple[str, ...], user: str | None,
              read: ReadHistory, request_start: int) -> list[dict]: ...


class ChatContext:
    """Project visible messages from the entire active epoch."""
    def _after(self, request_start):
        return 0

    def build(self, instructions, user, read, request_start):
        system = "\n\n".join(filter(None, instructions))
        messages = [{"role": "system", "content": system}] if system else []
        for record in read(self._after(request_start)):
            messages.extend(self._render(record))
        if user is not None:
            messages.append({"role": "user", "content": user})
        return messages

    def _render(self, record):
        return [{"role": m["role"], "content": m["content"]} for m in record["messages"]]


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
    """Only include tool rounds from the current chat() invocation."""
    def _after(self, request_start):
        return request_start
