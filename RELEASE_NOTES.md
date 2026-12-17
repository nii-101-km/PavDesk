# PavDesk 0.1.0

This first release lets you run a local agent, give two agents a shared task, and inspect what they did and what they remembered.

## Try it

From the source checkout, run the [offline demo](README.md#quick-start) with Python 3.10 or later. For live chat, start a model server and follow the [web setup](README.md#run-the-web-app). The [warehouse exercise](README.md#try-a-two-agent-task) gives two agents a small purchase order with totals you can verify.

## Highlights

- Run Pavlusha Core independently with a Python model backend, or use PavDesk with NInfer or a Chat Completions server.
- Give two agents a shared workspace and mailbox. Inspect their plans and votes before they finish.
- Review memory notes with MetaPavlusha. Archive a refuted hypothesis and link it to the correction.
- Set separate security policies for Pavlusha and MetaPavlusha, then choose tools for each chat.
- Use optional modules for files, LibreOffice Calc, browser inspection and desktop control with Dexter.

## Before enabling tools

- Saved conversations can include model reasoning and tool results in plain text. Start with `--memory` for a temporary session.
- Chats using the same workspace share files. Use disposable copies and grant only the permissions needed for the task.
- Sandbox and private desktop features require Linux and additional system tools. Model weights are not bundled.
- Check agent conclusions against the underlying files. Memory notes and agreement between agents can both be wrong.

See the [technical guide](README-core.md) for setup, security and migration notes. PavDesk is released under the [MIT License](LICENSE).
