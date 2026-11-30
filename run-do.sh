#!/usr/bin/env bash
# DigitalOcean runner; credentials are read only by doctl from the environment.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$script_dir/run_do.py" "$@"
