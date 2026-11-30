#!/usr/bin/env bash
# COLLECT_TIMEOUT seconds (default 4 hours).
set -euo pipefail
umask 077
known_hosts=''
if [[ ${1:-} == --known-hosts ]]; then [[ $# -ge 3 ]] || exit 2; known_hosts=$2; shift 2; fi
[[ $# == 2 ]] || { echo 'Usage: collect.sh [--known-hosts FILE] <ssh-target> <outdir>' >&2; exit 2; }
target=$1; outdir=$2
[[ $target != -* ]] || { echo 'Invalid SSH target' >&2; exit 2; }
timeout_seconds=${COLLECT_TIMEOUT:-14400}
[[ $timeout_seconds =~ ^[1-9][0-9]*$ ]] || exit 2
key=${CLOUD_BENCH_SSH_KEY-$HOME/.ssh/cloud-bench}
identity_opts=()
if [[ -f $key ]]; then
    identity_opts=(-i "$key" -o IdentitiesOnly=yes)
elif [[ ${CLOUD_BENCH_SSH_KEY+x} ]]; then
    echo "CLOUD_BENCH_SSH_KEY file does not exist: $key" >&2
    exit 2
fi
mkdir -p "$outdir"
tmp=$(mktemp -d "$outdir/.collect.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
if [[ -z $known_hosts ]]; then known_hosts=$tmp/known_hosts; fi
# Refuse to connect unless first-use trust can actually be persisted.
: >> "$known_hosts"
ssh_opts=("${identity_opts[@]}" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=$known_hosts")
start=$SECONDS
auth_failures=0
while :; do
    if ssh "${ssh_opts[@]}" "$target" 'test -s /root/bench-done' 2>"$tmp/ssh.err"; then break; fi
    if grep -Eqi 'REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed|host key mismatch' "$tmp/ssh.err"; then
        cat "$tmp/ssh.err" >&2; echo 'SSH host key mismatch; stopping collection.' >&2; exit 1
    fi
    if grep -Fqi 'Permission denied (publickey)' "$tmp/ssh.err"; then
        auth_failures=$((auth_failures+1))
        if ((auth_failures>=3)); then
            cat "$tmp/ssh.err" >&2
            echo 'SSH public-key authentication failed three consecutive times; check the benchmark identity and ssh-agent.' >&2
            exit 1
        fi
    else
        auth_failures=0
    fi
    ((SECONDS-start < timeout_seconds)) || { echo 'Collect timed out.' >&2; exit 1; }
    sleep 10
done
scp "${ssh_opts[@]}" "$target:/root/bench-results.tar.gz" "$tmp/results.tar.gz"
# Validate archive paths and reject links before extracting an untrusted guest archive.
python3 - "$tmp/results.tar.gz" "$outdir" <<'PY'
import json,pathlib,re,shutil,sys,tarfile,tempfile
archive,outdir=map(pathlib.Path,sys.argv[1:])
safe=re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*\Z')
with tarfile.open(archive,'r:gz') as tar, tempfile.TemporaryDirectory(dir=outdir) as staging:
    members=tar.getmembers()
    for m in members:
        p=pathlib.PurePosixPath(m.name)
        if p.is_absolute() or '..' in p.parts or not (m.isfile() or m.isdir()):
            raise SystemExit(f'Unsafe archive member: {m.name}')
    tar.extractall(staging,members=members,filter='data' if sys.version_info >= (3,12) else None)
    metas=list(pathlib.Path(staging).glob('*/meta.json'))
    if len(metas)!=1: raise SystemExit('Expected exactly one run in archive')
    meta=json.loads(metas[0].read_text())
    labels=[meta.get(k,'') for k in ['provider','plan','run_id']]
    if not all(isinstance(x,str) and safe.fullmatch(x) for x in labels): raise SystemExit('Invalid run labels')
    if metas[0].parent.name!=meta['run_id']: raise SystemExit('Run ID differs from archive directory')
    summary=metas[0].parent/'summary.json'
    rows=json.loads(summary.read_text()) if summary.exists() else []
    success=any(r.get('status')=='ok' and r.get('test')!='setup' for r in rows)
    (pathlib.Path(sys.argv[1]).parent/'status').write_text(json.dumps({'exit_code':meta.get('exit_code',1),'success':success}))
    destination=outdir.joinpath(*labels)
    if destination.exists(): raise SystemExit(f'Refusing to overwrite {destination}')
    destination.parent.mkdir(parents=True,exist_ok=True)
    shutil.move(str(metas[0].parent),destination)
    print(destination)
PY
if ! python3 - "$tmp/status" <<'PY'
import json,sys
s=json.load(open(sys.argv[1])); sys.exit(0 if s['exit_code']==0 and s['success'] else 1)
PY
then echo 'Benchmark bundle collected, but the benchmark failed or no measured test succeeded.' >&2; exit 1; fi
