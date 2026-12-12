import argparse
import os
from pathlib import Path

from pavlusha_core.adapters import ChatProvider
from pavlusha_core.types import AgentError
from pavdesk_config import Configurator, defaults
from pavdesk_conversations import Conversations, POLICIES
from .server import create_server


def main():
    parser = argparse.ArgumentParser(description="PavDesk local web chat")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--backend", choices=["ninfer", "chat-completions"], default="ninfer")
    parser.add_argument("--model", default="qwen4-35b-a3b")
    parser.add_argument("--url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--context", choices=POLICIES, default="chat")
    parser.add_argument("--android-config", type=Path, help="Trusted Android SDK, AVD and permission settings")
    parser.add_argument("--browser-config", type=Path, help="Trusted configuration for one selected browser page")
    parser.add_argument("--gpu-uuid", help="Full NVIDIA UUID for GPU Shell only")
    parser.add_argument("--workdir", help="Dedicated folder for isolated workspace modules")
    parser.add_argument("--modules", type=Path, help="Trusted local module manifest for quick-start chats")
    group = parser.add_mutually_exclusive_group()
    home = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    group.add_argument("--storage", type=Path, default=home / "pavdesk/conversations")
    group.add_argument("--memory", action="store_true", help="Do not save conversations to disk")
    args = parser.parse_args()
    if args.gpu_uuid:
        if not args.workdir:
            parser.error("--gpu-uuid requires --workdir")
        from pavdesk_modules.gpu_shell import devices
        try:
            devices(args.gpu_uuid)
        except (OSError, ValueError):
            parser.error("Provide the full UUID of an available NVIDIA GPU")
    model = ChatProvider(args.url, args.model, os.getenv("PAVDESK_API_KEY", ""),
                         120, 0.3, 2048, backend=args.backend)
    try:
        capacity = model.discover_context_length()
    except AgentError:
        capacity = None
    storage = None if args.memory else args.storage
    factory = None
    if args.modules:
        from pavdesk_modules import load_modules
        factory = load_modules(args.modules, workdir=args.workdir, storage=storage)
    initial = defaults(backend=args.backend, url=args.url, model=args.model, context=args.context)
    configurator = Configurator(initial, api_key=model.api_key, storage=storage, workdir=args.workdir,
                                gpu_uuid=args.gpu_uuid, browser_config=args.browser_config,
                                android_config=args.android_config)
    with (Conversations(model, args.context, capacity, storage=storage, assembly_factory=factory,
                        configurator=configurator) as app,
          create_server(app, args.port) as server):
        print("Conversations in memory" if storage is None else f"Saving conversations to {storage}", flush=True)
        if args.workdir or args.browser_config:
            print("Private launch link. Keep it secret.")
        print(f"PavDesk · {server.launch_url}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
