# PavDesk · Pavlusha Core prototype

PavDesk runs independently with Python 3.10 or later. The core requires `jsonschema`. The optional CDP adapter uses `websocket-client`. The demo and tests run offline. Live chat needs a separately running model server.

## Using the core independently

Copy the [pavlusha_core](pavlusha_core/) directory, including its license, into a Python 3.10+ project. Install `jsonschema>=4.18,<5`. The core uses only the standard library and this dependency. The agent calls [ModelBackend.worker_completion](pavlusha_core/model_backend.py). A simple backend can run entirely in memory.

```python
from pavlusha_core import Agent
from pavlusha_core.types import ProviderTurn

class Echo:
    def worker_completion(self, messages, **options):
        return ProviderTurn(messages[-1]["content"], "", "stop")

agent = Agent(Echo())
assert agent.chat("Hello") == "Hello"
```

PavDesk supplies the [CLI](pavdesk_cli.py), [model adapters](pavdesk_adapters/), [disk storage](pavdesk_storage/) and tool modules. The [boundary tests](tests/test_core_boundary.py) check imports and run a copied core in an isolated interpreter.

### Migrating existing code

- Import `ChatProvider` and `NInferAdapter` from `pavdesk_adapters` instead of `pavlusha_core.adapters`.
- Pass `storage=JsonStorage(directory)` to `Agent` where code previously passed a directory. Import `JsonStorage` from `pavdesk_storage`. Existing session files need no conversion.
- Use `python -m pavdesk_cli` in place of `python -m pavlusha_core`. The `pavdesk` command, `./run-core.sh` and `./run-web.sh` keep their existing options.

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

The browser client and Python server are optional. Use **New conversation**, **Rename** and **Delete** in the left panel. Each tab selects a conversation independently. Tabs on the same conversation share its messages and context settings. Switching chats or closing a tab leaves generation running. Stop a running chat before deleting it. Deleting the last chat creates a new empty one. The server binds to loopback and checks the host, origin and a page token. Other local users can still access it. Use only on a trusted machine. Quick-start chats use text replies. Configured tasks support the built-in tools described below.

**By default the web server saves completed conversations, including model reasoning, in plain text** under `$XDG_DATA_HOME/pavdesk/conversations` (normally `~/.local/share/pavdesk/conversations`). Use `./run-web.sh --storage DIR` for a dedicated private directory or `./run-web.sh --memory` to skip disk storage. One server can open a directory at a time. Deleting a conversation removes its directory and journal. Drafts only survive switching within the current page. Stopped replies, failed requests, elapsed times and the last prompt preview are not restored on restart.

- **Stop** requests cooperative cancellation. The adapter checks incoming stream lines. A blocked connection may take longer, and a remote server may continue computing. A stopped response stays visible but is excluded from subsequent prompts.
- **Inspector** shows the last prompt size, available token counts and elapsed time. The percentage uses the last input token count and the backend's reported capacity. A dash means unavailable. This is not a KV cache hit rate.
- **View last prompt** shows messages at the adapter boundary. The adapter and server may further transform them. Reasoning reported by the model is visible in expandable sections.
- **Reset context** in an ordinary conversation marks a boundary in the transcript across tabs. Earlier messages stay visible in the conversation. All modes exclude them from future prompts. Changing context mode affects the next request in this conversation across all tabs and keeps the conversation. **No history** hides prior turns from the model while active. Returning to Chat or Full includes turns made in that mode since the last reset.

The public Python API is `agent.chat(text, on_event=observer, should_cancel=predicate)`. Both callbacks are optional. The observer receives `(kind, data)` synchronously for request messages, reasoning and content fragments, usage and committed tool actions (`action_completed` carries the action name, a copy of the call and a detached result). Keep observers fast. Cancellation raises `WorkerStreamInterrupted`. The original non-streaming CLI does not depend on the web package.

## Security

Open **Security** in the sidebar to restrict tool groups across existing and future chats. Tool groups start enabled to preserve existing permissions. Network access starts off for both agents. Turning a group back on restores only the access allowed by the launch settings and each chat's profile. Save while foreground chats are idle. Settings live in `security.json` in the conversation storage directory. With `--memory` they last until shutdown.

- **Pavlusha** controls workspace tools (including commands, GUI and Android), browser tools and memory lookup. Use **Configure Pavlusha** to grant individual tools for a new conversation. A blocked tool stays in the saved profile but is unavailable for direct and nested calls.
- **MetaPavlusha** controls history listing and search, note changes and core publication in the system chat. The agent can still read notes, cores and activity. To pause background history processing and private memory updates, use **Memory maintenance → Pause all**.

Tool switches do not stop running jobs, remove saved data or disable automatic prompt contributions such as Project Map and pinned cores.

### Sandbox · Bubblewrap

Open **Security → Pavlusha** or **Security → MetaPavlusha**, then expand **Sandbox · Resource access**. Each agent has its own **Network** switch for both the internet and local services, including services on this computer. A network-enabled tool can send data to other machines. The switch leaves the configured model connection and the browser diagnostics adapter alone.

For web access without command execution, enable **Network** and grant only `web_get` among the external tools. For an ordinary chat, select **Web GET** and allow `web_get` in **Configure Pavlusha**. For the system chat, select `web_get` in **Configure MetaPavlusha → Optional chat tools**. This works without a workspace. Web GET makes one HTTP(S) GET request in a separate sandbox, without browser cookies, automatic redirects or workspace mounts. It returns up to 16,000 bytes of text. Treat responses as untrusted.

Start with `--workdir DIR` to configure folders and command execution. MetaPavlusha starts with no visible folders, programs, GPU or devices. Its optional tools start disabled and apply only to foreground requests. Background maintenance keeps its single action. Ordinary chats retain their existing workspace defaults. Without a workspace, network preferences are saved separately.

Rules belong to the current workspace and storage directory. A different or recreated workspace starts with the defaults. The base Linux sandbox stays active in every mode. There is no fallback to unrestricted host commands.

| Folder isolation | What a new workspace command sees |
|---|---|
| Whole workspace · read and write | The launch directory at `/work`. Tools that request a read-only mount still get one. This is the ordinary chat default. |
| Whole workspace · read only | All project files, mounted read-only. |
| Selected folders only | Enter existing relative paths such as `docs` under **Read only** and `src` under **Read and write**, one per line. Both lists empty gives an empty read-only workspace. |

A selected directory includes its descendants. Select narrower subfolders to exclude private siblings. Up to 64 disjoint directories are supported. Symbolic links in the selected paths, absolute paths and dot segments are rejected. The launcher opens each component without following links and passes directory descriptors to Bubblewrap (`--bind-fd` and `--ro-bind-fd`). Missing directories or unsupported mounts fail closed. Keep sensitive data, linked copies and host service sockets outside exposed trees. The sandbox also provides system runtimes, read-only system files, a private temporary directory and the resources required by the selected tool.

- **Run programs** controls command tools such as Shell, GPU Shell, Device Shell, process launch and Python execution. A shell can access everything mounted in its sandbox even when individual file tools are off.
- **Network** shares the host network with authorized Shell, GPU Shell and Device Shell calls. Processes, GUI and the Python execution sandbox retain their private networks. The switch also gates Dexter, Expert, browser JavaScript and networked Android actions. Android requires full workspace access and its own launch permissions.
- **GPU Shell** requires a GPU chosen with `--gpu-uuid`, **Run programs** and the `shell_gpu` tool.
- **Devices** lists paths supplied at startup, for example `--device /dev/video0`. Repeat the flag for additional devices. Supported paths are `/dev/videoN`, `/dev/ttyUSBN`, `/dev/ttyACMN` and `/dev/kvm`. Select a device, enable **Run programs** and grant `device_shell`. Each command gets one selected device. Access follows the device path, which can refer to different hardware after reconnecting.

Changes apply to new commands. Restart PavDesk to dispose of existing processes and GUI sessions before relying on tighter rules. Earlier outputs and Project Map data may still appear in context. Use a fresh chat for a clean start. Browser integrations, the model server, trusted Python extensions and the PavDesk process itself are outside the workspace sandbox.

### MetaPavlusha isolation

The web launcher uses a separate Bubblewrap worker for each system chat request and sleep pass. It needs Linux, `/usr/bin/bwrap`, working user namespaces and `/usr/bin/python3`. The worker runs the task loop and builds the chat context. It has a private network namespace, no workspace or database mounts and no API credentials. PavDesk exchanges JSON with it, calls the configured model, checks tool schemas and permissions, runs approved tools and saves completed steps. The worker receives selected text, including tool results, so the history and memory permissions still matter. Failure to launch the worker stops the request. The Python API defaults to in-process execution. Pass `isolate_meta=True` to `Conversations` to enable the same isolation.

## Configure Pavlusha

Choose **Configure Pavlusha** in the sidebar to prepare a new conversation. Start from the launch defaults, a configured conversation or a saved template. The **New conversation** shortcut keeps the original launch settings and optional trusted `--modules` manifest.

1. Choose the backend, model, base URL, temperature, output limit and context mode. Enter an optional system prompt.
2. Select **Chat** for text or **Task** for structured actions. **Guidance** adds instructions in either mode. Choose **Finish** or **Project State** and grant **Allow finish** for a task. Enable **Count** and **Allow count** for character counting. An enabled tool without permission appears in the schema but the runtime rejects its execution.
3. Review the first system prompt, character count, available actions, permissions and response schema. Preview uses the actual request builder offline. It cannot verify server availability or measure tokenizer-specific usage.
4. Choose **Start conversation** or enter a name and **Save template**. Select a saved template to update or delete it. Changing a template leaves existing conversations unchanged.

Profiles use a fixed catalog of built-in modules. The browser cannot supply Python import paths. Use a loopback model URL or the exact server URL passed at launch. Only that launch URL receives the configured `PAVDESK_API_KEY`. If you change a remote launch URL, previously configured chats for the old remote server remain readable. Restart with the original URL to continue them.

Templates live in `templates.json` in the storage directory. Each configured conversation keeps a copy of its settings in `conversation.json`. These files contain plain text, including prompts and permissions. Keep secrets out of profile fields. The application does not put the environment API key into profiles. With `--memory`, templates and conversations last only until shutdown.

Task conversations show the final summary. Completed tool steps stay in model history even when a later step stops. The inspector shows the most recent request. Capacity is unavailable when the profile uses a different model or server than the one checked at launch.

The [configuration package](pavdesk_config/__init__.py) also works independently of the web server.

```python
from pavdesk_config import build_agent, defaults, preview

profile = defaults()
profile.update(loop="task", modules={"count": {}, "finish": {}}, allow=["count", "finish"])
print(preview(profile)["system"])
agent = build_agent(profile)
```

## Working context and memory

In **Configure Pavlusha**, set independent token and turn warnings and limits under **Working context**. Zero disables a setting. Existing profiles start with all four settings disabled. A warning marks maintenance as due. Reaching either limit pauses the next generation, including intermediate tool rounds. Use **Reset context** to clear the counters. Earlier messages remain in the transcript. A paused task may have already changed files. Check its results before continuing.

A turn here means a committed model generation. A local final reply, cancelled generation or failed request does not increment the counter. Token checks use the last generation's reported prompt plus completion tokens, including system instructions. This is a retrospective measurement. A new message or tool result may exceed the threshold in a single request. Token checks are unavailable when usage is missing. Turn checks still apply.

The optional **Memory** module exposes three read-only tools in Task profiles. Grant each separately. Choose `global` or `conversation` for the current conversation only. Results can reach the model and saved tool history.

- `memory_list` lists direct children, defaulting to active root entries.
- `memory_search` searches titles and content using case-insensitive literal substrings. The default includes archives. Use `area` to select `active`, `archive` or `all`.
- `memory_read` reads up to 8,000 characters by ID with an optional character offset.

The [memory store](pavdesk_memory/store.py) starts empty. It uses `memory-v1.sqlite3` in the conversation storage directory or an in-memory database with `--memory`. A section can contain text and child entries. Archiving hides its entire subtree from active listings. Restoring a section preserves any separately archived children. Editing and reverting append revisions. Deleting a conversation removes its private revisions, core and processing cursor while retaining global notes.

### MetaPavlusha

To enable the pinned system conversation, start a loopback model server with structured output support and run the following command. Open the private launch link printed by the server.

```bash
./run-web.sh --meta --meta-turn-threshold 30 --meta-turn-limit 50
```

All four optional settings default to zero. Use `--meta-token-threshold`, `--meta-token-limit`, `--meta-turn-threshold` and `--meta-turn-limit` independently of ordinary profiles. The system chat has its own agent, task loop, history and context. It stays available until shutdown. With `--meta` alone it runs only when prompted. Use `--sleep` for background maintenance.

The pinned system conversation has three views.

- **Chat** shows the current exchange and a compact status line with the active maintenance target and elapsed time. After a system context reset, **Chat archive** opens older exchanges and tool traces, newest first. Other conversations keep their own contexts. A configured hard limit or a model context overflow starts a new system chat after the current request. With sleep enabled, the worker must finish processing pending history first. With sleep disabled, the reset uses existing published cores without running maintenance. Check the archive for the final reply or an interrupted task. Only committed messages survive restart.
- **Activity** pages through completed maintenance, manual memory operations, system context resets and errors. Expand an entry for its details and available usage. MetaPavlusha can call `activity_read` to answer questions about its work. The log stays outside model prompts until requested. Earlier sleep reports appear after upgrading. Manual operation logging begins with this version.
- **Memory** is a read-only browser for the global, system and per-conversation scopes. Select a scope to inspect its latest published core and browse nested notes. Search matches literal text in titles and content, including archived descendants. The published version may differ from the version pinned in a running conversation.

- Ask MetaPavlusha to create, edit, move, link, archive or restore notes. It can inspect older versions, revert edits and soft-delete leaves. Ordinary profiles cannot grant themselves these tools. The system chat can optionally use Web GET, file and shell tools. Project Map and Project State remain unavailable.
- MetaPavlusha can list conversations, read committed messages and tool results, and search them by literal text. It can edit global notes, its own notes and notes for an individual conversation. Use **Activity** for a summary and expand **Operations** in archived exchanges for full tool calls and results. Completed changes survive a later interruption.
- **Privacy:** conversation titles, retrieved history, drafts and results can enter the system transcript. Deleting the source chat does not remove copies in the system transcript or shared notes. The transcript lives under `meta/` in the storage directory unless you use `--memory`. Disabling the system chat does not erase notes or published cores.
- Notes and published cores are separate. For example, ask “Read the global core, preserve its contents and publish an updated version adding my preference for short replies.” The agent can use `context_read`, `context_prepare`, `context_validate` and `context_commit`. Publication checks the base version and size again. One draft per scope stays in RAM until replaced, committed or shut down. The web launcher currently limits each published core to 2,048 UTF-8 bytes. The Python maintenance interface accepts a custom token counter.
- Local web conversations automatically receive nonempty global and individual cores as data immediately after system instructions, even without the Memory tools. This also applies in No history mode. MetaPavlusha receives the global core and its own individual core. Each conversation pins both versions at creation and again on context reset. The pins survive application restart. Remote profiles skip automatic core inclusion. Explicitly granted Memory tools can still send data to a remote model. Offline configuration preview excludes private memory content.

Select **MetaPavlusha → Configure MetaPavlusha** to adjust the system chat and background sleep independently. Both start at **Low**, 2,048 output tokens and 120 seconds per model call. **Off** sends `reasoning_effort=none`. **Server default** omits the field. Support and reasoning token accounting depend on the backend. The client checks elapsed time on each stream line and applies a socket timeout. A blocked read may delay cancellation.

The same dialog sets the system chat context thresholds and limits, plus the number of steps and serialized characters per sleep pass. Saving preserves current usage counters. The next pass uses the new settings. Settings persist in `meta/settings.json` unless launched with `--memory`. Explicit command-line budget values override saved fields at startup.

### Sleep and background maintenance

```bash
./run-web.sh --sleep --sleep-idle 120
```

`--sleep` enables MetaPavlusha and one background worker. It requires a loopback model server. The idle delay defaults to 120 seconds and accepts 0 to 86400 seconds. Zero starts processing as soon as foreground work ends. The queue includes existing local chats and the system chat. The first run can process the entire saved history, including steps from earlier context epochs. Remote and offline profiles are skipped.

Open **Memory maintenance** in the sidebar. **Run now** queues the selected conversation. **Pause all** interrupts automatic work until you resume it or restart the application. **Resume & run** resumes the queue and prioritizes this conversation. **Recent maintenance** shows completed batches, step ranges, core versions and short summaries. MetaPavlusha shows the last ten batches across conversations. Other chats show their own last five. Each new entry includes the requested reasoning level, elapsed time and reported output and reasoning tokens. An incomplete response leaves the checkpoint unchanged and requires a retry.

- A turn threshold counts committed model generations since the last maintenance checkpoint in this epoch. A token threshold uses growth of the last reported input plus output since that checkpoint. Either threshold can start work before the idle delay expires. Missing token usage disables that check for the step.
- A hard limit takes priority. The conversation stays blocked until all its committed steps have been processed. The worker then resets the context and activates the latest cores. Ordinary chats keep earlier messages visible. System chat messages move to **Chat archive**. Review any interrupted task and send a new message to continue. Tools are never automatically replayed. A normal background pass leaves the active context unchanged.
- Foreground requests signal cancellation and wait for the background call to yield. Cancellation is cooperative. A blocked model connection may delay the handoff. Late responses are discarded. Pause, shutdown and deletion also invalidate in-flight results.
- Each pass uses the MetaPavlusha backend with a separate bounded prompt containing the latest individual core and a configurable history slice. The default is up to eight committed steps or 6,000 serialized characters, whichever comes first. A step may be a tool call, result or reply. Long steps continue at a saved character offset. The background request has a single action, `maintenance_complete`. It can propose a replacement individual core, a short report and an optional new note for that same scope. It cannot issue shell commands, delete notes or publish global knowledge. Use the system conversation for those memory changes that require manual review.
- MetaPavlusha is prompted to distinguish facts, hypotheses, user decisions and lasting preferences in both manual and automatic memory work. A code review can support a hypothesis. Agreement between reviewers does not establish that a bug occurred. Record which checks ran, what they showed and what contradicts the claim. A failed reproduction only describes the scenario tested.
- New sleep notes store the kind in the title and the basis, reported checks and contrary evidence in the body. A hypothesis without a check status is marked as having no reported checks. The host checks the note structure. The model interprets the evidence and writes the compact core, so its conclusions can still be wrong. No automatic verification or global publication runs.
- When a batch ends on a complete step, the worker can compare the evidence with up to three recent active top-level hypotheses without children in the same scope (4,800 characters total, up to 4,000 per body). A new fact with reported checks can refute one of them. The worker archives the old note and appends a link to the new fact, preserving the original content, sources and earlier versions. Active search then returns the correction. Use archive search to inspect the old claim. A model can misjudge the evidence, so review the linked checks before relying on the correction. A concurrent change to the selected hypothesis rolls back the batch.
- If the proposed core exceeds the UTF-8 byte limit, the worker makes one more attempt with the same input and a stricter character limit (512 characters for 2,048 bytes). It checks the result again before saving. A failed retry leaves the checkpoint and previous core intact.
- SQLite commits the individual core, optional note, log and processing position atomically. The next launch reconstructs pending work from the saved history and checkpoints. With `--memory`, shutdown discards these data. Maintenance reports live outside the input history so they cannot trigger a new cycle. A failed batch pauses that conversation's queue. Check the model and storage and use **Retry**. Other conversations can continue.

## Conversations

The [conversations package](pavdesk_conversations/manager.py) works without HTTP or a browser. Each conversation owns an agent, worker state, context mode and history. Quick-start agents share the model backend. Use a backend that supports concurrent requests when generating in multiple chats.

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

Omit `storage` for an in-memory collection. The manager starts with one empty conversation if the directory is new. It restores saved chats at startup, including their reset boundaries and modes. Quick-start chats use the launch model and share its backend. Configured conversations restore their own profiles and use independent adapters. Each directory contains `conversation.json` and a separate `pavdesk-v1` session. Closing the manager requests cancellation and waits for active workers before releasing the directory lock.

## Chat with a model

If NInfer is already serving `qwen4-35b-a3b` at `http://127.0.0.1:8080/v1`, run `./run-core.sh qwen4`. This shortcut connects to the running server through the bundled NInfer adapter. It does not start or stop the server. No tools or session storage are enabled by default.

For Qwen4 on NInfer, you can add these flags to the **model server** launch command to cap the host context cache at 25% of total RAM or 16 GiB, whichever is smaller.

```text
--host-cache-mib auto --host-cache-percent 25 --host-cache-max-mib 16384
```

NInfer calculates the budget at startup after loading the model. Available memory and reserves can reduce it further. For example, a 32 GiB machine allows at most 8 GiB for this cache. To leave more memory for other applications, adjust `--host-cache-reserve-mib` to suit the machine. A large reserve can leave no room for caching. Check the server's startup log for the actual budget.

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

When NInfer reports an output token limit, PavDesk automatically requests one continuation. The same model receives its partial answer and native `reasoning_content` within the current turn, even in Chat mode. Full mode also carries completed reasoning into later turns. Text resumes from the visible fragment. A structured task requests a fresh, complete action and discards the incomplete action. Completed tools are never replayed by this mechanism. Stop cancels the continuation. A second cutoff leaves the turn incomplete. Each request uses the configured output limit, and the inspector shows usage for the last request. Context capacity and task step limits still apply.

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

PavDesk resolves the CLI option `--storage` to a `JsonStorage` instance. Without a storage object, the core keeps the session in memory. The files retain the `pavdesk-v1` format and Pavlusha’s internal metadata. The state API exposes `session_id`, `turn_id`, `context_epoch`, `context_start`, `history`, and `pending`.

To transfer a trusted snapshot between turns, import it into a fresh agent without storage.

```python
snapshot = agent.export_state()
other = Agent(model)
other.import_state(snapshot)
```

Configure the model, settings, loop, and tools separately.

Custom storage modules implement [SessionStorage](pavlusha_core/storage.py). The `load()` method returns a snapshot or `None`. The agent calls `save(state, boundary, turn)` with a copy of the state before an action, after a turn, and on context reset. Only the call after a turn includes journal details in `turn`.

If a write fails, the agent blocks further operations. Inspect the stored state before resuming with a new instance. If the write fails before an action, the tool never runs.

## Workspace modules

Use a dedicated Linux working directory. Keep PavDesk itself and conversation storage outside it. Each configured conversation with workspace modules uses the same folder for that server. A new chat isolates history, **not files**. Test on a disposable copy before granting write access.

```bash
mkdir -p "$HOME/pavdesk-work"
./run-web.sh --workdir "$HOME/pavdesk-work"
```

Open the **private launch link** printed in the terminal. Anyone with the link can configure tools while this server runs. The page moves its temporary access token from the URL fragment into tab session storage. Use the new link after each server restart. Choose **Configure Pavlusha**, **Task**, **Finish** and **Allow finish**. Enable the modules and permissions needed for the task. For a read-only first run, enable **Files** and allow only `list_directory`, `read_file` and `find_text`. **Project Map** can also supply navigation in Chat mode.

Profiles cannot choose a host path. Templates are reusable in the workspace selected at launch. Saved workspace conversations are bound to a fingerprint of their original directory. Opening them with another directory or without one preserves transcript access and blocks generation. To resume, launch with the original directory. Quick-start conversations use the trusted launch manifest, if provided.

| Module | What is available in PavDesk |
|---|---|
| Files | `list_directory`, numbered `read_file`, regex `find_text`, create-only `write_file` and single-match `replace_text`. Paths are relative to the workspace. Text files use UTF-8 and a 2 MB limit. |
| Project Map | Python file and symbol ranges using the standard library AST. Up to 500 files and approximately 16,000 characters, refreshed on the first request after a reset. Set `ignore_dirs` as a JSON list or comma-separated names in the UI. No source code runs during indexing. |
| Web GET | `web_get` reads one HTTP(S) text response with **Network** enabled. |
| Device Shell | `device_shell` runs Bash with one authorized device. |
| Shell | `shell` executes Bash with the configured workspace mounts. Default timeout is 60 seconds, maximum 120. Combined output over 24,000 bytes is withheld. No GPU or KVM. Host networking is off by default. |
| Programmatic | `execute_program` runs Python with full workspace write access and optional tool calls. |
| Processes | `process_start`, `process_status`, `process_logs` and `process_stop` manage foreground commands across turns. |
| GPU Shell | `shell_gpu` grants arbitrary workspace commands access to one launch-selected NVIDIA compute device. |
| Orchestration | `delegate_agent` runs a child on selected inputs. `collect_agent` applies selected changes, including overwrites and deletions. |
| Reasoning Code | `write_code_from_reasoning` creates or overwrites a file using a complete fenced code block. References expire on reset or restart. Requires a model that returns reasoning. |
| Loop Detection | Warns the model when an identical cycle of one to three action/result pairs occurs three times. No reasoning interruption or history deletion. |
| Android 9 | Run one headless Android TV emulator, inspect the screen and UI hierarchy, send input and use selected ADB commands. Requires separate launch permissions for host networking and KVM. |
| Dexter | `gui_act` sends one short mouse instruction and private GUI frames to a local Dexter-1 server. |
| GUI | Run a workspace command on a private 800×600 display, inspect screenshots and send mouse and keyboard input. Requires a vision-capable model. |
| Images | `view_image` sends a scaled JPEG preview of a local PNG, JPEG or WebP to the next model call. Requires Pillow in system Python and a vision-capable model. The saved tool result contains metadata only. |
| Draw.io | `drawio_save` validates uncompressed XML and creates an editable diagram. Desktop export is not included. |
| Office | `odt_create`, `ods_create`, `ods_inspect`, `ods_read` and `ods_edit` use headless LibreOffice with system Python UNO. With both `ods_create` and `ods_edit` granted, pass initial values and formulas in `edits` when creating a workbook. Use Calc formulas such as `=ROUNDUP(A1/B1;0)` with a leading equals sign and semicolon separators. The worker checks edited formulas after recalculation. A rejected formula leaves the destination available for a corrected attempt. Editing an existing file requires a matching source revision and a new destination. Reads cover up to 256 cells. |
| Expert | `ask_expert` sends the supplied question and context to a separate consultant. Web profiles use a loopback Chat Completions endpoint without a key. The trusted CLI factory `pavdesk_modules.expert:create_extension` requires explicit `allow_network` to send requests. |

File content, map entries, command output and previews can reach the configured model. **Allow shell**, **Allow process_start**, **Allow execute_program**, **Allow gui_start** and **Allow shell_gpu** each grant arbitrary commands in the sandbox, including deletion and replacement of workspace files, regardless of individual Files permissions. Grants apply to every invocation. There is no interactive approval dialog. Do not mount folders containing secrets or untrusted links to important data. The sandbox exposes system directories read-only, including `/etc`. It does not impose disk, CPU or memory quotas.

The Linux worker requires `/usr/bin/bwrap`, user namespaces and `/usr/bin/python3`. It starts with a cleared environment, private temporary directory and isolated network by default. Authorized shells, Web GET and Android can share the host network. Missing sandbox support returns an error without executing on the host. A failed or timed-out operation may have changed files. Inspect them before retrying. The expert HTTP client runs separately from the shell sandbox.

Example CLI run with the [developer manifest](examples/developer.modules.json) and explicitly granted actions

```bash
./run-core.sh qwen4 --task --modules examples/developer.modules.json \
  --workdir "$HOME/pavdesk-work" --allow-tool list_directory \
  --allow-tool read_file --allow-tool find_text --allow-tool finish
```

Run `PAVDESK_TEST_BWRAP=1 PAVDESK_TEST_OFFICE=1 ./run-core.sh test` to include integration checks with transient workspaces, loopback HTTP, Pillow, Bubblewrap and LibreOffice. The model responses are scripted.

Set `PAVDESK_TEST_WEBKIT=1` to exercise chat creation, switching, drafts, reset and deletion in a temporary WebKit browser. This test needs `xvfb-run`, Xauth and system Python with GTK 3 and WebKit2 4.1 via PyGObject.

### Programmatic

Select **Task**, **Finish**, **Allow finish**, **Programmatic** and **Allow execute_program**. For each nested call, first enable the owning module and grant the tool, then select **Python can call** for that tool. The supported modules are Count, Files, Shell, Office, Draw.io, Orchestration and Browser (diagnostics only). The list starts empty. **Python itself can read, overwrite and delete workspace files and run commands even with an empty list.** It runs in a separate Bubblewrap sandbox without network, GPU or KVM access.

Try the [programmatic manifest](examples/programmatic.modules.json) with a workspace containing a short UTF-8 file named `source.txt`.

```bash
./run-core.sh qwen4 --task --modules examples/programmatic.modules.json \
  --workdir "$HOME/pavdesk-work" --allow-tool execute_program \
  --allow-tool read_file --allow-tool count --allow-tool finish
```

The model can send a single `execute_program` action containing Python such as

```python
from pavlusha_tools import call
rows = call("read_file", path="source.txt")["lines"]
for row in rows:
    print(call("count", text=row.split(": ", 1)[1])["count"])
```

The defaults are 60 seconds, 20 tool requests and 8,000 combined stdout/stderr bytes. The respective maxima are 300 seconds, 100 requests and 16,000 bytes. Rejected requests count toward the limit. The timer stops Python even during a nested action. An already running synchronous tool may take longer to return and changes can persist after failure or cancellation. Inspect results before retrying.

The runtime records one outer operation with the code, output, call count and call statuses. The same pending-action recovery rules apply to the entire program. Each nested action must pass the current turn's schema and permission policy. The target must opt in with `programmatic=True` and return a JSON object without controls or observations. Only the outer handler receives `InvocationContext.call_tool`. Nested programs, pause and completion are unavailable from Python.

### Processes, GPU access and delegation

Run a foreground command with `process_start` and check its returned ID with `process_status` and `process_logs`. Each command has a separate network namespace. The ID confirms launch only. A conversation may start 64 processes per server session, with four running at once. The default lifetime is one hour and the maximum is one day. Stop a service with `process_stop`. Switching conversations, stopping generation and resetting context leave services running. Deleting the conversation or closing the server stops them. Python callers should call `agent.close()` when done. Repeated calls are safe. If assembly fails, already yielded modules are closed in reverse order. A factory must clean up resources it allocated before raising.

For GPU Shell, select a full UUID from `nvidia-smi -L` and launch with `--workdir DIR --gpu-uuid GPU-...`. Enable **GPU Shell** and **Allow shell_gpu**. The launcher checks the device and the sandbox binds its compute node plus NVIDIA control and UVM nodes. CUDA sees the selected device at ordinal zero. The server does not reserve GPU memory or unload the model. Select a card with sufficient free memory. A saved GPU conversation requires the same workspace and UUID. Set `PAVDESK_TEST_GPU` to that full UUID to run the CUDA integration test.

The [delegation manifest](examples/delegation.modules.json) supports a child working on separate files. The following example authorizes file reading and creation, delegation, collection and completion. Process actions remain denied.

```bash
./run-core.sh qwen4 --task --modules examples/delegation.modules.json \
  --workdir "$HOME/pavdesk-work" --allow-tool read_file --allow-tool write_file \
  --allow-tool delegate_agent --allow-tool collect_agent --allow-tool finish
```

A child runs sequentially on the parent's backend with a fresh history. It receives the task and copies of selected inputs. It uses only permitted Files and Shell operations plus its own finish action. Delegation can copy the entire workspace with `["."]`. Collection checks file hashes against the initial copy and rejects conflicts and symbolic links. Avoid concurrent edits during collection. Both grants are independent of individual Files permissions. Up to 16 completed child directories remain available until the agent closes. Collect needed work before shutdown.

On a dedicated, exclusive NInfer server with slot persistence enabled, the CLI option `--ninfer-snapshots` requests KV save and restore around delegation. Check `kv_status` for confirmation. Server-side snapshots may contain private data. The shared web server uses history only. There is no automatic model unload, parallel delegation or separate child server.

### Project State and Interactive

In **Task**, select **Project State** to replace standalone Finish. Grant `project_init`, `project_update`, `project_review_complete` and `finish`. The first action must create at least two work items with exactly one active. The sidebar tracks the plan. Updates can record decisions, deviations and evidence. The module checks structure and blocks completion until each item is DONE or SUPERSEDED. It cannot verify the truth of evidence.

Every ten ordinary tool operations by default, the next action must review the plan and leave a brief handoff. The review may include changes. Set the interval to zero to disable reviews and omit the review permission. Planning, questions and finish attempts do not advance the counter. Each conversation reconstructs the plan, counter and latest handoff from committed results on restart. Resetting context keeps this project information. Start a new conversation for an independent plan. There is no automatic rollback on context overflow.

Enable **Interactive** and allow `ask_user` to pause a task for a decision. The question is saved as a reply and releases the worker. Answer in the same conversation to continue. Use Chat or Full context. Resetting context clears the pending question from the prompt.

Try the [project manifest](examples/project.modules.json) from a checkout with a running model server.

```bash
./run-core.sh qwen4 --task --modules examples/project.modules.json \
  --allow-tool project_init --allow-tool project_update --allow-tool project_review_complete \
  --allow-tool count --allow-tool ask_user --allow-tool finish
```

### Collaboration

Select **Task**, **Finish** (or **Project State**), the required finish permissions and **Collaboration**. Grant the partner actions you need and choose **Start pair**. PavDesk creates two conversations, A and B, from the same profile. They have separate histories, adapters, tools and context settings. Workspace modules use the same launch directory. Coordinate edits to shared files.

**Send to both** starts the same request in each idle conversation. Enter sends only to the selected conversation. The sidebar links to the partner and shows the shared plan, pending proposal, six recent messages and finish votes. Stop affects only the selected worker. A partner message reaches an idle agent on its next request. It does not start a new generation.

- `partner_send`, `partner_read` and `partner_wait` exchange messages. Omit `after` in `partner_read` for the latest 30 messages. An explicit `after=0` now starts at the beginning. Both read and wait return the next 30 messages after a cursor. While `has_more` is true, continue with `after=next_after`. Waiting is cancellable and lasts at most 30 seconds. The prompt includes up to twelve recent messages, participant status, plan and votes even without permission to request more messages.
- `partner_nudge` can interrupt streamed reasoning. The agent discards the partial generation and retries with the updated mailbox. Each attempt counts toward the loop limit.
- `partner_plan_read`, `partner_plan_propose` and `partner_plan_accept` manage one versioned plan. Only the other participant may accept the current proposal. Individual Project State plans remain separate.
- `partner_close_discussion` proposes closure. A successful local `finish` casts a vote. Until both vote, a new message, nudge or plan change clears the votes. Check the latest votes and retry `finish` after reviewing changes. Both votes close the mailbox permanently. Start another pair for a new shared task.

Each pair has a separate plain-text SQLite journal in the conversation storage directory. With `--memory` the journal stays in memory. Context resets keep the journal. Deleting either idle conversation removes the shared journal and leaves the other conversation independent. Copies of earlier tool actions and results may remain in its private history.

For two independent CLI sessions use the trusted factory `pavdesk_modules.collaboration:create_extension` in both manifests. Set `database` to the same private SQLite file outside the workspace. Set `participant` and `partner` to distinct identifiers and swap them in the other manifest. Relative database paths resolve from the manifest directory. Use separate session storage and grant each permitted action with `--allow-tool`.

### Browser

Browser monitors one existing page selected at launch. It does not launch a browser or provide screenshots, mouse or keyboard control. Use a dedicated test page and browser profile. The page may be shared by multiple conversations on the same server. Each conversation has its own connection and event buffer.

Install the optional dependency with `uv pip install --python .venv/bin/python '.[browser]'` or `.venv/bin/python -m pip install '.[browser]'`. For a compatible local Chrome DevTools Protocol (CDP) server, copy [browser.json](examples/browser.json) to a private location outside the workspace. Set the loopback HTTP endpoint and either an exact `target_url` or a `target_id`. The adapter requires one matching page. It refuses missing or ambiguous targets. It stays attached to that tab across navigation and clears the event buffer when the main frame navigates.

```bash
./run-web.sh --browser-config /path/to/browser.json
```

Open the private launch link. Choose **Task**, **Finish**, **Allow finish**, **Browser** and **Allow browser_diagnostics**. A preview never connects. The first permitted action attaches to the page. A changed launch configuration leaves earlier chats readable and blocks further requests in them until the original settings are restored.

- `browser_diagnostics` reads console messages, exceptions, failed requests and HTTP errors. Filter with `kinds` using `console`, `exception`, `request_failed` or `http_error`. Pass the last `cursor` as `since`. The buffer holds 500 events. Each read returns up to 100. Use `operation: "clear"` alone to empty the buffer.
- `browser_evaluate` additionally requires `"allow_evaluate": true` in the trusted launch file, adapter support and an explicit tool grant. It can execute JavaScript with the page's permissions. Optional `await_promise` defaults to false. The timeout defaults to 1,000 ms and may be set up to 10,000 ms. Timeouts cannot undo effects.
- CDP strips credentials, queries and fragments from structured network URLs. Console text, exception messages and JavaScript results may still contain secrets and reach the model and saved history. Keep launch files and journals private.

The [CLI example](examples/browser.modules.json) refers to the adjacent example configuration. Copy both files together and adjust the target before use.

```bash
./run-core.sh qwen4 --task --modules /path/to/browser.modules.json \
  --allow-tool browser_diagnostics --allow-tool finish
```

A trusted local Python adapter can instead use `{"adapter":"module","path":"adapter.py","settings":{}}`. The path is relative to the JSON file. Its `create_adapter(settings)` must return an object implementing `describe`, `read`, `clear` and `close`. An optional `evaluate` method also requires the `evaluate` capability in `describe()`. These adapters execute inside the controller process with its full privileges.

Use `PAVDESK_TEST_CDP=1 ./run-core.sh test` with Node.js, the Node `ws` package and the Python browser extra for the local HTTP/WebSocket fixture. It simulates CDP events and responses without opening a browser.

### Private GUI

Install Xvfb with XTEST support and the GUI extra. Use a disposable workspace and a vision-capable model.

```bash
uv pip install --python .venv/bin/python '.[gui]'
./run-web.sh --workdir "$HOME/pavdesk-work"
```

Select **Task**, **Finish**, **Allow finish** and **GUI**. Grant only the actions you need. The [CLI example](examples/gui.modules.json) can launch, inspect and close an application with these grants.

```bash
./run-core.sh qwen4 --task --modules examples/gui.modules.json \
  --workdir "$HOME/pavdesk-work" --allow-tool gui_start \
  --allow-tool view_gui --allow-tool gui_close --allow-tool finish
```

- `gui_start` runs an arbitrary shell command with write access to the workspace. Each session has a private Xvfb display and isolated loopback network. It has no access to the desktop, GPU or host network.
- `view_gui` captures the display. Grant `click`, `double_click`, `right_click`, `drag`, `type_text`, `press_key` and `hold_key` separately for interaction. Coordinates start at the top left. Text input accepts up to 64 printable characters per call.
- Each GUI action supplies its result screenshot once. With `view_gui` granted, an active display also refreshes automatically for model requests without an action screenshot, including new user messages. Only the latest GUI frame is attached. An empty black display with no application window produces a diagnostic instead. The web sidebar retains the last image sent to the model in memory. Click it to enlarge. Resetting context clears the preview and leaves the application running. Use `gui_close` to stop it. Screenshots and running applications do not survive a server restart.

For local web apps, the bundled `pavlusha-browser` launcher uses Epiphany, gsettings, dbus-run-session and dbus-daemon. It creates a temporary profile. WebKit's nested sandbox is disabled inside the outer Bubblewrap sandbox. Use trusted local content only. Start the server and browser together in the same `gui_start` command so they share loopback.

```bash
python3 -m http.server 8000 --bind 127.0.0.1 >/tmp/server.log 2>&1 &
exec pavlusha-browser http://127.0.0.1:8000/
```

Run `PAVDESK_TEST_GUI=1 ./run-core.sh test` with xev and the browser dependencies for the display, input and local page tests.

### Dexter · Mouse instructions on Linux

[Dexter-1 0.8B](https://huggingface.co/SteelmanLabs/Dexter-1-0.8B) can operate the pointer inside the active **GUI** session. Pavlusha chooses a short instruction, such as `Click the "Apply" button.` The [Linux client](pavdesk_modules/_dexter_client.py) sends JPEG frames and pointer state to a separate local model server. It maps predictions back onto the private Xvfb display. The agent receives a status and a fresh screenshot to check. A completion prediction alone does not establish that the application changed.

The [server launcher](run-dexter.sh) uses a separate Python 3.13 environment for the [upstream server](https://github.com/Steelman-Labs/dexter/tree/959f53a545d23359ad28ee374ba9b7fcd1718692/server). The client targets binary protocol 106. Install once with Git and uv. The first launch downloads the model. The default installation and model cache live under `~/.local/share/pavdesk/dexter` and respect `XDG_DATA_HOME`. Keep that directory outside the GUI workspace.

```bash
./run-dexter.sh --install
./run-dexter.sh cuda:0 8765
```

Choose an available CUDA device. To select a GPU by UUID, set `CUDA_VISIBLE_DEVICES` to its UUID and use `cuda:0`. The server binds to `127.0.0.1`. Stop it with Ctrl+C. For an offline restart after the initial download, use `HF_HUB_OFFLINE=1 ./run-dexter.sh`.

In a second terminal, from PavDesk, use Xvfb with XTEST and a dedicated workspace. If using authentication, set the same private `DEXTER_SERVER_KEY` environment variable in both terminals. Keep the key out of chat and module settings.

```bash
uv pip install --python .venv/bin/python '.[dexter]'
mkdir -p "$HOME/pavdesk-work"
./run-web.sh --workdir "$HOME/pavdesk-work" --dexter-port 8765
```

1. In **Security → Pavlusha**, enable **Workspace tools**, **Run programs** and **Network**. Network also affects other authorized tools, including shells. The GUI application itself keeps its private network.
2. In **Configure Pavlusha**, select **Task**, **Finish**, **GUI** and **Dexter**. Grant `finish`, `gui_start`, `view_gui`, `gui_act` and `gui_close`. Use a vision-capable planner. Leave unrelated tools disabled.
3. Start an application with `gui_start`. Give `gui_act` one short English mouse instruction at a time. This grant authorizes movement, clicks, dragging and scrolling independently of the direct coordinate tools. Keyboard actions still need separate grants. Check the returned screen before repeating a gesture.

Only the launch-selected loopback port can receive frames. Saved profiles are bound to that port and workspace. One action uses a fresh connection, with up to 90 seconds for model warmup followed by up to 64 prediction steps within a separate 20-second loop budget. Stop interrupts the helper. Partial actions can already have taken effect. Never expose sensitive windows or files to an untrusted server.

For the CLI, load [dexter.modules.json](examples/dexter.modules.json) with GUI before Dexter. CLI grants come from the launch command.

```bash
./run-core.sh qwen4 --task --modules examples/dexter.modules.json \
  --workdir "$HOME/pavdesk-work" --dexter-port 8765 \
  --allow-tool gui_start --allow-tool view_gui --allow-tool gui_act --allow-tool gui_close --allow-tool finish
```

Run `PAVDESK_TEST_DEXTER=1 ./run-core.sh test` with the Dexter extra, Xvfb and xev to exercise a scripted loopback server and real mouse events without downloading model weights.

To test both real models, start the Dexter server and a vision-capable NInfer server with `qwen4-35b-a3b` on port 8080. The optional [planner test](tests/test_dexter_planner.py) needs GTK 3 and PyGObject for the system Python. It opens a disposable simulation of backup settings. Qwen can inspect screenshots, call Dexter and finish. The test checks the application's click log, a randomly generated confirmation code and an external screen change between messages. It does not configure real backups.

```bash
PAVDESK_TEST_QWEN_DEXTER=8765 .venv/bin/python -B -m unittest discover -s tests -p test_dexter_planner.py -v
```

### Android 9

Use a dedicated, trusted workspace and a disposable Android Virtual Device (AVD). The default image is Android TV 9 x86. The module controls its own headless emulator. It does not select physical devices. Only one conversation can use ports 5038, 5554 and 5555 at a time.

Put the Android SDK in `.android-env/sdk/` inside the workspace, with command-line tools under `cmdline-tools/latest/`. AVD definitions live in `.android-env/avd/`. Copy [android9.json](examples/android9.json) outside the workspace. All three permissions default to false. Enable only the ones you need in the private copy.

- `allow_network` grants Android commands the host network, including local services. SDK preparation and emulator control require this permission.
- `allow_kvm` gives the emulator access to `/dev/kvm`. Starting the emulator requires both network and KVM access.
- `allow_device_changes` permits extended `android_adb` commands including APK installation and arbitrary shell commands inside the emulator. Diagnostic commands include `get-state`, `get-serialno`, `shell getprop` and `logcat -d`. ADB server and transport management are blocked. Dedicated input tools have their own grants and can change the AVD independently.

The SDK binaries run from a writable workspace. Anyone who can replace them can use the permissions granted to Android. Keep other writers and untrusted projects out of this workspace. Device logs, text and UI hierarchy may contain private data and enter saved history.

```bash
./run-web.sh --workdir "$HOME/pavdesk-work" --android-config /path/to/android9.json
```

Select **Task**, **Finish**, **Allow finish** and **Android 9**. Grant individual tools as needed. Preview shows launch permissions. Saved templates cannot raise them. A different Android configuration leaves existing conversations readable until the original configuration is restored.

1. Run `android_check` for SDK, AVD and KVM readiness. Use `android_build_check` to locate java, javac and jlink, optionally with an absolute sandbox `java_home`. It does not build APKs.
2. **Grant android_prepare only if you authorize accepting SDK licenses.** It runs the existing sdkmanager, downloads packages and creates the AVD if absent. Skip this step for a prepared environment.
3. Run `android_start`, then poll `android_status` until `boot_completed` is true. Read `android_logs` for startup problems. Existing AVD locks are preserved.
4. Inspect `android_view` with a vision model or read `android_hierarchy`. Use `android_tap_element` for a unique exact match by text, resource ID or content description. Other inputs are `android_tap`, `android_text` (limited printable ASCII) and `android_key` (including directional keys). Each successful input requests a fresh screenshot. A capture failure can follow a successful action. Screenshots go to the next model request and the web preview, outside saved history.
5. Call `android_stop` to release both processes. Closing the agent also stops them. AVD files remain on disk.

For CLI use, edit the settings in a private copy of [android9.modules.json](examples/android9.modules.json). This diagnostic example works without host networking.

```bash
./run-core.sh qwen4 --task --modules examples/android9.modules.json \
  --workdir "$HOME/pavdesk-work" --allow-tool android_check --allow-tool finish
```

The optional integration test runs with `PAVDESK_TEST_ANDROID_SDK=/path/to/sdk ./run-core.sh test`. It copies the emulator, platform tools, command-line tools and Android TV 9 x86 image into temporary storage, creates a fresh AVD and runs it with KVM and host networking. It uses a scripted model backend.

### Remaining upstream modules

The upstream inventory contains 21 extension factories. PavDesk has its own Finish, adaptations of Project State, Interactive, Processes, GPU Shell, Orchestration, Programmatic, Collaboration, Browser, GUI, Android 9, Shell, Project Map, Reasoning Code, Loop Detection, Images, Draw.io, Office and Expert, plus Files derived from the shell helpers. Guidance and Count are PavDesk examples.

- Recent Messages and Token Window carry data across resets. Both are deferred.

## Module assembly

The optional [pavdesk_modules](pavdesk_modules/assembly.py) package builds a request from the contributions of the selected modules. A [manifest](examples/chat.modules.json) lists Python factories in order and supplies their settings. **Load only trusted manifests and Python modules.** Factories and hooks run in the current process with its permissions. Tool authorization covers dispatched actions only.

From a checkout with a running model server, try the [text example](examples/chat.modules.json) or [task example](examples/task.modules.json).

```bash
./run-web.sh --modules examples/chat.modules.json
./run-core.sh qwen4 --modules examples/chat.modules.json
./run-core.sh qwen4 --task --modules examples/task.modules.json --allow-tool count --allow-tool finish
```

The web server reads the manifest at launch. Each quick-start chat gets fresh instances of the launch modules. Configured chats use their own module selection. **View last prompt** shows their instructions and messages. Quick-start web chats and the default CLI use ChatLoop and never dispatch tools. The CLI's `--task` selects TaskLoop. Each `--allow-tool` grants permission by name, independently of which tools modules provide. Permissions default to deny, including task completion. The examples use local Python handlers for character counting and completion.

```python
from pavdesk_modules import load_modules
from pavlusha_core import Agent, AllowTools, TaskLoop

build = load_modules("examples/task.modules.json")
agent = Agent(model, loop=TaskLoop(), assembly=build(), policy=AllowTools("count", "finish"))
print(agent.chat("Count the characters in Pavlusha."))
```

Pass `assembly_factory=build` to `Conversations` for text chats. A standalone manifest contains only a `modules` array. Each entry names an importable `package.module:factory` and an optional `settings` object. Factories receive keyword arguments `settings` and `context`. The latter contains `config_dir`, the absolute directory holding the manifest. See [builtin.py](pavdesk_modules/builtin.py) for runnable examples. Existing Pavlusha modules need adaptation to the PavDesk contracts.

### Write a module

Each module has a unique identifier in `name` and a synchronous `on_event(event)` method. For an in-process module, pass an instance directly to `Assembly`.

```python
from pavdesk_modules import Assembly, Contribution
from pavlusha_core import Agent

class Guide:
    name = "guide"

    def on_event(self, event):
        if event.kind == "session_started":
            return Contribution(system_instructions="Explain unfamiliar terminology.")
        if event.kind == "prepare_turn" and event.data["next_turn_id"] == 2:
            return Contribution(system_instructions="Use concise explanations.")

agent = Agent(model, assembly=Assembly([Guide()]))
```

The first event, `session_started`, requires a contribution. Later hooks may return a replacement contribution or `None` to keep the current one. Startup is lazy, before the first generation, reset or local commit. Events include the session ID, committed turn ID, context epoch and context boundary. Each module gets its own copy.

| Event | When it runs |
|---|---|
| `prepare_turn` | Before each model call, including intermediate tool rounds. Data includes `structured` and `next_turn_id`. |
| `turn_completed` | After a successful commit. `event.data["turn"]` is a detached `CompletedTurn`. |
| `prepare_reset` | Before changing the context boundary. Any module with `reset_ready=False` blocks the reset. |
| `context_reset` | After the new boundary is committed. Replace any module state that should expire. |

System instructions and the special `prefix["instructions"]` entry join the system prompt. Other prefix entries follow the system message, before history. The module's `message` and `observations` follow the current request. Observations accept text or embedded PNG/JPEG data for compatible providers. Their lifetime is `next_request` (consumed after a successful generation) or `until_replaced`. Module contributions stay separate from saved turns. Context modes filter history only. Hooks are not replayed on restore. Modules may implement `restore(history)` to rebuild state from detached committed records before the first event.

For a structured request, `tools` contributes declarations. An optional `allowed_tools` tuple restricts that module's own actions. An `exclusive` module temporarily hides all other actions, including directly registered tools. Duplicate names, conflicting exclusive owners and an empty structured action set fail before generation. The same turn snapshot determines action descriptions, JSON schema, validation and dispatch. A hook failure blocks further use of that assembly. An error after a commit leaves the committed turn or reset in storage.

## One loop per agent

Choose the loop when you create the agent. It stays fixed for the lifetime of that instance. The `set_loop` method has been removed. For a different role, create a separate agent with its own context and, if you enable storage, its own directory.

The [demo](pavdesk_cli.py) uses `TaskLoop` with the `count` and `finish` tools. The default `ChatLoop` handles text only.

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

The [demo](pavdesk_cli.py) shows how to register the bundled `finish_tool()`. Supply tools explicitly. Register only trusted Python handlers and loops.

## Tool permissions

The [permissions module](pavlusha_core/permissions.py) defaults to `deny_all`. Registering a tool makes it available to the model. Execution requires separate approval, including for `finish` in a task loop.

```python
from pavlusha_core import Agent, AllowTools, TaskLoop

agent = Agent(model, loop=TaskLoop(), tools=[count, finish],
              policy=AllowTools("count", "finish"))
```

`AllowTools` checks names only. Use `allow_all` to permit every registered tool, or supply a synchronous callable to inspect individual arguments or ask for confirmation. The existing `allow=` keyword remains an alias for `policy=`. Supply only one.

The runtime validates each action, passes a detached copy to the policy, and requires exactly `True` before recording a pending action or invoking the tool. A denial raises `ToolDenied` (an `AgentError`). For an outer call, history records the tool name and refusal with `executed=false` so memory maintenance can see the failure. The rejected arguments and model response are omitted. A policy exception propagates without running the tool. The core session contains no policy. The conversation manager rebuilds permissions from the saved profile. They only govern calls through the dispatcher and provide no operating system isolation.

## Current limitations

- The standalone core runs synchronously. Call `reset_context()` between messages when a fresh context is needed. The default limit is 32 decisions per message. The web application owns the optional maintenance scheduler. The web server runs synchronous calls on a worker thread.
- The runtime accepts PavDesk sessions. Import tools from `pavlusha_core.tools`, providers from `pavdesk_adapters`, and `ModelBackend` from `pavlusha_core.model_backend`. External Pavlusha task directories and third-party extension objects are unsupported.
- Tools can return JSON results, pause or finish a task. Model unloading, tool-result observations, and full Pavlusha module support are unavailable. If a tool raises an exception or returns an invalid result, `pending` blocks further execution, including after restart. Check whether the operation took effect before starting another session.
- Restoring history does not resume a loop midway through an operation. The agent sends the selected projection to the configured model server.

## Source attribution

The Android 9 controller and tests, private display controller, X11 helper, Epiphany launcher, browser diagnostics, CDP adapter, collaboration mailbox, Python tool client, process manager, child file transfer, project state model, workspace helpers, sandbox design, Office workers, Expert transport, diagram validation, code references, repetition detector, module contribution design, observation validation, local web launcher checks, stream callbacks, provider contracts, HTTP and NInfer adapters, session journal, tool definitions and NInfer tests were adapted from Pavlusha 0.12.0, revision `d9f6b25d9b54a8f638c96d622567dc806aa9e50b`. The [original MIT notice](pavlusha_core/PAVLUSHA-LICENSE.txt) ships with the package. Changes to the upstream checkout do not affect this installation.
