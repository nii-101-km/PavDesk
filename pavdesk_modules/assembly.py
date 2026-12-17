"""Per-agent module contributions, adapted from Pavlusha's EventHost."""
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field, replace

from pavlusha_core.tools import Observation, Tool, TurnView, freeze_tools
from pavlusha_core.types import AgentError


@dataclass(frozen=True)
class Event:
    kind: str
    session_id: str
    turn_id: int
    context_epoch: int
    context_start: int
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Contribution:
    system_instructions: str = ""
    prefix: dict[str, str] = field(default_factory=dict)
    message: str = ""
    observations: tuple[Observation, ...] = ()
    tools: tuple[Tool, ...] = ()
    allowed_tools: tuple[str, ...] | None = None
    exclusive: bool = False
    reset_ready: bool = True


def validate_observations(observations):
    import base64
    if type(observations) is not tuple or len(observations) > 4:
        raise AgentError('observations must be a tuple of at most four items')
    total = 0
    for item in observations:
        if (not isinstance(item, Observation) or type(item.text) is not str
                or type(item.image) is not str or not (item.text or item.image)
                or item.lifetime not in ('next_request', 'until_replaced') or len(item.text) > 24000):
            raise AgentError('invalid observation')
        if item.image:
            header, sep, encoded = item.image.partition(',')
            if header not in ('data:image/png;base64', 'data:image/jpeg;base64') or not sep:
                raise AgentError('image observation must be embedded PNG or JPEG')
            if len(encoded) > 12_000_000:
                raise AgentError('image observation exceeds limit')
            try:
                data = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise AgentError('invalid image encoding') from exc
            if not data or (header.endswith('png;base64') and not data.startswith(b'\x89PNG\r\n\x1a\n')) or (
                    header.endswith('jpeg;base64') and not data.startswith(b'\xff\xd8\xff')):
                raise AgentError('image content does not match media type')
            total += len(data)
    if total > 16_000_000:
        raise AgentError('observation images exceed combined limit')


def _freeze(value):
    if (not isinstance(value, Contribution) or type(value.prefix) is not dict
            or any(type(k) is not str or type(v) is not str for k, v in value.prefix.items())
            or type(value.message) is not str or type(value.system_instructions) is not str
            or type(value.exclusive) is not bool or type(value.reset_ready) is not bool
            or type(value.tools) is not tuple):
        raise AgentError("Invalid module contribution")
    validate_observations(value.observations)
    tools = freeze_tools(value.tools)
    allowed = value.allowed_tools
    if allowed is not None and (type(allowed) is not tuple or
            any(type(n) is not str or n not in {t.name for t in tools} for n in allowed)):
        raise AgentError("allowed_tools must name tools provided by this module")
    return replace(value, tools=tools, prefix=deepcopy(value.prefix), observations=deepcopy(value.observations))


def _close_modules(modules):
    with ExitStack() as stack:
        for module in modules:
            close = getattr(module, "close", None)
            if callable(close):
                stack.callback(close)


class Assembly:
    """One instance per agent. A contribution replaces the module's previous one."""
    def __init__(self, modules, *, budget=None, tool_filter=None):
        self.tool_filter = tool_filter
        self.budget = budget
        self._modules = {}
        self._parts = {}
        self._session = None
        self._failed = False
        self._closed = False
        # A factory may yield a resource-owning module before registration fails.
        created = {}
        try:
            for module in modules:
                created[id(module)] = module
                self.add(module)
        except BaseException:
            _close_modules(created.values())
            raise

    def add(self, module):
        if self._closed:
            raise AgentError("Assembly is closed")
        if self._session is not None:
            raise AgentError("Cannot add a module after session start")
        name = getattr(module, "name", None)
        if not isinstance(name, str) or not name.isidentifier() or not callable(getattr(module, "on_event", None)):
            raise AgentError("Expected a named module with on_event")
        if name in self._modules:
            raise AgentError(f"Duplicate module: {name}")
        self._modules[name] = module

    @property
    def names(self):
        return tuple(self._modules)

    def close(self):
        if not self._closed:
            self._closed = True
            _close_modules(self._modules.values())

    def restore(self, history):
        if self.budget:
            for record in history:
                self.budget.record(record.get("context_epoch", 0), record.get("response"))
        for module in self._modules.values():
            restore = getattr(module, "restore", None)
            if restore is not None:
                restore(deepcopy(history))

    def _emit(self, kind, state, **data):
        if self._closed:
            raise AgentError("Assembly is closed")
        if self._failed:
            raise AgentError("Module failure. Recreate the assembly before continuing.")
        if self._session is None:
            self._session = state["session_id"]
            self._dispatch("session_started", state)
        if self._session != state["session_id"]:
            raise AgentError("Assembly belongs to a different session")
        self._dispatch(kind, state, **data)

    def _dispatch(self, kind, state, **data):
        event = Event(kind, self._session, state["turn_id"], state["context_epoch"], state["context_start"], data)
        for name, module in self._modules.items():
            try:
                value = module.on_event(deepcopy(event))
                if value is not None or kind == "session_started":
                    self._parts[name] = _freeze(value)
            except Exception as exc:
                self._failed = True
                raise AgentError(f"Module {name} failed during {kind}: {exc}") from exc

    def authorize_finish(self):
        for module in self._modules.values():
            guard = getattr(module, "authorize_finish", None)
            if guard:
                denial = guard()
                if denial is not None:
                    return denial

    @property
    def refresh_requested(self):
        checks = [m.refresh_requested for m in self._modules.values() if hasattr(m, "refresh_requested")]
        if checks:
            return lambda: any(check() for check in checks)

    def check_reset(self, state):
        self._emit("prepare_reset", state)
        for name, part in self._parts.items():
            if not part.reset_ready:
                raise AgentError(f"Module {name} is not ready to reset")

    def committed(self, state, turn):
        if self.budget:
            if turn is None:
                self.budget.reset(state["context_epoch"])
            else:
                self.budget.record(state["context_epoch"], turn.response)
        if turn is None:
            self._emit("context_reset", state)
        else:
            self._emit("turn_completed", state, turn=turn)

    def accepted(self):
        for name, part in self._parts.items():
            if part.observations:
                kept = tuple(o for o in part.observations if o.lifetime == "until_replaced")
                self._parts[name] = replace(part, observations=kept)

    def prepare(self, state, structured, tools):
        if self.budget:
            self.budget.check(state["context_epoch"])
        self._emit("prepare_turn", state, structured=structured, next_turn_id=state["turn_id"] + 1,
                   new_request=state.get("request_start") == state["turn_id"])
        owners = [name for name, part in self._parts.items() if part.exclusive]
        if len(owners) > 1:
            raise AgentError("Conflicting exclusive modules: " + ", ".join(owners))
        names = {t.name for t in tools}
        active = [] if owners else list(tools)
        instructions, prefix, messages, observations = [], [], [], []
        for name, part in self._parts.items():
            for tool in part.tools:
                if tool.name in names:
                    raise AgentError(f"Duplicate tool: {tool.name}")
                names.add(tool.name)
                if (not owners or name in owners) and (part.allowed_tools is None or tool.name in part.allowed_tools):
                    active.append(tool)
            if part.system_instructions.strip():
                instructions.append(f"MODULE {name}:\n{part.system_instructions.strip()}")
            for key, text in part.prefix.items():
                if key == "instructions":
                    instructions.append(f"MODULE {name}:\n{text}")
                else:
                    prefix.append({"role": "user", "content": f"MODULE {name}/{key}:\n{text}"})
            if part.message:
                messages.append({"role": "user", "content": f"MODULE {name}:\n{part.message}"})
            for item in part.observations:
                observations.append(item)
                label = f"MODULE {name}/observation:\n"
                content = [{"type": "text", "text": label}, *item.parts()] if item.image else label + item.text
                messages.append({"role": "user", "content": content})
        validate_observations(tuple(observations))
        if self.tool_filter is not None:
            active = [tool for tool in active if self.tool_filter(tool.name)]
        return TurnView(tuple(active) if structured else (), tuple(instructions), tuple(prefix), tuple(messages))
