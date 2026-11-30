"""Shared subprocess, signal and result handling for cloud-bench runners."""
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import uuid
from pathlib import Path

SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
WAIT_TIMEOUT = 600


def non_cloud_environment(env):
    return {key: value for key, value in env.items()
            if not key.startswith(('OS_', 'SCW_', 'OVH_')) and key != 'HCLOUD_TOKEN'}


def ignore_signals():
    for number in SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def identity(value):
    if not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', value):
        raise ValueError(f'not a UUID: {value}')
    return str(uuid.UUID(value))


class Interrupted(BaseException):
    def __init__(self, number):
        self.code = 128 + number


def signal_process(proc, number):
    try:
        os.killpg(proc.pid, number)
    except ProcessLookupError:
        pass  # The process can finish between timeout/cancellation and signalling.


class ProcessRunner:
    def log(self, message):
        for secret in self.secrets:
            message = message.replace(secret, '[redacted]')
        print(message, file=sys.stderr, flush=True)

    def process(self, command, *, timeout=180, mutating=False, env=None, record_kind=None):
        # Only the selected cloud CLI receives cloud variables. Generator and
        # SSH children must not inherit credentials or provider overrides.
        child_env = non_cloud_environment(self.env) if env is None else env
        proc = None
        deferred, handlers = [], {}
        try:
            # Defer cancellation until Popen's return value is assigned. A signal
            # between fork/exec and assignment must not lose a mutating child.
            # Cleanup's SIG_IGN handlers stay ignored, including during launch.
            for number in SIGNALS:
                handler = signal.getsignal(number)
                if handler != signal.SIG_IGN:
                    handlers[number] = handler
                    signal.signal(number, lambda n, _frame: deferred.append(n))
            try:
                proc = subprocess.Popen(command, env=child_env, text=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        stdin=subprocess.DEVNULL, start_new_session=True)
            finally:
                for number, handler in handlers.items():
                    signal.signal(number, handler)
            if deferred:
                raise Interrupted(deferred[0])
            stdout, stderr = proc.communicate(timeout=timeout)
        except Interrupted:
            # Further terminal signals must not interrupt this drain or cleanup.
            ignore_signals()
            if proc is None:
                raise
            if not mutating and proc.poll() is None:
                signal_process(proc, signal.SIGTERM)
            try:
                stdout, stderr = proc.communicate(timeout=timeout if mutating else 5)
            except subprocess.TimeoutExpired:
                signal_process(proc, signal.SIGKILL)
                stdout, stderr = proc.communicate()
            self.remember(record_kind, stdout)
            if stderr:
                self.log(stderr.rstrip())
            raise
        except subprocess.TimeoutExpired:
            signal_process(proc, signal.SIGKILL)
            stdout, stderr = proc.communicate()
            self.remember(record_kind, stdout)
            if stderr:
                self.log(stderr.rstrip())
            raise RuntimeError(f'{command[0]} timed out; checking tagged resources') from None
        self.remember(record_kind, stdout)
        if stderr:
            self.log(stderr.rstrip())
        return proc.returncode, stdout

    def user_data(self, provider, plan, region, public_key):
        command = [str(self.script_dir / 'make-user-data.sh'), '--provider', provider,
                   '--plan', plan, '--region', region]
        if self.args.quick:
            command.append('--quick')
        code, output = self.process(command)
        if code:
            raise RuntimeError('make-user-data.sh failed')
        payload = json.loads(output.split('\n', 1)[1])
        payload.update(disable_root=False, ssh_pwauth=False, allow_public_ssh_keys=False,
                       users=[{'name': 'root', 'ssh_authorized_keys': [public_key]}])
        return payload

    def write_user_data(self, payload):
        path = self.state / 'user-data.yaml'
        path.write_text('#cloud-config\n' + json.dumps(payload) + '\n')
        if path.stat().st_size >= 16384:
            raise RuntimeError('Generated user-data must be smaller than 16384 bytes')
        return path

    def collect_run(self, target, labels):
        known_hosts = self.state / 'known_hosts'
        follow = ['./watch.sh', '--target', target, '--known-hosts', str(known_hosts)]
        self.log('Follow: ' + shlex.join(follow))
        code, output = self.process([str(self.script_dir / 'collect.sh'), '--known-hosts',
                                     str(known_hosts), target, str(self.args.outdir)], timeout=24 * 3600)
        if output.strip():
            collected = Path(output.strip()).resolve()
            collected.relative_to(self.args.outdir)
            meta_path = collected / 'meta.json'
            meta = json.loads(meta_path.read_text())
            if tuple(meta.get(key) for key in ('provider', 'plan', 'region')) != labels:
                raise RuntimeError('Collected run labels do not match the requested benchmark')
            meta['host_metrics'] = 'unavailable'
            pending = collected / '.meta-cloud.tmp'
            pending.write_text(json.dumps(meta, indent=2) + '\n')
            pending.replace(meta_path)
            (self.state / 'collected.path').write_text(str(collected) + '\n')
            print(collected, flush=True)
        elif code == 0:
            raise RuntimeError('Collection returned no benchmark directory')
        return code
