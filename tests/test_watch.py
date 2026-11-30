import json
import os
import pathlib
import shutil
import selectors
import subprocess
import tempfile
import threading
import time
import unittest


SOURCE = pathlib.Path(__file__).resolve().parents[1] / "watch.sh"


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.script_dir = self.root / "bin"
        self.script_dir.mkdir()
        self.watch = self.script_dir / "watch.sh"
        shutil.copy2(SOURCE, self.watch)
        self.watch.chmod(0o755)
        self.env = dict(os.environ, WATCH_TIMEOUT="1", HOME=str(self.root / 'home'))
        self.env.pop('CLOUD_BENCH_SSH_KEY', None)

    def tearDown(self):
        self.tmp.cleanup()

    def state(self, name, plan="cx33", deleted=False):
        path = self.script_dir / "runs" / name
        path.mkdir(parents=True)
        (path / "invocation.json").write_text(json.dumps({"provider": "hetzner", "plan": plan}))
        if deleted:
            (path / "deleted-ids").write_text("")
        return path

    def run_watch(self, *args, env=None):
        return subprocess.run([str(self.watch), *map(str, args)], text=True,
                              capture_output=True, env=env or self.env, timeout=8)

    def test_auto_selection_skips_deleted_nested_state(self):
        self.state("hcloud-old", deleted=True)
        nested = self.state("batch/hcloud-new")
        result = self.run_watch()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Timed out waiting for a completed create response", result.stderr)
        self.assertNotIn("hcloud-old", result.stderr)
        self.assertTrue(nested.is_dir())

    def test_plan_selection_reports_ambiguous_candidates(self):
        a = self.state("hcloud-a", "cx33")
        b = self.state("hcloud-b", "cax21")
        result = self.run_watch("--plan", "cx33")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Timed out waiting for a completed create response", result.stderr)
        self.assertNotIn(str(b), result.stderr)

    def test_multiple_active_candidates_require_explicit_selection(self):
        a = self.state("hcloud-a", "cx33")
        b = self.state("hcloud-b", "cax21")
        result = self.run_watch()
        self.assertEqual(result.returncode, 2)
        self.assertIn("Multiple active watcher candidates", result.stderr)
        self.assertIn(f"{a} (plan=cx33)", result.stderr)
        self.assertIn(f"{b} (plan=cax21)", result.stderr)
        self.assertIn("several runs active; pass --plan PLAN or --state DIR", result.stderr)
        self.assertNotIn("Timed out", result.stderr)

    def test_explicit_deleted_state_completes(self):
        state = self.state("hcloud-done", deleted=True)
        result = self.run_watch("--state", state)
        self.assertEqual(result.returncode, 0)
        self.assertIn("state is complete", result.stderr)

    def test_waits_for_known_hosts_and_guest_log_and_completion(self):
        state = self.state("hcloud-ready")
        (state / "create-1.json").write_text(json.dumps({"server": {
            "id": 1, "public_net": {"ipv4": {"ip": "bench.example.test"}}}}))
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        ssh = fakebin / "ssh"
        ssh.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" > \"$SSH_ARGS\"\necho 'Starting sysbench_single repetition 1'\nwhile [[ ! -e $SSH_GATE ]]; do sleep 0.05; done\necho 'Finished demo'\nexit 255\n")
        ssh.chmod(0o755)
        env = dict(self.env, PATH=f"{fakebin}:{os.environ['PATH']}", SSH_ARGS=str(self.root / "ssh.args"),
                   SSH_GATE=str(self.root / "ssh.gate"))
        known_hosts = state / "known_hosts"
        known_hosts.touch()

        def populate_known_hosts():
            time.sleep(0.1)
            known_hosts.write_text("bench.example.test ssh-ed25519 AAAA\n")

        writer = threading.Thread(target=populate_known_hosts)
        writer.start()
        process = subprocess.Popen([str(self.watch), "--state", str(state)], text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            ready = selector.select(timeout=4)
            self.assertTrue(ready, "watcher buffered SSH output until SSH exited")
            first_line = process.stdout.readline()
            self.assertEqual(first_line.strip(), "Starting sysbench_single repetition 1")
        finally:
            (self.root / "ssh.gate").touch()
            writer.join()
            selector.close()
        out, err = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, err)
        args = (self.root / "ssh.args").read_text()
        self.assertIn("BatchMode=yes", args)
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("/root/bench-done", args)
        self.assertIn("harness.log", args)
        self.assertIn("Finished demo", out)

    def test_ssh_zero_without_completion_is_failure(self):
        state = self.state("hcloud-incomplete")
        (state / "create-1.json").write_text(json.dumps({"server": {
            "id": 1, "public_net": {"ipv4": {"ip": "bench.example.test"}}}}))
        (state / "known_hosts").write_text("bench.example.test ssh-ed25519 AAAA\n")
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        ssh = fakebin / "ssh"
        ssh.write_text("#!/usr/bin/env bash\necho 'Starting test'\nexit 0\n")
        ssh.chmod(0o755)
        env = dict(self.env, PATH=f"{fakebin}:{os.environ['PATH']}")
        result = self.run_watch("--state", state, env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("before guest completion was observed", result.stderr)

    def test_auth_failure_is_not_masked(self):
        state = self.state("hcloud-auth")
        (state / "create-1.json").write_text(json.dumps({"server": {
            "id": 1, "public_net": {"ipv4": {"ip": "bench.example.test"}}}}))
        (state / "known_hosts").write_text("bench.example.test ssh-ed25519 AAAA\n")
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        ssh = fakebin / "ssh"
        ssh.write_text("#!/usr/bin/env bash\necho 'Finished even though auth failed'\necho 'Permission denied (publickey).' >&2\nexit 255\n")
        ssh.chmod(0o755)
        env = dict(self.env, PATH=f"{fakebin}:{os.environ['PATH']}")
        result = self.run_watch("--state", state, env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Permission denied", result.stderr)

    def test_direct_aws_target_with_dotted_plan_known_hosts(self):
        hosts = self.root / 'aws/c7i.xlarge/known_hosts'
        hosts.parent.mkdir(parents=True)
        hosts.write_text('bench.example.test ssh-ed25519 AAAA\n')
        ssh = self.script_dir / 'ssh'
        ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$SSH_ARGS"\necho __CLOUDBENCH_DONE__\n')
        ssh.chmod(0o755)
        log = self.root / 'ssh.args'
        env = dict(self.env, PATH=f'{self.script_dir}:{os.environ["PATH"]}', SSH_ARGS=str(log))
        result = self.run_watch('--target', 'root@bench.example.test', '--known-hosts', hosts, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('UserKnownHostsFile=' + str(hosts), log.read_text())
        self.assertIn('StrictHostKeyChecking=yes', log.read_text())

    def test_auto_selection_uses_its_collected_path_after_transport_loss(self):
        state = self.state("hcloud-auto")
        (state / "create-1.json").write_text(json.dumps({"server": {
            "id": 1, "public_net": {"ipv4": {"ip": "bench.example.test"}}}}))
        (state / "known_hosts").write_text("bench.example.test ssh-ed25519 AAAA\n")
        result_dir = self.root / "results" / "run-auto"
        result_dir.mkdir(parents=True)
        (result_dir / "meta.json").write_text(json.dumps({"exit_code": 0}))
        (result_dir / "summary.json").write_text(json.dumps([{"test": "compile", "status": "ok"}]))
        (state / "collected-1.path").write_text(f"{result_dir}\n")
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        ssh = fakebin / "ssh"
        ssh.write_text("#!/usr/bin/env bash\necho 'Connection closed by remote host' >&2\nexit 255\n")
        ssh.chmod(0o755)
        env = dict(self.env, PATH=f"{fakebin}:{os.environ['PATH']}")
        result = self.run_watch(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Validated collected results", result.stderr)

    def test_plan_prefers_known_match_to_newer_pending_metadata(self):
        matched = self.state("hcloud-a-match", "cx33")
        pending = self.state("hcloud-z-pending", "cax21")
        (pending / "invocation.json").write_text("")
        (matched / "create-1.json").write_text(json.dumps({"server": {
            "id": 1, "public_net": {"ipv4": {"ip": "bench.example.test"}}}}))
        (matched / "known_hosts").write_text("bench.example.test ssh-ed25519 AAAA\n")
        result_dir = self.root / "results" / "run-matched"
        result_dir.mkdir(parents=True)
        (result_dir / "meta.json").write_text(json.dumps({"exit_code": 0}))
        (result_dir / "summary.json").write_text(json.dumps([{"test": "compile", "status": "ok"}]))
        (matched / "collected-1.path").write_text(f"{result_dir}\n")
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        ssh = fakebin / "ssh"
        ssh.write_text("#!/usr/bin/env bash\necho 'Connection closed by remote host' >&2\nexit 255\n")
        ssh.chmod(0o755)
        env = dict(self.env, PATH=f"{fakebin}:{os.environ['PATH']}")
        result = self.run_watch("--plan", "cx33", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Validated collected results", result.stderr)
        self.assertNotIn("Timed out waiting for a matching active state", result.stderr)

    def test_validated_collected_results_cover_transport_disappearance(self):
        state = self.state("hcloud-collected")
        (state / "create-1.json").write_text(json.dumps({"server": {
            "id": 1, "public_net": {"ipv4": {"ip": "bench.example.test"}}}}))
        (state / "known_hosts").write_text("bench.example.test ssh-ed25519 AAAA\n")
        result_dir = self.root / "results" / "hetzner" / "cx33" / "run-1"
        result_dir.mkdir(parents=True)
        (result_dir / "meta.json").write_text(json.dumps({"exit_code": 0}))
        (result_dir / "summary.json").write_text(json.dumps([{"test": "compile", "status": "ok"}]))
        (state / "collected-1.path").write_text(f"{result_dir}\n")
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        ssh = fakebin / "ssh"
        ssh.write_text("#!/usr/bin/env bash\necho 'Connection closed by remote host' >&2\nexit 255\n")
        ssh.chmod(0o755)
        env = dict(self.env, PATH=f"{fakebin}:{os.environ['PATH']}")
        result = self.run_watch("--state", state, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Validated collected results", result.stderr)
        for rows in ([{'test': 'compile', 'status': 'error'}],
                     [{'test': 'setup', 'status': 'ok'}], []):
            with self.subTest(rows=rows):
                (result_dir / 'summary.json').write_text(json.dumps(rows))
                result = self.run_watch('--state', state, env=env)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn('Validated collected results', result.stderr)
                self.assertIn('before guest completion was observed', result.stderr)

    def test_watcher_selects_existing_keys_and_rejects_explicit_missing_key(self):
        default = pathlib.Path(self.env['HOME']) / '.ssh/cloud-bench'
        default.parent.mkdir(parents=True)
        explicit = self.root / 'custom key'
        explicit.write_text('fixture-key')
        known_hosts = self.root / 'known_hosts'
        known_hosts.write_text('bench.example.test ssh-ed25519 AAAA\n')
        log = self.root / 'identity-args'
        fakebin = self.root / 'fakebin'
        fakebin.mkdir()
        ssh = fakebin / 'ssh'
        ssh.write_text("#!/usr/bin/env python3\nimport json,os,pathlib,sys\npathlib.Path(os.environ['TEST_SSH_ARGS']).write_text(json.dumps(sys.argv[1:]))\nprint('__CLOUDBENCH_DONE__')\n")
        ssh.chmod(0o755)
        for agent in (False, True):
            for mode in ('default', 'explicit', 'missing', 'fallback', 'empty'):
                with self.subTest(agent=agent, mode=mode):
                    env = dict(self.env, PATH=f"{fakebin}:{os.environ['PATH']}", TEST_SSH_ARGS=str(log))
                    env.pop('SSH_AUTH_SOCK', None)
                    if agent: env['SSH_AUTH_SOCK'] = str(self.root / 'agent.sock')
                    default.unlink(missing_ok=True)
                    if mode in ('default', 'explicit', 'missing'): default.write_text('fixture-key')
                    if mode == 'explicit': env['CLOUD_BENCH_SSH_KEY'] = str(explicit)
                    if mode == 'missing': env['CLOUD_BENCH_SSH_KEY'] = str(self.root / 'missing-key')
                    if mode == 'empty': env['CLOUD_BENCH_SSH_KEY'] = ''
                    log.unlink(missing_ok=True)
                    result = self.run_watch('--target', 'root@bench.example.test', '--known-hosts', known_hosts, env=env)
                    if mode in ('missing', 'empty'):
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn('CLOUD_BENCH_SSH_KEY file does not exist', result.stderr)
                        self.assertFalse(log.exists())
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args = json.loads(log.read_text())
                    if mode == 'fallback':
                        self.assertNotIn('-i', args)
                        self.assertNotIn('IdentitiesOnly=yes', args)
                    else:
                        self.assertEqual(args[args.index('-i')+1], str(default if mode == 'default' else explicit))
                        self.assertIn('IdentitiesOnly=yes', args)


if __name__ == "__main__":
    unittest.main()
