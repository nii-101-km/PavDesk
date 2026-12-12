"""Offline demo or text conversation with an explicitly selected model server."""
import argparse
import os

from .types import ProviderTurn
from .tools import Outcome, finish_tool, declare

from . import Agent, AllowTools, ChatContext, FullContext, TaskLoop


def demo():
    class Script:
        def __init__(self, *answers):
            self.answers = iter(answers)

        def worker_completion(self, messages, **options):
            return ProviderTurn(next(self.answers), "", "stop")

    model = Script(
        '{"action":"finish","summary":"Hello!"}',
        '{"action":"count","text":"Pavlusha"}',
        '{"action":"finish","summary":"Pavlusha has eight letters."}',
        '{"action":"finish","summary":"We counted the letters in Pavlusha."}',
    )

    def count(args, ctx):
        size = len(args["text"])
        print(f"  count({args['text']}) → {size}")
        return Outcome({"count": size})

    finish = finish_tool()
    tool = declare("count", "Count characters", {"text": {"type": "string"}}, ("text",), count)
    agent = Agent(model, loop=TaskLoop(), tools=[tool, finish],
                  policy=AllowTools("count", "finish"))
    print("Offline demo with scripted model responses")
    for message in ["Hello!", "How many letters are in Pavlusha?", "What did we just do?"]:
        print(f"> {message}")
        print(agent.chat(message))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url")
    parser.add_argument("--model")
    parser.add_argument("--storage")
    contexts = {"chat": ChatContext, "full": FullContext, "none": None}
    parser.add_argument("--context", choices=contexts, default="chat",
                        help="Working history policy (default: chat)")
    parser.add_argument("--backend", choices=["chat-completions", "ninfer"], default="chat-completions")
    args = parser.parse_args()
    if not args.url and not args.model and not args.storage:
        return demo()
    if not args.url or not args.model:
        parser.error("Provide --url and --model")
    from .adapters import ChatProvider
    model = ChatProvider(args.url, args.model, os.getenv("PAVDESK_API_KEY", ""),
                         120, 0.3, 2048, backend=args.backend)
    agent = Agent(model, storage=args.storage, context=contexts[args.context])
    print("Type /reset to clear the working context or /exit to quit.")
    while True:
        try:
            text = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if text == "/exit":
            return
        if text == "/reset":
            agent.reset_context()
            print("Working context cleared.")
        elif text:
            print(agent.chat(text))


if __name__ == "__main__":
    main()
