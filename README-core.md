# Pavlusha Core · prototype

Run these commands from the PavDesk directory. By default, the launcher uses the neighboring Pavlusha 0.12.0 checkout and its Python environment.

```bash
./run-core.sh
./run-core.sh test
```

The first command runs a single agent with scripted model responses. The `count` tool runs locally. The second command runs the tests. Neither command needs a model server.

To use a different installation, set `PAVLUSHA_SRC` to the Pavlusha source directory and `PAVLUSHA_PYTHON` to the Python interpreter with Pavlusha’s dependencies installed.

## Chat with a model

Start a compatible model server, then supply its base URL and model name. For example, to use NInfer with the values in `MODEL_URL` and `MODEL_NAME`, run

```bash
./run-core.sh --backend ninfer --url "$MODEL_URL" --model "$MODEL_NAME"
```

The URL must include `/v1`. If the server requires an API key, set `PAVDESK_API_KEY`. Live chat uses the text-only `ChatLoop`. Type `/exit` to quit or `/reset` to clear the working context and start a new context epoch.

By default, the agent keeps the conversation in memory. To resume it later, pass `--storage DIR`. The agent writes session data to `DIR/pavdesk-v1`. **Model responses and tool results are stored in plain text.** Resetting the context keeps the archived history. Use a separate private directory for each conversation and only one process per directory.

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

The [demo](pavlusha_core/__main__.py) shows how to register Pavlusha’s built-in `Finish` tool. Supply tools explicitly. The agent denies tool calls by default unless an `allow` callback approves them. Register only trusted Python handlers and loops.

## Current limitations

- The prototype runs synchronously. Call `reset_context()` between messages. The default limit is 32 decisions per message. Background scheduling, generation cancellation, and automatic context window management are unavailable.
- The prototype uses Pavlusha’s `Session`, `TurnView`, and related types. It validates tool declarations with the internal `EventHost._freeze` method. Rerun the tests after upgrading Pavlusha. The agent does not import existing task directories.
- Tools can return simple JSON results and signal task completion. Nested calls, model unloading, observations, and full Pavlusha module support are unavailable. If a tool raises an exception, `pending` blocks further execution. Check whether the operation took effect before starting another session.
- Restoring history does not resume a loop midway through an operation. The agent sends the working history to the configured model server.
