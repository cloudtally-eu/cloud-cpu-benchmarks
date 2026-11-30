#!/usr/bin/env python3
"""Scaleway lifecycle driver; run-scw.sh is the operator entry point."""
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
                           identity, ignore_signals,
                           non_cloud_environment as non_scw_environment)


KINDS = {'server': ('instance', 'server'), 'ip': ('instance', 'ip'),
         'volume': ('block', 'volume'), 'local-volume': ('instance', 'volume')}


class Runner(ProcessRunner):
    def __init__(self, args, script_dir, config):
        self.args, self.script_dir, self.config = args, script_dir, config
        self.project = os.environ['SCW_DEFAULT_PROJECT_ID']
        self.zone = args.zone
        self.tag = 'cloud-bench-run=' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex
        self.tags = ['tags.0=cloud-bench', f'tags.1={self.tag}']
        self.state = None
        self.known = {kind: set() for kind in KINDS}
        self.secrets = [os.environ[key] for key in ('SCW_ACCESS_KEY', 'SCW_SECRET_KEY',
                        'SCW_DEFAULT_PROJECT_ID', 'SCW_DEFAULT_ORGANIZATION_ID') if os.environ.get(key)]
        self.env = dict(os.environ, SCW_CONFIG_PATH=str(config), SCW_SEND_TELEMETRY='false')
        self.env.pop('SCW_PROFILE', None)

    def remember(self, kind, output):
        """Journal creation IDs even when cancellation or a later CLI step fails."""
        if kind is None or not output.strip():
            return
        try:
            row = json.loads(output)
            if kind == 'ip':
                row = row['ip']
            resource_id = identity(row['id'])
        except (ValueError, KeyError, TypeError):
            return  # Partial/no JSON still requires tag-based recovery.
        self.known[kind].add(resource_id)
        saved = {key: row[key] for key in ('id', 'address', 'tags') if key in row}
        try:
            (self.state / f'create-{kind}.json').write_text(json.dumps(saved) + '\n')
        except OSError as error:
            self.log(f'Cannot persist {kind} ID; retained in memory for cleanup: {error}')

    def scw(self, *args, mutating=False, record_kind=None, timeout=None):
        if timeout is None:
            # Forced deletion can run three consecutive SDK 10-minute waits:
            # stable state, poweroff, and post-delete stabilization.
            timeout = 3 * WAIT_TIMEOUT + 60 if args[:3] == ('instance', 'server', 'delete') else WAIT_TIMEOUT + 60
            if '--wait' not in args:
                timeout = 180
        code, output = self.process(['scw', '--config', str(self.config), '-o', 'json', *args],
                                    mutating=mutating, env=self.env, record_kind=record_kind, timeout=timeout)
        if code:
            raise RuntimeError(f'scw {" ".join(args[:3])} failed (exit {code})')
        return json.loads(output) if output.strip() else None

    def listed(self, kind, *, preflight=False):
        args = [*KINDS[kind], 'list', f'project-id={self.project}',
                f'zone={"all" if preflight else self.zone}']
        if not preflight:
            args.append(f'tags.0={self.tag}')
        rows = self.scw(*args)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError(f'{kind} list is not an array of resources')
        # Do not rely on filter semantics (SBS multi-tag filters use OR).
        if preflight:
            for row in rows:
                identity(row['id'])
                tags = row.get('tags')
                if tags is not None and (not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags)):
                    raise ValueError('Invalid server tags in project preflight')
            return rows
        selected = []
        for row in rows:
            tags = row.get('tags') or []
            if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
                raise ValueError(f'Invalid {kind} tags in cleanup inventory')
            if self.tag in tags:
                identity(row['id'])
                selected.append(row)
        return selected

    def preflight(self):
        keep = {identity(value) for value in re.split(r'[\s,]+', os.environ.get('CLOUD_BENCH_KEEP_SERVERS', '').strip()) if value}
        unexpected = [row['id'] for row in self.listed('server', preflight=True)
                      if 'cloud-bench' not in (row.get('tags') or []) and identity(row['id']) not in keep]
        if unexpected:
            raise RuntimeError('project contains non-benchmark servers; wrong token/project? ' + ' '.join(unexpected))

    def create(self, kind, *args):
        row = self.scw(*KINDS[kind], 'create', f'zone={self.zone}',
                       *self.tags, *args, mutating=True, record_kind=kind)
        # The generated IP command returns CreateIPResponse; the handwritten
        # server command and SBS command return the resource object directly.
        if kind == 'ip':
            row = row['ip']
        identity(row['id'])
        return row

    def run(self, public_key):
        self.preflight()
        images = self.scw('marketplace', 'local-image', 'list', 'image-label=ubuntu_noble',
                          'type=instance_sbs', 'order-by=created_at_desc', f'zone={self.zone}')
        image = next((row for row in images if self.args.type in row.get('compatible_commercial_types', [])
                      and row.get('zone') == self.zone and row.get('type') == 'instance_sbs'), None)
        if image is None:
            raise RuntimeError('No Ubuntu 24.04 SBS image compatible with this type and zone')
        image_id = identity(image['id'])
        image = self.scw('instance', 'image', 'get', image_id, f'zone={self.zone}')['image']
        snapshot = image['root_volume']
        if snapshot.get('volume_type') != 'sbs_snapshot' or image.get('extra_volumes'):
            raise RuntimeError('Expected an Ubuntu SBS image with exactly one root snapshot')
        snapshot_id = identity(snapshot['id'])
        size = self.args.root_volume_gb * 10**9
        if int(snapshot['size']) > size:
            raise RuntimeError('Ubuntu image exceeds root volume size; increase --root-volume-gb')
        self.args.outdir.mkdir(parents=True, exist_ok=True)
        self.args.state_dir.mkdir(parents=True, exist_ok=True)
        self.state = Path(tempfile.mkdtemp(prefix='scw-' + self.tag.split('=', 1)[1] + '.', dir=self.args.state_dir))
        (self.state / 'invocation.json').write_text(json.dumps({
            'provider': 'scaleway', 'plan': self.args.type.lower(), 'region': self.zone,
            'run_tag': self.tag, 'outdir': str(self.args.outdir), 'root_volume_gb': self.args.root_volume_gb}) + '\n')
        self.log(f'State retained: {self.state}')
        payload = self.user_data('scaleway', self.args.type.lower(), self.zone, public_key)
        user_data = self.write_user_data(payload)
        volume = self.create('volume', f'name=cloud-bench-{self.tag.split("=", 1)[1]}',
                             f'from-snapshot.snapshot-id={snapshot_id}', f'from-snapshot.size={self.args.root_volume_gb}GB',
                             'perf-iops=5000', '--wait')
        ip = self.create('ip', 'type=routed_ipv4')
        address = str(ipaddress.IPv4Address(ip['address']))
        server = self.create('server', f'name=cloud-bench-{self.tag.split("=", 1)[1]}',
                             f'type={self.args.type}', 'image=none', f'root-volume={volume["id"]}',
                             f'ip={ip["id"]}', 'dynamic-ip-required=false', 'stopped=true',
                             f'tags.2=AUTHORIZED_KEY={public_key.replace(" ", "_")}')
        # The create convenience option logs user-data failures as warnings.
        # A separate checked call prevents booting without the benchmark payload.
        self.scw('instance', 'user-data', 'set', f'server-id={server["id"]}',
                  'key=cloud-init', f'content=@{user_data}', f'zone={self.zone}', mutating=True)
        self.scw('instance', 'server', 'action', server['id'], 'action=poweron', f'zone={self.zone}', '--wait', mutating=True)
        return self.collect_run(f'root@{address}', ('scaleway', self.args.type.lower(), self.zone))

    def wait_server_absent(self, resource_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            rows = self.scw('instance', 'server', 'list', f'project-id={self.project}',
                            f'zone={self.zone}', f'servers.0={resource_id}', timeout=30)
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError('Invalid server disappearance response')
            if not any(identity(row['id']) == resource_id for row in rows):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError(f'Server {resource_id} has not disappeared')

    def wait_volume_detached(self, resource_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            row = self.scw('block', 'volume', 'get', resource_id, f'zone={self.zone}', timeout=30)
            # "available" alone is insufficient: SBS reference removal is async.
            if identity(row['id']) != resource_id or not isinstance(row.get('references'), list):
                raise ValueError('Invalid SBS detach response')
            if row.get('status') == 'available' and all(
                    isinstance(ref, dict) and ref.get('status') == 'detached' for ref in row['references']):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError(f'Volume {resource_id} is still attached or unavailable')

    def cleanup(self):
        if self.state is None:
            return True
        if not self.args.yes:
            try:
                self.log(f'Delete this run\'s server, public IP and volumes ({self.tag})? [y/N]')
                answer = input()
            except EOFError:
                answer = ''
            if answer.lower() != 'y':
                self.log('Deletion declined; resources retained for manual cleanup.')
                self.verify(wait=False)
                return False
        # Server first, without cascading deletes: each dependent resource has its
        # own tag at creation, so cleanup never touches an unowned volume or IP.
        for kind in KINDS:
            try:
                rows = self.listed(kind)
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
                self.log(f'Cannot discover {kind}: {error}; trying recorded resource IDs.')
                rows = []
            ids = self.known[kind] | {identity(row['id']) for row in rows if 'cloud-bench' in (row.get('tags') or [])}
            for resource_id in sorted(ids):
                for attempt in range(3):
                    try:
                        if kind == 'volume':
                            self.wait_volume_detached(resource_id)
                        extra = ['with-volumes=none', 'with-ip=false', 'force-shutdown=true', '--wait'] if kind == 'server' else []
                        self.scw(*KINDS[kind], 'delete', resource_id, f'zone={self.zone}', *extra, mutating=True)
                        if kind == 'server':
                            self.wait_server_absent(resource_id)
                        self.known[kind].discard(resource_id)
                        break
                    except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
                        self.log(f'{kind} delete {resource_id}, attempt {attempt+1}/3: {error}')
                        if attempt < 2:
                            time.sleep((5, 15)[attempt])
        return self.verify()

    def verify(self, *, wait=True):
        # SBS deletion is asynchronous. Bound the wait and never treat an API
        # error as proof that the resource disappeared.
        for attempt in range(3 if wait else 1):
            problems = []
            for kind in KINDS:
                try:
                    remaining = self.listed(kind)
                    saved = [{'id': row['id'], 'tags': row.get('tags')} for row in remaining]
                    (self.state / f'remaining-{kind}.json').write_text(json.dumps(saved) + '\n')
                    for row in remaining:
                        problems.append(f'Resource left behind: {kind} {row["id"]}; run: scw {" ".join(KINDS[kind])} delete {row["id"]} zone={self.zone}')
                except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
                    problems.append(f'Cannot verify {kind} cleanup: {error}')
            if not problems:
                self.log(f'Cleanup verified: no servers, public IPs or volumes remain tagged {self.tag}')
                (self.state / 'deleted-ids').write_text('cleanup verified\n')
                return True
            if wait and attempt < 2:
                time.sleep((5, 15)[attempt])
        for problem in problems:
            self.log(problem)
        return False


def main():
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--type', required=True, type=str.upper)
    parser.add_argument('--zone', default='fr-par-1')
    parser.add_argument('--outdir', type=Path, default=script_dir / 'runs')
    parser.add_argument('--state-dir', type=Path, default=script_dir / 'runs/state')
    parser.add_argument('--root-volume-gb', type=int, default=20)
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--quick', action='store_true')
    args = parser.parse_args()
    for name in ('SCW_ACCESS_KEY', 'SCW_SECRET_KEY', 'SCW_DEFAULT_PROJECT_ID', 'SCW_DEFAULT_ORGANIZATION_ID'):
        if not os.environ.get(name):
            parser.error(f'Export {name}; credentials are only read from the environment')
    for name in ('SCW_DEFAULT_PROJECT_ID', 'SCW_DEFAULT_ORGANIZATION_ID', 'CLOUD_BENCH_KEEP_SERVERS'):
        try:
            for value in re.split(r'[\s,]+', os.environ.get(name, '').strip()):
                if value:
                    identity(value)
        except ValueError:
            parser.error(f'{name} must contain Scaleway UUIDs only (unset leftover Hetzner IDs)')
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9-]*', args.type) or not re.fullmatch(r'(?:(fr-par|nl-ams|pl-waw)-[123]|it-mil-1)', args.zone):
        parser.error('Invalid commercial type or zone')
    if args.root_volume_gb < 10:
        parser.error('--root-volume-gb must be at least 10')
    key = Path(os.environ.get('CLOUD_BENCH_SSH_KEY', str(Path.home() / '.ssh/cloud-bench'))).expanduser()
    if not key.is_file() or not Path(str(key) + '.pub').is_file():
        parser.error('Scaleway requires the benchmark private key and its .pub file (CLOUD_BENCH_SSH_KEY, default ~/.ssh/cloud-bench)')
    public_key = Path(str(key) + '.pub').read_text().strip().split()
    if len(public_key) < 2 or not public_key[0].startswith(('ssh-', 'ecdsa-')):
        parser.error('Invalid benchmark public SSH key')
    public_key = ' '.join(public_key[:2])
    validation = subprocess.run(['ssh-keygen', '-l', '-f', str(key) + '.pub'],
                                text=True, capture_output=True, env=non_scw_environment(os.environ))
    if validation.returncode:
        parser.error('Invalid benchmark .pub file; recreate it from the matching private key')
    # Ensure the collector uses the same identity even for an explicitly selected path.
    os.environ['CLOUD_BENCH_SSH_KEY'] = str(key.resolve())
    args.outdir, args.state_dir = args.outdir.resolve(), args.state_dir.resolve()
    os.umask(0o077)
    rc = 1
    with tempfile.NamedTemporaryFile(prefix='cloud-bench-scw-', mode='w') as config:
        config.write('{}\n'); config.flush()
        runner = Runner(args, script_dir, config.name)
        def interrupt(number, _frame):
            raise Interrupted(number)
        for number in SIGNALS:
            signal.signal(number, interrupt)
        try:
            rc = runner.run(public_key)
        except Interrupted as error:
            rc = error.code
        except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
            runner.log(str(error))
        finally:
            ignore_signals()
            if not runner.cleanup():
                rc = rc or 1
    return rc


if __name__ == '__main__':
    sys.exit(main())
