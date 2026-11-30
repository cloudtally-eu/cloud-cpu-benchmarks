#!/usr/bin/env python3
"""DigitalOcean lifecycle driver using the official doctl 2.1.0 CLI."""
import argparse
import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from runner_common import (SIGNALS, WAIT_TIMEOUT, Interrupted, ProcessRunner,
                           ignore_signals, non_cloud_environment)

SIZES = ('s-4vcpu-8gb', 's-4vcpu-8gb-amd', 's-4vcpu-8gb-intel', 'c-4')
IMAGE = 'ubuntu-24-04-x64'
ERRORS = (RuntimeError, ValueError, KeyError, TypeError, OSError)


def identity(value):
    text = str(value)
    if isinstance(value, bool) or not re.fullmatch(r'[1-9][0-9]*', text) or int(text) > 2**63 - 1:
        raise ValueError('Expected a positive DigitalOcean resource ID')
    return int(text)


def child_environment(env):
    # The shared helper stays unchanged for live SCW/OVH batches. This runner's
    # default child environment is token-free even before calling that helper.
    return {key: value for key, value in non_cloud_environment(env).items()
            if not key.startswith(('DIGITALOCEAN_', 'DOCTL_'))}


class Runner(ProcessRunner):
    def __init__(self, args, script_dir, token, config):
        self.args, self.script_dir, self.config = args, script_dir, config
        self.env = child_environment(os.environ)
        self.do_env = dict(self.env, DIGITALOCEAN_ACCESS_TOKEN=token)
        self.secrets = [token]
        self.run_id = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex
        self.name = 'cloud-bench-' + self.run_id
        self.tag = 'cloud-bench-run-' + self.run_id
        self.known = {'droplet': set(), 'ssh-key': set()}
        self.ambiguous = set()
        self.state = None

    def api(self, kind, action, *args, mutating=False, record_kind=None, timeout=180):
        command = ['doctl', '--config', str(self.config), '--context', 'default',
                   '--output', 'json', '--interactive=false', '--http-retry-max', '0',
                   'compute', kind, action, *map(str, args)]
        code, output = self.process(command, env=self.do_env, timeout=timeout,
                                    mutating=mutating, record_kind=record_kind)
        if code:
            # doctl 2.x emits structured errors on stdout in JSON mode.
            try:
                error = json.loads(output)
                for item in error.get('errors', []) if isinstance(error, dict) else []:
                    if isinstance(item, dict) and isinstance(item.get('detail'), str):
                        self.log(item['detail'])
            except ValueError:
                pass
            raise RuntimeError(f'doctl compute {kind} {action} failed (exit {code})')
        rows = json.loads(output) if output.strip() else []
        # doctl's JSON displayers encode nil slices as null, including empty lists.
        if rows is None:
            rows = []
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError(f'Expected doctl {kind} JSON array')
        return rows

    @staticmethod
    def one(rows):
        if len(rows) != 1:
            raise ValueError('Expected exactly one DigitalOcean resource')
        return rows[0]

    def remember(self, kind, output):
        if kind not in self.known or not output.strip():
            return
        try:
            rows = json.loads(output)
            for row in rows:
                resource_id = identity(row['id'])
                self.known[kind].add(resource_id)
                try:
                    (self.state / f'create-{kind}.json').write_text(json.dumps({
                        'id': resource_id, 'name': self.name, 'tags': row.get('tags', [])}) + '\n')
                except OSError as error:
                    self.log(f'Cannot save {kind} ID; retained in memory: {error}')
        except (ValueError, KeyError, TypeError):
            pass  # Incomplete output still requires discovery by tag/name.

    def listed(self, kind, *, preflight=False):
        args = [] if kind != 'droplet' or preflight else ['--tag-name', self.tag]
        rows = self.api(kind, 'list', *args)
        # v2.1.0 silently drops failed pages after its first 200-row page.
        # Refuse inventories that might be incomplete, rather than certify them.
        if len(rows) >= 200:
            raise RuntimeError(f'{kind} inventory reaches doctl pagination boundary (200); use a smaller benchmark account')
        if kind == 'droplet' and preflight:
            gpu_rows = self.api(kind, 'list', '--gpus')
            if len(gpu_rows) >= 200:
                raise RuntimeError('GPU droplet inventory reaches doctl pagination boundary (200)')
            rows += gpu_rows
        selected = {}
        for row in rows:
            resource_id = identity(row['id'])
            if kind == 'droplet':
                tags = row.get('tags') or []
                if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
                    raise ValueError('Invalid droplet tags')
            if preflight or self.owned(kind, row):
                selected[resource_id] = row
        return list(selected.values())

    def owned(self, kind, row):
        return self.tag in (row.get('tags') or []) if kind == 'droplet' else row.get('name') == self.name

    def tags(self):
        rows = self.api('tag', 'list')
        if len(rows) >= 200:
            raise RuntimeError('Tag inventory reaches doctl pagination boundary (200)')
        if not all(isinstance(row.get('name'), str) for row in rows):
            raise ValueError('Invalid tag inventory')
        return [row for row in rows if row['name'] == self.tag]

    def preflight(self):
        keep = {identity(value) for value in re.split(r'[\s,]+', os.environ.get('CLOUD_BENCH_KEEP_SERVERS', '').strip()) if value}
        if any('cloud-bench' not in (row.get('tags') or []) and identity(row['id']) not in keep
               for row in self.listed('droplet', preflight=True)):
            raise RuntimeError('Account contains non-benchmark droplets; list approved IDs in CLOUD_BENCH_KEEP_SERVERS')
        # Check recovery inventories before uploading anything to the account.
        self.listed('ssh-key', preflight=True)
        self.tags()

    def resources(self):
        region = self.one([row for row in self.api('region', 'list') if row.get('slug') == self.args.region])
        size = self.one([row for row in self.api('size', 'list') if row.get('slug') == self.args.size])
        if (region.get('available') is not True or self.args.size not in region.get('sizes', [])
                or size.get('available') is not True or self.args.region not in size.get('regions', [])
                or size.get('vcpus') != 4 or size.get('memory') != 8192):
            raise RuntimeError(f'Requested four-vCPU/eight-GiB size is unavailable in {self.args.region}')
        image = self.one(self.api('image', 'get', IMAGE))
        if (image.get('slug') != IMAGE or image.get('distribution') != 'Ubuntu'
                or image.get('public') is not True or image.get('status') != 'available'
                or self.args.region not in image.get('regions', [])
                or int(size.get('disk', 0)) < max(10, int(image.get('min_disk_size', 0)))):
            raise RuntimeError('Expected the public Ubuntu 24.04 x64 image and sufficient included boot disk')
        return size

    def run(self, public_key):
        self.preflight()
        size = self.resources()
        self.args.state_dir.mkdir(parents=True, exist_ok=True)
        self.args.outdir.mkdir(parents=True, exist_ok=True)
        self.state = Path(tempfile.mkdtemp(prefix='do-' + self.run_id + '.', dir=self.args.state_dir))
        (self.state / 'invocation.json').write_text(json.dumps({
            'provider': 'digitalocean', 'plan': self.args.size, 'region': self.args.region,
            'run_id': self.run_id, 'run_tag': self.tag, 'outdir': str(self.args.outdir),
            'image': IMAGE, 'size': size}) + '\n')
        self.log(f'State retained: {self.state}')
        payload = self.user_data('digitalocean', self.args.size, self.args.region, public_key)
        user_data = self.write_user_data(payload)
        # DO sends a temporary password email unless an API SSH key is supplied.
        # Use a unique bootstrap key; cloud-init installs the benchmark key.
        bootstrap = self.state / 'bootstrap-key'
        try:
            code, _ = self.process(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(bootstrap)])
            if code:
                raise RuntimeError('Cannot generate per-run bootstrap SSH key')
        finally:
            bootstrap.unlink(missing_ok=True)
        self.ambiguous.add('ssh-key')
        key = self.one(self.api('ssh-key', 'import', self.name, '--public-key-file', str(bootstrap) + '.pub',
                                mutating=True, record_kind='ssh-key'))
        key_id = identity(key['id'])
        if key.get('name') != self.name:
            raise RuntimeError('Imported bootstrap key name did not match this invocation')
        self.ambiguous.discard('ssh-key')
        self.ambiguous.add('droplet')
        droplet = self.one(self.api('droplet', 'create', self.name, '--size', self.args.size,
            '--image', IMAGE, '--region', self.args.region, '--tag-names', 'cloud-bench,' + self.tag,
            '--ssh-keys', key_id, '--user-data-file', user_data, '--enable-backups=false',
            '--enable-monitoring=false', '--droplet-agent=false', '--enable-private-networking=false',
            '--enable-public-networking=true', mutating=True, record_kind='droplet'))
        droplet_id = identity(droplet['id'])
        self.ambiguous.discard('droplet')
        address = self.wait_active(droplet_id)
        return self.collect_run(f'root@{address}', ('digitalocean', self.args.size, self.args.region))

    def wait_active(self, droplet_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            row = self.one(self.api('droplet', 'get', droplet_id, timeout=30))
            if (identity(row['id']) != droplet_id or not self.owned('droplet', row)
                    or row.get('region', {}).get('slug') != self.args.region
                    or row.get('size_slug') != self.args.size or row.get('image', {}).get('slug') != IMAGE):
                raise RuntimeError('Droplet identity, tags or requested configuration changed')
            if row.get('volume_ids') or row.get('backup_ids') or 'backups' in (row.get('features') or []):
                raise RuntimeError('Unexpected volume or backup on benchmark droplet')
            if row.get('status') == 'active':
                for entry in row.get('networks', {}).get('v4', []):
                    if entry.get('type') == 'public':
                        return str(ipaddress.IPv4Address(entry['ip_address']))
            if row.get('status') == 'archive' or time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError('Timed out waiting for active droplet with public IPv4')

    def wait_absent(self, kind, resource_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            if all(identity(row['id']) != resource_id for row in self.listed(kind, preflight=True)):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError(f'{kind} {resource_id} has not disappeared')

    def delete_resources(self, kind, ids):
        for resource_id in sorted(ids):
            for attempt in range(3):
                try:
                    self.api(kind, 'delete', resource_id, '--force', mutating=True)
                    self.wait_absent(kind, resource_id)
                    self.known[kind].discard(resource_id)
                    break
                except ERRORS as error:
                    self.log(f'{kind} delete {resource_id}, attempt {attempt+1}/3: {error}')
                    if attempt < 2:
                        time.sleep((5, 15)[attempt])

    def remaining(self, kind):
        rows = [row for row in self.listed(kind, preflight=True)
                if self.owned(kind, row) or identity(row['id']) in self.known[kind]]
        self.known[kind].update(identity(row['id']) for row in rows if self.owned(kind, row))
        (self.state / f'remaining-{kind}.json').write_text(json.dumps([
            {key: row[key] for key in ('id', 'name', 'tags') if key in row} for row in rows]) + '\n')
        return rows

    def verify(self, kind, *, wait=True, attempted=None):
        attempted, remaining = set(attempted or ()), set()
        for attempt in range(3 if wait else 1):
            try:
                rows = self.remaining(kind)
                remaining = {identity(row['id']) for row in rows}
                owned = {identity(row['id']) for row in rows if self.owned(kind, row)}
                if owned & attempted:
                    # A DO listing can show a deleted resource again after it looked absent.
                    self.log(f'{kind} still listed after deletion: '
                             + ' '.join(map(str, sorted(owned & attempted))) + '; deleting again')
                if wait and self.args.yes and owned:
                    attempted.update(owned)
                    self.delete_resources(kind, owned)
                    rows = self.remaining(kind)
                    remaining = {identity(row['id']) for row in rows}
                if not rows and (not wait or kind not in self.ambiguous or attempt == 2):
                    return True
                problem = f'{kind} left behind: ' + ' '.join(map(str, sorted(remaining)))
            except ERRORS as error:
                problem = f'Cannot verify {kind} cleanup: {error}'
            if wait and attempt < 2:
                time.sleep((5, 15)[attempt])
        self.log(problem)
        for resource_id in sorted(remaining | self.known[kind]):
            self.log(f'Check manually: doctl compute {kind} delete {resource_id} --force')
        return False

    def cleanup_tag(self):
        for attempt in range(3):
            try:
                if not self.tags():
                    return True
                self.api('tag', 'delete', self.tag, '--force', mutating=True)
            except ERRORS as error:
                self.log(f'Run tag delete, attempt {attempt+1}/3: {error}')
            if attempt < 2:
                time.sleep((5, 15)[attempt])
        try:
            if not self.tags():
                return True
        except ERRORS as error:
            self.log(f'Cannot verify run tag cleanup: {error}')
        self.log(f'Check manually: doctl compute tag delete {self.tag} --force')
        return False

    def cleanup(self):
        if self.state is None:
            return True
        for kind in self.known:
            for attempt in range(3):
                try:
                    self.known[kind].update(identity(row['id']) for row in self.listed(kind))
                    break
                except ERRORS as error:
                    self.log(f'Cannot discover {kind}, attempt {attempt+1}/3: {error}; trying recorded IDs')
                    if attempt < 2:
                        time.sleep((5, 15)[attempt])
        if not self.args.yes:
            self.log(f'Delete this run\'s droplets, bootstrap SSH keys and tag ({self.run_id})? [y/N]')
            try:
                answer = input()
            except EOFError:
                answer = ''
            if answer.lower() != 'y':
                for kind in self.known:
                    self.verify(kind, wait=False)
                self.log(f'Run tag retained: {self.tag}')
                return False
        clean = {}
        for kind in self.known:
            attempted = set(self.known[kind])
            self.delete_resources(kind, attempted)
            clean[kind] = self.verify(kind, attempted=attempted)
        tag_clean = self.cleanup_tag() if clean['droplet'] else False
        if all(clean.values()) and tag_clean:
            (self.state / 'deleted-ids').write_text('cleanup verified\n')
            self.log(f'Cleanup verified: no droplets, bootstrap keys or run tag remain for {self.run_id}')
            return True
        return False


def main():
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--size', required=True, choices=SIZES, type=str.lower)
    parser.add_argument('--region', default='fra1', choices=('fra1', 'ams3'), type=str.lower)
    parser.add_argument('--outdir', type=Path, default=script_dir / 'runs')
    parser.add_argument('--state-dir', type=Path, default=script_dir / 'runs/state')
    parser.add_argument('--quick', action='store_true')
    parser.add_argument('--yes', action='store_true')
    args = parser.parse_args()
    token = os.environ.get('DIGITALOCEAN_ACCESS_TOKEN')
    if not token:
        parser.error('Export DIGITALOCEAN_ACCESS_TOKEN; authentication is read only from the environment')
    try:
        for value in re.split(r'[\s,]+', os.environ.get('CLOUD_BENCH_KEEP_SERVERS', '').strip()):
            if value:
                identity(value)
    except ValueError:
        parser.error('CLOUD_BENCH_KEEP_SERVERS must contain positive DigitalOcean integer IDs only')
    key = Path(os.environ.get('CLOUD_BENCH_SSH_KEY', str(Path.home() / '.ssh/cloud-bench'))).expanduser()
    if not key.is_file() or not Path(str(key) + '.pub').is_file():
        parser.error('Benchmark private key and matching .pub required (CLOUD_BENCH_SSH_KEY, default ~/.ssh/cloud-bench)')
    validation = subprocess.run(['ssh-keygen', '-l', '-f', str(key) + '.pub'],
                                text=True, capture_output=True, env=child_environment(os.environ))
    if validation.returncode:
        parser.error('Invalid benchmark .pub file')
    public_key = ' '.join(Path(str(key) + '.pub').read_text().strip().split()[:2])
    args.outdir, args.state_dir = args.outdir.resolve(), args.state_dir.resolve()
    os.umask(0o077)
    with tempfile.NamedTemporaryFile(prefix='cloud-bench-do-', mode='w') as config:
        config.write('{}\n'); config.flush()
        runner = Runner(args, script_dir, token, config.name)
        runner.env['CLOUD_BENCH_SSH_KEY'] = str(key.resolve())
        def interrupt(number, _frame):
            raise Interrupted(number)
        for number in SIGNALS:
            signal.signal(number, interrupt)
        code = 1
        try:
            code = runner.run(public_key)
        except Interrupted as error:
            code = error.code
        except ERRORS as error:
            runner.log(str(error))
        finally:
            ignore_signals()
            if not runner.cleanup():
                code = code or 1
    return code


if __name__ == '__main__':
    sys.exit(main())
