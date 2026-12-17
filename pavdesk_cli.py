"""Offline demo or text conversation with an explicitly selected model server."""
import argparse
import os

from pavdesk_storage import resolve_storage
from pavlusha_core import Agent, AllowTools, ChatContext, FullContext, TaskLoop
from pavlusha_core.tools import Outcome, finish_tool, declare
from pavlusha_core.types import ProviderTurn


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
    parser.add_argument("--dexter-port", type=int, help="Local Dexter server port on 127.0.0.1 (requires --workdir)")
    parser.add_argument("--gpu-uuid", help="Full NVIDIA UUID for GPU Shell only")
    parser.add_argument("--workdir", help="Dedicated folder for isolated workspace modules")
    parser.add_argument("--modules", help="Trusted local module manifest")
    parser.add_argument("--ninfer-snapshots", action="store_true", help="Exclusive NInfer server only. Save and restore KV around delegation.")
    parser.add_argument("--task", action="store_true", help="Use structured actions with TaskLoop")
    parser.add_argument("--allow-tool", action="append", default=[], help="Authorize a task tool by name")
    contexts = {"chat": ChatContext, "full": FullContext, "none": None}
    parser.add_argument("--context", choices=contexts, default="chat",
                        help="Working history policy (default: chat)")
    parser.add_argument("--backend", choices=["chat-completions", "ninfer"], default="chat-completions")
    args = parser.parse_args()
    if args.dexter_port is not None and (not args.workdir or not 1 <= args.dexter_port <= 65535):
        parser.error("--dexter-port requires --workdir and a port from 1 to 65535")
    if args.gpu_uuid:
        if not args.workdir:
            parser.error("--gpu-uuid requires --workdir")
        from pavdesk_modules.gpu_shell import devices
        try:
            devices(args.gpu_uuid)
        except (OSError, ValueError):
            parser.error("Provide the full UUID of an available NVIDIA GPU")
    if args.allow_tool and not args.task:
        parser.error("--allow-tool requires --task")
    if args.task and not args.modules:
        parser.error("--task requires --modules")
    if not args.url and not args.model and not args.storage and not args.modules:
        return demo()
    if not args.url or not args.model:
        parser.error("Provide --url and --model")
    from pavdesk_adapters import ChatProvider
    model = ChatProvider(args.url, args.model, os.getenv("PAVDESK_API_KEY", ""),
                         120, 0.3, 2048, backend=args.backend)
    if args.ninfer_snapshots:
        if not args.task or args.backend != "ninfer":
            parser.error("--ninfer-snapshots requires --task and --backend ninfer")
        model.ninfer_snapshots = True
    assembly = None
    if args.modules:
        from pavdesk_modules import load_modules
        assembly = load_modules(args.modules, workdir=args.workdir, storage=args.storage,
                                backend=model, allow=args.allow_tool, gpu_uuid=args.gpu_uuid, dexter_port=args.dexter_port)()
        if "gpu_shell" in assembly.names and not args.gpu_uuid:
            parser.error("GPU Shell requires --gpu-uuid")
        if "interactive" in assembly.names and args.context == "none":
            parser.error("Interactive requires Chat or Full context")
        if "project_state" in assembly.names and "finish" in assembly.names:
            parser.error("Project State already provides finish")
    agent = Agent(model, storage=resolve_storage(args.storage), context=contexts[args.context], assembly=assembly,
                  loop=TaskLoop() if args.task else None, policy=AllowTools(*args.allow_tool))
    try:
        console(agent)
    finally:
        agent.close()


def console(agent):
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
