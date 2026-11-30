#!/usr/bin/env bash
# Ubuntu 24.04 guest benchmark. Setup is untimed; all measured output is retained.
set -uo pipefail
export LC_ALL=C DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
provider=${PROVIDER:-}; plan=${PLAN:-}; region=${REGION:-}; quick=0
while (($#)); do
    case $1 in
        --provider|--plan|--region) key=${1#--}; [[ $# -ge 2 ]] || exit 2; printf -v "$key" '%s' "$2"; shift 2 ;;
        --quick) quick=1; shift ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $EUID == 0 ]] || { echo 'Run as root in a fresh Ubuntu 24.04 guest.' >&2; exit 2; }
# shellcheck source=/dev/null
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]] || { echo 'Ubuntu 24.04 required.' >&2; exit 2; }
run_id=$(date -u +%Y%m%dT%H%M%SZ)-$(cat /proc/sys/kernel/random/uuid)
run=/root/bench/$run_id
mkdir -p "$run/raw"
rm -f /root/bench-done
exec 3>&1 4>&2
exec > >(tee "$run/raw/harness.log") 2>&1
tee_pid=$!
start_utc=$(date -u +%FT%TZ)
cp -- "$0" "$run/raw/bench.sh"
printf '[]\n' > "$run/summary.json"
# Bootstrap metadata makes even an apt/download failure collectible.
quick_json=false; ((quick)) && quick_json=true
# Invalid labels must still yield safe bootstrap JSON and a collectible error.
meta_provider=invalid-label; meta_plan=invalid-label; meta_region=invalid-label
for key in provider plan region; do
    value=${!key}
    [[ $value =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]] || value=invalid-label
    printf -v "meta_$key" '%s' "$value"
done
printf '{"run_id":"%s","provider":"%s","plan":"%s","region":"%s","start_utc":"%s","quick":%s,"test_order":[]}\n' \
    "$run_id" "$meta_provider" "$meta_plan" "$meta_region" "$start_utc" "$quick_json" > "$run/meta.json"
sampler_pid=''; source_tree=''; pgdir=''
pgsocket=/run/cloud-bench-pg
pgbin=/usr/lib/postgresql/16/bin
# Install/bootstrap failures are recorded too; finalization still makes a collectible bundle.
finish() {
    local exit_code=$?
    trap - EXIT INT TERM
    if [[ -n $sampler_pid ]]; then
        touch "$run/.sampler-stop"
        wait "$sampler_pid" 2>/dev/null || true
    fi
    if [[ -n $pgdir && -s $pgdir/postmaster.pid ]]; then
        runuser -u postgres -- "$pgbin/pg_ctl" -D "$pgdir" -m fast -w stop >> "$run/raw/pg-stop.txt" 2>&1 || true
    fi
    [[ -n $pgdir && -f $pgdir/server.log ]] && cp "$pgdir/server.log" "$run/raw/pg-server.log"
    [[ -z $source_tree ]] || rm -rf -- "$source_tree"
    [[ -z $pgdir ]] || rm -rf -- "$pgdir"
    rm -rf -- "$pgsocket"
    rm -f -- "$run/linux.tar.xz"
    if command -v python3 >/dev/null; then
        python3 - "$run" "$exit_code" <<'PY'
import datetime, json, math, pathlib, sys, time
p=pathlib.Path(sys.argv[1]); code=int(sys.argv[2])
meta_path=p/'meta.json'
m=json.loads(meta_path.read_text()) if meta_path.exists() else {'run_id':p.name}
m['end_utc']=datetime.datetime.now(datetime.timezone.utc).isoformat()
m['exit_code']=code
for gap in m.get('idle_gaps', []):
    if gap.get('end_monotonic') is None:
        gap.update(end_utc=m['end_utc'],end_monotonic=time.monotonic(),status='interrupted')
        gap['duration_seconds']=gap['end_monotonic']-gap['start_monotonic']
rows=json.loads((p/'summary.json').read_text())
if code:
    rows.append({'test':'setup','status':'error','error':f'harness exited {code}; see raw/harness.log','metrics':{}})
samples=[]
for line in (p/'raw/contention.jsonl').read_text().splitlines() if (p/'raw/contention.jsonl').exists() else []:
    try: samples.append(json.loads(line))
    except json.JSONDecodeError: pass

def stats(items):
    if not items: return {'samples':0,'mean_steal':None,'p95_steal':None,'mean_idle':None}
    steal=sorted(s['steal'] for s in items)
    return {'samples':len(items),'mean_steal':sum(steal)/len(steal),
            'p95_steal':steal[math.ceil(.95*len(steal))-1],
            'mean_idle':sum(s['idle'] for s in items)/len(items)}
for row in rows:
    if 'start_utc' in row:
        a,b=row['start_monotonic'],row['end_monotonic']
        row['contention']=stats([s for s in samples if a <= s['monotonic'] <= b])
windows=[(r['start_monotonic'],r['end_monotonic']) for r in rows if 'start_monotonic' in r]
m['contention']=stats([s for s in samples if any(a <= s['monotonic'] <= b for a,b in windows)])
m['test_order']=list(dict.fromkeys(r['test'] for r in rows if r.get('test')!='setup'))
m['test_contention']={}
for test in dict.fromkeys(r['test'] for r in rows if 'start_utc' in r):
    selected=[r for r in rows if r['test']==test and 'start_utc' in r]
    spans=[(r['start_monotonic'],r['end_monotonic']) for r in selected]
    m['test_contention'][test]=stats([s for s in samples if any(a <= s['monotonic'] <= b for a,b in spans)])
meta_path.write_text(json.dumps(m,indent=2)+'\n')
(p/'summary.json').write_text(json.dumps(rows,indent=2)+'\n')
PY
    else
        printf '[{"test":"setup","status":"error","metrics":{},"error":"bootstrap failed before Python was installed; see raw/harness.log"}]\n' > "$run/summary.json"
        printf '{"run_id":"%s","provider":"%s","plan":"%s","region":"%s","start_utc":"%s","end_utc":"%s","quick":%s,"exit_code":%s,"test_order":[]}\n' \
            "$run_id" "$meta_provider" "$meta_plan" "$meta_region" "$start_utc" "$(date -u +%FT%TZ)" "$quick_json" "$exit_code" > "$run/meta.json"
    fi
    # No writer may retain the tee pipe or mutate raw files during tar.
    exec 1>&3 2>&4
    wait "$tee_pid" || true
    if tar -czf /root/bench-results.tar.gz -C /root/bench "$run_id/meta.json" "$run_id/summary.json" "$run_id/raw"; then
        printf '%s\n' "$run_id" > /root/bench-done
    else
        echo 'Failed to create results archive.' >&2
        exit_code=1
    fi
    exit "$exit_code"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for label in "$provider" "$plan" "$region"; do
    [[ $label =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]] || { echo 'Labels must use letters, numbers, dot, dash or underscore.' >&2; exit 2; }
done
# MUST precede every apt call, including update.
for unit in apt-daily.timer apt-daily-upgrade.timer apt-daily.service apt-daily-upgrade.service unattended-upgrades.service; do
    systemctl stop "$unit" 2>/dev/null || true
    systemctl mask "$unit" 2>/dev/null || true
done
lock_start=$SECONDS
while lslocks --raw --noheadings --output PATH | awk '
    /^\/var\/lib\/dpkg\/lock(-frontend)?$/ || /^\/var\/lib\/apt\/lists\/lock$/ || /^\/var\/cache\/apt\/archives\/lock$/ {busy=1}
    END {exit !busy}'; do
    ((SECONDS-lock_start < 300)) || { echo 'Timed out waiting for package locks.'; exit 1; }
    sleep 1
done
printf 'man-db man-db/auto-update boolean false\n' | debconf-set-selections || exit 1
apt-get -o DPkg::Lock::Timeout=300 update || exit 1
apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends \
    python3 ca-certificates curl xz-utils p7zip-full build-essential gcc-riscv64-linux-gnu \
    bc bison flex libssl-dev libelf-dev cpio kmod postgresql-16 postgresql-client-16 \
    mbw sysbench sysstat time || exit 1
apt-get -o DPkg::Lock::Timeout=300 clean || exit 1
pg_ctlcluster 16 main stop 2>/dev/null || true
threads=$(nproc)
sustained_seconds=1200; tail_seconds=300; pg_seconds=60; warm_seconds=30
pg_scale=50; buffers=1GB; sys_seconds=30; mb_size=256; seven_args=()
gap_after_sustained=120; gap_between_blocks=60; gap_between_compiles=120
kernel_target=vmlinux; kernel_repetitions=2; kernel_build_target=$kernel_target
if ((quick)); then
    sustained_seconds=120; tail_seconds=30; pg_seconds=3; warm_seconds=2
    pg_scale=1; buffers=128MB; sys_seconds=2; mb_size=16; seven_args=(-md20)
    gap_after_sustained=2; gap_between_blocks=1; gap_between_compiles=1
    kernel_build_target=init/main.o
fi
kernel_version=6.6.60
kernel_sha256=52f9e32d5082ab94253447fd66670d0c3bb765cfcb99b0bf61d1b8eae25952ef
source_tree=$run/linux-$kernel_version
kernel_url=https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-$kernel_version.tar.xz
curl -fL --retry 3 "$kernel_url" -o "$run/linux.tar.xz" || exit 1
printf '%s  %s\n' "$kernel_sha256" "$run/linux.tar.xz" | sha256sum -c - || exit 1
tar -xf "$run/linux.tar.xz" -C "$run" || exit 1
rm "$run/linux.tar.xz"
# Keep the complete installed package manifest, including dependencies.
dpkg-query -W -f='${binary:Package}\t${Version}\n' > "$run/raw/packages.tsv"
{
    7z i; make --version; gcc --version; riscv64-linux-gnu-gcc --version
    /usr/lib/postgresql/16/bin/postgres --version; pgbench --version
    sysbench --version; mpstat -V; /usr/bin/time --version; python3 --version
    curl --version; tar --version; xz --version; bash --version; lscpu --version
    mbw -h
} > "$run/raw/tool-versions.txt" 2>&1
lscpu -J > "$run/raw/lscpu.json" 2>&1 || true
lsblk -o NAME,SIZE,ROTA,MODEL > "$run/raw/lsblk.txt" 2>&1 || true
sync_start=$SECONDS
while :; do
    timedatectl show -p NTPSynchronized --value > "$run/raw/time-sync.txt" 2>&1 || true
    [[ $(cat "$run/raw/time-sync.txt") == yes ]] && break
    [[ -d /run/systemd/system ]] || break
    ((SECONDS-sync_start < 120)) || break
    sleep 5
done
sync_wait=$((SECONDS-sync_start))
python3 - "$run" "$provider" "$plan" "$region" "$start_utc" "$quick" "$threads" "$kernel_sha256" "$sustained_seconds" "$tail_seconds" "$sync_wait" "$gap_after_sustained" "$gap_between_blocks" "$gap_between_compiles" "$kernel_target" "$kernel_repetitions" "$kernel_build_target" <<'PY'
import json, pathlib, platform, subprocess, sys
p=pathlib.Path(sys.argv[1])
def read(path):
    try: return pathlib.Path(path).read_text().strip()
    except OSError: return None
info=read('/proc/cpuinfo') or ''
flags=set(next((l.split(':',1)[1] for l in info.splitlines() if l.startswith(('flags','Features'))),'').split())
try: cpu=json.loads((p/'raw/lscpu.json').read_text())
except (ValueError,OSError): cpu=None
# CPU_MODEL_START -- exercised with an arm64 lscpu fixture.
def cpu_model(cpu, info):
    fields={}
    def visit(rows):
        for row in rows:
            fields[row.get('field','').strip().rstrip(':')]=row.get('data')
            visit(row.get('children', []))
    visit((cpu or {}).get('lscpu', []))
    for field in ('Model name','BIOS Model name'):
        if fields.get(field): return fields[field]
    proc=dict(l.split(':',1) for l in info.splitlines() if ':' in l)
    proc={k.strip():v.strip() for k,v in proc.items()}
    return proc.get('model name') or ':'.join(proc.get(k,'unknown') for k in ('CPU implementer','CPU part'))
# CPU_MODEL_END
model=cpu_model(cpu, info)
try: virt=subprocess.run(['systemd-detect-virt'],text=True,capture_output=True).stdout.strip() or 'unavailable'
except FileNotFoundError: virt='unavailable'
sync=(p/'raw/time-sync.txt').read_text().strip()
meta=dict(zip(['provider','plan','region','start_utc'],sys.argv[2:6]))
meta.update(run_id=p.name,quick=bool(int(sys.argv[6])),nproc=int(sys.argv[7]),
    mem_total_kib=int(next(l.split()[1] for l in (read('/proc/meminfo') or '').splitlines() if l.startswith('MemTotal:'))),
    cpu_model=model,lscpu=cpu,kernel=platform.release(),virtualization=virt,
    dmi_product=read('/sys/class/dmi/id/product_name'),
    cpu_flags={f:f in flags for f in ['avx2','avx512f','sha_ni','aes']},
    arm_crypto_flags={f:f in flags for f in ['sha1','sha2','aes']},
    vulnerabilities={f.name:read(f) for f in pathlib.Path('/sys/devices/system/cpu/vulnerabilities').glob('*')},
    thp=read('/sys/kernel/mm/transparent_hugepage/enabled'),lsblk=(p/'raw/lsblk.txt').read_text(),
    packages=(p/'raw/packages.tsv').read_text().splitlines(),tool_versions=(p/'raw/tool-versions.txt').read_text(),
    kernel_source={'version':'6.6.60','sha256':sys.argv[8],'checksum_source':'https://cdn.kernel.org/pub/linux/kernel/v6.x/sha256sums.asc'},
    cross_toolchain_evidence={'url':'https://packages.ubuntu.com/noble/gcc-riscv64-linux-gnu','version':'4:13.2.0-7ubuntu1','architectures':['amd64','arm64']},
    sustained={'duration_seconds':int(sys.argv[9]),'tail_seconds':int(sys.argv[10])},
    gap_settings={'after_sustained_seconds':int(sys.argv[12]),'between_blocks_seconds':int(sys.argv[13]),
                  'between_compiles_seconds':int(sys.argv[14])},idle_gaps=[],
    kernel_compile={'target':sys.argv[15],'repetitions':int(sys.argv[16]),'executed_target':sys.argv[17]},
    test_order=[],
    time_sync={'synchronized':sync=='yes','raw':sync,'wait_seconds':int(sys.argv[11])},
    container_note='nproc honors affinity; MemTotal and mpstat may describe the host' if virt in ('docker','podman','lxc') else None)
(p/'meta.json').write_text(json.dumps(meta,indent=2)+'\n')
PY
if [[ $(cat "$run/raw/time-sync.txt") != yes ]]; then
    echo 'Clock synchronization not confirmed; recorded, continuing with monotonic timing.'
fi
# Whole-run sampler: mpstat is retained as independent valid JSON blocks.
sample() {
    local seq=0 child='' pending=''
    trap '[[ -z $child ]] || { kill "$child" 2>/dev/null || true; wait "$child" 2>/dev/null || true; }; [[ -z $pending ]] || rm -f "$pending"; exit 0' TERM INT
    while [[ ! -f $run/.sampler-stop ]]; do
        seq=$((seq+1)); pending=$run/raw/mpstat-$seq.tmp
        timeout 10 mpstat -o JSON 5 1 > "$pending" &
        child=$!
        if wait "$child" && python3 - "$pending" >> "$run/raw/contention.jsonl" <<'PY'
import json,sys,time
with open(sys.argv[1]) as f: doc=json.load(f)
s=doc['sysstat']['hosts'][0]['statistics'][0]['cpu-load'][0]
print(json.dumps({'epoch':time.time()-2.5,'monotonic':time.monotonic()-2.5,'steal':s['steal'],'idle':s['idle']}),flush=True)
PY
        then mv "$pending" "$run/raw/mpstat-$seq.json"
        else rm -f "$pending"; fi
        child=''; pending=''
        { date -u +%FT%TZ; awk '/^cpu MHz/ {print}' /proc/cpuinfo; } >> "$run/raw/cpu-mhz.txt"
    done
}
idle_start=$SECONDS
while ! awk '{exit !($1 < 0.2)}' /proc/loadavg; do
    ((SECONDS-idle_start < 600)) || break
    sleep 5
done
idle_wait=$((SECONDS-idle_start))
python3 - "$run/meta.json" "$idle_wait" <<'PY'
import json,pathlib,sys
p=pathlib.Path(sys.argv[1]); m=json.loads(p.read_text()); load=float(open('/proc/loadavg').read().split()[0])
m['idle_wait']={'seconds':int(sys.argv[2]),'load_1m':load,'reached_threshold':load<.2}
p.write_text(json.dumps(m,indent=2)+'\n')
PY
# Record a failed prerequisite instead of publishing a run that started busy.
if ! awk '{exit !($1 < 0.2)}' /proc/loadavg && (( ! quick )); then
    echo 'Idle threshold not reached in 600 seconds.'; exit 1
fi
sample & sampler_pid=$!
# Capture UTC labels and monotonic timings in the same process.
stamp() {
    python3 - <<'PY'
import datetime,time
print(datetime.datetime.now(datetime.timezone.utc).isoformat(),time.monotonic())
PY
}
# Plain sleeps stay outside run_test; the sampler continues uninterrupted.
idle_gap() {
    local kind=$1 seconds=$2 after=$3 before=$4 phase utc monotonic
    echo "Idle gap $kind (${seconds}s)"
    for phase in start end; do
        read -r utc monotonic < <(stamp)
        python3 - "$run/meta.json" "$phase" "$kind" "$seconds" "$after" "$before" "$utc" "$monotonic" <<'PY'
import json,pathlib,sys
p=pathlib.Path(sys.argv[1]); m=json.loads(p.read_text())
phase,kind,seconds,after,before,utc,monotonic=sys.argv[2:]
monotonic=float(monotonic)
if phase=='start':
    m.setdefault('idle_gaps',[]).append({'kind':kind,'requested_seconds':float(seconds),
        'after':after,'before':before,'start_utc':utc,'start_monotonic':monotonic,
        'end_utc':None,'end_monotonic':None,'duration_seconds':None,'status':'running'})
else:
    gap=m['idle_gaps'][-1]
    gap.update(end_utc=utc,end_monotonic=monotonic,
               duration_seconds=monotonic-gap['start_monotonic'],status='complete')
p.write_text(json.dumps(m,indent=2)+'\n')
PY
        if [[ $phase == start ]]; then sleep "$seconds"; fi
    done
}
# One JSON record per repetition. Parse failures are errors, never zero scores.
record() {
    python3 - "$run" "$1" "$2" "$3" "$4" "$5" "$6" "$7" "$8" <<'PY'
import json,pathlib,re,sys
p=pathlib.Path(sys.argv[1]); test=sys.argv[2]; rep=int(sys.argv[3]); rc=int(sys.argv[4]); a,b=sys.argv[5:7]; raw=sys.argv[7]; amono,bmono=map(float,sys.argv[8:10])
r={'test':test,'repetition':rep,'status':'ok' if rc==0 else 'error','start_utc':a,'end_utc':b,
   'duration_seconds':bmono-amono,'start_monotonic':amono,'end_monotonic':bmono,'raw_file':raw,'metrics':{}}
try:
    if rc: raise ValueError(f'command exit {rc}')
    out=(p/raw).read_text()
    if test.startswith('seven_zip'):
        line=next(l for l in out.splitlines() if l.startswith('Tot:'))
        r['metrics']={'mips':float(line.split()[-1])}
    elif test=='kernel_compile': r['metrics']={'wall_seconds':r['duration_seconds']}
    elif test=='pgbench':
        r['metrics']={'tps':float(re.search(r'^tps = ([\d.]+)',out,re.M)[1]),
                      'latency_ms':float(re.search(r'^latency average = ([\d.]+)',out,re.M)[1])}
    elif test=='memory_bandwidth':
        # mbw reports MiB/s labelled MiB/s; keep all three operations distinct.
        r['metrics']={name.lower()+'_mib_per_second':float(value) for name,value in re.findall(r'^AVG\s+Method:\s+(\w+).*?([\d.]+)\s+MiB/s',out,re.M)}
        if len(r['metrics'])!=3: raise ValueError('missing mbw operation averages')
    else: r['metrics']={'events_per_second':float(re.search(r'events per second:\s+([\d.]+)',out)[1])}
except (OSError,ValueError,StopIteration,TypeError) as e:
    r.update(status='error',error=str(e),metrics={})
rows=json.loads((p/'summary.json').read_text()); rows.append(r)
(p/'summary.json').write_text(json.dumps(rows,indent=2)+'\n')
sys.exit(0 if r['status']=='ok' else 1)
PY
}
run_test() {
    local test=$1 rep=$2 a b amono bmono rc raw
    shift 2
    raw=raw/$test-$rep.txt
    read -r a amono < <(stamp)
    echo "Starting $test repetition $rep"
    "$@" > "$run/$raw" 2>&1; rc=$?
    read -r b bmono < <(stamp)
    record "$test" "$rep" "$rc" "$a" "$b" "$raw" "$amono" "$bmono" || { ((rc!=0)) || rc=1; }
    return "$rc"
}
# 1. The iteration that crosses the deadline completes; its entire output is saved.
read -r loop_start_utc loop_start_monotonic < <(stamp)
python3 - "$run/meta.json" "$loop_start_utc" "$loop_start_monotonic" <<'PY'
import json,pathlib,sys
p=pathlib.Path(sys.argv[1]); m=json.loads(p.read_text())
m['sustained'].update(loop_start_utc=sys.argv[2],loop_start_monotonic=float(sys.argv[3]))
p.write_text(json.dumps(m,indent=2)+'\n')
PY
rep=0
while python3 -c 'import sys,time; sys.exit(time.monotonic()-float(sys.argv[1]) >= float(sys.argv[2]))' "$loop_start_monotonic" "$sustained_seconds"; do
    rep=$((rep+1))
    run_test seven_zip_multi "$rep" timeout 600 7z b "-mmt$threads" "${seven_args[@]}" || sleep 1
done
idle_gap after_sustained "$gap_after_sustained" seven_zip_multi seven_zip_single
# 2.
for rep in 1 2 3; do run_test seven_zip_single "$rep" timeout 600 7z b -mmt1 "${seven_args[@]}"; done
idle_gap between_blocks "$gap_between_blocks" seven_zip_single kernel_compile
# 3. All architectures compile RISC-V defconfig. Quick checks one object only.
kmake=(make -C "$source_tree" ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu-)
"${kmake[@]}" defconfig > "$run/raw/kernel-config.txt" 2>&1; config_rc=$?
find "$source_tree" -type f -exec cat {} + > /dev/null 2> "$run/raw/kernel-cache-warm.txt"
compile() {
    local rep=$1
    ((config_rc==0)) || return "$config_rc"
    /usr/bin/time -f %e -o "$run/raw/kernel_compile-$rep.txt.seconds" "${kmake[@]}" -j"$threads" "$kernel_build_target"
}
for ((rep=1;rep<=kernel_repetitions;rep++)); do
    if ((rep>1)); then
        if ((config_rc==0)); then
            "${kmake[@]}" -j"$threads" clean > "$run/raw/kernel-clean-$rep.txt" 2>&1 || config_rc=$?
        fi
        idle_gap between_compiles "$gap_between_compiles" "kernel_compile:$((rep-1))" "kernel_compile:$rep"
    fi
    run_test kernel_compile "$rep" compile "$rep"
done
rm -rf -- "$source_tree"; source_tree=''

idle_gap between_blocks "$gap_between_blocks" kernel_compile pgbench
# 4. Dedicated disposable cluster, never a pre-existing provider database.
pgdir=/var/lib/cloud-bench-pg/$run_id
pgport=55432
pgbin=/usr/lib/postgresql/16/bin
pg_setup() {
    install -d -o postgres -g postgres -m 0700 /var/lib/cloud-bench-pg "$pgdir" "$pgsocket"
    runuser -u postgres -- "$pgbin/initdb" -D "$pgdir" --auth-local=trust --auth-host=reject || return
    printf "shared_buffers = '%s'\nlisten_addresses = ''\nport = %s\nunix_socket_directories = '%s'\n" "$buffers" "$pgport" "$pgsocket" >> "$pgdir/postgresql.conf"
    printf 'max_connections = %s\n' "$((2*threads+20>100 ? 2*threads+20 : 100))" >> "$pgdir/postgresql.conf"
    runuser -u postgres -- "$pgbin/pg_ctl" -D "$pgdir" -l "$pgdir/server.log" -w start || return
    runuser -u postgres -- "$pgbin/createdb" -h "$pgsocket" -p "$pgport" bench || return
    runuser -u postgres -- pgbench -h "$pgsocket" -p "$pgport" -i -s "$pg_scale" bench || return
    runuser -u postgres -- psql -h "$pgsocket" -p "$pgport" -d bench -c 'VACUUM ANALYZE' -c CHECKPOINT || return
    runuser -u postgres -- pgbench -h "$pgsocket" -p "$pgport" -S -M prepared -c "$((2*threads))" -j "$threads" -T "$warm_seconds" bench
}
pg_setup > "$run/raw/pg-setup.txt" 2>&1; pg_rc=$?
pg_run() {
    ((pg_rc==0)) || return "$pg_rc"
    runuser -u postgres -- pgbench -h "$pgsocket" -p "$pgport" -S -M prepared -c "$((2*threads))" -j "$threads" -T "$pg_seconds" bench
}
for rep in 1 2 3; do run_test pgbench "$rep" pg_run; done
runuser -u postgres -- "$pgbin/pg_ctl" -D "$pgdir" -m fast -w stop > "$run/raw/pg-stop.txt" 2>&1 || true
[[ -n $pgdir && -f $pgdir/server.log ]] && cp "$pgdir/server.log" "$run/raw/pg-server.log"
rm -rf -- "$pgdir" "$pgsocket"; pgdir=''
idle_gap between_blocks "$gap_between_blocks" pgbench memory_bandwidth
# 5.
for rep in 1 2 3; do run_test memory_bandwidth "$rep" mbw -n 5 "$mb_size"; done
idle_gap between_blocks "$gap_between_blocks" memory_bandwidth sysbench_multi
# 6. The default prime limit is deliberately unchanged.
for test in sysbench_multi sysbench_single; do
    if [[ $test == sysbench_single ]]; then
        idle_gap between_blocks "$gap_between_blocks" sysbench_multi sysbench_single
    fi
    count=$threads; [[ $test == sysbench_single ]] && count=1
    for rep in 1 2 3; do run_test "$test" "$rep" sysbench cpu --threads="$count" --time="$sys_seconds" run; done
done
# Source and database are reproducible setup, not results; release their disk space.
: # Source and PostgreSQL data were already removed after their workloads.
echo "Finished $run_id"
