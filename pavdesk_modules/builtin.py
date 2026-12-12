"""Small examples for text chat and structured task loops."""
from dataclasses import dataclass

from pavlusha_core.tools import Outcome, declare, finish_tool
from .assembly import Contribution


@dataclass
class StaticModule:
    name: str
    contribution: Contribution

    def on_event(self, event):
        if event.kind == "session_started":
            return self.contribution


def guidance(*, settings, context):
    if set(settings) != {"instructions"} or not isinstance(settings["instructions"], str):
        raise ValueError("Guidance requires an instructions string")
    return StaticModule("guidance", Contribution(system_instructions=settings["instructions"]))


def finish(*, settings, context):
    if settings:
        raise ValueError("Finish takes no settings")
    return StaticModule("finish", Contribution(tools=(finish_tool(),)))


def count(*, settings, context):
    if settings:
        raise ValueError("Count takes no settings")

    def invoke(args, ctx):
        return Outcome({"count": len(args["text"])})

    tool = declare("count", "Count characters", {"text": {"type": "string"}}, ("text",), invoke, programmatic=True)
    return StaticModule("count", Contribution(
        system_instructions="Use count to check character counts.", tools=(tool,)))
