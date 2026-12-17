import io,json,struct,tempfile,unittest,zipfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import deploy as d
import x36_bridge as x
import warp_report as w

class Test(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root=Path(td.name)
        self.exe=root/'BenchmarkHost12.exe'
        self.shader=root/x.SHADER
        self.shader.write_bytes(b'old shader')
        self.exe.write_bytes(b'old exe')
        self.d=d.Installer(self.exe,self.shader,'dxgi.dll',x.check_local,x.atomic_write)
        self.j=dict(session='a',id=1,op='deploy',repo=d.REPOS[0],commit='a'*40,artifact=15,files=[self.exe.name])
    def test_validate(self):
        for name in ['../a.fx','CON.fx','aux.sys.fx','A:target.fx','file.exe','arbitrary.dll','foo\\a.addon64','file.cmd','token.txt','X36Bridge.exe','NUL.addon64']:
            with self.assertRaises(ValueError):d.validate(self.j|dict(files=[name]))
        for cfg in [dict(repo='other'),dict(files=['X.fx','x.fx']),dict(commit='main'),dict(artifact=True),dict(files=['dxgi.dll'])]:
            with self.assertRaises(ValueError):d.validate(self.j|cfg)
        for op in ['framewarp_test','framewarp_compare']:
            j=dict(session='a',id=1,op=op)
            self.assertEqual(x.validate_job(j,'a',0),j)
            with self.assertRaises(x.BridgeError):x.validate_job(j|dict(config={'argv':[]}), 'a',0)
    def test_archive(self):
        z=io.BytesIO()
        with zipfile.ZipFile(z,'w') as f:
            f.writestr('folder/'+self.exe.name,b'payload')
            f.writestr('../../other.exe',b'no')
        a=dict(id=15,workflow_run=dict(id=1),expired=False,digest='sha256:'+d.digest(z.getvalue()))
        repo=dict(full_name='mspeedo/'+self.j['repo'])
        actor=dict(login='mspeedo')
        run=dict(repository=repo,head_repository=repo,actor=actor,triggering_actor=actor,
            head_sha=self.j['commit'],event='push',conclusion='success')
        def read(meta,r):
            with patch.object(d,'read_url',side_effect=[json.dumps(meta),json.dumps(r),z.getvalue()]):
                return d.artifact_files(self.j,'',lambda:None)
        self.assertEqual(read(a,run),{self.exe.name:b'payload'})
        for r in [dict(head_sha='b'*40),dict(event='pull_request'),dict(actor=dict(login='other')),dict(conclusion='failure')]:
            with self.assertRaises(ValueError):read(a,run|r)
        with self.assertRaises(ValueError):read(a|dict(digest='bad'),run)
    def test_rollback(self):
        f=self.exe.parent/'Demo.addon64'
        self.d.begin({self.exe.name:b'new','Demo.addon64':b'addon',x.SHADER:b'updated'})
        self.d.commit()
        self.assertEqual(self.shader.read_bytes(),b'updated')
        self.d.begin(self.d.history(self.d.last))
        self.d.commit()
        self.assertFalse(f.exists())
        self.assertEqual(self.exe.read_bytes(),b'old exe')
        self.assertEqual(self.shader.read_bytes(),b'old shader')
    def test_interruption(self):
        self.d.begin({self.exe.name:b'new','ReShade64.dll':b'proxy'})
        self.exe.write_bytes(b'user')
        with self.assertRaises(ValueError):self.d.recover()
        self.exe.write_bytes(b'new')
        self.d.recover()
        self.assertFalse(self.d.pending.exists())
        self.assertFalse((self.exe.parent/'dxgi.dll').exists())
        self.assertEqual(self.exe.read_bytes(),b'old exe')
    def test_launch(self):
        for failure in (True,False):
            inst=self.d
            session=SimpleNamespace(installer=inst,benchmark=self.exe,shader=self.shader,
                original=self.shader.read_bytes(),actions_token='',check_stop=lambda:None,
                benchmark_running=lambda:False,close_benchmark_and_restore=lambda:None,
                benchmark_execute=lambda *a,**kw:None,benchmark_stop=lambda **kw:None,
                backup=self.exe.parent/'bk',write_journal=lambda a:None)
            def verify():
                if failure:raise x.BridgeError('no handshake')
            session.verify_launch=verify
            with patch.object(d,'download',return_value={self.exe.name:b'new',x.SHADER:b'new shader'}):
                if failure:
                    with self.assertRaises(x.BridgeError):x.Session.install_build(session,self.j)
                    self.assertEqual(self.exe.read_bytes(),b'old exe')
                    self.assertEqual(session.original,b'old shader')
                else:
                    self.assertEqual(x.Session.install_build(session,self.j)['status'],'ok')
                    self.assertEqual(session.original,b'new shader')
                    self.assertEqual(session.backup.read_bytes(),session.original)
    def test_metrics(self):
        h=b''.join(('%d,100,16,1\n'%i).encode() for i in range(10))
        events=b''.join(('%d,%d,2,%d,1,%d,.1,.2,4,1,.1,1,1\n'%(i,i//2,i%2,i*8)).encode() for i in range(20))
        r=w.timing(h,events,0,9,True,2,'warp-spin',1440,x.summarize)
        self.assertEqual(r['generated']['gpu_ms']['median'],.2)
        with self.assertRaises(ValueError):w.timing(h,b'',0,9,True,2,'warp-spin',1440,x.summarize)
        p=struct.pack('<6I',1,1,6,120,0,1023)
        f=struct.pack('<5I',1,1,7,120,1023)
        self.assertEqual(w.compare(p,f,lambda:None)['full']['after_mae'],0)
        with self.assertRaises(ValueError):w.compare(p,p,lambda:None)
