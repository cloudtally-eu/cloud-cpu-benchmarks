"""Scaleway runner safety tests using a stateful fake scw CLI."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import signal
import time
import unittest
from unittest.mock import Mock
import importlib.util

ROOT = Path(__file__).resolve().parents[1]
UUIDS = {
    'project': '11111111-1111-4111-8111-111111111111',
    'server': '22222222-2222-4222-8222-222222222222',
    'volume': '33333333-3333-4333-8333-333333333333',
    'ip': '44444444-4444-4444-8444-444444444444',
    'image': '55555555-5555-4555-8555-555555555555',
    'snapshot': '66666666-6666-4666-8666-666666666666',
    'keep': '77777777-7777-4777-8777-777777777777',
}


class ScalewayRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.state = self.base / 'state.json'
        self.log = self.base / 'calls.jsonl'
        self._fake_cli()
        for name in ('run-scw.sh', 'run_scw.py', 'runner_common.py', 'make-user-data.sh', 'bench.sh'):
            shutil.copy2(ROOT / name, self.base / name)
        shutil.copy2(self.base / 'make-user-data.sh', self.base / 'make-user-data-real.sh')
        (self.base / 'make-user-data.sh').write_text('''#!/usr/bin/env python3
import os, subprocess, sys
bad=sorted(k for k in os.environ if k.startswith('SCW_'))
with open(os.environ['BENCH_FAKE_NONSCW_ENV_LOG'],'a') as f: f.write('make-user-data:'+','.join(bad)+'\\n')
raise SystemExit(subprocess.call(['/bin/bash', str(__file__).replace('make-user-data.sh','make-user-data-real.sh'), *sys.argv[1:]]))
''')
        (self.base / 'make-user-data.sh').chmod(0o755)
        (self.base / 'run-scw.sh').write_text('''#!/usr/bin/env python3\nimport importlib.util, os, sys, time, types\nfrom pathlib import Path\np=Path(__file__).with_name('run_scw.py')\nspec=importlib.util.spec_from_file_location('run_scw', p)\nmodule=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\ndef recorded_sleep(seconds):\n    with open(os.environ['BENCH_FAKE_SLEEP_LOG'], 'a') as f: f.write(str(int(seconds))+'\\n')\nmodule.time=types.SimpleNamespace(sleep=recorded_sleep, monotonic=time.monotonic)\nsys.exit(module.main())\n''')
        (self.base / 'run-scw.sh').chmod(0o755)
        (self.base / 'collect.sh').write_text('''#!/usr/bin/env python3\nimport json,os,sys\nfrom pathlib import Path\nbad=sorted(k for k in os.environ if k.startswith('SCW_'))
with open(os.environ['BENCH_FAKE_NONSCW_ENV_LOG'],'a') as f: f.write('collect:'+','.join(bad)+'\\n')
if os.environ.get('BENCH_FAKE_COLLECT_FAIL'): sys.exit(9)\nknown=sys.argv[2]; out=Path(sys.argv[4]); out.mkdir(parents=True,exist_ok=True)\nrun=out/'scaleway'/'basic2-a4c-8g'/'fixture-run'; (run/'raw').mkdir(parents=True)\n(run/'meta.json').write_text(json.dumps({'provider':'scaleway','plan':'basic2-a4c-8g','region':'fr-par-1','run_id':'fixture-run','exit_code':0}))\n(run/'summary.json').write_text(json.dumps([{'test':'kernel_compile','status':'ok'}]))\nPath(known).parent.mkdir(parents=True,exist_ok=True); Path(known).touch()\nprint(run)\n''')
        (self.base / 'collect.sh').chmod(0o755)
        (self.base / 'run-scw.sh').chmod(0o755)

        self.key = self.base / 'sshkey'
        if shutil.which('ssh-keygen'):
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(self.key)], check=True)
        else:
            self.skipTest('ssh-keygen required for private-key validation fixture')
        initial = {'servers': [], 'ips': [], 'block_volumes': [], 'instance_volumes': [],
                   'fail_delete': {}, 'always_fail_delete': [], 'fail_list': []}
        self.state.write_text(json.dumps(initial))

    def _fake_cli(self):
        fake = self.bin / 'scw'
        fake.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args=sys.argv[1:]
state_path=Path(os.environ['BENCH_FAKE_STATE'])
log_path=Path(os.environ['BENCH_FAKE_LOG'])
def load(): return json.loads(state_path.read_text())
def save(x): state_path.write_text(json.dumps(x))
s=load()
with log_path.open('a') as f: f.write(json.dumps(args)+'\\n')
# Ignore global output/config flags; retain command words and key=value arguments.
a=[x for x in args if x != '-o' and x != 'json']
if '--config' in a:
 i=a.index('--config'); del a[i:i+2]
cmd=[x for x in a if not x.startswith('--')]
if not os.environ.get('SCW_DEFAULT_ORGANIZATION_ID'): sys.exit(89)
if any(x.startswith('tags=') for x in a): sys.exit(88)
if any(x.startswith('from-snapshot.size=') and not x.endswith(('G','GB')) for x in a): sys.exit(87)
# Match v2.65.2's left-to-right slice insertion, independently for each
# indexed path (including nested slices). Revisiting an existing index is legal.
indices={}
for argument in a:
 if '=' not in argument: continue
 words=argument.split('=',1)[0].split('.')
 for position, word in enumerate(words):
  if not word.isdecimal(): continue
  seen=indices.setdefault(tuple(words[:position]),set())
  index=int(word)
  if any(prior not in seen for prior in range(index)):
   sys.stderr.write('missing indices before '+argument+'\\n'); sys.exit(86)
  seen.add(index)
def out(x): print(json.dumps(x))
if cmd[:3] == ['instance','server','list']:
 if 'server' in s.get('fail_list',[]) or (os.environ.get('BENCH_FAKE_FAIL_LIST_AFTER_CREATE') and s['servers'] and not any(x.startswith('servers.0=') for x in a)): sys.exit(31)
 if s.get('server_delete_pending',0) and any(x.startswith('servers.0=') for x in a):
  ident=s['server_delete_pending_id']
  if s['server_delete_pending'] > 1: s['server_delete_pending'] -= 1; save(s)
  else: s['servers']=[x for x in s['servers'] if x.get('id') != ident]; s['server_delete_pending']=0; save(s)
 out(s['servers']); sys.exit(0)
if cmd[:3] == ['instance','ip','list']:
 if 'ip' in s.get('fail_list',[]): sys.exit(32)
 rows=s['ips']; omit=os.environ.get('BENCH_FAKE_OMIT_LIST_ID')
 out([x for x in rows if x.get('id') != omit]); sys.exit(0)
if cmd[:3] == ['block','volume','list']:
 if 'block_volume' in s.get('fail_list',[]): sys.exit(33)
 out(s['block_volumes']); sys.exit(0)
if cmd[:3] == ['block','volume','get']:
 n=s.get('volume_get_count',0); s['volume_get_count']=n+1; save(s)
 refs=[{'id':'22222222-2222-4222-8222-222222222222','status':'attached'}] if n < 2 else []
 status='in_use' if n == 0 else 'available'
 out({'id':cmd[3],'status':status,'references':refs}); sys.exit(0)
if cmd[:3] == ['instance','volume','list']:
 if 'instance_volume' in s.get('fail_list',[]): sys.exit(34)
 out(s['instance_volumes']); sys.exit(0)
if cmd[:3] == ['marketplace','local-image','list']:
 out([{'id':'%s','arch':'arm64','zone':'fr-par-1','compatible_commercial_types':['BASIC2-A4C-8G'],'type':'instance_sbs'}]); sys.exit(0)
if cmd[:3] == ['instance','image','get']:
 out({'image':{'id':'%s','root_volume':{'id':'%s','size':10000000000,'volume_type':'sbs_snapshot'},'extra_volumes':{}}}); sys.exit(0)
if cmd[:3] == ['block','volume','create']:
 obj={'id':'%s','project':os.environ['SCW_DEFAULT_PROJECT_ID'],'tags':['cloud-bench']+[v.split('=',1)[1] for v in a if v.startswith('tags.1=cloud-bench-run=')]}
 s['block_volumes'].append(obj); save(s); out(obj); sys.exit(44 if os.environ.get('BENCH_FAKE_FAIL_CREATE_KIND')=='volume' else 0)
if cmd[:3] == ['instance','ip','create']:
 obj={'id':'%s','project':os.environ['SCW_DEFAULT_PROJECT_ID'],'address':'192.0.2.1','tags':['cloud-bench']+[v.split('=',1)[1] for v in a if v.startswith('tags.1=cloud-bench-run=')]}
 s['ips'].append(obj)
 if os.environ.get('BENCH_FAKE_OMIT_LIST_ID'):
  s['ips'].append({'id':'99999999-9999-4999-8999-999999999999','project':os.environ['SCW_DEFAULT_PROJECT_ID'],'address':'192.0.2.2','tags':obj['tags']})
 save(s); out({'ip':obj}); sys.exit(44 if os.environ.get('BENCH_FAKE_FAIL_CREATE_KIND')=='ip' else 0)
if cmd[:3] == ['instance','server','create']:
 obj={'id':'%s','project':os.environ['SCW_DEFAULT_PROJECT_ID'],'tags':['cloud-bench']+[v.split('=',1)[1] for v in a if v.startswith('tags.1=cloud-bench-run=')]}
 s['servers'].append(obj); save(s)
 if os.environ.get('BENCH_FAKE_CREATE_GATE'):
  import time
  Path(os.environ['BENCH_FAKE_CREATE_MARKER']).touch()
  while not Path(os.environ['BENCH_FAKE_CREATE_GATE']).exists(): time.sleep(.01)
 out(obj); sys.exit(44 if os.environ.get('BENCH_FAKE_FAIL_CREATE_KIND')=='server' else 0)
if cmd[:3] == ['instance','user-data','set']:
 if not all(x.startswith(('server-id=','key=','content=@','zone=')) for x in cmd[3:]): sys.exit(86)
 if os.environ.get('BENCH_FAKE_FAIL_USER_DATA'): sys.exit(45)
 sys.exit(0)
if cmd[:3] == ['instance','server','action']:
 sys.exit(0)
if cmd[:3] in (['instance','server','delete'],['instance','ip','delete'],['block','volume','delete']):
 kind={'server':'servers','ip':'ips','volume':'block_volumes'}[cmd[1]]
 ident=cmd[3] if len(cmd)>3 else ''
 failures=s.get('fail_delete',{}); n=failures.get(ident,0)
 if n:
  failures[ident]=n-1; save(s); sys.exit(41)
 if ident in s.get('always_fail_delete',[]): sys.exit(42)
 if os.environ.get('BENCH_FAKE_RETAIN_DELETE') == ident: sys.exit(0)
 if kind == 'servers': s['server_delete_pending']=2; s['server_delete_pending_id']=ident; save(s); sys.exit(0)
 if kind == 'block_volumes' and s.get('volume_get_count',0) < 3: sys.exit(43)
 s[kind]=[x for x in s[kind] if x.get('id') != ident]; save(s); sys.exit(0)
sys.stderr.write('unexpected fake scw command '+repr(args)+'\\n'); sys.exit(90)
''' % (UUIDS['image'], UUIDS['image'], UUIDS['snapshot'], UUIDS['volume'], UUIDS['ip'], UUIDS['server']))
        fake.chmod(0o755)
        ssh = self.bin / 'ssh'
        ssh.write_text('''#!/usr/bin/env python3\nimport os\nwith open(os.environ['BENCH_FAKE_NONSCW_ENV_LOG'],'a') as f: f.write('ssh:'+','.join(sorted(k for k in os.environ if k.startswith('SCW_')))+'\\n')\n''')
        ssh.chmod(0o755)
        scp = self.bin / 'scp'
        scp.write_text('''#!/usr/bin/env python3
import io,json,sys,tarfile,os
with open(os.environ['BENCH_FAKE_NONSCW_ENV_LOG'],'a') as f: f.write('scp:'+','.join(sorted(k for k in os.environ if k.startswith('SCW_')))+'\\n')
p=sys.argv[-1]
buf=io.BytesIO()
with tarfile.open(fileobj=buf,mode='w:gz') as t:
 for name,data in [('fixture-run/meta.json',json.dumps({'provider':'scaleway','plan':'basic2-a4c-8g','region':'fr-par-1','run_id':'fixture-run','exit_code':0})),('fixture-run/summary.json',json.dumps([{'test':'kernel_compile','status':'ok'}])),('fixture-run/raw/fixture.txt','fixture')]:
  import io as I
  b=data.encode(); info=tarfile.TarInfo(name); info.size=len(b); t.addfile(info,I.BytesIO(b))
open(p,'wb').write(buf.getvalue())
''')
        scp.chmod(0o755)

    def env(self, **extra):
        env = dict(os.environ)
        env.update({'PATH': str(self.bin) + os.pathsep + env.get('PATH', ''),
                    'BENCH_FAKE_STATE': str(self.state), 'BENCH_FAKE_LOG': str(self.log), 'BENCH_FAKE_SLEEP_LOG': str(self.base / 'sleep.log'), 'BENCH_FAKE_NONSCW_ENV_LOG': str(self.base / 'non-scw-env.log'),
                    'SCW_ACCESS_KEY': 'fixture-access', 'SCW_SECRET_KEY': 'fixture-secret',
                    'SCW_DEFAULT_PROJECT_ID': UUIDS['project'], 'HOME': str(self.base),
                    'CLOUD_BENCH_SSH_KEY': str(self.key)})
        env.update({'CLOUD_BENCH_KEEP_SERVERS': '', 'SCW_DEFAULT_ORGANIZATION_ID': UUIDS['project']})
        env.update(extra)
        return env

    def invoke(self, **envvars):
        outdir, statedir = self.base / 'runs', self.base / 'state'
        return subprocess.run([str(self.base / 'run-scw.sh'), '--type', 'BASIC2-A4C-8G', '--zone', 'fr-par-1',
                               '--yes', '--quick', '--outdir', str(outdir), '--state-dir', str(statedir)],
                              env=self.env(**envvars), text=True, capture_output=True, timeout=30)

    def state_data(self):
        return json.loads(self.state.read_text())

    def calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    @staticmethod
    def command(call):
        args = list(call)
        if '--config' in args:
            i = args.index('--config'); del args[i:i+2]
        if '-o' in args:
            i = args.index('-o'); del args[i:i+2]
        return args

    def test_waiting_cli_calls_get_sdk_wait_budget_plus_margin(self):
        spec = importlib.util.spec_from_file_location('scw_runner_timeout_test', ROOT / 'run_scw.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        runner = module.Runner.__new__(module.Runner)
        runner.config = self.base / 'scw.conf'
        runner.env = {}
        runner.process = Mock(return_value=(0, '{}'))

        runner.scw('instance', 'server', 'action', 'id', '--wait')
        self.assertEqual(runner.process.call_args.kwargs['timeout'], 660)
        runner.scw('instance', 'server', 'delete', 'id', '--wait')
        self.assertEqual(runner.process.call_args.kwargs['timeout'], 1860)
        runner.scw('instance', 'server', 'list')
        self.assertEqual(runner.process.call_args.kwargs['timeout'], 180)

    def test_fake_cli_enforces_slice_order_for_all_indexed_arguments(self):
        cases = [
            (['tags.2=key', 'tags.0=cloud-bench', 'tags.1=run'], False),
            ([f'servers.1={UUIDS["keep"]}', f'servers.0={UUIDS["server"]}'], False),
            (['tags.0=cloud-bench', f'servers.1={UUIDS["keep"]}'], False),
            (['tags.0=cloud-bench', f'servers.0={UUIDS["server"]}',
              'tags.1=run', f'servers.1={UUIDS["keep"]}', 'tags.2=key', 'tags.0=replaced'], True),
        ]
        for arguments, valid in cases:
            with self.subTest(arguments=arguments):
                result = subprocess.run([str(self.bin / 'scw'), '-o', 'json',
                                         'instance', 'server', 'list', *arguments],
                                        env=self.env(), text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0 if valid else 86, result.stderr)
                if not valid:
                    self.assertIn('missing indices', result.stderr)

    def test_missing_credentials_fails_before_cli(self):
        result = self.invoke(SCW_ACCESS_KEY='')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_missing_each_required_credential_fails_before_cli(self):
        for name in ('SCW_SECRET_KEY', 'SCW_DEFAULT_PROJECT_ID', 'SCW_DEFAULT_ORGANIZATION_ID'):
            with self.subTest(name=name):
                self.log.unlink(missing_ok=True)
                result = self.invoke(**{name: ''})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_malformed_organization_uuid_fails_before_cli(self):
        result = self.invoke(SCW_DEFAULT_ORGANIZATION_ID='bad')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SCW_DEFAULT_ORGANIZATION_ID must contain', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_unsupported_it_mil_zones_fail_before_cli(self):
        for zone in ('it-mil-2', 'it-mil-3'):
            with self.subTest(zone=zone):
                result = subprocess.run([str(self.base / 'run-scw.sh'), '--type', 'BASIC2-A4C-8G', '--zone', zone,
                                         '--yes', '--quick', '--outdir', str(self.base / 'runs'),
                                         '--state-dir', str(self.base / 'state')], env=self.env(),
                                        text=True, capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_malformed_keep_uuid_fails_before_cli(self):
        result = self.invoke(CLOUD_BENCH_KEEP_SERVERS='111222333 not-a-uuid')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('CLOUD_BENCH_KEEP_SERVERS must contain', result.stderr)
        self.assertNotIn('111222333', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_success_uses_private_config_and_cleans_only_exact_run(self):
        state = self.state_data()
        state['servers'] = [{'id': UUIDS['keep'], 'tags': ['cloud-bench']}]
        self.state.write_text(json.dumps(state))
        result = self.invoke(CLOUD_BENCH_KEEP_SERVERS=UUIDS['keep'])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        calls = self.calls()
        payload = json.dumps(calls)
        self.assertNotIn('fixture-access', payload)
        self.assertNotIn('fixture-secret', payload)
        self.assertTrue(any('--config' in c for c in calls))
        self.assertTrue(any(self.command(c)[:3] == ['instance', 'server', 'list'] for c in calls))
        self.assertTrue(all(not x.startswith('tags=') for c in calls for x in c))
        self.assertTrue(all(any(x.startswith('tags.0=cloud-bench-run=') for x in c) for c in calls if any(self.command(c)[:3] == cmd for cmd in (['instance','server','list'],['instance','ip','list'],['block','volume','list'],['instance','volume','list'])) and any(x.startswith('tags.0=') for x in c)))
        self.assertEqual(self.state_data()['servers'], [{'id': UUIDS['keep'], 'tags': ['cloud-bench']}])
        self.assertEqual(self.state_data()['ips'], [])
        self.assertEqual(self.state_data()['block_volumes'], [])
        run = self.base / 'runs' / 'scaleway' / 'basic2-a4c-8g' / 'fixture-run'
        self.assertTrue(run.is_dir())
        meta = json.loads((run / 'meta.json').read_text())
        self.assertEqual(meta.get('provider'), 'scaleway')
        self.assertEqual(meta.get('host_metrics'), 'unavailable')
        self.assertTrue((run / 'summary.json').exists())
        self.assertTrue(list((self.base / 'state').glob('scw-*/known_hosts')))
        self.assertEqual(meta.get('plan'), 'basic2-a4c-8g')
        self.assertEqual(meta.get('region'), 'fr-par-1')
        state_dir = next((self.base / 'state').glob('scw-*'))
        invocation = json.loads((state_dir / 'invocation.json').read_text())
        self.assertEqual((invocation['provider'], invocation['plan'], invocation['region']),
                         ('scaleway', 'basic2-a4c-8g', 'fr-par-1'))
        user_data = json.loads((state_dir / 'user-data.yaml').read_text().split('\n', 1)[1])
        self.assertEqual(user_data['users'][0]['ssh_authorized_keys'][0],
                         ' '.join(self.key.with_suffix('.pub').read_text().split()[:2]))
        creates = [self.command(c) for c in calls if 'create' in self.command(c)]
        self.assertEqual(len(creates), 3)
        run_tags = [{x for x in c if x.startswith('tags.1=cloud-bench-run=')} for c in creates]
        self.assertTrue(all(len(tags) == 1 for tags in run_tags))
        self.assertEqual(run_tags[0], run_tags[1])
        self.assertEqual(run_tags[1], run_tags[2])
        self.assertTrue(all('tags.0=cloud-bench' in c for c in creates))
        server_create = next(c for c in creates if c[:3] == ['instance', 'server', 'create'])
        self.assertTrue(any(x.startswith('tags.2=AUTHORIZED_KEY=') for x in server_create))
        self.assertFalse(any(x.startswith('cloud-init=@') for x in server_create))
        user_data_call = next(self.command(c) for c in calls if self.command(c)[:3] == ['instance','user-data','set'])
        self.assertTrue(any(x.startswith('server-id=') for x in user_data_call))
        self.assertTrue(any(x.startswith('key=cloud-init') for x in user_data_call))
        self.assertTrue(any(x.startswith('content=@') for x in user_data_call))
        self.assertIn(f'from-snapshot.size=20GB', next(c for c in creates if c[:3] == ['block','volume','create']))
        self.assertTrue(all(not any(x.startswith('project-id=') for x in c) for c in creates))
        self.assertTrue(all(any(x.startswith('project-id=') for x in c) for c in calls if self.command(c)[:3] in (['instance','server','list'],['instance','ip','list'],['block','volume','list'],['instance','volume','list'])))
        for path in state_dir.rglob('*'):
            if path.is_file():
                content = path.read_text()
                for value in ('fixture-access', 'fixture-secret', UUIDS['project']):
                    self.assertNotIn(value, content)
        self.assertNotIn(UUIDS['project'], result.stdout + result.stderr)

    def test_allowed_keep_server_and_other_benchmark_are_never_deleted(self):
        s = self.state_data()
        s['servers'] = [{'id': UUIDS['keep'], 'tags': None},
                        {'id': '88888888-8888-4888-8888-888888888888', 'tags': ['cloud-bench', 'other-run']}]
        self.state.write_text(json.dumps(s))
        result = self.invoke(CLOUD_BENCH_KEEP_SERVERS=UUIDS['keep'])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.state_data()['servers'], s['servers'])
        deleted_ids = [self.command(c)[3] for c in self.calls() if self.command(c)[2] == 'delete']
        self.assertNotIn(UUIDS['keep'], deleted_ids)
        self.assertNotIn('88888888-8888-4888-8888-888888888888', deleted_ids)

    def test_unexpected_server_aborts_before_creating_resources(self):
        s = self.state_data(); s['servers'] = [{'id': UUIDS['keep'], 'tags': ['someone-else']}]
        self.state.write_text(json.dumps(s))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_data()['ips'], [])
        self.assertEqual(self.state_data()['block_volumes'], [])
        self.assertEqual(self.state_data()['servers'], s['servers'])

    def test_project_preflight_failure_fails_closed(self):
        s = self.state_data(); s['fail_list'] = ['server']; self.state.write_text(json.dumps(s))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_data()['ips'], [])
        self.assertEqual(self.state_data()['block_volumes'], [])

    def test_resource_deletion_retries_and_leaves_no_run_resources(self):
        s = self.state_data(); s['fail_delete'] = {UUIDS[k]: 1 for k in ('server','ip','volume')}; self.state.write_text(json.dumps(s))
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        calls = self.calls()
        for ident in (UUIDS['server'], UUIDS['ip'], UUIDS['volume']):
            matching = [c for c in calls if 'delete' in self.command(c) and ident in self.command(c)]
            self.assertEqual(len(matching), 2)
        self.assertGreaterEqual((self.base / 'sleep.log').read_text().splitlines().count('5'), 3)
        self.assertEqual(self.state_data()['servers'], [])
        self.assertEqual(self.state_data()['ips'], [])
        self.assertEqual(self.state_data()['block_volumes'], [])
        delete_server = next(i for i,c in enumerate(calls) if self.command(c)[:3] == ['instance','server','delete'])
        server_wait = next(i for i,c in enumerate(calls) if self.command(c)[:3] == ['instance','server','list'] and i > delete_server)
        volume_wait = next(i for i,c in enumerate(calls) if self.command(c)[:3] == ['block','volume','get'])
        volume_delete = next(i for i,c in enumerate(calls) if self.command(c)[:3] == ['block','volume','delete'])
        self.assertLess(delete_server, server_wait)
        self.assertLess(server_wait, volume_wait)
        self.assertLess(volume_wait, volume_delete)

    def test_persistent_delete_failure_reports_leftover_and_fails(self):
        s = self.state_data(); s['always_fail_delete'] = [UUIDS['ip']]; self.state.write_text(json.dumps(s))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(UUIDS['ip'], result.stdout + result.stderr)
        self.assertTrue(self.state_data()['ips'])

    def test_persistent_delete_retries_three_times_without_real_wait(self):
        s = self.state_data(); s['always_fail_delete'] = [UUIDS['ip']]; self.state.write_text(json.dumps(s))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        count = sum(1 for c in self.calls() if 'delete' in self.command(c) and UUIDS['ip'] in self.command(c))
        self.assertEqual(count, 3)
        self.assertGreaterEqual((self.base / 'sleep.log').read_text().splitlines().count('5'), 2)
        self.assertEqual((self.base / 'sleep.log').read_text().splitlines().count('15'), 2)

    def test_collector_failure_still_cleans_all_created_resources(self):
        result = self.invoke(BENCH_FAKE_COLLECT_FAIL='1')
        self.assertNotEqual(result.returncode, 0)
        for kind in ('servers', 'ips', 'block_volumes'):
            self.assertEqual(self.state_data()[kind], [])

    def test_create_error_after_resource_persisted_recovers_by_tag(self):
        for kind in ('volume', 'ip', 'server'):
            with self.subTest(kind=kind):
                result = self.invoke(BENCH_FAKE_FAIL_CREATE_KIND=kind)
                self.assertNotEqual(result.returncode, 0)
                for name in ('servers', 'ips', 'block_volumes'):
                    self.assertEqual(self.state_data()[name], [])
                self.assertIn('Cleanup verified', result.stderr)

    def test_known_id_is_deleted_when_nonempty_inventory_omits_it(self):
        result = self.invoke(BENCH_FAKE_OMIT_LIST_ID=UUIDS['ip'])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        deletes = [self.command(c) for c in self.calls() if self.command(c)[2] == 'delete']
        self.assertTrue(any(UUIDS['ip'] in c for c in deletes))
        self.assertTrue(any('99999999-9999-4999-8999-999999999999' in c for c in deletes))
        self.assertEqual(self.state_data()['ips'], [])

    def test_user_data_failure_cleans_resources_without_powering_on(self):
        result = self.invoke(BENCH_FAKE_FAIL_USER_DATA='1')
        self.assertNotEqual(result.returncode, 0)
        commands = [self.command(c) for c in self.calls()]
        self.assertTrue(any(c[:3] == ['instance','user-data','set'] for c in commands))
        self.assertFalse(any(c[:3] == ['instance','server','action'] for c in commands))
        self.assertEqual(self.state_data()['servers'], [])
        self.assertEqual(self.state_data()['ips'], [])
        self.assertEqual(self.state_data()['block_volumes'], [])

    def test_successful_delete_that_leaves_resource_fails_verification(self):
        result = self.invoke(BENCH_FAKE_RETAIN_DELETE=UUIDS['ip'])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(UUIDS['ip'], result.stdout + result.stderr)

    def test_sigint_and_sigterm_during_create_ignore_repeats_and_cleanup(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                self._assert_signal_during_create_waits_then_cleans_all_resources(sig)

    def _assert_signal_during_create_waits_then_cleans_all_resources(self, sig):
        marker = self.base / 'create.marker'
        gate = self.base / 'create.gate'
        marker.unlink(missing_ok=True)
        gate.unlink(missing_ok=True)
        proc = subprocess.Popen([str(self.base / 'run-scw.sh'), '--type', 'BASIC2-A4C-8G',
                                 '--yes', '--quick', '--outdir', str(self.base / 'runs'),
                                 '--state-dir', str(self.base / 'state')],
                                env=self.env(BENCH_FAKE_CREATE_GATE=str(gate), BENCH_FAKE_CREATE_MARKER=str(marker)),
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(marker.exists())
            proc.send_signal(sig)
            time.sleep(.2)
            proc.send_signal(sig)
            time.sleep(.2)
            gate.touch()
            _, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 130 if sig == signal.SIGINT else 143, stderr)
            for kind in ('servers', 'ips', 'block_volumes'):
                self.assertEqual(self.state_data()[kind], [])
            self.assertIn('Cleanup verified', stderr)
        finally:
            gate.touch()
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    def test_sighup_during_create_waits_then_cleans_even_if_recovery_list_fails(self):
        marker = self.base / 'hup.marker'
        gate = self.base / 'hup.gate'
        proc = subprocess.Popen([str(self.base / 'run-scw.sh'), '--type', 'BASIC2-A4C-8G',
                                 '--yes', '--quick', '--outdir', str(self.base / 'runs'),
                                 '--state-dir', str(self.base / 'state')],
                                env=self.env(BENCH_FAKE_CREATE_GATE=str(gate), BENCH_FAKE_CREATE_MARKER=str(marker),
                                             BENCH_FAKE_FAIL_LIST_AFTER_CREATE='1'),
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(marker.exists())
            proc.send_signal(signal.SIGHUP)
            time.sleep(.2)
            proc.send_signal(signal.SIGHUP)
            time.sleep(.2)
            gate.touch()
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 129, stderr)
            self.assertIn('Cannot discover server', stderr)
            state_dir = next((self.base / 'state').glob('scw-*'))
            self.assertEqual(json.loads((state_dir / 'create-server.json').read_text())['id'], UUIDS['server'])
            deletes = [self.command(c) for c in self.calls() if self.command(c)[:3] == ['instance','server','delete']]
            self.assertTrue(any(UUIDS['server'] in c for c in deletes))
            self.assertEqual(self.state_data()['servers'], [])
        finally:
            gate.touch()
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    def test_real_collector_uses_scoped_key_and_retains_standard_layout(self):
        shutil.copy2(ROOT / 'collect.sh', self.base / 'collect.sh')
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        run = self.base / 'runs/scaleway/basic2-a4c-8g/fixture-run'
        self.assertEqual(json.loads((run / 'meta.json').read_text())['host_metrics'], 'unavailable')
        self.assertEqual((run / 'raw/fixture.txt').read_text(), 'fixture')
        self.assertTrue(all(line.endswith(':') for line in (self.base / 'non-scw-env.log').read_text().splitlines()))
        for path in (self.base / 'runs').rglob('*'):
            if path.is_file():
                content = path.read_text()
                self.assertNotIn('fixture-secret', content)
                self.assertNotIn('fixture-access', content)
                self.assertNotIn(UUIDS['server'], content)
                self.assertNotIn(UUIDS['ip'], content)
                self.assertNotIn('192.0.2.1', content)

    def test_decline_prompts_once_and_reports_all_remaining_ids(self):
        result = subprocess.run([str(self.base / 'run-scw.sh'), '--type', 'BASIC2-A4C-8G',
                                 '--quick', '--outdir', str(self.base / 'runs'),
                                 '--state-dir', str(self.base / 'state')], env=self.env(),
                                input='n\n', text=True, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.count('[y/N]'), 1)
        self.assertTrue(all(self.command(c)[2] != 'delete' for c in self.calls()))
        for kind in ('server', 'ip', 'volume'):
            self.assertIn(UUIDS[kind], result.stderr)

    def test_cleanup_verification_list_failure_fails_closed(self):
        # A failed recovery list after creation must be visible as failure, even when deletes ran.
        s = self.state_data(); s['fail_list'] = ['instance_volume']; self.state.write_text(json.dumps(s))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()
