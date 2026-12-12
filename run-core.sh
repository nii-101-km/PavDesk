#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
source_dir="${PAVLUSHA_SRC:-$PWD/../pavlusha-public}"
interpreter="${PAVLUSHA_PYTHON:-$PWD/../../Github-envs/pavlusha-public/bin/python}"
export PYTHONPATH="$source_dir${PYTHONPATH:+:$PYTHONPATH}"
if [[ ${1:-} == test ]]; then
    exec "$interpreter" -B -m unittest discover -s tests -v
fi
exec "$interpreter" -B -m pavlusha_core "$@"
