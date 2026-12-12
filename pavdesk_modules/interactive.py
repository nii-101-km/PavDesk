"""Pause a task at a committed question. The next chat message supplies the answer."""
from pavlusha_core.tools import Control, Outcome, TEXT, declare
from .assembly import Contribution
from .builtin import StaticModule


def ask(args, ctx):
    question = args["question"].strip()
    if not question:
        return Outcome({"error": "Provide a nonempty question."})
    return Outcome({"question": question}, (Control("pause", question),))


def create_extension(*, settings, context):
    if settings:
        raise ValueError("Interactive takes no settings")
    tool = declare("ask_user", "Pause for a user decision. Ask one clear question.",
                   {"question": TEXT}, ("question",), ask)
    return StaticModule("interactive", Contribution(tools=(tool,), system_instructions=(
        "Use ask_user when you need a decision. The next user message after your question is the answer.")))
