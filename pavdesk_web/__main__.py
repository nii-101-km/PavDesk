import argparse
import os
from pathlib import Path

from pavdesk_adapters import ChatProvider
from pavlusha_core.types import AgentError
from pavdesk_config import Configurator, defaults, local_model
from pavdesk_memory.budget import Budget
from pavdesk_conversations import Conversations, POLICIES
from .server import create_server


def main():
    parser = argparse.ArgumentParser(description="PavDesk local web chat")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--backend", choices=["ninfer", "chat-completions"], default="ninfer")
    parser.add_argument("--model", default="qwen4-35b-a3b")
    parser.add_argument("--url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--context", choices=POLICIES, default="chat")
    parser.add_argument("--unlimited-steps", action="store_true",
                        help="Remove the step limit for new and restored foreground Task conversations")
    parser.add_argument("--meta", action="store_true", help="Enable the local MetaPavlusha maintenance chat")
    parser.add_argument("--sleep", action="store_true", help="Enable automatic private memory maintenance and --meta")
    parser.add_argument("--sleep-idle", type=int, help="Idle seconds before background maintenance (default 120)")
    for field in Budget().limits:
        parser.add_argument("--meta-" + field.replace("_", "-"), type=int, default=None,
                            help="MetaPavlusha " + field.replace("_", " ") + " (0 disables)")
    parser.add_argument("--android-config", type=Path, help="Trusted Android SDK, AVD and permission settings")
    parser.add_argument("--browser-config", type=Path, help="Trusted configuration for one selected browser page")
    parser.add_argument("--device", action="append", default=[], help="Allow a camera, serial or KVM device for selection in Security. Repeatable.")
    parser.add_argument("--dexter-port", type=int, help="Local Dexter server port on 127.0.0.1 (requires --workdir)")
    parser.add_argument("--gpu-uuid", help="Full NVIDIA UUID for GPU Shell only")
    parser.add_argument("--workdir", help="Dedicated folder for isolated workspace modules")
    parser.add_argument("--modules", type=Path, help="Trusted local module manifest for quick-start chats")
    group = parser.add_mutually_exclusive_group()
    home = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    group.add_argument("--storage", type=Path, default=home / "pavdesk/conversations")
    group.add_argument("--memory", action="store_true", help="Do not save conversations to disk")
    args = parser.parse_args()
    if args.dexter_port is not None and (not args.workdir or not 1 <= args.dexter_port <= 65535):
        parser.error("--dexter-port requires --workdir and a port from 1 to 65535")
    if args.sleep_idle is not None and (not args.sleep or not 0 <= args.sleep_idle <= 86400):
        parser.error("--sleep-idle requires --sleep and a value between 0 and 86400")
    if args.sleep:
        args.meta = True
        if args.sleep_idle is None:
            args.sleep_idle = 120
    try:
        meta_budget = {k: getattr(args, "meta_" + k) for k in Budget().limits
                       if getattr(args, "meta_" + k) is not None}
        Budget(**meta_budget)
    except ValueError as exc:
        parser.error(str(exc))
    if not args.meta and any(meta_budget.values()):
        parser.error("MetaPavlusha thresholds require --meta")
    if args.meta and not local_model(args.url):
        parser.error("--meta requires a loopback model URL")
    if args.device:
        if not args.workdir:
            parser.error("--device requires --workdir")
        from pavdesk_modules.resources import check_device
        try:
            for name in args.device:
                check_device(name)
        except ValueError as exc:
            parser.error(str(exc))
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
    initial = defaults(backend=args.backend, url=args.url, model=args.model, context=args.context)
    configurator = Configurator(initial, api_key=model.api_key, storage=storage, workdir=args.workdir,
                                gpu_uuid=args.gpu_uuid, dexter_port=args.dexter_port, browser_config=args.browser_config,
                                android_config=args.android_config, devices=args.device)
    factory = None
    if args.modules:
        from pavdesk_modules import load_modules
        factory = load_modules(args.modules, workspace=configurator.workspace)
    meta = (ChatProvider(args.url, args.model, model.api_key, 120, 0.3, 2048, backend=args.backend)
            if args.meta else None)
    with (Conversations(model, args.context, capacity, storage=storage, assembly_factory=factory,
                        configurator=configurator, meta_backend=meta, meta_budget=meta_budget,
                        sleep_idle=args.sleep_idle, isolate_meta=True, unlimited_steps=args.unlimited_steps) as app,
          create_server(app, args.port) as server):
        print("Conversations in memory" if storage is None else f"Saving conversations to {storage}", flush=True)
        if args.workdir or args.browser_config or args.meta:
            print("Private launch link. Keep it secret.")
        print(f"PavDesk · {server.launch_url}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
