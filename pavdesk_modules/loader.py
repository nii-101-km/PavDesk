"""Read a trusted manifest once and instantiate fresh modules for each agent."""
from copy import deepcopy
from importlib import import_module
import json
from pathlib import Path

from pavlusha_core.types import AgentError
from .assembly import Assembly


def load_modules(path, *, workdir=None, storage=None, backend=None, allow=(), gpu_uuid=None, workspace=None, dexter_port=None):
    """Return a zero-argument assembly factory. Python factories are trusted code."""
    path = Path(path).expanduser().resolve()
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if type(manifest) is not dict or set(manifest) != {"modules"} or type(manifest["modules"]) is not list:
        raise AgentError("Expected a modules array in a standalone module manifest")
    factories = []
    for entry in manifest["modules"]:
        if (type(entry) is not dict or set(entry) - {"factory", "settings"}
                or type(entry.get("factory")) is not str or type(entry.get("settings", {})) is not dict):
            raise AgentError("Expected factory and optional settings object")
        package, _, function = entry["factory"].partition(":")
        if not function.isidentifier() or not all(p.isidentifier() for p in package.split(".")):
            raise AgentError("Expected package.module:factory")
        factory = getattr(import_module(package), function, None)
        if not callable(factory):
            raise AgentError(f"Invalid module factory: {entry['factory']}")
        factories.append((factory, entry.get("settings", {})))

    context = {"config_dir": str(path.parent), "backend": backend, "allow": tuple(allow)}
    if workspace is not None:
        context["workspace"] = workspace
    elif workdir:
        from .sandbox import Workspace
        context["workspace"] = Workspace(workdir, storage, gpu_uuid=gpu_uuid, dexter_port=dexter_port)

    def build():
        # Each agent has its own services. Factories still get independent options.
        services = {}
        return Assembly(factory(settings=deepcopy(settings), context=dict(context, services=services))
                        for factory, settings in factories)

    return build
