"""Single-owner synchronous runtime. No workspace, shell or model server startup."""
from copy import deepcopy
from dataclasses import asdict
import json
from threading import Lock
from uuid import uuid4

from jsonschema import Draft202012Validator
from pavlusha_agent.core import AgentError
from pavlusha_agent.extensions import (
    Contribution, EventHost, InvocationContext, Outcome, TurnView, validate_controls,
)
from .storage import resolve_storage

from .loops import ChatLoop, Generate, Generated, Invoke, Message, Reply, Result


class Agent:
    def __init__(self, model, *, loop=None, system="", tools=(), allow=None,
                 storage=None, max_steps=32):
        self.model = model
        self.system = system
        self._loop = loop if loop is not None else ChatLoop()
        self._allow = allow
        self._lock = Lock()
        self._storage_failed = False
        self.max_steps = max_steps
        self._tools = EventHost._freeze(Contribution(tools=tuple(tools))).tools
        if len({t.name for t in self._tools}) != len(self._tools):
            raise AgentError("Duplicate tool")
        if any(t.execution.release_model or t.accepts_tool_calls for t in self._tools):
            raise AgentError("Model release and nested calls are unsupported")
        self._state = dict(session_id=uuid4().hex, turn_id=0, context_epoch=0,
                           history=[], pending=None)
        self._storage = resolve_storage(storage)
        if self._storage is not None:
            snapshot = self._storage.load()
            if snapshot is not None:
                self._restore(snapshot)

    @property
    def state(self):
        return deepcopy(self._state)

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
        if (not isinstance(state, dict) or state.keys() != self._state.keys()
                or not isinstance(state["session_id"], str) or not state["session_id"]
                or any(type(state[k]) is not int or state[k] < 0 for k in ("turn_id", "context_epoch"))
                or not isinstance(state["history"], list)):
            raise AgentError("Invalid session snapshot")
        if state["pending"] is not None:
            raise AgentError("Uncertain action, refusing to resume")
        first = state["turn_id"] - len(state["history"]) + 1
        if first < 1:
            raise AgentError("Invalid session cursor")
        for number, record in enumerate(state["history"], first):
            if (not isinstance(record, dict) or record.get("turn_id") != number
                    or not isinstance(record.get("messages"), list)
                    or any(not isinstance(m, dict) or m.get("role") not in ("assistant", "user")
                           or not isinstance(m.get("content"), str) for m in record["messages"])):
                raise AgentError("Invalid session history")
        self._state = state

    def _enter(self):
        if not self._lock.acquire(blocking=False):
            raise AgentError("Agent is busy")
        if self._storage_failed or self._state["pending"]:
            self._lock.release()
            raise AgentError("Uncertain action or storage failure, inspect before continuing")

    def _publish(self, state, boundary, turn=None):
        if self._storage is not None:
            # A failed write may have reached disk. Block further operations.
            self._storage_failed = True
            self._storage.save(deepcopy(state), boundary, deepcopy(turn))
            self._storage_failed = False
        self._state = state

    def reset_context(self):
        self._enter()
        try:
            self._publish(dict(self._state, history=[],
                               context_epoch=self._state["context_epoch"] + 1), "context_reset")
        finally:
            self._lock.release()

    def _generate(self, decision, incoming):
        state = self._state
        view = None
        options = {}
        instructions = [self.system, decision.instruction]
        if decision.structured:
            view = TurnView((), (), self._tools, None)
            options["response_format"] = view.response_format()
            instructions.extend(f"{t.name}: {t.description}" for t in view.tools)
        system = "\n\n".join(filter(None, instructions))
        messages = [{"role": "system", "content": system}] if system else []
        for record in state["history"]:
            messages.extend(record["messages"])
        messages.extend(incoming)
        response = self.model.worker_completion(deepcopy(messages), **options)
        if response.finish_reason == "length" or response.tool_calls or not response.content.strip():
            raise AgentError("Incomplete or unsupported model response")
        return response, view

    def _invoke(self, view, action, response):
        if view is None or type(action) is not dict:
            raise AgentError("Invocation requires a structured generation")
        tool = view.tool_for(action)
        Draft202012Validator(view.schema_for(tool)).validate(action)
        json.dumps(action, allow_nan=False)
        if self._allow is None or self._allow(deepcopy(action)) is not True:
            raise AgentError("Tool not permitted: " + tool.name)
        state = self._state
        ctx = InvocationContext(state["session_id"], state["turn_id"] + 1,
                                state["context_epoch"], asdict(response))
        self._publish(dict(state, pending=deepcopy(action)), "before_action")
        outcome = view.invoke(action, ctx)
        if not isinstance(outcome, Outcome) or type(outcome.result) is not dict or outcome.observations:
            raise AgentError("Expected a JSON-only Outcome")
        validate_controls(outcome.controls)
        if any(c.kind != "stop" or not c.finished for c in outcome.controls):
            raise AgentError("Only task completion is supported")
        return Result(outcome.result, bool(outcome.controls),
                      outcome.controls[0].reason if outcome.controls else "")

    def _commit(self, messages, response=None, action=None, result=None):
        state = self._state
        number = state["turn_id"] + 1
        turn = dict(turn_id=number, context_epoch=state["context_epoch"],
                    response=asdict(response) if response else None, action=action,
                    result=asdict(result) if result else None)
        history = state["history"] + [dict(turn_id=number, messages=messages)]
        self._publish(dict(state, history=history, turn_id=number, pending=None),
                      "turn_completed", turn)

    def chat(self, text):
        if not text.strip():
            raise ValueError("Empty message")
        self._enter()
        try:
            return self._drive(text)
        finally:
            self._lock.release()

    def _drive(self, text):
        event = Message(text)
        incoming = [{"role": "user", "content": text}]
        response = view = None
        for _ in range(self.max_steps):
            decision = self._loop.step(deepcopy(event))
            if isinstance(decision, Reply):
                self._commit(incoming + [{"role": "assistant", "content": decision.text}], response)
                return decision.text
            if isinstance(decision, Generate) and response is None:
                response, view = self._generate(decision, incoming)
                event = Generated(response.content)
            elif isinstance(decision, Invoke) and response is not None:
                event = self._invoke(view, decision.action, response)
                messages = incoming + [
                    {"role": "assistant", "content": response.content},
                    {"role": "user", "content": "RESULT:\n" + json.dumps(
                        event.value, ensure_ascii=False, allow_nan=False)},
                ]
                self._commit(messages, response, decision.action, event)
                incoming = []
                response = view = None
            else:
                raise AgentError("Invalid loop transition")
        raise AgentError("Loop step limit reached")
