#!/usr/bin/env bash
# Optional convenience; creates paid servers only when explicitly invoked.
set -euo pipefail
: "${HCLOUD_TOKEN:?Export HCLOUD_TOKEN; tokens are never stored by this script}"
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
server_type=''; location=''; ssh_key=''; count=1; yes=0; quick=(); outdir=$script_dir/runs; state_dir=$script_dir/runs/state
while (($#)); do
    case $1 in
        --type|--location|--ssh-key|--count|--outdir|--state-dir)
            [[ $# -ge 2 ]] || exit 2
            case $1 in
                --type) server_type=$2 ;; --location) location=$2 ;; --ssh-key) ssh_key=$2 ;;
                --count) count=$2 ;; --outdir) outdir=$2 ;; --state-dir) state_dir=$2 ;;
            esac; shift 2 ;;
        --yes) yes=1; shift ;; --quick) quick=(--quick); shift ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done
[[ -n $server_type && -n $location && -n $ssh_key && $count =~ ^[1-9][0-9]*$ ]] || {
    echo 'Usage: run-hcloud.sh --type TYPE --location LOC --ssh-key EXISTING_NAME [--count N] [--yes] [--quick] [--outdir DIR] [--state-dir DIR]' >&2; exit 2;
}
label_re='^[a-zA-Z0-9][a-zA-Z0-9._-]*$'
[[ $server_type =~ $label_re && $location =~ $label_re ]] || { echo 'TYPE and LOCATION must match [a-zA-Z0-9][a-zA-Z0-9._-]*' >&2; exit 2; }
command -v hcloud >/dev/null
if ! non_benchmark=$(hcloud server list -l '!cloud-bench' -o noheader -o columns=id); then
    echo 'Cannot verify benchmark project; server preflight failed.' >&2
    exit 1
fi
# CLOUD_BENCH_KEEP_SERVERS lists IDs of known unrelated servers (space or comma
# separated); this script never touches them, and any other unlabelled server aborts.
keep=${CLOUD_BENCH_KEEP_SERVERS:-}
read -r -a keep_ids <<< "${keep//,/ }"
for id in "${keep_ids[@]}"; do
    [[ $id =~ ^[0-9]+$ ]] || { echo "CLOUD_BENCH_KEEP_SERVERS: not a server ID: $id" >&2; exit 2; }
done
unexpected=()
while read -r id; do
    [[ -n $id ]] || continue
    [[ " ${keep_ids[*]} " == *" $id "* ]] || unexpected+=("$id")
done <<< "$non_benchmark"
if ((${#unexpected[@]})); then
    echo "project contains non-benchmark servers (${unexpected[*]}); wrong token/project?" >&2
    echo 'If they belong in this project, list their IDs in CLOUD_BENCH_KEEP_SERVERS.' >&2
    exit 1
fi
((count==1)) || echo 'Warning: use fresh VMs at different times of day; --count does not replace that protocol.' >&2
umask 077
mkdir -p "$outdir" "$state_dir"
outdir=$(cd -- "$outdir" && pwd)
state_dir=$(cd -- "$state_dir" && pwd)
run_id=$(date -u +%Y%m%dT%H%M%SZ)-$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')
state=$(mktemp -d "$state_dir/hcloud-$run_id.XXXXXXXX")
python3 - "$state/invocation.json" "$server_type" "$location" "$outdir" <<'PY'
import json,pathlib,sys
pathlib.Path(sys.argv[1]).write_text(json.dumps({'provider':'hetzner','plan':sys.argv[2],
    'region':sys.argv[3],'outdir':sys.argv[4]})+'\n')
PY
ids=$state/server-ids
: > "$ids"
create_pid=''
names=()
exec 3<&0
record_created() {
    local response=$1
    python3 - "$response" "$ids" <<'PY'
import json,pathlib,sys
try:
    server=json.loads(pathlib.Path(sys.argv[1]).read_text())['server']
    identity=int(server['id'])
    with open(sys.argv[2],'a') as f: f.write(f'{identity}\n'); f.flush()
except (OSError,ValueError,KeyError,TypeError): sys.exit(1)
PY
}
cleanup() {
    local rc=$? id name recovery_ok=0
    trap - EXIT INT TERM
    set +e
    # A signal during create must not race cleanup against the API response.
    if [[ -n $create_pid ]]; then wait "$create_pid" 2>/dev/null || true; fi
    for response in "$state"/create-*.json; do
        if [[ -s $response ]]; then record_created "$response" || true; fi
    done
    # Recover a created server if the CLI was interrupted after its API request.
    # Only this invocation's unguessable label is considered, then persisted.
    if hcloud server list --selector "cloud-bench=$run_id" -o json </dev/null > "$state/recovery.json"; then
        if python3 - "$state/recovery.json" "$ids" <<'PY'
import json,pathlib,sys
p=pathlib.Path(sys.argv[2]); ids=set(p.read_text().splitlines())
for server in (json.loads(pathlib.Path(sys.argv[1]).read_text()) or []): ids.add(str(int(server['id'])))
p.write_text(''.join(x+'\n' for x in sorted(ids)))
PY
        then recovery_ok=1; fi
    fi
    if [[ -s $ids ]]; then
        while IFS= read -r id; do
            [[ $id =~ ^[0-9]+$ ]] || continue
            if ! grep -Fxq "$id" "$state/deleted-ids" 2>/dev/null &&
               ! grep -Fxq "$id" "$state/attempted-ids" 2>/dev/null; then
                delete_server "$id" || true
            fi
        done < "$ids"
    fi
    while IFS= read -r id; do
        [[ $id =~ ^[0-9]+$ ]] || continue
        if ! grep -Fxq "$id" "$state/deleted-ids" 2>/dev/null; then
            printf 'Server left behind; run: hcloud server delete %s\n' "$id" >&2
            ((rc != 0)) || rc=1
        fi
    done < <(sort -u "$ids")
    if (( ! recovery_ok )); then
        for name in "${names[@]}"; do
            printf 'If creation reached the API, check and remove: hcloud server delete %s\n' "$name" >&2
        done
    fi
    echo "State retained: $state" >&2
    exit "$rc"
}
# Metrics never prevent deletion, including when collection did not finish.
save_host_metrics() {
    local id=$1 collected created pending
    if [[ ! -s $state/collected-$id.path ]]; then
        echo "Host CPU metrics unavailable for server $id: no collected run directory." >&2
        return 0
    fi
    IFS= read -r collected < "$state/collected-$id.path"
    if [[ ! -d $collected || ! -f $collected/meta.json ]]; then
        echo "Host CPU metrics unavailable for server $id: collected run is missing." >&2
        return 0
    fi
    if ! created=$(python3 - "$state" "$id" <<'PY'
import json,pathlib,sys
for path in pathlib.Path(sys.argv[1]).glob('create-*.json'):
    try: server=json.loads(path.read_text())['server']
    except (OSError,ValueError,KeyError,TypeError): continue
    if str(server.get('id'))==sys.argv[2] and server.get('created'):
        print(server['created']); break
else: sys.exit(1)
PY
    ); then
        echo "Host CPU metrics unavailable for server $id: creation time is missing." >&2
        return 0
    fi
    if ! pending=$(mktemp "$collected/.host-cpu.XXXXXXXX"); then
        echo "Saving host CPU metrics failed for server $id." >&2
        return 0
    fi
    if hcloud server metrics --type cpu --start "$created" --end "$(date -u +%FT%TZ)" "$id" -o json --http-timeout 20s </dev/null > "$pending" &&
       python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$pending" &&
       mv -- "$pending" "$collected/host-cpu.json"; then
        echo "Saved host CPU metrics: $collected/host-cpu.json" >&2
    else
        rm -f -- "$pending"
        echo "Saving host CPU metrics failed for server $id; deletion will continue." >&2
    fi
    return 0
}
delete_server() {
    local id=$1 answer=y attempt
    if (( ! yes )); then
        read -r -p "Delete server $id? [y/N] " answer <&3 || answer=''
    fi
    if [[ $answer =~ ^[yY]$ ]]; then
        printf '%s\n' "$id" >> "$state/attempted-ids"
        save_host_metrics "$id"
        for attempt in 1 2 3; do
            if hcloud server delete "$id" </dev/null; then
                printf '%s\n' "$id" >> "$state/deleted-ids"
                return 0
            fi
            case $attempt in
                1) sleep 5 ;;
                2) sleep 15 ;;
            esac
        done
    else
        printf '%s\n' "$id" >> "$state/attempted-ids"
    fi
    return 1
}
# Set before the first creation, including failures or cancellation.
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
"$script_dir/make-user-data.sh" --provider hetzner --plan "$server_type" --region "$location" "${quick[@]}" > "$state/user-data.yaml"
for ((i=1;i<=count;i++)); do
    name=cloud-bench-$run_id-$i
    names+=("$name")
    response=$state/create-$i.json
    hcloud server create --name "$name" --type "$server_type" --location "$location" \
        --image ubuntu-24.04 --ssh-key "$ssh_key" --label "cloud-bench=$run_id" \
        --user-data-from-file "$state/user-data.yaml" -o json </dev/null > "$response" &
    create_pid=$!
    wait "$create_pid"; create_pid=''
    record_created "$response"
    ip=$(python3 - "$response" <<'PY'
import json,sys
print(json.load(open(sys.argv[1]))['server']['public_net']['ipv4']['ip'])
PY
)
    id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["server"]["id"])' "$response")
    collect_rc=0
    collected=$("$script_dir/collect.sh" --known-hosts "$state/known_hosts" "root@$ip" "$outdir") || collect_rc=$?
    if [[ -n $collected && -f $collected/meta.json ]]; then
        printf '%s\n' "$collected" > "$state/collected-$id.path"
        printf '%s\n' "$collected"
    fi
    ((collect_rc==0)) || exit "$collect_rc"
    delete_server "$id" || exit 1
done
