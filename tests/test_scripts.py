"""Isolated shell-script smoke tests with fake cloud and SSH executables."""
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ScriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.out = self.root / "results"
        self.private = self.root / "private-state"
        self.log = self.root / "hcloud.log"
        self.marker = self.root / "created"
        self.release = self.root / "release-create"
        self.env = os.environ.copy()
        self.env.pop("CLOUD_BENCH_SSH_KEY", None)
        self.env.pop("CLOUD_BENCH_KEEP_SERVERS", None)
        self.env["HOME"] = str(self.root / "home")
        self.env.update({
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HCLOUD_TOKEN": "fixture-only",
            "TEST_HCLOUD_LOG": str(self.log),
            "TEST_CREATE_MARKER": str(self.marker),
            "TEST_RELEASE_CREATE": str(self.release),
        })
        self.write_executable(self.bin / "hcloud", '''#!/usr/bin/env python3
import json, os, pathlib, sys, time
args = sys.argv[1:]
pathlib.Path(os.environ['TEST_HCLOUD_LOG']).open('a').write(' '.join(args) + '\\n')
if args[:2] == ['server', 'create']:
    pathlib.Path(os.environ['TEST_CREATE_MARKER']).write_text('requested')
    identity = 0 + sum(line.startswith('server create') for line in pathlib.Path(os.environ['TEST_HCLOUD_LOG']).read_text().splitlines())
    response = json.dumps({'server': {'id': identity, 'created':'2026-01-01T00:00:00Z', 'public_net': {'ipv4': {'ip': 'bench.example.test'}}}})
    if os.environ.get('TEST_OUTPUT_BEFORE_WAIT') == '1': print(response, flush=True)
    if os.environ.get('TEST_WAIT_CREATE') == '1':
        deadline = time.time() + 20
        while not pathlib.Path(os.environ['TEST_RELEASE_CREATE']).exists() and time.time() < deadline:
            time.sleep(.02)
    if os.environ.get('TEST_OUTPUT_BEFORE_WAIT') != '1': print(response)
elif args[:2] == ['server', 'list']:
    if '-l' in args:
        assert args[args.index('-l')+1] == '!cloud-bench'
        assert args[-4:] == ['-o', 'noheader', '-o', 'columns=id']
        if os.environ.get('TEST_PREFLIGHT_FAIL') == '1': sys.exit(1)
        servers=json.loads(os.environ.get('TEST_EXISTING_SERVERS','[]'))
        for server in servers:
            if 'cloud-bench' not in server.get('labels', {}): print(server['id'])
        sys.exit(0)
    if os.environ.get('TEST_LIST_FAIL') == '1': sys.exit(1)
    # A label-filtered result only returns this invocation's server. An unfiltered
    # result includes an unrelated server to catch accidental broad cleanup.
    if os.environ.get('TEST_LIST_NULL') == '1': print('null')
    else: print(json.dumps([{'id': 1}] if '--selector' in args else [{'id': 1}, {'id': 9}]))
elif args[:2] == ['server', 'metrics']:
    if os.environ.get('TEST_METRICS_FAIL') == '1':
        print('{partial')
        sys.exit(1)
    print(json.dumps({'metrics': {'time_series': {'cpu': {'values': []}}}}))
elif args[:2] == ['server', 'delete']:
    if os.environ.get('TEST_DELETE_FAIL') == '1': sys.exit(1)
    calls=pathlib.Path(os.environ['TEST_HCLOUD_LOG']).read_text().splitlines()
    if os.environ.get('TEST_DELETE_FAIL_FIRST') == '1' and calls.count(' '.join(args)) == 1: sys.exit(1)
else:
    sys.exit(2)
''')

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def write_executable(path, content):
        path.write_text(content)
        path.chmod(0o755)

    def isolated_runner(self, collector="success"):
        folder = self.root / "isolated"
        folder.mkdir(exist_ok=True)
        shutil.copy2(ROOT / "run-hcloud.sh", folder / "run-hcloud.sh")
        self.write_executable(folder / "make-user-data.sh", "#!/usr/bin/env bash\necho '# fake cloud config'\n")
        if collector == "success":
            self.write_executable(folder / "collect.sh", """#!/usr/bin/env python3
import json,os,pathlib,sys
base=pathlib.Path(sys.argv[-1])/'hetzner'/'cx22'
number=len(list(base.glob('*/meta.json')))+1
run=base/f'run-{number}'
run.mkdir(parents=True)
failed=os.environ.get('TEST_COLLECT_FAILED')=='1'
(run/'meta.json').write_text(json.dumps({'provider':'hetzner','plan':'cx22','run_id':run.name,'exit_code':int(failed)}))
(run/'summary.json').write_text(json.dumps([{'test':'pgbench','status':'ok','metrics':{'tps':1}}]))
print(run)
sys.exit(int(failed))
""")
        else:
            shutil.copy2(ROOT / "collect.sh", folder / "collect.sh")
            self.write_executable(self.bin / "ssh", "#!/usr/bin/env bash\nexit 1\n")
            self.write_executable(self.bin / "sleep", "#!/usr/bin/env bash\nexec /bin/sleep 0.05\n")
        return folder / "run-hcloud.sh"

    def run_cloud(self, runner, *args, **kwargs):
        return subprocess.run([str(runner), "--type", "cx22", "--location", "nbg1", "--ssh-key", "bench-key",
                               "--outdir", str(self.out), "--state-dir", str(self.private), *args], env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, **kwargs)

    def hcloud_calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_yes_cleanup_deletes_only_label_selected_server_id(self):
        runner = self.isolated_runner()
        result = self.run_cloud(runner, "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.hcloud_calls()
        self.assertIn("server delete 1", calls)
        self.assertNotIn("server delete 9", calls)
        self.assertTrue(any(line.startswith("server list --selector cloud-bench=") for line in calls))
        self.assertTrue(any("--label cloud-bench=" in line for line in calls if line.startswith("server create")))

    def test_preflight_rejects_wrong_project_or_list_failure_before_creation(self):
        runner = self.isolated_runner()
        for error in (False, True):
            with self.subTest(list_failure=error):
                self.env['TEST_PREFLIGHT_FAIL'] = str(int(error))
                self.env['TEST_EXISTING_SERVERS'] = json.dumps([{'id': 9, 'labels': {}}])
                result = self.run_cloud(runner, '--yes')
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('preflight failed' if error else
                              'project contains non-benchmark servers (9); wrong token/project?', result.stderr)
                self.assertTrue(all(call.startswith('server list -l !cloud-bench')
                                    for call in self.hcloud_calls()))
                self.assertFalse(self.out.exists())
                self.assertFalse(self.private.exists())

    def test_preflight_allows_only_listed_unrelated_servers(self):
        runner = self.isolated_runner()
        self.env['TEST_EXISTING_SERVERS'] = json.dumps([
            {'id': 9, 'labels': {}}, {'id': 12, 'labels': {}}])
        for keep, code in (('9,12', 0), ('9 12', 0), ('9', 1), ('x9', 2)):
            with self.subTest(keep=keep):
                self.env['CLOUD_BENCH_KEEP_SERVERS'] = keep
                result = self.run_cloud(runner, '--yes')
                self.assertEqual(result.returncode, code, result.stderr)
                if code == 1:
                    self.assertIn('non-benchmark servers (12)', result.stderr)
        calls = self.hcloud_calls()
        self.assertFalse(any(call.startswith(('server delete 9', 'server delete 12')) for call in calls))
        self.assertEqual(sum(call.startswith('server create') for call in calls), 2)

    def test_parallel_benchmark_invocations_pass_preflight_with_labeled_servers(self):
        runner = self.isolated_runner()
        self.env['TEST_EXISTING_SERVERS'] = json.dumps([
            {'id': n, 'labels': {'cloud-bench': f'other-invocation-{n}'}} for n in range(4)])
        processes = [subprocess.Popen([
            str(runner), '--type', 'cx22', '--location', 'nbg1', '--ssh-key', 'bench-key',
            '--yes', '--outdir', str(self.root / f'results-{n}'),
            '--state-dir', str(self.root / f'state-{n}')], env=self.env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(4)]
        for process in processes:
            _, stderr = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, stderr)
        calls = self.hcloud_calls()
        self.assertEqual(sum(call.startswith('server list -l !cloud-bench') for call in calls), 4)
        creates = [call for call in calls if call.startswith('server create')]
        self.assertEqual(len(creates), 4)
        self.assertTrue(all('--label cloud-bench=' in call for call in creates))

    def test_collect_timeout_triggers_automatic_cleanup(self):
        runner = self.isolated_runner(collector="real")
        self.env["COLLECT_TIMEOUT"] = "1"
        result = self.run_cloud(runner, "--yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Collect timed out.", result.stderr)
        self.assertIn("server delete 1", self.hcloud_calls())

    def test_sigterm_during_create_recovers_and_cleans_up_created_id(self):
        runner = self.isolated_runner()
        self.env["TEST_WAIT_CREATE"] = "1"
        proc = subprocess.Popen([str(runner), "--type", "cx22", "--location", "nbg1", "--ssh-key", "bench-key",
                                "--yes", "--outdir", str(self.out)], env=self.env,
                               text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.time() + 5
        while not self.marker.exists() and time.time() < deadline:
            time.sleep(.02)
        self.assertTrue(self.marker.exists(), "fake create command did not start")
        proc.send_signal(15)
        time.sleep(.15)
        self.release.write_text("release")
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 143, stderr)
        calls = self.hcloud_calls()
        self.assertIn("server delete 1", calls)
        self.assertNotIn("server delete 9", calls)
        self.assertTrue(any(line.startswith("server list --selector cloud-bench=") for line in calls))

    def test_sigterm_after_create_response_recovers_even_when_cloud_list_fails(self):
        runner = self.isolated_runner()
        self.env.update({"TEST_WAIT_CREATE": "1", "TEST_OUTPUT_BEFORE_WAIT": "1", "TEST_LIST_FAIL": "1"})
        proc = subprocess.Popen([str(runner), "--type", "cx22", "--location", "nbg1", "--ssh-key", "bench-key",
                                "--yes", "--outdir", str(self.out)], env=self.env,
                               text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.time() + 5
        while not self.marker.exists() and time.time() < deadline: time.sleep(.02)
        self.assertTrue(self.marker.exists(), "fake create command did not start")
        time.sleep(.1)  # Let the create response reach create-1.json before interrupting the parent.
        proc.send_signal(15)
        self.release.write_text("release")
        _, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 143, stderr)
        self.assertIn("server delete 1", self.hcloud_calls())

    def test_null_cloud_list_is_handled_and_response_id_deleted(self):
        runner = self.isolated_runner()
        self.env["TEST_LIST_NULL"] = "1"
        result = self.run_cloud(runner, "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("server delete 1", self.hcloud_calls())

    def test_invalid_run_labels_fail_before_state_or_cloud_calls(self):
        runner = self.isolated_runner()
        result = subprocess.run([str(runner), "--type", "bad type", "--location", "nbg1", "--ssh-key", "bench-key",
                                 "--outdir", str(self.out)], env=self.env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.hcloud_calls(), [])
        self.assertFalse(self.out.exists())

    def test_declining_immediate_delete_returns_nonzero_and_prints_command(self):
        runner = self.isolated_runner()
        result = self.run_cloud(runner, input="n\n")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("server delete 1", self.hcloud_calls())
        self.assertIn("Server left behind; run: hcloud server delete 1", result.stderr)

    def test_confirmed_immediate_delete_uses_original_stdin(self):
        runner = self.isolated_runner()
        result = self.run_cloud(runner, input="y\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("server delete 1", self.hcloud_calls())

    def test_make_user_data_round_trips_labels_without_shell_interpolation(self):
        result = subprocess.run([str(ROOT / "make-user-data.sh"), "--provider", "hetzner",
                                 "--plan", "cx22", "--region", 'nbg1', "--quick"],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("#cloud-config\n"))
        config = json.loads(result.stdout.split("\n", 1)[1])
        command = config["runcmd"][0]
        self.assertEqual(command[:6], ["bash", "/root/bench.sh", "--provider", "hetzner", "--plan", "cx22"])
        self.assertEqual(command[6:8], ["--region", 'nbg1'])
        self.assertEqual(command[-1], "--quick")
        import base64, gzip
        self.assertEqual(config["write_files"][0]["encoding"], "gz+b64")
        payload = base64.b64decode(config["write_files"][0]["content"])
        self.assertEqual(gzip.decompress(payload), (ROOT / "bench.sh").read_bytes())
        self.assertLess(len(result.stdout.encode()), 16384)

    def test_make_user_data_rejects_invalid_labels(self):
        result = subprocess.run([str(ROOT / "make-user-data.sh"), "--provider", "hetzner",
                                 "--plan", "bad label", "--region", "nbg1"],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_aws_dotted_plan_survives_user_data_and_collection(self):
        for plan in ('c7i.xlarge', 't4g.xlarge-standard'):
            with self.subTest(plan=plan):
                generated = subprocess.run([str(ROOT / 'make-user-data.sh'), '--provider', 'aws',
                    '--plan', plan, '--region', 'eu-central-1'], text=True, capture_output=True, check=True)
                payload = json.loads(generated.stdout.split('\n', 1)[1])
                command = payload['runcmd'][0]
                self.assertEqual(command[command.index('--plan') + 1], plan)
                self._bundle(0, [{'test': 'pgbench', 'status': 'ok', 'metrics': {'tps': 1}}])
                run = self.root / 'bundle/run-1'
                meta = json.loads((run / 'meta.json').read_text())
                meta.update(provider='aws', plan=plan, region='eu-central-1')
                (run / 'meta.json').write_text(json.dumps(meta))
                with tarfile.open(self.env['TEST_ARCHIVE'], 'w:gz') as tar:
                    tar.add(run, arcname='run-1')
                result = subprocess.run([str(ROOT / 'collect.sh'), 'root@bench.example.test', str(self.out)],
                    env=self.env, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                destination = self.out / 'aws' / plan / 'run-1'
                self.assertEqual(Path(result.stdout.strip()), destination)
                self.assertEqual(json.loads((destination / 'meta.json').read_text())['plan'], plan)

    def test_delete_retries_after_transient_failure(self):
        runner = self.isolated_runner()
        self.env['TEST_DELETE_FAIL_FIRST'] = '1'
        self.write_executable(self.bin / 'sleep', '#!/bin/sh\nprintf "sleep %s\\n" "$1" >> "$TEST_HCLOUD_LOG"\n')
        result = self.run_cloud(runner, '--yes')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.hcloud_calls()
        deletes = [i for i, call in enumerate(calls) if call == 'server delete 1']
        self.assertEqual(len(deletes), 2)
        self.assertEqual(calls[deletes[0]:deletes[1]+1], ['server delete 1', 'sleep 5', 'server delete 1'])
        metrics = [i for i, call in enumerate(calls) if call.startswith('server metrics')]
        self.assertEqual(len(metrics), 1)
        self.assertLess(metrics[0], deletes[0])
        self.assertEqual(next(self.private.glob('hcloud-*/deleted-ids')).read_text(), '1\n')
        self.assertNotIn('Server left behind', result.stderr)

    def test_delete_failure_is_nonzero_after_three_attempts(self):
        runner = self.isolated_runner()
        self.env['TEST_DELETE_FAIL'] = '1'
        self.write_executable(self.bin / 'sleep', '#!/bin/sh\nprintf "sleep %s\\n" "$1" >> "$TEST_HCLOUD_LOG"\n')
        result = self.run_cloud(runner, '--yes')
        self.assertNotEqual(result.returncode, 0)
        calls = self.hcloud_calls()
        deletes = [i for i, call in enumerate(calls) if call == 'server delete 1']
        self.assertEqual(len(deletes), 3)
        self.assertEqual(calls[deletes[0]:deletes[-1]+1],
                         ['server delete 1', 'sleep 5', 'server delete 1', 'sleep 15', 'server delete 1'])
        metrics = [i for i, call in enumerate(calls) if call.startswith('server metrics')]
        self.assertEqual(len(metrics), 1)
        self.assertLess(metrics[0], deletes[0])
        self.assertFalse(list(self.private.glob('hcloud-*/deleted-ids')))
        self.assertIn('Server left behind; run: hcloud server delete 1', result.stderr)

    def test_two_servers_are_deleted_before_next_create(self):
        runner = self.isolated_runner()
        result = self.run_cloud(runner, "--yes", "--count", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.hcloud_calls()
        first_delete = calls.index("server delete 1")
        second_create = next(i for i, line in enumerate(calls) if line.startswith("server create") and i > first_delete)
        self.assertLess(first_delete, second_create)
        self.assertIn("server delete 2", calls)
        self.assertLess(second_create, calls.index("server delete 2"))
        self.assertEqual(sum(call == "server delete 1" for call in calls), 1)
        self.assertEqual(sum(call == "server delete 2" for call in calls), 1)

    def test_metrics_saved_before_delete_and_private_state_stays_separate(self):
        result = self.run_cloud(self.isolated_runner(), "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.hcloud_calls()
        metrics = next(i for i, call in enumerate(calls) if call.startswith("server metrics --type cpu"))
        self.assertLess(metrics, calls.index("server delete 1"))
        self.assertIn("--start 2026-01-01T00:00:00Z", calls[metrics])
        run = self.out / "hetzner/cx22/run-1"
        self.assertEqual({p.name for p in run.iterdir()}, {"meta.json", "summary.json", "host-cpu.json"})
        self.assertIn("metrics", json.loads((run / "host-cpu.json").read_text()))
        self.assertEqual(len(list(self.private.glob('hcloud-*'))), 1)
        self.assertTrue(next(self.private.glob('hcloud-*/create-1.json')).is_file())
        for path in self.out.rglob('*'):
            if path.is_file():
                text = path.read_text()
                self.assertNotIn('bench.example.test', text)
                self.assertNotIn('"id":', text)
                self.assertNotIn('"ip":', text)
                self.assertNotIn('"server_id":', text)
        self.assertFalse(list(self.out.rglob('hcloud-*')))
        self.assertFalse(list(self.out.rglob('*known_hosts*')))

    def test_metrics_failure_warns_and_still_deletes(self):
        self.env['TEST_METRICS_FAIL'] = '1'
        result = self.run_cloud(self.isolated_runner(), "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.hcloud_calls()
        metrics = next(i for i, call in enumerate(calls) if call.startswith('server metrics'))
        self.assertLess(metrics, calls.index('server delete 1'))
        self.assertIn('deletion will continue', result.stderr)
        run = self.out / 'hetzner/cx22/run-1'
        self.assertFalse((run / 'host-cpu.json').exists())
        self.assertFalse(list(run.glob('.host-cpu.*')))

    def test_failed_collection_still_captures_metrics_and_deletes(self):
        self.env['TEST_COLLECT_FAILED'] = '1'
        result = self.run_cloud(self.isolated_runner(), "--yes")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue((self.out / 'hetzner/cx22/run-1/host-cpu.json').is_file())
        self.assertIn('server delete 1', self.hcloud_calls())

    def test_default_paths_are_relative_to_script_not_callers_directory(self):
        runner = self.isolated_runner()
        caller = self.root / 'caller'
        caller.mkdir()
        result = subprocess.run([str(runner), '--type', 'cx22', '--location', 'nbg1',
                                 '--ssh-key', 'bench-key', '--yes'], cwd=caller, env=self.env,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((runner.parent / 'runs/hetzner/cx22/run-1/host-cpu.json').is_file())
        self.assertTrue(list((runner.parent / 'runs/state').glob('hcloud-*/create-1.json')))
        self.assertFalse((caller / 'runs').exists())

    def test_collect_auth_failure_triggers_hcloud_cleanup(self):
        runner = self.isolated_runner(collector='real')
        self.write_executable(self.bin / 'ssh', '#!/bin/sh\necho "Permission denied (publickey)." >&2\nexit 255\n')
        result = self.run_cloud(runner, '--yes')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('three consecutive times', result.stderr)
        self.assertIn('server delete 1', self.hcloud_calls())

    def test_collector_stops_after_three_consecutive_publickey_denials(self):
        for resets, expected in [(False, 3), (True, 5)]:
            with self.subTest(intervening_transport_error=resets):
                count = self.root / 'auth-calls'
                count.unlink(missing_ok=True)
                self.env.update(TEST_AUTH_CALLS=str(count), TEST_AUTH_RESET=str(int(resets)))
                self.write_executable(self.bin / 'ssh', """#!/usr/bin/env python3
import os,pathlib,sys
p=pathlib.Path(os.environ['TEST_AUTH_CALLS'])
n=int(p.read_text())+1 if p.exists() else 1
p.write_text(str(n))
print('Connection refused' if os.environ['TEST_AUTH_RESET']=='1' and n==2 else 'Permission denied (publickey).',file=sys.stderr)
sys.exit(255)
""")
                self.write_executable(self.bin / 'sleep', '#!/bin/sh\nexec /bin/sleep .01\n')
                result = subprocess.run([str(ROOT / 'collect.sh'), 'root@bench.example.test', str(self.out)],
                                        env=self.env, text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(int(count.read_text()), expected)
                self.assertIn('three consecutive times', result.stderr)
                self.assertEqual(list(self.out.iterdir()), [])

    def test_collector_rejects_path_traversal_archive_member(self):
        archive = self.root / "malicious.tar.gz"
        payload = self.root / "payload"
        payload.write_text("no")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(payload, arcname="../escape")
        self.env["TEST_ARCHIVE"] = str(archive)
        self.write_executable(self.bin / "ssh", "#!/usr/bin/env bash\nexit 0\n")
        self.write_executable(self.bin / "scp", "#!/usr/bin/env python3\nimport os,shutil,sys\nshutil.copyfile(os.environ['TEST_ARCHIVE'],sys.argv[-1])\n")
        result = subprocess.run([str(ROOT / "collect.sh"), "root@bench.example.test", str(self.out)],
                                env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unsafe archive member", result.stderr)
        self.assertFalse((self.root / "escape").exists())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_collector_requires_a_writable_known_hosts_path_before_connecting(self):
        marker = self.root / "ssh-called"
        self.write_executable(self.bin / "ssh", f"#!/bin/sh\ntouch '{marker}'\nexit 0\n")
        result = subprocess.run([str(ROOT / "collect.sh"), "--known-hosts", str(self.root / "missing/hosts"),
                                 "root@bench.example.test", str(self.out)], env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())

    def test_collector_uses_pinned_host_key_and_fails_fast_on_mismatch(self):
        log = self.root / "ssh-args"
        self.write_executable(self.bin / "ssh", f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> '{log}'\necho 'Host key verification failed.' >&2\nexit 255\n")
        result = subprocess.run([str(ROOT / "collect.sh"), "root@bench.example.test", str(self.out)],
                                env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("host key mismatch", result.stderr)
        args = log.read_text()
        self.assertIn("StrictHostKeyChecking=accept-new", args)
        self.assertIn("UserKnownHostsFile=", args)

    def _bundle(self, exit_code, rows):
        archive = self.root / "bundle.tar.gz"
        run = self.root / "bundle" / "run-1"
        (run / "raw").mkdir(parents=True, exist_ok=True)
        (run / "meta.json").write_text(json.dumps({"run_id": "run-1", "provider": "test", "plan": "small", "exit_code": exit_code}))
        (run / "summary.json").write_text(json.dumps(rows))
        with tarfile.open(archive, "w:gz") as tar: tar.add(run, arcname="run-1")
        self.env["TEST_ARCHIVE"] = str(archive)
        self.write_executable(self.bin / "ssh", "#!/usr/bin/env python3\nimport json,os,pathlib,sys\nif os.environ.get('TEST_SSH_ARGS'): pathlib.Path(os.environ['TEST_SSH_ARGS']).open('a').write(json.dumps(sys.argv[1:])+'\\n')\n")
        self.write_executable(self.bin / "scp", "#!/usr/bin/env python3\nimport json,os,pathlib,shutil,sys\nif os.environ.get('TEST_SSH_ARGS'): pathlib.Path(os.environ['TEST_SSH_ARGS']).open('a').write(json.dumps(sys.argv[1:])+'\\n')\nshutil.copyfile(os.environ['TEST_ARCHIVE'],sys.argv[-1])\n")

    def test_collector_selects_existing_keys_and_rejects_explicit_missing_key(self):
        log = self.root / 'identity-args'
        home = Path(self.env['HOME'])
        default = home / '.ssh/cloud-bench'
        default.parent.mkdir(parents=True)
        explicit = self.root / 'custom key'
        explicit.write_text('fixture-key')
        self.env['TEST_SSH_ARGS'] = str(log)
        for agent in (False, True):
            for mode in ('default', 'explicit', 'missing', 'fallback', 'empty'):
                with self.subTest(agent=agent, mode=mode):
                    self.env.pop('CLOUD_BENCH_SSH_KEY', None)
                    self.env.pop('SSH_AUTH_SOCK', None)
                    if agent:
                        self.env['SSH_AUTH_SOCK'] = str(self.root / 'agent.sock')
                    default.unlink(missing_ok=True)
                    if mode in ('default', 'explicit', 'missing'): default.write_text('fixture-key')
                    if mode == 'explicit': self.env['CLOUD_BENCH_SSH_KEY'] = str(explicit)
                    if mode == 'missing': self.env['CLOUD_BENCH_SSH_KEY'] = str(self.root / 'missing-key')
                    if mode == 'empty': self.env['CLOUD_BENCH_SSH_KEY'] = ''
                    log.unlink(missing_ok=True)
                    shutil.rmtree(self.out, ignore_errors=True)
                    self._bundle(0, [{'test': 'compile', 'status': 'ok'}])
                    result = subprocess.run([str(ROOT / 'collect.sh'), 'root@bench.example.test', str(self.out)],
                                            env=self.env, text=True, capture_output=True, timeout=5)
                    if mode in ('missing', 'empty'):
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn('CLOUD_BENCH_SSH_KEY file does not exist', result.stderr)
                        self.assertFalse(log.exists())
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    calls = [json.loads(line) for line in log.read_text().splitlines()]
                    self.assertEqual(len(calls), 2)  # Polling SSH and archive SCP.
                    for args in calls:
                        if mode == 'fallback':
                            self.assertNotIn('-i', args)
                            self.assertNotIn('IdentitiesOnly=yes', args)
                        else:
                            self.assertEqual(args[args.index('-i')+1], str(default if mode == 'default' else explicit))
                            self.assertIn('IdentitiesOnly=yes', args)

    def test_failed_bundle_is_persisted_then_collector_returns_nonzero(self):
        self._bundle(1, [{"test": "compile", "status": "ok"}])
        result = subprocess.run([str(ROOT / "collect.sh"), "root@bench.example.test", str(self.out)], env=self.env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("benchmark failed", result.stderr)
        self.assertTrue((self.out / "test" / "small" / "run-1" / "meta.json").is_file())
        self.assertFalse(list(self.out.glob('.collect.*')))
        self.assertFalse(list(self.out.glob('.known-hosts.*')))

    def test_zero_exit_without_success_is_persisted_then_nonzero(self):
        self._bundle(0, [{"test": "compile", "status": "error"}])
        result = subprocess.run([str(ROOT / "collect.sh"), "root@bench.example.test", str(self.out)], env=self.env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("benchmark failed", result.stderr)
        self.assertTrue((self.out / "test" / "small" / "run-1" / "summary.json").is_file())


if __name__ == "__main__":
    unittest.main()
