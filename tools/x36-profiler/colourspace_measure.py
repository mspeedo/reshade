"""Measurement-only ColourSpace Servant client for X36 Bridge (10-bit PQ FULL).
No independent mailbox, remote host, shell, profile erasure or file access.
"""
import csv
import math
import socket
import struct
import time
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

def number(v, lo, hi):
    if type(v) not in (int,float) or not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError("Invalid measurement value")
    return v

def pq_encode(nits):
    p=(nits/10000)**(2610/16384)
    return round(1023*((3424/4096+2413/128*p)/(1+2392/128*p))**(2523/32))

def pq_decode(code):
    p=(code/1023)**(32/2523)
    return 10000*(max(p-3424/4096,0)/(2413/128-2392/128*p))**(16384/2610)

def nominal_y(rgb):
    return sum(w*pq_decode(c) for w,c in zip((.2627,.678,.0593),rgb))

def rgb(value, cap):
    if not isinstance(value,list) or len(value)!=3 or any(type(c)!=int or not 0<=c<=pq_encode(cap) for c in value):
        raise ValueError("RGB must be three 10-bit PQ codes within local limit")
    return value

def validate(job, limits):
    if job.get("variant") not in ("raw","shader"):
        raise ValueError("variant must be raw or shader")
    if job["variant"]=="raw" and (job.get("settings") or job.get("shader_commit")):
        raise ValueError("Raw measurements cannot specify shader or settings")
    patches=job.get("patches")
    if not isinstance(patches,list) or not 1<=len(patches)<=limits["max_patches"]:
        raise ValueError("Invalid patch count")
    result=[]
    for patch in patches:
        if not isinstance(patch,dict) or set(patch)-{"rgb","background","area","pos_x","pos_y","label"} or "rgb" not in patch:
            raise ValueError("Invalid patch fields")
        p={"rgb":rgb(patch["rgb"],limits["max_patch_nits"]),
           "background":rgb(patch.get("background",[0,0,0]),limits["max_bg_nits"]),
           "area":number(patch.get("area",10),0.1,limits["max_area"]),
           "pos_x":number(patch.get("pos_x",50),0,100),
           "pos_y":number(patch.get("pos_y",50),0,100)}
        label=patch.get("label","")
        if not isinstance(label,str) or len(label)>64 or any(ord(c)<32 for c in label):
            raise ValueError("Invalid label")
        p["label"]=label
        result.append(p)
    return result

class ServantError(RuntimeError):
    """Sanitized stage diagnostics; never include arbitrary peer data."""

class Servant:
    def __init__(self, port, deadline, check_stop, quoted=False):
        self.port,self.deadline,self.check_stop,self.quoted=port,deadline,check_stop,quoted
        self.sock=None
        self.pending_reply=False
        self.write_failed=False
    def connect(self):
        self.close()
        self.pending_reply=False
        self.write_failed=False
        try:
            self.sock=socket.create_connection(("127.0.0.1",self.port),timeout=5)
            self.sock.settimeout(.5)
        except OSError as e:
            raise ServantError(f"TCP connect: {type(e).__name__}") from e
        print("ColourSpace: TCP connected",flush=True)
    def close(self):
        if self.sock:
            self.sock.close()
            self.sock=None
    def check(self,deadline):
        self.check_stop()
        if time.monotonic()>=deadline:
            raise TimeoutError("ColourSpace timeout")
    def recv(self,n,deadline,stage="response"):
        b=bytearray()
        while len(b)<n:
            try:
                self.check(deadline)
                try: part=self.sock.recv(n-len(b))
                except socket.timeout: continue
                if not part: raise ConnectionError("ColourSpace disconnected")
                b.extend(part)
            except OSError as e:
                raise ServantError(f"{stage}: {type(e).__name__} ({len(b)}/{n} bytes)") from e
        return bytes(b)
    def send(self,tag,fields=None,command=None,reply=False):
        deadline=min(self.deadline,time.monotonic()+60)
        self.check(deadline)
        e=ET.Element(tag)
        if command is not None:e.text="\n"+command+"\n"
        for k,v in (fields or {}).items():ET.SubElement(e,k).text=str(v)
        if fields:ET.indent(e,space="")
        root='<CS_RMC version="1">' if self.quoted else '<CS_RMC version=1>'
        data=('<?xml version="1.0" encoding="UTF-8" ?>\n'+root+'\n'+ET.tostring(e,encoding="unicode")+'\n</CS_RMC>').encode("utf-8")
        if reply and self.pending_reply:raise ServantError("Previous ColourSpace response still pending")
        if reply:self.pending_reply=True
        try:
            self.sock.sendall(struct.pack("!i",len(data)))
            self.sock.sendall(data)
        except OSError as e:
            self.write_failed=True
            raise ServantError(f"{tag} send: {type(e).__name__}") from e
        print(f"ColourSpace: sent {tag} ({len(data)} XML bytes)",flush=True)
        if not reply:return
        n=struct.unpack("!I",self.recv(4,deadline,tag+" response header"))[0]
        if not 0<n<=65536:raise ServantError("Invalid ColourSpace response frame length")
        payload=self.recv(n,deadline,tag+" response payload")
        self.pending_reply=False
        raw=payload.decode("utf-8-sig").strip("\x00\r\n ")
        print(f"ColourSpace: received {tag} response ({n} XML bytes)",flush=True)
        if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():raise ValueError("Unexpected XML declaration")
        raw=re.sub(r'(<CS_RMC\s+version\s*=\s*)1(?=\s|>)',r'\g<1>"1"',raw,count=1)
        root=ET.fromstring(raw)
        if root.tag!="CS_RMC":raise ValueError("Invalid ColourSpace response")
        return root
    def window(self,on):
        self.send("command",command="calWindow "+("on" if on else "off"))
    def geometry(self,p):
        self.send("patchSize",{"diag":0,"area":f'{p["area"]:.6f}',"posX":f'{p["pos_x"]:.6f}',"posY":f'{p["pos_y"]:.6f}'})
    def background(self,p):
        self.send("bgColour",dict(zip(("red","green","blue"),p["background"]))|{"bits":10})
    def measure(self,p,idx=None):
        codes=p["rgb"]
        fields=dict(zip(("red","green","blue"),codes))
        if idx is not None:fields["idx"]=idx
        root=self.send("measurement",fields|{"bits":10,"mode":"FULL"},reply=True)
        result=root.find("result")
        if result is None:raise ValueError("No ColourSpace result")
        echo=[result.findtext(c) for c in ("red","green","blue")]
        if any(v is not None for v in echo) and (any(v is None for v in echo) or [int(v) for v in echo]!=codes):
            raise ValueError("ColourSpace RGB echo mismatch")
        returned_idx=result.findtext("idx")
        if idx is not None and returned_idx is not None and int(returned_idx)!=idx:raise ValueError("Measurement index mismatch")
        if result.findtext("bits") is not None and int(result.findtext("bits"))!=10:raise ValueError("Bit depth mismatch")
        if result.findtext("mode") is not None and result.findtext("mode").strip().upper()!="FULL":raise ValueError("Range mismatch")
        x,y,Y=(float(result.findtext(k)) for k in ("x","y","Y"))
        if not all(math.isfinite(v) for v in (x,y,Y)) or not 0<=x<=1 or not 0<=y<=1 or x+y>1.0001 or Y<0 or (Y>0 and y<=0):
            raise ValueError("Invalid xyY")
        return {"x":x,"y":y,"Y":Y,"X":x*Y/y if y else None,"Z":max(0,1-x-y)*Y/y if y else None,
                "rgb_echo_verified":all(v is not None for v in echo),"idx_echo_verified":idx is not None and returned_idx is not None,
                "bits_echo_verified":result.findtext("bits") is not None,"range_echo_verified":result.findtext("mode") is not None}
    def blank(self):
        # Use the known-working v5 black measurement, not calWindow off.
        # Cleanup is bounded and ignores cooperative cancellation/lease expiry.
        # Never mistake an outstanding bright-patch reply for a black reply.
        if self.sock is None or self.write_failed:
            return {"status":"unconfirmed","reason":"Connection unavailable or incomplete request"}
        old_deadline,old_check=self.deadline,self.check_stop
        self.deadline=time.monotonic()+15
        self.check_stop=lambda:None
        try:
            self.geometry({"area":100,"pos_x":50,"pos_y":50})
            self.background({"background":[0,0,0]})
            if self.pending_reply:
                self.send("measurement",{"red":0,"green":0,"blue":0,"bits":10,"mode":"FULL"})
                return {"status":"unconfirmed","reason":"Black requested; previous response pending"}
            reading=self.measure({"rgb":[0,0,0]})
            return {"status":"acknowledged","rgb_echo_verified":reading["rgb_echo_verified"]}
        except Exception:
            return {"status":"unconfirmed","reason":"Black cleanup failed or timed out"}
        finally:
            self.deadline,self.check_stop=old_deadline,old_check

def acquire(session, job, limits, verify, save, quoted=False):
    patches=validate(job,limits)
    persistent=getattr(session,"colourspace_client",None)
    client=persistent or Servant(limits["port"],min(session.end,time.monotonic()+600),session.check_stop,quoted)
    client.deadline=min(session.end,time.monotonic()+600)
    client.check_stop=session.check_stop
    window=limits.get("cal_window",False)
    success=False
    session.colourspace_blank_result={"status":"not_attempted"}
    rows=[]
    fields=["index","time_utc","label","red","green","blue","bg_red","bg_green","bg_blue","area","pos_x","pos_y","input_Y_nits","background_Y_nits","x","y","Y","X","Z","elapsed_s","rgb_echo_verified","idx_echo_verified","bits_echo_verified","range_echo_verified"]
    file=session.dir/("colourspace-"+str(job["id"])+".csv")
    try:
        if persistent:
            if client.sock is None:raise ServantError("Persistent connection lost; restart bridge before DogeGen")
        else:client.connect()
        if window:client.window(True)
        # Delay, stabilization and probe integration are deliberately configured
        # in ColourSpace itself; a delay after a measurement is not a settling delay.
        with file.open("x",encoding="utf-8",newline="") as f:
            writer=csv.DictWriter(f,fieldnames=fields)
            writer.writeheader()
            last_geo=None;last_bg=None
            for i,p in enumerate(patches):
                session.check_stop()
                verify()
                geo=(p["area"],p["pos_x"],p["pos_y"])
                if geo!=last_geo:client.geometry(p);last_geo=geo
                if p["background"]!=last_bg:client.background(p);last_bg=p["background"]
                t=time.monotonic()
                result=client.measure(p,idx=(job["id"]-1)*64+i+1)
                verify()
                row={"index":i,"time_utc":datetime.now(timezone.utc).isoformat(),"label":p["label"],
                     **dict(zip(("red","green","blue"),p["rgb"])),**dict(zip(("bg_red","bg_green","bg_blue"),p["background"])),
                     "area":p["area"],"pos_x":p["pos_x"],"pos_y":p["pos_y"],
                     "input_Y_nits":nominal_y(p["rgb"]),"background_Y_nits":nominal_y(p["background"]),
                     "elapsed_s":round(time.monotonic()-t,4),**result}
                rows.append(row)
                safe=dict(row)
                if safe["label"].startswith(("=","+","-","@")):safe["label"]="'"+safe["label"]
                writer.writerow(safe);f.flush()
                save(rows,"partial")
                print("ColourSpace",i+1,"/",len(patches),"Y =",round(row["Y"],4),flush=True)
        success=True
    finally:
        # Do this before final publication and shader rollback. Do not hide the
        # calibration window afterwards: that could restore a nonblack patch.
        blank=client.blank()
        session.colourspace_blank_result=blank
        if blank["status"]!="acknowledged":
            print("WARNING: BLACK PATCH NOT CONFIRMED. Blank DogeGen locally now.",flush=True)
        else:print("ColourSpace: full-field black acknowledged",flush=True)
        if not persistent or not success or blank["status"]!="acknowledged":client.close()
        if success and blank["status"]!="acknowledged":raise ServantError("Black cleanup not confirmed; blank DogeGen locally now")
    save(rows,"completed")
    return rows
