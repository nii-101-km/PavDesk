"""Validate and build portable PavDesk agent profiles without a web server."""
import json
from pathlib import Path
from copy import deepcopy
from hashlib import sha256
from urllib.parse import urlsplit

from pavdesk_adapters import ChatProvider
from pavdesk_memory.budget import Budget
from pavdesk_modules import Assembly, android9, expert, programmatic
from pavdesk_modules.memory import MemoryCores
from pavdesk_modules.browser import BrowserConfig
from pavdesk_modules.sandbox import Workspace
from pavdesk_storage import resolve_storage
from pavlusha_core import Agent, AllowTools, ChatContext, FullContext, TaskLoop
from .catalog import CATALOG, FACTORIES, needs_workspace
from .templates import ConfigError, Templates

MODES = {"chat": ChatContext, "full": FullContext, "none": None}


def local_model(url):
    return isinstance(url, str) and urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")


def defaults(*, backend="ninfer", url="http://127.0.0.1:8080/v1", model="qwen4-35b-a3b", context="chat"):
    return dict(backend=backend, url=url.rstrip("/"), model=model, context=context, temperature=0.3,
                max_tokens=2048, budget=Budget().limits, system="", loop="chat", modules={}, allow=[])


def _text(value, label, limit, required=True):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ConfigError(f"Check {label} (up to {limit} characters).")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ConfigError(f"Invalid text in {label}.") from None
    return value


def validate(profile):
    if type(profile) is dict and "budget" not in profile:
        profile = dict(profile, budget=Budget().limits)
    if type(profile) is not dict or profile.keys() != defaults().keys():
        raise ConfigError("Missing or unknown profile fields.")
    p = deepcopy(profile)
    if type(p["budget"]) is not dict or p["budget"].keys() != Budget().limits.keys():
        raise ConfigError("Invalid context budget.")
    try:
        Budget(**p["budget"])
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    if p["backend"] not in ("ninfer", "chat-completions") or p["loop"] not in ("chat", "task"):
        raise ConfigError("Choose a supported backend and loop.")
    if not isinstance(p["context"], str) or p["context"] not in MODES:
        raise ConfigError("Choose a context mode.")
    p["model"] = _text(p["model"], "model name", 256).strip()
    p["url"] = _text(p["url"], "server URL", 1024).strip().rstrip("/")
    try:
        url = urlsplit(p["url"])
        if (url.scheme not in ("http", "https") or not url.hostname or url.port == 0
                or url.username is not None or url.query or url.fragment or not url.path.endswith("/v1")
                or any(c.isspace() or c in "?#\\" for c in p["url"])):
            raise ValueError
    except ValueError:
        raise ConfigError("Use an HTTP(S) URL ending in /v1 without credentials or query parameters.") from None
    if type(p["temperature"]) not in (int, float) or not 0 <= p["temperature"] <= 2:
        raise ConfigError("Temperature must be between 0 and 2.")
    if type(p["max_tokens"]) is not int or not 1 <= p["max_tokens"] <= 1048576:
        raise ConfigError("Max output tokens must be an integer from 1 to 1048576.")
    _text(p["system"], "system prompt", 32000, False)
    modules = p["modules"]
    if type(modules) is not dict or modules.keys() - FACTORIES.keys():
        raise ConfigError("Unknown module.")
    if "dexter" in modules and "gui" not in modules:
        raise ConfigError("Enable GUI to use Dexter.")
    for name, settings in modules.items():
        fields = CATALOG[name]["fields"]
        if type(settings) is not dict:
            raise ConfigError(f"Check settings for {name}.")
        if name == "programmatic":
            try:
                modules[name] = programmatic.normalize(settings)
            except ValueError as exc:
                raise ConfigError(str(exc)) from None
            continue
        if name == "project_state":
            every = settings.setdefault("review_every", 10)
            if set(settings) != {"review_every"} or type(every) is not int or every < 0:
                raise ConfigError("Review interval must be a nonnegative integer.")
            continue
        if name == "project_map":
            ignored = settings.setdefault("ignore_dirs", [])
            if (set(settings) != {"ignore_dirs"} or type(ignored) is not list or len(ignored) > 100 or
                    any(not isinstance(n, str) or not n or "/" in n or len(n) > 256 for n in ignored)):
                raise ConfigError("Enter directory names to ignore.")
            continue
        if set(settings) != set(fields):
            raise ConfigError(f"Check settings for {name}.")
        for field in fields:
            _text(settings[field], field, 16000)
        if name == "expert":
            try:
                expert.check_local(settings)
            except ValueError:
                raise ConfigError("Enter a local expert URL ending in /v1 and a model name.") from None
    tools = {tool for n in modules for tool in CATALOG[n]["tools"]}
    allowed = p["allow"]
    if (type(allowed) is not list or any(type(t) is not str or t not in tools for t in allowed)
            or len(allowed) != len(set(allowed))):
        raise ConfigError("Permissions must refer to enabled tools.")
    if "programmatic" in modules:
        nested = set(modules["programmatic"]["allowed_tools"])
        if nested.difference(CATALOG["programmatic"]["targets"]) or nested.difference(allowed):
            raise ConfigError("Select only supported tools with permission in this profile.")
    if p["loop"] == "chat" and any(CATALOG[n]["task"] for n in modules):
        raise ConfigError("Switch to Task to use tool modules.")
    if "interactive" in modules and p["context"] == "none":
        raise ConfigError("Interactive requires Chat or Full context to retain questions.")
    if "project_state" in modules:
        if "finish" in modules:
            raise ConfigError("Project State provides finish. Disable standalone Finish.")
        required = {"project_init", "project_update", "finish"}
        if modules["project_state"]["review_every"]:
            required.add("project_review_complete")
        if required.difference(allowed):
            raise ConfigError("Project State needs permission for " + ", ".join(sorted(required.difference(allowed))) + ".")
    if p["loop"] == "task" and "finish" not in allowed:
        raise ConfigError("Task requires Finish or Project State and permission to call finish.")
    return p


def build_agent(profile, *, storage=None, api_key="", backend=None, workdir=None, collaboration=None, browser=None, android=None, memory=None, budget=None, tool_filter=None):
    """Use a supplied backend for testing or create an independent adapter."""
    p = validate(profile)
    if backend is None:
        backend = ChatProvider(p["url"], p["model"], api_key, 120, p["temperature"],
                               p["max_tokens"], backend=p["backend"])
    workspace = workdir
    if needs_workspace(p) and not isinstance(workspace, (Workspace, _PreviewWorkspace)):
        if workdir is None:
            raise ConfigError("Launch with --workdir to use workspace modules.")
        workspace = Workspace(workdir, storage)
    context = {"services": {}, "collaboration": collaboration, "backend": backend,
               "allow": p["allow"], "tool_filter": tool_filter,
               "workspace": workspace, "preview": isinstance(workspace, _PreviewWorkspace),
               "local_expert": True, "browser": browser, "android": android, "memory": memory}
    modules = (factory(settings=p["modules"][name], context=context)
               for name, factory in FACTORIES.items() if name in p["modules"])
    assembly = Assembly(modules, tool_filter=tool_filter, budget=budget or Budget(**p["budget"]))
    if memory and local_model(p["url"]) and not context["preview"]:
        assembly.add(MemoryCores(memory["conversation"]))
    return Agent(backend, system=p["system"], loop=TaskLoop() if p["loop"] == "task" else None,
                 policy=AllowTools(*p["allow"]), assembly=assembly, context=MODES[p["context"]],
                 storage=resolve_storage(storage))


class _PreviewWorkspace:
    def shell(self, *args, **kwargs):
        raise AssertionError("Preview cannot run commands")

    def call(self, *args, **kwargs):
        raise AssertionError("Preview cannot inspect workspace files")


def preview(profile, *, browser=None, android=None, tool_filter=None):
    """Capture the first actual request before any network call or dispatch."""
    class Captured(Exception):
        pass

    class Probe:
        def worker_completion(self, messages, **options):
            self.messages = messages
            self.schema = options.get("response_format", {}).get("json_schema", {}).get("schema", {})
            raise Captured

    probe = Probe()
    try:
        agent = build_agent(profile, backend=probe, workdir=_PreviewWorkspace(), browser=browser, android=android, tool_filter=tool_filter)
        try:
            agent.chat("Preview")
        finally:
            agent.close()
    except Captured:
        pass
    system = next((m["content"] for m in probe.messages if m["role"] == "system"), "")
    tools = []
    for branch in probe.schema.get("anyOf", [probe.schema] if probe.schema else []):
        name = branch["properties"]["action"]["const"]
        tools.append(dict(name=name, allowed=name in profile["allow"], description=branch["description"]))
    return dict(system=system, characters=len(system), tools=tools, schema=probe.schema)


class Configurator:
    """Bind profiles to launch credentials and a template store."""
    def __init__(self, initial, *, api_key="", storage=None, workdir=None, gpu_uuid=None,
                 browser_config=None, android_config=None, devices=(), dexter_port=None):
        self.workspace = Workspace(workdir, storage, gpu_uuid=gpu_uuid, devices=devices,
                                   dexter_port=dexter_port) if workdir else None
        self.browser = BrowserConfig(browser_config, self.workspace) if browser_config else None
        self.android = {}
        if android_config:
            path = Path(android_config).expanduser().resolve(strict=True)
            if not self.workspace or path.is_relative_to(self.workspace.root):
                raise ConfigError("Android needs --workdir and a launch configuration outside it.")
            self.android = json.loads(path.read_text(encoding="utf-8"))
            android9.create_extension(settings=self.android, context={"workspace": self.workspace})
        self.initial = validate(initial)
        self._key = api_key
        self.templates = Templates(storage, self.validate, on_load=validate)

    def available(self, url):
        return url == self.initial["url"] or local_model(url)

    def validate(self, profile):
        p = validate(profile)
        if needs_workspace(p) and self.workspace is None:
            raise ConfigError("Restart with --workdir to enable workspace modules.")
        if "dexter" in p["modules"] and not self.workspace.dexter_port:
            raise ConfigError("Launch with --dexter-port to enable Dexter.")
        if "device_shell" in p["modules"] and not self.workspace.devices:
            raise ConfigError("Launch with --device /dev/... to enable Device Shell.")
        if "gpu_shell" in p["modules"] and not self.workspace.gpu_uuid:
            raise ConfigError("Launch with --gpu-uuid GPU-... to enable GPU Shell.")
        if "browser" in p["modules"]:
            if self.browser is None:
                raise ConfigError("Launch with --browser-config to enable Browser.")
            if "browser_evaluate" in p["allow"] and not self.browser.allow_evaluate:
                raise ConfigError("The launch configuration does not permit JavaScript evaluation.")
        if not self.available(p["url"]):
            raise ConfigError("Use a loopback URL or the server URL specified at launch.")
        return p

    def build(self, profile, *, storage=None, collaboration=None, memory=None, budget=None, tool_filter=None):
        p = self.validate(profile)
        key = self._key if p["url"] == self.initial["url"] else ""
        return build_agent(p, storage=storage, api_key=key, workdir=self.workspace, collaboration=collaboration,
                           browser=self.browser, android=self.android, memory=memory, budget=budget, tool_filter=tool_filter)

    def workspace_id(self, profile):
        """Fingerprint launch-bound resources without persisting private paths or target URLs."""
        identity = None
        if needs_workspace(profile):
            if not self.workspace:
                return None
            identity = self.workspace.identity
            if "dexter" in profile["modules"]:
                if not self.workspace.dexter_port:
                    return None
                identity = sha256(f"{identity}:dexter:{self.workspace.dexter_port}".encode()).hexdigest()
            if "device_shell" in profile["modules"]:
                if not self.workspace.devices:
                    return None
                identity = sha256((identity + repr(sorted(self.workspace.devices))).encode()).hexdigest()
            if "gpu_shell" in profile["modules"]:
                if not self.workspace.gpu_uuid:
                    return None
                identity = sha256((identity + ":" + self.workspace.gpu_uuid).encode()).hexdigest()
        if "android9" in profile["modules"]:
            settings = json.dumps(self.android, sort_keys=True)
            identity = sha256(f"{identity}:android9:{settings}".encode()).hexdigest()
        if "browser" in profile["modules"]:
            if self.browser is None:
                return None
            identity = sha256(f"{identity}:browser:{self.browser.identity}".encode()).hexdigest()
        return identity

    def restore(self, profile, *, storage, workspace_id=None, collaboration=None, memory=None, budget=None, tool_filter=None):
        p = validate(profile)
        bound = needs_workspace(p) or "browser" in p["modules"]
        if self.available(p["url"]) and (not bound or (workspace_id and workspace_id == self.workspace_id(p))):
            return self.build(p, storage=storage, collaboration=collaboration, memory=memory, budget=budget, tool_filter=tool_filter)
        # Keep history readable if the user launches with a different remote server.
        return Agent(_Offline(p), storage=resolve_storage(storage), context=MODES[p["context"]])

    def preview(self, profile, *, tool_filter=None):
        return preview(self.validate(profile), browser=self.browser, android=self.android, tool_filter=tool_filter)

class _Offline:
    def __init__(self, profile):
        self.backend_name = profile["backend"]
        self.model = profile["model"]

    def worker_completion(self, *args, **kwargs):
        raise ConfigError("Launch with the original server URL to resume this conversation.")
