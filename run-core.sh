#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
interpreter="${PAVDESK_PYTHON:-$PWD/.venv/bin/python}"
if [[ ! -x "$interpreter" ]]; then
    echo "Set up .venv as described in README-core.md or set PAVDESK_PYTHON." >&2
    exit 1
fi
if [[ ${1:-} == test ]]; then
    exec "$interpreter" -B -m unittest discover -s tests -v
fi
if [[ ${1:-} == qwen4 ]]; then
    shift
    set -- --backend ninfer --url http://127.0.0.1:8080/v1 --model qwen4-35b-a3b "$@"
fi
exec "$interpreter" -B -m pavlusha_core "$@"
