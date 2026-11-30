"""Exercise embedded guest code without package installs or root access."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'bench.sh').read_text()


class RunnerTests(unittest.TestCase):
    def test_arm_model_uses_lscpu_and_safe_fallbacks(self):
        code = SOURCE.split('# CPU_MODEL_START', 1)[1].split('# CPU_MODEL_END', 1)[0]
        code = code[code.index('def cpu_model'):]
        namespace = {}
        exec(compile(code, 'bench.sh:cpu_model', 'exec'), namespace)
        model = namespace['cpu_model']
        arm = json.loads((ROOT / 'tests/fixtures/arm64-lscpu.json').read_text())
        proc = 'CPU implementer : 0x41\nCPU part : 0xd0c\n'
        self.assertEqual(model(arm, proc), 'Neoverse-N1')
        self.assertEqual(model({'lscpu': [{'field': 'BIOS Model name:', 'data': 'BIOS CPU'}]}, proc), 'BIOS CPU')
        self.assertEqual(model(None, proc), '0x41:0xd0c')
        self.assertEqual(model(None, 'model name : Example CPU'), 'Example CPU')

    def test_finalize_excludes_idle_setup_and_clean_gaps(self):
        code = SOURCE.split('python3 - "$run" "$exit_code" <<\'PY\'\n', 1)[1].split('\nPY\n', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run / 'raw').mkdir()
            (run / 'meta.json').write_text(json.dumps({'test_order': ['wrong']}))
            rows = [{'test': 'kernel_compile', 'repetition': i, 'status': 'ok', 'start_utc': 'date',
                     'start_monotonic': a, 'end_monotonic': b}
                    for i, a, b in [(1, 10, 20), (2, 30, 40)]]
            (run / 'summary.json').write_text(json.dumps(rows))
            samples = [{'monotonic': t, 'steal': steal, 'idle': idle}
                       for t, steal, idle in [(5, 0, 99), (15, 20, 0), (25, 0, 99), (35, 40, 10), (45, 0, 99)]]
            (run / 'raw/contention.jsonl').write_text(''.join(json.dumps(s) + '\n' for s in samples))
            subprocess.run([sys.executable, '-c', code, str(run), '0'], check=True, capture_output=True)
            meta = json.loads((run / 'meta.json').read_text())
            self.assertEqual(meta['test_order'], ['kernel_compile'])
            self.assertEqual(meta['contention']['samples'], 2)
            self.assertEqual(meta['contention']['mean_steal'], 30)
            self.assertEqual(meta['contention']['p95_steal'], 40)
            self.assertEqual(meta['contention']['mean_idle'], 5)
            self.assertEqual(meta['test_contention']['kernel_compile'], meta['contention'])

    def test_guest_metadata_excludes_private_cloud_identity(self):
        code = SOURCE.split('python3 - "$run" "$provider"', 1)[1].split("<<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            raw = run / 'raw'
            raw.mkdir()
            for name, value in {'lscpu.json': '{"lscpu":[]}', 'time-sync.txt': 'yes',
                                'lsblk.txt': 'NAME SIZE', 'packages.tsv': 'fixture 1',
                                'tool-versions.txt': 'fixture version'}.items():
                (raw / name).write_text(value)
            env = dict(os.environ, SERVER_ID='private-server-fixture',
                       PUBLIC_IP='private.example.test', HCLOUD_TOKEN='fixture-only')
            args = [str(run), 'aws', 'c7i.xlarge', 'eu-central-1', '2026-01-01T00:00:00Z',
                    '0', '4', '0' * 64, '1200', '300', '0', '120', '60', '120', 'vmlinux', '2', 'vmlinux']
            subprocess.run([sys.executable, '-c', code, *args], env=env, check=True, capture_output=True)
            meta = json.loads((run / 'meta.json').read_text())
            self.assertEqual(meta['provider'], 'aws')
            self.assertEqual(meta['plan'], 'c7i.xlarge')
            for key in ('id', 'server_id', 'ip', 'public_ip', 'public_net', 'token'):
                self.assertNotIn(key, meta)
            payload = json.dumps(meta)
            self.assertNotIn('private-server-fixture', payload)
            self.assertNotIn('private.example.test', payload)
            self.assertNotIn('fixture-only', payload)

    def test_full_and_quick_gap_settings(self):
        config = 'sustained_seconds=1200' + SOURCE.split('sustained_seconds=1200', 1)[1].split('kernel_version=', 1)[0]
        for quick, expected in [(0, '120 60 120 vmlinux 2 vmlinux'), (1, '2 1 1 vmlinux 2 init/main.o')]:
            with self.subTest(quick=quick):
                script = f'quick={quick}\n' + config + '\nprintf "%s %s %s %s %s %s" "$gap_after_sustained" "$gap_between_blocks" "$gap_between_compiles" "$kernel_target" "$kernel_repetitions" "$kernel_build_target"'
                result = subprocess.run(['bash', '-c', script], check=True, capture_output=True, text=True)
                self.assertEqual(result.stdout, expected)

    def test_kernel_targets_use_two_builds_with_one_clean_and_gap(self):
        config = 'sustained_seconds=1200' + SOURCE.split('sustained_seconds=1200', 1)[1].split('kernel_version=', 1)[0]
        block = 'kmake=(make' + SOURCE.split('kmake=(make', 1)[1].split('rm -rf -- "$source_tree"', 1)[0]
        for quick, target, gap in [(0, 'vmlinux', '120'), (1, 'init/main.o', '1')]:
            with self.subTest(quick=quick), tempfile.TemporaryDirectory() as directory:
                run = Path(directory)
                source = run / 'source'
                source.mkdir()
                (source / 'Makefile').write_text('# source-cache fixture\n')
                (run / 'raw').mkdir()
                tools = run / 'bin'
                tools.mkdir()
                make = tools / 'make'
                make.write_text('#!/usr/bin/env python3\nimport json,os,sys\n'
                                'with open(os.environ["TEST_MAKE_LOG"],"a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n')
                make.chmod(0o755)
                script = f'quick={quick}\nthreads=2\nrun=$1\nsource_tree=$2\n' + config + \
                    '\nrun_test() { printf "%s %s\\n" "$1" "$2" >> "$run/repetitions"; shift 2; "$@"; }\n' + \
                    'idle_gap() { printf "%s %s %s %s\\n" "$1" "$2" "$3" "$4" >> "$run/gaps"; }\n' + block
                log = run / 'make-calls.jsonl'
                env = dict(os.environ, PATH=f'{tools}:{os.environ["PATH"]}', TEST_MAKE_LOG=str(log))
                subprocess.run(['bash', '-c', script, 'compile-test', str(run), str(source)],
                               env=env, check=True, capture_output=True, timeout=10)
                calls = [json.loads(line) for line in log.read_text().splitlines()]
                base = ['-C', str(source), 'ARCH=riscv', 'CROSS_COMPILE=riscv64-linux-gnu-']
                self.assertEqual(calls, [base + ['defconfig'], base + ['-j2', target],
                                         base + ['-j2', 'clean'], base + ['-j2', target]])
                self.assertEqual((run / 'repetitions').read_text().splitlines(), ['kernel_compile 1', 'kernel_compile 2'])
                self.assertEqual((run / 'gaps').read_text().splitlines(),
                                 [f'between_compiles {gap} kernel_compile:1 kernel_compile:2'])

    def test_recorded_gap_is_outside_measured_windows_and_contention(self):
        functions = 'stamp() {' + SOURCE.split('stamp() {', 1)[1].split('# 1. The iteration', 1)[0]
        finalize = SOURCE.split('python3 - "$run" "$exit_code" <<\'PY\'\n', 1)[1].split('\nPY\n', 1)[0]
        settings = {'after_sustained_seconds': 120, 'between_blocks_seconds': 60, 'between_compiles_seconds': 120}
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run / 'raw').mkdir()
            (run / 'meta.json').write_text(json.dumps({'gap_settings': settings, 'idle_gaps': []}))
            (run / 'summary.json').write_text('[]')
            script = functions + '\nrun=$1\nrun_test kernel_compile 1 true\n' + \
                     'idle_gap between_compiles .02 kernel_compile:1 kernel_compile:2\nrun_test kernel_compile 2 true\n'
            subprocess.run(['bash', '-c', script, 'gap-test', str(run)], check=True, capture_output=True, timeout=5)
            meta = json.loads((run / 'meta.json').read_text())
            self.assertEqual(meta['gap_settings'], settings)
            self.assertEqual(len(meta['idle_gaps']), 1)
            gap = meta['idle_gaps'][0]
            self.assertEqual(gap['status'], 'complete')
            self.assertEqual(gap['requested_seconds'], .02)
            self.assertEqual((gap['after'], gap['before']), ('kernel_compile:1', 'kernel_compile:2'))
            self.assertTrue(gap['start_utc'] and gap['end_utc'])
            self.assertGreaterEqual(gap['duration_seconds'], .02)
            rows = json.loads((run / 'summary.json').read_text())
            self.assertEqual(len(rows), 2)
            self.assertLessEqual(rows[0]['end_monotonic'], gap['start_monotonic'])
            self.assertLessEqual(gap['end_monotonic'], rows[1]['start_monotonic'])
            samples = [{'monotonic': (r['start_monotonic'] + r['end_monotonic']) / 2,
                        'steal': steal, 'idle': 5} for r, steal in zip(rows, [20, 40])]
            samples.append({'monotonic': (gap['start_monotonic'] + gap['end_monotonic']) / 2,
                            'steal': 99, 'idle': 99})
            (run / 'raw/contention.jsonl').write_text(''.join(json.dumps(s) + '\n' for s in samples))
            subprocess.run([sys.executable, '-c', finalize, str(run), '0'], check=True, capture_output=True)
            meta = json.loads((run / 'meta.json').read_text())
            self.assertEqual(meta['idle_gaps'][0], gap)
            self.assertEqual(meta['contention']['samples'], 2)
            self.assertEqual(meta['contention']['mean_steal'], 30)
            self.assertEqual(meta['contention']['mean_idle'], 5)
            self.assertEqual(meta['test_contention']['kernel_compile'], meta['contention'])
            self.assertEqual(meta['test_order'], ['kernel_compile'])

    def test_sampler_drains_active_child_and_only_publishes_complete_json(self):
        code = 'sample() {' + SOURCE.split('sample() {', 1)[1].split('idle_start=$SECONDS', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run / 'raw').mkdir()
            tools = run / 'bin'
            tools.mkdir()
            fake = tools / 'mpstat'
            fake.write_text('#!/usr/bin/env python3\nimport json,time\n'
                            'print(\'{"sysstat":\',end="",flush=True)\ntime.sleep(.15)\n'
                            'print(json.dumps({"hosts":[{"statistics":[{"cpu-load":[{"steal":0,"idle":50}]}]}]})+"}",flush=True)\n')
            fake.chmod(0o755)
            script = code + '\nrun=$1\nsample & sampler=$!\nsleep .05\ntouch "$run/.sampler-stop"\nwait "$sampler"\n'
            env = dict(os.environ, PATH=f'{tools}:{os.environ["PATH"]}')
            subprocess.run(['bash', '-c', script, 'sampler-test', str(run)], env=env,
                           check=True, timeout=5, capture_output=True)
            files = list((run / 'raw').glob('mpstat-*.json'))
            self.assertEqual(len(files), 1)
            json.loads(files[0].read_text())
            self.assertFalse(list((run / 'raw').glob('*.tmp')))

    def test_repetition_duration_uses_monotonic_when_clock_jumps(self):
        code = SOURCE.split('python3 - "$run" "$1" "$2" "$3" "$4" "$5" "$6" "$7" "$8" <<\'PY\'\n', 1)[1].split('\nPY\n', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run / 'summary.json').write_text('[]')
            (run / 'benchmark.txt').write_text('Tot: 100')
            subprocess.run([sys.executable, '-c', code, str(run), 'seven_zip_multi', '1', '0',
                            '2026-01-02T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 'benchmark.txt', '10', '12'],
                           check=True, capture_output=True)
            row = json.loads((run / 'summary.json').read_text())[0]
            self.assertEqual(row['duration_seconds'], 2)
            self.assertEqual(row['metrics']['mips'], 100)
