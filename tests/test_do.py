"""Safety tests for the DigitalOcean runner using a stateful fake doctl."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SIZES = ('s-4vcpu-8gb', 's-4vcpu-8gb-amd', 's-4vcpu-8gb-intel', 'c-4')
IDS = {'droplet': 123456789, 'key': 234567890, 'keep': 345678901}
TOKEN = 'do-token-test-secret'


class DigitalOceanRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / 'bin'; self.bin.mkdir()
        self.state = self.base / 'cloud.json'
        self.log = self.base / 'calls.jsonl'
        self._fake_doctl()
        for name in ('run-do.sh', 'run_do.py', 'runner_common.py', 'make-user-data.sh', 'bench.sh'):
            if (ROOT/name).is_file(): shutil.copy2(ROOT/name, self.base/name)
        (self.base/'run-do.sh').write_text('''#!/usr/bin/env python3
import importlib.util,os,sys,time,types
from pathlib import Path
p=Path(__file__).with_name('run_do.py'); spec=importlib.util.spec_from_file_location('run_do',p)
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
def sleep(n):
 with open(os.environ['BENCH_FAKE_SLEEP_LOG'],'a') as f: f.write(str(int(n))+'\\n')
m.time=types.SimpleNamespace(sleep=sleep,monotonic=time.monotonic)
if os.environ.get('BENCH_FAKE_TIMEOUT_CREATE') or os.environ.get('BENCH_FAKE_TIMEOUT_KEY_IMPORT'):
 real=m.ProcessRunner.process
 def short_create_timeout(self,command,**kwargs):
  if command[:3]==['doctl','--config',str(self.config)] and 'create' in command and 'droplet' in command: kwargs['timeout']=.5
  if command[:3]==['doctl','--config',str(self.config)] and command[command.index('compute')+1:command.index('compute')+3]==['ssh-key','import'] and os.environ.get('BENCH_FAKE_TIMEOUT_KEY_IMPORT'): kwargs['timeout']=.5
  return real(self,command,**kwargs)
 m.ProcessRunner.process=short_create_timeout
sys.exit(m.main())
'''); (self.base/'run-do.sh').chmod(0o755)
        if (self.base/'make-user-data.sh').exists():
            shutil.copy2(self.base/'make-user-data.sh', self.base/'make-user-data-real.sh')
            (self.base/'make-user-data.sh').write_text('''#!/usr/bin/env python3
import os,subprocess,sys
bad=sorted(k for k in os.environ if k.startswith(('DOCTL_','DIGITALOCEAN_','OS_','SCW_','OVH_')) or k=='HCLOUD_TOKEN')
with open(os.environ['BENCH_FAKE_CHILD_ENV_LOG'],'a') as f: f.write('generator:'+','.join(bad)+'\\n')
sys.exit(subprocess.call(['/bin/bash',str(__file__).replace('make-user-data.sh','make-user-data-real.sh'),*sys.argv[1:]]))
'''); (self.base/'make-user-data.sh').chmod(0o755)
        self._fake_collector()
        self.key = self.base/'sshkey'
        if not shutil.which('ssh-keygen'): self.skipTest('ssh-keygen required')
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(self.key)],check=True)
        self.real_ssh_keygen=shutil.which('ssh-keygen')
        (self.bin/'ssh-keygen').write_text('''#!/usr/bin/env python3
import os,subprocess,sys
bad=sorted(k for k in os.environ if k.startswith(('DOCTL_','DIGITALOCEAN_','OS_','SCW_','OVH_')) or k=='HCLOUD_TOKEN')
with open(os.environ['BENCH_FAKE_CHILD_ENV_LOG'],'a') as f: f.write('ssh-keygen:'+','.join(bad)+'\\n')
sys.exit(subprocess.call([%r,*sys.argv[1:]]))
''' % self.real_ssh_keygen); (self.bin/'ssh-keygen').chmod(0o755)
        self.state.write_text(json.dumps({'droplets': [], 'keys': [], 'tags': [], 'next_id': 123456789,
            'fail_delete': {}, 'pending': {}, 'fail_lists': 0, 'late_visibility': 0,
            'retain_delete': [], 'fail_key_import': False, 'fail_tag_create': False, 'fail_tags':False}))

    def _fake_doctl(self):
        # doctl v2.1.0 source shapes: commands/displayers/droplet.go:31-33 and
        # commands/displayers/key.go:31-33 return native SDK arrays; nil slices encode as null.
        # commands/droplets.go:815-885 has a separate --gpus inventory. do/pagination.go:27,
        # PaginateResp:48-106 motivates the 200-item fail-closed fixtures below.
        (self.bin/'doctl').write_text(r'''#!/usr/bin/env python3
import fcntl,hashlib,json,os,sys,time
from pathlib import Path
a=sys.argv[1:]
state=Path(os.environ['BENCH_FAKE_STATE'])
lock=open(str(state)+'.lock','w'); fcntl.flock(lock,fcntl.LOCK_EX)
s=json.loads(state.read_text())
with open(os.environ['BENCH_FAKE_LOG'],'a') as f: f.write(json.dumps(a)+'\n')
if not os.environ.get('DIGITALOCEAN_ACCESS_TOKEN'): sys.exit(89)
if [k for k in os.environ if k.startswith('DIGITALOCEAN_') and k!='DIGITALOCEAN_ACCESS_TOKEN'] or any(k.startswith('DOCTL_') for k in os.environ): sys.exit(83)
if any(k.startswith(('OS_','SCW_','OVH_')) or k=='HCLOUD_TOKEN' for k in os.environ): sys.exit(82)
if os.environ.get('DOCTL_CONFIG') or any(x==os.environ['DIGITALOCEAN_ACCESS_TOKEN'] for x in a): sys.exit(88)
if not a or a[0]!='--config': sys.exit(87)
config=Path(a[1]);
if not config.is_file() or config.read_text().strip()!='{}': sys.exit(86)
if a[2:6]!=['--context','default','--output','json']: sys.exit(85)
if '--interactive=false' not in a or '--http-retry-max' not in a: sys.exit(84)
args=[]; i=0
while i<len(a):
 if a[i]=='--config': i+=2
 elif a[i] in ('--context','--output','--http-retry-max'): i+=2
 elif a[i]=='--interactive=false': i+=1
 else: args.append(a[i]); i+=1
def save(): state.write_text(json.dumps(s))
def out(x): print(json.dumps(x))
def droplet(i): return next((x for x in s['droplets'] if str(x['id'])==str(i)),None)
if args[:3]==['compute','region','list']:
 out([{'slug':'fra1','available':not bool(os.environ.get('BENCH_FAKE_REGION_UNAVAILABLE')),'sizes':list(%r)}]); sys.exit(0)
if args[:3]==['compute','size','list']:
 rows=[]
 for slug in %r:
  if os.environ.get('BENCH_FAKE_WRONG_SIZE')==slug: continue
  rows.append({'slug':slug,'vcpus':3 if os.environ.get('BENCH_FAKE_BAD_VCPU')==slug else 4,
               'memory':8192,'disk':50 if slug=='c-4' else 160,
               'available':os.environ.get('BENCH_FAKE_UNAVAILABLE_SIZE')!=slug,'regions':['fra1']})
 if os.environ.get('BENCH_FAKE_TOO_MANY_SIZES'): rows=rows*60
 out(rows); sys.exit(0)
if args[:3]==['compute','image','get']:
 slug=args[3] if len(args)>3 else ''
 out([{'slug':slug,'distribution':os.environ.get('BENCH_FAKE_IMAGE_DIST','Ubuntu'),
       'public':os.environ.get('BENCH_FAKE_IMAGE_PUBLIC','true')=='true',
       'status':os.environ.get('BENCH_FAKE_IMAGE_STATUS','available'),
       'regions':['fra1'],'min_disk_size':10}]); sys.exit(0)
if args[:3]==['compute','droplet','list']:
 if os.environ.get('BENCH_FAKE_ERROR_WITH_TOKEN') and not s.get('reported_token_error'):
  s['reported_token_error']=True; save()
  print(json.dumps({'errors':[{'detail':'fixture diagnostic includes '+os.environ['DIGITALOCEAN_ACCESS_TOKEN']}]})); sys.exit(31)
 if s.get('fail_lists'):
  s['fail_lists']-=1; save(); sys.exit(31)
 pending=dict(s.get('pending',{}))
 for ident,polls in list(pending.items()):
  polls-=1
  if polls<=0:
   s['droplets']=[x for x in s['droplets'] if str(x['id'])!=ident]
   del s['pending'][ident]
  else: s['pending'][ident]=polls
 if pending: save()
 if s.get('late_visibility'):
  late=[x for x in s['droplets'] if any(tag.startswith('cloud-bench-run-') for tag in x['tags'])]
  if late:
   s['late_visibility']-=1; save(); rows=[x for x in s['droplets'] if x not in late]; out(rows or None); sys.exit(0)
 rows=s['droplets']
 rows=[x for x in rows if bool(x.get('gpu',False))==('--gpus' in args)]
 if '--tag-name' in args and not os.environ.get('BENCH_FAKE_IGNORE_TAG_FILTER'):
  tag=args[args.index('--tag-name')+1]; rows=[x for x in rows if tag in x['tags']]
 if os.environ.get('BENCH_FAKE_TOO_MANY_DROPLETS'): rows=[{'id':i+1000,'tags':['cloud-bench']} for i in range(200)]
 out(rows or None); sys.exit(0)
if args[:3]==['compute','droplet','create']:
 name=args[3]; size=args[args.index('--size')+1]
 tags=args[args.index('--tag-names')+1].split(',')
 key_id=int(args[args.index('--ssh-keys')+1])
 did=int(hashlib.sha256(name.encode()).hexdigest()[:8],16) if os.environ.get('BENCH_FAKE_UNIQUE_IDS') else int(os.environ.get('BENCH_FAKE_DROPLET_ID','123456789'))
 row={'id':did,'name':name,'tags':tags,'status':'new','region':{'slug':'fra1'},'size_slug':size,
      'image':{'slug':os.environ.get('BENCH_FAKE_IMAGE_SLUG','ubuntu-24-04-x64')},
      'features':[],'volume_ids':[],'networks':{'v4':[{'ip_address':'192.0.2.8','type':'public'}]}}
 s['droplets'].append(row); s['late_visibility']=int(os.environ.get('BENCH_FAKE_LATE_VISIBILITY','0')); save()
 if os.environ.get('BENCH_FAKE_POST_CREATE_LIST_FAILURES'):
  s['fail_lists']=int(os.environ['BENCH_FAKE_POST_CREATE_LIST_FAILURES']); save()
 for tag in tags:
  if tag not in [x['name'] for x in s['tags']]: s['tags'].append({'name':tag})
 save()
 if os.environ.get('BENCH_FAKE_FAIL_DROPLET_CREATE'): out([row]); sys.exit(44)
 if os.environ.get('BENCH_FAKE_CREATE_GATE'):
  Path(os.environ['BENCH_FAKE_CREATE_MARKER']).touch()
  while not Path(os.environ['BENCH_FAKE_CREATE_GATE']).exists(): time.sleep(.01)
 if os.environ.get('BENCH_FAKE_CREATE_NO_RESPONSE'):
  while True: time.sleep(.1)
 out([row]); sys.exit(0)
if args[:3]==['compute','droplet','get']:
 row=droplet(args[3]);
 if row:
  row=dict(row); row['status']='active'; out([row])
 else: out([])
 sys.exit(0)
if args[:3]==['compute','droplet','delete']:
 did=int(args[3]); failures=s.get('fail_delete',{}); n=failures.get(str(did),0)
 if n: failures[str(did)]=n-1; save(); sys.exit(41)
 if str(did) not in s.get('retain_delete',[]): s.setdefault('pending',{})[str(did)]=2; save()
 sys.exit(0)
if args[:3]==['compute','ssh-key','list']:
 ghost=s.get('ghost')
 if ghost and s['ghost_hidden']: s['ghost_hidden']-=1; save()
 elif ghost: s['keys'].append(ghost); s['ghost']=None; save()
 rows=s['keys']
 if os.environ.get('BENCH_FAKE_TOO_MANY_KEYS'): rows=[{'id':i+1000,'name':str(i)} for i in range(200)]
 out(rows or None); sys.exit(0)
if args[:3]==['compute','ssh-key','import']:
 name=args[3]; pub=Path(args[args.index('--public-key-file')+1]).read_text().strip()
 row={'id':s['next_id'],'name':name,'public_key':pub}; s['next_id']+=1; s['keys'].append(row); save()
 if os.environ.get('BENCH_FAKE_TIMEOUT_KEY_IMPORT'):
  while True: time.sleep(.1)
 out([row]); sys.exit(44 if os.environ.get('BENCH_FAKE_FAIL_KEY_IMPORT') else 0)
if args[:3]==['compute','ssh-key','delete']:
 kid=str(args[3]); n=s.get('fail_delete',{}).get(kid,0)
 if n: s['fail_delete'][kid]=n-1; save(); sys.exit(41)
 if os.environ.get('BENCH_FAKE_KEY_REAPPEARS') and not s.get('reappeared'):
  s['ghost']=next(x for x in s['keys'] if str(x['id'])==kid); s['ghost_hidden']=1; s['reappeared']=True
 s['keys']=[x for x in s['keys'] if str(x['id'])!=kid]; save(); sys.exit(0)
if args[:3]==['compute','tag','list']:
 if s.get('fail_tags'): sys.exit(32)
 rows=s['tags']
 if os.environ.get('BENCH_FAKE_TOO_MANY_TAGS'): rows=[{'name':str(i)} for i in range(200)]
 out(rows or None); sys.exit(0)
if args[:3]==['compute','tag','create']:
 name=args[3]
 if name not in [x['name'] for x in s['tags']]: s['tags'].append({'name':name})
 save(); out([{'name':name}]); sys.exit(44 if s.get('fail_tag_create') else 0)
if args[:3]==['compute','tag','delete']:
 name=args[3]; s['tags']=[x for x in s['tags'] if x['name']!=name]; save(); sys.exit(0)
sys.stderr.write('unexpected fake doctl '+repr(a)+'\\n'); sys.exit(90)
''' % (SIZES, SIZES))
        (self.bin/'doctl').chmod(0o755)

    def _fake_collector(self):
        (self.base/'collect.sh').write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
bad=sorted(k for k in os.environ if k.startswith(('DOCTL_','DIGITALOCEAN_','OS_','SCW_','OVH_')) or k=='HCLOUD_TOKEN')
with open(os.environ['BENCH_FAKE_CHILD_ENV_LOG'],'a') as f: f.write('collector:'+','.join(bad)+'\\n')
if bad: sys.exit(91)
if os.environ.get('BENCH_FAKE_COLLECT_FAIL'): sys.exit(9)
plan=os.environ['BENCH_FAKE_SIZE']; out=Path(sys.argv[-1]); run=out/'digitalocean'/plan/'fixture-run'; (run/'raw').mkdir(parents=True,exist_ok=True)
(run/'meta.json').write_text(json.dumps({'provider':'digitalocean','plan':plan,'region':'fra1','run_id':'fixture-run'}))
(run/'summary.json').write_text('[]'); known=Path(sys.argv[sys.argv.index('--known-hosts')+1]); known.parent.mkdir(parents=True,exist_ok=True); known.touch(); print(run)
'''); (self.base/'collect.sh').chmod(0o755)

    def env(self, size='s-4vcpu-8gb', **extra):
        e=dict(os.environ); e.update({'PATH':str(self.bin)+os.pathsep+e.get('PATH',''),'HOME':str(self.base),
            'BENCH_FAKE_STATE':str(self.state),'BENCH_FAKE_LOG':str(self.log),
            'BENCH_FAKE_SLEEP_LOG':str(self.base/'sleep.log'),
            'BENCH_FAKE_CHILD_ENV_LOG':str(self.base/'child-env.log'),'BENCH_FAKE_SIZE':size,
            'DIGITALOCEAN_ACCESS_TOKEN':TOKEN,'CLOUD_BENCH_SSH_KEY':str(self.key),
            'CLOUD_BENCH_KEEP_SERVERS':'','DOCTL_TRACE':'poison','OS_AUTH_URL':'poison','SCW_SECRET_KEY':'poison',
            'OVH_APPLICATION_SECRET':'poison','HCLOUD_TOKEN':'poison'})
        e.update(extra); return e

    def command(self,size='s-4vcpu-8gb',yes=True):
        cmd=[str(self.base/'run-do.sh'),'--size',size,'--region','fra1','--quick']
        if yes: cmd.append('--yes')
        cmd += ['--outdir',str(self.base/'runs'),'--state-dir',str(self.base/'state')]
        return cmd

    def invoke(self,size='s-4vcpu-8gb',yes=True,input_text=None,**envvars):
        return subprocess.run(self.command(size,yes),env=self.env(size,**envvars),input=input_text,
                              text=True,capture_output=True,timeout=30)

    def calls(self): return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
    def data(self): return json.loads(self.state.read_text())

    @staticmethod
    def cli(call):
        a=list(call)
        i=0
        while i<len(a):
            if a[i]=='--config': del a[i:i+2]
            elif a[i] in ('--context','--output','--http-retry-max'): del a[i:i+2]
            elif a[i]=='--interactive=false': del a[i]
            else: i+=1
        return a

    def test_missing_token_and_integer_keep_validation_fail_before_cli(self):
        r=self.invoke(DIGITALOCEAN_ACCESS_TOKEN=''); self.assertNotEqual(r.returncode,0); self.assertEqual(self.calls(),[])
        r=self.invoke(CLOUD_BENCH_KEEP_SERVERS='12 secret 34')
        self.assertNotEqual(r.returncode,0); self.assertIn('CLOUD_BENCH_KEEP_SERVERS',r.stderr)
        self.assertNotIn('12 secret 34',r.stderr+r.stdout); self.assertEqual(self.calls(),[])

    def test_json_error_detail_redacts_access_token(self):
        r=self.invoke(BENCH_FAKE_ERROR_WITH_TOKEN='1')
        self.assertNotEqual(r.returncode,0)
        self.assertNotIn(TOKEN,r.stderr+r.stdout)
        self.assertIn('[redacted]',r.stderr)
        self.assertNotIn(TOKEN,self.log.read_text())
        self.assertFalse(any(TOKEN in p.read_text(errors='ignore') for p in self.base.rglob('*') if p.is_file()))

    def test_preflight_rejects_unmarked_list_failure_and_pagination_cap(self):
        s=self.data(); s['droplets']=[{'id':IDS['keep'],'name':'legacy','tags':[],'status':'active'}]; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertNotEqual(r.returncode,0); self.assertEqual(len(self.data()['droplets']),1)
        self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':1,'fail_delete':{},'pending':{},'fail_lists':1,'late_visibility':0,'retain_delete':[]}))
        r=self.invoke(); self.assertNotEqual(r.returncode,0)
        self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':1,'fail_delete':{},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
        r=self.invoke(BENCH_FAKE_TOO_MANY_DROPLETS='1'); self.assertNotEqual(r.returncode,0)
        self.assertFalse(any(self.cli(c)[:3]==['compute','droplet','create'] for c in self.calls()))
        for setting in ('BENCH_FAKE_TOO_MANY_KEYS','BENCH_FAKE_TOO_MANY_TAGS'):
            with self.subTest(setting=setting):
                self.log.unlink(missing_ok=True)
                self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':1,
                    'fail_delete':{},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
                r=self.invoke(**{setting:'1'}); self.assertNotEqual(r.returncode,0)
                self.assertFalse(any(self.cli(c)[:3]==['compute','droplet','create'] for c in self.calls()))

    def test_preflight_and_cleanup_filter_exact_run_tag_only(self):
        stale={'id':987654321,'name':'other-benchmark','tags':['cloud-bench','cloud-bench-run-old'],
               'status':'active','region':{'slug':'nyc3'},'size_slug':'c-4','features':[],
               'volume_ids':[],'networks':{'v4':[]}}
        s=self.data(); s['droplets']=[stale]; self.state.write_text(json.dumps(s))
        r=self.invoke(BENCH_FAKE_IGNORE_TAG_FILTER='1'); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual([row['id'] for row in self.data()['droplets']],[stale['id']])
        cmds=[self.cli(c) for c in self.calls()]
        filtered=[c for c in cmds if c[:3]==['compute','droplet','list'] and '--tag-name' in c]
        self.assertTrue(filtered)
        self.assertTrue(all(c[c.index('--tag-name')+1].startswith('cloud-bench-run-') for c in filtered))
        deletes=[c for c in cmds if c[:3]==['compute','droplet','delete']]
        self.assertEqual(len(deletes),1); self.assertNotEqual(int(deletes[0][3]),stale['id'])

    def test_keep_list_can_preserve_unmarked_cpu_and_gpu_in_other_regions(self):
        cpu={'id':987654321,'name':'unmarked-cpu','tags':[],'status':'active','region':{'slug':'nyc3'},
             'size_slug':'c-4','features':[],'volume_ids':[],'networks':{'v4':[]}}
        gpu={'id':987654322,'name':'unmarked-gpu','tags':[],'status':'active','region':{'slug':'sfo3'},
             'size_slug':'gpu-1','features':[],'volume_ids':[],'networks':{'v4':[]},'gpu':True}
        state=self.data(); state['droplets']=[cpu,gpu]; self.state.write_text(json.dumps(state))
        refused=self.invoke(); self.assertNotEqual(refused.returncode,0)
        self.assertFalse(any(self.cli(c)[:3]==['compute','droplet','create'] for c in self.calls()))
        accepted=self.invoke(CLOUD_BENCH_KEEP_SERVERS=f"{cpu['id']},{gpu['id']}")
        self.assertEqual(accepted.returncode,0,accepted.stderr+accepted.stdout)
        self.assertEqual({row['id'] for row in self.data()['droplets']},{cpu['id'],gpu['id']})
        commands=[self.cli(c) for c in self.calls()]
        self.assertTrue(any(c[:3]==['compute','droplet','list'] and '--gpus' in c for c in commands))
        deletes=[c for c in commands if c[:3]==['compute','droplet','delete']]
        self.assertEqual(len(deletes),1)
        self.assertNotIn(str(cpu['id']),deletes[0]); self.assertNotIn(str(gpu['id']),deletes[0])

    def test_success_uses_explicit_image_size_tags_and_ephemeral_key_without_leaks(self):
        poison=('do-token-test-secret','scw-secret','ovh-secret','hcloud-token','wrong-cloud','wrong-config')
        r=self.invoke(DOCTL_CONFIG='wrong-config',DIGITALOCEAN_ACCESS_TOKEN=TOKEN,
            DOCTL_TRACE='poison-doctl',OS_CLOUD='wrong-cloud',SCW_SECRET_KEY='scw-secret',
            OVH_APPLICATION_SECRET='ovh-secret',HCLOUD_TOKEN='hcloud-token')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertTrue(all(x not in r.stdout+r.stderr for x in poison))
        calls=self.calls(); argv=json.dumps(calls)
        self.assertNotIn(TOKEN,argv); self.assertTrue(all(x not in argv for x in poison))
        commands=[self.cli(c) for c in calls]
        create=next(c for c in commands if c[:3]==['compute','droplet','create'])
        self.assertIn('--image',create); self.assertIn('ubuntu-24-04-x64',create)
        self.assertIn('--size',create); self.assertIn('s-4vcpu-8gb',create)
        self.assertIn('--tag-names',create); self.assertIn('--ssh-keys',create)
        self.assertIn('--enable-backups=false',create); self.assertIn('--enable-monitoring=false',create)
        self.assertIn('--enable-private-networking=false',create); self.assertIn('--enable-public-networking=true',create)
        self.assertEqual(self.data()['droplets'],[]); self.assertEqual(self.data()['keys'],[])
        self.assertEqual(self.data()['tags'],[{'name':'cloud-bench'}])
        self.assertTrue(any(c[:3]==['compute','ssh-key','delete'] for c in commands))
        self.assertTrue(any(c[:3]==['compute','tag','delete'] for c in commands))
        run=self.base/'runs/digitalocean/s-4vcpu-8gb/fixture-run'
        self.assertTrue((run/'meta.json').is_file())
        state_dir=next((self.base/'state').glob('do-*'))
        self.assertFalse(list(state_dir.glob('*.pem')))
        self.assertFalse((state_dir/'bootstrap-key').exists())
        self.assertTrue((state_dir/'bootstrap-key.pub').is_file())
        self.assertNotIn(TOKEN,' '.join(x.read_text(errors='ignore') for x in state_dir.rglob('*') if x.is_file()))
        child=(self.base/'child-env.log').read_text().splitlines()
        self.assertTrue({'collector:','generator:'}.issubset(set(child)))
        self.assertTrue(all(line.endswith(':') for line in child))

    def test_all_four_allowlisted_sizes_and_invalid_resources_fail_closed(self):
        for size in SIZES:
            self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':100,'fail_delete':{},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
            r=self.invoke(size); self.assertEqual(r.returncode,0,f'{size}: {r.stderr}')
            self.assertTrue((self.base/'runs'/'digitalocean'/size/'fixture-run'/'meta.json').is_file())
            invocation=next(json.loads(path.read_text()) for path in (self.base/'state').glob('do-*/invocation.json')
                            if json.loads(path.read_text())['plan']==size)
            expected_disk=50 if size=='c-4' else 160
            self.assertEqual(invocation['size']['disk'],expected_disk)
        cases=[('c-4',{'BENCH_FAKE_WRONG_SIZE':'c-4'}),
               ('s-4vcpu-8gb',{'BENCH_FAKE_UNAVAILABLE_SIZE':'s-4vcpu-8gb'}),
               ('s-4vcpu-8gb',{'BENCH_FAKE_IMAGE_DIST':'Fedora'}),
               ('s-4vcpu-8gb',{'BENCH_FAKE_IMAGE_PUBLIC':'false'}),
               ('s-4vcpu-8gb',{'BENCH_FAKE_IMAGE_STATUS':'deprecated'}),
               ('s-4vcpu-8gb',{'BENCH_FAKE_REGION_UNAVAILABLE':'1'})]
        for size,env in cases:
            with self.subTest(size=size,env=env):
                self.log.unlink(missing_ok=True)
                self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':100,'fail_delete':{},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
                r=self.invoke(size,**env); self.assertNotEqual(r.returncode,0)
                self.assertFalse(any(self.cli(c)[:3]==['compute','droplet','create'] for c in self.calls()))

    def test_cleanup_retries_failure_and_collector_failure(self):
        s=self.data(); s['fail_delete']={str(IDS['droplet']):1}; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        cmds=[self.cli(c) for c in self.calls()]
        self.assertEqual(sum(c[:3]==['compute','droplet','delete'] for c in cmds),2)
        self.assertEqual(self.data()['droplets'],[]); self.assertEqual(self.data()['keys'],[])

    def test_bootstrap_key_delete_retries_then_verifies_absence(self):
        s=self.data(); s['next_id']=234567890; s['fail_delete']={str(234567890):1}; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        cmds=[self.cli(c) for c in self.calls()]
        key_deletes=[c for c in cmds if c[:3]==['compute','ssh-key','delete']]
        self.assertEqual(len(key_deletes),2)
        self.assertTrue(all(c[3]=='234567890' for c in key_deletes))
        self.assertEqual(self.data()['keys'],[])
        self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':100,'fail_delete':{},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
        r=self.invoke(BENCH_FAKE_COLLECT_FAIL='1'); self.assertNotEqual(r.returncode,0)
        self.assertEqual(self.data()['droplets'],[]); self.assertEqual(self.data()['keys'],[])

    def test_bootstrap_key_listed_again_after_deletion_is_deleted_again(self):
        r=self.invoke(BENCH_FAKE_KEY_REAPPEARS='1'); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertIn('still listed after deletion',r.stderr)
        key_deletes=[c for c in map(self.cli,self.calls()) if c[:3]==['compute','ssh-key','delete']]
        self.assertEqual(len(key_deletes),2); self.assertEqual(self.data()['keys'],[])

    def test_late_create_recovery_and_leftover_reports_id(self):
        r=self.invoke(BENCH_FAKE_TIMEOUT_CREATE='1',BENCH_FAKE_CREATE_NO_RESPONSE='1',BENCH_FAKE_POST_CREATE_LIST_FAILURES='1',BENCH_FAKE_LATE_VISIBILITY='1')
        self.assertNotEqual(r.returncode,0); self.assertEqual(self.data()['droplets'],[])
        cmds=[self.cli(c) for c in self.calls()]
        self.assertTrue(any(c[:3]==['compute','droplet','delete'] for c in cmds))
        self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':100,
            'fail_delete':{str(IDS['droplet']):50},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
        r=self.invoke(); self.assertNotEqual(r.returncode,0); self.assertIn(str(IDS['droplet']),r.stdout+r.stderr)

    def test_ambiguous_empty_create_response_retries_list_and_deletes_late_droplet(self):
        r=self.invoke(BENCH_FAKE_TIMEOUT_CREATE='1',BENCH_FAKE_CREATE_NO_RESPONSE='1',
            BENCH_FAKE_POST_CREATE_LIST_FAILURES='1',BENCH_FAKE_LATE_VISIBILITY='1')
        self.assertNotEqual(r.returncode,0); self.assertIn('timed out',r.stderr)
        cmds=[self.cli(c) for c in self.calls()]
        self.assertTrue(any(c[:3]==['compute','droplet','delete'] for c in cmds))
        self.assertEqual(self.data()['droplets'],[]); self.assertEqual(self.data()['keys'],[])
        state_dir=next((self.base/'state').glob('do-*'))
        self.assertFalse((state_dir/'create-droplet.json').exists())
        self.assertTrue((state_dir/'deleted-ids').is_file())

    def test_verify_discovers_unknown_late_droplet_and_deletes_once(self):
        r=self.invoke(BENCH_FAKE_TIMEOUT_CREATE='1',BENCH_FAKE_CREATE_NO_RESPONSE='1',
            BENCH_FAKE_POST_CREATE_LIST_FAILURES='3')
        self.assertNotEqual(r.returncode,0)
        cmds=[self.cli(c) for c in self.calls()]
        deletes=[c for c in cmds if c[:3]==['compute','droplet','delete']]
        self.assertEqual(len(deletes),1); self.assertEqual(int(deletes[0][3]),IDS['droplet'])
        self.assertEqual(self.data()['droplets'],[])
        state_dir=next((self.base/'state').glob('do-*'))
        self.assertEqual(json.loads((state_dir/'remaining-droplet.json').read_text()),[])

    def test_ambiguous_empty_ssh_key_import_recovers_by_exact_run_name(self):
        r=self.invoke(BENCH_FAKE_TIMEOUT_KEY_IMPORT='1')
        self.assertNotEqual(r.returncode,0); self.assertIn('timed out',r.stderr)
        self.assertEqual(self.data()['keys'],[]); self.assertEqual(self.data()['droplets'],[])
        cmds=[self.cli(c) for c in self.calls()]
        imports=[c for c in cmds if c[:3]==['compute','ssh-key','import']]
        deletes=[c for c in cmds if c[:3]==['compute','ssh-key','delete']]
        self.assertEqual(len(imports),1); self.assertEqual(len(deletes),1)
        self.assertTrue(imports[0][3].startswith('cloud-bench-'))
        self.assertEqual(deletes[0][3],str(123456789))
        self.assertFalse(any(c[:3]==['compute','droplet','create'] for c in cmds))
        state_dir=next((self.base/'state').glob('do-*'))
        self.assertFalse((state_dir/'bootstrap-key').exists())

    def test_decline_and_eof_snapshot_late_droplet_without_delete_or_extra_wait(self):
        for answer in ('n\n',''):
            with self.subTest(answer=answer):
                self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':123456789,
                    'fail_delete':{},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
                (self.base/'sleep.log').unlink(missing_ok=True)
                r=self.invoke(yes=False,input_text=answer,BENCH_FAKE_TIMEOUT_CREATE='1',
                    BENCH_FAKE_CREATE_NO_RESPONSE='1',BENCH_FAKE_POST_CREATE_LIST_FAILURES='3')
                self.assertNotEqual(r.returncode,0)
                cmds=[self.cli(c) for c in self.calls()]
                self.assertFalse(any(c[:3]==['compute','droplet','delete'] for c in cmds))
                state_dir=max((self.base/'state').glob('do-*'),key=lambda p:p.stat().st_mtime)
                snapshot=json.loads((state_dir/'remaining-droplet.json').read_text())
                self.assertEqual([row['id'] for row in snapshot],[IDS['droplet']])
                self.assertIn(f'doctl compute droplet delete {IDS["droplet"]} --force',r.stderr)
                self.assertEqual((self.base/'sleep.log').read_text().splitlines(),['5','15'])

    def test_partial_key_import_and_tag_failure_cleanup(self):
        r=self.invoke(BENCH_FAKE_FAIL_KEY_IMPORT='1')
        self.assertNotEqual(r.returncode,0); self.assertEqual(self.data()['droplets'],[])
        self.assertEqual(self.data()['keys'],[])
        self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':100,'fail_delete':{},
            'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[],'fail_tags':True}))
        before=len(self.calls()); r=self.invoke(); self.assertNotEqual(r.returncode,0)
        self.assertFalse(any(self.cli(c)[:3]==['compute','ssh-key','import'] for c in self.calls()[before:]))

    def test_four_sizes_run_concurrently_with_unique_ids_and_state(self):
        procs=[subprocess.Popen(self.command(size),env=self.env(size,BENCH_FAKE_UNIQUE_IDS='1'),
                text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for size in SIZES]
        results=[p.communicate(timeout=45)+(p.returncode,) for p in procs]
        for size,(out,err,code) in zip(SIZES,results):
            self.assertEqual(code,0,f'{size}: {err} {out}')
            self.assertTrue((self.base/'runs'/'digitalocean'/size/'fixture-run'/'meta.json').is_file())
        dirs=list((self.base/'state').glob('do-*')); self.assertEqual(len(dirs),4)
        inv=[json.loads((d/'invocation.json').read_text()) for d in dirs]
        self.assertEqual({x['plan'] for x in inv},set(SIZES)); self.assertEqual(len({x['run_id'] for x in inv}),4)
        self.assertEqual(len({json.loads((d/'create-droplet.json').read_text())['id'] for d in dirs}),4)
        self.assertEqual(len({(d/'known_hosts').resolve() for d in dirs if (d/'known_hosts').is_file()}),4)
        self.assertEqual(len({(d/'bootstrap-key.pub').read_text() for d in dirs}),4)
        self.assertEqual(self.data()['droplets'],[]); self.assertEqual(self.data()['keys'],[])

    def test_signal_during_create_drains_and_cleans(self):
        for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
            with self.subTest(signal=sig):
                self.state.write_text(json.dumps({'droplets':[],'keys':[],'tags':[],'next_id':100,'fail_delete':{},'pending':{},'fail_lists':0,'late_visibility':0,'retain_delete':[]}))
                gate=self.base/('gate-'+str(sig)); marker=self.base/('marker-'+str(sig))
                env=self.env(BENCH_FAKE_CREATE_GATE=str(gate),BENCH_FAKE_CREATE_MARKER=str(marker))
                p=subprocess.Popen(self.command(),env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                try:
                    deadline=time.monotonic()+5
                    while not marker.exists() and time.monotonic()<deadline: time.sleep(.01)
                    self.assertTrue(marker.exists()); p.send_signal(sig); time.sleep(.1); p.send_signal(sig); gate.touch()
                    _,err=p.communicate(timeout=10); self.assertEqual(p.returncode,128+sig,err)
                    self.assertEqual(self.data()['droplets'],[]); self.assertEqual(self.data()['keys'],[])
                finally:
                    gate.touch()
                    if p.poll() is None: p.kill(); p.communicate()


if __name__=='__main__': unittest.main()
