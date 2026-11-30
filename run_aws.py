#!/usr/bin/env python3
"""Run one four-vCPU EC2 benchmark in eu-central-1 using AWS CLI v2."""
import argparse
import datetime
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import random
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from runner_common import (SIGNALS, WAIT_TIMEOUT, Interrupted, ProcessRunner,
                           ignore_signals, non_cloud_environment)

REGION = 'eu-central-1'
TYPES = ('t3.xlarge', 't3a.xlarge', 't4g.xlarge', 'c7i.xlarge',
         'c7a.xlarge', 'c7g.xlarge', 'c8g.xlarge', 'c8i.xlarge', 'c8a.xlarge', 'm7i.xlarge')
ERRORS = (RuntimeError, ValueError, KeyError, TypeError, OSError, OverflowError)
CAPACITY_ERRORS = {'InsufficientInstanceCapacity', 'VcpuLimitExceeded', 'Unsupported', 'InstanceLimitExceeded'}
VOLUME = {'type': 'gp3', 'size_gb': 20, 'iops': 3000, 'throughput': 125}
CREDIT_METRICS = ('CPUCreditUsage', 'CPUCreditBalance', 'CPUSurplusCreditBalance', 'CPUSurplusCreditsCharged')


def identity(value, prefix='i'):
    if not isinstance(value, str) or not re.fullmatch(prefix + r'-(?:[0-9a-f]{8}|[0-9a-f]{17})', value):
        raise ValueError(f'Expected an EC2 {prefix} resource ID')
    return value


def child_environment(env):
    return {key: value for key, value in non_cloud_environment(env).items()
            if not key.startswith(('AWS_', 'DIGITALOCEAN_', 'DOCTL_'))}


def tags(row):
    values = row.get('Tags', [])
    if not isinstance(values, list) or any(not isinstance(t, dict)
            or not isinstance(t.get('Key'), str) or not isinstance(t.get('Value'), str) for t in values):
        raise ValueError('Invalid EC2 tags')
    result = {t['Key']: t['Value'] for t in values}
    if len(result) != len(values):
        raise ValueError('Duplicate EC2 tag keys')
    return result


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('Expected an ISO timestamp with a timezone')
    try:
        result = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.utcoffset() is None:
            raise ValueError
        return result.astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError('Expected an ISO timestamp with a timezone') from None


def metric_number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def has_termination_credit_period(datapoints, terminated_at):
    for point in datapoints:
        try:
            start = timestamp(point['Timestamp'])
            # A charge can be attributed to the preceding 300-second period
            # (19:53 for verification at 19:58:09 in the saved pilot evidence).
            # Extending its half-open end by one period accepts that period,
            # the containing period and later ones, without accepting older ones.
            if (metric_number(point.get('Sum')) and point['Sum'] > 0
                    and start + datetime.timedelta(seconds=600) > terminated_at):
                return True
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            continue
    return False


def latest_surplus_balance_zero(datapoints, terminated_at):
    before = []
    for point in datapoints:
        try:
            start = timestamp(point['Timestamp'])
            if start < terminated_at:
                before.append((start, point))
        except (KeyError, TypeError, ValueError):
            continue
    if not before:
        return False  # Missing evidence is not evidence of zero surplus.
    last = max(before, key=lambda item: item[0])[1]
    value = last.get('Maximum', last.get('Average'))
    return metric_number(value) and value == 0


class AwsError(RuntimeError):
    def __init__(self, action, code, status):
        self.code = code
        super().__init__(f'aws {action} failed: {code or "unknown error"} (exit {status})')


class AwsClient(ProcessRunner):
    def __init__(self, credentials, config_dir):
        self.env = child_environment(os.environ)
        self.secrets = [value for value in credentials.values() if value]
        self.aws_env = dict(self.env, **credentials, AWS_CONFIG_FILE=str(Path(config_dir) / 'config'),
                            AWS_SHARED_CREDENTIALS_FILE=str(Path(config_dir) / 'credentials'),
                            AWS_EC2_METADATA_DISABLED='true', AWS_PAGER='', AWS_DEFAULT_REGION=REGION,
                            AWS_MAX_ATTEMPTS='1', AWS_RETRY_MODE='standard')
        for name in ('config', 'credentials'):
            (Path(config_dir) / name).write_text('')
        self.last_error = None
        self.last_diagnostic = ''

    def remember(self, kind, output):
        pass

    def log(self, message):
        self.last_diagnostic = message
        match = re.search(r'An error occurred \(([^)]+)\)', message)
        if match:
            self.last_error = match[1]
        super().log(message)

    def api(self, service, action, *args, mutating=False, record_kind=None, timeout=180):
        self.last_error = None
        command = ['aws', service, action, *map(str, args), '--region', REGION,
                   '--output', 'json', '--no-cli-pager']
        code, output = self.process(command, env=self.aws_env, timeout=timeout,
                                    mutating=mutating, record_kind=record_kind)
        if code:
            if action == 'run-instances' and self.last_error in CAPACITY_ERRORS:
                self.log(f'AWS capacity: {self.last_error} type={self.args.type} zone={getattr(self, "zone", self.args.az or "EC2-selected")}')
            raise AwsError(action, self.last_error, code)
        value = json.loads(output) if output.strip() else {}
        if not isinstance(value, dict) or value.get('NextToken'):
            raise ValueError(f'Incomplete or invalid aws {action} JSON object')
        return value

    def fetch_credit_metrics(self, metrics, instance_id, start, end, *, deadline=None):
        for name in CREDIT_METRICS:
            remaining = 30 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                break
            metrics[name] = self.api('cloudwatch', 'get-metric-statistics', '--namespace', 'AWS/EC2',
                '--metric-name', name, '--dimensions', f'Name=InstanceId,Value={instance_id}',
                '--start-time', start, '--end-time', end, '--period', '300',
                '--statistics', 'Average', 'Sum', 'Minimum', 'Maximum', timeout=min(30, remaining))


class Runner(AwsClient):
    def __init__(self, args, script_dir, credentials, config_dir):
        super().__init__(credentials, config_dir)
        self.args, self.script_dir = args, script_dir
        self.run_id = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex
        self.name = 'cloud-bench-' + self.run_id
        self.client_token = self.run_id
        self.markers = {'cloud-bench': '1', 'cloud-bench-run': self.run_id, 'Name': self.name}
        self.known = {'instance': set(), 'security-group': set()}
        self.ambiguous = set()
        self.deleted = set()
        self.state = None
        self.metrics_target = None
        self.termination_verified_at = {}
        self.burstable = args.type.startswith(('t3.', 't3a.', 't4g.'))
        self.plan = args.type + ('-standard' if args.cpu_credits == 'standard' else '')

    @staticmethod
    def rows(value, key):
        rows = value[key]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError(f'Expected AWS {key} array')
        return rows

    @staticmethod
    def one(rows):
        if len(rows) != 1:
            raise ValueError('Expected exactly one AWS resource')
        return rows[0]

    def instances(self, *args):
        result = []
        for reservation in self.rows(self.api('ec2', 'describe-instances', *args), 'Reservations'):
            for row in self.rows(reservation, 'Instances'):
                identity(row['InstanceId'])
                tags(row)
                if row['State']['Name'] not in ('pending', 'running', 'stopping', 'stopped', 'shutting-down', 'terminated'):
                    raise ValueError('Invalid EC2 instance state')
                result.append(row)
        return result

    def owned(self, row):
        return all(tags(row).get(key) == self.markers[key] for key in ('cloud-bench', 'cloud-bench-run'))

    def tag_specs(self, *kinds):
        return json.dumps([{'ResourceType': kind, 'Tags': [
            {'Key': key, 'Value': value} for key, value in self.markers.items()]} for kind in kinds])

    def remember(self, kind, output):
        if kind not in self.known or not output.strip():
            return
        try:
            data = json.loads(output)
            rows = data['Instances'] if kind == 'instance' else [data]
            for row in rows:
                resource_id = identity(row['InstanceId'] if kind == 'instance' else row['GroupId'],
                                       'i' if kind == 'instance' else 'sg')
                self.known[kind].add(resource_id)
                try:
                    (self.state / f'create-{kind}.json').write_text(json.dumps(row) + '\n')
                except OSError as error:
                    self.log(f'Cannot save {kind} ID; retained in memory: {error}')
        except (ValueError, KeyError, TypeError):
            pass  # An ambiguous response still needs tag/client-token recovery.

    def preflight(self):
        keep = {identity(value) for value in re.split(r'[\s,]+', os.environ.get('CLOUD_BENCH_KEEP_SERVERS', '').strip()) if value}
        if any(row['State']['Name'] != 'terminated' and 'cloud-bench' not in tags(row)
               and row['InstanceId'] not in keep for row in self.instances()):
            raise RuntimeError('eu-central-1 contains non-benchmark instances; list approved IDs in CLOUD_BENCH_KEEP_SERVERS')

    def resources(self):
        spec = self.one(self.rows(self.api('ec2', 'describe-instance-types', '--instance-types', self.args.type), 'InstanceTypes'))
        architectures = spec['ProcessorInfo']['SupportedArchitectures']
        if (spec['InstanceType'] != self.args.type or spec['VCpuInfo']['DefaultVCpus'] != 4
                or not isinstance(architectures, list) or len(architectures) != 1
                or architectures[0] not in ('x86_64', 'arm64')):
            raise RuntimeError('Requested instance type must have exactly four default vCPUs and a supported architecture')
        self.architecture = architectures[0]
        offerings = self.rows(self.api('ec2', 'describe-instance-type-offerings', '--location-type', 'region',
            '--filters', f'Name=instance-type,Values={self.args.type}', f'Name=location,Values={REGION}'), 'InstanceTypeOfferings')
        if not any(row.get('InstanceType') == self.args.type and row.get('Location') == REGION for row in offerings):
            raise RuntimeError(f'{self.args.type} is not offered in {REGION}')
        zone_args = ['--filters', f'Name=instance-type,Values={self.args.type}']
        if self.args.az:
            zone_args.append(f'Name=location,Values={self.args.az}')
        zones = {row['Location'] for row in self.rows(self.api('ec2', 'describe-instance-type-offerings',
            '--location-type', 'availability-zone', *zone_args), 'InstanceTypeOfferings')
            if row.get('InstanceType') == self.args.type
            and isinstance(row.get('Location'), str) and re.fullmatch(r'eu-central-1[a-z]', row['Location'])}
        vpcs = [row for row in self.rows(self.api('ec2', 'describe-vpcs', '--filters',
            'Name=is-default,Values=true'), 'Vpcs') if row.get('IsDefault') is True and row.get('State') == 'available']
        if len(vpcs) != 1:
            raise RuntimeError('Exactly one available default VPC with a default subnet is required; create it yourself before running')
        vpc = vpcs[0]
        self.vpc = identity(vpc['VpcId'], 'vpc')
        subnets = [row for row in self.rows(self.api('ec2', 'describe-subnets', '--filters',
            f'Name=vpc-id,Values={self.vpc}', 'Name=default-for-az,Values=true'), 'Subnets')
            if row.get('VpcId') == self.vpc and row.get('DefaultForAz') is True and row.get('State') == 'available'
            and row.get('AvailabilityZone') in zones
            and (not self.args.az or row.get('AvailabilityZone') == self.args.az)]
        if not subnets:
            raise RuntimeError('A default subnet in a zone offering the requested type is required in the default VPC')
        subnet = random.SystemRandom().choice(subnets)
        self.subnet = identity(subnet['SubnetId'], 'subnet')
        self.zone, self.zone_id = subnet['AvailabilityZone'], subnet['AvailabilityZoneId']
        if not re.fullmatch(r'euc1-az[0-9]+', self.zone_id):
            raise ValueError('Invalid subnet AvailabilityZoneId')
        arch = 'amd64' if self.architecture == 'x86_64' else 'arm64'
        # SSM follows Canonical's stable/current release, without guessing AMI names.
        parameter = f'/aws/service/canonical/ubuntu/server/24.04/stable/current/{arch}/hvm/ebs-gp3/ami-id'
        self.image_id = identity(self.api('ssm', 'get-parameter', '--name', parameter)['Parameter']['Value'], 'ami')
        image = self.one(self.rows(self.api('ec2', 'describe-images', '--image-ids', self.image_id,
                                          '--owners', '099720109477'), 'Images'))
        mappings = image['BlockDeviceMappings']
        if not isinstance(mappings, list) or not all(isinstance(mapping, dict) for mapping in mappings):
            raise RuntimeError('Invalid AMI block device mappings')
        ebs = [mapping for mapping in mappings if 'Ebs' in mapping]
        ephemeral_only = all(isinstance(mapping.get('VirtualName'), str)
            and mapping['VirtualName'].startswith('ephemeral') for mapping in mappings if 'Ebs' not in mapping)
        if (image['ImageId'] != self.image_id or image['OwnerId'] != '099720109477'
                or image['Architecture'] != self.architecture or image['State'] != 'available'
                or image.get('Public') is not True or image['RootDeviceType'] != 'ebs'
                or image.get('VirtualizationType') != 'hvm' or len(ebs) != 1 or not ephemeral_only
                or ebs[0]['DeviceName'] != image['RootDeviceName'] or not isinstance(ebs[0]['Ebs'], dict)
                or type(ebs[0]['Ebs']['VolumeSize']) is not int or not 0 < ebs[0]['Ebs']['VolumeSize'] <= 20):
            raise RuntimeError('Expected an official public Canonical Ubuntu image with one EBS root device of at most 20 GB')
        self.root_device = image['RootDeviceName']

    def run(self, public_key):
        self.preflight()
        self.resources()
        self.args.state_dir.mkdir(parents=True, exist_ok=True)
        self.args.outdir.mkdir(parents=True, exist_ok=True)
        self.state = Path(tempfile.mkdtemp(prefix='aws-' + self.run_id + '.', dir=self.args.state_dir))
        (self.state / 'invocation.json').write_text(json.dumps({
            'provider': 'aws', 'plan': self.plan, 'instance_type': self.args.type, 'region': REGION,
            'run_id': self.run_id, 'client_token': self.client_token, 'image_id': self.image_id,
            'architecture': self.architecture, 'cpu_credits': self.args.cpu_credits,
            'availability_zone': self.zone, 'availability_zone_id': self.zone_id, 'subnet_id': self.subnet,
            'boot_volume': VOLUME, 'outdir': str(self.args.outdir)}) + '\n')
        self.log(f'State retained: {self.state}')
        user_data = self.write_user_data(self.user_data('aws', self.plan, REGION, public_key))
        self.ambiguous.add('security-group')
        group = self.api('ec2', 'create-security-group', '--group-name', self.name,
            '--description', 'Ephemeral cloud-bench SSH', '--vpc-id', self.vpc,
            '--tag-specifications', self.tag_specs('security-group'), mutating=True, record_kind='security-group')
        group_id = identity(group['GroupId'], 'sg')
        self.ambiguous.discard('security-group')
        self.api('ec2', 'authorize-security-group-ingress', '--group-id', group_id,
                 '--ip-permissions', json.dumps([{'IpProtocol': 'tcp', 'FromPort': 22, 'ToPort': 22,
                    'IpRanges': [{'CidrIp': self.args.ssh_cidr}]}]), mutating=True)
        placement = {'Tenancy': 'default', 'AvailabilityZone': self.zone}
        launch = ['--image-id', self.image_id, '--instance-type', self.args.type, '--count', '1',
            '--client-token', self.client_token, '--tag-specifications', self.tag_specs('instance', 'volume', 'network-interface'),
            '--security-group-ids', group_id, '--associate-public-ip-address',
            '--placement', json.dumps(placement), '--instance-initiated-shutdown-behavior', 'terminate',
            '--capacity-reservation-specification', 'CapacityReservationPreference=none',
            '--metadata-options', 'HttpTokens=required,HttpEndpoint=enabled', '--monitoring', 'Enabled=false',
            '--user-data', 'file://' + str(user_data), '--block-device-mappings', json.dumps([{
                'DeviceName': self.root_device, 'Ebs': {'VolumeType': 'gp3', 'VolumeSize': 20,
                'Iops': 3000, 'Throughput': 125, 'DeleteOnTermination': True}}]),
            '--subnet-id', self.subnet]
        if self.burstable:
            launch.extend(['--credit-specification', 'CpuCredits=' + self.args.cpu_credits])
        self.ambiguous.add('instance')
        row = self.one(self.rows(self.api('ec2', 'run-instances', *launch,
                            mutating=True, record_kind='instance'), 'Instances'))
        instance_id = identity(row['InstanceId'])
        self.ambiguous.discard('instance')
        row = self.wait_running(instance_id)
        target = f'root@{ipaddress.IPv4Address(row["PublicIpAddress"])}'
        self.wait_ssh(target)
        code = self.collect_run(target, ('aws', self.plan, REGION))
        path_file = self.state / 'collected.path'
        if path_file.exists():
            collected = Path(path_file.read_text().strip())
            meta_path = collected / 'meta.json'
            meta = json.loads(meta_path.read_text())
            meta.update(image_id=self.image_id, instance_id=instance_id, instance_type=self.args.type,
                architecture=self.architecture, cpu_credits=self.args.cpu_credits, boot_volume=VOLUME,
                availability_zone=self.zone, availability_zone_id=self.zone_id, host_metrics='unavailable')
            pending = collected / '.meta-aws.tmp'
            pending.write_text(json.dumps(meta, indent=2) + '\n')
            pending.replace(meta_path)
            if not code and self.burstable:
                self.metrics_target = (collected, row)
        return code

    def wait_running(self, instance_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            row = self.one(self.instances('--instance-ids', instance_id))
            if (row['InstanceId'] != instance_id or not self.owned(row) or row.get('ImageId') != self.image_id
                    or row.get('InstanceType') != self.args.type
                    or row['Placement']['AvailabilityZone'] != self.zone):
                raise RuntimeError('Instance identity, tags or requested configuration changed')
            if row['State']['Name'] == 'running' and row.get('PublicIpAddress'):
                return row
            if row['State']['Name'] not in ('pending', 'running') or time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError('Timed out waiting for a running EC2 instance with public IPv4')

    def wait_ssh(self, target):
        # sshd can answer before cloud-init's users/SSH modules install root's
        # key. Establish authenticated SSH before collect.sh's stricter budget.
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            self.last_diagnostic = ''
            code, _ = self.process(['ssh', '-i', self.env['CLOUD_BENCH_SSH_KEY'], '-o', 'IdentitiesOnly=yes',
                '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=accept-new',
                '-o', 'UserKnownHostsFile=' + str(self.state / 'known_hosts'), target, 'true'], timeout=30)
            if code == 0:
                return
            if re.search(r'REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed|host key mismatch',
                         self.last_diagnostic, re.IGNORECASE):
                raise RuntimeError('SSH host key mismatch; stopping before collection')
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError('Timed out waiting for cloud-init to enable root public-key SSH')

    def cloud_metrics(self, collected, row):
        end = datetime.datetime.now(datetime.timezone.utc).isoformat()
        metrics = {}
        terminated_at = self.termination_verified_at.get(row['InstanceId'])
        try:
            if terminated_at is None:
                raise RuntimeError('Termination verification time is unavailable')
            # Charges are emitted at termination. Cleanup is already verified,
            # so this optional ingestion wait can be cancelled immediately.
            deadline = time.monotonic() + 600
            complete = False
            self.log('Waiting up to 10 minutes for CloudWatch credit metrics (30-second polling)')
            for attempt in range(21):
                if attempt:
                    time.sleep(min(30, max(0, deadline - time.monotonic())))
                if time.monotonic() >= deadline:
                    break
                end = datetime.datetime.now(datetime.timezone.utc).isoformat()
                self.fetch_credit_metrics(metrics, row['InstanceId'], row['LaunchTime'], end, deadline=deadline)
                if has_termination_credit_period(
                        metrics.get('CPUSurplusCreditsCharged', {}).get('Datapoints', []), terminated_at):
                    complete = True
                    break
                if latest_surplus_balance_zero(
                        metrics.get('CPUSurplusCreditBalance', {}).get('Datapoints', []), terminated_at):
                    self.log('Latest pre-termination surplus credit balance is zero; no charge to wait for')
                    complete = True
                    break
            if not complete:
                self.log('CloudWatch termination-period surplus-charge datapoint has not arrived; saved available metrics')
        except Interrupted:
            ignore_signals()
            raise
        except ERRORS as error:
            self.log(f'Optional CloudWatch credit metrics unavailable: {error}')
        finally:
            try:
                (collected / 'cloud-metrics.json').write_text(json.dumps({
                    'instance_id': row['InstanceId'], 'start_time': row['LaunchTime'], 'end_time': end,
                    'termination_verified_at': terminated_at.isoformat() if terminated_at else None,
                    'period': 300, 'metrics': metrics}, indent=2) + '\n')
            except ERRORS as error:
                self.log(f'Cannot save optional CloudWatch credit metrics: {error}')

    def discover(self, kind):
        filters = ['--filters', f'Name=tag:cloud-bench-run,Values={self.run_id}']
        if kind == 'instance':
            rows = self.instances(*filters)
            # The idempotency token recovers a timed-out launch independently of tag visibility.
            if kind in self.ambiguous:
                rows += [row for row in self.instances('--filters', f'Name=client-token,Values={self.client_token}')
                         if row.get('ClientToken') == self.client_token]
            return [row for row in rows if self.owned(row) or row.get('ClientToken') == self.client_token]
        rows = self.rows(self.api('ec2', 'describe-security-groups', *filters), 'SecurityGroups')
        for row in rows:
            identity(row['GroupId'], 'sg')
            tags(row)
        return [row for row in rows if self.owned(row)]

    def inventory(self, kind):
        filters = ['--filters', f'Name=tag:cloud-bench-run,Values={self.run_id}']
        if kind == 'instance':
            rows = [row for row in self.instances(*filters) if tags(row).get('cloud-bench-run') == self.run_id]
            if kind in self.ambiguous:
                rows += [row for row in self.instances('--filters', f'Name=client-token,Values={self.client_token}')
                         if row.get('ClientToken') == self.client_token]
            # Known IDs remain ours even if someone has removed their tags.
            for resource_id in self.known[kind]:
                try:
                    rows += self.instances('--instance-ids', resource_id)
                except AwsError as error:
                    if error.code != 'InvalidInstanceID.NotFound':
                        raise
            rows = [row for row in rows if row['State']['Name'] != 'terminated']
            key = 'InstanceId'
        elif kind == 'security-group':
            rows = self.rows(self.api('ec2', 'describe-security-groups', *filters), 'SecurityGroups')
            rows = [row for row in rows if tags(row).get('cloud-bench-run') == self.run_id]
            for resource_id in self.known[kind]:
                try:
                    rows += self.rows(self.api('ec2', 'describe-security-groups', '--group-ids', resource_id), 'SecurityGroups')
                except AwsError as error:
                    if error.code != 'InvalidGroup.NotFound':
                        raise
            key = 'GroupId'
        else:
            rows = self.rows(self.api('ec2', 'describe-volumes', *filters), 'Volumes')
            rows = [row for row in rows if tags(row).get('cloud-bench-run') == self.run_id and row.get('State') != 'deleted']
            key = 'VolumeId'
        prefix = {'instance': 'i', 'security-group': 'sg', 'volume': 'vol'}[kind]
        unique = {identity(row[key], prefix): row for row in rows}
        filename = 'remaining-servers.json' if kind == 'instance' else f'remaining-{kind}s.json'
        (self.state / filename).write_text(json.dumps(list(unique.values())) + '\n')
        return list(unique.values())

    def wait_terminated(self, instance_id):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            try:
                rows = self.instances('--instance-ids', instance_id)
            except AwsError as error:
                if error.code != 'InvalidInstanceID.NotFound':
                    raise
                rows = []
            if not rows or all(row['State']['Name'] == 'terminated' for row in rows):
                self.termination_verified_at.setdefault(instance_id, datetime.datetime.now(datetime.timezone.utc))
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        raise RuntimeError(f'Instance {instance_id} has not terminated')

    def delete_resources(self, kind, ids):
        for resource_id in sorted(ids):
            for attempt in range(3):
                try:
                    if kind == 'instance':
                        self.api('ec2', 'terminate-instances', '--instance-ids', resource_id, mutating=True)
                        self.wait_terminated(resource_id)
                    else:
                        try:
                            self.api('ec2', 'delete-security-group', '--group-id', resource_id, mutating=True)
                        except AwsError as error:
                            if error.code != 'InvalidGroup.NotFound':
                                raise
                    self.deleted.add(resource_id)
                    break
                except ERRORS as error:
                    self.log(f'{kind} delete {resource_id}, attempt {attempt+1}/3: {error}')
                    if attempt < 2:
                        time.sleep((5, 15)[attempt])

    def clean_volumes(self, attempted):
        deadline = time.monotonic() + WAIT_TIMEOUT
        for _ in range(120):
            rows = self.inventory('volume')
            for row in rows:
                volume_id = row['VolumeId']
                if row.get('State') == 'available' and self.owned(row) and volume_id not in attempted:
                    attempted.add(volume_id)
                    for attempt in range(3):
                        try:
                            self.api('ec2', 'delete-volume', '--volume-id', volume_id, mutating=True)
                            self.deleted.add(volume_id)
                            break
                        except AwsError as error:
                            if error.code == 'InvalidVolume.NotFound':
                                break
                            self.log(f'volume delete {volume_id}, attempt {attempt+1}/3: {error}')
                            if attempt < 2:
                                time.sleep((5, 15)[attempt])
            if not rows:
                return []
            if any(row.get('State') not in ('available', 'deleting') or not self.owned(row) for row in rows):
                return rows
            if time.monotonic() >= deadline:
                break
            time.sleep(5)
        return self.inventory('volume')

    def cleanup(self):
        if self.state is None:
            return True
        # Cleanup is unconditional, including without --yes. Prompt before launch
        # rather than allowing a failure or a signal to leave billable resources.
        attempted = {kind: set() for kind in self.known}
        attempted_volumes = set()
        problem = 'Cleanup could not be verified'
        for attempt in range(3):
            try:
                for kind, key in (('instance', 'InstanceId'), ('security-group', 'GroupId')):
                    try:
                        self.known[kind].update(row[key] for row in self.discover(kind))
                    except ERRORS as error:
                        self.log(f'Cannot discover {kind}: {error}; trying recorded IDs')
                pending = self.known['instance'] - attempted['instance']
                attempted['instance'].update(pending)
                self.delete_resources('instance', pending)
                instances = self.inventory('instance')
                # Recover an instance which appeared between discovery and verification.
                late = {row['InstanceId'] for row in instances if self.owned(row)
                        or row.get('ClientToken') == self.client_token} - attempted['instance']
                self.known['instance'].update(late)
                attempted['instance'].update(late)
                if late:
                    self.delete_resources('instance', late)
                    instances = self.inventory('instance')
                # An ambiguous launch can be invisible while its ENI already
                # holds the group. Drain the discovery grace period before
                # spending the group's three deletion attempts.
                if not instances and ('instance' not in self.ambiguous or attempt == 2):
                    late_groups = {row['GroupId'] for row in self.inventory('security-group') if self.owned(row)}
                    self.known['security-group'].update(late_groups)
                    pending = self.known['security-group'] - attempted['security-group']
                    attempted['security-group'].update(pending)
                    self.delete_resources('security-group', pending)
                groups = self.inventory('security-group')
                volumes = self.clean_volumes(attempted_volumes) if not instances else self.inventory('volume')
                leftovers = [row['InstanceId'] for row in instances] + [row['GroupId'] for row in groups] + [row['VolumeId'] for row in volumes]
                problem = 'AWS resources left behind: ' + ' '.join(sorted(leftovers))
                if not leftovers and (not self.ambiguous or attempt == 2):
                    if self.metrics_target:
                        # Also cover termination verified by inventory after an
                        # ambiguous terminate response exhausted its retries.
                        self.termination_verified_at.setdefault(self.metrics_target[1]['InstanceId'],
                                                               datetime.datetime.now(datetime.timezone.utc))
                    (self.state / 'deleted-ids').write_text('\n'.join(sorted(self.deleted)) + '\n')
                    self.log(f'Cleanup verified: no live instances, volumes or security groups remain for {self.run_id}')
                    return True
            except ERRORS as error:
                problem = f'Cannot verify AWS cleanup: {error}'
            if attempt < 2:
                time.sleep((5, 15)[attempt])
        self.log(problem)
        self.log('Recorded resource IDs: ' + ' '.join(sorted(set().union(*self.known.values()))))
        return False


def charged_total(document):
    metrics = document.get('metrics', {})
    if not isinstance(metrics, dict):
        raise ValueError('Invalid metrics object')
    charged = metrics.get('CPUSurplusCreditsCharged', {})
    if not isinstance(charged, dict) or not isinstance(charged.get('Datapoints', []), list):
        raise ValueError('Invalid charged-credit datapoints')
    total = 0
    for point in charged.get('Datapoints', []):
        if not isinstance(point, dict) or not metric_number(point.get('Sum', 0)):
            raise ValueError('Invalid charged-credit Sum')
        total += point.get('Sum', 0)
    return total


def refetch_metrics(client, root):
    if not root.is_dir():
        client.log('Metrics directory does not exist')
        return 1
    if (root / 'cloud-metrics.json').exists() or (root / 'meta.json').exists():
        directories = {root}
    else:
        directories = {path.parent for name in ('cloud-metrics.json', 'meta.json') for path in root.rglob(name)}
        # Include an empty/missing-file run alongside valid runs, while avoiding
        # reporting provider/plan containers as runs when recursing from above.
        for child in root.iterdir():
            if child.is_dir() and not child.name.startswith('.') and not any(path.is_relative_to(child) for path in directories):
                directories.add(child)
        if not directories:
            directories.add(root)
    status = 0
    for directory in sorted(directories):
        pending = backup_pending = None
        try:
            if directory.is_symlink():
                raise ValueError('Refusing a symlinked run directory')
            path = directory / 'cloud-metrics.json'
            if path.is_symlink():
                raise ValueError('Refusing a symlinked metrics file')
            previous = path.read_bytes()
            original = json.loads(previous)
            if not isinstance(original, dict):
                raise ValueError('Expected a metrics JSON object')
            instance_id = identity(original['instance_id'])
            start = timestamp(original['start_time'])
            terminated_at = timestamp(original['termination_verified_at'])
            if terminated_at < start:
                raise ValueError('Termination precedes instance start')
            before = charged_total(original)
            end = (terminated_at + datetime.timedelta(hours=1)).isoformat()
            metrics = {}
            client.fetch_credit_metrics(metrics, instance_id, original['start_time'], end)
            updated = dict(original, end_time=end, period=300, metrics=metrics,
                           refetched_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
            after = charged_total(updated)
            with tempfile.NamedTemporaryFile(mode='w', prefix='.cloud-metrics-refetch-', dir=directory, delete=False) as output:
                pending = Path(output.name)
                output.write(json.dumps(updated, indent=2) + '\n')
            backup = directory / 'cloud-metrics.before-refetch.json'
            with tempfile.NamedTemporaryFile(mode='wb', prefix='.cloud-metrics-before-refetch-', dir=directory, delete=False) as output:
                backup_pending = Path(output.name)
                output.write(previous)
            try:
                os.link(backup_pending, backup)
            except FileExistsError:
                if backup.is_symlink() or not backup.is_file():
                    raise ValueError('Backup path is not a regular file')
                # The first pre-refetch snapshot is immutable.
            pending.replace(path)
            message = f'{directory.name}: surplus credits charged={after:.12g}; changed={"yes" if before != after else "no"}'
            for secret in client.secrets:
                message = message.replace(secret, '[redacted]')
            print(message, flush=True)
        except ERRORS as error:
            status = 1
            client.log(f'{directory}: cannot refetch metrics; skipped: {error}')
        finally:
            for temporary in (pending, backup_pending):
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    return status


def credentials_from_environment(parser):
    credentials = {key: os.environ.get(key, '') for key in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN')}
    if not credentials['AWS_ACCESS_KEY_ID'] or not credentials['AWS_SECRET_ACCESS_KEY']:
        parser.error('Export AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY; only environment credentials are supported')
    return {key: value for key, value in credentials.items() if value}


def main():
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--type', choices=TYPES)
    mode.add_argument('--refetch-metrics', type=Path, metavar='DIR', help='Refetch saved credit metrics using only CloudWatch reads')
    parser.add_argument('--outdir', type=Path, default=script_dir / 'results')
    parser.add_argument('--state-dir', type=Path, default=script_dir / 'runs/state')
    parser.add_argument('--cpu-credits', choices=('unlimited', 'standard'))
    parser.add_argument('--ssh-cidr', default='0.0.0.0/0')
    parser.add_argument('--az')
    parser.add_argument('--quick', action='store_true')
    parser.add_argument('--yes', action='store_true')
    args = parser.parse_args()
    def interrupt(number, _frame):
        raise Interrupted(number)
    if args.refetch_metrics is not None:
        credentials = credentials_from_environment(parser)
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix='cloud-bench-aws-config-') as config:
            client = AwsClient(credentials, config)
            for number in SIGNALS:
                signal.signal(number, interrupt)
            try:
                return refetch_metrics(client, args.refetch_metrics.expanduser().resolve())
            except Interrupted as error:
                return error.code
            except ERRORS as error:
                client.log(f'Cannot scan metrics directory: {error}')
                return 1
    burstable = args.type.startswith(('t3.', 't3a.', 't4g.'))
    if args.cpu_credits is not None and not burstable:
        parser.error('--cpu-credits is only valid for t3, t3a and t4g types')
    if burstable and args.cpu_credits is None:
        args.cpu_credits = 'unlimited'
    if args.az and not re.fullmatch(r'eu-central-1[a-z]', args.az):
        parser.error('--az must be an eu-central-1 zone name')
    try:
        args.ssh_cidr = str(ipaddress.IPv4Network(args.ssh_cidr, strict=True))
    except ValueError:
        parser.error('--ssh-cidr must be an IPv4 network CIDR')
    try:
        for value in re.split(r'[\s,]+', os.environ.get('CLOUD_BENCH_KEEP_SERVERS', '').strip()):
            if value:
                identity(value)
    except ValueError:
        parser.error('CLOUD_BENCH_KEEP_SERVERS must contain EC2 instance IDs (i- plus 8 or 17 lower-case hex digits)')
    credentials = credentials_from_environment(parser)
    key = Path(os.environ.get('CLOUD_BENCH_SSH_KEY', str(Path.home() / '.ssh/cloud-bench'))).expanduser()
    if not key.is_file() or not Path(str(key) + '.pub').is_file():
        parser.error('Benchmark private key and matching .pub required (CLOUD_BENCH_SSH_KEY, default ~/.ssh/cloud-bench)')
    validation = subprocess.run(['ssh-keygen', '-l', '-f', str(key) + '.pub'],
                               text=True, capture_output=True, env=child_environment(os.environ))
    if validation.returncode:
        parser.error('Invalid benchmark .pub file')
    public_key = ' '.join(Path(str(key) + '.pub').read_text().strip().split()[:2])
    args.outdir, args.state_dir = args.outdir.resolve(), args.state_dir.resolve()
    if not args.yes:
        print(f'Launch {args.type} in {REGION} and always terminate this run on exit? [y/N]', file=sys.stderr)
        try:
            answer = input()
        except EOFError:
            answer = ''
        if answer.lower() != 'y':
            return 1
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='cloud-bench-aws-config-') as config:
        runner = Runner(args, script_dir, credentials, config)
        runner.env['CLOUD_BENCH_SSH_KEY'] = str(key.resolve())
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
            cleaned = runner.cleanup()
            if not cleaned:
                code = code or 1
            if cleaned and code == 0 and runner.metrics_target:
                try:
                    for number in SIGNALS:
                        signal.signal(number, interrupt)
                    runner.cloud_metrics(*runner.metrics_target)
                except Interrupted as error:
                    code = error.code
                finally:
                    ignore_signals()
    return code


if __name__ == '__main__':
    sys.exit(main())
