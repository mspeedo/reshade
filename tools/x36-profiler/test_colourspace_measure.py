import socket
import struct
import threading
import time
import unittest
import xml.etree.ElementTree as ET
import tempfile
from pathlib import Path
from types import SimpleNamespace
import colourspace_measure as cs
import x36_bridge as x36

class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.server=socket.socket()
        self.server.bind(("127.0.0.1",0))
        self.server.listen()
        self.server.settimeout(3)
        self.messages=[]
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
                with conn:
                    f=conn.makefile("rb")
                    while True:
                        n=f.read(4)
                        if not n:break
                        size=struct.unpack("!I",n)[0]
                        raw=f.read(size).decode().replace("version=1>","version=\"1\">")
                        root=ET.fromstring(raw);e=root[0];self.messages.append(e.tag)
                        if e.tag=="measurement":
                            response=ET.Element("CS_RMC",version="1");out=ET.SubElement(response,"result")
                            for name in ("red","green","blue","bits","mode"):
                                ET.SubElement(out,name).text=e.findtext(name)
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
            self.assertEqual(self.messages.count("measurement"),2)
    def test_limits(self):
        for patch in ({"rgb":[1023,0,0]},{"rgb":[0,0,0],"background":[1023,0,0]},{"rgb":[0,0,0],"area":101},{"rgb":[True,0,0]},{"rgb":[0,0,0],"path":"anything"}):
            with self.assertRaises(ValueError):cs.validate(self.job|{"patches":[patch]},self.limits)
        with self.assertRaises(ValueError):cs.validate(self.job|{"shader_commit":"b"*40},self.limits)
        with self.assertRaises(x36.BridgeError):x36.validate_job(self.job|{"path":"anything"},"a"*32,0)
        self.assertIsNone(x36.validate_job(self.job,"b"*32,0))
    def test_pq(self):
        self.assertEqual(cs.pq_encode(100),520)
        self.assertAlmostEqual(cs.pq_decode(520),100,delta=1)
    def test_cancelled(self):
        with tempfile.TemporaryDirectory() as td:
            def cancel():raise x36.StopRequested()
            session=SimpleNamespace(end=time.monotonic()+15,check_stop=cancel,dir=Path(td))
            with self.assertRaises(x36.StopRequested):
                cs.acquire(session,self.job,self.limits,lambda:None,lambda r,s:None)
            self.assertNotIn("measurement",self.messages)
if __name__=="__main__":unittest.main()
