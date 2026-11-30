#!/usr/bin/env bash
# OVHcloud Public Cloud runner; OpenStackClient 10.5.0, environment auth only.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$script_dir/run_ovh.py" "$@"
