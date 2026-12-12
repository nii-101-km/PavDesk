"""A loop chooses the next operation. Only the runtime executes it."""
from dataclasses import dataclass
import json
from typing import Protocol


@dataclass(frozen=True)
class Message:
    text: str


@dataclass(frozen=True)
class Generated:
    text: str


@dataclass(frozen=True)
class Result:
    value: dict
    finished: bool
    summary: str
    paused: bool = False


@dataclass(frozen=True)
class Generate:
    structured: bool = False
    instruction: str = ""


@dataclass(frozen=True)
class Invoke:
    action: dict


@dataclass(frozen=True)
class Reply:
    text: str


class Loop(Protocol):
    def step(self, event: Message | Generated | Result) -> Generate | Invoke | Reply: ...


class ChatLoop:
    def step(self, event):
        if isinstance(event, Message):
            return Generate()
        if isinstance(event, Generated):
            return Reply(event.text)
        raise ValueError("Unexpected chat event")


class TaskLoop:
    def step(self, event):
        if isinstance(event, Generated):
            return Invoke(json.loads(event.text))
        if isinstance(event, Result) and (event.finished or event.paused):
            return Reply(event.summary)
        return Generate(structured=True, instruction=(
            "Return one JSON action from the current schema."
        ))
