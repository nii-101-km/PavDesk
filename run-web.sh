#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
exec "${PAVDESK_PYTHON:-$PWD/.venv/bin/python}" -B -m pavdesk_web "$@"
