#!/usr/bin/env bash
# Scaleway CLI v2.65.2; environment credentials only, no scw init/config writes.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$script_dir/run_scw.py" "$@"
