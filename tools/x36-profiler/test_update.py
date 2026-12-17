from pathlib import Path
import tempfile,unittest,json
from types import SimpleNamespace
from unittest.mock import patch
import bridge_update as u
import x36_bridge as x

class UpdateTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.exe=self.root/u.EXE
        self.exe.write_bytes(b'old')
        self.backup=self.root/'previous'
        self.marker=self.root/'pending'
        self.s=SimpleNamespace(actions_token='',check_stop=lambda:None,benchmark_running=lambda:True,
            benchmark_config={'camera':'warp-spin','fps':60},expiry=300,end=222,
            update_root=self.root,session='a'*32)
        self.run=dict(head_sha='c'*40,run_number=u.RUN+1,id=123)
    def stage(self):
        with patch.object(u,'latest',return_value=(self.run,None)),patch.object(u,'fetch',return_value=b'MZnew'):
            return u.stage(self.s,{},x.atomic_write)
    def activate(self,launch,test=lambda *_:None):
        return u.activate(self.exe,self.backup,self.marker,self.root,x.atomic_write,launch,test)
    def test_api(self):
        j=dict(session='a',id=1,op='bridge_update')
        self.assertEqual(x.validate_job(j,'a',0),j)
        for k in ('url','args','artifact','repo','path','branch'):
            with self.assertRaises(x.BridgeError):x.validate_job(j|{k:'x'},'a',0)
        with self.assertRaises(x.BridgeError):x.validate_job(j|{'commit':'main'},'a',0)
        with patch.object(u,'latest',return_value=(self.run,None)),patch.object(u,'fetch') as fetch:
            with self.assertRaises(ValueError):u.stage(self.s,{'commit':'d'*40},x.atomic_write)
            self.run['run_number']=u.RUN
            self.assertEqual(u.stage(self.s,{},x.atomic_write)['update'],'already_current')
            fetch.assert_not_called()
    def test_restart(self):
        self.assertTrue(self.stage()['benchmark_resume'])
        def ok(h,state):
            self.assertEqual(state,'updated')
            self.assertEqual(h['config'],self.s.benchmark_config)
            self.assertEqual(h['end'],self.s.end)
            self.assertEqual(self.exe.read_bytes(),b'MZnew')
            return 0
        self.assertEqual(self.activate(ok),0)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.backup.read_bytes(),b'old')
    def test_rollback(self):
        self.stage()
        def launch(h,state):
            if state=='updated':return None
            self.assertEqual(state,'rolled_back')
            self.assertEqual(self.exe.read_bytes(),b'old')
            return 0
        self.assertEqual(self.activate(launch),0)
        self.assertFalse(self.marker.exists())
    def test_failed_probe(self):
        self.stage()
        def bad(*a):raise ValueError()
        self.assertEqual(self.activate(lambda h,state:state,bad),'rolled_back')
        self.assertEqual(self.exe.read_bytes(),b'old')
    def test_changed_candidate(self):
        self.stage()
        (self.root/'candidate.bin').write_bytes(b'other')
        with self.assertRaises(ValueError):self.activate(lambda *_:0)
        self.assertEqual(self.exe.read_bytes(),b'old')
    def test_interruption(self):
        self.stage()
        def stop(*a):raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):self.activate(stop)
        self.assertTrue(self.marker.exists())
        u.restore(self.exe,self.backup,self.marker,x.atomic_write)
        self.assertEqual(self.exe.read_bytes(),b'old')

if __name__=='__main__':unittest.main()
