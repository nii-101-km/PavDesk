"""Single-owner synchronous runtime. No workspace, shell or model server startup."""
from copy import deepcopy
from dataclasses import asdict, replace
from itertools import count
import json
from threading import Lock
from typing import Protocol
from uuid import uuid4

from jsonschema import Draft202012Validator
from .types import AgentError, OutputLimitReached, PostCommitError, StepLimitReached, ToolDenied
from .model_backend import ModelBackend, WorkerStreamInterrupted
from .tools import (
    InvocationContext, Outcome, TurnView, freeze_tools, validate_controls,
)
from .context import ChatContext, Context, RequestContext
from .history import CompletedTurn, History, MemoryHistory
from .permissions import PermissionPolicy, resolve_policy
from .storage import SessionStorage

from .loops import ChatLoop, Generate, Generated, Invoke, Message, Reply, Result


def _validate_result(value):
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise AgentError("Tool result must be valid JSON") from exc


class TurnAssembly(Protocol):
    def prepare(self, state, structured, tools) -> TurnView: ...
    def accepted(self) -> None: ...
    def check_reset(self, state) -> None: ...
    def committed(self, state, turn: CompletedTurn | None) -> None: ...


class Agent:
    def __init__(self, model: ModelBackend | None, *, loop=None, system="", tools=(),
                 assembly: TurnAssembly | None = None,
                 policy: PermissionPolicy | None = None, allow=None,
                 storage: SessionStorage | None = None, context: type[Context] | None = ChatContext,
                 history: type[History] = MemoryHistory, max_steps=32):
        self.model = model
        self.system = system
        self._loop = loop if loop is not None else ChatLoop()
        self._context = (RequestContext if context is None else context)()
        self._history = history()
        self._policy = resolve_policy(policy, allow)
        self._lock = Lock()
        self._closed = False
        self._storage_failed = False
        self.max_steps = max_steps
        self._assembly = assembly
        self._tools = freeze_tools(tools)
        if len({t.name for t in self._tools}) != len(self._tools):
            raise AgentError("Duplicate tool")
        if any(t.execution.release_model for t in self._tools):
            raise AgentError("Model release is unsupported")
        self._state = dict(session_id=uuid4().hex, turn_id=0, context_epoch=0, context_start=0, pending=None)
        if storage is not None and not all(callable(getattr(storage, name, None)) for name in ("load", "save")):
            raise TypeError("Pass a SessionStorage object with load() and save() methods or None")
        self._storage = storage
        if self._storage is not None:
            snapshot = self._storage.load()
            if snapshot is not None:
                self._restore(snapshot)

    @property
    def state(self):
        return dict(deepcopy(self._state), history=self._history.snapshot())

    @property
    def committed_turn_id(self):
        return self._state["turn_id"]

    def read_history(self, after=0, *, limit=None):
        """Get a detached snapshot of completed turns across all context resets."""
        self._enter()
        try:
            if limit is not None:
                if type(limit) is not int or limit < 1:
                    raise ValueError("Invalid history limit")
                window = getattr(self._history, "window", None)
                if window:
                    return window(after, limit)
                return self._history.snapshot(after)[:limit]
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
        history = state.pop("history")
        self._history.restore(history, state["turn_id"])
        restore = getattr(self._assembly, "restore", None)
        if restore is not None:
            restore(history)
        self._state = state

    def close(self):
        """End this agent's lifetime, including resources held by extensions."""
        if not self._lock.acquire(blocking=False):
            raise AgentError("Agent is busy")
        try:
            if self._closed:
                return
            self._closed = True
            close = getattr(self._assembly, "close", None)
            if close:
                close()
        finally:
            self._lock.release()

    def _enter(self):
        if not self._lock.acquire(blocking=False):
            raise AgentError("Agent is busy")
        if self._closed:
            self._lock.release()
            raise AgentError("Agent is closed")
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
        if self._assembly is not None and boundary != "before_action":
            try:
                self._assembly.committed(deepcopy(state), deepcopy(turn))
            except Exception as exc:
                raise PostCommitError(turn) from exc

    def reset_context(self):
        self._enter()
        try:
            if self._assembly is not None:
                self._assembly.check_reset(deepcopy(self._state))
            self._context = type(self._context)()
            self._publish(dict(self._state, context_start=self._state["turn_id"],
                               context_epoch=self._state["context_epoch"] + 1), "context_reset")
        finally:
            self._lock.release()

    def _generate(self, decision, incoming, observe, cancelled, request_start):
        if self.model is None:
            raise AgentError("Generation requires a model backend")
        view = TurnView(self._tools)
        if self._assembly is not None:
            state = dict(deepcopy(self._state), request_start=request_start)
            view = self._assembly.prepare(state, decision.structured, self._tools)
            if any(t.execution.release_model for t in view.tools):
                raise AgentError("Model release is unsupported")
        options = {}
        instructions = [self.system, decision.instruction, *view.system_instructions]
        if decision.structured:
            options["response_format"] = view.response_format()
            instructions.extend(f"{t.name}: {t.description}" for t in view.tools)

        def read(after=0):
            return self._history.snapshot(max(self._state["context_start"], after))

        messages = view.augment(self._context.build(tuple(instructions), incoming, read, request_start))
        refresh = getattr(self._assembly, "refresh_requested", None)
        interrupted = False
        if observe or cancelled or refresh:
            def on_delta(channel, text):
                nonlocal interrupted
                if channel == "reasoning" and refresh and refresh():
                    interrupted = True
                    return False
                if cancelled and cancelled():
                    return False
                if observe:
                    observe(channel, {"text": text})
            options.update(on_delta=on_delta, should_cancel=cancelled)
        partial = None
        while True:
            if observe:
                observe("request", {"messages": deepcopy(messages)})
            if cancelled and cancelled():
                raise WorkerStreamInterrupted(None)
            try:
                response = self.model.worker_completion(deepcopy(messages), **options)
            except WorkerStreamInterrupted:
                if not interrupted or (cancelled and cancelled()):
                    raise
                return None
            if cancelled and cancelled():
                raise WorkerStreamInterrupted(response)
            if interrupted:
                return None
            if response.finish_reason != "length":
                break
            if (partial is not None or response.tool_calls or
                    getattr(self.model, "supports_reasoning_continuation", False) is not True):
                raise OutputLimitReached("Model reached the token limit. Incomplete response discarded.")
            # One continuation within this generation. Never commit or execute a fragment.
            partial = response
            draft = dict(role="assistant", content=partial.content)
            if partial.reasoning_content:
                draft["reasoning_content"] = partial.reasoning_content
            instruction = ("Return one complete JSON action from scratch. No action was executed."
                           if decision.structured else
                           "Continue the answer exactly where it stopped. Do not repeat previous text.")
            messages = [*messages, draft, dict(role="user", content="Output limit reached. Use your previous "
                                               "reasoning and finish concisely. " + instruction)]
            if observe:
                observe("continuation", {})
        if response.tool_calls or not response.content.strip():
            raise AgentError("Incomplete or unsupported model response")
        if partial is not None:
            response = replace(response,
                               content=response.content if decision.structured else partial.content + response.content,
                               reasoning_content="\n".join(filter(None, (partial.reasoning_content,
                                                                         response.reasoning_content))))
        if self._assembly is not None:
            self._assembly.accepted()
        if observe:
            observe("usage", {name: getattr(response, name) for name in
                              ("prompt_tokens", "completion_tokens", "reasoning_tokens")})
        return response, view if decision.structured else None

    def _authorize(self, view, action):
        if view is None or type(action) is not dict or type(action.get("action")) is not str:
            raise AgentError("Invocation requires a structured action")
        tool = view.tool_for(action)
        Draft202012Validator(view.schema_for(tool)).validate(action)
        json.dumps(action, allow_nan=False)
        if self._policy(deepcopy(action)) is not True:
            raise ToolDenied("Tool not permitted: " + tool.name)
        return tool

    def _invoke(self, view, action, response, cancelled, incoming):
        try:
            tool = self._authorize(view, action)
        except ToolDenied:
            # Only outer denials own a turn. Never persist rejected arguments.
            denial = dict(tool=action["action"], error="Tool not permitted", executed=False)
            self._commit(incoming, None, result=Result(denial, False, ""))
            raise
        state = self._state
        ctx = InvocationContext(state["session_id"], state["turn_id"] + 1,
                                state["context_epoch"], asdict(response), should_cancel=(lambda: cancelled()) if cancelled else None)
        if cancelled and cancelled():
            raise WorkerStreamInterrupted(response)
        self._publish(dict(state, pending=deepcopy(action)), "before_action")
        # Nested actions run inside the outer pending/commit boundary. Never
        # hand the callback to the nested handler or reuse it after return.
        active = True

        def call_tool(nested):
            if not active or (cancelled and cancelled()):
                raise AgentError("Tool invocation ended")
            target = self._authorize(view, nested)
            if not target.programmatic or target.accepts_tool_calls or target.execution.release_model:
                raise AgentError("Tool does not allow programmatic calls")
            result = view.invoke(nested, ctx)
            if (not isinstance(result, Outcome) or type(result.result) is not dict
                    or result.controls or result.observations):
                raise AgentError("Expected a JSON-only nested result")
            _validate_result(result.result)
            return deepcopy(result.result)

        try:
            outcome = view.invoke(action, replace(ctx, call_tool=call_tool) if tool.accepts_tool_calls else ctx)
        finally:
            active = False
        if not isinstance(outcome, Outcome) or type(outcome.result) is not dict or outcome.observations:
            raise AgentError("Expected a JSON-only Outcome")
        # Reject malformed output before a finish guard can record a vote.
        _validate_result(outcome.result)
        validate_controls(outcome.controls)
        if any(c.kind != "pause" and not (c.kind == "stop" and c.finished) for c in outcome.controls):
            raise AgentError("Only task completion and pause are supported")
        control = outcome.controls[0] if outcome.controls else None
        if control and control.finished:
            guard = getattr(self._assembly, "authorize_finish", None)
            denial = guard() if guard else None
            if denial is not None:
                _validate_result(denial)
                return Result(denial, False, "")
        return Result(outcome.result, bool(control and control.finished),
                      control.reason if control else "", paused=bool(control and control.kind == "pause"))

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
        steps = count() if self.max_steps is None else range(self.max_steps)
        for step in steps:
            if cancelled and cancelled():
                raise WorkerStreamInterrupted(response)
            decision = self._loop.step(deepcopy(event))
            if cancelled and cancelled():
                raise WorkerStreamInterrupted(response)
            if isinstance(decision, Reply):
                self._commit(incoming, response, reply=decision.text)
                return decision.text
            if isinstance(decision, Generate) and response is None:
                generation = self._generate(decision, incoming, observe, cancelled, request_start)
                if generation is None:
                    # An extension requested an updated prompt. Keep the same input
                    # and count this attempt against the normal loop limit.
                    if step + 1 == self.max_steps:
                        raise StepLimitReached("Loop step limit reached during prompt refresh")
                    continue
                response, view = generation
                event = Generated(response.content)
            elif isinstance(decision, Invoke) and response is not None:
                action = deepcopy(decision.action)
                event = self._invoke(view, action, response, cancelled, incoming)
                self._commit(incoming, response, action=action, result=event)
                if observe:
                    observe("action_completed", {"action": action["action"], "call": deepcopy(action),
                                                 "result": asdict(event)})
                incoming = None
                response = view = None
            else:
                raise AgentError("Invalid loop transition")
        raise StepLimitReached("Loop step limit reached")
