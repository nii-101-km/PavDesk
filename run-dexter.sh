#!/usr/bin/env bash
# Standalone Dexter server. No PavDesk chat or desktop access is enabled here.
set -euo pipefail

root="${XDG_DATA_HOME:-$HOME/.local/share}/pavdesk/dexter"
revision=959f53a545d23359ad28ee374ba9b7fcd1718692
server="$root/upstream/server/.venv/bin/dexter-server"
export HF_HOME="$root/hf"
export HF_HUB_DISABLE_IMPLICIT_TOKEN=1

if [[ ${1:-} == --install && $# == 1 ]]; then
    mkdir -p "$root"
    if [[ ! -e "$root/upstream" ]]; then
        git clone https://github.com/Steelman-Labs/dexter.git "$root/upstream"
        git -C "$root/upstream" checkout --detach "$revision"
    fi
    if [[ $(git -C "$root/upstream" rev-parse HEAD) != "$revision" ]]; then
        echo "Existing Dexter checkout differs from the supported revision $revision." >&2
        exit 1
    fi
    cd "$root/upstream/server"
    UV_CACHE_DIR="$root/cache" uv sync --frozen --no-dev
    exit 0
fi

if [[ $# -gt 2 || ${1:-} == -* ]]; then
    echo "Usage: ./run-dexter.sh --install | ./run-dexter.sh [cuda:0] [8765]"
    if [[ ${1:-} == --help ]]; then exit 0; fi
    exit 2
fi
if [[ ! -x "$server" ]]; then
    echo "Run ./run-dexter.sh --install first." >&2
    exit 1
fi
exec "$server" serve --host 127.0.0.1 --device "${1:-cuda:0}" --port "${2:-8765}"
