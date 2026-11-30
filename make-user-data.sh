#!/usr/bin/env bash
# Emits JSON-compatible YAML; no shell interpolation of labels.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python3 - "$script_dir/bench.sh" "$@" <<'PY'
import argparse,base64,gzip,json,pathlib,re,sys
p=argparse.ArgumentParser()
p.add_argument('--provider',required=True); p.add_argument('--plan',required=True); p.add_argument('--region',required=True)
p.add_argument('--quick',action='store_true')
args=p.parse_args(sys.argv[2:])
safe=re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*\Z')
for key in ('provider','plan','region'):
    if not safe.fullmatch(getattr(args,key)):
        p.error(f'--{key} must match [a-zA-Z0-9][a-zA-Z0-9._-]*')
command=['bash','/root/bench.sh','--provider',args.provider,'--plan',args.plan,'--region',args.region]
if args.quick: command.append('--quick')
source=pathlib.Path(sys.argv[1]).read_bytes()
encoded=base64.b64encode(gzip.compress(source,mtime=0)).decode('ascii')
payload={'write_files':[{'path':'/root/bench.sh','permissions':'0700','owner':'root:root',
      'encoding':'gz+b64','content':encoded}],'runcmd':[command]}
output='#cloud-config\n'+json.dumps(payload,indent=2)+'\n'
if len(output.encode()) >= 16384: p.error('generated user-data must be smaller than 16384 bytes')
sys.stdout.write(output)
PY
