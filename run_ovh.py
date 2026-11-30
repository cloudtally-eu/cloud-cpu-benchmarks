#!/usr/bin/env python3
"""OVHcloud Public Cloud lifecycle driver using OpenStackClient 10.5.0."""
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
                           identity, ignore_signals, non_cloud_environment)


IMAGE_NAME = 'Ubuntu 24.04'
NETWORK_NAME = 'Ext-Net'
FLAVORS = ('d2-8', 'c3-8', 'b3-16')


def auth_environment(args, parser):
    """Use only explicit OpenRC password credentials, never clouds.yaml auth."""
    for key in ('OS_AUTH_URL', 'OS_USERNAME', 'OS_PASSWORD', 'OS_USER_DOMAIN_NAME'):
        if not os.environ.get(key):
            parser.error(f'Export {key}; authentication is read only from the environment')
    if os.environ['OS_AUTH_URL'].rstrip('/') != 'https://auth.cloud.ovh.net/v3':
        parser.error('OS_AUTH_URL must be https://auth.cloud.ovh.net/v3')
    if os.environ.get('OS_AUTH_TYPE', 'v3password') != 'v3password':
        parser.error('OS_AUTH_TYPE must be v3password for this OpenRC runner')
    if os.environ.get('OS_IDENTITY_API_VERSION', '3') != '3':
        parser.error('OS_IDENTITY_API_VERSION must be 3')
    values = {key: os.environ[key] for key in ('OS_AUTH_URL', 'OS_USERNAME', 'OS_PASSWORD', 'OS_USER_DOMAIN_NAME')}
    project = os.environ.get('OS_PROJECT_ID') or os.environ.get('OS_TENANT_ID')
    if project:
        try:
            uuid.UUID(project)
        except ValueError:
            parser.error('OS_PROJECT_ID/OS_TENANT_ID must be an OpenStack project UUID')
        values['OS_PROJECT_ID'] = project
    else:
        project_name = os.environ.get('OS_PROJECT_NAME') or os.environ.get('OS_TENANT_NAME')
        if not project_name:
            parser.error('Export OS_PROJECT_ID/OS_TENANT_ID or OS_PROJECT_NAME/OS_TENANT_NAME')
        if not os.environ.get('OS_PROJECT_DOMAIN_NAME'):
            parser.error('Export OS_PROJECT_DOMAIN_NAME when using a project name')
        values.update(OS_PROJECT_NAME=project_name, OS_PROJECT_DOMAIN_NAME=os.environ['OS_PROJECT_DOMAIN_NAME'])
    secrets = list(values.values())
    values.update(OS_AUTH_TYPE='v3password', OS_IDENTITY_API_VERSION='3',
                  OS_REGION_NAME=args.region, OS_INTERFACE='public', OS_COMPUTE_API_VERSION='2.1')
    env = non_cloud_environment(os.environ)
    # OSC also recognizes this unprefixed switch; never widen to other projects.
    env.pop('ALL_PROJECTS', None)
    env.update(values)
    return env, secrets


class Runner(ProcessRunner):
    def __init__(self, args, script_dir, env, secrets):
        self.args, self.script_dir, self.env, self.secrets = args, script_dir, env, secrets
        self.run_id = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex
        self.name = 'cloud-bench-' + self.run_id
        self.markers = {'cloud-bench': '1', 'cloud-bench-run': self.run_id}
        self.known = set()
        self.state = None

    def api(self, *args, json_output=True, mutating=False, record_kind=None, timeout=180):
        command = ['openstack', *args]
        if json_output:
            command.extend(['-f', 'json'])
        code, output = self.process(command, env=self.env, mutating=mutating,
                                    record_kind=record_kind, timeout=timeout)
        if code:
            raise RuntimeError(f'openstack {" ".join(args[:2])} failed (exit {code})')
        return json.loads(output) if output.strip() else None

    def remember(self, kind, output):
        if kind != 'server' or not output.strip():
            return
        try:
            server_id = identity(json.loads(output)['id'])
        except (ValueError, KeyError, TypeError):
            return
        self.known.add(server_id)
        try:
            (self.state / 'create-server.json').write_text(json.dumps({
                'id': server_id, 'name': self.name, 'properties': self.markers}) + '\n')
        except OSError as error:
            self.log(f'Cannot save server ID; retained in memory for cleanup: {error}')

    def listed(self):
        rows = self.api('server', 'list', '--long', '--no-name-lookup',
                        '-c', 'ID', '-c', 'Name', '-c', 'Properties')
        if not isinstance(rows, list):
            raise ValueError('Expected a server list')
        for row in rows:
            identity(row['ID'])
            if not isinstance(row.get('Properties'), dict):
                raise ValueError('Server list did not include structured Properties')
        return rows

    def owned(self, row):
        return all(row['Properties'].get(key) == value for key, value in self.markers.items())

    def preflight(self):
        keep = {identity(value) for value in re.split(r'[\s,]+', os.environ.get('CLOUD_BENCH_KEEP_SERVERS', '').strip()) if value}
        if any(row['Properties'].get('cloud-bench') != '1' and identity(row['ID']) not in keep
               for row in self.listed()):
            raise RuntimeError('project contains non-benchmark servers; wrong token/project? '
                               'List approved server UUIDs in CLOUD_BENCH_KEEP_SERVERS.')

    @staticmethod
    def unique(rows, name, description):
        if not isinstance(rows, list):
            raise ValueError(f'Invalid {description} list')
        selected = [row for row in rows if row.get('Name') == name]
        if len(selected) != 1:
            raise RuntimeError(f'Expected exactly one {description} named {name}; found {len(selected)}')
        return selected[0]['ID']

    def resources(self):
        if self.args.image_id:
            image_id = identity(self.args.image_id)
        else:
            image_id = self.unique(self.api('image', 'list', '--public', '--name', IMAGE_NAME,
                                           '--status', 'active', '-c', 'ID', '-c', 'Name'), IMAGE_NAME, 'public Ubuntu 24.04 image')
            identity(image_id)
        image = self.api('image', 'show', image_id)
        if (image.get('name'), image.get('status'), image.get('visibility')) != (IMAGE_NAME, 'active', 'public'):
            raise RuntimeError('Only an active public Ubuntu 24.04 image is allowed')
        network_id = identity(self.unique(self.api('network', 'list', '--external', '--name', NETWORK_NAME,
                                                   '-c', 'ID', '-c', 'Name'), NETWORK_NAME, 'public network'))
        network = self.api('network', 'show', network_id)
        if network.get('name') != NETWORK_NAME or network.get('router:external') is not True or network.get('status') != 'ACTIVE':
            raise RuntimeError('Only the ACTIVE Ext-Net public network is allowed')
        flavor_id = str(self.unique(self.api('flavor', 'list', '-c', 'ID', '-c', 'Name'), self.args.flavor, 'flavor'))
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', flavor_id):
            raise ValueError('Invalid flavor ID')
        flavor = self.api('flavor', 'show', flavor_id)
        if flavor.get('name') != self.args.flavor or int(flavor.get('vcpus', 0)) != 4:
            raise RuntimeError('Selected flavor must match the requested four-vCPU plan')
        if int(flavor.get('disk', 0)) < max(10, int(image.get('min_disk', 0))):
            raise RuntimeError('Flavor local disk is too small for the selected image; no extra volumes are created')
        return image_id, network_id, flavor_id

    def run(self, public_key):
        self.preflight()
        image_id, network_id, flavor_id = self.resources()
        self.args.state_dir.mkdir(parents=True, exist_ok=True)
        self.args.outdir.mkdir(parents=True, exist_ok=True)
        self.state = Path(tempfile.mkdtemp(prefix='ovh-' + self.run_id + '.', dir=self.args.state_dir))
        (self.state / 'invocation.json').write_text(json.dumps({
            'provider': 'ovhcloud', 'plan': self.args.flavor, 'region': self.args.region.lower(),
            'run_id': self.run_id, 'outdir': str(self.args.outdir), 'image_id': image_id,
            'network_id': network_id, 'flavor_id': flavor_id}) + '\n')
        self.log(f'State retained: {self.state}')
        payload = self.user_data('ovhcloud', self.args.flavor, self.args.region.lower(), public_key)
        # OVH's Ubuntu image defaults to ubuntu. Enable key-only root explicitly;
        # no cloud keypair (or persistent account-wide key) is needed.
        payload['write_files'].append({
            'path': '/etc/ssh/sshd_config.d/00-cloud-bench.conf', 'permissions': '0600',
            'owner': 'root:root', 'content': 'PermitRootLogin prohibit-password\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n'})
        payload['runcmd'].insert(0, ['systemctl', 'reload', 'ssh'])
        user_data = self.write_user_data(payload)
        row = self.api('server', 'create', '--image', image_id, '--flavor', flavor_id,
                       '--network', network_id, '--property', 'cloud-bench=1',
                       '--property', 'cloud-bench-run=' + self.run_id, '--user-data', str(user_data),
                       '-c', 'id', '-c', 'status', self.name, mutating=True, record_kind='server')
        server_id = identity(row['id'])
        address = self.wait_active(server_id)
        return self.collect_run(f'root@{address}', ('ovhcloud', self.args.flavor, self.args.region.lower()))

    def wait_active(self, server_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            row = self.api('server', 'show', server_id, timeout=30)
            if (identity(row['id']) != server_id
                    or not isinstance(row.get('properties'), dict)
                    or not all(row['properties'].get(k) == v for k, v in self.markers.items())):
                raise RuntimeError('Server identity or benchmark properties changed')
            if row.get('status') == 'ERROR':
                fault = row.get('fault') if isinstance(row.get('fault'), dict) else {}
                raise RuntimeError('Benchmark server entered ERROR state: '
                                   + str(fault.get('message') or 'no fault message')[:200])
            if row.get('volumes_attached'):
                raise RuntimeError('Unexpected attached volume; this runner only uses local boot storage')
            addresses = row.get('addresses') or {}
            if addresses and set(addresses) != {NETWORK_NAME}:
                raise RuntimeError('Unexpected network; only Ext-Net may be attached')
            if row.get('status') == 'ACTIVE':
                for value in addresses.get(NETWORK_NAME, []):
                    address = ipaddress.ip_address(value)
                    if address.version == 4:
                        return str(address)
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError('Timed out waiting for ACTIVE server with an Ext-Net IPv4')

    def wait_absent(self, server_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            if all(identity(row['ID']) != server_id for row in self.listed()):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError(f'Server {server_id} has not disappeared')

    def cleanup(self):
        if self.state is None:
            return True
        rows = []
        for attempt in range(3):
            try:
                rows = self.listed()
                break
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
                self.log(f'Cannot discover servers (attempt {attempt+1}/3): {error}; trying recorded IDs.')
                if attempt < 2:
                    time.sleep((5, 15)[attempt])
        self.known.update(identity(row['ID']) for row in rows if self.owned(row))
        if not self.args.yes:
            self.log(f'Delete benchmark servers for {self.run_id}? [y/N]')
            try:
                answer = input()
            except EOFError:
                answer = ''
            if answer.lower() != 'y':
                self.verify(wait=False)
                return False
        attempted = set(self.known)
        self.delete_servers(attempted)
        return self.verify(attempted=attempted)

    def delete_servers(self, ids):
        for server_id in sorted(ids):
            for attempt in range(3):
                try:
                    self.api('server', 'delete', server_id, json_output=False, mutating=True)
                    self.wait_absent(server_id)
                    self.known.discard(server_id)
                    break
                except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
                    self.log(f'Server delete {server_id}, attempt {attempt+1}/3: {error}')
                    if attempt < 2:
                        time.sleep((5, 15)[attempt])

    def remaining_servers(self):
        rows = [row for row in self.listed()
                if row['Properties'].get('cloud-bench-run') == self.run_id
                or identity(row['ID']) in self.known]
        self.known.update(identity(row['ID']) for row in rows if self.owned(row))
        (self.state / 'remaining-servers.json').write_text(json.dumps([
            {'id': row['ID'], 'name': row.get('Name'), 'properties': row['Properties']}
            for row in rows]) + '\n')
        return rows

    def verify(self, *, wait=True, attempted=None):
        # Discovery can lag an ambiguous create. Recover late arrivals, but give
        # each UUID only one three-attempt delete budget across cleanup/verify.
        attempted = set(attempted or ())
        remaining = set()
        for attempt in range(3 if wait else 1):
            try:
                rows = self.remaining_servers()
                remaining = {identity(row['ID']) for row in rows}
                discovered = {identity(row['ID']) for row in rows if self.owned(row)} - attempted
                if wait and self.args.yes and discovered:
                    attempted.update(discovered)
                    self.delete_servers(discovered)
                    rows = self.remaining_servers()
                    remaining = {identity(row['ID']) for row in rows}
                if not rows:
                    self.log(f'Cleanup verified: no servers remain marked cloud-bench-run={self.run_id}')
                    (self.state / 'deleted-ids').write_text('cleanup verified\n')
                    return True
                problem = 'Servers left behind: ' + ' '.join(sorted(remaining))
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
                problem = f'Cannot verify server cleanup: {error}'
            if wait and attempt < 2:
                time.sleep((5, 15)[attempt])
        self.log(problem)
        for server_id in sorted(remaining | self.known):
            self.log(f'Check server manually: openstack server delete {server_id}')
        return False


def main():
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--flavor', required=True, choices=FLAVORS, type=str.lower)
    parser.add_argument('--region', default='DE1', choices=('DE1',), type=str.upper)
    parser.add_argument('--image-id')
    parser.add_argument('--outdir', type=Path, default=script_dir / 'runs')
    parser.add_argument('--state-dir', type=Path, default=script_dir / 'runs/state')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--quick', action='store_true')
    args = parser.parse_args()
    env, secrets = auth_environment(args, parser)
    try:
        for value in re.split(r'[\s,]+', os.environ.get('CLOUD_BENCH_KEEP_SERVERS', '').strip()):
            if value:
                identity(value)
    except ValueError:
        parser.error('CLOUD_BENCH_KEEP_SERVERS must contain OpenStack UUIDs only')
    if args.image_id:
        try:
            identity(args.image_id)
        except ValueError:
            parser.error('--image-id must be an OpenStack image UUID')
    key = Path(os.environ.get('CLOUD_BENCH_SSH_KEY', str(Path.home() / '.ssh/cloud-bench'))).expanduser()
    if not key.is_file() or not Path(str(key) + '.pub').is_file():
        parser.error('Benchmark private key and matching .pub required (CLOUD_BENCH_SSH_KEY, default ~/.ssh/cloud-bench)')
    pub_path = Path(str(key) + '.pub')
    validation = subprocess.run(['ssh-keygen', '-l', '-f', str(pub_path)],
                                text=True, capture_output=True, env=non_cloud_environment(os.environ))
    if validation.returncode:
        parser.error('Invalid benchmark .pub file')
    public_key = ' '.join(pub_path.read_text().strip().split()[:2])
    env['CLOUD_BENCH_SSH_KEY'] = str(key.resolve())
    args.outdir, args.state_dir = args.outdir.resolve(), args.state_dir.resolve()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='cloud-bench-ovh-config-') as config_dir:
        config = Path(config_dir) / 'clouds.json'
        config.write_text('{"clouds":{}}\n')
        env.update(OS_CLIENT_CONFIG_FILE=str(config), OS_CLIENT_SECURE_FILE=str(config), OS_CLOUD='envvars')
        runner = Runner(args, script_dir, env, secrets)
        def interrupt(number, _frame):
            raise Interrupted(number)
        for number in SIGNALS:
            signal.signal(number, interrupt)
        code = 1
        try:
            code = runner.run(public_key)
        except Interrupted as error:
            code = error.code
        except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
            runner.log(str(error))
        finally:
            ignore_signals()
            if not runner.cleanup():
                code = code or 1
    return code


if __name__ == '__main__':
    sys.exit(main())
