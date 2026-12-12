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

## Local web chat

Start a compatible model server first. From this checkout run `./run-web.sh`, then open [PavDesk](http://127.0.0.1:8766/). With an installed wheel run `python -m pavdesk_web` in the same environment. Default settings use NInfer at `http://127.0.0.1:8080/v1`, model `qwen4-35b-a3b`, and chat context. Use `--port`, `--model`, `--url`, `--backend` or `--context` to override them. Stop the web server with Ctrl+C in its terminal. The model server runs independently.

The browser client and Python server are optional. Use **New conversation**, **Rename** and **Delete** in the left panel. Each tab selects a conversation independently. Tabs on the same conversation share its messages and context settings. Switching chats or closing a tab leaves generation running. Stop a running chat before deleting it. Deleting the last chat creates a new empty one. The server binds to loopback and checks the host, origin and a page token. Other local users can still access it. Use only on a trusted machine. The UI does not enable tools.

**By default the web server saves completed conversations, including model reasoning, in plain text** under `$XDG_DATA_HOME/pavdesk/conversations` (normally `~/.local/share/pavdesk/conversations`). Use `./run-web.sh --storage DIR` for a dedicated private directory or `./run-web.sh --memory` to skip disk storage. One server can open a directory at a time. Deleting a conversation removes its directory and journal. Drafts only survive switching within the current page. Stopped replies, failed requests, elapsed times and the last prompt preview are not restored on restart.

- **Stop** requests cooperative cancellation. The adapter checks incoming stream lines. A blocked connection may take longer, and a remote server may continue computing. A stopped response stays visible but is excluded from subsequent prompts.
- **Inspector** shows the last prompt size, available token counts and elapsed time. The percentage uses the last input token count and the backend's reported capacity. A dash means unavailable. This is not a KV cache hit rate.
- **View last prompt** shows messages at the adapter boundary. The adapter and server may further transform them. Reasoning reported by the model is visible in expandable sections.
- **Reset context** marks a boundary in the transcript across tabs. Earlier messages stay visible in the conversation. All modes exclude them from future prompts. Changing context mode affects the next request in this conversation across all tabs and keeps the conversation. **No history** hides prior turns from the model while active. Returning to Chat or Full includes turns made in that mode since the last reset.

The public Python API is `agent.chat(text, on_event=observer, should_cancel=predicate)`. Both callbacks are optional. The observer receives `(kind, data)` synchronously for request messages, reasoning and content fragments, and usage. Keep observers fast. Cancellation raises `WorkerStreamInterrupted`. The original non-streaming CLI does not depend on the web package.

## Conversations

The [conversations package](pavdesk_conversations/manager.py) works without HTTP or a browser. Each conversation owns an agent, worker state, context mode and history. Agents share the model backend. Use a backend that supports concurrent requests when generating in multiple chats.

```python
from pavdesk_conversations import Conversations

with Conversations(model, storage="./chats") as chats:
    first = chats.list()[0]["id"]
    chats.rename(first, "Notes")
    second = chats.create("Research")
    chats.command(second, "mode", {"mode": "full"})
    chats.command(second, "chat", {"text": "What is a pulsar?"})
    state = chats.snapshot(second)
    while state["busy"]:
        state = chats.snapshot(second, after=state["version"], revision=state["revision"])
    print(state["turns"][-1])
```

Omit `storage` for an in-memory collection. The manager starts with one empty conversation if the directory is new. It restores saved chats at startup, including their reset boundaries and modes. The launch mode applies to new chats. The launch model applies to all chats, including restored ones. Each directory contains `conversation.json` and a separate `pavdesk-v1` session. Closing the manager requests cancellation and waits for active workers before releasing the directory lock.

## Chat with a model

If NInfer is already serving `qwen4-35b-a3b` at `http://127.0.0.1:8080/v1`, run `./run-core.sh qwen4`. This shortcut connects to the running server through the bundled NInfer adapter. It does not start or stop the server. No tools or session storage are enabled by default.

Start a compatible model server, then supply its base URL and model name. For example, to use NInfer with the values in `MODEL_URL` and `MODEL_NAME`, run

```bash
./run-core.sh --backend ninfer --url "$MODEL_URL" --model "$MODEL_NAME"
```

The URL must include `/v1`. If the server requires an API key, set `PAVDESK_API_KEY`. Live chat uses the text-only `ChatLoop`. Type `/exit` to quit or `/reset` to clear the working context and start a new context epoch.

By default, the agent keeps the conversation in memory. To resume it later, pass `--storage DIR`. The agent writes session data to `DIR/pavdesk-v1`. **Model responses and tool results are stored in plain text.** Resetting the context keeps the archived history. Use a separate private directory for each conversation and only one process per directory.

## History and working context

The loop chooses the next operation. The [history module](pavlusha_core/history.py) records completed turns in memory. The [context module](pavlusha_core/context.py) selects and formats those records for each generation. The optional storage module persists snapshots and journal entries.

```python
from pavlusha_core import Agent, ChatContext, FullContext

agent = Agent(model)
agent.chat("The project is called Cedar.")
agent.set_context(None)
agent.chat("The color is blue.")  # This request omits the first exchange.
agent.set_context(FullContext)
agent.chat("What are the project name and color?")
agent.set_context(ChatContext)
turns = agent.read_history(after=1)  # Detached records with turn_id > 1
```

Switch modes between requests. The session ID, history, epoch, loop and permissions stay unchanged. A busy agent rejects mode changes. The selected policy belongs to the running agent and is configured separately when restoring a saved session.

| CLI | Python | What the next request can see |
|---|---|---|
| `--context chat` (default) | `Agent(model)` | User messages, replies, tool actions and results |
| `--context full` | `Agent(model, context=FullContext)` | The same messages plus prior assistant reasoning for a backend that supports `reasoning_content` |
| `--context none` | `Agent(model, context=None)` | Only the current call to `chat()`, including intermediate tool results |

For example, run `./run-core.sh qwen4 --context full`. Longer prompts can consume more of the context window. The server decides whether to reuse cached tokens. Resetting the context does not physically erase the server cache.

The default `MemoryHistory` implements `History`. Pass a class with `Agent(model, history=MyHistory)` for a different implementation. The runtime delivers a detached `CompletedTurn` to `record` after a successful reply or tool operation. Records include the original provider response with usage fields, action and result if present, and any local reply. A local reply can have no model response. Failed generations do not enter history.

Custom context policies implement only `build(instructions, user, read, request_start)`. Use `read(0)` for all turns in the active epoch or `read(request_start)` for intermediate tool rounds in this call. The reader returns detached copies. History classes implement record, snapshot and restore. Resetting context creates a fresh policy instance and leaves the history instance intact.

**No history is a prompt setting, not a privacy mode.** All three modes retain completed turns, including reasoning when provided. Only `full` sends prior reasoning to the model. Old message-only records still load without reconstructing missing reasoning. Calling `agent.reset_context()` sets `context_start` to the last completed turn ID. `agent.read_history()` still returns all retained turns. Restoring a saved session preserves this boundary. With storage enabled the journal and archived history remain on disk.

## Session storage

To save and restore a session automatically, pass a storage module when creating the agent.

```python
from pavlusha_core import Agent
from pavdesk_storage import JsonStorage

agent = Agent(model, storage=JsonStorage("./data"))
```

The shorthand `Agent(model, storage="./data")` and the CLI option `--storage` use the same module. The files retain the `pavdesk-v1` format and Pavlusha’s internal metadata. The state API exposes `session_id`, `turn_id`, `context_epoch`, `context_start`, `history`, and `pending`.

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

- The prototype runs synchronously. Call `reset_context()` between messages. The default limit is 32 decisions per message. Background scheduling and automatic context window management are unavailable. The web server runs synchronous calls on a worker thread.
- The runtime accepts PavDesk sessions. Import tools from `pavlusha_core.tools`, providers from `pavlusha_core.adapters`, and `ModelBackend` from `pavlusha_core.model_backend`. External Pavlusha task directories and third-party extension objects are unsupported.
- Tools can return simple JSON results and signal task completion. Nested calls, model unloading, observations, and full Pavlusha module support are unavailable. If a tool raises an exception, `pending` blocks further execution. Check whether the operation took effect before starting another session.
- Restoring history does not resume a loop midway through an operation. The agent sends the selected projection to the configured model server.

## Source attribution

The local web launcher checks, stream callbacks, provider contracts, HTTP and NInfer adapters, session journal, tool definitions and NInfer tests were adapted from Pavlusha 0.12.0, revision `d9f6b25d9b54a8f638c96d622567dc806aa9e50b`. The [original MIT notice](pavlusha_core/PAVLUSHA-LICENSE.txt) ships with the package. Changes to the upstream checkout do not affect this installation.
