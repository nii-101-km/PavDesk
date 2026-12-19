# PavDesk 0.2.0

This release adds six local model templates and an optional way to run longer tasks.

## Local model templates

Choose a Chat or Task profile for Glimmer 1.5 30B, Mistral NemoChonk 95B or Qwen4 35B. Chat runs without tools. Task enables file operations, shell commands and LibreOffice Calc in a dedicated workspace.

Follow the [setup guide](https://github.com/nii-101-km/PavDesk/tree/v0.2.0/examples/local-models) to try the templates with a separate history. The source archive includes the examples. Start your model server separately and check the endpoint and model ID before use. Model weights are not bundled.

## Longer tasks

Run `./run-web.sh --unlimited-steps` to remove the 32-step limit for new and restored foreground Task conversations on that server. The default stays at 32 steps. Context and output limits still apply. Use Stop if an agent starts repeating actions.

## Installation

Install the wheel with Python 3.10 or later, or unpack the source archive for the launch script and examples. Verify downloaded packages with `sha256sum -c SHA256SUMS`. See the [technical guide](https://github.com/nii-101-km/PavDesk/blob/v0.2.0/README-core.md) for optional dependencies and workspace security.
