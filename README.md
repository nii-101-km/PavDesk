<h1 align="center">Pavlusha Club</h1>

<p align="center">
  <a href="docs/images/pavlusha-club.png"><img src="docs/images/pavlusha-club.png" width="480" alt="Pavlusha welcomes you into a tiny club behind the red curtains of an antique cupboard."></a>
</p>

<p align="center"><em>Welcome to the club. Bring your own model.</em></p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="README-core.md#workspace-modules">Modules</a> ·
  <a href="README-core.md#working-context-and-memory">Memory</a> ·
  <a href="README-core.md#security">Security</a> ·
  <a href="README-core.md">Full guide</a>
</p>

**PavDesk** is a local workspace for AI agents. Give one Pavlusha a task or pair two agents to agree on a plan, share findings and check each other’s work. You choose which files and tools they can use.

While the agents are idle, **MetaPavlusha** can review their conversations, keep notes and link a disproved hypothesis to the evidence that corrected it.

## Quick start

Try the scripted demo with Python 3.10 or later. It runs without a model server.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
./run-core.sh
```

## Run the web app

Start your model server separately. For a first session with a local Chat Completions server, replace `your-model` with its model ID.

```bash
./run-web.sh --memory --backend chat-completions \
  --url http://127.0.0.1:8080/v1 --model your-model
```

Open the URL printed in the terminal. With NInfer serving `qwen4-35b-a3b` on port 8080, the shorter command is `./run-web.sh --memory`. Stop PavDesk with Ctrl+C.

Use `./run-web.sh --unlimited-steps` to remove the 32-step limit for new and restored Task conversations in that server. A tool call normally takes two steps. Stop still cancels a running task. Context and output limits still apply.

![The PavDesk chat window with a conversation sidebar, the Pavlusha mascot and the message composer](docs/images/pavdesk.png)

**Storage matters.** Leave out `--memory` to keep sessions across launches. PavDesk then saves conversation history, including model reasoning, in plain text under `$XDG_DATA_HOME/pavdesk/conversations` (normally `~/.local/share/pavdesk/conversations`). Keep private launch links out of screenshots and logs. A remote model server receives the prompts and tool results sent to it.

See [local model templates](examples/local-models) for Chat and Task profiles for Glimmer, Mistral NemoChonk and Qwen4.

## Try a two-agent task

The [warehouse example](examples/warehouse) contains fictional stock counts, a movement log and purchasing rules. Give the pair a budget and ask for a workbook you can check. This example needs Linux, Bubblewrap, LibreOffice Calc, system Python with UNO and a model that supports structured responses.

From the checkout, prepare a disposable workspace. This example uses the default NInfer settings.

```bash
work=$(mktemp -d)
cp -R examples/warehouse "$work/data"
mkdir "$work/out"
./run-web.sh --memory --workdir "$work"
```

1. Open the private link. Under **Security**, allow reading `data` and writing `out` using selected folders. Leave network, program execution and GPU access off.
2. Open **Configure Pavlusha**. Choose **Task**, **Finish**, **Collaboration**, **Files** and **Office**. Allow finish, partner actions, file listing, reading and writing, and the Calc tools including `ods_create` and `ods_edit`.
3. Choose **Start pair**, then **Send to both** with the following request.

> Prepare a purchase order as of 16 December 2026 using the rules in data/. Save a Calc workbook in out/ showing each SKU, closing stock, packs to buy and cost. Use formulas for costs and totals. Write a short Markdown memo about the budget and exceptions. Agree on a plan and check each other’s work.

<details>
<summary>Check the result</summary>

The order needs eight packs costing 4,605 rubles, leaving 395 rubles. Count movement 105 once. Exclude the cancelled operation 103, unknown SKU in 108 and later movement 111. Open the workbook and check that changing a price updates the total.

</details>

## Where to go next

| Goal | Start here |
| --- | --- |
| Choose tools and grant permissions per chat | [Configure Pavlusha](README-core.md#configure-pavlusha) |
| Keep selected facts across context resets | [MetaPavlusha and background maintenance](README-core.md#metapavlusha) |
| Coordinate two agents and inspect their votes | [Collaboration](README-core.md#collaboration) |
| Use Dexter on an isolated Linux display | [Private GUI](README-core.md#private-gui) and [launcher](run-dexter.sh) |
| Embed the Python core or add tools | [Standalone core](README-core.md#using-the-core-independently) and [module API](README-core.md#write-a-module) |

For a local model, `--meta` enables the memory conversation and `--sleep` also enables automatic maintenance. These modes need Linux with Bubblewrap and working user namespaces. Review the [security model](README-core.md#security) before granting tools access to real files.

Run `./run-core.sh test` for the default test suite. Live integrations are opt-in. The [technical guide](README-core.md) covers setup, limitations and source attribution.

## License

PavDesk is available under the [MIT License](LICENSE). The standalone core includes the [original Pavlusha MIT notice](pavlusha_core/PAVLUSHA-LICENSE.txt).
