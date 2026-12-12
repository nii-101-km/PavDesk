import argparse
import os
from pathlib import Path

from pavlusha_core.adapters import ChatProvider
from pavlusha_core.types import AgentError
from pavdesk_conversations import Conversations, POLICIES
from .server import create_server


def main():
    parser = argparse.ArgumentParser(description="PavDesk local web chat")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--backend", choices=["ninfer", "chat-completions"], default="ninfer")
    parser.add_argument("--model", default="qwen4-35b-a3b")
    parser.add_argument("--url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--context", choices=POLICIES, default="chat")
    group = parser.add_mutually_exclusive_group()
    home = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    group.add_argument("--storage", type=Path, default=home / "pavdesk/conversations")
    group.add_argument("--memory", action="store_true", help="Do not save conversations to disk")
    args = parser.parse_args()
    model = ChatProvider(args.url, args.model, os.getenv("PAVDESK_API_KEY", ""),
                         120, 0.3, 2048, backend=args.backend)
    try:
        capacity = model.discover_context_length()
    except AgentError:
        capacity = None
    storage = None if args.memory else args.storage
    with Conversations(model, args.context, capacity, storage=storage) as app, create_server(app, args.port) as server:
        print("Conversations in memory" if storage is None else f"Saving conversations to {storage}", flush=True)
        print(f"PavDesk · http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
