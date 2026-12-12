"""Tool declarations, validation and dispatch for the PavDesk runtime."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
from typing import Callable, Literal

from jsonschema import Draft202012Validator

from .types import AgentError


@dataclass(frozen=True)
class Control:
    """A requested transition, executed only by the kernel at a safe boundary."""
    kind: Literal['reset', 'interrupt', 'stop', 'pause']
    reason: str
    finished: bool = False


@dataclass(frozen=True)
class Observation:
    """Owned model observation; next_request is consumed only when actually visible."""
    text: str = ''
    image: str = ''  # embedded data:image/png|jpeg;base64; never a host path or URL
    lifetime: Literal['next_request', 'until_replaced', 'history'] = 'next_request'

    def parts(self):
        parts = []
        if self.text:
            parts.append({'type': 'text', 'text': self.text})
        if self.image:
            parts.append({'type': 'image_url', 'image_url': {'url': self.image}})
        return parts


@dataclass(frozen=True)
class InvocationContext:
    session_id: str
    turn_id: int
    context_epoch: int
    response: dict
    call_tool: Callable[[dict], dict] | None = None
    should_cancel: Callable[[], bool] | None = None


@dataclass(frozen=True)
class ExecutionPolicy:
    release_model: bool = False
    restore_guard: Callable[[], None] | None = None


@dataclass(frozen=True)
class Outcome:
    result: dict
    controls: tuple[Control, ...] = ()
    observations: tuple[Observation, ...] = ()


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    arguments: dict
    invoke: Callable[[dict, InvocationContext], Outcome]
    execution: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    programmatic: bool = False
    accepts_tool_calls: bool = False


def validate_controls(controls, *, interrupt_allowed=False):
    if type(controls) is not tuple:
        raise AgentError('controls must be a tuple')
    for control in controls:
        if (not isinstance(control, Control) or control.kind not in ('reset', 'interrupt', 'stop', 'pause')
                or type(control.reason) is not str or not control.reason.strip()
                or type(control.finished) is not bool
                or (control.finished and control.kind != 'stop')
                or (control.kind == 'interrupt' and not interrupt_allowed)):
            raise AgentError('invalid control request at this boundary')
    if sum(c.kind in ('stop', 'pause') for c in controls) > 1:
        raise AgentError('conflicting terminal controls')


def freeze_tools(declarations):
    """Validate schemas once and detach them from the caller."""
    tools = []
    for tool in declarations:
        if (not isinstance(tool, Tool) or not isinstance(tool.name, str) or not tool.name.isidentifier() or not callable(tool.invoke)
                or type(tool.description) is not str or not tool.description.strip() or type(tool.arguments) is not dict or tool.arguments.get('type') != 'object'
                or tool.arguments.get('additionalProperties') is not False
                or 'action' in tool.arguments.get('properties', {})):
            raise AgentError('invalid function declaration')
        if (not isinstance(tool.execution, ExecutionPolicy)
                or type(tool.execution.release_model) is not bool
                or (tool.execution.restore_guard is not None and not callable(tool.execution.restore_guard))
                or (tool.execution.restore_guard is not None and not tool.execution.release_model)):
            raise AgentError('invalid execution policy')
        if type(tool.programmatic) is not bool or type(tool.accepts_tool_calls) is not bool:
            raise AgentError('invalid programmatic tool policy')
        Draft202012Validator.check_schema(tool.arguments)
        tools.append(Tool(tool.name, tool.description, copy.deepcopy(tool.arguments), tool.invoke, tool.execution,
                          tool.programmatic, tool.accepts_tool_calls))
    return tuple(tools)


@dataclass(frozen=True)
class TurnView:
    tools: tuple[Tool, ...]
    system_instructions: tuple[str, ...] = ()
    prefix: tuple[dict, ...] = ()
    messages: tuple[dict, ...] = ()

    def augment(self, messages):
        start = int(bool(messages) and messages[0]["role"] == "system")
        return [*messages[:start], *self.prefix, *messages[start:], *self.messages]

    @staticmethod
    def schema_for(tool):
        args = tool.arguments
        return {'type': 'object', 'description': tool.description, 'properties': {
            'action': {'const': tool.name}, **copy.deepcopy(args.get('properties', {}))},
            'required': ['action', *args.get('required', [])], 'additionalProperties': False}

    def response_format(self):
        branches = [self.schema_for(tool) for tool in self.tools]
        if not branches:
            raise AgentError('no callable functions in this turn; module constraints cannot make progress')
        schema = branches[0] if len(branches) == 1 else {'anyOf': branches}
        return {'type': 'json_schema', 'json_schema': {
            'name': 'worker_action', 'strict': True, 'schema': schema}}

    def tool_for(self, action):
        for tool in self.tools:
            if action.get('action') == tool.name:
                return tool
        raise AgentError('function is unavailable in this turn: ' + str(action.get('action')))

    def invoke(self, action, context):
        # Dispatch against precisely the descriptions used for THIS model request.
        json.dumps(action, allow_nan=False)
        for tool in self.tools:
            if action.get('action') == tool.name:
                Draft202012Validator(self.schema_for(tool)).validate(action)
                return tool.invoke(copy.deepcopy({k: v for k, v in action.items() if k != 'action'}),
                                   copy.deepcopy(context))
        raise AgentError('function is unavailable in this turn: ' + str(action.get('action')))


def declare(name, description, properties, required, invoke, *, execution=None, programmatic=False, accepts_tool_calls=False):
    arguments = {'type': 'object', 'properties': properties, 'required': list(required),
                 'additionalProperties': False}
    return Tool(name, description, arguments, invoke, programmatic=programmatic, accepts_tool_calls=accepts_tool_calls,
                **({'execution': execution} if execution else {}))


TEXT = {'type': 'string', 'minLength': 1}


def finish_tool():
    """Finish one task without closing the conversation."""
    def finish(args, context):
        summary = args["summary"].strip()
        if not summary:
            return Outcome({"error": "summary must not be blank"})
        return Outcome({"status": "finished", "summary": summary},
                       controls=(Control("stop", summary, finished=True),))

    return declare("finish", "Call when done to finish the task and report what was done and verified.",
                   {"summary": TEXT}, ("summary",), finish)
