"""Single-owner synchronous runtime. No workspace, shell or model server startup."""
from copy import deepcopy
from dataclasses import asdict
import json
from threading import Lock
from uuid import uuid4

from jsonschema import Draft202012Validator
from .types import AgentError
from .model_backend import ModelBackend, WorkerStreamInterrupted
from .tools import (
    InvocationContext, Outcome, TurnView, freeze_tools, validate_controls,
)
from .context import ChatContext, Context, RequestContext
from .history import CompletedTurn, History, MemoryHistory
from .permissions import PermissionPolicy, resolve_policy
from .storage import resolve_storage

from .loops import ChatLoop, Generate, Generated, Invoke, Message, Reply, Result


class Agent:
    def __init__(self, model: ModelBackend | None, *, loop=None, system="", tools=(),
                 policy: PermissionPolicy | None = None, allow=None,
                 storage=None, context: type[Context] | None = ChatContext,
                 history: type[History] = MemoryHistory, max_steps=32):
        self.model = model
        self.system = system
        self._loop = loop if loop is not None else ChatLoop()
        self._context = (RequestContext if context is None else context)()
        self._history = history()
        self._policy = resolve_policy(policy, allow)
        self._lock = Lock()
        self._storage_failed = False
        self.max_steps = max_steps
        self._tools = freeze_tools(tools)
        if len({t.name for t in self._tools}) != len(self._tools):
            raise AgentError("Duplicate tool")
        if any(t.execution.release_model or t.accepts_tool_calls for t in self._tools):
            raise AgentError("Model release and nested calls are unsupported")
        self._state = dict(session_id=uuid4().hex, turn_id=0, context_epoch=0, context_start=0, pending=None)
        self._storage = resolve_storage(storage)
        if self._storage is not None:
            snapshot = self._storage.load()
            if snapshot is not None:
                self._restore(snapshot)

    @property
    def state(self):
        return dict(deepcopy(self._state), history=self._history.snapshot())

    def read_history(self, after=0):
        """Get a detached snapshot of completed turns across all context resets."""
        self._enter()
        try:
            return self._history.snapshot(after)
        finally:
            self._lock.release()

    def set_context(self, context: type[Context] | None):
        """Change the next prompt's projection without replacing the session."""
        self._enter()
        try:
            self._context = (RequestContext if context is None else context)()
        finally:
            self._lock.release()

    def export_state(self):
        self._enter()
        try:
            return self.state
        finally:
            self._lock.release()

    def import_state(self, snapshot):
        """Restore into a fresh in-memory agent without replacing a live journal."""
        self._enter()
        try:
            if self._storage is not None or self._state["turn_id"] or self._state["context_epoch"]:
                raise AgentError("Import requires a fresh agent without storage")
            self._restore(snapshot)
        finally:
            self._lock.release()

    def _restore(self, snapshot):
        state = deepcopy(snapshot)
        # Legacy snapshots contain only the active suffix.
        if isinstance(state, dict) and "context_start" not in state:
            if type(state.get("turn_id")) is int and isinstance(state.get("history"), list):
                state["context_start"] = state["turn_id"] - len(state["history"])
        if (not isinstance(state, dict) or state.keys() != self._state.keys() | {"history"}
                or not isinstance(state["session_id"], str) or not state["session_id"]
                or any(type(state[k]) is not int or state[k] < 0 for k in ("turn_id", "context_epoch", "context_start"))
                or state["context_start"] > state["turn_id"]):
            raise AgentError("Invalid session snapshot")
        if state["pending"] is not None:
            raise AgentError("Uncertain action, refusing to resume")
        self._history.restore(state.pop("history"), state["turn_id"])
        self._state = state

    def _enter(self):
        if not self._lock.acquire(blocking=False):
            raise AgentError("Agent is busy")
        if self._storage_failed or self._state["pending"]:
            self._lock.release()
            raise AgentError("Uncertain action or storage failure, inspect before continuing")

    def _publish(self, state, boundary, turn=None):
        # A failed hook or write may have partially committed. Fail closed.
        self._storage_failed = True
        if turn is not None:
            self._history.record(deepcopy(turn))
        if self._storage is not None:
            snapshot = dict(deepcopy(state), history=self._history.snapshot())
            self._storage.save(snapshot, boundary, asdict(turn) if turn else None)
        self._state = state
        self._storage_failed = False

    def reset_context(self):
        self._enter()
        try:
            self._context = type(self._context)()
            self._publish(dict(self._state, context_start=self._state["turn_id"],
                               context_epoch=self._state["context_epoch"] + 1), "context_reset")
        finally:
            self._lock.release()

    def _generate(self, decision, incoming, observe, cancelled, request_start):
        if self.model is None:
            raise AgentError("Generation requires a model backend")
        view = None
        options = {}
        instructions = [self.system, decision.instruction]
        if decision.structured:
            view = TurnView(self._tools)
            options["response_format"] = view.response_format()
            instructions.extend(f"{t.name}: {t.description}" for t in view.tools)

        def read(after=0):
            return self._history.snapshot(max(self._state["context_start"], after))

        messages = self._context.build(tuple(instructions), incoming, read, request_start)
        if observe:
            observe("request", {"messages": deepcopy(messages)})
        if observe or cancelled:
            def on_delta(channel, text):
                if cancelled and cancelled():
                    return False
                if observe:
                    observe(channel, {"text": text})
            options.update(on_delta=on_delta, should_cancel=cancelled)
        if cancelled and cancelled():
            raise WorkerStreamInterrupted(None)
        response = self.model.worker_completion(deepcopy(messages), **options)
        # Discard a late reply even if the backend ignored cancellation.
        if cancelled and cancelled():
            raise WorkerStreamInterrupted(response)
        if response.finish_reason == "length" or response.tool_calls or not response.content.strip():
            raise AgentError("Incomplete or unsupported model response")
        if observe:
            observe("usage", {name: getattr(response, name) for name in
                              ("prompt_tokens", "completion_tokens", "reasoning_tokens")})
        return response, view

    def _invoke(self, view, action, response, cancelled):
        if view is None or type(action) is not dict:
            raise AgentError("Invocation requires a structured generation")
        tool = view.tool_for(action)
        Draft202012Validator(view.schema_for(tool)).validate(action)
        json.dumps(action, allow_nan=False)
        if self._policy(deepcopy(action)) is not True:
            raise AgentError("Tool not permitted: " + tool.name)
        state = self._state
        ctx = InvocationContext(state["session_id"], state["turn_id"] + 1,
                                state["context_epoch"], asdict(response))
        if cancelled and cancelled():
            raise WorkerStreamInterrupted(response)
        self._publish(dict(state, pending=deepcopy(action)), "before_action")
        outcome = view.invoke(action, ctx)
        if not isinstance(outcome, Outcome) or type(outcome.result) is not dict or outcome.observations:
            raise AgentError("Expected a JSON-only Outcome")
        validate_controls(outcome.controls)
        if any(c.kind != "stop" or not c.finished for c in outcome.controls):
            raise AgentError("Only task completion is supported")
        return Result(outcome.result, bool(outcome.controls),
                      outcome.controls[0].reason if outcome.controls else "")

    def _commit(self, user, response, *, action=None, result=None, reply=None):
        state = self._state
        number = state["turn_id"] + 1
        turn = CompletedTurn(number, state["context_epoch"], user,
                             asdict(response) if response else None, action,
                             asdict(result) if result else None, reply)
        self._publish(dict(state, turn_id=number, pending=None), "turn_completed", turn)

    def chat(self, text, *, on_event=None, should_cancel=None):
        """Optional synchronous observer(kind, data) and cooperative stop predicate.

        Stop discards uncommitted generations. An executing tool completes its
        commit before cancellation is checked at the next decision boundary.
        """
        if not text.strip():
            raise ValueError("Empty message")
        self._enter()
        try:
            return self._drive(text, on_event, should_cancel)
        finally:
            self._lock.release()

    def _drive(self, text, observe, cancelled):
        request_start = self._state["turn_id"]
        event = Message(text)
        incoming = text
        response = view = None
        for _ in range(self.max_steps):
            if cancelled and cancelled():
                raise WorkerStreamInterrupted(response)
            decision = self._loop.step(deepcopy(event))
            if cancelled and cancelled():
                raise WorkerStreamInterrupted(response)
            if isinstance(decision, Reply):
                self._commit(incoming, response, reply=decision.text)
                return decision.text
            if isinstance(decision, Generate) and response is None:
                response, view = self._generate(decision, incoming, observe, cancelled, request_start)
                event = Generated(response.content)
            elif isinstance(decision, Invoke) and response is not None:
                action = deepcopy(decision.action)
                event = self._invoke(view, action, response, cancelled)
                json.dumps(event.value, allow_nan=False)
                self._commit(incoming, response, action=action, result=event)
                incoming = None
                response = view = None
            else:
                raise AgentError("Invalid loop transition")
        raise AgentError("Loop step limit reached")
