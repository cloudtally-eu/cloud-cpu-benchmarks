#!/usr/bin/env bash
# EC2 runner; only aws receives environment credentials.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$script_dir/run_aws.py" "$@"
