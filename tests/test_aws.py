"""Safety integration tests for the AWS runner using a stateful fake AWS CLI."""
import datetime
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

from run_aws import has_termination_credit_period, latest_surplus_balance_zero

ROOT = Path(__file__).resolve().parents[1]
TYPES = ('t3.xlarge', 't3a.xlarge', 't4g.xlarge', 'c7i.xlarge',
         'c7a.xlarge', 'c7g.xlarge', 'c8g.xlarge', 'c8i.xlarge', 'c8a.xlarge', 'm7i.xlarge')
ACCESS = 'aws-access-test-secret'
SECRET = 'aws-secret-test-secret'
SESSION = 'aws-session-test-secret'


class AwsRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / 'bin'; self.bin.mkdir()
        self.state = self.base / 'cloud.json'
        self.log = self.base / 'calls.jsonl'
        self._fake_aws()
        for name in ('run-aws.sh', 'run_aws.py', 'runner_common.py', 'make-user-data.sh', 'bench.sh'):
            if (ROOT/name).is_file(): shutil.copy2(ROOT/name, self.base/name)
        # Like the production launcher, but with deterministic waits and a short
        # timeout for the fake's intentionally ambiguous create response.
        (self.base/'run-aws.sh').write_text('''#!/usr/bin/env python3
import datetime,importlib.util,os,sys,time,types
from pathlib import Path
p=Path(__file__).with_name('run_aws.py'); spec=importlib.util.spec_from_file_location('run_aws',p)
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
elapsed=0
def sleep(n):
 global elapsed
 with open(os.environ['BENCH_FAKE_SLEEP_LOG'],'a') as f: f.write(str(int(n))+'\\n')
 if n==30 and os.environ.get('BENCH_FAKE_METRIC_SLEEP_MARKER'):
  Path(os.environ['BENCH_FAKE_METRIC_SLEEP_MARKER']).touch()
  while not Path(os.environ['BENCH_FAKE_METRIC_SLEEP_GATE']).exists(): time.sleep(.01)
 elapsed+=n
m.time=types.SimpleNamespace(sleep=sleep,monotonic=lambda:elapsed)
class ClockDatetime(datetime.datetime):
 @classmethod
 def now(cls,tz=None):
  value=datetime.datetime(2026,11,15,18,28,tzinfo=datetime.timezone.utc)+datetime.timedelta(seconds=elapsed)
  return value.astimezone(tz) if tz else value.replace(tzinfo=None)
m.datetime=types.SimpleNamespace(datetime=ClockDatetime,timezone=datetime.timezone,timedelta=datetime.timedelta)
if os.environ.get('BENCH_FAKE_TIMEOUT_CREATE'):
 real=m.ProcessRunner.process
 def short_create_timeout(self,command,**kwargs):
  if command and command[0]=='aws' and command[1:3]==['ec2','run-instances']: kwargs['timeout']=.5
  return real(self,command,**kwargs)
 m.ProcessRunner.process=short_create_timeout
sys.exit(m.main())
'''); (self.base/'run-aws.sh').chmod(0o755)
        (self.base/'collect.sh').write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
if any(k.startswith('AWS_') for k in os.environ): sys.exit(91)
plan=os.environ.get('BENCH_FAKE_PLAN',os.environ.get('BENCH_FAKE_TYPE','c7i.xlarge')); out=Path(sys.argv[-1]); run=out/'aws'/plan/'fixture-run'
(run/'raw').mkdir(parents=True,exist_ok=True)
(run/'meta.json').write_text(json.dumps({'provider':'aws','plan':plan,'region':'eu-central-1','run_id':'fixture-run'}))
(run/'summary.json').write_text('[]'); print(run)
if os.environ.get('BENCH_FAKE_COLLECT_FAIL'): sys.exit(9)
'''); (self.base/'collect.sh').chmod(0o755)
        # HOME is disposable and contains poisoned AWS config to prove the CLI
        # uses per-run empty files. Never read the caller's real AWS config.
        (self.base/'.aws').mkdir()
        (self.base/'.aws/config').write_text('poisoned-home-config')
        (self.base/'.aws/credentials').write_text('poisoned-home-credentials')
        self.key = self.base/'id_ed25519'
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(self.key)],check=True)
        real_ssh_keygen=shutil.which('ssh-keygen')
        (self.bin/'ssh-keygen').write_text('''#!/usr/bin/env python3
import os,subprocess,sys
bad=[k for k in os.environ if k.startswith('AWS_')]
with open(os.environ['BENCH_FAKE_CHILD_LOG'],'a') as f: f.write('ssh-keygen:'+','.join(bad)+'\\n')
if bad: sys.exit(91)
sys.exit(subprocess.call([%r,*sys.argv[1:]]))
''' % real_ssh_keygen); (self.bin/'ssh-keygen').chmod(0o755)
        shutil.copy2(self.base/'make-user-data.sh', self.base/'make-user-data-real.sh')
        if (self.base/'make-user-data-real.sh').exists():
            (self.base/'make-user-data.sh').write_text('''#!/usr/bin/env python3
import os,subprocess,sys
bad=[k for k in os.environ if k.startswith('AWS_')]
with open(os.environ['BENCH_FAKE_CHILD_LOG'],'a') as f: f.write('generator:'+','.join(bad)+'\\n')
if bad: sys.exit(91)
sys.exit(subprocess.call(['/bin/bash',str(__file__).replace('make-user-data.sh','make-user-data-real.sh'),*sys.argv[1:]]))
'''); (self.base/'make-user-data.sh').chmod(0o755)
        (self.bin/'ssh').write_text('''#!/usr/bin/env python3
import fcntl,json,os,sys
from pathlib import Path
state=Path(os.environ['BENCH_FAKE_STATE']); lock=open(str(state)+'.lock','w'); fcntl.flock(lock,fcntl.LOCK_EX); s=json.loads(state.read_text())
with open(os.environ['BENCH_FAKE_LOG'],'a') as f: f.write(json.dumps(['ssh',*sys.argv[1:]])+'\\n')
if any(k.startswith('AWS_') for k in os.environ): sys.exit(91)
if os.environ.get('BENCH_FAKE_SSH_HOSTKEY'):
 sys.stderr.write('Host key verification failed.\\n'); sys.exit(255)
if s.get('ssh_denials',0):
 s['ssh_denials']-=1; state.write_text(json.dumps(s)); sys.stderr.write('Permission denied (publickey).\\n'); sys.exit(255)
sys.exit(0)
'''); (self.bin/'ssh').chmod(0o755)
        self.state.write_text(json.dumps({'instances': [], 'groups': [], 'volumes': [], 'next_sg':1,'next_i':1,'next_vol':1,
            'fail_terminate': {}, 'fail_sg_delete': {}, 'late_visibility': 0,
            'remaining': 0, 'metric_fail': False}))

    def _fake_aws(self):
        (self.bin/'aws').write_text(r'''#!/usr/bin/env python3
import datetime,fcntl,json,os,sys,time
from pathlib import Path
a=sys.argv[1:]
state=Path(os.environ['BENCH_FAKE_STATE']); lock=open(str(state)+'.lock','w'); fcntl.flock(lock,fcntl.LOCK_EX)
s=json.loads(state.read_text())
with open(os.environ['BENCH_FAKE_LOG'],'a') as f: f.write(json.dumps(a)+'\n')
if not all(os.environ.get(k) for k in ('AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY')): sys.exit(89)
if os.environ.get('AWS_MAX_ATTEMPTS')!='1': sys.exit(84)
if any(k.startswith('AWS_') and k not in ('AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','AWS_SESSION_TOKEN','AWS_CONFIG_FILE','AWS_SHARED_CREDENTIALS_FILE','AWS_EC2_METADATA_DISABLED','AWS_PAGER','AWS_DEFAULT_REGION','AWS_MAX_ATTEMPTS','AWS_RETRY_MODE') for k in os.environ): sys.exit(83)
if any(x in a for x in (os.environ['AWS_ACCESS_KEY_ID'],os.environ['AWS_SECRET_ACCESS_KEY'],os.environ.get('AWS_SESSION_TOKEN',''))): sys.exit(88)
if os.environ.get('AWS_DEFAULT_REGION')!='eu-central-1' or os.environ.get('AWS_EC2_METADATA_DISABLED')!='true' or os.environ.get('AWS_PAGER')!='': sys.exit(87)
for k in ('AWS_CONFIG_FILE','AWS_SHARED_CREDENTIALS_FILE'):
 p=Path(os.environ[k]);
 if not p.is_file() or p.read_text()!='': sys.exit(86)
if a[-1:]!=['--no-cli-pager'] or '--output' not in a or a[a.index('--output')+1]!='json': sys.exit(85)
# Remove common global options for service/action matching.
b=[]; i=0
while i<len(a):
 if a[i] in ('--region','--output'): i+=2
 elif a[i]=='--no-cli-pager': i+=1
 else: b.append(a[i]); i+=1
def save(): state.write_text(json.dumps(s))
def out(x): print(json.dumps(x))
def inst(i): return next((x for x in s['instances'] if x['InstanceId']==i),None)
def tags(args):
 try: return json.loads(args[args.index('--tag-specifications')+1])
 except Exception: return []
if b[:2]==['ec2','describe-instances']:
 if os.environ.get('BENCH_FAKE_SECRET_ERROR'):
  sys.stderr.write('An error occurred (AccessDenied): '+os.environ['AWS_SECRET_ACCESS_KEY']+'\\n'); sys.exit(32)
 if s.get('fail_lists',0):
  s['fail_lists']-=1; state.write_text(json.dumps(s)); sys.stderr.write('An error occurred (RequestLimitExceeded): fixture retry\n'); sys.exit(32)
 if os.environ.get('BENCH_FAKE_BAD_INVENTORY'): out({'Reservations':None}); sys.exit(0)
 rows=s['instances']
 if '--instance-ids' in b:
  wanted=set(b[b.index('--instance-ids')+1:]); rows=[x for x in rows if x['InstanceId'] in wanted]
 filters=[]
 if '--filters' in b:
  ix=b.index('--filters')+1
  while ix<len(b) and not b[ix].startswith('--'):
   values=dict(part.split('=',1) for part in b[ix].split(',') if '=' in part); filters.append(values); ix+=1
 for f in filters:
  name=f.get('Name'); value=f.get('Values','')
  if name=='tag:cloud-bench-run':
   if s.get('late_visibility',0): s['late_visibility']-=1; save(); rows=[]
   else: rows=[x for x in rows if any(t.get('Key')=='cloud-bench-run' and t.get('Value')==value for t in x.get('Tags',[]))]
  elif name=='client-token': rows=[x for x in rows if x.get('ClientToken')==value]
 if s.get('remaining'):
  for x in rows:
   if x['State']['Name']=='shutting-down':
    s['remaining']-=1
    if not s['remaining']: x['State']['Name']='terminated'
  save()
 out({'Reservations':[{'Instances':rows}] if rows else []}); sys.exit(0)
if b[:2]==['ec2','describe-instance-types']:
 name=b[b.index('--instance-types')+1] if '--instance-types' in b else TYPES[3]
 arch='arm64' if name in ('t4g.xlarge','c7g.xlarge','c8g.xlarge') else 'x86_64'
 out({'InstanceTypes':[{'InstanceType':name,'VCpuInfo':{'DefaultVCpus':3 if os.environ.get('BENCH_FAKE_BAD_VCPU') else 4},'ProcessorInfo':{'SupportedArchitectures':[arch]}}]}); sys.exit(0)
if b[:2]==['ec2','describe-instance-type-offerings']:
 loc='eu-central-1a' if '--location-type' in b and b[b.index('--location-type')+1]=='availability-zone' else 'eu-central-1'
 if '--filters' in b:
  for item in b[b.index('--filters')+1:]:
   if item.startswith('Name=location,Values='): loc=item.split('=',2)[2]
 unavailable=os.environ.get('BENCH_FAKE_TYPE_UNAVAILABLE') or (os.environ.get('BENCH_FAKE_ZONE_UNAVAILABLE') and loc!='eu-central-1')
 out({'InstanceTypeOfferings':[] if unavailable else [{'InstanceType':os.environ.get('BENCH_FAKE_TYPE','c7i.xlarge'),'Location':loc}]}); sys.exit(0)
if b[:2]==['ec2','describe-vpcs']:
 out({'Vpcs':[] if os.environ.get('BENCH_FAKE_NO_VPC') else [{'VpcId':'vpc-1234abcd','IsDefault':True,'State':'available'}]}); sys.exit(0)
if b[:2]==['ec2','describe-subnets']:
 out({'Subnets':[] if os.environ.get('BENCH_FAKE_NO_SUBNET') else [{'SubnetId':'subnet-1234abcd','VpcId':'vpc-1234abcd','AvailabilityZone':'eu-central-1a','AvailabilityZoneId':'euc1-az1','DefaultForAz':True,'State':'available'}]}); sys.exit(0)
if b[:2]==['ec2','describe-images']:
 arch=os.environ.get('BENCH_FAKE_IMAGE_ARCH','arm64' if os.environ.get('BENCH_FAKE_TYPE') in ('t4g.xlarge','c7g.xlarge','c8g.xlarge') else 'x86_64')
 root=os.environ.get('BENCH_FAKE_ROOT_DEVICE','/dev/sda1')
 mappings=json.loads(os.environ['BENCH_FAKE_IMAGE_MAPPINGS']) if os.environ.get('BENCH_FAKE_IMAGE_MAPPINGS') else [{'DeviceName':root,'Ebs':{'VolumeSize':25 if os.environ.get('BENCH_FAKE_LARGE_ROOT') else 8}}]
 out({'Images':[{'ImageId':'ami-1234abcd','Architecture':arch,'Name':'ubuntu/images/hvm-ssd/ubuntu-noble-24.04-amd64-server-20260101','OwnerId':'000000000000' if os.environ.get('BENCH_FAKE_BAD_OWNER') else '099720109477','State':'available','Public':True,'VirtualizationType':'hvm','RootDeviceType':'ebs','RootDeviceName':root,'BlockDeviceMappings':mappings}]}); sys.exit(0)
if b[:2]==['ssm','get-parameter']:
 out({'Parameter':{'Value':'ami-1234abcd'}}); sys.exit(0)
if b[:2]==['ec2','create-security-group']:
 s['next_sg']=s.get('next_sg',1); gid='sg-%08x' % s['next_sg']; s['next_sg']+=1
 spec=tags(b); st=next((x['Tags'] for x in spec if x['ResourceType']=='security-group'),[])
 s['groups'].append({'GroupId':gid,'GroupName':b[b.index('--group-name')+1],'VpcId':'vpc-1234abcd','Tags':st}); save()
 if os.environ.get('BENCH_FAKE_FAIL_SG_RESPONSE'): sys.exit(44)
 out({'GroupId':gid}); sys.exit(0)
if b[:2]==['ec2','authorize-security-group-ingress']: out({}); sys.exit(0)
if b[:2]==['ec2','run-instances']:
 if os.environ.get('BENCH_FAKE_CAPACITY_ERROR'):
  sys.stderr.write('An error occurred (InsufficientInstanceCapacity): fixture capacity error\\n'); sys.exit(31)
 specs=tags(b); run_tag=next((t['Value'] for spec in specs for t in spec.get('Tags',[]) if t['Key']=='cloud-bench-run'),'fixture-run')
 token=b[b.index('--client-token')+1] if '--client-token' in b else 'missing-token'
 existing=next((x for x in s['instances'] if any(t.get('Key')=='cloud-bench-run' and t.get('Value')==run_tag for t in x.get('Tags',[]))),None)
 if existing:
  row=existing
 else:
  s['next_i']=s.get('next_i',1); iid='i-%08x' % (0x1234abcd if s['next_i']==1 else s['next_i']); s['next_i']+=1
  s['next_vol']=s.get('next_vol',1); vid='vol-%08x' % (0x1234abcd if s['next_vol']==1 else s['next_vol']); s['next_vol']+=1
  row={'InstanceId':iid,'ClientToken':token,'ImageId':'ami-1234abcd','InstanceType':b[b.index('--instance-type')+1] if '--instance-type' in b else TYPES[3],
   'Placement':{'AvailabilityZone':'eu-central-1a'},'PublicIpAddress':'192.0.2.8','State':{'Name':'running'},
   'LaunchTime':'2026-11-15T00:00:00Z','Tags':[{'Key':'cloud-bench','Value':'1'},{'Key':'cloud-bench-run','Value':run_tag},{'Key':'Name','Value':'cloud-bench-'+run_tag}],
   'BlockDeviceMappings':[{'Ebs':{'VolumeId':vid}}]}
  s['instances'].append(row); s['volumes'].append({'VolumeId':vid,'State':'in-use','Tags':[{'Key':'cloud-bench','Value':'1'},{'Key':'cloud-bench-run','Value':run_tag}]}); save()
  s['late_visibility']=int(os.environ.get('BENCH_FAKE_LATE_VISIBILITY','0'))
  save()
 if os.environ.get('BENCH_FAKE_CREATE_GATE'):
  Path(os.environ['BENCH_FAKE_CREATE_MARKER']).touch()
  while not Path(os.environ['BENCH_FAKE_CREATE_GATE']).exists(): time.sleep(.01)
 if os.environ.get('BENCH_FAKE_CREATE_NO_RESPONSE'):
  while True: time.sleep(.1)
 out({'Instances':[row]}); sys.exit(0)
if b[:2]==['ec2','terminate-instances']:
 ids=b[b.index('--instance-ids')+1:]; n=s.get('fail_terminate',{}).get(ids[0],0)
 if n: s['fail_terminate'][ids[0]]=n-1; save(); sys.exit(41)
 for x in s['instances']:
  if x['InstanceId'] in ids:
   x['State']['Name']='shutting-down'
   attached={d['Ebs']['VolumeId'] for d in x.get('BlockDeviceMappings',[])}
   for vol in s['volumes']:
    if vol['VolumeId'] not in attached: continue
    if os.environ.get('BENCH_FAKE_RETAIN_VOLUME'):
     vol['State']='available'
    else: vol['State']='deleted'
 s['remaining']=1; save(); out({'TerminatingInstances':[]}); sys.exit(0)
if b[:2]==['ec2','describe-volumes']:
 for vol in s['volumes']:
  if vol.get('State')=='deleting':
   vol['delete_polls']=vol.get('delete_polls',1)-1
 s['volumes']=[x for x in s['volumes'] if not (x.get('State')=='deleting' and x.get('delete_polls',0)<=0)]
 s['volumes']=[x for x in s['volumes'] if x.get('State')!='deleted']; save()
 rows=s['volumes']
 if '--filters' in b and 'Name=tag:cloud-bench-run,Values=' in ' '.join(b):
  val=next((x.split('Values=',1)[1] for x in b if x.startswith('Name=tag:cloud-bench-run,Values=')),'')
  rows=[x for x in rows if any(t.get('Key')=='cloud-bench-run' and t.get('Value')==val for t in x.get('Tags',[]))]
 out({'Volumes':rows}); sys.exit(0)
if b[:2]==['ec2','describe-security-groups']:
 rows=s['groups']
 if '--group-ids' in b:
  wanted=set(b[b.index('--group-ids')+1:]); rows=[x for x in rows if x['GroupId'] in wanted]
  if not rows:
   sys.stderr.write('An error occurred (InvalidGroup.NotFound): fixture group absent\n'); sys.exit(31)
 if '--filters' in b:
  val=next((x.split('Values=',1)[1] for x in b if x.startswith('Name=tag:cloud-bench-run,Values=')),'')
  if val: rows=[x for x in rows if any(t.get('Key')=='cloud-bench-run' and t.get('Value')==val for t in x.get('Tags',[]))]
 out({'SecurityGroups':rows}); sys.exit(0)
if b[:2]==['ec2','delete-security-group']:
 gid=b[b.index('--group-id')+1]; n=s.get('fail_sg_delete',{}).get(gid,0)
 if n: s['fail_sg_delete'][gid]=n-1; save(); sys.exit(41)
 s['groups']=[x for x in s['groups'] if x['GroupId']!=gid]; save(); out({}); sys.exit(0)
if b[:2]==['ec2','delete-volume']:
 vid=b[b.index('--volume-id')+1]
 if os.environ.get('BENCH_FAKE_VOLUME_DELETING'):
  for x in s['volumes']:
   if x['VolumeId']==vid: x['State']='deleting'; x['delete_polls']=1
 else: s['volumes']=[x for x in s['volumes'] if x['VolumeId']!=vid]
 save(); out({}); sys.exit(0)
if b[:2]==['cloudwatch','get-metric-statistics']:
 fail_instance=next((x.split('Value=',1)[1] for x in b if x.startswith('Name=InstanceId,Value=')),'')
 if os.environ.get('BENCH_FAKE_METRIC_FAIL') or fail_instance==os.environ.get('BENCH_FAKE_METRIC_FAIL_INSTANCE'):
  detail='fixture metric denial '+(os.environ['AWS_SECRET_ACCESS_KEY'] if os.environ.get('BENCH_FAKE_METRIC_SECRET_ERROR') else '')
  sys.stderr.write('An error occurred (AccessDenied): '+detail+'\\n'); sys.exit(32)
 name=b[b.index('--metric-name')+1]
 end=b[b.index('--end-time')+1]
 point={'Timestamp':end,'Average':1.0,'Sum':float(os.environ.get('BENCH_FAKE_METRIC_SUM','1')),'Maximum':1.0}
 if name=='CPUSurplusCreditBalance' and os.environ.get('BENCH_FAKE_ZERO_BALANCE'):
  point.update(Timestamp=(datetime.datetime.fromisoformat(end)-datetime.timedelta(minutes=1)).isoformat(),Maximum=0.0,Average=0.0)
 if name=='CPUSurplusCreditsCharged':
  s['metric_reads']=s.get('metric_reads',0)+1; save()
 poll=s.get('metric_reads',0)+(name!='CPUSurplusCreditsCharged')
 available=not os.environ.get('BENCH_FAKE_METRIC_LAG') or poll>=int(os.environ.get('BENCH_FAKE_METRIC_AFTER','3'))
 if os.environ.get('BENCH_FAKE_EARLY_METRIC'):
  if not s.get('early_metric_timestamp'):
   s['early_metric_timestamp']=(datetime.datetime.fromisoformat(end)-datetime.timedelta(minutes=15)).isoformat(); save()
  early={'Timestamp':s['early_metric_timestamp'],'Average':0.0,'Sum':0.0,'Maximum':0.0}
  if name=='CPUSurplusCreditBalance': early.update(Average=80.0,Maximum=80.0)
  points=[early]
  if available: points.append(point)
 else:
  if name=='CPUSurplusCreditsCharged' and os.environ.get('BENCH_FAKE_METRIC_ZERO_CHARGE'): point['Sum']=0.0
  points=[point] if name!='CPUSurplusCreditsCharged' or available else []
 out({'Datapoints':points})
 sys.exit(0)
sys.stderr.write('unexpected fake aws '+repr(a)+'\\n'); sys.exit(90)
'''); (self.bin/'aws').chmod(0o755)

    def env(self, **extra):
        # Do not forward the caller's AWS settings into the fake subprocess.
        e={k:v for k,v in os.environ.items() if not k.startswith('AWS_')}
        e.update({'PATH':str(self.bin)+os.pathsep+e.get('PATH',''),'HOME':str(self.base),
            'BENCH_FAKE_STATE':str(self.state),'BENCH_FAKE_LOG':str(self.log),
            'BENCH_FAKE_CHILD_LOG':str(self.base/'child-env.log'),
            'BENCH_FAKE_SLEEP_LOG':str(self.base/'sleep.log'),
            'AWS_ACCESS_KEY_ID':ACCESS,'AWS_SECRET_ACCESS_KEY':SECRET,'AWS_SESSION_TOKEN':SESSION,
            'AWS_PROFILE':'poison-profile','AWS_ENDPOINT_URL':'https://poison-endpoint.invalid',
            'AWS_CONFIG_FILE':str(self.base/'poison-config'),'AWS_SHARED_CREDENTIALS_FILE':str(self.base/'poison-credentials'),
            'CLOUD_BENCH_SSH_KEY':str(self.key),'CLOUD_BENCH_KEEP_SERVERS':''})
        e.update(extra); return e

    def command(self, typ='c7i.xlarge', yes=True, more=()):
        cmd=[str(self.base/'run-aws.sh'),'--type',typ,'--quick','--outdir',str(self.base/'runs'),
             '--state-dir',str(self.base/'state')]
        if yes: cmd.append('--yes')
        return cmd+list(more)

    def refetch_command(self, path):
        return [str(self.base/'run-aws.sh'),'--refetch-metrics',str(path)]

    def invoke(self, typ='c7i.xlarge', yes=True, input_text=None, more=(), **envvars):
        envvars.setdefault('BENCH_FAKE_TYPE', typ)
        envvars.setdefault('BENCH_FAKE_PLAN', typ)
        return subprocess.run(self.command(typ,yes,more),env=self.env(**envvars),input=input_text,
                              text=True,capture_output=True,timeout=45)

    def invoke_refetch(self, path, **envvars):
        return subprocess.run(self.refetch_command(path),env=self.env(**envvars),text=True,
                              capture_output=True,timeout=30)

    def result_dir(self, name, payload=None):
        path=self.base/'results/aws/t3.xlarge'/name
        path.mkdir(parents=True,exist_ok=True)
        (path/'meta.json').write_text(json.dumps({'provider':'aws','plan':'t3.xlarge','run_id':name}))
        if payload is not None:
            if isinstance(payload,str): (path/'cloud-metrics.json').write_text(payload)
            else: (path/'cloud-metrics.json').write_text(json.dumps(payload,indent=2)+'\n')
        return path

    @staticmethod
    def saved_metrics(instance_id='i-1234abcd',charged=0):
        return {'instance_id':instance_id,'start_time':'2026-11-15T18:00:00+00:00',
            'termination_verified_at':'2026-11-15T18:28:00+00:00','end_time':'2026-11-15T18:28:05+00:00',
            'period':300,'host_metrics':'unavailable','custom_metadata':{'marker':'keep'},'metrics':{
                'CPUSurplusCreditsCharged':{'Datapoints':[{'Timestamp':'2026-11-15T18:25:00+00:00','Sum':charged}]},
                'CPUCreditUsage':{'Datapoints':[]}}}

    def calls(self): return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
    def data(self): return json.loads(self.state.read_text())

    @staticmethod
    def cli(call):
        a=list(call); i=0
        while i<len(a):
            if a[i] in ('--region','--output'): del a[i:i+2]
            elif a[i]=='--no-cli-pager': del a[i]
            else: i+=1
        return a

    def test_missing_keys_preflight_unmarked_and_keep_validation(self):
        r=self.invoke(AWS_ACCESS_KEY_ID=''); self.assertNotEqual(r.returncode,0); self.assertEqual(self.calls(),[])
        r=self.invoke(AWS_SECRET_ACCESS_KEY=''); self.assertNotEqual(r.returncode,0); self.assertEqual(self.calls(),[])
        self.state.write_text(json.dumps({'instances':[{'InstanceId':'i-deadbeef','State':{'Name':'running'},'Tags':[]}],
            'groups':[],'volumes':[],'fail_terminate':{},'fail_sg_delete':{}}))
        r=self.invoke(); self.assertNotEqual(r.returncode,0); self.assertEqual(len(self.data()['instances']),1)
        self.assertFalse(any(self.cli(c)[:2]==['ec2','run-instances'] for c in self.calls()))
        r=self.invoke(CLOUD_BENCH_KEEP_SERVERS='i-deadbeef,secret-value')
        self.assertNotEqual(r.returncode,0); self.assertIn('CLOUD_BENCH_KEEP_SERVERS',r.stderr)
        self.assertNotIn('secret-value',r.stderr+r.stdout)

    def test_preflight_type_allowlist_and_four_vcpu_fail_closed(self):
        r=self.invoke('bad.xlarge'); self.assertNotEqual(r.returncode,0); self.assertEqual(self.calls(),[])
        r=self.invoke('c7i-flex.xlarge'); self.assertNotEqual(r.returncode,0); self.assertEqual(self.calls(),[])
        r=self.invoke(BENCH_FAKE_BAD_VCPU='1'); self.assertNotEqual(r.returncode,0)
        self.assertFalse(any(self.cli(c)[:2]==['ec2','run-instances'] for c in self.calls()))

    def test_network_offering_and_canonical_image_failures_precede_creation(self):
        cases=({'BENCH_FAKE_NO_VPC':'1'},{'BENCH_FAKE_NO_SUBNET':'1'},
               {'BENCH_FAKE_TYPE_UNAVAILABLE':'1'},{'BENCH_FAKE_BAD_OWNER':'1'},
               {'BENCH_FAKE_IMAGE_ARCH':'arm64'},{'BENCH_FAKE_LARGE_ROOT':'1'})
        for envvars in cases:
            with self.subTest(env=envvars):
                self.log.unlink(missing_ok=True)
                self.state.write_text(json.dumps({'instances':[],'groups':[],'volumes':[],'next_sg':1,'next_i':1,'next_vol':1,
                    'fail_terminate':{},'fail_sg_delete':{},'late_visibility':0,'remaining':0,'metric_fail':False}))
                r=self.invoke(**envvars); self.assertNotEqual(r.returncode,0)
                self.assertFalse(any(self.cli(c)[:2] in (['ec2','create-security-group'],['ec2','run-instances']) for c in self.calls()))

    def test_keep_list_preserves_unmarked_instance_and_inventory_failure_fails_closed(self):
        old={'InstanceId':'i-deadbeef','State':{'Name':'running'},'Tags':[],'InstanceType':'c7i.xlarge'}
        s=self.data(); s['instances']=[old]; self.state.write_text(json.dumps(s))
        r=self.invoke(CLOUD_BENCH_KEEP_SERVERS='i-deadbeef')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertIn(old,self.data()['instances'])
        self.log.unlink(missing_ok=True)
        s=self.data(); s['instances']=[]; s['fail_lists']=1; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertNotEqual(r.returncode,0)
        self.assertFalse(any(self.cli(c)[:2]==['ec2','run-instances'] for c in self.calls()))
        r=self.invoke(BENCH_FAKE_BAD_INVENTORY='1'); self.assertNotEqual(r.returncode,0)
        self.assertFalse(any(self.cli(c)[:2]==['ec2','run-instances'] for c in self.calls()))

    def test_success_tags_client_token_metadata_and_credential_isolation(self):
        r=self.invoke(); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        all_text=r.stdout+r.stderr+json.dumps(self.calls())+' '.join(p.read_text(errors='ignore') for p in (self.base/'state').rglob('*') if p.is_file())
        for secret in (ACCESS,SECRET,SESSION,'poisoned-home-credentials','poisoned-home-config'): self.assertNotIn(secret,all_text)
        calls=[self.cli(c) for c in self.calls()]
        creates=[c for c in calls if c[:2]==['ec2','run-instances']]; self.assertEqual(len(creates),1)
        create=creates[0]; self.assertIn('--client-token',create); self.assertIn('--tag-specifications',create)
        specs=json.loads(create[create.index('--tag-specifications')+1])
        self.assertTrue(any(c[:2]==['ec2','describe-instance-type-offerings'] and any('Values=eu-central-1' in arg for arg in c) for c in calls))
        self.assertTrue(any(c[:2]==['ec2','describe-instance-type-offerings'] and 'availability-zone' in c for c in calls))
        self.assertIn('--subnet-id',create)
        mappings=json.loads(create[create.index('--block-device-mappings')+1])
        self.assertEqual(mappings[0]['DeviceName'],'/dev/sda1')
        self.assertFalse(any(k in mappings[0]['Ebs'] for k in ('Encrypted','KmsKeyId')))
        self.assertTrue(any('/amd64/' in c[c.index('--name')+1] for c in calls if c[:2]==['ssm','get-parameter']))
        self.assertTrue(any(c[:2]==['ec2','run-instances'] and 'CapacityReservationPreference=none' in c for c in calls))
        self.assertNotIn('--credit-specification',create)
        self.assertFalse(any(c[:2]==['cloudwatch','get-metric-statistics'] for c in calls))
        self.assertEqual(create[create.index('--count')+1], '1')
        self.assertIn('HttpTokens=required,HttpEndpoint=enabled',create)
        self.assertIn('--associate-public-ip-address',create)
        self.assertEqual(mappings[0]['Ebs'],{'VolumeType':'gp3','VolumeSize':20,'Iops':3000,'Throughput':125,'DeleteOnTermination':True})
        for resource in ('instance','volume','network-interface'):
            tags=next(x['Tags'] for x in specs if x['ResourceType']==resource)
            self.assertEqual({x['Key'] for x in tags},{'cloud-bench','cloud-bench-run','Name'})
        group_create=next(c for c in calls if c[:2]==['ec2','create-security-group'])
        group_tags=json.loads(group_create[group_create.index('--tag-specifications')+1])[0]['Tags']
        self.assertEqual(group_tags,specs[0]['Tags'])
        state_dir=next((self.base/'state').glob('aws-*'))
        meta=json.loads(next((self.base/'runs/aws').glob('*/fixture-run/meta.json')).read_text())
        self.assertEqual(meta['provider'],'aws'); self.assertEqual(meta['image_id'],'ami-1234abcd')
        self.assertEqual(meta['boot_volume'],{'type':'gp3','size_gb':20,'iops':3000,'throughput':125})
        self.assertTrue(any(c[0]=='ssh' for c in calls))
        self.assertTrue(all(x['State']['Name']=='terminated' for x in self.data()['instances'])); self.assertEqual(self.data()['groups'],[])
        self.assertTrue((state_dir/'deleted-ids').exists())
        self.assertEqual(json.loads((state_dir/'remaining-servers.json').read_text()),[])
        self.assertEqual(json.loads((state_dir/'remaining-volumes.json').read_text()),[])
        self.assertEqual(json.loads((state_dir/'remaining-security-groups.json').read_text()),[])
        child=(self.base/'child-env.log').read_text().splitlines()
        self.assertTrue({'generator:', 'ssh-keygen:'}.issubset(set(child)))
        self.assertTrue(all(line.endswith(':') for line in child))

    def test_optional_session_redaction_and_hostkey_failure_stops_collection(self):
        r=self.invoke(AWS_SESSION_TOKEN='',BENCH_FAKE_SECRET_ERROR='1')
        self.assertNotEqual(r.returncode,0)
        self.assertNotIn(SECRET,r.stdout+r.stderr)
        self.assertIn('[redacted]',r.stderr)
        self.assertIn('aws describe-instances failed',r.stderr)
        self.assertNotIn(SECRET,self.log.read_text())
        self.state.write_text(json.dumps({'instances':[],'groups':[],'volumes':[],'next_sg':1,'next_i':1,'next_vol':1,
            'fail_terminate':{},'fail_sg_delete':{},'late_visibility':0,'remaining':0,'metric_fail':False}))
        r=self.invoke(BENCH_FAKE_SSH_HOSTKEY='1')
        self.assertNotEqual(r.returncode,0)
        self.assertIn('host key mismatch',r.stderr.lower())
        self.assertFalse((self.base/'runs/aws/c7i.xlarge/fixture-run').exists())

    def test_ssh_denials_retry_and_collector_failure_still_augments_metadata(self):
        s=self.data(); s['ssh_denials']=2; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        ssh_calls=[c for c in self.calls() if c and c[0]=='ssh']
        self.assertGreaterEqual(len(ssh_calls),3)
        self.state.write_text(json.dumps({'instances':[],'groups':[],'volumes':[],'next_sg':1,'next_i':1,'next_vol':1,
            'fail_terminate':{},'fail_sg_delete':{},'late_visibility':0,'remaining':0,'metric_fail':False}))
        r=self.invoke(BENCH_FAKE_COLLECT_FAIL='1')
        self.assertNotEqual(r.returncode,0)
        meta=json.loads((self.base/'runs/aws/c7i.xlarge/fixture-run/meta.json').read_text())
        self.assertEqual(meta['image_id'],'ami-1234abcd')

    def test_architecture_and_burstable_credit_label(self):
        r=self.invoke('t4g.xlarge'); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        calls=[self.cli(c) for c in self.calls()]
        get=next(c for c in calls if c[:2]==['ec2','describe-instance-types'])
        self.assertIn('t4g.xlarge',get)
        create=next(c for c in calls if c[:2]==['ec2','run-instances'])
        self.assertIn('--credit-specification',create)
        self.assertIn('CpuCredits=unlimited',create)
        self.assertTrue(any('/arm64/' in c[c.index('--name')+1] for c in calls if c[:2]==['ssm','get-parameter']))
        meta=json.loads(next((self.base/'runs/aws').glob('*/fixture-run/meta.json')).read_text())
        self.assertEqual(meta['architecture'],'arm64')
        self.assertIn('t4g.xlarge',meta['plan'])
        calls=[self.cli(c) for c in self.calls()]
        terminate=next(i for i,c in enumerate(calls) if c[:2]==['ec2','terminate-instances'])
        metric=next(i for i,c in enumerate(calls) if c[:2]==['cloudwatch','get-metric-statistics'])
        self.assertGreater(metric,terminate)
        self.assertTrue((self.base/'runs/aws/t4g.xlarge/fixture-run/cloud-metrics.json').is_file())
        r=self.invoke('c7i.xlarge',more=('--cpu-credits','standard'))
        self.assertNotEqual(r.returncode,0)
        r=self.invoke('t3.xlarge',more=('--cpu-credits','standard'),BENCH_FAKE_PLAN='t3.xlarge-standard')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        meta=json.loads((self.base/'runs/aws/t3.xlarge-standard/fixture-run/meta.json').read_text())
        self.assertEqual(meta['cpu_credits'],'standard')
        self.assertEqual(meta['plan'],'t3.xlarge-standard')

    def test_ami_root_device_is_used_without_creating_an_extra_volume(self):
        r=self.invoke(BENCH_FAKE_ROOT_DEVICE='/dev/xvda')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        launch=next(c for c in map(self.cli,self.calls()) if c[:2]==['ec2','run-instances'])
        mappings=json.loads(launch[launch.index('--block-device-mappings')+1])
        self.assertEqual(len(mappings),1)
        self.assertEqual(mappings[0]['DeviceName'],'/dev/xvda')

    def test_canonical_root_and_instance_store_placeholders_are_accepted(self):
        mappings=[{'DeviceName':'/dev/sdb','VirtualName':'ephemeral0'},
                  {'DeviceName':'/dev/sda1','Ebs':{'VolumeSize':8}},
                  {'DeviceName':'/dev/sdc','VirtualName':'ephemeral1'}]
        r=self.invoke(BENCH_FAKE_IMAGE_MAPPINGS=json.dumps(mappings))
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        launch=next(c for c in map(self.cli,self.calls()) if c[:2]==['ec2','run-instances'])
        overrides=json.loads(launch[launch.index('--block-device-mappings')+1])
        self.assertEqual(len(overrides),1)
        self.assertEqual(overrides[0]['DeviceName'],'/dev/sda1')

    def test_extra_ebs_and_unknown_ami_mappings_fail_before_creation(self):
        root={'DeviceName':'/dev/sda1','Ebs':{'VolumeSize':8}}
        cases=([root,{'DeviceName':'/dev/sdb','Ebs':{'VolumeSize':8}}],
               [root,{'DeviceName':'/dev/sdb'}],
               [root,{'DeviceName':'/dev/sdb','VirtualName':'unknown'}],
               [{'DeviceName':'/dev/sdb','Ebs':{'VolumeSize':8}}],
               [{'DeviceName':'/dev/sdb','VirtualName':'ephemeral0'}],
               [root, 'invalid'], [])
        for mappings in cases:
            with self.subTest(mappings=mappings):
                self.log.unlink(missing_ok=True)
                r=self.invoke(BENCH_FAKE_IMAGE_MAPPINGS=json.dumps(mappings))
                self.assertNotEqual(r.returncode,0,r.stderr+r.stdout)
                self.assertFalse(any(c[:2] in (['ec2','create-security-group'],['ec2','run-instances'])
                                     for c in map(self.cli,self.calls())))

    def test_termination_retry_and_terminated_counts_as_gone(self):
        s=self.data(); s['fail_terminate']={'i-1234abcd':1}; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        calls=[self.cli(c) for c in self.calls()]
        self.assertEqual(sum(c[:2]==['ec2','terminate-instances'] for c in calls),2)
        self.assertTrue(all(x['State']['Name']=='terminated' for x in self.data()['instances']))

    def test_ambiguous_security_group_create_and_security_group_delete_retry(self):
        r=self.invoke(BENCH_FAKE_FAIL_SG_RESPONSE='1')
        self.assertNotEqual(r.returncode,0)
        self.assertEqual(self.data()['groups'],[])
        calls=[self.cli(c) for c in self.calls()]
        self.assertTrue(any(c[:2]==['ec2','delete-security-group'] for c in calls))
        self.log.unlink(missing_ok=True)
        self.state.write_text(json.dumps({'instances':[],'groups':[],'volumes':[],'next_sg':1,'next_i':1,'next_vol':1,
            'fail_terminate':{},'fail_sg_delete':{'sg-00000001':1},'late_visibility':0,'remaining':0,'metric_fail':False}))
        r=self.invoke(); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        deletes=[self.cli(c) for c in self.calls() if self.cli(c)[:2]==['ec2','delete-security-group']]
        self.assertEqual(len(deletes),2)

    def test_available_orphan_volume_is_deleted_and_terminated_state_waits(self):
        r=self.invoke(BENCH_FAKE_RETAIN_VOLUME='1',BENCH_FAKE_VOLUME_DELETING='1')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        calls=[self.cli(c) for c in self.calls()]
        self.assertTrue(any(c[:2]==['ec2','delete-volume'] for c in calls))
        self.assertEqual(self.data()['volumes'],[])

    def test_cloudwatch_retries_ingestion_and_failure_is_nonfatal(self):
        r=self.invoke('t3.xlarge',BENCH_FAKE_METRIC_LAG='1',BENCH_FAKE_METRIC_AFTER='11')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual(self.data().get('metric_reads',0),11)
        waits=[int(line) for line in (self.base/'sleep.log').read_text().splitlines()]
        self.assertEqual(waits,[30]*10)
        self.assertLess(r.stderr.index('Cleanup verified'),r.stderr.index('Waiting up to 10 minutes'))
        metrics=self.base/'runs/aws/t3.xlarge/fixture-run/cloud-metrics.json'
        self.assertTrue(metrics.is_file())
        state={'instances':[],'groups':[],'volumes':[],'next_sg':1,'next_i':1,'next_vol':1,
            'fail_terminate':{},'fail_sg_delete':{},'late_visibility':0,'remaining':0,'metric_fail':False}
        self.state.write_text(json.dumps(state))
        r=self.invoke('t3.xlarge',BENCH_FAKE_METRIC_FAIL='1')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertIn('Optional CloudWatch',r.stderr)

    def test_early_credit_datapoint_does_not_hide_later_termination_period(self):
        state=self.data(); state['fail_sg_delete']={'sg-00000001':1}
        self.state.write_text(json.dumps(state))
        r=self.invoke('t3.xlarge',BENCH_FAKE_METRIC_LAG='1',BENCH_FAKE_METRIC_AFTER='3',
                      BENCH_FAKE_EARLY_METRIC='1')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual(self.data()['metric_reads'],3)
        self.assertEqual((self.base/'sleep.log').read_text().splitlines(),['5','30','30'])
        calls=[self.cli(c) for c in self.calls()]
        charged=[c for c in calls if c[:2]==['cloudwatch','get-metric-statistics']
                 and c[c.index('--metric-name')+1]=='CPUSurplusCreditsCharged']
        ends=[datetime.datetime.fromisoformat(c[c.index('--end-time')+1]) for c in charged]
        self.assertEqual([int((end-ends[0]).total_seconds()) for end in ends],[0,30,60])
        metrics=json.loads((self.base/'runs/aws/t3.xlarge/fixture-run/cloud-metrics.json').read_text())
        terminated=datetime.datetime.fromisoformat(metrics['termination_verified_at'])
        self.assertEqual(terminated,datetime.datetime(2026,11,15,18,28,tzinfo=datetime.timezone.utc))
        self.assertEqual((ends[0]-terminated).total_seconds(),5)
        self.assertEqual(datetime.datetime.fromisoformat(metrics['end_time']),ends[-1])
        for metric in metrics['metrics'].values():
            points=metric['Datapoints']
            self.assertEqual(len(points),2)
            early=datetime.datetime.fromisoformat(points[0]['Timestamp'])
            final=datetime.datetime.fromisoformat(points[1]['Timestamp'])
            self.assertLess(early+datetime.timedelta(seconds=300),terminated)
            self.assertGreater(final+datetime.timedelta(seconds=300),terminated)

    def test_credit_period_cutoff_includes_covering_or_following_periods(self):
        terminated=datetime.datetime(2026,11,15,18,28,tzinfo=datetime.timezone.utc)
        for stamp,total,expected in [('2026-11-15T18:17:00Z',1.0,False),
                               ('2026-11-15T18:18:00+00:00',1.0,False),
                               ('2026-11-15T18:21:00Z',1.0,True),
                               ('2026-11-15T18:23:00+00:00',1.0,True),
                               ('2026-11-15T18:21:00Z',0.0,False),
                               ('2026-11-15T18:28:00Z',1.0,True),
                               ('2026-11-15T19:30:00+01:00',1.0,True),
                               ('2026-11-15T18:28:00',1.0,False),('invalid',1.0,False)]:
            with self.subTest(timestamp=stamp):
                self.assertEqual(has_termination_credit_period([{'Timestamp':stamp,'Sum':total}],terminated),expected)

    def test_latest_surplus_balance_zero_requires_known_pretermination_zero(self):
        terminated=datetime.datetime(2026,11,15,18,28,tzinfo=datetime.timezone.utc)
        cases=[([{'Timestamp':'2026-11-15T18:27:00Z','Maximum':0}],True),
               ([{'Timestamp':'2026-11-15T18:28:00Z','Maximum':0}],False),
               ([{'Timestamp':'2026-11-15T18:27:00Z','Maximum':80}],False),
               ([{'Timestamp':'2026-11-15T18:26:00Z','Maximum':0},
                 {'Timestamp':'2026-11-15T18:27:00Z','Maximum':80}],False),
               ([{'Timestamp':'2026-11-15T18:27:00Z','Maximum':1,'Average':0}],False),
               ([{'Timestamp':'2026-11-15T18:27:00Z','Average':0}],True),
               ([{'Timestamp':'2026-11-15T18:27:00Z','Average':80}],False),
               ([{'Timestamp':'invalid','Maximum':0}],False),([],False)]
        for points,expected in cases:
            with self.subTest(points=points):
                self.assertEqual(latest_surplus_balance_zero(points,terminated),expected)

    def test_missing_charged_metrics_stop_after_ten_minutes_and_save_other_metrics(self):
        r=self.invoke('t3.xlarge',BENCH_FAKE_METRIC_LAG='1',BENCH_FAKE_METRIC_AFTER='999')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        waits=[int(line) for line in (self.base/'sleep.log').read_text().splitlines()]
        self.assertEqual(waits,[30]*20)
        self.assertEqual(self.data()['metric_reads'],20)
        metrics=json.loads((self.base/'runs/aws/t3.xlarge/fixture-run/cloud-metrics.json').read_text())
        self.assertEqual(metrics['metrics']['CPUSurplusCreditsCharged']['Datapoints'],[])
        self.assertTrue(metrics['metrics']['CPUCreditUsage']['Datapoints'])
        self.assertIn('CloudWatch termination-period surplus-charge datapoint has not arrived',r.stderr)

    def test_zero_charged_period_does_not_stop_wait_but_zero_balance_does(self):
        r=self.invoke('t3.xlarge',BENCH_FAKE_METRIC_ZERO_CHARGE='1')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual(self.data()['metric_reads'],20)
        metrics=json.loads((self.base/'runs/aws/t3.xlarge/fixture-run/cloud-metrics.json').read_text())
        self.assertEqual(metrics['metrics']['CPUSurplusCreditsCharged']['Datapoints'][-1]['Sum'],0)
        state={'instances':[],'groups':[],'volumes':[],'next_sg':1,'next_i':1,'next_vol':1,
            'fail_terminate':{},'fail_sg_delete':{},'late_visibility':0,'remaining':0,'metric_fail':False}
        self.state.write_text(json.dumps(state)); self.log.unlink(missing_ok=True)
        (self.base/'sleep.log').unlink(missing_ok=True)
        r=self.invoke('t3.xlarge',BENCH_FAKE_METRIC_ZERO_CHARGE='1',BENCH_FAKE_ZERO_BALANCE='1')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual(self.data()['metric_reads'],1)
        sleeps=(self.base/'sleep.log').read_text().splitlines() if (self.base/'sleep.log').exists() else []
        self.assertFalse(any(int(line)==30 for line in sleeps))
        self.assertIn('balance is zero',r.stderr)

    def test_positive_charge_stops_wait_immediately(self):
        r=self.invoke('t3.xlarge',BENCH_FAKE_METRIC_SUM='83.3')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual(self.data()['metric_reads'],1)
        sleeps=(self.base/'sleep.log').read_text().splitlines() if (self.base/'sleep.log').exists() else []
        self.assertFalse(any(int(line)==30 for line in sleeps))

    def test_refetch_uses_only_four_cloudwatch_reads_without_an_ssh_key(self):
        run=self.result_dir('refetch-one',self.saved_metrics(charged=0))
        original=(run/'cloud-metrics.json').read_bytes()
        self.key.unlink(); Path(str(self.key)+'.pub').unlink()
        r=self.invoke_refetch(self.base/'results/aws/t3.xlarge',BENCH_FAKE_METRIC_SUM='83.3',
                              CLOUD_BENCH_KEEP_SERVERS='invalid-but-ignored')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual((run/'cloud-metrics.before-refetch.json').read_bytes(),original)
        updated=json.loads((run/'cloud-metrics.json').read_text())
        self.assertEqual(updated['metrics']['CPUSurplusCreditsCharged']['Datapoints'][0]['Sum'],83.3)
        self.assertEqual(updated['custom_metadata'],{'marker':'keep'})
        self.assertEqual(updated['host_metrics'],'unavailable')
        self.assertIn('refetched_at',updated)
        self.assertIn('refetch-one: surplus credits charged=83.3; changed=yes',r.stdout)
        calls=self.calls()
        self.assertEqual(len(calls),4)
        for call in calls:
            c=self.cli(call)
            self.assertEqual(c[:2],['cloudwatch','get-metric-statistics'])
            self.assertEqual(c[c.index('--period')+1],'300')
            self.assertEqual(c[c.index('--start-time')+1],'2026-11-15T18:00:00+00:00')
            end=datetime.datetime.fromisoformat(c[c.index('--end-time')+1])
            self.assertEqual(end,datetime.datetime(2026,11,15,19,28,tzinfo=datetime.timezone.utc))
            self.assertEqual(c[c.index('--statistics')+1:c.index('--statistics')+5],['Average','Sum','Minimum','Maximum'])
        self.assertEqual({c[call.index('--metric-name')+1] for call,c in zip(calls,map(self.cli,calls))},
            {'CPUCreditUsage','CPUCreditBalance','CPUSurplusCreditBalance','CPUSurplusCreditsCharged'})
        argv=json.dumps(calls)
        self.assertNotIn(ACCESS,argv); self.assertNotIn(SECRET,argv); self.assertNotIn(SESSION,argv)
        self.assertFalse(any(c[0]=='aws' and c[1]=='ec2' for c in calls))

    def test_refetch_backup_is_immutable_and_reports_unchanged_total(self):
        run=self.result_dir('refetch-repeat',self.saved_metrics(charged=0))
        r=self.invoke_refetch(self.base/'results/aws/t3.xlarge',BENCH_FAKE_METRIC_SUM='12.5')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        backup=run/'cloud-metrics.before-refetch.json'; backup_bytes=backup.read_bytes()
        current=json.loads((run/'cloud-metrics.json').read_text()); current['metrics']['CPUSurplusCreditsCharged']['Datapoints'][0]['Sum']=8
        (run/'cloud-metrics.json').write_text(json.dumps(current))
        self.log.unlink(missing_ok=True)
        r=self.invoke_refetch(self.base/'results/aws/t3.xlarge',BENCH_FAKE_METRIC_SUM='12.5')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual(backup.read_bytes(),backup_bytes)
        self.assertIn('refetch-repeat: surplus credits charged=12.5; changed=yes',r.stdout)
        r=self.invoke_refetch(self.base/'results/aws/t3.xlarge',BENCH_FAKE_METRIC_SUM='12.5')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertIn('refetch-repeat: surplus credits charged=12.5; changed=no',r.stdout)
        self.assertEqual(backup.read_bytes(),backup_bytes)

    def test_refetch_skips_missing_garbled_and_invalid_runs_but_updates_valid_sibling(self):
        root=self.base/'results/aws/t3.xlarge'; root.mkdir(parents=True)
        good=self.result_dir('good',self.saved_metrics())
        self.result_dir('missing',None)
        self.result_dir('garbled','{broken json')
        self.result_dir('invalid-id',self.saved_metrics(instance_id='i-ABCDEF12'))
        self.key.unlink(); Path(str(self.key)+'.pub').unlink()
        r=self.invoke_refetch(root,BENCH_FAKE_METRIC_SUM='7.0')
        self.assertNotEqual(r.returncode,0)
        self.assertIn('good: surplus credits charged=7; changed=yes',r.stdout)
        for name in ('missing','garbled','invalid-id'):
            self.assertIn(name,r.stderr)
        self.assertTrue((good/'cloud-metrics.before-refetch.json').is_file())
        calls=self.calls(); self.assertEqual(len(calls),4)
        self.assertTrue(all(self.cli(c)[:2]==['cloudwatch','get-metric-statistics'] for c in calls))
        self.assertFalse((root/'invalid-id/cloud-metrics.before-refetch.json').exists())

    def test_refetch_api_failure_redacts_credentials_and_leaves_files_untouched(self):
        run=self.result_dir('api-error',self.saved_metrics())
        original=(run/'cloud-metrics.json').read_bytes()
        self.key.unlink(); Path(str(self.key)+'.pub').unlink()
        r=self.invoke_refetch(self.base/'results/aws/t3.xlarge',BENCH_FAKE_METRIC_FAIL='1',
                              BENCH_FAKE_METRIC_SECRET_ERROR='1')
        self.assertNotEqual(r.returncode,0)
        self.assertNotIn(SECRET,r.stdout+r.stderr)
        self.assertIn('[redacted]',r.stderr)
        self.assertEqual((run/'cloud-metrics.json').read_bytes(),original)
        self.assertFalse((run/'cloud-metrics.before-refetch.json').exists())
        self.assertEqual(len(self.calls()),1)

    def test_refetch_api_failure_skips_bad_run_and_continues_valid_sibling(self):
        bad=self.result_dir('a-failure',self.saved_metrics(instance_id='i-deadbeef'))
        good=self.result_dir('z-good',self.saved_metrics())
        self.key.unlink(); Path(str(self.key)+'.pub').unlink()
        r=self.invoke_refetch(self.base/'results/aws/t3.xlarge',BENCH_FAKE_METRIC_FAIL_INSTANCE='i-deadbeef',
                              BENCH_FAKE_METRIC_SUM='4.0')
        self.assertNotEqual(r.returncode,0)
        self.assertIn('a-failure',r.stderr)
        self.assertIn('z-good: surplus credits charged=4; changed=yes',r.stdout)
        self.assertFalse((bad/'cloud-metrics.before-refetch.json').exists())
        self.assertTrue((good/'cloud-metrics.before-refetch.json').exists())
        self.assertEqual(len(self.calls()),5)

    def test_signal_during_credit_metrics_wait_exits_after_verified_cleanup(self):
        for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
            with self.subTest(signal=sig):
                s=self.data(); s['instances']=[]; s['groups']=[]; s['volumes']=[]; s['metric_reads']=0
                self.state.write_text(json.dumps(s))
                marker=self.base/('metrics-sleep-'+str(sig)); gate=self.base/('metrics-gate-'+str(sig))
                env=self.env(BENCH_FAKE_TYPE='t3.xlarge',BENCH_FAKE_PLAN='t3.xlarge',
                    BENCH_FAKE_METRIC_LAG='1',BENCH_FAKE_METRIC_AFTER='999',
                    BENCH_FAKE_METRIC_SLEEP_MARKER=str(marker),BENCH_FAKE_METRIC_SLEEP_GATE=str(gate))
                p=subprocess.Popen(self.command('t3.xlarge'),env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                try:
                    deadline=time.monotonic()+8
                    while not marker.exists() and time.monotonic()<deadline: time.sleep(.01)
                    self.assertTrue(marker.exists())
                    self.assertTrue(all(x['State']['Name']=='terminated' for x in self.data()['instances']))
                    self.assertEqual(self.data()['groups'],[])
                    p.send_signal(sig)
                    _,err=p.communicate(timeout=3)
                    self.assertEqual(p.returncode,128+sig,err)
                    self.assertIn('Cleanup verified',err)
                    metrics=json.loads((self.base/'runs/aws/t3.xlarge/fixture-run/cloud-metrics.json').read_text())
                    self.assertEqual(metrics['metrics']['CPUSurplusCreditsCharged']['Datapoints'],[])
                finally:
                    gate.touch()
                    if p.poll() is None: p.kill(); p.communicate()

    def test_ambiguous_create_recovers_and_cleans_by_run_tag(self):
        r=self.invoke(BENCH_FAKE_TIMEOUT_CREATE='1',BENCH_FAKE_CREATE_NO_RESPONSE='1',BENCH_FAKE_LATE_VISIBILITY='2')
        self.assertNotEqual(r.returncode,0)
        calls=[self.cli(c) for c in self.calls()]
        self.assertTrue(any(c[:2]==['ec2','describe-instances'] for c in calls))
        self.assertTrue(any(c[:2]==['ec2','terminate-instances'] for c in calls))
        launch=next(c for c in calls if c[:2]==['ec2','run-instances'])
        token=launch[launch.index('--client-token')+1]
        self.assertTrue(any(c[:2]==['ec2','describe-instances'] and any('Name=client-token,Values='+token in arg for arg in c) for c in calls))
        self.assertTrue(all(x['State']['Name']=='terminated' for x in self.data()['instances']))

    def test_capacity_error_reports_code_type_zone_and_cleans_security_group(self):
        r=self.invoke(BENCH_FAKE_CAPACITY_ERROR='1')
        self.assertNotEqual(r.returncode,0)
        self.assertIn('InsufficientInstanceCapacity',r.stderr)
        self.assertIn('type=c7i.xlarge',r.stderr)
        self.assertIn('zone=eu-central-1a',r.stderr)
        self.assertEqual(self.data()['groups'],[])

    def test_leftovers_fail_and_never_delete_unowned_resources(self):
        foreign={'InstanceId':'i-deadbeef','State':{'Name':'running'},'Tags':[{'Key':'cloud-bench','Value':'1'},{'Key':'cloud-bench-run','Value':'someone-else'}]}
        s=self.data(); s['instances']=[foreign]; s['fail_terminate']={'i-1234abcd':30}; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertNotEqual(r.returncode,0)
        self.assertIn('i-1234abcd',r.stderr+r.stdout)
        self.assertIn(foreign,self.data()['instances'])
        calls=[self.cli(c) for c in self.calls()]
        terminated=[c[c.index('--instance-ids')+1:] for c in calls if c[:2]==['ec2','terminate-instances']]
        self.assertEqual(len(terminated),3)
        self.assertFalse(any('i-deadbeef' in x for x in terminated))

    def test_signal_during_create_drains_and_cleans(self):
        for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
            with self.subTest(signal=sig):
                self.state.write_text(json.dumps({'instances':[],'groups':[],'volumes':[],'next_sg':1,'next_i':1,'next_vol':1,
                    'fail_terminate':{},'fail_sg_delete':{},'late_visibility':0,'remaining':0,'metric_fail':False}))
                gate=self.base/('gate-'+str(sig)); marker=self.base/('marker-'+str(sig))
                p=subprocess.Popen(self.command(),env=self.env(BENCH_FAKE_CREATE_GATE=str(gate),BENCH_FAKE_CREATE_MARKER=str(marker)),
                                   text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                try:
                    deadline=time.monotonic()+5
                    while not marker.exists() and time.monotonic()<deadline: time.sleep(.01)
                    self.assertTrue(marker.exists()); p.send_signal(sig); time.sleep(.05); p.send_signal(sig); gate.touch()
                    _,err=p.communicate(timeout=15); self.assertEqual(p.returncode,128+sig,err)
                    self.assertTrue(all(x['State']['Name']=='terminated' for x in self.data()['instances']))
                finally:
                    gate.touch()
                    if p.poll() is None: p.kill(); p.communicate()

    def test_four_parallel_runs_have_unique_ids_tokens_and_cleanup(self):
        types=('c7i.xlarge','c7a.xlarge','c7g.xlarge','m7i.xlarge')
        procs=[subprocess.Popen(self.command(typ),env=self.env(BENCH_FAKE_TYPE=typ,BENCH_FAKE_PLAN=typ),
            text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for typ in types]
        results=[p.communicate(timeout=45)+(p.returncode,) for p in procs]
        for typ,(out,err,code) in zip(types,results): self.assertEqual(code,0,f'{typ}: {err} {out}')
        dirs=list((self.base/'state').glob('aws-*'))
        self.assertEqual(len(dirs),4)
        inv=[json.loads((d/'invocation.json').read_text()) for d in dirs]
        self.assertEqual({x['plan'] for x in inv},set(types))
        self.assertEqual(len({x['run_id'] for x in inv}),4)
        created=[json.loads((d/'create-instance.json').read_text())['InstanceId'] for d in dirs]
        self.assertEqual(len(set(created)),4)
        tokens=[x['client_token'] for x in inv]
        self.assertEqual(len(set(tokens)),4)
        self.assertTrue(all(x['State']['Name']=='terminated' for x in self.data()['instances']))
        self.assertEqual(self.data()['groups'],[])


if __name__=='__main__': unittest.main()
