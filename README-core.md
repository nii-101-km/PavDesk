# PavDesk · Pavlusha Core prototype

PavDesk runs independently with Python 3.10 or later. The only direct runtime dependency is `jsonschema`. The demo and tests run offline. Live chat needs a separately running model server.

## Install

From the PavDesk checkout, create an isolated environment and install the project.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
```

With uv, use `uv venv .venv` and `uv pip install --python .venv/bin/python .` instead.

Run `.venv/bin/pavdesk` for the installed demo. The launcher below runs the current checkout using `.venv/bin/python`. Set `PAVDESK_PYTHON` to an absolute interpreter path to override it.

```bash
./run-core.sh
./run-core.sh test
```

The first command runs a single agent with scripted model responses. The `count` tool runs locally. The second command runs the tests. Neither command needs a model server.

## Chat with a model

If NInfer is already serving `qwen4-35b-a3b` at `http://127.0.0.1:8080/v1`, run `./run-core.sh qwen4`. This shortcut connects to the running server through the bundled NInfer adapter. It does not start or stop the server. No tools or session storage are enabled by default.

Start a compatible model server, then supply its base URL and model name. For example, to use NInfer with the values in `MODEL_URL` and `MODEL_NAME`, run

```bash
./run-core.sh --backend ninfer --url "$MODEL_URL" --model "$MODEL_NAME"
```

The URL must include `/v1`. If the server requires an API key, set `PAVDESK_API_KEY`. Live chat uses the text-only `ChatLoop`. Type `/exit` to quit or `/reset` to clear the working context and start a new context epoch.

By default, the agent keeps the conversation in memory. To resume it later, pass `--storage DIR`. The agent writes session data to `DIR/pavdesk-v1`. **Model responses and tool results are stored in plain text.** Resetting the context keeps the archived history. Use a separate private directory for each conversation and only one process per directory.

## Working context

The loop chooses the next operation. The [context module](pavlusha_core/context.py) owns the working history and builds the messages for each generation. Choose a policy independently of the loop.

| CLI | Python | What the next request can see |
|---|---|---|
| `--context chat` (default) | `Agent(model)` | User messages, replies, tool actions and results |
| `--context full` | `Agent(model, context=FullContext)` | The same messages plus prior assistant reasoning for a backend that supports `reasoning_content` |
| `--context none` | `Agent(model, context=None)` | Only the current call to `chat()`, including intermediate tool results |

For example, run `./run-core.sh qwen4 --context full`. Longer prompts can consume more of the context window. The server decides whether to reuse cached tokens. Resetting the working history does not physically erase the server cache.

Pass a context class from `pavlusha_core` so each agent gets a fresh instance. Implement the `Context` protocol for a custom policy. The runtime calls `build` with instructions and any new user input. It delivers a detached `CompletedTurn` to `record` after a successful reply or tool operation. The event includes the original provider response with usage fields, the action and result if present, and the reply if present. A local reply can have no model response. Failed generations do not enter working history. The context has no handle to the loop, tools, or model.

The `chat` and `full` policies keep full responses in snapshots, including reasoning when provided. Only `full` sends prior reasoning back to the model. Old message-only records still load without reconstructing missing reasoning. The `none` policy clears transient messages at the end of each request and refuses to replace a nonempty saved history. **Session logging is independent of context selection.** Even with `none`, enabling storage writes completed turns to the journal. Omit `--storage` to avoid PavDesk session files.

## Session storage

To save and restore a session automatically, pass a storage module when creating the agent.

```python
from pavlusha_core import Agent
from pavdesk_storage import JsonStorage

agent = Agent(model, storage=JsonStorage("./data"))
```

The shorthand `Agent(model, storage="./data")` and the CLI option `--storage` use the same module. The files retain the `pavdesk-v1` format and Pavlusha’s internal metadata. The state API exposes `session_id`, `turn_id`, `context_epoch`, `history`, and `pending`.

To transfer a trusted snapshot between turns, import it into a fresh agent without storage.

```python
snapshot = agent.export_state()
other = Agent(model)
other.import_state(snapshot)
```

Configure the model, settings, loop, and tools separately.

Custom storage modules implement [SessionStorage](pavlusha_core/storage.py). The `load()` method returns a snapshot or `None`. The agent calls `save(state, boundary, turn)` with a copy of the state before an action, after a turn, and on context reset. Only the call after a turn includes journal details in `turn`.

If a write fails, the agent blocks further operations. Inspect the stored state before resuming with a new instance. If the write fails before an action, the tool never runs.

## One loop per agent

Choose the loop when you create the agent. It stays fixed for the lifetime of that instance. The `set_loop` method has been removed. For a different role, create a separate agent with its own context and, if you enable storage, its own directory.

The [demo](pavlusha_core/__main__.py) uses `TaskLoop` with the `count` and `finish` tools. The default `ChatLoop` handles text only.

## Add a loop

Each call to `step` in [loops.py](pavlusha_core/loops.py) receives one event and returns one operation. [Agent](pavlusha_core/agent.py) executes that operation. To define custom behavior, supply an object with a `step` method.

```python
from pavlusha_core import Agent, Reply

class LocalLoop:
    def step(self, event):
        return Reply(event.text.upper())

agent = Agent(None, loop=LocalLoop())
assert agent.chat("hello") == "HELLO"
```

A text conversation follows `Message → Generate → Generated → Reply`. A tool call follows `Generate(structured=True) → Generated → Invoke → Result`. After a `Result`, the loop can request another generation or reply.

The [demo](pavlusha_core/__main__.py) shows how to register the bundled `finish_tool()`. Supply tools explicitly. Register only trusted Python handlers and loops.

## Tool permissions

The [permissions module](pavlusha_core/permissions.py) defaults to `deny_all`. Registering a tool makes it available to the model. Execution requires separate approval, including for `finish` in a task loop.

```python
from pavlusha_core import Agent, AllowTools, TaskLoop

agent = Agent(model, loop=TaskLoop(), tools=[count, finish],
              policy=AllowTools("count", "finish"))
```

`AllowTools` checks names only. Use `allow_all` to permit every registered tool, or supply a synchronous callable to inspect individual arguments or ask for confirmation. The existing `allow=` keyword remains an alias for `policy=`. Supply only one.

The runtime validates each action, passes a detached copy to the policy, and requires exactly `True` before recording a pending action or invoking the tool. A denial raises `AgentError`. A policy exception propagates without running the tool. Policies are configured per agent and are never restored from session data. They only govern calls through the dispatcher and provide no operating system isolation.

## Current limitations

- The prototype runs synchronously. Call `reset_context()` between messages. The default limit is 32 decisions per message. Background scheduling, generation cancellation, and automatic context window management are unavailable.
- The runtime accepts PavDesk sessions. Import tools from `pavlusha_core.tools`, providers from `pavlusha_core.adapters`, and `ModelBackend` from `pavlusha_core.model_backend`. External Pavlusha task directories and third-party extension objects are unsupported.
- Tools can return simple JSON results and signal task completion. Nested calls, model unloading, observations, and full Pavlusha module support are unavailable. If a tool raises an exception, `pending` blocks further execution. Check whether the operation took effect before starting another session.
- Restoring history does not resume a loop midway through an operation. The agent sends the working history to the configured model server.

## Source attribution

The provider contracts, HTTP and NInfer adapters, session journal, tool definitions and NInfer tests were adapted from Pavlusha 0.12.0, revision `d9f6b25d9b54a8f638c96d622567dc806aa9e50b`. The [original MIT notice](pavlusha_core/PAVLUSHA-LICENSE.txt) ships with the package. Changes to the upstream checkout do not affect this installation.
