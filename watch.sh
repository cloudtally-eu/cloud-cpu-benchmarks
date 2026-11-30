#!/usr/bin/env bash
# Follow a cloud-bench guest log. This script never calls hcloud or writes metrics.
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
target=''; known_hosts=''; state=''; plan=''
timeout=${WATCH_TIMEOUT:-14400}
usage() { echo 'Usage: watch.sh [--state DIR] [--plan PLAN] [--target root@IP --known-hosts FILE]'; }
while (($#)); do
    case $1 in
        --target|--known-hosts|--state|--plan)
            [[ $# -ge 2 && -n $2 ]] || { usage >&2; exit 2; }
            case $1 in
                --target) target=$2 ;; --known-hosts) known_hosts=$2 ;;
                --state) state=$2 ;; --plan) plan=$2 ;;
            esac
            shift 2 ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
[[ $timeout =~ ^[1-9][0-9]*$ ]] || { echo 'WATCH_TIMEOUT must be a positive integer.' >&2; exit 2; }

key=${CLOUD_BENCH_SSH_KEY-$HOME/.ssh/cloud-bench}
identity_opts=()
if [[ -f $key ]]; then
    identity_opts=(-i "$key" -o IdentitiesOnly=yes)
elif [[ ${CLOUD_BENCH_SSH_KEY+x} ]]; then
    echo "CLOUD_BENCH_SSH_KEY file does not exist: $key" >&2
    exit 2
fi

wait_file() {
    local path=$1 label=$2 start=$SECONDS
    while [[ ! -s $path ]]; do
        ((SECONDS-start < timeout)) || { echo "Timed out waiting for $label: $path" >&2; return 1; }
        sleep 2
    done
}

read_plan() {
    local dir=$1
    if [[ -s $dir/invocation.json ]]; then
        python3 -I - "$dir/invocation.json" <<'PY'
import json,sys
try:
    value=json.load(open(sys.argv[1]))
    if value.get('provider') == 'hetzner': print(value.get('plan',''))
except (OSError, ValueError, AttributeError): pass
PY
        return
    fi
    local file
    for file in "$dir"/create-*.json; do
        [[ -s $file ]] || continue
        python3 -I - "$file" <<'PY'
import json,sys
try: print(json.load(open(sys.argv[1]))['server']['server_type']['name'])
except (OSError,ValueError,KeyError,TypeError): pass
PY
        return
    done
}

choose_state() {
    local requested=$1 candidate selected='' best=0 value plan_value match best_match=0
    local -a dirs=()
    if [[ -n $requested ]]; then
        if [[ -d $requested ]]; then
            if [[ ${requested##*/} == hcloud-* ]]; then
                dirs+=("$requested")
            else
                while IFS= read -r candidate; do dirs+=("$candidate"); done < <(find "$requested" -type d -name 'hcloud-*' -print)
            fi
        fi
    else
        while IFS= read -r candidate; do dirs+=("$candidate"); done < <(find "$script_dir" -type d -name 'hcloud-*' -print)
    fi
    local -a active=()
    for candidate in "${dirs[@]}"; do
        [[ -d $candidate && $candidate == *hcloud-* ]] || continue
        [[ -e $candidate/deleted-ids ]] && continue
        plan_value=$(read_plan "$candidate")
        [[ -z $plan || -z $plan_value || $plan_value == "$plan" ]] || continue
        match=0
        [[ -z $plan || $plan_value == "$plan" ]] && match=1
        # invocation.json is written at launch, so later create/delete activity
        # cannot make an older invocation look newer.
        value=$(stat -c %Y "$candidate/invocation.json" 2>/dev/null || stat -c %Y "$candidate" 2>/dev/null || echo 0)
        active+=("$candidate")
        if ((match > best_match)) || { ((match == best_match)) &&
             { ((value > best)) || { ((value == best)) && [[ $candidate > $selected ]]; }; }; }; then
            best_match=$match; best=$value; selected=$candidate
        fi
    done
    if ((${#active[@]} > 1)); then
        echo 'Multiple active watcher candidates:' >&2
        for candidate in "${active[@]}"; do
            printf '  %s (plan=%s)\n' "$candidate" "$(read_plan "$candidate")" >&2
        done
        if [[ -z $requested && -z $plan ]]; then
            echo 'several runs active; pass --plan PLAN or --state DIR' >&2
            return 2
        fi
    fi
    printf '%s\n' "$selected"
}

watch_guest() {
    local remote=$1 kh=$2 start=$SECONDS
    wait_file "$kh" 'known_hosts' || return 1
    local err completion rc line ssh_pid=''
    err=$(mktemp); completion=$(mktemp)
    rm -f -- "$completion"
    trap 'if [[ -n ${ssh_pid:-} ]]; then kill "$ssh_pid" 2>/dev/null || true; wait "$ssh_pid" 2>/dev/null || true; fi; rm -f -- "$err" "$completion"' RETURN
    # The guest waits out cloud-init races, follows the log, and exits on its marker.
    # The guest-side variables and command substitutions must expand remotely.
    # shellcheck disable=SC2016
    local remote_script='cleanup(){ [[ -z ${p:-} ]] || { kill "$p" 2>/dev/null || true; wait "$p" 2>/dev/null || true; }; }; trap cleanup EXIT; trap "exit 129" HUP; trap "exit 130" INT; trap "exit 143" TERM; while [[ ! -s /root/bench-done && -z $(find /root/bench -path "*/raw/harness.log" -type f -print -quit 2>/dev/null) ]]; do sleep 2; done; f=$(find /root/bench -path "*/raw/harness.log" -type f -print -quit 2>/dev/null); if [[ -n $f ]]; then tail -n 200 --sleep-interval=0.2 -f "$f" & p=$!; fi; while [[ ! -s /root/bench-done ]]; do sleep 0.2; done; sleep 0.25; cleanup; p=; echo __CLOUDBENCH_DONE__'
    set +e
    exec {ssh_fd}< <(timeout "$timeout" ssh "${identity_opts[@]}" -o BatchMode=yes -o UserKnownHostsFile="$kh" -o StrictHostKeyChecking=yes "$remote" "$remote_script" 2>"$err")
    ssh_pid=$!
    while IFS= read -r -u "$ssh_fd" line; do
        if [[ $line =~ ^Starting || $line == *gap* || $line =~ ^Finished ]]; then printf '%s\n' "$line"; fi
        if [[ $line == __CLOUDBENCH_DONE__ || $line =~ ^Finished[[:space:]] ]]; then printf '1\n' > "$completion"; fi
    done
    exec {ssh_fd}<&-
    wait "$ssh_pid"
    rc=$?
    ssh_pid=''
    set -e
    if grep -Eqi 'REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed|Permission denied' "$err"; then
        cat "$err" >&2
        return 1
    fi
    if [[ -e $completion ]]; then
        return 0
    fi
    local collected_path="${state:+$state/collected-$id.path}"
    if ((rc != 0)) && grep -Eqi 'Connection (closed|reset|timed out|refused)|No route to host|Network is unreachable' "$err" &&
       [[ -n $collected_path && -s $collected_path ]] && python3 -I - "$collected_path" <<'PY'
import json,pathlib,sys
try:
    location=pathlib.Path(pathlib.Path(sys.argv[1]).read_text().strip())
    meta=json.loads((location/'meta.json').read_text())
    rows=json.loads((location/'summary.json').read_text())
    success=any(r.get('status') == 'ok' and r.get('test') != 'setup' for r in rows)
    if location.is_absolute() and meta.get('exit_code') == 0 and success: sys.exit(0)
except (OSError,ValueError,TypeError): pass
sys.exit(1)
PY
    then
        echo 'Validated collected results indicate successful completion.' >&2
        return 0
    fi
    cat "$err" >&2
    echo "SSH ended with status $rc before guest completion was observed." >&2
    return 1
}

if [[ -n $target || -n $known_hosts ]]; then
    [[ -n $target && -n $known_hosts && $target != -* && -z $state && -z $plan ]] || { usage >&2; exit 2; }
    [[ ! -e $known_hosts || -r $known_hosts ]] || { echo 'Known-hosts file must be readable.' >&2; exit 2; }
    watch_guest "$target" "$known_hosts"
    exit $?
fi

if [[ -n $state && -e $state/deleted-ids ]]; then
    echo 'Selected state is complete; server was deleted.' >&2
    exit 0
fi
start=$SECONDS
while :; do
    selected=$(choose_state "$state")
    if [[ -n $selected ]]; then
        if [[ -z $plan ]]; then break; fi
        selected_plan=$(read_plan "$selected")
        [[ -z $selected_plan ]] && :
        [[ $selected_plan == "$plan" ]] && break
    fi
    ((SECONDS-start < timeout)) || { echo 'Timed out waiting for a matching active state.' >&2; exit 1; }
    sleep 2
done
state=$selected
while :; do
    # Select the newest non-deleted create response, including a response still being written.
    create=''; id=''; latest_n=0
    for response in "$selected"/create-*.json; do
        [[ -e $response ]] || continue
        index=${response##*/create-}; index=${index%.json}
        [[ $index =~ ^[1-9][0-9]*$ ]] || continue
        if ((index > latest_n)); then
            create=$response; latest_n=$index
        fi
    done
    if [[ -n $create ]]; then
        id=$(python3 -I - "$create" <<'PY'
import json,sys
try: print(json.load(open(sys.argv[1]))['server']['id'])
except (OSError,ValueError,KeyError,TypeError): pass
PY
)
        if [[ -n $id ]]; then
            if grep -Fxq "$id" "$selected/deleted-ids" 2>/dev/null; then
                echo 'Selected state is complete; server was deleted.' >&2
                exit 0
            fi
            break
        fi
    fi
    if [[ -z $create && -e $selected/deleted-ids ]]; then
        echo 'Selected state is complete; server was deleted.' >&2
        exit 0
    fi
    ((SECONDS-start < timeout)) || { echo 'Timed out waiting for a completed create response.' >&2; exit 1; }
    sleep 2
done

while :; do
    parsed=$(python3 -I - "$create" <<'PY'
import json,sys
try:
    s=json.load(open(sys.argv[1]))['server']
    print(s['public_net']['ipv4']['ip'])
except (OSError,ValueError,KeyError,TypeError): pass
PY
)
    [[ -n $parsed ]] && break
    ((SECONDS-start < timeout)) || { echo "Timed out waiting for valid create response: $create" >&2; exit 1; }
    sleep 2
done
ip=$parsed
echo "state=$selected server=$id ip=$ip" >&2
watch_guest "root@$ip" "$selected/known_hosts"
