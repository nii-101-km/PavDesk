# Local model profiles

Each server has a Chat template without tools and a Task template with files, shell commands and LibreOffice Calc. Task uses full history and temperature 0. Both templates allow up to 8192 output tokens per model call.

| Model | Adapter | Local port | Server model ID |
| --- | --- | ---: | --- |
| Glimmer 1.5 30B | Chat Completions (llama.cpp) | 18087 | `glimmer` |
| Mistral NemoChonk 95B | NInfer | 18081 | `nano` |
| Qwen4 35B | NInfer | 8080 | `qwen4-35b-a3b` |

Start the chosen server separately. For Glimmer, set `--reasoning-effort medium` on a compatible llama.cpp server. The template default can exhaust the output budget before the first tool call. DFlash and the context window are server settings. For NInfer tasks, enable structured output. If your server uses another ID or port, edit the corresponding fields in the builder before starting a conversation.

From the repository root, create a fresh history and workspace. Task profiles can run commands and modify files in this workspace. Keep sensitive files outside it.

```bash
demo=$(mktemp -d)
mkdir "$demo/history" "$demo/work"
cp examples/local-models/templates.json "$demo/history/"
./run-web.sh --storage "$demo/history" --workdir "$demo/work" \
  --backend chat-completions --url http://127.0.0.1:18087/v1 --model glimmer
```

Open the private launch link. Choose **Configure Pavlusha → Start from**, select a template for the running model and review its permissions. Click **Start conversation**. Changing the template selects an endpoint. It does not load or unload a model.

The demo keeps its own history in the temporary directory. To reuse it, start PavDesk with the same storage and workspace paths. Keep existing template files intact.
