"""Safety tests for the OVH OpenStack runner using a strict fake CLI."""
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
U = {
    'project': '11111111-1111-4111-8111-111111111111',
    'server': '22222222-2222-4222-8222-222222222222',
    'image': '55555555-5555-4555-8555-555555555555',
    'network': '66666666-6666-4666-8666-666666666666',
    'flavor': '77777777-7777-4777-8777-777777777777',
    'keep': '88888888-8888-4888-8888-888888888888',
}


class OVHRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / 'bin'; self.bin.mkdir()
        self.state = self.base / 'cloud.json'
        self.log = self.base / 'calls.jsonl'
        self._fake_openstack()
        for name in ('run-ovh.sh', 'run_ovh.py', 'runner_common.py', 'make-user-data.sh', 'bench.sh'):
            if (ROOT / name).exists(): shutil.copy2(ROOT / name, self.base / name)
        if (self.base/'make-user-data.sh').exists():
            shutil.copy2(self.base/'make-user-data.sh', self.base/'make-user-data-real.sh')
            (self.base/'make-user-data.sh').write_text('''#!/usr/bin/env python3
import os,subprocess,sys
bad=sorted(k for k in os.environ if k.startswith(('OS_','SCW_','OVH_')) or k=='HCLOUD_TOKEN')
with open(os.environ['BENCH_FAKE_CHILD_ENV_LOG'],'a') as f: f.write('generator:'+','.join(bad)+'\\n')
sys.exit(subprocess.call(['/bin/bash',str(__file__).replace('make-user-data.sh','make-user-data-real.sh'),*sys.argv[1:]]))
'''); (self.base/'make-user-data.sh').chmod(0o755)
        # Patch the wrapper's sleep proxy just as test_scw does; no lifecycle wait is real.
        (self.base / 'run-ovh.sh').write_text('''#!/usr/bin/env python3
import importlib.util, os, sys, time, types
from pathlib import Path
p=Path(__file__).with_name('run_ovh.py'); spec=importlib.util.spec_from_file_location('run_ovh',p)
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
def sleep(n):
 with open(os.environ['BENCH_FAKE_SLEEP_LOG'],'a') as f: f.write(str(int(n))+'\\n')
m.time=types.SimpleNamespace(sleep=sleep, monotonic=time.monotonic)
if os.environ.get('BENCH_FAKE_TIMEOUT_CREATE'):
 real=m.ProcessRunner.process
 def short_create_timeout(self, command, **kwargs):
  if command[:3]==['openstack','server','create']: kwargs['timeout']=.5
  return real(self,command,**kwargs)
 m.ProcessRunner.process=short_create_timeout
sys.exit(m.main())
''')
        (self.base/'run-ovh.sh').chmod(0o755)
        self._fake_collector()
        self.key = self.base / 'sshkey'
        if not shutil.which('ssh-keygen'): self.skipTest('ssh-keygen required')
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(self.key)],check=True)
        real_ssh_keygen=shutil.which('ssh-keygen')
        (self.bin/'ssh-keygen').write_text('''#!/usr/bin/env python3
import os,subprocess,sys
bad=sorted(k for k in os.environ if k.startswith(('OS_','SCW_','OVH_')) or k=='HCLOUD_TOKEN')
with open(os.environ['BENCH_FAKE_CHILD_ENV_LOG'],'a') as f: f.write('ssh-keygen:'+','.join(bad)+'\\n')
sys.exit(subprocess.call([%r,*sys.argv[1:]]))
''' % real_ssh_keygen); (self.bin/'ssh-keygen').chmod(0o755)
        self.state.write_text(json.dumps({'servers': [], 'fail_delete': 0, 'retain_delete': False,
                                         'delete_pending': 0, 'fail_lists': 0, 'fail_once_after_create':False}))

    def _fake_openstack(self):
        (self.bin / 'openstack').write_text(r'''#!/usr/bin/env python3
import json,os,sys
import fcntl
import hashlib
from pathlib import Path
a=sys.argv[1:]; p=Path(os.environ['BENCH_FAKE_STATE']); lock=open(str(p)+'.lock','w'); fcntl.flock(lock,fcntl.LOCK_EX); s=json.loads(p.read_text())
with open(os.environ['BENCH_FAKE_LOG'],'a') as f: f.write(json.dumps(a)+'\n')
def save(): p.write_text(json.dumps(s))
def out(x): print(json.dumps(x))
# Ignore OpenStack global flags and formatter selection, but require a valid auth context.
if os.environ.get('OS_AUTH_URL')!='https://auth.cloud.ovh.net/v3' or os.environ.get('OS_IDENTITY_API_VERSION')!='3': sys.exit(89)
allowed={'OS_AUTH_URL','OS_USERNAME','OS_PASSWORD','OS_USER_DOMAIN_NAME','OS_PROJECT_ID','OS_PROJECT_NAME','OS_PROJECT_DOMAIN_NAME','OS_AUTH_TYPE','OS_IDENTITY_API_VERSION','OS_REGION_NAME','OS_INTERFACE','OS_COMPUTE_API_VERSION','OS_CLIENT_CONFIG_FILE','OS_CLIENT_SECURE_FILE','OS_CLOUD'}
if set(k for k in os.environ if k.startswith('OS_'))-allowed: sys.exit(87)
if os.environ.get('ALL_PROJECTS') or os.environ.get('OS_CLOUD')!='envvars': sys.exit(86)
if os.environ.get('OS_CLIENT_CONFIG_FILE')!=os.environ.get('OS_CLIENT_SECURE_FILE'): sys.exit(85)
cfg=Path(os.environ['OS_CLIENT_CONFIG_FILE'])
if not cfg.is_file() or json.loads(cfg.read_text())!={'clouds':{}}: sys.exit(84)
if '--all-projects' in a or any('password' in x.lower() for x in a): sys.exit(88)
cmd=[x for x in a if x not in ('-f','json','--long','--no-name-lookup','--public','--external','--status','active')]
if cmd[:2]==['server','list']:
 if s.get('fail_lists') or (s.get('fail_once_after_create') and s['servers']):
  if s.get('fail_lists'): s['fail_lists']-=1
  if s.get('fail_once_after_create') and s['servers']: s['fail_once_after_create']=False
  save()
  sys.exit(31)
 hidden=[]
 if s.get('visibility_delay'):
  hidden=[row['id'] for row in s['servers'] if row['properties'].get('cloud-bench-run')]
  if hidden:
   s['visibility_delay']-=1; save()
 if s.get('delete_pending'):
  s['delete_pending']-=1
  if not s['delete_pending']: s['servers']=[x for x in s['servers'] if x['id']!=s.get('delete_id')]
  save()
 pending=dict(s.get('pending_deletes',{}))
 for ident,polls in list(pending.items()):
  polls-=1
  if polls<=0:
   s['servers']=[x for x in s['servers'] if x['id']!=ident]
   del s['pending_deletes'][ident]
  else: s['pending_deletes'][ident]=polls
 if pending: save()
 out([{'ID':x['id'],'Name':x['name'],'Properties':x['properties']} for x in s['servers'] if x['id'] not in hidden]); sys.exit(0)
if cmd[:2]==['image','list']:
 rows=[] if os.environ.get('BENCH_FAKE_NO_IMAGE') else [{'ID':os.environ.get('BENCH_FAKE_IMAGE', '%s'),'Name':os.environ.get('BENCH_FAKE_IMAGE_NAME','Ubuntu 24.04')}]
 if os.environ.get('BENCH_FAKE_AMBIGUOUS_IMAGE'): rows.append({'ID':'99999999-9999-4999-8999-999999999999','Name':'Ubuntu 24.04'})
 out(rows); sys.exit(0)
if cmd[:2]==['image','show']:
 out({'id':cmd[2],'name':os.environ.get('BENCH_FAKE_IMAGE_NAME','Ubuntu 24.04'),'status':os.environ.get('BENCH_FAKE_IMAGE_STATUS','active'),'visibility':os.environ.get('BENCH_FAKE_IMAGE_VISIBILITY','public'),'min_disk':10}); sys.exit(0)
if cmd[:2]==['network','list']:
 out([] if os.environ.get('BENCH_FAKE_NO_NETWORK') else [{'ID':'%s','Name':os.environ.get('BENCH_FAKE_NETWORK_NAME','Ext-Net')}]); sys.exit(0)
if cmd[:2]==['network','show']:
 out({'id':cmd[2],'name':os.environ.get('BENCH_FAKE_NETWORK_NAME','Ext-Net'),'status':'ACTIVE','router:external':True}); sys.exit(0)
if cmd[:2]==['flavor','list']:
 out([{'ID':'%s','Name':os.environ.get('BENCH_FAKE_FLAVOR_NAME',os.environ.get('BENCH_FAKE_FLAVOR','c3-8'))}]); sys.exit(0)
if cmd[:2]==['flavor','show']:
 out({'id':cmd[2],'name':os.environ.get('BENCH_FAKE_FLAVOR_NAME',os.environ.get('BENCH_FAKE_FLAVOR','c3-8')),'vcpus':4,'ram':8192 if os.environ.get('BENCH_FAKE_FLAVOR','c3-8')!='b3-16' else 16384,'disk':100}); sys.exit(0)
if cmd[:2]==['server','create']:
 name=cmd[-1]; props={}
 for i,x in enumerate(a[:-1]):
  if x=='--property' and '=' in a[i+1]:
   k,v=a[i+1].split('=',1); props[k]=v
 ident='%s'
 if os.environ.get('BENCH_FAKE_UNIQUE_IDS'):
  digest=hashlib.sha256(name.encode()).hexdigest()[:32]
  ident=str(__import__('uuid').UUID(digest))
 row={'id':ident,'name':name,'properties':props}
 s['servers'].append(row); save()
 if os.environ.get('BENCH_FAKE_POST_CREATE_LIST_FAILURES'):
  s['fail_lists']=int(os.environ['BENCH_FAKE_POST_CREATE_LIST_FAILURES'])
 if os.environ.get('BENCH_FAKE_VISIBILITY_DELAY'):
  s['visibility_delay']=int(os.environ['BENCH_FAKE_VISIBILITY_DELAY'])
 save()
 if os.environ.get('BENCH_FAKE_CREATE_GATE'):
  Path(os.environ['BENCH_FAKE_CREATE_MARKER']).touch()
  import time
  while not Path(os.environ['BENCH_FAKE_CREATE_GATE']).exists(): time.sleep(.01)
 if os.environ.get('BENCH_FAKE_CREATE_NO_RESPONSE'):
  import time
  while True: time.sleep(.1)
 out({'id':row['id'],'status':'BUILD'}); sys.exit(44 if os.environ.get('BENCH_FAKE_FAIL_CREATE') else 0)
if cmd[:2]==['server','show']:
 row=next(x for x in s['servers'] if x['id']==cmd[2])
 if os.environ.get('BENCH_FAKE_SERVER_ERROR'): out({'id':row['id'],'status':'ERROR','properties':row['properties'],'fault':{'code':500,'message':os.environ['BENCH_FAKE_SERVER_ERROR']}}); sys.exit(0)
 out({'id':row['id'],'status':'ACTIVE','properties':row['properties'],'addresses':{'Ext-Net':['192.0.2.1']},'volumes_attached':[]}); sys.exit(0)
if cmd[:2]==['server','delete']:
 if s.get('fail_delete'):
  s['fail_delete']-=1; save(); sys.exit(41)
 if not s.get('retain_delete'):
  s.setdefault('pending_deletes',{})[cmd[2]]=2; save()
 sys.exit(0)
sys.stderr.write('unexpected fake openstack command '+repr(a)+'\\n'); sys.exit(90)
''' % (U['image'], U['network'], U['flavor'], U['server']))
        (self.bin / 'openstack').chmod(0o755)

    def _fake_collector(self):
        (self.base / 'collect.sh').write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
bad=sorted(k for k in os.environ if k.startswith(('OS_','SCW_','OVH_')) or k=='HCLOUD_TOKEN')
with open(os.environ['BENCH_FAKE_CHILD_ENV_LOG'],'a') as f: f.write('collector:'+','.join(bad)+'\\n')
if bad: sys.exit(91)
if os.environ.get('BENCH_FAKE_COLLECT_FAIL'): sys.exit(9)
known=sys.argv[2]; out=Path(sys.argv[4]); plan=os.environ.get('BENCH_FAKE_FLAVOR','c3-8'); run=out/'ovhcloud'/plan/'fixture-run'; (run/'raw').mkdir(parents=True,exist_ok=True)
(run/'meta.json').write_text(json.dumps({'provider':'ovhcloud','plan':plan,'region':'de1','run_id':'fixture-run'}))
(run/'summary.json').write_text('[]'); Path(known).parent.mkdir(parents=True,exist_ok=True); Path(known).touch(); print(run)
'''); (self.base / 'collect.sh').chmod(0o755)

    def env(self, **extra):
        e=dict(os.environ); e.update({'PATH':str(self.bin)+os.pathsep+e.get('PATH',''), 'HOME':str(self.base),
          'BENCH_FAKE_STATE':str(self.state),'BENCH_FAKE_LOG':str(self.log),'BENCH_FAKE_SLEEP_LOG':str(self.base/'sleep.log'),
          'BENCH_FAKE_CHILD_ENV_LOG':str(self.base/'child-env.log'),
          'OS_AUTH_URL':'https://auth.cloud.ovh.net/v3','OS_USERNAME':'fixture-user','OS_PASSWORD':'fixture-secret',
          'OS_USER_DOMAIN_NAME':'Default','OS_PROJECT_ID':U['project'],'OS_REGION_NAME':'DE1',
          'OS_IDENTITY_API_VERSION':'3','OS_AUTH_TYPE':'v3password','OS_INTERFACE':'public',
          'CLOUD_BENCH_SSH_KEY':str(self.key),'CLOUD_BENCH_KEEP_SERVERS':''})
        e.update(extra); return e

    def invoke(self, flavor='c3-8', image_id=None, yes=True, input_text=None, **envvars):
        command=[str(self.base/'run-ovh.sh'),'--flavor',flavor,'--region','DE1','--yes','--quick']
        if not yes: command.remove('--yes')
        if image_id: command.extend(['--image-id',image_id])
        command.extend(['--outdir',str(self.base/'runs'),'--state-dir',str(self.base/'state')])
        envvars['BENCH_FAKE_FLAVOR']=flavor
        return subprocess.run(command,env=self.env(**envvars),input=input_text,text=True,capture_output=True,timeout=30)

    def calls(self): return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
    def data(self): return json.loads(self.state.read_text())
    @staticmethod
    def command(c): return [x for x in c if x not in ('-f','json')]

    def test_missing_each_required_auth_variable_fails_before_cli(self):
        for k in ('OS_AUTH_URL','OS_USERNAME','OS_PASSWORD','OS_USER_DOMAIN_NAME'):
            with self.subTest(k=k):
                self.log.unlink(missing_ok=True); r=self.invoke(**{k:''})
                self.assertNotEqual(r.returncode,0); self.assertEqual(self.calls(),[])

    def test_project_id_or_name_is_required(self):
        r=self.invoke(OS_PROJECT_ID='',OS_PROJECT_NAME='',OS_TENANT_ID='',OS_TENANT_NAME='')
        self.assertNotEqual(r.returncode,0); self.assertEqual(self.calls(),[])

    def test_project_uuid_and_name_domain_forms_are_accepted(self):
        for values in ({'OS_PROJECT_ID':'','OS_TENANT_ID':U['project']},
                       {'OS_PROJECT_ID':'','OS_PROJECT_NAME':'fixture-project','OS_PROJECT_DOMAIN_NAME':'Default'}):
            with self.subTest(values=values):
                self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':False,'delete_pending':0,'fail_lists':0}))
                r=self.invoke(**values); self.assertEqual(r.returncode,0,r.stderr+r.stdout)

    def test_malformed_keep_uuid_is_rejected_without_echo(self):
        r=self.invoke(CLOUD_BENCH_KEEP_SERVERS='sensitive-not-a-uuid')
        self.assertNotEqual(r.returncode,0); self.assertIn('CLOUD_BENCH_KEEP_SERVERS',r.stderr)
        self.assertNotIn('sensitive-not-a-uuid',r.stdout+r.stderr); self.assertEqual(self.calls(),[])

    def test_error_state_reports_fault_message_and_cleans_server(self):
        r=self.invoke(BENCH_FAKE_SERVER_ERROR='No valid host was found.')
        self.assertNotEqual(r.returncode,0)
        self.assertIn('entered ERROR state: No valid host was found.',r.stderr)
        self.assertEqual(self.data()['servers'],[])

    def test_preflight_rejects_unmarked_and_failed_inventory(self):
        s=self.data(); s['servers']=[{'id':U['keep'],'name':'legacy','properties':{}}]; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertNotEqual(r.returncode,0); self.assertEqual(len(self.data()['servers']),1)
        s=self.data(); s['servers']=[]; s['fail_lists']=1; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertNotEqual(r.returncode,0); self.assertFalse(any(self.command(c)[:2]==['server','create'] for c in self.calls()))

    def test_success_uses_verified_ubuntu_extnet_and_cleans_server(self):
        poison=('scw-secret-sentinel','ovh-secret-sentinel','hetzner-token-sentinel','openstack-cloud-sentinel','config-file-sentinel','secure-file-sentinel','compute-endpoint-sentinel')
        r=self.invoke(SCW_SECRET_KEY=poison[0],OVH_APPLICATION_SECRET=poison[1],HCLOUD_TOKEN=poison[2],
                      OS_CLOUD=poison[3],OS_CLIENT_CONFIG_FILE=poison[4],OS_CLIENT_SECURE_FILE=poison[5],
                      OS_COMPUTE_ENDPOINT_OVERRIDE=poison[6],ALL_PROJECTS='1')
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertTrue(all(secret not in r.stdout+r.stderr for secret in poison))
        calls=self.calls(); serialized=json.dumps(calls)
        self.assertNotIn('fixture-secret',serialized)
        self.assertTrue(any(self.command(c)[:2]==['image','show'] for c in calls))
        self.assertTrue(any(self.command(c)[:2]==['network','show'] for c in calls))
        create=next(self.command(c) for c in calls if self.command(c)[:2]==['server','create'])
        self.assertIn('--image',create); self.assertIn(U['image'],create); self.assertIn(U['network'],create)
        self.assertIn('--flavor',create); self.assertIn(U['flavor'],create)
        self.assertIn('--property',create); self.assertIn('cloud-bench=1',create)
        self.assertIn('cloud-bench-run='+json.loads(next((self.base/'state').glob('ovh-*/invocation.json')).read_text())['run_id'],create)
        self.assertNotIn('--key-name',create); self.assertNotIn('--volume',create)
        self.assertEqual(self.data()['servers'],[])
        self.assertTrue(any(self.command(c)[:2]==['server','delete'] for c in calls))
        run=self.base/'runs/ovhcloud/c3-8/fixture-run'
        self.assertTrue(run.is_dir()); self.assertEqual(json.loads((run/'meta.json').read_text())['host_metrics'],'unavailable')
        state_dir=next((self.base/'state').glob('ovh-*'))
        create_record=json.loads((state_dir/'create-server.json').read_text())
        self.assertEqual(set(create_record),{'id','name','properties'})
        self.assertNotIn(U['project'],(state_dir/'create-server.json').read_text())
        for path in state_dir.rglob('*'):
            if path.is_file():
                content=path.read_text()
                for secret in poison: self.assertNotIn(secret,content)
        user_data=json.loads((state_dir/'user-data.yaml').read_text().split('\n',1)[1])
        self.assertFalse(user_data['disable_root']); self.assertFalse(user_data['ssh_pwauth'])
        self.assertEqual(user_data['users'][0]['name'],'root')
        self.assertEqual(user_data['users'][0]['ssh_authorized_keys'][0],
                         ' '.join(self.key.with_suffix('.pub').read_text().split()[:2]))
        self.assertNotIn('passwd',user_data); self.assertNotIn('password',user_data)
        root_ssh=next(row for row in user_data['write_files'] if row['path']=='/etc/ssh/sshd_config.d/00-cloud-bench.conf')
        self.assertIn('PasswordAuthentication no',root_ssh['content'])
        self.assertIn('PermitRootLogin prohibit-password',root_ssh['content'])
        child_log=(self.base/'child-env.log').read_text().splitlines()
        self.assertTrue({'generator:', 'collector:'}.issubset(set(child_log)))
        self.assertTrue(all(line.endswith(':') for line in child_log))
        delete_at=next(i for i,c in enumerate(calls) if self.command(c)[:2]==['server','delete'])
        later_lists=[c for c in calls[delete_at+1:] if self.command(c)[:2]==['server','list']]
        self.assertGreaterEqual(len(later_lists),2)

    def test_explicit_image_id_skips_image_list_but_verifies_image(self):
        r=self.invoke(image_id=U['image']); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        calls=self.calls(); commands=[self.command(c) for c in calls]
        self.assertFalse(any(c[:2]==['image','list'] for c in commands))
        self.assertTrue(any(c[:2]==['image','show'] and U['image'] in c for c in commands))

    def test_keep_list_preserves_kept_and_other_benchmark_servers(self):
        s=self.data(); other='99999999-9999-4999-8999-999999999999'
        s['servers']=[{'id':U['keep'],'name':'legacy','properties':{}},
                      {'id':other,'name':'other-run','properties':{'cloud-bench':'1','cloud-bench-run':'another-run'}}]
        self.state.write_text(json.dumps(s))
        r=self.invoke(CLOUD_BENCH_KEEP_SERVERS=U['keep']); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        self.assertEqual({x['id'] for x in self.data()['servers']},{U['keep'],other})
        deletes=[self.command(c) for c in self.calls() if self.command(c)[:2]==['server','delete']]
        self.assertEqual(len(deletes),1); self.assertNotIn(U['keep'],deletes[0]); self.assertNotIn(other,deletes[0])

    def test_all_three_supported_flavors(self):
        for flavor in ('d2-8','c3-8','b3-16'):
            with self.subTest(flavor=flavor):
                self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':False,'delete_pending':0,'fail_lists':0,'fail_once_after_create':False}))
                r=self.invoke(flavor=flavor,BENCH_FAKE_FLAVOR=flavor)
                self.assertEqual(r.returncode,0,r.stderr+r.stdout)
                create=next(self.command(c) for c in self.calls() if self.command(c)[:2]==['server','create'])
                self.assertEqual(json.loads((self.base/'runs'/'ovhcloud'/flavor/'fixture-run'/'meta.json').read_text())['plan'],flavor)

    def test_three_flavors_can_run_concurrently_without_interference(self):
        flavors=('d2-8','c3-8','b3-16')
        command=lambda flavor:[str(self.base/'run-ovh.sh'),'--flavor',flavor,'--region','DE1','--yes','--quick',
                               '--outdir',str(self.base/'runs'),'--state-dir',str(self.base/'state')]
        processes=[]
        for flavor in flavors:
            processes.append(subprocess.Popen(command(flavor),env=self.env(BENCH_FAKE_FLAVOR=flavor,
                BENCH_FAKE_UNIQUE_IDS='1'),text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE))
        outcomes=[process.communicate(timeout=40)+(process.returncode,) for process in processes]
        for flavor,(stdout,stderr,code) in zip(flavors,outcomes):
            self.assertEqual(code,0,f'{flavor}: {stderr}\n{stdout}')
            run=self.base/'runs'/'ovhcloud'/flavor/'fixture-run'
            self.assertTrue((run/'meta.json').is_file())
            self.assertEqual(json.loads((run/'meta.json').read_text())['plan'],flavor)
        state_dirs=list((self.base/'state').glob('ovh-*'))
        self.assertEqual(len(state_dirs),3)
        invocations=[json.loads((path/'invocation.json').read_text()) for path in state_dirs]
        self.assertEqual({row['plan'] for row in invocations},set(flavors))
        self.assertEqual(len({row['run_id'] for row in invocations}),3)
        self.assertEqual(len({json.loads((path/'create-server.json').read_text())['id'] for path in state_dirs}),3)
        self.assertTrue(all((path/'known_hosts').is_file() for path in state_dirs))
        self.assertEqual(self.data()['servers'],[])
        creates={self.command(call)[self.command(call).index('--user-data')-1]
                 for call in self.calls() if self.command(call)[:2]==['server','create']}
        deleted={self.command(call)[2] for call in self.calls() if self.command(call)[:2]==['server','delete']}
        self.assertEqual(len(creates),3)
        self.assertEqual(deleted,{json.loads((path/'create-server.json').read_text())['id'] for path in state_dirs})

    def test_image_and_flavor_validation_fail_closed(self):
        for setting,val in [('BENCH_FAKE_IMAGE_NAME','Ubuntu 26.04'),('BENCH_FAKE_IMAGE_VISIBILITY','private'),
                            ('BENCH_FAKE_IMAGE_STATUS','inactive'),('BENCH_FAKE_FLAVOR_NAME','wrong-plan')]:
            with self.subTest(setting=setting):
                self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':False,'delete_pending':0,'fail_lists':0}))
                r=self.invoke(**{setting:val}); self.assertNotEqual(r.returncode,0)
                self.assertFalse(any(self.command(c)[:2]==['server','create'] for c in self.calls()))

    def test_missing_or_ambiguous_image_and_missing_public_network_fail_closed(self):
        for setting in ('BENCH_FAKE_NO_IMAGE','BENCH_FAKE_AMBIGUOUS_IMAGE','BENCH_FAKE_NO_NETWORK'):
            with self.subTest(setting=setting):
                self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':False,'delete_pending':0,'fail_lists':0}))
                r=self.invoke(**{setting:'1'}); self.assertNotEqual(r.returncode,0)
                self.assertFalse(any(self.command(c)[:2]==['server','create'] for c in self.calls()))

    def test_create_and_collector_failure_still_cleanup(self):
        for extra in ({'BENCH_FAKE_FAIL_CREATE':'1'},{'BENCH_FAKE_COLLECT_FAIL':'1'}):
            self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':False,'delete_pending':0,'fail_lists':0}))
            r=self.invoke(**extra); self.assertNotEqual(r.returncode,0); self.assertEqual(self.data()['servers'],[])

    def test_delete_retries_and_leftover_is_reported(self):
        s=self.data(); s['fail_delete']=1; self.state.write_text(json.dumps(s))
        r=self.invoke(); self.assertEqual(r.returncode,0,r.stderr+r.stdout)
        deletes=[c for c in self.calls() if self.command(c)[:2]==['server','delete']]
        self.assertEqual(len(deletes),2)
        self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':True,'delete_pending':0,'fail_lists':0}))
        r=self.invoke(); self.assertNotEqual(r.returncode,0); self.assertIn(U['server'],r.stdout+r.stderr)

    def test_empty_create_timeout_retries_discovery_until_late_server_is_deleted(self):
        r=self.invoke(BENCH_FAKE_TIMEOUT_CREATE='1',BENCH_FAKE_CREATE_NO_RESPONSE='1',
                      BENCH_FAKE_POST_CREATE_LIST_FAILURES='1',BENCH_FAKE_VISIBILITY_DELAY='1')
        self.assertNotEqual(r.returncode,0)
        self.assertIn('timed out',r.stderr)
        calls=self.calls(); commands=[self.command(c) for c in calls]
        create_i=next(i for i,c in enumerate(commands) if c[:2]==['server','create'])
        later_lists=[c for c in commands[create_i+1:] if c[:2]==['server','list']]
        self.assertGreaterEqual(len(later_lists),4)
        deletes=[c for c in commands if c[:2]==['server','delete']]
        self.assertEqual(len(deletes),1)
        self.assertEqual(deletes[0][2],U['server'])
        self.assertEqual(self.data()['servers'],[])
        state_dir=next((self.base/'state').glob('ovh-*'))
        self.assertFalse((state_dir/'create-server.json').exists())
        self.assertIn('no servers remain marked cloud-bench-run',r.stderr)

    def test_verify_late_discovery_deletes_unknown_id_with_bounded_attempts(self):
        r=self.invoke(BENCH_FAKE_TIMEOUT_CREATE='1',BENCH_FAKE_CREATE_NO_RESPONSE='1',
                      BENCH_FAKE_POST_CREATE_LIST_FAILURES='3')
        self.assertNotEqual(r.returncode,0)
        commands=[self.command(c) for c in self.calls()]
        deletes=[c for c in commands if c[:2]==['server','delete']]
        self.assertEqual([c[2] for c in deletes],[U['server']])
        self.assertEqual(self.data()['servers'],[])
        state_dir=next((self.base/'state').glob('ovh-*'))
        remaining=json.loads((state_dir/'remaining-servers.json').read_text())
        self.assertEqual(remaining,[])

    def test_decline_and_eof_snapshot_late_server_without_deleting_or_waiting(self):
        for answer in ('n\n',''):
            with self.subTest(answer=answer):
                self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':False,
                    'delete_pending':0,'fail_lists':0,'fail_once_after_create':False}))
                (self.base/'sleep.log').unlink(missing_ok=True)
                r=self.invoke(yes=False,input_text=answer,BENCH_FAKE_TIMEOUT_CREATE='1',
                    BENCH_FAKE_CREATE_NO_RESPONSE='1',BENCH_FAKE_POST_CREATE_LIST_FAILURES='3')
                self.assertNotEqual(r.returncode,0)
                calls=[self.command(c) for c in self.calls()]
                self.assertFalse(any(c[:2]==['server','delete'] for c in calls))
                state_dir=max((self.base/'state').glob('ovh-*'),key=lambda p:p.stat().st_mtime)
                snapshot=json.loads((state_dir/'remaining-servers.json').read_text())
                self.assertEqual([row['id'] for row in snapshot],[U['server']])
                self.assertIn(f'openstack server delete {U["server"]}',r.stderr)
                self.assertIn(U['server'],r.stderr)
                self.assertEqual((self.base/'sleep.log').read_text().splitlines(),['5','15'])

    def test_hup_int_term_during_create_drain_and_recover_recorded_id(self):
        for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
            with self.subTest(signal=sig):
                self.state.write_text(json.dumps({'servers':[],'fail_delete':0,'retain_delete':False,'delete_pending':0,
                                                  'fail_lists':0,'fail_once_after_create':sig==signal.SIGHUP}))
                marker=self.base/('create-'+str(sig)+'.marker'); gate=self.base/('create-'+str(sig)+'.gate')
                marker.unlink(missing_ok=True); gate.unlink(missing_ok=True)
                proc=subprocess.Popen([str(self.base/'run-ovh.sh'),'--flavor','c3-8','--region','DE1','--yes','--quick',
                  '--outdir',str(self.base/'runs'),'--state-dir',str(self.base/'state')],env=self.env(
                  BENCH_FAKE_CREATE_GATE=str(gate),BENCH_FAKE_CREATE_MARKER=str(marker)),text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                try:
                    deadline=time.monotonic()+5
                    while not marker.exists() and time.monotonic()<deadline: time.sleep(.01)
                    self.assertTrue(marker.exists()); proc.send_signal(sig); time.sleep(.1); proc.send_signal(sig)
                    gate.touch(); _,err=proc.communicate(timeout=10)
                    self.assertEqual(proc.returncode,128+sig,err); self.assertEqual(self.data()['servers'],[])
                    if sig==signal.SIGHUP: self.assertIn('Cannot discover servers',err)
                    state_dirs=list((self.base/'state').glob('ovh-*'))
                    latest=max(state_dirs,key=lambda x:x.stat().st_mtime)
                    self.assertEqual(json.loads((latest/'create-server.json').read_text())['id'],U['server'])
                finally:
                    gate.touch()
                    if proc.poll() is None: proc.kill(); proc.communicate()


class VerificationTests(unittest.TestCase):
    def setUp(self):
        from run_ovh import Runner
        from types import SimpleNamespace
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runner = Runner(SimpleNamespace(yes=True), ROOT, {}, [])
        self.runner.state = Path(self.tmp.name)
        self.runner.log = Mock()
        self.runner.api = Mock(side_effect=RuntimeError('delete unavailable'))

    def test_late_server_gets_only_three_delete_attempts(self):
        runner = self.runner
        runner.listed = Mock(return_value=[{
            'ID': U['server'], 'Name': runner.name, 'Properties': runner.markers}])
        with patch('run_ovh.time.sleep'):
            self.assertFalse(runner.verify())
        self.assertEqual(runner.api.call_count, 3)
        self.assertIn(U['server'], runner.known)
        self.assertTrue(any(f'openstack server delete {U["server"]}' in call.args[0]
                            for call in runner.log.call_args_list))

    def test_partial_marker_gets_manual_hint_without_deletion(self):
        runner = self.runner
        runner.listed = Mock(return_value=[{
            'ID': U['server'], 'Name': runner.name,
            'Properties': {'cloud-bench-run': runner.run_id}}])
        with patch('run_ovh.time.sleep'):
            self.assertFalse(runner.verify())
        runner.api.assert_not_called()
        self.assertEqual(runner.known, set())
        self.assertTrue(any(f'openstack server delete {U["server"]}' in call.args[0]
                            for call in runner.log.call_args_list))
        snapshot = json.loads((runner.state / 'remaining-servers.json').read_text())
        self.assertEqual([row['id'] for row in snapshot], [U['server']])


class LaunchSignalTests(unittest.TestCase):
    def test_signal_before_popen_returns_still_drains_mutating_child(self):
        from runner_common import Interrupted, ProcessRunner, SIGNALS
        runner = ProcessRunner()
        runner.env, runner.secrets = {}, []
        runner.remember = Mock()
        output = json.dumps({'id': U['server']})
        child = Mock()
        child.communicate.return_value = (output, '')
        old_handlers = {number: signal.getsignal(number) for number in SIGNALS}

        def launched(*_args, **_kwargs):
            os.kill(os.getpid(), signal.SIGHUP)
            return child

        try:
            def raise_interrupted(number, _frame):
                raise Interrupted(number)
            for number in SIGNALS:
                signal.signal(number, raise_interrupted)
            with patch('runner_common.subprocess.Popen', side_effect=launched):
                with self.assertRaises(Interrupted) as caught:
                    runner.process(['openstack'], mutating=True, record_kind='server')
            self.assertEqual(caught.exception.code, 129)
            child.communicate.assert_called_once_with(timeout=180)
            runner.remember.assert_called_once_with('server', output)
        finally:
            for number, handler in old_handlers.items():
                signal.signal(number, handler)


if __name__=='__main__': unittest.main()
