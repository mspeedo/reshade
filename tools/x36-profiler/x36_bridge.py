#!/usr/bin/env python3
"""Manually launched, X36-only profiling bridge. No remote shell or arbitrary file access."""
import argparse
import base64
import csv
import getpass
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import statistics
import subprocess
import sys
import time
import threading
import urllib.error
import urllib.request
import x36_benchmark as benchmark

SOURCE = "mspeedo/QD-OLED-APL-FIXER"
SHADER = "EOTF_Boost_X36.fx"
PREFIX = "x36-bridge"
MAX_SHADER = 1024 * 1024
MAX_REPLY = 32 * 1024 * 1024
RULES = {
    "EnableEOTFBoost": (0, 1, "b"),
    "EnableHighlightDetailRecovery": (0, 1, "b"),
    "EnableNeuralSharpen": (0, 1, "b"),
    "EnableColorPreservingBoostMode": (0, 1, "b"),
    "EnablePQHDRLUT": (0, 1, "b"),
    "ShowOSD": (0, 1, "b"),
    "NeuralSharpenIntensity": (0, 2, "f"),
    "NeuralSharpenMotionBoost": (0, 2, "f"),
    "TransitionSpeed": (0, 2, "f"),
    "HDRSaturationPercent": (0, 150, "i"),
    "APLMeasurementRate": (0, 240, "i"),
    "MaxAPLBoostStrength": (0, 1, "f"),
    "BoostRollOffShape": (.25, 4, "f"),
}

class BridgeError(Exception):
    pass

class StopRequested(Exception):
    pass

class SessionGuard:
    """Permanent guard file, transient OS byte lock; Windows releases it on process death."""
    def __init__(self,path):
        self.path=path
        self.file=None
    def acquire(self):
        import msvcrt
        check_local(self.path)
        f=self.path.open("a+b")
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            f.close()
            raise BridgeError("Another X36 Bridge session is running") from None
        self.file=f
    def release(self):
        if self.file is not None:
            # Closing the descriptor releases the byte lock, even on abnormal exit.
            self.file.close()
            self.file=None

def fresh_legacy_lease(root):
    try:
        parts=bounded_read(root/"lease.txt",1024).decode("ascii").split()
        expiry=int(parts[2])
        return len(parts)==3 and time.time()<expiry<=time.time()+60
    except (OSError,ValueError,IndexError,BridgeError):
        return False

def keyboard_stop(stop):
    import msvcrt
    while not stop.wait(.1):
        try:
            if msvcrt.kbhit():
                key=msvcrt.getwch()
                if key in ("\x00","\xe0"):
                    if msvcrt.kbhit():msvcrt.getwch()
                elif key.casefold()=="q":
                    stop.set()
                    return
        except OSError:
            return

def recovery_matches(current,backup,journal):
    if current==backup:return True
    if not isinstance(journal,dict):return False
    hashes=journal.get("allowed_current",[])
    return (journal.get("schema")==1 and journal.get("original_sha256")==sha(backup)
            and isinstance(hashes,list) and sha(current) in hashes)

def sha(data):
    return hashlib.sha256(data).hexdigest()

def check_local(path):
    # Reject symlinks/junctions for the controlled file and its parents.
    for p in (path, *path.parents):
        try:
            s = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
            raise BridgeError("Reparse points are not supported in bridge paths")
    return path

def atomic_write(path, data):
    tmp = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(.05)
    finally:
        if tmp.exists():
            tmp.unlink()

def json_bytes(obj):
    return (json.dumps(obj, indent=2, allow_nan=False) + "\n").encode()

def bounded_read(path, limit):
    check_local(path)
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise BridgeError("File exceeds bridge limit")
    return data

def validate_job(obj, session, last):
    if not isinstance(obj, dict) or obj.get("session") != session:
        return None
    jid = obj.get("id")
    if type(jid) is not int or jid <= last or jid > 1000000000:
        return None
    op = obj.get("op")
    if op not in ("status", "test", "restore", "finish", "diagnostics", "reload", "batch", "compiler_stats"):
        raise BridgeError("Unsupported operation")
    if op == "batch":
        allowed = {"session","id","op","baseline","candidates","settings","seconds","warmup_ms","raw","repeat_promising","target_metric","timings"}
        if set(obj)-allowed:
            raise BridgeError("Unknown batch fields")
        baseline=obj.get("baseline")
        candidates=obj.get("candidates")
        if not isinstance(baseline,str) or not re.fullmatch(r"[a-f0-9]{40}",baseline):
            raise BridgeError("Batch requires a full baseline commit SHA")
        if not isinstance(candidates,list) or not 1<=len(candidates)<=5:
            raise BridgeError("Batch accepts 1-5 candidates")
        if any(not isinstance(x,str) or not re.fullmatch(r"[a-f0-9]{40}",x) for x in candidates):
            raise BridgeError("Invalid batch candidate commit")
        if baseline in candidates or len(set(candidates))!=len(candidates):
            raise BridgeError("Batch commits must be distinct")
        if type(obj.get("repeat_promising",True)) is not bool or type(obj.get("timings",False)) is not bool:
            raise BridgeError("Invalid repeat or timings flag")
        target=obj.get("target_metric","technique_ms")
        if not isinstance(target,str) or not re.fullmatch(r"technique_ms|pass:[A-Za-z0-9_]{1,64}",target):
            raise BridgeError("Invalid target metric")
        test={"session":session,"id":jid,"op":"test","shader_commit":baseline}
        test.update({k:obj[k] for k in ("settings","seconds","warmup_ms","raw") if k in obj})
        validate_job(test,session,last)
        return obj
    if set(obj) - {"session", "id", "op", "shader_commit", "settings", "seconds", "warmup_ms", "raw"}:
        raise BridgeError("Unknown job fields")
    if op == "reload":
        if set(obj)-{"session","id","op","shader_commit"}:
            raise BridgeError("Invalid reload fields")
        commit=obj.get("shader_commit")
        if commit is not None and (not isinstance(commit,str) or not re.fullmatch(r"[a-f0-9]{40}",commit)):
            raise BridgeError("Invalid shader commit")
        return obj
    if op != "test":
        if set(obj) != {"session", "id", "op"}:
            raise BridgeError("Unexpected job fields")
        return obj
    commit = obj.get("shader_commit")
    if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)):
        raise BridgeError("Shader commit must be a full lowercase Git SHA")
    settings = obj.get("settings", {})
    if not isinstance(settings, dict) or len(settings) > len(RULES):
        raise BridgeError("Invalid settings")
    for name, value in settings.items():
        if name not in RULES or type(value) not in (int, float, bool):
            raise BridgeError("Unsupported setting")
        lo, hi, kind = RULES[name]
        if not lo <= value <= hi or not math.isfinite(value) or kind in ("i","b") and int(value) != value:
            raise BridgeError("Setting outside allowed range")
        if type(value) is bool and kind != "b":
            raise BridgeError("Boolean supplied for numeric setting")
    seconds, warm = obj.get("seconds", 10), obj.get("warmup_ms", 1000)
    if type(seconds) is not int or not 1 <= seconds <= 30 or type(warm) is not int or not 0 <= warm <= 10000:
        raise BridgeError("Invalid profile duration or warmup")
    if type(obj.get("raw", False)) is not bool:
        raise BridgeError("Invalid raw flag")
    return obj

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BridgeError("HTTP redirect refused")

class Mailbox:
    def __init__(self, repo, token):
        if not re.fullmatch(r"mspeedo/[A-Za-z0-9_.-]+", repo):
            raise BridgeError("Use a dedicated private repository in your mspeedo account")
        self.repo, self.token = repo, token
        self.cancel_event=None
        self.opener = urllib.request.build_opener(NoRedirect())
        meta = self.api("")
        if not meta.get("private"):
            raise BridgeError("Mailbox must be private")
        self.branch = meta["default_branch"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", self.branch):
            raise BridgeError("Unsupported mailbox branch")
        # Never use the shader or workbench repository as a job mailbox.
        if repo.lower() in (SOURCE.lower(), "mspeedo/reshade", "mspeedo/workbench"):
            raise BridgeError("Use a separate mailbox repository")
    def api(self, suffix, method="GET", body=None, allow404=False):
        if self.cancel_event is not None and self.cancel_event.is_set():raise StopRequested()
        req = urllib.request.Request(
            "https://api.github.com/repos/" + self.repo + suffix,
            data=json_bytes(body) if body is not None else None, method=method,
            headers={"Authorization":"Bearer "+self.token, "Accept":"application/vnd.github+json",
                     "X-GitHub-Api-Version":"2022-11-28","User-Agent":"X36Bridge/1"})
        try:
            with self.opener.open(req, timeout=10) as res:
                data = res.read(2*1024*1024+1)
                if len(data)>2*1024*1024:
                    raise BridgeError("Mailbox response too large")
                return json.loads(data)
        except urllib.error.HTTPError as e:
            if allow404 and e.code == 404:
                return None
            raise BridgeError("GitHub API HTTP "+str(e.code)) from None
        except (urllib.error.URLError, TimeoutError):
            raise BridgeError("GitHub connection failed") from None
    def get(self, name):
        return self.api("/contents/"+PREFIX+"/"+name+"?ref="+self.branch, allow404=True)
    def request(self):
        meta=self.get("request.json")
        if meta is None:
            return None
        if meta.get("size", 0)>8192 or meta.get("encoding")!="base64":
            raise BridgeError("Request file too large or invalid")
        return json.loads(base64.b64decode(meta["content"]))
    def put(self, name, data):
        if len(data)>450000:
            raise BridgeError("Mailbox file too large")
        for attempt in range(6):
            old=self.get(name)
            body={"message":"X36 bridge: "+name, "branch":self.branch,
                  "content":base64.b64encode(data).decode("ascii")}
            if old is not None:
                body["sha"]=old["sha"]
            try:
                self.api("/contents/"+PREFIX+"/"+name, "PUT", body)
                return
            except BridgeError as e:
                if not any("HTTP "+str(code) in str(e) for code in (409,429,502,503,504)) or attempt==5:
                    raise
                delay=min(2.0,.2*(2**attempt))
                if self.cancel_event is not None:
                    if self.cancel_event.wait(delay):raise StopRequested()
                else:time.sleep(delay)
    def status(self, obj):
        self.put("status.json",json_bytes(obj))
    def upload(self, name, data):
        # Split on line boundaries, so connector clients can inspect text directly.
        if len(data)>MAX_REPLY:
            raise BridgeError("Profile data exceeds upload limit")
        parts=[]
        while data:
            cut=min(400000,len(data))
            if cut<len(data):
                cut=data.rfind(b"\n",0,cut)+1
                if cut<=0:
                    raise BridgeError("Oversized log line")
            parts.append(data[:cut]);data=data[cut:]
        if not parts:
            parts=[b""]
        paths=[]
        for i,part in enumerate(parts):
            p=name if len(parts)==1 else name+".part"+str(i+1).zfill(3)
            self.put(p,part);paths.append(PREFIX+"/"+p)
        return paths

def fetch_shader(commit):
    if not re.fullmatch(r"[a-f0-9]{40}",commit):
        raise BridgeError("Invalid source commit")
    url="https://raw.githubusercontent.com/"+SOURCE+"/"+commit+"/Shaders/"+SHADER
    try:
        with urllib.request.build_opener(NoRedirect()).open(url,timeout=10) as res:
            data=res.read(MAX_SHADER+1)
    except (urllib.error.URLError, TimeoutError):
        raise BridgeError("Shader download failed") from None
    if len(data)>MAX_SHADER or b"technique EOTF_Boost_1D_APL_LUT" not in data:
        raise BridgeError("Unexpected shader file")
    data.decode("utf-8-sig")
    return data

def percentile(values, p):
    s=sorted(values)
    i=(len(s)-1)*p
    j=int(i)
    return s[j]+(s[min(j+1,len(s)-1)]-s[j])*(i-j)

def summarize(values):
    if not values:
        return None
    return {"n":len(values),"mean":statistics.mean(values),"median":statistics.median(values),
            "p95":percentile(values,.95),"p99":percentile(values,.99),"max":max(values),"min":min(values)}

def profile_report(folder, root):
    folder=check_local(folder)
    if folder.parent.resolve()!=root.resolve() or not folder.is_dir():
        raise BridgeError("Unexpected profiler output directory")
    files={n:bounded_read(folder/n,MAX_REPLY) for n in ("frames.csv","passes.csv","session.txt")}
    frames=list(csv.DictReader(io.StringIO(files["frames.csv"].decode("utf-8-sig"))))
    passes=list(csv.DictReader(io.StringIO(files["passes.csv"].decode("utf-8-sig"))))
    from collections import Counter, defaultdict
    by_frame=defaultdict(dict)
    for p in passes:
        by_frame[p["frame"]][p["pass_name"]]=p
    valid=[r for r in frames if r["status"]=="ok" and r.get("overlay_open","0")=="0"]
    names=sorted({n for r in valid for n in by_frame[r["frame"]]})
    metrics={}
    for k in ("technique_ms","sum_pass_ms","outside_pass_ms","previous_present_interval_ms"):
        metrics[k]=summarize([float(r[k]) for r in valid if r.get(k)])
    metrics["passes"]={n:summarize([float(by_frame[r["frame"]][n]["pass_ms"]) for r in valid if n in by_frame[r["frame"]]]) for n in names}
    h,m="HL_Extract_And_Bilateral_H","Main_Boost"
    pairs=[(float(by_frame[r["frame"]][h]["pass_ms"]),float(by_frame[r["frame"]][m]["pass_ms"]))
           for r in valid if h in by_frame[r["frame"]] and m in by_frame[r["frame"]]]
    if pairs:
        a,b=zip(*pairs)
        metrics["hl_h_plus_main_ms"]=summarize([x+y for x,y in pairs])
        try: metrics["hl_h_main_correlation"]=statistics.correlation(a,b)
        except statistics.StatisticsError: metrics["hl_h_main_correlation"]=None
    # Compact per-frame measurements include pass durations and inter-pass gaps.
    out=io.StringIO(newline="")
    cols=["frame","elapsed_ms","previous_present_interval_ms","marker","overlay_open","status","technique_ms",
          "sum_pass_ms","outside_pass_ms",*RULES]
    writer=csv.writer(out)
    writer.writerow(cols+[n+suffix for n in names for suffix in ("_ms","_gap_before_ms")])
    for r in frames:
        p=by_frame[r["frame"]]
        writer.writerow([r.get(k,"") for k in cols]+[p.get(n,{}).get(k,"") for n in names for k in ("pass_ms","gap_before_ms")])
    report={"submitted":len(frames),"valid_without_overlay":len(valid),"statuses":dict(Counter(r["status"] for r in frames)),
            "metrics_ms":metrics,"first_settings":{k:valid[0].get(k,"") for k in RULES} if valid else {},
            "last_settings":{k:valid[-1].get(k,"") for k in RULES} if valid else {}}
    fixed={"frame","read_frame","elapsed_ms","unix_us","previous_present_interval_ms","marker",
           "overlay_open","status","technique_ms","sum_pass_ms","outside_pass_ms"}
    context_keys=sorted(set(valid[0])-fixed) if valid else []
    signature={k:valid[0].get(k,"") for k in context_keys} if valid else {}
    stable=bool(valid) and all(all(r.get(k,"")==v for k,v in signature.items()) for r in valid)
    data=benchmark.capture_metrics(valid,by_frame,names)
    api=re.search(r"^API: (DX11|DX12|other)\r?$",files["session.txt"].decode("utf-8-sig",errors="replace"),re.M)
    signature["api"]=api.group(1) if api else "unknown"
    report["capture_context"]=signature
    report["capture_context_stable"]=stable
    report["robust_metrics_ms"]=benchmark.metric_stats(data)
    return report,out.getvalue().encode(),files,{"data":data,"signature":signature,"stable":stable}

# Locally selected log only: no arbitrary remote filesystem read.
LOG_HEADER=re.compile(r"^(?:\d{4}-\d\d-\d\dT)?\d\d:\d\d:\d\d:\d{3}\s+\[\s*\d+\]\s+\|\s*(ERROR|WARN|INFO|DEBUG)\s*\|\s*(.*)$")
def compiler_diagnostics(data):
    """Keep complete error records, including multiline compiler output, and compiler warnings."""
    records=[]
    current=None
    for line in data.splitlines():
        m=LOG_HEADER.match(line)
        if m:
            if current is not None:records.append(current)
            current=[m.group(1),m.group(2),line]
        elif current is not None:
            current[2]+="\n"+line
        elif line.strip():
            # A bounded tail may begin inside an error block; retain it explicitly.
            current=["ERROR","leading continuation",line]
    if current is not None:records.append(current)
    selected=[r[2] for r in records if r[0]=="ERROR" or
              (r[0]=="WARN" and re.search(r"compil|shader|effect|preprocess|error",r[1],re.I))]
    return ("\n\n".join(selected)+"\n") if selected else "No compiler errors or compiler warnings found in selected log.\n"

def discover_log(shader):
    candidates=[]
    for parent in list(shader.parents)[:5]:
        for pattern in ("ReShade.log","ReShade.log[0-9]*","dxgi.log","d3d11.log","d3d12.log"):
            for p in parent.glob(pattern):
                try:
                    if p.is_file():candidates.append((p.stat().st_mtime,p))
                except OSError:pass
    return max(candidates,key=lambda x:x[0])[1] if candidates else None

class Session:
    def __init__(self,box,shader,pid,minutes,log_path,recover_original=False):
        self.box,self.shader,self.pid=box,shader,pid
        self.log_path=log_path
        self.last_diagnostics=None
        self.root=check_local(Path(os.environ["LOCALAPPDATA"])/"X36Bridge")
        self.root.mkdir(parents=True,exist_ok=True)
        self.session=secrets.token_hex(16)
        self.dir=self.root/self.session
        self.dir.mkdir()
        self.lock=self.root/"active.lock" # compatibility marker for old bridge versions
        self.guard=SessionGuard(self.root/"session.guard")
        self.backup=shader.with_name("."+SHADER+".bridge-original.bak")
        self.journal=shader.with_name("."+SHADER+".bridge-state.json")
        self.recover_original=recover_original
        self.recovery_reload=False
        self.touched=False
        self.last_job=0
        self.stop_event=threading.Event()
        self.box.cancel_event=self.stop_event
        self.original=None
        self.current_hash=None
        self.end=time.monotonic()+minutes*60
        self.expiry=int(time.time()+minutes*60)
        self.seq=0
        self.owns_lock=False
        self.ready=False
        self.heartbeat_stop=threading.Event()
        self.heartbeat_thread=None
        self.lease_lock=threading.Lock()
    def lease(self,cleanup=False):
        if not cleanup and time.monotonic()>=self.end:
            raise BridgeError("Session expired")
        expiry=min(self.expiry+30,int(time.time())+30) if not cleanup else int(time.time())+30
        with self.lease_lock:
            atomic_write(self.root/"lease.txt",f"{self.session} {self.pid} {expiry}\n".encode())
    def heartbeat(self):
        while not self.heartbeat_stop.wait(3):
            try:self.lease()
            except Exception:return
    def check_stop(self):
        if self.stop_event.is_set():raise StopRequested()
        if time.monotonic()>=self.end:raise StopRequested()
    def write_journal(self,hashes):
        atomic_write(self.journal,json_bytes({"schema":1,"original_sha256":sha(self.original),
                                              "allowed_current":list(dict.fromkeys(hashes)),
                                              "touched":self.touched}))
    def start(self):
        self.guard.acquire()
        if self.lock.exists():
            check_local(self.lock)
            # If this was a guard-aware version, acquiring the Windows lock
            # proves the process has exited. Do not wait for its lease.
            marker=bounded_read(self.lock,1024).decode("ascii",errors="replace")
            modern=bool(re.fullmatch(r"v2 [a-f0-9]{32}",marker))
            if not modern and fresh_legacy_lease(self.root):
                raise BridgeError("Previous legacy session lease is still live; close the old bridge or let its short lease expire")
            self.lock.unlink()
            print("Removed stale session marker.",flush=True)
        fd=os.open(self.lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
        self.owns_lock=True
        with os.fdopen(fd,"w") as f:
            f.write("v2 "+self.session)
        data=bounded_read(self.shader,MAX_SHADER)
        if self.backup.exists():
            backup=bounded_read(self.backup,MAX_SHADER)
            journal=None
            try:journal=json.loads(bounded_read(self.journal,8192))
            except (OSError,ValueError,BridgeError):pass
            if not recovery_matches(data,backup,journal) and not self.recover_original:
                raise BridgeError("Original backup differs from current shader and cannot be verified; use --recover-original only if you want to restore that backup")
            if data!=backup:
                # A verified previous transaction (or explicit local recovery) can
                # safely restore the original; retain the backup until clean exit.
                atomic_write(self.shader,backup)
                data=backup
            self.recovery_reload=True
            print("Recovered original shader from interrupted session.",flush=True)
        else:
            atomic_write(self.backup,data)
        self.original=data;self.current_hash=sha(data)
        self.touched=self.recovery_reload
        self.write_journal([self.current_hash])
        self.lease()
        self.heartbeat_thread=threading.Thread(target=self.heartbeat,daemon=True);self.heartbeat_thread.start()
        # The mailbox is usable even if no effect runtime or compiled shader exists.
        self.publish("ready",0,addon_connected=False)
        self.diagnostics()
        print("Session:",self.session,flush=True)
        print("Tell ChatGPT the mailbox repository and session ID. Keep the game running.",flush=True)
        print("Press Q or Ctrl+C to stop cleanly (including during a test).",flush=True)
    def diagnostics(self):
        if self.log_path is None:
            return {"log_available":False,"message":"No ReShade log selected"}
        try:
            path=check_local(self.log_path)
            with path.open("rb") as f:
                f.seek(0,2);size=f.tell();limit=16*1024*1024
                f.seek(max(0,size-limit))
                data=f.read(limit)
            log=compiler_diagnostics(data.decode("utf-8-sig",errors="replace"))
            # Preserve compiler text and source positions; redact the locally known
            # home path and game directory, which are irrelevant to compilation.
            for path in (str(Path.home()),str(self.log_path.parent)):
                if path:log=re.sub(re.escape(path),"<local-path>",log,flags=re.I)
            if size>limit:log="[Earlier log bytes omitted; last 16 MiB scanned.]\n"+log
            raw=log.encode("utf-8")
            if len(raw)>MAX_REPLY:
                raw=b"[Earlier diagnostics omitted due to size limit.]\n"+raw[-MAX_REPLY+128:]
            digest=sha(raw)
            if digest!=self.last_diagnostics:
                paths=self.box.upload("diagnostics/"+self.session+"/"+digest[:16]+"/compiler-errors.txt",raw)
                self.box.put("diagnostics.json",json_bytes({"session":self.session,"files":paths,
                    "log_available":True,"truncated":size>limit,"sha256":digest}))
                self.last_diagnostics=digest
            return {"log_available":True,"diagnostics":"x36-bridge/diagnostics.json"}
        except (BridgeError,OSError) as e:
            return {"log_available":False,"message":"ReShade log unavailable or upload failed"}
    def publish(self,state,jid,**extra):
        self.box.status({"schema":2,"capabilities":["batch","compiler_stats","robust_metrics"],"session":self.session,"state":state,"last_job":jid,
                         "expires_unix":self.expiry,"shader_sha256":self.current_hash,**extra})
    def local(self,command,timeout=65,cleanup=False):
        if not cleanup:self.check_stop()
        self.lease(cleanup)
        if not (self.dir/"ready.txt").exists():
            raise BridgeError("Game add-on not connected; compiler diagnostics remain available")
        self.ready=True
        self.seq+=1
        atomic_write(self.dir/"command.txt",f"{self.seq} {command}\n".encode("ascii"))
        result=self.dir/(str(self.seq)+".result")
        deadline=time.monotonic()+timeout
        next_cleanup_lease=time.monotonic()+3
        while time.monotonic()<deadline:
            now=time.monotonic()
            if not cleanup:self.check_stop()
            if cleanup and now>=next_cleanup_lease:
                self.lease(True)
                next_cleanup_lease=now+3
            if result.exists():
                raw=bounded_read(result,32768).decode("utf-8",errors="strict").splitlines()
                if len(raw)<2 or raw[0]!="ok":
                    raise BridgeError("Game add-on rejected or failed operation")
                return raw[1]
            if cleanup:time.sleep(.25)
            else:self.stop_event.wait(.25)
        raise BridgeError("Game add-on operation timed out")
    def replace(self,data):
        old=bounded_read(self.shader,MAX_SHADER)
        if sha(old)!=self.current_hash:
            raise BridgeError("Shader changed outside bridge; refusing to overwrite")
        self.touched=True
        target_hash=sha(data)
        # Journal BEFORE replacement so a forced termination at either side of
        # os.replace can be recovered without overwriting unrelated user edits.
        self.write_journal([self.current_hash,target_hash])
        atomic_write(self.shader,data)
        self.current_hash=target_hash
        self.write_journal([self.current_hash])
    def restore(self,cleanup=False):
        if self.original is None:
            return
        if self.current_hash!=sha(self.original):
            self.replace(self.original)
            if self.ready:self.local("reload",cleanup=cleanup)
        if self.ready:self.local("restore",timeout=10,cleanup=cleanup)
    def compiler_stats(self):
        try:
            self.local("compiler_stats",timeout=12)
            raw=bounded_read(self.dir/(str(self.seq)+".compiler.csv"),128*1024)
            rows=list(csv.DictReader(io.StringIO(raw.decode("ascii"))))
            if not rows or len(rows)>192:
                raise BridgeError("Invalid compiler statistics count")
            fields=("bytecode_bytes","reflection_available","instructions","temp_registers","temp_arrays",
                    "texture_samples","texture_loads","static_flow","dynamic_flow","barriers","interlocked",
                    "texture_stores","threads_x","threads_y","threads_z","shared_bytes")
            cleaned=[]
            for row in rows:
                if set(row)!={"pass","stage",*fields} or not re.fullmatch(r"[A-Za-z0-9_]{1,128}",row["pass"]) or row["stage"] not in ("vs","ps","cs"):
                    raise BridgeError("Invalid compiler statistics record")
                values={}
                for k in fields:
                    v=row[k]
                    if v=="" or v is None:
                        values[k]=None
                    elif re.fullmatch(r"[0-9]{1,12}",v):
                        values[k]=int(v)
                    else:raise BridgeError("Invalid compiler statistic")
                if values["reflection_available"] not in (0,1):
                    raise BridgeError("Invalid reflection flag")
                cleaned.append({"pass":row["pass"],"stage":row["stage"],**values})
            return {"available":any(r["reflection_available"] for r in cleaned),
                    "kind":"D3D bytecode reflection; not hardware counters",
                    "shader_sha256":self.current_hash,"passes":cleaned}
        except (BridgeError,OSError,UnicodeError,ValueError,TypeError):
            return {"available":False,"reason":"Compiler reflection unavailable on this runtime"}
    def execute(self,job):
        self.check_stop()
        op=job["op"]
        if self.recovery_reload and op=="test":
            self.local("reload")
            self.recovery_reload=False
        if op=="diagnostics":
            return {"status":"ok",**self.diagnostics()}
        if op=="compiler_stats":
            return {"status":"ok","compiled_shader_stats":self.compiler_stats()}
        if op=="status":
            try:
                status=self.local("status",timeout=10)
                return {"status":"ok","addon_connected":True,"technique_status":status,**self.diagnostics()}
            except BridgeError:
                return {"status":"ok","addon_connected":False,**self.diagnostics()}
        if op=="reload":
            commit=job.get("shader_commit")
            if commit:
                data=fetch_shader(commit)
                self.check_stop()
                if sha(data)!=self.current_hash:self.replace(data)
            try:
                status=self.local("reload")
                self.recovery_reload=False
                return {"status":"ok","reload":status,"shader_commit":commit,**self.diagnostics()}
            except BridgeError as e:
                return {"status":"error","message":str(e),"shader_commit":commit,**self.diagnostics()}
        if op=="restore":
            self.restore()
            return {"status":"ok","restored":True}
        if op=="finish":
            return {"status":"ok","finish":True}
        if op=="batch":
            return self.execute_batch(job)
        report,_=self.capture_test(job,"results/"+self.session+"/"+str(job["id"])+"/")
        return report
    def capture_test(self,job,base,reset_settings=False,upload_timings=True):
        self.check_stop()
        if self.recovery_reload:
            self.local("reload")
            self.recovery_reload=False
        commit=job.get("shader_commit")
        if commit:
            data=fetch_shader(commit)
            self.check_stop()
            if sha(data)!=self.current_hash:
                self.replace(data)
                try:self.local("reload")
                except BridgeError:
                    # Roll back a failed compile before allowing another test.
                    self.restore()
                    raise BridgeError("Candidate failed reload; original restored")
        settings=job.get("settings",{})
        self.check_stop()
        if reset_settings:self.local("restore",timeout=10)
        if settings:
            command="set "+" ".join(f"{n} {float(v):.9g}" for n,v in settings.items())
            self.local(command,timeout=10)
        compiled=self.compiler_stats()
        seconds=job.get("seconds",10);warm=job.get("warmup_ms",1000)
        folder=Path(self.local(f"profile {seconds} {warm}",timeout=seconds+35))
        report,compact,raw,analysis=profile_report(folder,Path(os.environ["LOCALAPPDATA"])/"X36Profiler")
        if report["valid_without_overlay"]==0 or not report["robust_metrics_ms"].get("technique_ms"):
            raise BridgeError("No valid gameplay timing samples")
        # Write summary first, so it remains accessible even if optional raw transfer fails.
        report.update({"status":"ok","shader_commit":commit,"shader_sha256":self.current_hash,
                       "requested_settings":settings,"seconds":seconds,"warmup_ms":warm,
                       "compiled_shader_stats":compiled})
        self.box.put(base+"summary.json",json_bytes(report))
        report["timing_files"]=self.box.upload(base+"timings.csv",compact) if upload_timings else []
        if job.get("raw",False):
            report["raw_files"]={n:self.box.upload(base+n,data) for n,data in raw.items()}
        return report,analysis
    def execute_batch(self,job):
        root="results/"+self.session+"/"+str(job["id"])+"/"
        seconds=job.get("seconds",10);warm=job.get("warmup_ms",2000)
        settings=job.get("settings",{})
        target=job.get("target_metric","technique_ms")
        baseline=job["baseline"];candidates=job["candidates"]
        max_runs=1+len(candidates)*(4 if job.get("repeat_promising",True) else 2)
        minimum=(1+2*len(candidates))*(seconds+warm/1000+3)+20
        if self.end-time.monotonic()<minimum:
            raise BridgeError("Not enough session time for complete initial batch")
        steps=[];comparisons=[]
        error=None
        def capture(commit,label):
            self.check_stop()
            if len(steps)>=max_runs or self.end-time.monotonic()<seconds+warm/1000+15:
                raise BridgeError("Batch capture budget or remaining session time exhausted")
            index=len(steps)+1
            base=root+"steps/"+str(index).zfill(2)+"/"
            print("Batch capture",index,label,commit[:12],flush=True)
            test={"shader_commit":commit,"settings":settings,"seconds":seconds,"warmup_ms":warm,
                  "raw":job.get("raw",False)}
            report,analysis=self.capture_test(test,base,reset_settings=True,upload_timings=job.get("timings",False))
            step={"index":index,"label":label,"shader_commit":commit,"shader_sha256":report["shader_sha256"],
                  "summary":PREFIX+"/"+base+"summary.json","timing_files":report["timing_files"],
                  "valid_without_overlay":report["valid_without_overlay"],
                  "total_median_ms":report["metrics_ms"]["technique_ms"]["median"],
                  "target_median_ms":(report["robust_metrics_ms"].get(target) or {}).get("median")}
            if "compiled_shader_stats" in report:step["compiler_stats_available"]=report["compiled_shader_stats"]["available"]
            if "raw_files" in report:step["raw_files"]=report["raw_files"]
            steps.append(step)
            self.box.put(root+"progress.json",json_bytes({"completed_steps":len(steps),
                         "last_step":index,"comparisons":len(comparisons)}))
            if not analysis["stable"]:
                raise BridgeError("Capture context changed during batch run")
            return analysis,index
        restored=False
        try:
            a,ai=capture(baseline,"A")
            for candidate in candidates:
                b,bi=capture(candidate,"B")
                c,ci=capture(baseline,"A")
                first=benchmark.compare(a,b,c,target)
                first["steps"]=[ai,bi,ci]
                comparison_path=root+"comparison-"+str(len(comparisons)+1).zfill(2)+"-initial.json"
                self.box.put(comparison_path,json_bytes(first))
                def compact_comparison(value,path):
                    return {k:v for k,v in value.items() if k not in ("raw","filtered")} | {"details":PREFIX+"/"+path}
                item={"shader_commit":candidate,"initial":compact_comparison(first,comparison_path),"decision":first["decision"]}
                comparisons.append(item)
                if first["decision"]=="promising" and job.get("repeat_promising",True):
                    if self.end-time.monotonic()>=2*(seconds+warm/1000+8)+20:
                        b2,bi2=capture(candidate,"B_repeat")
                        c2,ci2=capture(baseline,"A_repeat")
                        repeat=benchmark.compare(c,b2,c2,target)
                        repeat["steps"]=[ci,bi2,ci2]
                        repeat_path=root+"comparison-"+str(len(comparisons)).zfill(2)+"-repeat.json"
                        self.box.put(repeat_path,json_bytes(repeat))
                        item["repeat"]=compact_comparison(repeat,repeat_path)
                        item["decision"]="repeatable_gain" if repeat["decision"]=="promising" else "not_repeatable"
                        c,ci=c2,ci2
                    else:item["decision"]="promising_not_repeated"
                a,ai=c,ci
                self.box.put(root+"comparisons.json",json_bytes(comparisons))
        except (BridgeError,OSError,ValueError,KeyError) as e:
            error=str(e) if isinstance(e,BridgeError) else type(e).__name__
        finally:
            if not self.stop_event.is_set() and time.monotonic()<self.end:
                try:
                    self.restore()
                    restored=True
                except (BridgeError,OSError) as exc:
                    # No more remote operations if rollback cannot be confirmed.
                    self.stop_event.set()
                    raise StopRequested() from exc
        return {"status":"error" if error else "ok","message":error,"baseline":baseline,
                "target_metric":target,"steps":steps,"comparisons":comparisons,
                "restored":restored,"completed_captures":len(steps)}
    def loop(self):
        last=0
        while not self.stop_event.is_set() and time.monotonic()<self.end:
            self.lease()
            try:
                obj=self.box.request()
                job=validate_job(obj,self.session,last)
            except (BridgeError,ValueError,TypeError) as e:
                print("Mailbox read/validation:",str(e),flush=True)
                self.stop_event.wait(3);continue
            self.check_stop()
            if job:
                last=job["id"]
                self.last_job=last
                print("Running job",last,job["op"],flush=True)
                self.publish("running",last)
                try:
                    result=self.execute(job)
                except (BridgeError,OSError,ValueError,KeyError) as e:
                    # Report only controlled error messages; never expose local filesystem paths.
                    result={"status":"error","message":str(e) if isinstance(e,BridgeError) else type(e).__name__,**self.diagnostics()}
                    print("Job failed:",result["message"],flush=True)
                result.update({"session":self.session,"id":last})
                self.box.put("results/"+self.session+"/"+str(last)+"/result.json",json_bytes(result))
                if job["op"]=="finish":break
                self.publish("ready",last,result="results/"+self.session+"/"+str(last)+"/result.json")
            connected=(self.dir/"ready.txt").exists()
            if connected and not self.ready:
                self.ready=True
                self.publish("ready",last,addon_connected=True)
            self.diagnostics()
            self.stop_event.wait(3)
    def close(self):
        # Do not let a second Q or Ctrl+C interrupt local rollback.
        self.stop_event.set()
        self.heartbeat_stop.set()
        if self.heartbeat_thread:self.heartbeat_thread.join()
        if not self.owns_lock:
            self.guard.release()
            return
        print("Stopping bridge; restoring original shader and settings...",flush=True)
        restored=False
        runtime_restored=None
        try:
            if self.original is not None:
                if self.current_hash!=sha(self.original):
                    self.replace(self.original)
                restored=sha(bounded_read(self.shader,MAX_SHADER))==sha(self.original)
                if (self.dir/"ready.txt").exists():
                    try:
                        # Shutdown preempts a pending profile/reload in the new add-on.
                        self.local("shutdown "+str(int(self.touched)),timeout=35,cleanup=True)
                        runtime_restored=True
                    except Exception:
                        runtime_restored=False
                        print("Game reload/settings restoration not confirmed. Restart the game or reload ReShade.",flush=True)
                elif self.touched:
                    runtime_restored=False
                    print("Game add-on disconnected; reload ReShade to use the restored file.",flush=True)
                if restored and runtime_restored is not False:
                    self.backup.unlink(missing_ok=True)
                    self.journal.unlink(missing_ok=True)
        except Exception:
            print("Automatic restore could not be fully confirmed. Original backup retained.",flush=True)
        finally:
            # Release local control first, independent of GitHub availability.
            for path in (self.root/"lease.txt",self.lock):
                try:path.unlink(missing_ok=True)
                except OSError:pass
            self.box.cancel_event=None
            try:
                self.publish("closed",self.last_job,original_restored=restored,runtime_restored=runtime_restored)
            except Exception:
                print("Local session closed; mailbox close status could not be published.",flush=True)
            finally:
                self.guard.release()
                self.owns_lock=False
        print("Session closed. No more remote operations.",flush=True)

def self_test():
    sid="a"*32
    j={"session":sid,"id":1,"op":"test","shader_commit":"b"*40,"settings":{"EnableNeuralSharpen":True,"HDRSaturationPercent":120},"seconds":3}
    assert validate_job(j,sid,0)==j
    assert validate_job(j,sid,1) is None
    assert validate_job(j,"c"*32,0) is None
    for bad in [{"shader_commit":"../x"}, {"settings":{"Other":1}}, {"settings":{"NeuralSharpenIntensity":3}}, {"seconds":1000}, {"op":"shell"}, {"path":"C:/"}]:
        try: validate_job(j|bad,sid,0)
        except BridgeError: pass
        else: raise AssertionError("Unsafe job accepted")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)/"test.fx";atomic_write(p,b"original");atomic_write(p,b"new");assert p.read_bytes()==b"new"
    assert recovery_matches(b"original",b"original",None)
    assert not recovery_matches(b"edited",b"original",None)
    assert recovery_matches(b"candidate",b"original",{"schema":1,"original_sha256":sha(b"original"),"allowed_current":[sha(b"candidate")]})
    assert not recovery_matches(b"unrelated",b"original",{"schema":1,"original_sha256":sha(b"original"),"allowed_current":[sha(b"candidate")]})
    if os.name=="nt":
        with tempfile.TemporaryDirectory() as td:
            guard_path=Path(td)/"session.guard"
            first=SessionGuard(guard_path);first.acquire()
            second=SessionGuard(guard_path)
            try:
                second.acquire()
            except BridgeError:
                pass
            else:
                second.release();raise AssertionError("Concurrent session accepted")
            finally:first.release()
            second.acquire();second.release()
            assert guard_path.exists()
    benchmark.self_test()
    batch={"session":sid,"id":2,"op":"batch","baseline":"b"*40,"candidates":["c"*40],"seconds":3}
    assert validate_job(batch,sid,1)==batch
    for bad in [{"candidates":[]},{"candidates":["b"*40]},{"candidates":["../x"]},
                {"candidates":["c"*40]*6},{"settings":{"Other":1}},
                {"target_metric":"../x"},{"repeat_promising":1},{"seconds":31},{"path":"C:/"}]:
        try:validate_job(batch|bad,sid,1)
        except BridgeError:pass
        else:raise AssertionError("Unsafe batch accepted")
    batch_self_test()
    assert summarize([1,2,3])["median"]==2
    sample="12:00:00:001 [ 1234] | INFO  | unrelated\n12:00:00:002 [ 1234] | ERROR | Failed to compile 'X.fx':\nX.fx(10, 4): error X3000\n12:00:00:003 [ 1234] | WARN  | Successfully compiled 'Y.fx' with warnings:\nwarning X4000\n12:00:00:004 [ 1234] | INFO  | unrelated secret"
    diag=compiler_diagnostics(sample)
    assert "X3000" in diag and "X4000" in diag and "unrelated" not in diag
    assert validate_job({"session":sid,"id":2,"op":"reload","shader_commit":"b"*40},sid,1)
    assert validate_job({"session":sid,"id":2,"op":"diagnostics"},sid,1)
    assert validate_job({"session":sid,"id":2,"op":"compiler_stats"},sid,1)
    sample='"Game.exe","42","Console","1","1 K"\n"game.EXE","43","Console","1","1 K"\n"OtherGame.exe","99","Console","1","1 K"\n"Game.exe","invalid"'
    assert parse_processes(sample,"Game.exe")==[42,43]
    assert parse_processes(sample,"OtherGame.exe")==[99]
    assert parse_processes("INFO: No tasks are running","Game.exe")==[]
    print("Bridge self-test passed")

def batch_self_test():
    from types import SimpleNamespace
    A="a"*40;B="b"*40;C="c"*40
    class Mock:
        def __init__(self,fail=None,rollback_fail=False):
            self.session="d"*32
            self.end=time.monotonic()+3600
            self.stop_event=threading.Event()
            self.calls=[]
            self.writes={}
            self.box=SimpleNamespace(put=lambda p,d:self.writes.update({p:json.loads(d)}))
            self.fail=fail
            self.rollback_fail=rollback_fail
            self.restored=False
        def check_stop(self):
            if self.stop_event.is_set():raise StopRequested()
        def restore(self):
            if self.rollback_fail:raise BridgeError("simulated rollback error")
            self.restored=True
        def capture_test(self,job,base,reset_settings=False,upload_timings=True):
            assert reset_settings and not upload_timings
            commit=job["shader_commit"]
            self.calls.append(commit)
            if commit==self.fail:raise BridgeError("simulated capture error")
            t={A:.24,B:.23,C:.25}[commit]
            rows=[{"technique_ms":t,"pass:Main_Boost":t/2} for _ in range(150)]
            analysis={"data":rows,"signature":{"mode":"test"},"stable":True}
            return {"shader_sha256":sha(commit.encode()),"timing_files":[],"valid_without_overlay":150,
                    "metrics_ms":{"technique_ms":{"median":t}},"robust_metrics_ms":benchmark.metric_stats(rows)},analysis
    job={"id":1,"baseline":A,"candidates":[B,C],"settings":{}}
    mock=Mock()
    result=Session.execute_batch(mock,job)
    assert mock.calls==[A,B,A,B,A,C,A]
    assert result["status"]=="ok" and result["restored"] and mock.restored
    assert [r["decision"] for r in result["comparisons"]]==["repeatable_gain","regression"]
    assert result["completed_captures"]==7
    mock=Mock(fail=B)
    result=Session.execute_batch(mock,job)
    assert result["status"]=="error" and result["restored"] and mock.restored
    assert mock.calls==[A,B]
    mock=Mock(rollback_fail=True)
    try:Session.execute_batch(mock,job)
    except StopRequested:assert mock.stop_event.is_set()
    else:raise AssertionError("Batch rollback failure did not stop session")
    mock=Mock();mock.end=time.monotonic()+1
    try:Session.execute_batch(mock,job)
    except BridgeError:assert not mock.calls
    else:raise AssertionError("Batch accepted insufficient session budget")

def parse_processes(text, name):
    """Match exact executable image names, not substrings or localized status text."""
    matches=[]
    for row in csv.reader(io.StringIO(text)):
        if len(row)>=2 and row[0].casefold()==name.casefold():
            try:
                pid=int(row[1])
                if 1<=pid<=0xffffffff:matches.append(pid)
            except ValueError:
                pass
    return sorted(set(matches))

def find_game(name, wait_seconds):
    if not re.fullmatch(r"[A-Za-z0-9_. -]+\.exe",name,re.I):
        raise BridgeError("Use the exact executable image name, e.g. Game.exe, not a path")
    deadline=time.monotonic()+wait_seconds
    tasklist=Path(os.environ["SystemRoot"])/"System32"/"tasklist.exe"
    while True:
        proc=subprocess.run([str(tasklist),"/FO","CSV","/NH","/FI","IMAGENAME eq "+name],
                            capture_output=True,text=True,encoding="mbcs",errors="replace",
                            timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
        if proc.returncode:
            raise BridgeError("Windows process enumeration failed")
        matches=parse_processes(proc.stdout,name)
        if len(matches)==1:
            return matches[0]
        if len(matches)>1:
            raise BridgeError("Multiple matching game processes; select one using --pid")
        if time.monotonic()>=deadline:
            raise BridgeError("Game process not found: "+name)
        time.sleep(min(2,max(0,deadline-time.monotonic())))

def main():
    parser=argparse.ArgumentParser(description="Manual X36 shader profiling bridge")
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--repo",help="Dedicated private GitHub mailbox (mspeedo/name)")
    target=parser.add_mutually_exclusive_group()
    target.add_argument("--game",help="Exact running Windows executable name, e.g. Game.exe")
    target.add_argument("--pid",type=int,help="Explicit running game process ID")
    parser.add_argument("--wait-game",type=int,default=0,metavar="SECONDS",help="Wait up to this many seconds for --game (0-300)")
    parser.add_argument("--minutes",type=int,help="Session duration, 1-60 minutes (default 20)")
    parser.add_argument("--log",type=Path,help="Local ReShade log path; auto-detected if omitted")
    parser.add_argument("--token-file",type=Path,help="Local file containing mailbox-only GitHub token; otherwise X36_BRIDGE_TOKEN or prompt")
    parser.add_argument("--yes",action="store_true",help="Authorize this manually launched session without interactive prompts")
    parser.add_argument("--recover-original",action="store_true",help="Explicitly restore a previous unverified original backup before starting")
    args=parser.parse_args()
    if args.self_test:
        self_test();return
    if os.name!="nt":raise BridgeError("Windows only")
    if not 0<=args.wait_game<=300:raise BridgeError("Wait must be 0-300 seconds")
    if args.wait_game and not args.game:raise BridgeError("--wait-game requires --game")
    folder=Path(sys.executable if getattr(sys,"frozen",False) else __file__).absolute().parent
    shader=check_local(folder/SHADER)
    if not shader.is_file():
        raise BridgeError("Place the bridge beside EOTF_Boost_X36.fx")
    print("X36 Bridge: only this shader and its supported ReShade settings can be changed.")
    print("Private mailbox receives profile timing data and compiler diagnostics. No screen captures, other files or shell access.")
    repo=args.repo
    if not repo:
        if args.yes:raise BridgeError("--yes requires --repo")
        repo=input("Private mailbox repository (mspeedo/name): ").strip()
    if args.token_file:
        token=bounded_read(args.token_file.expanduser().absolute(),8192).decode("utf-8-sig").strip()
    else:
        token=os.environ.get("X36_BRIDGE_TOKEN","").strip()
    if not token:
        if args.yes:raise BridgeError("Set X36_BRIDGE_TOKEN or use --token-file")
        token=getpass.getpass("Fine-grained GitHub token (mailbox Contents read/write): ").strip()
    if not token or any(c.isspace() for c in token):raise BridgeError("Invalid token")
    if args.pid is not None:
        pid=args.pid
    elif args.game:
        print("Looking for game:",args.game,flush=True)
        pid=find_game(args.game,args.wait_game)
        print("Selected game PID:",pid,flush=True)
    else:
        if args.yes:raise BridgeError("--yes requires --game or --pid")
        pid=int(input("Game process ID (Task Manager > Details): ").strip())
    minutes=args.minutes if args.minutes is not None else (20 if args.yes else int(input("Session minutes (1-60, default 20): ").strip() or "20"))
    if not 1<=minutes<=60 or not 1<=pid<=0xffffffff:
        raise BridgeError("Invalid session settings")
    log=check_local(args.log.expanduser().absolute()) if args.log else discover_log(shader)
    if not args.yes and args.log is None:
        chosen=input("ReShade log path (Enter = "+(str(log) if log else "no log") + "): ").strip().strip('"')
        if chosen:log=check_local(Path(chosen).expanduser().absolute())
    print("Compiler errors and warnings from the selected log will be sent to the private mailbox.")
    if not args.yes and input("Type START to authorize this temporary session: ").strip().casefold()!="start":
        return
    box=Mailbox(repo,token)
    session=Session(box,shader,pid,minutes,log,args.recover_original)
    # Cooperative shutdown also works in a CMD batch: no asynchronous Python
    # exception can interrupt an atomic file transaction or the rollback.
    signals=[signal.SIGINT]
    if hasattr(signal,"SIGBREAK"):signals.append(signal.SIGBREAK)
    old_handlers={sig:signal.signal(sig,lambda *_:session.stop_event.set()) for sig in signals}
    keys=threading.Thread(target=keyboard_stop,args=(session.stop_event,),daemon=True)
    keys.start()
    try:
        session.start();session.loop()
    except (KeyboardInterrupt,StopRequested):
        print("\nStop requested.",flush=True)
    finally:
        try:session.close()
        finally:
            session.stop_event.set()
            keys.join(timeout=1)
            for sig,handler in old_handlers.items():signal.signal(sig,handler)

if __name__=="__main__":
    exit_code=0
    try: main()
    except Exception as e:
        print("Bridge error:",str(e))
        exit_code=1
    except KeyboardInterrupt:
        exit_code=130
    if getattr(sys,"frozen",False) and "--self-test" not in sys.argv and "--yes" not in sys.argv:
        input("Press Enter to close.")
    raise SystemExit(exit_code)
