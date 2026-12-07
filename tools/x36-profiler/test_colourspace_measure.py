import socket
import struct
import threading
import time
import unittest
import xml.etree.ElementTree as ET
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import colourspace_measure as cs
import x36_bridge as x36

class SessionDurationTest(unittest.TestCase):
    def make_session(self,minutes,td):
        box=SimpleNamespace()
        with patch.dict(x36.os.environ,{"LOCALAPPDATA":td}), patch.object(x36,"check_local",side_effect=lambda p:p):
            return x36.Session(box,Path(td)/x36.SHADER,123,minutes,None)

    def test_unlimited_keeps_renewable_short_lease(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(x36.time,"monotonic",return_value=100), patch.object(x36.time,"time",return_value=1000):
                s=self.make_session(0,td)
                self.assertEqual(s.end,float("inf"))
                self.assertIsNone(s.expiry)
            with patch.object(x36.time,"monotonic",return_value=100000), patch.object(x36.time,"time",return_value=100900), patch.object(x36,"atomic_write") as write:
                s.check_stop()
                s.lease()
                self.assertEqual(write.call_args.args[1].decode().split(),[s.session,"123","100930"])
                with patch.object(x36.time,"time",return_value=100903):
                    s.lease()
                    self.assertEqual(write.call_args.args[1].decode().split()[-1],"100933")
                s.stop_event.set()
                with self.assertRaises(x36.StopRequested):s.check_stop()
                s.lease(cleanup=True)
                self.assertEqual(write.call_args.args[1].decode().split()[-1],"100930")

    def test_finite_expiry_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(x36.time,"monotonic",return_value=100), patch.object(x36.time,"time",return_value=1000):
                s=self.make_session(1,td)
                self.assertEqual(s.end,160)
                self.assertEqual(s.expiry,1060)
            with patch.object(x36.time,"monotonic",return_value=161), patch.object(x36.time,"time",return_value=1061), patch.object(x36,"atomic_write") as write:
                with self.assertRaises(x36.StopRequested):s.check_stop()
                with self.assertRaises(x36.BridgeError):s.lease()
                s.lease(cleanup=True)
                self.assertEqual(write.call_args.args[1].decode().split()[-1],"1091")

class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.server=socket.socket()
        self.server.bind(("127.0.0.1",0))
        self.server.listen()
        self.server.settimeout(3)
        self.messages=[]
        self.wire=[]
        self.connections=0
        self.thread=threading.Thread(target=self.serve,daemon=True)
        self.thread.start()
        self.limits={"port":self.server.getsockname()[1],"max_patches":32,"max_patch_nits":1500,"max_bg_nits":400,"max_area":100}
        self.job={"session":"a"*32,"id":1,"op":"measure","variant":"raw","patches":[{"rgb":[520,520,520],"area":10},{"rgb":[700,100,100],"background":[400,400,400],"area":5}]}
    def tearDown(self):
        self.server.close()
        self.thread.join(timeout=4)
    def serve(self):
        try:
            while True:
                conn,_=self.server.accept()
                self.connections+=1
                with conn:
                    f=conn.makefile("rb")
                    while True:
                        n=f.read(4)
                        if not n:break
                        size=struct.unpack("!I",n)[0]
                        original=f.read(size).decode()
                        self.wire.append(original)
                        raw=original.replace("version=1>","version=\"1\">")
                        root=ET.fromstring(raw);e=root[0];self.messages.append(e.tag)
                        if e.tag=="measurement":
                            response=ET.Element("CS_RMC",version="1");out=ET.SubElement(response,"result")
                            for name in ("red","green","blue","bits","mode","idx"):
                                if e.findtext(name) is not None:ET.SubElement(out,name).text=e.findtext(name)
                            for name,value in (("x",".3127"),("y",".329"),("Y","100")):
                                ET.SubElement(out,name).text=value
                            data=ET.tostring(response,encoding="utf-8")
                            frame=struct.pack("!I",len(data))+data
                            conn.sendall(frame[:2]);conn.sendall(frame[2:7]);conn.sendall(frame[7:])
        except (OSError,ValueError):pass
    def test_roundtrip(self):
        self.assertEqual(x36.validate_job(self.job,"a"*32,0),self.job)
        with tempfile.TemporaryDirectory() as td:
            checks=[];backups=[]
            session=SimpleNamespace(end=time.monotonic()+15,check_stop=lambda:None,dir=Path(td))
            rows=cs.acquire(session,self.job,self.limits,lambda:checks.append(1),lambda r,s:backups.append((len(r),s)))
            self.assertEqual(len(rows),2)
            self.assertEqual(len(checks),4)
            self.assertEqual(backups,[(1,"partial"),(2,"partial"),(2,"completed")])
            self.assertAlmostEqual(rows[0]["Y"],100)
            self.assertAlmostEqual(rows[0]["X"],.3127*100/.329)
            self.assertTrue((Path(td)/"colourspace-1.csv").is_file())
            self.assertEqual(self.messages.count("measurement"),3)
            self.assertEqual(session.colourspace_blank_result["status"],"acknowledged")
            self.assertTrue(session.colourspace_blank_result["rgb_echo_verified"])
            self.assertIn("<area>100.000000</area>",self.wire[-3])
            self.assertIn("<red>0</red>\n<green>0</green>\n<blue>0</blue>",self.wire[-1])
            self.assertTrue(rows[0]["rgb_echo_verified"])
            self.assertTrue(rows[0]["idx_echo_verified"])
            self.assertIn("<area>10.000000</area>",self.wire[0])
            self.assertIn("<measurement>\n<red>520</red>\n<green>520</green>\n<blue>520</blue>\n<idx>1</idx>\n<bits>10</bits>\n<mode>FULL</mode>\n</measurement>\n</CS_RMC>",self.wire[2])
    def test_persistent_connection(self):
        with tempfile.TemporaryDirectory() as td:
            client=cs.Servant(self.limits["port"],time.monotonic()+15,lambda:None)
            client.connect()
            session=SimpleNamespace(end=time.monotonic()+15,check_stop=lambda:None,dir=Path(td),colourspace_client=client)
            try:
                for jid in (1,2):
                    rows=cs.acquire(session,self.job|{"id":jid},self.limits,lambda:None,lambda r,s:None)
                    self.assertEqual(len(rows),2)
                self.assertEqual(self.connections,1)
            finally:client.close()
    def test_remote_restart_validation(self):
        job={"session":"a"*32,"id":2,"op":"colourspace_restart"}
        self.assertEqual(x36.validate_job(job,"a"*32,1),job)
        self.assertIsNone(x36.validate_job(job,"a"*32,2))
        for extra in ({"port":1234},{"command":"init profile"},{"path":"C:/anything"}):
            with self.assertRaises(x36.BridgeError):x36.validate_job(job|extra,"a"*32,1)

    def test_restart_persistent_connection(self):
        with tempfile.TemporaryDirectory() as td:
            shader=Path(td)/x36.SHADER
            shader.write_bytes(b"original")
            events=[]
            def local(command,**kwargs):
                events.append(command)
                return "verified" if command=="measurement_begin raw" else "ok"
            session=SimpleNamespace(colourspace=self.limits|{"connect_first":True,"auto_restart":True,"quoted_xml":False},
                original=b"original",shader=shader,end=time.monotonic()+30,check_stop=lambda:None,
                stop_event=threading.Event(),local=local,restore=lambda **_:events.append("restore"),
                dir=Path(td),colourspace_client=None)
            old=cs.Servant(self.limits["port"],session.end,session.check_stop)
            old.connect()
            session.colourspace_client=old
            try:
                result=x36.Session.restart_colourspace(session)
                self.assertEqual(result["status"],"ok")
                self.assertTrue(result["restored_baseline"])
                self.assertTrue(result["connected"])
                self.assertEqual(result["black_cleanup"]["status"],"acknowledged")
                self.assertIsNone(old.sock)
                self.assertEqual(self.connections,2)
                self.assertEqual(events,["measurement_idle","restore","measurement_begin raw","measurement_verify","measurement_verify","measurement_end","restore"])
                self.assertIn("<area>100.000000</area>",self.wire[-3])
                self.assertIn("<red>0</red>\n<green>0</green>\n<blue>0</blue>",self.wire[-1])
                rows=cs.acquire(session,self.job,self.limits,lambda:None,lambda r,s:None)
                self.assertEqual(len(rows),2)
                self.assertEqual(self.connections,2)
            finally:
                old.close()
                if session.colourspace_client:session.colourspace_client.close()

    def test_restart_requires_local_opt_in(self):
        session=SimpleNamespace(colourspace={"connect_first":True})
        with self.assertRaisesRegex(x36.BridgeError,"local --colourspace-auto-restart"):
            x36.Session.restart_colourspace(session)

    def test_restart_unconfirmed_black_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            shader=Path(td)/x36.SHADER
            shader.write_bytes(b"original")
            session=SimpleNamespace(colourspace=self.limits|{"connect_first":True,"auto_restart":True,"quoted_xml":False},
                original=b"original",shader=shader,end=time.monotonic()+30,check_stop=lambda:None,
                stop_event=threading.Event(),local=lambda command,**_: "verified" if command=="measurement_begin raw" else "ok",
                restore=lambda **_:None,colourspace_client=None)
            with patch.object(cs.Servant,"blank",return_value={"status":"unconfirmed"}):
                result=x36.Session.restart_colourspace(session)
            self.assertEqual(result["status"],"error")
            self.assertTrue(result["requires_local_inspection"])
            self.assertFalse(result["connected"])

    def test_missing_optional_echo(self):
        client=cs.Servant(20102,time.monotonic()+1,lambda:None)
        response=ET.fromstring("<CS_RMC><result><x>.3127</x><y>.329</y><Y>100</Y></result></CS_RMC>")
        with patch.object(client,"send",return_value=response):
            row=client.measure({"rgb":[520,520,520]},idx=1)
            self.assertFalse(row["rgb_echo_verified"])
            self.assertFalse(row["idx_echo_verified"])
            self.assertEqual(row["Y"],100)
    def test_limits(self):
        for patch in ({"rgb":[1023,0,0]},{"rgb":[0,0,0],"background":[1023,0,0]},{"rgb":[0,0,0],"area":101},{"rgb":[True,0,0]},{"rgb":[0,0,0],"path":"anything"}):
            with self.assertRaises(ValueError):cs.validate(self.job|{"patches":[patch]},self.limits)
        with self.assertRaises(ValueError):cs.validate(self.job|{"shader_commit":"b"*40},self.limits)
        with self.assertRaises(x36.BridgeError):x36.validate_job(self.job|{"path":"anything"},"a"*32,0)
        self.assertIsNone(x36.validate_job(self.job,"b"*32,0))
    def test_connect_diagnostics(self):
        client=cs.Servant(20102,time.monotonic()+1,lambda:None)
        with patch.object(socket,"create_connection",side_effect=TimeoutError):
            with self.assertRaisesRegex(cs.ServantError,"TCP connect: TimeoutError"):
                client.connect()
    def test_response_diagnostics(self):
        client=cs.Servant(20102,time.monotonic()+1,lambda:None)
        client.sock=SimpleNamespace(recv=lambda _:b"")
        with self.assertRaisesRegex(cs.ServantError,"measurement response header: ConnectionError .*0/4 bytes"):
            client.recv(4,time.monotonic()+1,"measurement response header")
        with self.assertRaisesRegex(cs.ServantError,"measurement response payload: TimeoutError .*0/12 bytes"):
            client.recv(12,time.monotonic()-1,"measurement response payload")
    def test_pq(self):
        self.assertEqual(cs.pq_encode(100),520)
        self.assertAlmostEqual(cs.pq_decode(520),100,delta=1)
    def test_cancelled(self):
        with tempfile.TemporaryDirectory() as td:
            def cancel():raise x36.StopRequested()
            session=SimpleNamespace(end=time.monotonic()+15,check_stop=cancel,dir=Path(td))
            with self.assertRaises(x36.StopRequested):
                cs.acquire(session,self.job,self.limits,lambda:None,lambda r,s:None)
            self.assertEqual(self.messages.count("measurement"),1)
            self.assertIn("<red>0</red>\n<green>0</green>\n<blue>0</blue>",self.wire[-1])
            self.assertEqual(session.colourspace_blank_result["status"],"acknowledged")
    def test_pending_reply_blank_not_confirmed(self):
        client=cs.Servant(20102,time.monotonic()+1,lambda:None)
        client.sock=SimpleNamespace()
        client.pending_reply=True
        with patch.object(client,"send") as send:
            result=client.blank()
        self.assertEqual(result["status"],"unconfirmed")
        self.assertEqual(send.call_args.args[0],"measurement")
        self.assertEqual(send.call_args.args[1],{"red":0,"green":0,"blue":0,"bits":10,"mode":"FULL"})
        self.assertFalse(send.call_args.kwargs.get("reply",False))
class IdleControllerTest(unittest.TestCase):
    def run_batch(self,variant,fail=False,graph=True,missing=False,candidate=False,reload_fail=False,auto_restart=False,unsafe_black=False):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            shader=root/"EOTF_Boost_X36.fx"
            shader.write_bytes(b"test shader")
            events=[]
            state={"enabled":False}
            def local(command,**kwargs):
                events.append(command)
                if command=="status":
                    return "technique_found effects_enabled "+("technique_enabled baseline_rendered" if state["enabled"] else "technique_disabled")+" colourspace_idle_v2 colourspace_uniforms_v1"
                if command=="measurement_idle":
                    self.assertFalse(state["enabled"])
                if command=="measurement_reload_idle":
                    self.assertFalse(state["enabled"])
                    self.assertEqual(shader.read_bytes(),b"candidate shader")
                    if reload_fail:raise x36.BridgeError("simulated reload failure")
                if command=="reload":self.fail("Normal reload is incompatible with disabled measurement preset")
                if command=="measurement_prepare":
                    self.assertFalse(state["enabled"])
                    state["enabled"]=True
                if command=="measurement_uniforms":
                    self.assertTrue(state["enabled"])
                    return "available ShowOSD"+(" ShowAPLGraph" if graph else "")
                if command.startswith("set_job "):
                    self.assertTrue(state["enabled"])
                    self.assertEqual("ShowAPLGraph" in command,graph)
                if command.startswith("measurement_begin "):
                    self.assertEqual(state["enabled"],variant=="shader")
                    return ("verified ShowOSD=0"+(" ShowAPLGraph=0" if graph else "")) if variant=="shader" else "verified"
                if command=="measurement_verify":
                    self.assertEqual(state["enabled"],variant=="shader")
                if command=="measurement_end":
                    state["enabled"]=False
                return "ok"
            session=SimpleNamespace(colourspace={"max_patches":32,"max_patch_nits":1500,
                "max_bg_nits":400,"max_area":100,"quoted_xml":False,"auto_restart":auto_restart},
                colourspace_client=SimpleNamespace(sock=object()),benchmark=None,dir=root,shader=shader,current_hash=x36.sha(shader.read_bytes()),
                check_stop=lambda:None,stop_event=SimpleNamespace(wait=lambda _:None),
                local=local,restore=lambda **_:self.assertFalse(state["enabled"]))
            def replace(data):
                self.assertFalse(state["enabled"])
                shader.write_bytes(data);session.current_hash=x36.sha(data)
            def restore(**_):
                self.assertFalse(state["enabled"])
                if shader.read_bytes()!=b"test shader":replace(b"test shader")
            session.replace=replace
            session.restore=restore
            job={"id":1,"variant":variant,"patches":[{"rgb":[520,520,520]}],"warmup_ms":0}
            if missing:job["settings"]={"EnablePQHDRLUT":False}
            if candidate:job["shader_commit"]="a"*40
            def restart():
                self.assertFalse(state["enabled"])
                self.assertEqual(shader.read_bytes(),b"test shader")
                events.append("restart")
                return {"status":"ok","connected":True}
            session.restart_colourspace=restart
            def acquire(session,job,limits,verify,save,quoted):
                events.append("acquire")
                verify()
                if fail:
                    save([{"Y":100}],"partial")
                    session.colourspace_client.sock=None
                    session.colourspace_blank_result={"status":"unconfirmed" if unsafe_black else "acknowledged"}
                    raise ConnectionError("simulated failure")
                save([{"Y":100}],"completed")
            with patch.object(cs,"acquire",acquire),patch.object(x36,"fetch_shader",return_value=b"candidate shader"):
                result=x36.Session.execute_measurement(session,job)
            self.assertFalse(state["enabled"])
            self.assertTrue(result["restored_baseline"])
            self.assertEqual(result["status"],"error" if fail or missing or reload_fail else "ok")
            if auto_restart and fail:
                self.assertEqual(events.count("acquire"),1)
                self.assertEqual(result["rows"],[{"Y":100}])
                self.assertEqual("automatic_restart" in result,not unsafe_black)
                if not unsafe_black:self.assertLess(events.index("measurement_end"),events.index("restart"))
                else:self.assertTrue(result["requires_local_inspection"])
            self.assertEqual(shader.read_bytes(),b"test shader")
            if candidate:
                self.assertIn("measurement_reload_idle",events)
                if not reload_fail:
                    self.assertLess(events.index("measurement_reload_idle"),events.index("measurement_prepare"))
                    self.assertEqual(result["shader_sha256"],x36.sha(b"candidate shader"))
            if missing:
                self.assertEqual(result["message"],"Requested measurement setting missing: EnablePQHDRLUT")
                self.assertFalse(any(e.startswith("set_job ") for e in events))
            if variant=="shader" and not graph and not missing:
                self.assertEqual(result["absent_overlay_uniforms"],["ShowAPLGraph"])
            self.assertEqual("measurement_prepare" in events,variant=="shader" and not reload_fail)
            if not reload_fail:self.assertIn("measurement_end",events)
    def test_auto_restart_preserves_partial_rows(self):self.run_batch("raw",fail=True,auto_restart=True)
    def test_auto_restart_skips_unconfirmed_black(self):self.run_batch("raw",fail=True,auto_restart=True,unsafe_black=True)
    def test_raw_never_enables(self):self.run_batch("raw")
    def test_shader_restores_disabled(self):self.run_batch("shader")
    def test_failed_probe_restores_disabled(self):self.run_batch("shader",True)
    def test_compiled_out_graph(self):self.run_batch("shader",graph=False)
    def test_missing_explicit_setting(self):self.run_batch("shader",missing=True)
    def test_candidate_reload_before_activation(self):self.run_batch("shader",candidate=True)
    def test_candidate_failed_reload_restores_source(self):self.run_batch("shader",candidate=True,reload_fail=True)

if __name__=="__main__":unittest.main()
