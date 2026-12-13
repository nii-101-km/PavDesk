"""Access one launch-selected NVIDIA compute device from a separate sandbox."""
from pathlib import Path
import re

from pavlusha_core.tools import Outcome, TEXT, declare
from .assembly import Contribution
from .builtin import StaticModule
from .workspace import POSITIVE, _workspace


def devices(uuid):
    if not uuid or not re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", uuid):
        raise ValueError("Provide a full NVIDIA GPU UUID")
    for info in Path("/proc/driver/nvidia/gpus").glob("*/information"):
        fields = dict(line.split(":", 1) for line in info.read_text().splitlines() if ":" in line)
        minor = fields.get("Device Minor", "").strip()
        if fields.get("GPU UUID", "").strip() == uuid and re.fullmatch("[0-9]+", minor):
            nodes = ("/dev/nvidiactl", "/dev/nvidia-uvm", "/dev/nvidia" + minor)
            if all(Path(node).is_char_device() for node in nodes):
                return nodes
    raise ValueError("Selected GPU is unavailable")


def create_extension(*, settings, context):
    if settings:
        raise ValueError("GPU selection belongs to the launcher")
    workspace = _workspace(context)

    def run(args, ctx):
        try:
            if not workspace.sandbox.gpu or not workspace.sandbox.programs:
                return Outcome({"error": "GPU Shell blocked by Security."})
            mounts = ["--setenv", "CUDA_VISIBLE_DEVICES", workspace.gpu_uuid]
            for node in devices(workspace.gpu_uuid):
                mounts.extend(("--dev-bind", node, node))
            argv = workspace.bash(args["command"], mounts=mounts, network=True)
            return Outcome(workspace._run(argv, b"", args.get("timeout", 60), 24000))
        except (OSError, ValueError):
            return Outcome({"error": "Selected GPU or sandbox unavailable. No host fallback."})

    tool = declare("shell_gpu", "Run Bash with the selected NVIDIA GPU in /work under the current network policy.",
                   {"command": TEXT, "timeout": dict(POSITIVE, maximum=120)}, ("command",), run)
    return StaticModule("gpu_shell", Contribution(tools=(tool,), system_instructions=(
        "shell_gpu uses the launch-selected CUDA device without unloading the model. Use CUDA ordinal 0.")))
