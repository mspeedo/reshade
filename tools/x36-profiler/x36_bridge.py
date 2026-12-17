#!/usr/bin/env python3
"""Manually launched ReShade control and X36 profiling bridge. No remote shell or arbitrary file access."""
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
import struct
import zlib
import subprocess
import sys
import time
import threading
import urllib.error
import urllib.request
import colourspace_measure
import deploy, warp_report, zipfile, bridge_update

SOURCE = "mspeedo/QD-OLED-APL-FIXER"
SHADER = "EOTF_Boost_X36.fx"
CANDIDATE = "EOTF_Boost_X36_BridgeCandidate.fx"
CANDIDATE_TECHNIQUE = "EOTF_Boost_1D_APL_LUT_BridgeCandidate"
PREFIX = "x36-bridge"
MAX_SHADER = 1024 * 1024
MAX_REPLY = 32 * 1024 * 1024
# Legacy timing columns, not a control allowlist.
REPORT_SETTINGS = [
    "EnableEOTFBoost",
    "EnableHighlightDetailRecovery",
    "EnableNeuralSharpen",
    "EnableColorPreservingBoostMode",
    "EnablePQHDRLUT",
    "ShowOSD",
    "NeuralSharpenIntensity",
    "NeuralSharpenMotionBoost",
    "TransitionSpeed",
    "HDRSaturationPercent",
    "APLMeasurementRate",
    "MaxAPLBoostStrength",
    "BoostRollOffShape",
    "BoostRollOff",
    "ShowAPLGraph",
    "EnablePerceptualColorBoost",
    "PerceptualColorBoostStrength",
    "EnableFixedColorVolumeBoost",
    "ColorVolumePeakNits",
    "ColorVolumeLuminanceRecoveryPercent",
    "EnableColorVolumeICtCp"
]
class BridgeError(Exception):
    pass

class RestorationError(BridgeError):
    pass

class JobCancelled(Exception):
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

CONFIG_OPS = {"config_get", "config_set", "config_reload", "performance_mode_set"}
COMPILE_OPS = {"preprocessor_list","preprocessor_set","preprocessor_clear","preset_get","preset_list","preset_load","preset_save"}
CONTROL_OPS = COMPILE_OPS | {"techniques", "uniforms", "uniform_metadata", "technique_set", "uniform_get", "uniform_set", "effects_set"} | CONFIG_OPS

def valid_control_name(value):
    return isinstance(value, str) and 0 < len(value.encode("utf-8")) <= 512 and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)

def valid_number(value):
    return type(value) in (int, float, bool) and (type(value) is not int or abs(value) <= 2**53) and math.isfinite(value)

def config_elements(value):
    items = value if isinstance(value, list) else [value]
    if not 1 <= len(items) <= 64:
        raise BridgeError("Invalid ReShade configuration payload")
    result = []
    for item in items:
        if type(item) is bool:
            text = "1" if item else "0"
        elif type(item) is int:
            text = str(item)
        elif type(item) is float and math.isfinite(item):
            text = format(item, ".17g")
        elif type(item) is str:
            text = item
        else:
            raise BridgeError("Invalid ReShade configuration payload")
        if len(text.encode("utf-8")) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise BridgeError("Invalid ReShade configuration payload")
        result.append(text)
    if sum(2 * len(s.encode("utf-8")) + 2 for s in result) > 2800:
        raise BridgeError("ReShade configuration payload too large")
    return result

def validate_controls(obj):
    op = obj["op"]
    if op in COMPILE_OPS:
        fields={"preprocessor_list":{"effect"},"preprocessor_set":{"effect","definitions"},"preprocessor_clear":set(),
                "preset_get":set(),"preset_list":set(),"preset_load":{"name"},"preset_save":set()}[op]
        if set(obj)-({"session","id","op"}|fields):raise BridgeError("Unknown compile/preset fields")
        if op in ("preprocessor_list","preprocessor_set") and not valid_control_name(obj.get("effect")):
            raise BridgeError("Invalid effect identifier")
        if op=="preset_load":
            name=obj.get("name")
            if not valid_control_name(name) or any(ch in name for ch in "/\\:") or name in (".",".."):
                raise BridgeError("Invalid preset name")
        if op=="preprocessor_set":
            defs=obj.get("definitions")
            if not isinstance(defs,dict) or not 1<=len(defs)<=64:
                raise BridgeError("Invalid preprocessor definition batch")
            for k,v in defs.items():
                if not isinstance(k,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}",k):raise BridgeError("Invalid preprocessor identifier")
                if not isinstance(v,str) or not v or len(v)>512 or not re.fullmatch(r"[A-Za-z0-9 _.+*/%()!<>=&|^~?:,\-]+",v) or "//" in v or "/*" in v:
                    raise BridgeError("Invalid preprocessor token expression")
            if len(control_command(obj).encode("ascii"))>3900:raise BridgeError("Preprocessor batch too large")
        return obj
    fields = {
        "techniques": {"offset"},
        "uniforms": {"effect", "offset"},
        "technique_set": {"effect", "technique", "enabled"},
        "uniform_get": {"effect", "uniform", "index"},
        "uniform_metadata": {"effect", "uniform", "index"},
        "uniform_set": {"effect", "uniform", "index", "values"},
        "effects_set": {"enabled"},
        "config_get": {"section", "key"},
        "config_set": {"section", "key", "value"},
        "config_reload": {"clear_cache"},
        "performance_mode_set": {"enabled"},
    }[op]
    if set(obj) - (fields | {"session", "id", "op"}):
        raise BridgeError("Unknown ReShade control fields")
    if op == "config_reload" and type(obj.get("clear_cache", False)) is not bool:
        raise BridgeError("Invalid cache cleanup flag")
    if op in ("config_get", "config_set"):
        section, key = obj.get("section"), obj.get("key")
        if not valid_control_name(section) or not valid_control_name(key):
            raise BridgeError("Invalid ReShade configuration identifier")
        if op == "config_set":
            config_elements(obj.get("value"))
    if op == "performance_mode_set" and type(obj.get("enabled")) is not bool:
        raise BridgeError("Invalid performance mode state")
    for field in ("effect", "technique", "uniform"):
        if field in fields and not valid_control_name(obj.get(field)):
            raise BridgeError("Invalid ReShade identifier")
    for field in ("offset", "index"):
        if field in fields:
            value = obj.get(field, 0)
            if type(value) is not int or not 0 <= value <= 0xffffffff:
                raise BridgeError("Invalid ReShade index")
    if op in ("technique_set", "effects_set") and type(obj.get("enabled")) is not bool:
        raise BridgeError("Invalid technique state")
    if op == "uniform_set":
        values = obj.get("values")
        if not isinstance(values, list) or not 1 <= len(values) <= 16 or not all(valid_number(v) for v in values):
            raise BridgeError("Invalid uniform values")
    return obj

def validate_inline_controls(obj):
    if "effects_enabled" in obj and type(obj["effects_enabled"]) is not bool:
        raise BridgeError("Invalid effects_enabled flag")
    if "techniques" in obj:
        items = obj["techniques"]
        if not isinstance(items, list) or len(items) > 64:
            raise BridgeError("Invalid techniques list")
        for item in items:
            if not isinstance(item, dict) or set(item) != {"effect", "technique", "enabled"}:
                raise BridgeError("Invalid technique override entry")
            if not valid_control_name(item["effect"]) or not valid_control_name(item["technique"]) or type(item["enabled"]) is not bool:
                raise BridgeError("Invalid technique override value")
    if "uniforms" in obj:
        items = obj["uniforms"]
        if not isinstance(items, list) or len(items) > 128:
            raise BridgeError("Invalid uniforms list")
        for item in items:
            if not isinstance(item, dict) or set(item) - {"effect", "uniform", "index", "values"}:
                raise BridgeError("Invalid uniform override entry")
            if not valid_control_name(item.get("effect")) or not valid_control_name(item.get("uniform")):
                raise BridgeError("Invalid ReShade identifier")
            idx = item.get("index", 0)
            if type(idx) is not int or not 0 <= idx <= 0xffffffff:
                raise BridgeError("Invalid ReShade index")
            values = item.get("values")
            if not isinstance(values, list) or not 1 <= len(values) <= 16 or not all(valid_number(v) for v in values):
                raise BridgeError("Invalid uniform values")

def encode_control_name(name):
    return name.encode("utf-8").hex()

def decode_control_name(name):
    return bytes.fromhex(name).decode("utf-8")

def control_command(job):
    op = job["op"]
    if op in COMPILE_OPS:
        if op=="preprocessor_list":return op+" "+encode_control_name(job["effect"])
        if op=="preprocessor_set":
            defs=job["definitions"]
            return op+" "+encode_control_name(job["effect"])+" "+str(len(defs))+" "+" ".join(encode_control_name(k)+" "+encode_control_name(v) for k,v in defs.items())
        if op=="preset_load":return op+" "+encode_control_name(job["name"])
        return op
    if op == "performance_mode_set":
        return control_command({"op":"config_set","section":"GENERAL","key":"PerformanceMode","value":job["enabled"]})
    if op == "config_reload":
        return "config_reload 1" if job.get("clear_cache", False) else op
    if op in ("config_get", "config_set"):
        cmd = f"{'config_read' if op == 'config_get' else 'config_write'} {encode_control_name(job['section'])} {encode_control_name(job['key'])}"
        if op == "config_set":
            values = config_elements(job["value"])
            cmd += f" {len(values)} " + " ".join(encode_control_name(v) or "-" for v in values)
        if len(cmd.encode("ascii")) > 3900:
            raise BridgeError("ReShade configuration payload too large")
        return cmd
    if op == "effects_set":
        return f"effects_set {int(job['enabled'])}"
    if op == "techniques":
        return f"techniques {job.get('offset', 0)}"
    effect = encode_control_name(job["effect"])
    if op == "uniforms":
        return f"uniforms {effect} {job.get('offset', 0)}"
    if op == "technique_set":
        return f"technique_set {effect} {encode_control_name(job['technique'])} {int(job['enabled'])}"
    cmd = f"{op} {effect} {encode_control_name(job['uniform'])} {job.get('index', 0)}"
    if op == "uniform_set":
        cmd += " " + str(len(job["values"])) + " " + " ".join(format(float(v), ".17g") for v in job["values"])
    return cmd

def parse_control_result(op, raw):
    parts = raw.split()
    if op in COMPILE_OPS:
        if op in ("preprocessor_list","preset_get","preset_list"):
            if not parts or parts[0]!="compile_catalog":raise BridgeError("Invalid compile/preset catalog")
            items=[decode_control_name(v) if v!="-" else "" for v in parts[1:]]
            if op=="preprocessor_list":
                if len(items)%2:raise BridgeError("Invalid preprocessor catalog")
                return {"definitions":[{"name":k,"value":v} for k,v in zip(items[::2],items[1::2])]}
            if op=="preset_get":
                if len(items)!=1:raise BridgeError("Invalid current preset response")
                return {"name":items[0]}
            return {"presets":items}
        allowed={"preprocessor_set":{"Temporary definitions compiled"},"preprocessor_clear":{"Temporary definitions cleared","Temporary definitions cleared and effects reloaded"},
                 "preset_load":{"Preset loaded","Preset loaded and effects reloaded"},"preset_save":{"Preset saved"}}
        if raw not in allowed[op]:raise BridgeError("Invalid compile/preset acknowledgement")
        return {"applied":True,"temporary":op.startswith("preprocessor_"),"message":raw}
    if op == "config_get":
        if raw == "config_missing":
            return {"found": False, "values": [], "value": None}
        if len(parts) >= 2 and parts[0] == "config_values" and parts[1].isdigit() and int(parts[1]) == len(parts)-2:
            values = [decode_control_name(s) if s != "-" else "" for s in parts[2:]]
            value = values[0] if len(values) == 1 else values
            if isinstance(value, str) and re.fullmatch(r"-?(0|[1-9]\d*)", value):
                value = int(value)
            return {"found": True, "values": values, "value": value}
        raise BridgeError("Invalid ReShade configuration response")
    if op in CONFIG_OPS:
        if op == "config_reload" and raw in ("ReShade config applied and effects reloaded; native cache cleanup invoked",
                                              "ReShade config applied and effects reloaded; cache disabled"):
            return {"applied": True, "effects_reloaded": True, "persistent": True,
                    "cache_cleanup": "invoked" if raw.endswith("invoked") else "skipped_cache_disabled"}
        if raw not in ("ReShade config applied", "ReShade config applied and effects reloaded"):
            raise BridgeError("Invalid ReShade configuration response")
        return {"applied": True, "effects_reloaded": raw.endswith("effects reloaded"), "persistent": True}
    if op in ("techniques", "uniforms"):
        if len(parts) < 3 or parts[0] != "catalog":
            raise BridgeError("Invalid ReShade catalog response")
        total, next_offset = int(parts[1]), int(parts[2])
        entries = []
        for record in parts[3:]:
            p = record.split(",")
            if op == "techniques" and len(p) == 3:
                entries.append({"effect": decode_control_name(p[0]), "technique": decode_control_name(p[1]), "enabled": p[2] == "1"})
            elif op == "uniforms" and len(p) == 5:
                entries.append({"uniform": decode_control_name(p[0]), "type": p[1], "rows": int(p[2]), "columns": int(p[3]), "array_length": int(p[4])})
            else:
                raise BridgeError("Invalid ReShade catalog entry")
        return {"total": total, "next_offset": next_offset if next_offset < total else None, "entries": entries}
    if op == "uniform_metadata":
        if len(parts)<7 or parts[0]!="metadata":
            raise BridgeError("Invalid uniform metadata response")
        rows,cols,arrays,count=map(int,parts[2:6])
        if not 1<=rows<=4 or not 1<=cols<=4 or count!=rows*cols or len(parts)<6+count:
            raise BridgeError("Invalid uniform metadata shape")
        values=[float(v) for v in parts[6:6+count]]
        if not all(math.isfinite(v) for v in values):raise BridgeError("Nonfinite uniform metadata")
        annotations={}
        for field in parts[6+count:]:
            key,sep,value=field.partition("=")
            if not sep or key in annotations:raise BridgeError("Invalid uniform annotation")
            if key in ("ui_label","ui_type","ui_category","ui_tooltip","ui_items"):
                annotations[key]=decode_control_name(value)
                if key=="ui_items":annotations[key]=annotations[key].split("\0")
            elif key in ("ui_min","ui_max","ui_step"):
                number=float(value)
                if not math.isfinite(number):raise BridgeError("Nonfinite uniform annotation")
                annotations[key]=number
            else:raise BridgeError("Unknown uniform annotation")
        return {"type":parts[1],"rows":rows,"columns":cols,"array_length":arrays,"values":values,"annotations":annotations}
    if op == "uniform_get":
        if len(parts) < 2 or parts[0] != "values":
            raise BridgeError("Invalid ReShade uniform response")
        values = [float(v) for v in parts[1:]]
        if not all(math.isfinite(v) for v in values):
            raise BridgeError("Nonfinite ReShade uniform response")
        return {"values": values}
    if raw != "ReShade control applied":
        raise BridgeError("Invalid ReShade control response")
    return {"applied": True}

class NvmlReader:
    """Optional read-only NVML, from a locally installed NVIDIA driver only."""
    def __init__(self):
        self.lib=None;self.handle=None;self.initialized=False;self.reason=None;self.name=None
        if os.name!="nt":
            self.reason="NVML telemetry is available only on Windows in this bridge";return
        import ctypes as c
        self.c=c
        # Absolute paths to standard driver locations only. Never load a DLL
        # from a shader, benchmark working directory or mailbox-supplied path.
        roots=[Path(os.environ.get("SystemRoot",r"C:\Windows"))/"System32"/"nvml.dll"]
        for key in ("ProgramW6432","ProgramFiles"):
            if os.environ.get(key):roots.append(Path(os.environ[key])/"NVIDIA Corporation"/"NVSMI"/"nvml.dll")
        for path in dict.fromkeys(roots):
            try:
                if path.is_file():
                    self.lib=c.CDLL(str(path),winmode=0x1100)
                    break
            except OSError:pass
        if self.lib is None:
            self.reason="NVIDIA management library not available";return
        try:
            if self.call("nvmlInit_v2",[],[])!=0:
                self.reason="NVML initialization failed";return
            self.initialized=True
            count=c.c_uint()
            if self.call("nvmlDeviceGetCount_v2",[c.POINTER(c.c_uint)],[c.byref(count)])!=0 or count.value!=1:
                self.reason="Exactly one NVML-visible GPU required; adapter selection is not verified";return
            handle=c.c_void_p()
            if self.call("nvmlDeviceGetHandleByIndex_v2",[c.c_uint,c.POINTER(c.c_void_p)],[0,c.byref(handle)])!=0 or not handle.value:
                self.reason="NVML device unavailable";return
            self.handle=handle
            name=c.create_string_buffer(128)
            if self.call("nvmlDeviceGetName",[c.c_void_p,c.c_char_p,c.c_uint],[handle,name,len(name)])==0:
                self.name=name.value.decode("utf-8",errors="replace")
        except (OSError,ValueError,AttributeError):
            self.reason="NVML driver interface unavailable";self.handle=None

    def call(self,name,types,args):
        func=getattr(self.lib,name,None)
        if func is None:return -1
        func.argtypes=types;func.restype=self.c.c_int
        return func(*args)

    def close(self):
        if self.initialized:
            try:self.call("nvmlShutdown",[],[])
            except (OSError,ValueError):pass
            self.initialized=False

    def sample(self):
        if self.handle is None:return {}
        c=self.c;h=self.handle;result={}
        def uint(name,key,extra=(),scale=1.):
            value=c.c_uint()
            types=[c.c_void_p]+[c.c_uint]*len(extra)+[c.POINTER(c.c_uint)]
            if self.call(name,types,[h,*extra,c.byref(value)])==0:result[key]=value.value*scale
        uint("nvmlDeviceGetClockInfo","graphics_clock_mhz",(0,))
        uint("nvmlDeviceGetClockInfo","sm_clock_mhz",(1,))
        uint("nvmlDeviceGetClockInfo","memory_clock_mhz",(2,))
        uint("nvmlDeviceGetTemperature","temperature_c",(0,))
        uint("nvmlDeviceGetPowerUsage","power_w",scale=.001)
        uint("nvmlDeviceGetPerformanceState","pstate")
        class Util(c.Structure):
            _fields_=[("gpu",c.c_uint),("memory",c.c_uint)]
        util=Util()
        if self.call("nvmlDeviceGetUtilizationRates",[c.c_void_p,c.POINTER(Util)],[h,c.byref(util)])==0:
            result.update({"gpu_util_percent":util.gpu,"memory_util_percent":util.memory})
        class Memory(c.Structure):
            _fields_=[("total",c.c_ulonglong),("free",c.c_ulonglong),("used",c.c_ulonglong)]
        mem=Memory()
        if self.call("nvmlDeviceGetMemoryInfo",[c.c_void_p,c.POINTER(Memory)],[h,c.byref(mem)])==0:
            result.update({"vram_used_mib":mem.used/1048576,"vram_total_mib":mem.total/1048576})
        reasons=c.c_ulonglong()
        for name in ("nvmlDeviceGetCurrentClocksEventReasons","nvmlDeviceGetCurrentClocksThrottleReasons"):
            if self.call(name,[c.c_void_p,c.POINTER(c.c_ulonglong)],[h,c.byref(reasons)])==0:
                result["clock_event_mask"]=reasons.value;break
        return result

def telemetry_summary(samples):
    metrics={}
    for key in ("graphics_clock_mhz","sm_clock_mhz","memory_clock_mhz","temperature_c","power_w",
                "pstate","gpu_util_percent","memory_util_percent","vram_used_mib","vram_total_mib"):
        values=[row[key] for row in samples if key in row]
        if values:metrics[key]=summarize(values)
    warnings=[]
    for key in ("graphics_clock_mhz","sm_clock_mhz","memory_clock_mhz"):
        s=metrics.get(key)
        if s and s["n"]>=3 and s["median"]>0 and (s["max"]-s["min"])/s["median"]>.05:
            warnings.append(key+"_range_above_5_percent")
    masks=[row["clock_event_mask"] for row in samples if "clock_event_mask" in row]
    mask=0
    for m in masks:mask|=m
    # NVML's idle and application clock event bits do not necessarily imply
    # unwanted throttling. Report mask and specific thermal/power causes.
    if mask & 0x60:warnings.append("thermal_clock_event_observed")
    if mask & 0x4:warnings.append("power_cap_clock_event_observed")
    if mask & 0x8:warnings.append("hardware_slowdown_event_observed")
    if mask & 0x80:warnings.append("external_power_brake_observed")
    return {"metrics":metrics,"clock_event_mask_union":mask if masks else None,"warnings":warnings}

class TelemetryWindow:
    def __init__(self,enabled,warmup_ms=0,reader_factory=NvmlReader,duration=None):
        self.enabled=enabled;self.warmup=warmup_ms/1000;self.factory=reader_factory;self.duration=duration
        self.stop=threading.Event();self.worker=None;self.samples=[];self.name=None;self.reason=None
        self.origin=None
    def start(self):
        if not self.enabled or self.worker is not None:return
        self.origin=time.monotonic()
        self.worker=threading.Thread(target=self.run,daemon=True,name="bridge-nvml")
        self.worker.start()
    def run(self):
        reader=None
        try:
            reader=self.factory();self.name=reader.name
            if reader.reason:
                self.reason=reader.reason;return
            if self.stop.wait(max(0,self.origin+self.warmup-time.monotonic())):return
            while not self.stop.is_set() and len(self.samples)<64:
                stamp=time.monotonic()
                if self.duration is not None and stamp>=self.origin+self.warmup+self.duration:break
                sample=reader.sample()
                if sample:self.samples.append({"elapsed_ms":round((stamp-self.origin)*1000,1),**sample})
                if self.stop.wait(max(0,stamp+1-time.monotonic())):break
        except (OSError,ValueError,AttributeError,RuntimeError) as exc:
            self.reason="NVML sampling failed"
        finally:
            if reader is not None:reader.close()
    def finish(self):
        if not self.enabled:return {"requested":False}
        self.stop.set()
        if self.worker is not None:self.worker.join(timeout=2)
        samples=list(self.samples)
        result={"requested":True,"available":bool(samples),"provider":"NVML","device_name":self.name,
                "adapter_match_verified":False,"device_selection":"only NVML-visible GPU",
                "sample_interval_ms":1000,"scope":"approximate local profile command interval after warmup",
                "sample_count":len(samples),"samples":samples,**telemetry_summary(samples)}
        if self.worker is not None and self.worker.is_alive():result["warning"]="NVML worker did not finish promptly"
        if self.reason and samples:result["partial_reason"]=self.reason
        if not samples:result["reason"]=self.reason or "No telemetry samples collected"
        return result

def matrix_jobs(job):
    mode=job.get("mode","test")
    if mode not in ("test","fps","compare","profile"):
        raise BridgeError("Invalid test matrix mode")
    common={k:v for k,v in job.items() if k in ("session","id","require","shader_commit","config","settings","seconds","warmup_ms","raw","rounds","effects_enabled","techniques","uniforms","target","telemetry")}
    cases=job.get("cases")
    if not isinstance(cases,list) or not 1<=len(cases)<=16:
        raise BridgeError("Test matrix requires 1 to 16 cases")
    result=[]
    total=0
    for i,case in enumerate(cases,1):
        if not isinstance(case,dict) or set(case)-{"name","settings","seconds","warmup_ms","raw","rounds","effects_enabled","techniques","uniforms","telemetry"}:
            raise BridgeError("Invalid test matrix case")
        name=case.get("name",f"case-{i}")
        if not valid_control_name(name) or len(name.encode("utf-8"))>128:
            raise BridgeError("Invalid test matrix case name")
        sub=common|{k:v for k,v in case.items() if k!="name"}|{"op":mode,"close_after":False}
        if "settings" in case:
            if not isinstance(common.get("settings",{}),dict) or not isinstance(case["settings"],dict):
                raise BridgeError("Invalid settings")
            sub["settings"]=common.get("settings",{})|case["settings"]
        validate_job(sub,job["session"],job["id"]-1)
        total+=sub.get("rounds",5) if mode=="compare" else 1
        result.append((name,sub))
    if total>48:
        raise BridgeError("Test matrix exceeds 48 capture windows")
    return result

PLAN_ACTIONS={"test","fps","profile","compare","test_matrix","capture"}
PLAN_WINDOW_LIMIT=96
PLAN_BUFFER_LIMIT=128*1024*1024

WORKLOAD_FLAGS={"fg_active","dlss_enabled","streamline","paused","patterns","taa","ao","bloom","balloons",
                "artifact_stress","gpu_profile","hdr_stats","fullscreen","inspection_zoom","fixed_scene"}
WORKLOAD_SIZES={"render_resolution","output_resolution"}

def validate_requirements(req):
    if not isinstance(req,dict):raise BridgeError("Expected a workload requirement object")
    for key,v in req.items():
        if key in WORKLOAD_FLAGS:ok=type(v) is bool
        elif key in WORKLOAD_SIZES:ok=isinstance(v,list) and len(v)==2 and all(type(n) is int and 0<n<=65535 for n in v)
        elif key=="fg_multiplier":ok=type(v) is int and 1<=v<=6
        elif key in BENCH_LIVE_ENUMS:ok=v in BENCH_LIVE_ENUMS[key]
        else:raise BridgeError("Unsupported workload requirement")
        if not ok:raise BridgeError("Invalid workload requirement: "+key)

def verify_workload(job,state):
    for key,expected in job.get("require",{}).items():
        actual=state.get(key)
        if type(actual)!=type(expected) or actual!=expected:
            raise BridgeError(f"Workload mismatch: {key} expected {expected}, observed {actual}")

def plan_steps(job):
    validate_requirements(job.get("require",{}))
    steps=job.get("steps")
    if not isinstance(steps,list) or not 1<=len(steps)<=24:
        raise BridgeError("Test plan requires 1 to 24 steps")
    result=[];windows=0;names=set()
    for i,step in enumerate(steps,1):
        if not isinstance(step,dict) or set(step)-{"name","config","preprocessor","job","require"}:
            raise BridgeError("Invalid test plan step")
        name=step.get("name",f"step-{i}")
        if not valid_control_name(name) or len(name.encode("utf-8"))>128 or name in names:
            raise BridgeError("Invalid or duplicate test plan step name")
        names.add(name)
        config=step.get("config",{})
        validate_benchmark_config(config)
        action=step.get("job")
        if not isinstance(action,dict) or action.get("op") not in PLAN_ACTIONS or set(action)&{"session","id","config","close_after"}:
            raise BridgeError("Invalid test plan action")
        sub=action|{"session":job["session"],"id":job["id"]}
        validate_requirements(step.get("require",{}))
        validate_requirements(action.get("require",{}))
        required=job.get("require",{})|step.get("require",{})|action.get("require",{})
        if required:sub["require"]=required
        validate_job(sub,job["session"],job["id"]-1)
        preprocessor=step.get("preprocessor")
        if preprocessor is not None:
            if not isinstance(preprocessor,dict) or set(preprocessor)!={"effect","definitions"}:
                raise BridgeError("Invalid plan preprocessor batch")
            if action.get("shader_commit") or action["op"]=="compare" or (action["op"]=="test_matrix" and action.get("mode")=="compare"):
                raise BridgeError("Plan compile overrides require installed shader and non-pair tests")
            validate_controls({"op":"preprocessor_set",**preprocessor})
        if action["op"]=="test_matrix":
            windows+=sum(case.get("rounds",5) if case["op"]=="compare" else 1 for _,case in matrix_jobs(sub))
        else:
            windows+=sub.get("rounds",5) if sub["op"]=="compare" else 1
        if windows>PLAN_WINDOW_LIMIT:raise BridgeError("Test plan exceeds capture window limit")
        result.append((name,config,preprocessor,sub))
    return result

BRIDGE_PROTOCOL=25

def operation_manifest():
    """JSON Schema describes job shape; the native validators remain authoritative."""
    def obj(props=None,required=()):
        return {"type":"object","properties":props or {},"required":list(required),"additionalProperties":False}
    def integer(lo,hi,default=None):
        s={"type":"integer","minimum":lo,"maximum":hi}
        if default is not None:s["default"]=default
        return s
    def enum(values,default=None):
        s={"enum":list(values)}
        if default is not None:s["default"]=default
        return s
    def array(items,limit,minimum=0):
        return {"type":"array","items":items,"minItems":minimum,"maxItems":limit}
    name={"type":"string","minLength":1,"maxLength":512}
    boolean={"type":"boolean"}
    scalar={"type":["number","boolean"]}
    commit={"type":"string","pattern":"^[a-f0-9]{40}$"}
    index=integer(0,0xffffffff,0)
    values=array(scalar,16,1)
    config={"type":"object","maxProperties":64,"description":"Native benchmark launch options; query benchmark_capabilities. Raw argv replaces complete config.","additionalProperties":{"type":["string","number","boolean","null","array"]}}
    settings={"type":"object","maxProperties":128,"additionalProperties":scalar,"description":"Legacy X36 scalar uniform settings."}
    techniques=array(obj({"effect":name,"technique":name,"enabled":boolean},("effect","technique","enabled")),64)
    uniforms=array(obj({"effect":name,"uniform":name,"index":index,"values":values},("effect","uniform","values")),128)
    inline={"effects_enabled":boolean,"techniques":techniques,"uniforms":uniforms}
    timing={"seconds":integer(1,30),"warmup_ms":integer(0,10000,2000),"raw":boolean,"telemetry":boolean}
    common={**timing,**inline,"settings":settings,"shader_commit":commit,"config":config,"close_after":boolean}
    target=obj({"effect":name,"technique":name},("effect","technique"))
    profile={k:v for k,v in common.items() if k not in ("settings","shader_commit")}|{"target":target}
    compare={k:v for k,v in common.items() if k not in inline}|{"rounds":enum((3,5,7,9),5)}
    definitions={"type":"object","minProperties":1,"maxProperties":64,"additionalProperties":{"type":"string","minLength":1,"maxLength":512}}
    operations={}
    def add(op,description,props=None,required=(),scope="runtime",capability=None,persistent=False):
        entry={"description":description,"scope":scope,"inputSchema":obj(props,required),
               "persistent_change":persistent,"cancellable_in_benchmark":op in CANCELLABLE_JOBS}
        if capability:entry["runtime_capability"]=capability
        operations[op]=entry
    for op,desc in {
        "status":"Read connected runtime status.","diagnostics":"Get current diagnostic manifest.",
        "logs":"Alias for diagnostics.","restore":"Restore original shader and temporary controls.",
        "finish":"Close the locally authorized session.","protocol_discover":"Discover bridge operation schemas.",
        "reshade_capabilities":"Discover connected runtime capabilities and native benchmark capture readiness."
    }.items():add(op,desc,scope="session")
    add("bridge_update","Update X36Bridge from the latest successful trusted bridge build. Optional commit is a pin.",{"commit":commit},scope="benchmark",persistent=True)
    add("deploy","Install verified GitHub build or pinned shader files.",{"repo":enum(deploy.REPOS),"artifact":integer(1,2**63-1),"commit":commit,"files":array(name,24,1)},("repo","commit","files"),scope="benchmark",persistent=True)
    add("deploy_rollback","Restore previous deployment.",scope="benchmark",persistent=True)
    add("framewarp_test","Measure in-band camera timing.",{"config":config,"seconds":integer(1,30),"warmup_ms":integer(0,10000),"enabled":boolean,"advance":integer(10,100),"cap_ms":integer(0,17),"raw":boolean},scope="benchmark")
    add("framewarp_compare","Compare matched PQ poses with FG off.",{"config":config},scope="benchmark")
    add("techniques","List loaded techniques (paginated).",{"offset":index})
    add("uniforms","List editable uniforms for an effect (paginated).",{"effect":name,"offset":index},("effect",))
    add("technique_set","Temporarily enable or disable a technique.",{"effect":name,"technique":name,"enabled":boolean},("effect","technique","enabled"))
    for op,desc in (("uniform_get","Read a uniform."),("uniform_metadata","Read a uniform and standard UI annotations."),("uniform_set","Temporarily set a uniform.")):
        props={"effect":name,"uniform":name,"index":index}
        if op=="uniform_set":props["values"]=values
        add(op,desc,props,("effect","uniform","values") if op=="uniform_set" else ("effect","uniform"),capability="uniform_metadata_v1" if op=="uniform_metadata" else None)
    add("effects_set","Temporarily enable/disable global effects.",{"enabled":boolean},("enabled",),capability="effects_set_v1")
    add("config_get","Read stored native INI configuration.",{"section":name,"key":name},("section","key"))
    config_value={"type":["string","number","integer","boolean","array"]}
    add("config_set","Persist a locally permitted native INI value and reload.",{"section":name,"key":name,"value":config_value},("section","key","value"),persistent=True)
    add("config_reload","Reload native configuration/effects, optionally clear effect cache.",{"clear_cache":boolean})
    add("performance_mode_set","Persist native Performance Mode.",{"enabled":boolean},("enabled",),persistent=True)
    add("preprocessor_list","Discover used effect definitions or GLOBAL/PRESET stored definitions.",{"effect":name},("effect",),capability="compile_preset_v1")
    add("preprocessor_set","Replace one effect's temporary compiler definitions and verify reload.",{"effect":name,"definitions":definitions},("effect","definitions"),capability="compile_preset_v1")
    add("preprocessor_clear","Clear temporary definitions and verify reload.",capability="compile_preset_v1")
    add("preset_get","Read active preset filename.",capability="compile_preset_v1")
    add("preset_list","List existing presets in authorized directory.",capability="compile_preset_v1")
    add("preset_load","Select an existing preset, persisting selection.",{"name":name},("name",),capability="compile_preset_v1",persistent=True)
    add("preset_save","Explicitly save active preset.",capability="compile_preset_v1",persistent=True)
    add("reload","Reload effects, optionally stage an X36 revision.",{"shader_commit":commit})
    for op,desc in {
        "benchmark_capabilities":"Read installed executable capability manifest.",
        "benchmark_status":"Read owned benchmark state.",
        "benchmark_start":"Start/reuse owned benchmark.",
        "benchmark_close":"Close owned benchmark and restore original shader.",
        "benchmark_restart":"Restart owned benchmark with merged launch config.",
        "benchmark_reset":"Reset current scene.",
        "benchmark_set":"Apply transactional live benchmark settings.",
        "gpu_telemetry":"Read optional GPU device telemetry."
    }.items():add(op,desc,{"config":config} if op in ("benchmark_start","benchmark_restart","benchmark_set") else {},scope="benchmark")
    add("test","Profile canonical X36 with optional staged revision.",common)
    add("fps","Measure ReShade present callback intervals (not display FPS).",common)
    add("profile","Profile one arbitrary loaded technique.",profile,("target",),capability="generic_profile_v1")
    add("compare","Precompiled X36 A-B-A comparison.",compare,("shader_commit",),capability="precompiled_pair_v1")
    capture={**inline,"settings":settings,"stage":enum(("before","after","both"),"after"),"warmup_ms":timing["warmup_ms"],"reset":boolean,"transfer":enum(("preview","raw","local"),"preview")}
    add("capture","Capture native benchmark frame(s) separately from timing.",capture,scope="benchmark")
    case=obj({"name":name,**timing,**inline,"settings":settings,"rounds":compare["rounds"]})
    matrix=common|{"target":target,"rounds":compare["rounds"],"mode":enum(("test","fps","profile","compare"),"test"),"cases":array(case,16,1)}
    add("test_matrix","Run cases with shared launch config and revision/target.",matrix,("cases",),scope="benchmark")
    requirements=obj({**{k:boolean for k in sorted(WORKLOAD_FLAGS)},
        **{k:array(integer(1,65535),2,2) for k in sorted(WORKLOAD_SIZES)},
        **{k:enum(v) for k,v in BENCH_LIVE_ENUMS.items()},"fg_multiplier":integer(1,6)})
    actions=[]
    for op in sorted(PLAN_ACTIONS):
        operations[op]["inputSchema"]["properties"]["require"]=requirements
        schema=operations[op]["inputSchema"]
        fields={k:v for k,v in schema["properties"].items() if k not in ("config","close_after")}
        actions.append(obj({"op":{"const":op},**fields},("op",*schema["required"])))
    step=obj({"name":name,"require":requirements,"config":config,"preprocessor":obj({"effect":name,"definitions":definitions},("effect","definitions")),"job":{"oneOf":actions}},("job",))
    add("test_plan","Execute ordered workload transitions, captures and matrices.",{"steps":array(step,24,1),"close_after":boolean,"inherit_config":{"type":"boolean","default":False},"require":requirements},("steps",),scope="benchmark")
    rgb=array({"type":"number","minimum":0},3,3)
    patch=obj({"rgb":rgb,"background":rgb,"area":{"type":"number"},"pos_x":{"type":"number"},"pos_y":{"type":"number"},"label":{"type":"string","maxLength":64}},("rgb",))
    add("measure","Measure locally authorized ColourSpace patches.",{"variant":enum(("raw","shader")),"shader_commit":commit,"settings":settings,"warmup_ms":timing["warmup_ms"],"patches":array(patch,64,1)},("variant","patches"),scope="colourspace")
    add("colourspace_restart","Reconnect authorized local ColourSpace Servant.",scope="colourspace")
    return {"schema":1,"bridge_protocol":BRIDGE_PROTOCOL,"schema_dialect":"https://json-schema.org/draft/2020-12/schema",
            "operations":operations,
            "envelope":{"session":{"type":"string","pattern":"^[a-f0-9]{32}$"},"id":integer(1,1000000000),"op":{"enum":sorted(operations)}},
            "transport":{"prefix":PREFIX,"status":"status.json","request":"request.json","queue":"queue.json","cancel":"cancel.json",
                         "progress":"progress/{session}/{id}.json","result":"results/{session}/{id}/result.json",
                         "schema":"protocol.json","benchmark_capabilities":"benchmark-capabilities.json","request_limit_bytes":8192,"queue_limit_bytes":65536,
                         "queue_max_jobs":32},
            "notes":["Schemas describe input shape, not hardware/runtime availability or all conditional constraints.",
                     "Runtime/native validation is authoritative; discover compiled shader uniforms and installed benchmark options separately.",
                     "Operations require an active locally authorized session; only benchmark measurements support remote cancellation.",
                     "Use one queue writer or compare-and-swap updates; increasing job IDs are never replayed in a new session."]}

def validate_job(obj, session, last):
    if not isinstance(obj, dict) or obj.get("session") != session:
        return None
    jid = obj.get("id")
    if type(jid) is not int or jid <= last or jid > 1000000000:
        return None
    op = obj.get("op")
    if op=="test_plan":
        if type(obj.get("inherit_config",False)) is not bool:raise BridgeError("Invalid inherit_config flag")
        if set(obj)-{"session","id","op","steps","close_after","require","inherit_config"} or type(obj.get("close_after",True)) is not bool:
            raise BridgeError("Invalid test plan fields")
        plan_steps(obj)
        return obj
    if isinstance(op,str) and op in PLAN_ACTIONS and "require" in obj:
        validate_requirements(obj["require"])
        validate_job({k:v for k,v in obj.items() if k!="require"},session,last)
        return obj
    if isinstance(op, str) and op in CONTROL_OPS:
        return validate_controls(obj)
    if op=="bridge_update":
        if set(obj)-{"session","id","op","commit"} or ("commit" in obj and
              (type(obj["commit"]) is not str or not re.fullmatch("[0-9a-f]{40}",obj["commit"]))):
            raise BridgeError("Only an optional full commit SHA can be supplied for bridge updates")
        return obj
    if op in ("deploy","deploy_rollback"):
        deploy.validate(obj)
        return obj
    if op in ("framewarp_test","framewarp_compare"):
        props=operation_manifest()["operations"][op]["inputSchema"]["properties"]
        if set(obj)-{"session","id","op"}-set(props):raise BridgeError("Unknown Frame Warp field")
        for key in set(props)&set(obj)-{"config"}:
            prop=props[key]
            if prop.get("type")=="boolean":
                if type(obj[key]) is not bool:raise BridgeError("Boolean required")
            elif type(obj[key]) is not int or not prop["minimum"]<=obj[key]<=prop["maximum"]:raise BridgeError("Out of range")
        cfg=obj.get("config",{})
        validate_benchmark_config(cfg)
        if set(cfg)-{"camera","width","height","fps","mode","dlss","framegen","mfg_unlocker","lighting","rt","peak_nits","fullscreen","ao","bloom","balloons","artifact_stress"} or any(v is None for v in cfg.values()):
            raise BridgeError("Unsupported Frame Warp launch arguments")
        if type(cfg.get("framegen",1)) is not int or not 1<=cfg.get("framegen",1)<=6 or cfg.get("dlss","quality")=="off":
            raise BridgeError("Frame Warp requires DLSS and 1-6x")
        if op=="framewarp_compare" and ("camera" in cfg or cfg.get("mode","pq")!="pq" or cfg.get("framegen",1)!=1):
            raise BridgeError("Comparison owns the camera and requires PQ without FG")
        if cfg.get("camera","warp-spin") not in warp_report.CAMERAS:raise BridgeError("Choose a warp camera")
        return obj
    if op=="protocol_discover":
        if set(obj)!={"session","id","op"}:raise BridgeError("Unexpected protocol discovery fields")
        return obj
    if op=="gpu_telemetry":
        if set(obj)!={"session","id","op"}:raise BridgeError("Unexpected GPU telemetry fields")
        return obj
    if op=="profile":
        if set(obj)-{"session","id","op","target","seconds","warmup_ms","raw","config","close_after","effects_enabled","techniques","uniforms","telemetry"}:
            raise BridgeError("Unknown generic profile fields")
        target=obj.get("target")
        if not isinstance(target,dict) or set(target)!={"effect","technique"} or not all(valid_control_name(v) for v in target.values()):
            raise BridgeError("Invalid profiling target")
        proxy={k:v for k,v in obj.items() if k!="target"};proxy["op"]="test"
        validate_job(proxy,session,last)
        return obj
    if op=="reshade_capabilities":
        if set(obj)!={"session","id","op"}:raise BridgeError("Unexpected capability fields")
        return obj
    if op=="capture":
        if set(obj)-{"session","id","op","stage","warmup_ms","reset","transfer","settings","effects_enabled","techniques","uniforms"}:
            raise BridgeError("Unknown capture fields")
        if obj.get("stage","after") not in ("before","after","both") or obj.get("transfer","preview") not in ("preview","raw","local"):
            raise BridgeError("Invalid frame capture mode")
        warm=obj.get("warmup_ms",2000)
        if type(warm) is not int or not 0<=warm<=10000 or type(obj.get("reset",True)) is not bool:
            raise BridgeError("Invalid frame capture warmup or reset")
        proxy={k:v for k,v in obj.items() if k not in ("stage","transfer","reset")}
        proxy["op"]="test"
        validate_job(proxy,session,last)
        return obj
    if op=="test_matrix":
        if set(obj)-{"session","id","op","mode","cases","shader_commit","config","settings","seconds","warmup_ms","raw","rounds","close_after","effects_enabled","techniques","uniforms","target","telemetry"}:
            raise BridgeError("Unknown test matrix fields")
        if type(obj.get("close_after",False)) is not bool:
            raise BridgeError("Invalid close_after flag")
        matrix_jobs(obj)
        return obj
    if op=="measure":
        if set(obj)-{"session","id","op","variant","shader_commit","settings","patches","warmup_ms"}:
            raise BridgeError("Unknown measurement job fields")
        proxy={k:v for k,v in obj.items() if k not in ("variant","patches")}
        proxy["op"]="test"
        validate_job(proxy,session,last)
        if obj.get("variant") not in ("raw","shader"):
            raise BridgeError("Invalid measurement variant")
        if not isinstance(obj.get("patches"),list) or not 1<=len(obj["patches"])<=64:
            raise BridgeError("Invalid measurement patch count")
        return obj
    if isinstance(op,str) and op in BENCH_OPS:
        allowed={"session","id","op"}
        if op in ("benchmark_start","benchmark_restart","benchmark_set"):
            allowed.add("config")
            validate_benchmark_config(obj.get("config",{}),live=op=="benchmark_set")
        if set(obj)-allowed:raise BridgeError("Unknown benchmark job fields")
        return obj
    if op not in ("status", "test", "fps", "restore", "finish", "diagnostics", "logs", "reload", "compare", "colourspace_restart"):
        raise BridgeError("Unsupported operation")
    if set(obj) - {"session", "id", "op", "shader_commit", "settings", "seconds", "warmup_ms", "raw", "rounds", "config", "close_after", "effects_enabled", "techniques", "uniforms", "telemetry"}:
        raise BridgeError("Unknown job fields")
    if op == "reload":
        if set(obj)-{"session","id","op","shader_commit"}:
            raise BridgeError("Invalid reload fields")
        commit=obj.get("shader_commit")
        if commit is not None and (not isinstance(commit,str) or not re.fullmatch(r"[a-f0-9]{40}",commit)):
            raise BridgeError("Invalid shader commit")
        return obj
    if op == "compare":
        if set(obj) & {"effects_enabled", "techniques", "uniforms"}:
            raise BridgeError("Inline ReShade controls do not apply to compare")
        if "shader_commit" not in obj or not isinstance(obj["shader_commit"],str) or not re.fullmatch(r"[a-f0-9]{40}",obj["shader_commit"]):
            raise BridgeError("Compare requires a full candidate shader commit")
        rounds=obj.get("rounds",5)
        if type(rounds) is not int or rounds not in (3,5,7,9):
            raise BridgeError("Compare rounds must be 3, 5, 7 or 9 (A-B-...-A)")
    elif "rounds" in obj:
        raise BridgeError("rounds only applies to compare")
    if op not in ("test","compare","fps"):
        if set(obj) != {"session", "id", "op"}:
            raise BridgeError("Unexpected job fields")
        return obj
    if op in ("test", "fps"):
        validate_inline_controls(obj)
    if type(obj.get("close_after", False)) is not bool:
        raise BridgeError("Invalid close_after flag")
    if "config" in obj:validate_benchmark_config(obj["config"])
    commit = obj.get("shader_commit")
    if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)):
        raise BridgeError("Shader commit must be a full lowercase Git SHA")
    settings = obj.get("settings", {})
    if not isinstance(settings, dict) or len(settings) > 128:
        raise BridgeError("Invalid settings")
    for name, value in settings.items():
        # Legacy test/compare syntax targets a scalar uniform in X36.
        # The add-on resolves its actual type at runtime; UI ranges are not policy.
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,255}", name) or not valid_number(value):
            raise BridgeError("Invalid numeric uniform setting")
    if len(" ".join(f"{n} {float(v):.17g}" for n, v in settings.items()).encode("ascii")) > 3900:
        raise BridgeError("Settings request too large")
    seconds, warm = obj.get("seconds", 5 if op=="compare" else 10), obj.get("warmup_ms", 2000)
    if type(seconds) is not int or not 1 <= seconds <= 30 or type(warm) is not int or not 0 <= warm <= 10000:
        raise BridgeError("Invalid profile duration or warmup")
    if type(obj.get("raw", False)) is not bool:
        raise BridgeError("Invalid raw flag")
    if type(obj.get("telemetry",False)) is not bool:
        raise BridgeError("Invalid telemetry flag")
    return obj

# All executable paths are chosen locally, never by a mailbox job.
BENCH_OPS = {"benchmark_capabilities","benchmark_status","benchmark_start","benchmark_close","benchmark_restart",
             "benchmark_reset","benchmark_set"}
# Existing host IPC enum encoding, not launch-time validation.
BENCH_LIVE_ENUMS = {"camera": ("pan","static"), "lighting": ("sunset","daylight","night")}
BENCH_FLAGS = {"taa":"--no-taa", "ao":"--no-ao", "bloom":"--no-bloom",
               "balloons":"--no-balloons", "artifact_stress":"--artifact-stress",
               "patterns":"--patterns", "hdr_stats":"--hdr-stats",
               "gpu_profile":"--gpu-profile", "paused":"--freeze-animation",
               "flush_l2":"--flush-l2", "fixed_scene_step":"--fixed-scene-step",
               "legacy_cloud_shader":"--legacy-cloud-shader", "legacy_cloud_motion":"--legacy-cloud-motion"}
BENCH_DEFAULTS = {"mode":"pq","width":3440,"height":1440,"fps":120,"peak_nits":1300,
                  "camera":"static","lighting":"daylight","dlss":"off","framegen":1,
                  "taa":True,"ao":True,"bloom":True,"balloons":True,
                  "artifact_stress":False,"patterns":False,"hdr_stats":False,
                  "gpu_profile":False,"paused":False,"flush_l2":False,
                  "fixed_scene_step":False,"legacy_cloud_shader":False,"legacy_cloud_motion":False,
                  "fullscreen":True}
BENCH_LIVE = {"paused":2,"taa":3,"ao":4,"bloom":5,"balloons":6,"artifact_stress":7,
              "patterns":8,"gpu_profile":9,"hdr_stats":10,"camera":11,"lighting":12,
              "fullscreen":13}
BENCH_BLOCKED_KEYS = frozenset({"path","exe","file","dir","image","done_file","log","output","input"})
BENCH_BLOCKED_FLAGS = frozenset({"--image","--done-file","--output","--input","--log","--path","--file","--exe","--dir"})
BENCH_SAFE_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
BENCH_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")

def validate_benchmark_tokens(tokens):
    if not isinstance(tokens, list) or len(tokens) > 128:
        raise BridgeError("Invalid benchmark argument list")
    for tok in tokens:
        if type(tok) is not str:
            raise BridgeError("Unsafe benchmark argument")
        flag, sep, value = tok.partition("=") if tok.startswith("--") else (tok, "", "")
        if (not BENCH_SAFE_VALUE.fullmatch(flag) or ".." in flag or flag.casefold() in BENCH_BLOCKED_FLAGS
                or (sep and (not BENCH_SAFE_VALUE.fullmatch(value) or ".." in value or value.startswith("--")))):
            raise BridgeError("Unsafe benchmark argument")

def validate_benchmark_config(config, live=False):
    if not isinstance(config,dict):
        raise BridgeError("Benchmark config must be an object")
    if len(config) > 64:
        raise BridgeError("Too many benchmark options")
    if "argv" in config:
        if live or set(config) != {"argv"}:
            raise BridgeError("Raw argv must be the complete launch configuration")
        validate_benchmark_tokens(config["argv"])
        return
    for k,v in config.items():
        if type(k) is not str or not BENCH_SAFE_KEY.fullmatch(k) or k.casefold().replace("-", "_") in BENCH_BLOCKED_KEYS:
            raise BridgeError("Unsafe benchmark option")
        if live:
            if k not in BENCH_LIVE:
                raise BridgeError("Setting requires benchmark restart")
            # Current live IPC uses numeric message IDs and integer payloads.
            if k in BENCH_LIVE_ENUMS and type(v) is str:
                if v not in BENCH_LIVE_ENUMS[k]:
                    raise BridgeError("Setting requires benchmark restart")
            elif type(v) not in (bool,int) or not 0 <= v <= 0xffffffff:
                raise BridgeError("Invalid benchmark IPC payload")
            continue
        if k == "extra_args":
            if v is None:continue
            validate_benchmark_tokens(v)
            continue
        # The selected executable owns ranges, enums and option compatibility.
        if v is None or type(v) in (bool,int):
            continue
        if type(v) is float:
            if not math.isfinite(v):raise BridgeError("Invalid benchmark option")
        elif type(v) is str:
            if not BENCH_SAFE_VALUE.fullmatch(v) or ".." in v or v.startswith("--"):
                raise BridgeError("Unsafe benchmark option value")
        else:
            raise BridgeError("Invalid benchmark option")

def merge_benchmark_config(current, incoming):
    validate_benchmark_config(incoming)
    if "argv" in incoming:
        return {"argv": list(incoming["argv"])}
    if "argv" in current:
        if not incoming:
            return {"argv": list(current["argv"])}
        current = BENCH_DEFAULTS
    return {k:v for k,v in (current|incoming).items() if v is not None}

def plan_transition(current,desired,running,runtime=None):
    """Use live IPC only when launch semantics and actual runtime permit it."""
    if not running:return "start",{}
    if current==desired:return "reuse",{}
    if "argv" in current or "argv" in desired or not runtime or runtime.get("fixed_scene") or current.get("extra_args") or desired.get("extra_args"):
        return "restart",{}
    changed={k for k in current.keys()|desired.keys() if current.get(k)!=desired.get(k)}
    if not changed or not changed<=BENCH_LIVE.keys() or "fullscreen" in changed or not changed<=desired.keys():
        return "restart",{}
    live={k:desired[k] for k in sorted(changed)}
    # Avoid translating arbitrary future CLI values into the legacy IPC
    # encoding. Exact documented bool/enum values can be changed live.
    if any((type(v) is not str or v not in BENCH_LIVE_ENUMS[k]) if k in BENCH_LIVE_ENUMS else type(v) is not bool for k,v in live.items()):
        return "restart",{}
    return "live",live

def benchmark_argv(config):
    validate_benchmark_config(config)
    if "argv" in config:
        return list(config["argv"])
    result=[]
    for k,v in config.items():
        if k == "extra_args" or v is None:continue
        flag = "--" + k.replace("_", "-")
        if type(v) is bool:
            if k in BENCH_FLAGS:
                if v != (k in ("taa","ao","bloom","balloons")):result.append(BENCH_FLAGS[k])
            elif v:result.append(flag)
        elif type(v) is float:
            result.extend([flag, format(v, ".17g")])
        else:
            result.extend([flag, str(v)])
    # Preserve the existing named-mode default; raw extra arguments are appended.
    if not config.get("artifact_stress",False):result.append("--no-artifact-stress")
    if config.get("extra_args"):result.extend(config["extra_args"])
    return result

BENCH_CAPABILITIES_MARKER=b"QDOLED_BENCH_CAPABILITIES_V1"
BENCH_CAPABILITIES_LIMIT=128*1024

def benchmark_supports_manifest(path):
    # Older hosts ignore unknown arguments and start rendering. Never probe
    # them by launching --capabilities without the embedded opt-in marker.
    with check_local(path).open("rb") as f:
        overlap=b""
        while True:
            block=f.read(1024*1024)
            if not block:return False
            data=overlap+block
            if BENCH_CAPABILITIES_MARKER in data:return True
            overlap=data[-(len(BENCH_CAPABILITIES_MARKER)-1):]

def parse_benchmark_manifest(data):
    if len(data)>BENCH_CAPABILITIES_LIMIT:
        raise BridgeError("Benchmark capability manifest exceeds transport limit")
    try:
        manifest=json.loads(data)
        if not isinstance(manifest,dict) or manifest.get("schema")!=1 or manifest.get("protocol")!=BENCH_CAPABILITIES_MARKER.decode() or manifest.get("application")!="QDOLEDShaderBenchHost":
            raise ValueError()
        options=manifest.get("options")
        if not isinstance(options,list) or not options or len(options)>512:
            raise ValueError()
        seen=set()
        for option in options:
            if not isinstance(option,dict):raise ValueError()
            flag=option.get("flag")
            if not isinstance(flag,str) or not re.fullmatch(r"--[A-Za-z][A-Za-z0-9_-]*",flag) or flag in seen:
                raise ValueError()
            seen.add(flag)
            if type(option.get("available_in_build")) is not bool:raise ValueError()
        if "--capabilities" not in seen:raise ValueError()
        # This is static executable metadata, not permission to run arbitrary
        # operations or proof that GPU features are active.
        return manifest
    except (ValueError,TypeError,UnicodeError):
        raise BridgeError("Invalid benchmark capability manifest") from None

def query_benchmark_manifest(exe):
    exe=check_local(exe)
    if not benchmark_supports_manifest(exe):
        return {"available":False,"reason":"Installed benchmark predates capability discovery"}
    import tempfile
    import ctypes
    env={k:v for k,v in os.environ.items() if k.upper() not in ("X36_BRIDGE_TOKEN","X36_ACTIONS_TOKEN","GH_TOKEN","GITHUB_TOKEN")}
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    set_dir=kernel.SetDllDirectoryW
    set_dir.argtypes=[ctypes.c_wchar_p];set_dir.restype=ctypes.c_int
    frozen=getattr(sys,"frozen",False)
    with tempfile.TemporaryFile() as output:
        if frozen and not set_dir(None):raise BridgeError("Cannot reset child DLL search path")
        try:
            proc=subprocess.run([str(exe),"--capabilities"],cwd=str(exe.parent),env=env,
                                stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.DEVNULL,
                                shell=False,timeout=8,creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise BridgeError("Benchmark capability query timed out") from None
        finally:
            if frozen:set_dir(sys._MEIPASS)
        if proc.returncode!=0:raise BridgeError("Benchmark capability query failed")
        output.seek(0)
        data=output.read(BENCH_CAPABILITIES_LIMIT+1)
    return {"available":True,"manifest":parse_benchmark_manifest(data)}

def benchmark_window(pid):
    import ctypes as c
    from ctypes import wintypes as w
    u=c.WinDLL("user32",use_last_error=True)
    cbtype=c.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
    u.EnumWindows.argtypes=[cbtype,w.LPARAM];u.EnumWindows.restype=w.BOOL
    u.GetWindowThreadProcessId.argtypes=[w.HWND,c.POINTER(w.DWORD)]
    u.GetClassNameW.argtypes=[w.HWND,w.LPWSTR,c.c_int]
    found=[]
    @cbtype
    def visit(hwnd,_):
        p=w.DWORD();u.GetWindowThreadProcessId(hwnd,c.byref(p))
        if p.value==pid:
            name=c.create_unicode_buffer(128)
            u.GetClassNameW(hwnd,name,len(name))
            if name.value=="QDOLEDShaderBenchHost":found.append(hwnd)
        return True
    u.EnumWindows(visit,0)
    return found[0] if len(found)==1 else None

def benchmark_message(hwnd,command,value=0,close=False):
    import ctypes as c
    from ctypes import wintypes as w
    u=c.WinDLL("user32",use_last_error=True)
    fn=u.SendMessageTimeoutW
    fn.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM,w.UINT,w.UINT,c.POINTER(c.c_size_t)]
    fn.restype=w.LPARAM
    result=c.c_size_t()
    if not fn(hwnd,0x10 if close else 0x8036,command,value,0x2,2000,c.byref(result)):
        raise BridgeError("Benchmark window did not acknowledge command")
    return result.value

def benchmark_decode(bits):
    if bits & 0xffff0000 != 0x36000000:
        raise BridgeError("Install the benchmark build supporting bridge control")
    names=("paused","taa","ao","bloom","balloons","artifact_stress","patterns",
           "gpu_profile","hdr_stats","fullscreen")
    return {**{k:bool(bits & (1<<i)) for i,k in enumerate(names)},
            "camera":"static" if bits & 1024 else "pan",
            "lighting":("sunset","daylight","night","unknown")[(bits>>11)&3],
            "fixed_scene":bool(bits&8192),"reset_pending":bool(bits&16384)}

def benchmark_decode_features(bits, render, output):
    if bits & 0xffff0000 != 0x37000000:
        return None  # optional extension, older benchmark versions
    def dimensions(value):
        w,h=value&0xffff,(value>>16)&0xffff
        return [w,h] if w and h else None
    return {"streamline":bool(bits&1),"dlss_enabled":bool(bits&2),
            "fg_active":bool(bits&4),"inspection_zoom":bool(bits&8),
            "rendered_frame":bool(bits&16),"fg_multiplier":(bits>>8)&15,
            "render_resolution":dimensions(render),"output_resolution":dimensions(output)}

def live_value(key,value):
    return BENCH_LIVE_ENUMS[key].index(value) if key in BENCH_LIVE_ENUMS and isinstance(value,str) else int(value)

def live_state_matches(state,requested):
    return all(k in state and live_value(k,state[k])==live_value(k,v) for k,v in requested.items())

def apply_live_transaction(send,read,wait,check,requested):
    before=read()
    original={key:before[key] for key in requested}
    attempted=[]
    def await_state(expected,cleanup=False):
        deadline=time.monotonic()+15
        while True:
            if not cleanup:check()
            if live_state_matches(read(),expected):return
            if time.monotonic()>=deadline:raise BridgeError("Benchmark runtime state did not match request")
            wait(.15)
    try:
        # Capture all originals first, then verify the combined result.
        for key,value in requested.items():
            check()
            attempted.append(key)
            if send(key,live_value(key,value))!=1:
                raise BridgeError("Benchmark setting rejected")
        await_state(requested)
    except BaseException:
        rollback_ok=True
        for key in reversed(attempted):
            try:
                if send(key,live_value(key,original[key]))!=1:rollback_ok=False
            except (BridgeError,OSError,ValueError):rollback_ok=False
        try:await_state({key:original[key] for key in attempted},cleanup=True)
        except (BridgeError,OSError,ValueError):rollback_ok=False
        if not rollback_ok:raise RestorationError("Benchmark settings rollback not verified; session requires recovery")
        raise

def benchmark_read_state(hwnd):
    state=benchmark_decode(benchmark_message(hwnd,0))
    features=benchmark_message(hwnd,16)
    if features & 0xffff0000 == 0x37000000:
        state.update(benchmark_decode_features(features,benchmark_message(hwnd,14),benchmark_message(hwnd,15)))
    return state

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BridgeError("HTTP redirect refused")

QUEUE_LIMIT=32
OUTBOX_LIMIT=512*1024*1024
OUTBOX_FILE_LIMIT=8192
CANCELLABLE_JOBS={"deploy","framewarp_compare","framewarp_test","test","fps","profile","compare","test_matrix","test_plan","capture"}

def queue_requests(legacy,queue,session,last):
    candidates=[legacy]
    if isinstance(queue,dict) and queue.get("session")==session:
        if set(queue)!={"session","jobs"} or not isinstance(queue["jobs"],list) or len(queue["jobs"])>QUEUE_LIMIT:
            raise BridgeError("Invalid mailbox queue")
        for job in queue["jobs"]:
            if not isinstance(job,dict) or "session" in job:raise BridgeError("Invalid queued job")
            candidates.append(job|{"session":session})
    by_id={}
    for job in candidates:
        if not isinstance(job,dict) or job.get("session")!=session or type(job.get("id")) is not int or not last<job["id"]<=1000000000:continue
        if job["id"] in by_id and by_id[job["id"]]!=job:raise BridgeError("Conflicting requests for same job ID")
        by_id[job["id"]]=job
    return by_id[min(by_id)] if by_id else None

def cancel_matches(obj,session,jid):
    return isinstance(obj,dict) and set(obj)=={"session","id"} and obj["session"]==session and type(obj["id"]) is int and obj["id"]==jid

def result_path_valid(name):
    return isinstance(name,str) and re.fullmatch(r"results/[a-f0-9]{32}/[1-9][0-9]{0,9}/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+",name) is not None and all(part not in (".","..") for part in name.split("/"))

class ResultOutbox:
    """Disk-backed result files bound to the locally authorized repo/branch."""
    def __init__(self,root):
        self.root=check_local(root);self.root.mkdir(parents=True,exist_ok=True)
        self.files={};self.bytes=0
        for path in self.root.rglob("*"):
            check_local(path)
            if path.is_dir():continue
            if not path.is_file():raise BridgeError("Invalid local outbox entry")
            name=path.relative_to(self.root).as_posix()
            if not result_path_valid(name):
                if re.fullmatch(r".+\.[a-f0-9]{16}\.tmp",name):continue
                raise BridgeError("Invalid local outbox filename")
            size=path.stat().st_size
            if size>450000:raise BridgeError("Invalid local outbox file size")
            self.files[name]=size;self.bytes+=size
        if self.bytes>OUTBOX_LIMIT or len(self.files)>OUTBOX_FILE_LIMIT:
            raise BridgeError("Local result outbox exceeds bounds")

    def put(self,name,data):
        if not result_path_valid(name) or len(data)>450000:raise BridgeError("Invalid outbox result")
        path=check_local(self.root/name)
        size=self.bytes-self.files.get(name,0)+len(data)
        terminal=bool(re.fullmatch(r"results/[a-f0-9]{32}/[0-9]+/result\.json",name))
        if size>OUTBOX_LIMIT-(0 if terminal else 450000) or len(self.files)+(name not in self.files)>OUTBOX_FILE_LIMIT-(0 if terminal else 1):
            raise BridgeError("Local result outbox full; recover pending uploads")
        path.parent.mkdir(parents=True,exist_ok=True)
        atomic_write(path,data)
        self.files[name]=len(data);self.bytes=size

    def flush(self,send,limit=32):
        def order(name):
            parts=name.split("/")
            return (parts[1],int(parts[2]),len(parts)==4 and parts[3]=="result.json",name)
        for name in sorted(self.files,key=order)[:limit]:
            path=check_local(self.root/name)
            send(name,bounded_read(path,450000))
            path.unlink()
            self.bytes-=self.files.pop(name)
        return len(self.files)

class Mailbox:
    def __init__(self, repo, token):
        if not re.fullmatch(r"mspeedo/[A-Za-z0-9_.-]+", repo):
            raise BridgeError("Use a dedicated private repository in your mspeedo account")
        self.repo, self.token = repo, token
        self.cancel_event=None
        self.outbox=None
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
    def read_json(self,name,limit):
        meta=self.get(name)
        if meta is None:
            return None
        if meta.get("size", 0)>limit or meta.get("encoding")!="base64":
            raise BridgeError("Request file too large or invalid")
        data=base64.b64decode(meta["content"])
        if len(data)>limit:raise BridgeError("Mailbox JSON exceeds limit")
        return json.loads(data)
    def request(self):return self.read_json("request.json",8192)
    def queued_request(self,session,last):
        return queue_requests(self.request(),self.read_json("queue.json",65536),session,last)
    def put(self,name,data):
        if self.outbox is not None and name.startswith("results/"):
            self.outbox.put(name,data);return
        self.send(name,data)
    def send(self, name, data):
        if len(data)>450000:
            raise BridgeError("Mailbox file too large")
        for attempt in range(3):
            old=self.get(name)
            body={"message":"X36 bridge: "+name, "branch":self.branch,
                  "content":base64.b64encode(data).decode("ascii")}
            if old is not None:
                if old.get("encoding")=="base64" and base64.b64decode(old.get("content",""))==data:return
                body["sha"]=old["sha"]
            try:
                self.api("/contents/"+PREFIX+"/"+name, "PUT", body)
                return
            except BridgeError as e:
                if "HTTP 409" not in str(e) or attempt==2:
                    raise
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

class PlanBuffer:
    """Defer result writes; preserve the normal mailbox file format and links."""
    def __init__(self,box,root):
        self.box=box;self.root=root;self.token=getattr(box,"token",None)
        self.files={};self.bytes=0
        self.disk_backed=getattr(box,"outbox",None) is not None
    def put(self,name,data):
        if not name.startswith(self.root) or len(data)>450000:
            raise BridgeError("Invalid plan result file")
        previous=self.files.get(name,0 if self.disk_backed else b"")
        size=self.bytes-(previous if self.disk_backed else len(previous))+len(data)
        if size>PLAN_BUFFER_LIMIT:raise BridgeError("Test plan result buffer full; split the plan")
        if self.disk_backed:self.box.put(name,data)
        self.files[name]=len(data) if self.disk_backed else data;self.bytes=size
    def upload(self,name,data):
        return Mailbox.upload(self,name,data)
    def flush(self):
        if not self.disk_backed:
            for name,data in self.files.items():self.box.put(name,data)

CAPTURE_LIMIT=128*1024*1024

def capture_metadata(folder,root):
    folder=check_local(folder)
    if folder.parent.resolve()!=root.resolve() or not folder.is_dir():
        raise BridgeError("Unexpected capture output directory")
    values=bounded_read(folder/"capture.txt",256).decode("ascii").split()
    if len(values)!=7:raise BridgeError("Invalid capture metadata")
    w,h,fmt,color,size,frame,mode=map(int,values)
    stride={1:4,2:4,3:8,4:4,5:4}.get(fmt)
    if not stride or min(w,h)<1 or size!=w*h*stride or size>CAPTURE_LIMIT or mode not in (1,2,3) or color not in range(5):
        raise BridgeError("Invalid capture dimensions or format")
    return {"width":w,"height":h,"pixel_format":fmt,"color_space":color,"bytes":size,"frame":frame,"mode":mode}

def hdrraw_capture(meta,data):
    # Reuse the benchmark's existing HDRRAW1 format, including its exact
    # packed PQ and half-float scRGB payload. Refuse ambiguous color spaces.
    w,h,fmt,color=map(meta.get,("width","height","pixel_format","color_space"))
    if fmt in (1,2) and color==1:
        if fmt==2:
            data=b"".join(struct.pack("<I",((v&1023)<<20)|((v>>20)&1023)|(v&0xc00ffc00)) for (v,) in struct.iter_unpack("<I",data))
        return struct.pack("<8sIIII",b"HDRRAW1\0",w,h,2,4)+data
    if fmt==3 and color==2:
        return struct.pack("<8sIIII",b"HDRRAW1\0",w,h,1,8)+data
    return None

def capture_preview(meta,data):
    w,h,fmt,color=map(meta.get,("width","height","pixel_format","color_space"))
    if (fmt not in (1,2,3,4,5) or color not in (1,2,3)
            or (color==1 and fmt not in (1,2)) or (color==2 and fmt!=3)
            or (color==3 and fmt not in (4,5))):
        raise BridgeError("Unsupported color space for SDR preview")
    # Fixed view transform, identical for before and after. Nearest sampling
    # avoids mixing encoded HDR signals. Preview is for inspection only.
    scale=min(1.,800/w,600/h)
    ow,oh=max(1,int(w*scale)),max(1,int(h*scale))
    def pq(v):
        u=(v/1023.)**(1/78.84375)
        return 10000*(max(u-.8359375,0)/max(18.8515625-18.6875*u,1e-9))**(1/.1593017578125)
    lut=[pq(i) for i in range(1024)] if color==1 else None
    def srgb(v):
        v=max(0.,min(1.,v))
        return int(255*(12.92*v if v<=.0031308 else 1.055*v**(1/2.4)-.055)+.5)
    rows=bytearray()
    for y in range(oh):
        rows.append(0)
        sy=min(h-1,int((y+.5)*h/oh))
        for x in range(ow):
            sx=min(w-1,int((x+.5)*w/ow))
            offset=(sy*w+sx)*(8 if fmt==3 else 4)
            if color==3:
                rgb=data[offset:offset+3]
                rows.extend(rgb[::-1] if fmt==5 else rgb)
                continue
            if color==1:
                v=struct.unpack_from("<I",data,offset)[0]
                r,g,b=lut[v&1023],lut[(v>>10)&1023],lut[(v>>20)&1023]
                if fmt==2:r,b=b,r
                r,g,b=1.660491*r-.587641*g-.07285*b,-.12455*r+1.1329*g-.008349*b,-.018151*r-.100579*g+1.11873*b
            else:
                r,g,b,_=struct.unpack_from("<4e",data,offset)
                r,g,b=(v*80 if math.isfinite(v) else 0 for v in (r,g,b))
            # Fixed 100-nit shoulder: map luminance rather than clipping
            # individual highlights. This is not a calibrated HDR display.
            lum=max(0.,.2126*r+.7152*g+.0722*b)
            factor=1/(100+lum)
            rows.extend((srgb(r*factor),srgb(g*factor),srgb(b*factor)))
    def chunk(name,payload):
        return struct.pack(">I",len(payload))+name+payload+struct.pack(">I",zlib.crc32(name+payload)&0xffffffff)
    png=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",ow,oh,8,2,0,0,0))+chunk(b"IDAT",zlib.compress(rows,6))+chunk(b"IEND",b"")
    return png,ow,oh

def upload_capture_payload(box,name,data,compress=False):
    packed=zlib.compress(data,1) if compress else data
    if len(packed)>MAX_REPLY:
        raise BridgeError("Capture exceeds remote transfer limit; use preview or local")
    # Text chunks are compatible with GitHub connector clients. Concatenate
    # decoded bytes in order, then decompress once for native HDRRAW.
    files=[]
    for i,offset in enumerate(range(0,len(packed),300000),1):
        path=name+f".part{i:03d}.b64"
        box.put(path,base64.b64encode(packed[offset:offset+300000]))
        files.append(PREFIX+"/"+path)
    return {"files":files,"encoding":"base64 chunks","compression":"zlib" if compress else "none",
            "bytes":len(data),"sha256":sha(data)}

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

def candidate_source(data):
    """Rename candidate-owned texture identifiers and the technique, never pass names.
    Restrict to the known standalone X36 source shape; do not rewrite comments/strings.
    ReShade shares same-named textures across effects, even without pooled=true.
    """
    src=data.decode("utf-8-sig")
    token=re.compile(r'//[^\r\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|[A-Za-z_]\w*|\w+|[^\w\s]|\s+')
    chunks=token.findall(src)
    if "".join(chunks)!=src:
        raise BridgeError("Unsupported candidate source token")
    masked="".join(re.sub(r"[^\r\n]"," ",t) if t.startswith(("//","/*",'"')) else t for t in chunks)
    # Accept only X36's exact filename-hash alias scheme. Strip it from B
    # before applying the bridge's collision-free reserved candidate prefix.
    # This also isolates B if two filenames happen to hash to the same value.
    alias_line = r"#define ([A-Za-z_]\w*) X36_TEXTURE_JOIN\(X36_([A-Za-z_]\w*)_, __FILE_NAME_HASH__\)"
    alias_block = re.search(
        r"(?m)^#define X36_TEXTURE_JOIN_IMPL\(name, suffix\) name ## suffix\r?\n"
        r"#define X36_TEXTURE_JOIN\(name, suffix\) X36_TEXTURE_JOIN_IMPL\(name, suffix\)\r?\n"
        r"(?:" + alias_line + r"\r?\n)+", masked)
    auto_names = None
    if alias_block:
        pairs = re.findall(alias_line, alias_block.group())
        auto_names = {name for name, stem in pairs}
        if len(auto_names) != len(pairs) or any(name != stem for name, stem in pairs):
            raise BridgeError("Invalid X36 filename-hash texture aliases")
        src = src[:alias_block.start()] + src[alias_block.end():]
        chunks = token.findall(src)
        if "".join(chunks) != src:
            raise BridgeError("Unsupported candidate source token")
        masked = "".join(re.sub(r"[^\r\n]"," ",t) if t.startswith(("//","/*",'"')) else t for t in chunks)
    if re.search(r"\bpooled\s*=",masked) or "##" in masked or re.search(r"\bnamespace\b",masked):
        raise BridgeError("Compare refuses pooled textures, namespaces or token-pasted resources")
    if re.search(r"(?m)^\s*#\s*include\b",masked):
        # Check each real include directive against the original text at the same offset.
        for m in re.finditer(r"(?m)^[ \t]*#[ \t]*include\b[^\r\n]*",masked):
            if not re.fullmatch(r'[ \t]*#[ \t]*include[ \t]+"ReShade\.fxh"[ \t]*(?://[^\r\n]*)?',src[m.start():m.end()].rstrip()):
                raise BridgeError("Compare only supports the standard ReShade.fxh include")
    names=set(re.findall(r"\btexture(?:[123][Dd])?\s+([A-Za-z_]\w*)\s*(?=[<:{;])",masked))
    # Fail closed for declarations this deliberately narrow transformer cannot isolate.
    decls=re.findall(r"\btexture(?:[123][Dd])?\s+([A-Za-z_]\w*)",masked)
    if not names or any(x not in names for x in decls):
        raise BridgeError("Unrecognized X36 texture declaration")
    if auto_names is not None and names != auto_names:
        raise BridgeError("X36 filename-hash aliases must cover every texture declaration")
    if re.findall(r"\btechnique\s+([A-Za-z_]\w*)",masked)!=["EOTF_Boost_1D_APL_LUT"]:
        raise BridgeError("Compare requires exactly the canonical X36 technique")
    if any(t.startswith("X36BridgeB_") or t==CANDIDATE_TECHNIQUE for t in chunks):
        raise BridgeError("Reserved comparison identifier already used")
    replacements={n:"X36BridgeB_"+n for n in names}
    replacements["EOTF_Boost_1D_APL_LUT"]=CANDIDATE_TECHNIQUE
    out="".join(replacements.get(t,t) for t in chunks).encode("utf-8")
    if len(out)>MAX_SHADER:raise BridgeError("Isolated candidate exceeds shader limit")
    return out,sorted(names)

def comparison_report(windows):
    # Each B is compared with the mean of the immediately adjacent A medians.
    # This is a local drift estimate, not a significance test.
    pairs=[]
    for i in range(1,len(windows)-1,2):
        a,b,z=windows[i-1:i+2]
        row={"candidate_window":i+1}
        for key in ("technique_ms","sum_pass_ms","outside_pass_ms"):
            x=a["metrics_ms"][key]["median"];y=b["metrics_ms"][key]["median"];v=z["metrics_ms"][key]["median"]
            baseline=(x+v)/2
            row[key]={"baseline_ms":baseline,"candidate_ms":y,"saving_ms":baseline-y,
                      "saving_percent":100*(baseline-y)/baseline if baseline>0 else None,
                      "baseline_drift_ms":abs(x-v)}
        pairs.append(row)
    result={}
    for key in ("technique_ms","sum_pass_ms","outside_pass_ms"):
        vals=[x[key]["saving_ms"] for x in pairs]
        drift=[x[key]["baseline_drift_ms"] for x in pairs]
        result[key]={"median_saving_ms":statistics.median(vals),"min_saving_ms":min(vals),
                     "max_saving_ms":max(vals),"max_baseline_drift_ms":max(drift),
                     "all_pairs_improved":all(v>0 for v in vals),
                     "saving_exceeds_max_baseline_drift":statistics.median(vals)>max(drift)}
    clocks=[]
    for i in range(1,len(windows)-1,2):
        medians=[w.get("gpu_telemetry",{}).get("metrics",{}).get("graphics_clock_mhz",{}).get("median") for w in windows[i-1:i+2]]
        if all(v is not None and v>0 for v in medians):
            a,b,z=medians;base=(a+z)/2
            clocks.append({"candidate_window":i+1,"baseline_clock_mhz":base,"candidate_clock_mhz":b,
                           "difference_percent":100*(b-base)/base,"baseline_clock_drift_percent":100*abs(a-z)/base})
    return {"pairs":pairs,"aggregate":result,"clock_comparison":{"pairs":clocks,
            "warning":any(abs(c["difference_percent"])>3 or c["baseline_clock_drift_percent"]>3 for c in clocks),
            "heuristic_threshold_percent":3,"adapter_match_verified":False}}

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
    indices=defaultdict(set)
    for p in passes:indices[p["pass_name"]].add(p["pass_index"])
    for p in passes:
        name=p["pass_name"]
        if len(indices[name])>1:name=f"{name} [pass {p['pass_index']}]"
        by_frame[p["frame"]][name]=p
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
          "sum_pass_ms","outside_pass_ms","host_epoch","host_frame",*REPORT_SETTINGS]
    writer=csv.writer(out)
    writer.writerow(cols+[n+suffix for n in names for suffix in ("_ms","_gap_before_ms")])
    for r in frames:
        p=by_frame[r["frame"]]
        writer.writerow([r.get(k,"") for k in cols]+[p.get(n,{}).get(k,"") for n in names for k in ("pass_ms","gap_before_ms")])
    intervals=[float(r["previous_present_interval_ms"]) for r in valid if r.get("previous_present_interval_ms") and float(r["previous_present_interval_ms"])>0]
    fps_stats=summarize([1000.0/dt for dt in intervals])
    if intervals:
        fps_stats["from_mean_interval"]=1000.0/statistics.mean(intervals)
        fps_stats["from_median_interval"]=1000.0/statistics.median(intervals)
        fps_stats["p01_low"]=1000.0/percentile(intervals,.99)
        fps_stats["p05_low"]=1000.0/percentile(intervals,.95)
    # Callback intervals can be strongly bimodal under FG/MFG. A reciprocal
    # of each interval followed by an arithmetic mean overstates throughput.
    # Preserve the legacy fps object, but expose a clearly named primary rate.
    total_interval_ms=math.fsum(intervals)
    callback_metrics={"rate_hz":1000.0*len(intervals)/total_interval_ms if total_interval_ms>0 else None,
                      "interval_count":len(intervals),"total_interval_ms":total_interval_ms,
                      "rendered_fps":None,"displayed_fps":None}
    # Native Windows text streams write CRLF. Normalize before matching line anchors.
    meta="\n".join(files["session.txt"].decode("utf-8-sig").splitlines())
    missing=re.search(r"^Present callbacks without target submission: (\d+)$",meta,re.M)
    stop_reason=re.search(r"^Stop reason: (.+)$",meta,re.M)
    settings_changed=bool(valid and any(any(r.get(k,"")!=valid[0].get(k,"") for k in REPORT_SETTINGS) for r in valid))
    elapsed=[float(r["elapsed_ms"]) for r in valid if r.get("elapsed_ms")]
    technique=[float(r["technique_ms"]) for r in valid if r.get("technique_ms")]
    stability={}
    for key,values in (("technique_ms",technique),("present_interval_ms",intervals)):
        if len(values)>=4:
            m=statistics.median(values);mid=len(values)//2
            first=statistics.median(values[:mid]);last=statistics.median(values[mid:])
            stability[key]={"median_absolute_deviation_ms":statistics.median(abs(v-m) for v in values),
                            "first_half_median_ms":first,"second_half_median_ms":last,
                            "half_drift_percent":100*(last-first)/m if m>0 else None}
    report={"measurement_stability":stability,
            "present_callback_metrics":callback_metrics,
            "fps_primary_metric":"present_callback_metrics.rate_hz",
            "fps_metric_source":"ReShade present callback intervals; not guaranteed rendered or display FPS",
            "fps_legacy_note":"Legacy fps.mean/median/p95/p99/max/min summarize instantaneous inverse intervals, not throughput; under FG/MFG they may be highly misleading. Use present_callback_metrics.rate_hz for aggregate callback rate.",
            "capture_quality":{"missing_technique_submissions":int(missing.group(1)) if missing else None,
                               "stop_reason":stop_reason.group(1) if stop_reason else None,
                               "recorded_settings_changed":settings_changed,
                               "last_sample_elapsed_ms":max(elapsed) if elapsed else None},
            "submitted":len(frames),"valid_without_overlay":len(valid),"statuses":dict(Counter(r["status"] for r in frames)),
            "metrics_ms":metrics,"fps":fps_stats,"first_settings":{k:valid[0].get(k,"") for k in REPORT_SETTINGS} if valid else {},
            "last_settings":{k:valid[-1].get(k,"") for k in REPORT_SETTINGS} if valid else {}}
    return report,out.getvalue().encode(),files

def require_valid_profile_samples(report,context="Test"):
    """Fail closed while preserving bounded, actionable timestamp diagnostics."""
    valid=report["valid_without_overlay"];submitted=report["submitted"]
    if valid and valid==submitted:return
    statuses=report["statuses"]
    known=("ok","pending","query_not_ready","query_identity_mismatch","invalid_timestamps",
           "duplicate_technique","drain_incomplete")
    parts=[f"{key}={statuses[key]}" for key in known if statuses.get(key)]
    unknown=sum(value for key,value in statuses.items() if key not in known)
    if unknown:parts.append(f"unknown={unknown}")
    overlay=max(0,statuses.get("ok",0)-valid)
    if overlay:parts.append(f"overlay_excluded={overlay}")
    raise BridgeError(f"{context} contains invalid samples (valid {valid}/{submitted}; "+(", ".join(parts) or "no rows")+")")

def validate_capture_quality(report,seconds,workload=None,fps_only=False):
    q=report["capture_quality"]
    if q["stop_reason"] not in (None,"capture ended"):
        reason=q["stop_reason"]
        known={"bridge shutdown","pair cleanup","scope cleanup","runtime destroyed","effect reloaded"}
        raise BridgeError("Capture ended prematurely ("+(reason if reason in known else "unknown stop reason")+"); inspect profiler diagnostics")
    if report["valid_without_overlay"]<2:
        raise BridgeError("Insufficient valid timing samples")
    if q["last_sample_elapsed_ms"] is not None and q["last_sample_elapsed_ms"]<seconds*800:
        raise BridgeError("Capture shorter than requested measurement window")
    if not fps_only and q["recorded_settings_changed"]:
        raise BridgeError("Settings changed during capture")
    # FG can legitimately produce presents without a shader submission,
    # depending on interposer order. Report, rather than misclassify, those.
    missing=q["missing_technique_submissions"]
    if not fps_only and workload is not None and workload.get("fg_active") is False and missing is not None and missing>1:
        raise BridgeError("Capture has missing target technique submissions")
    q["fg_active_at_boundaries"]=workload.get("fg_active") if workload is not None else None
    q["missing_submissions_warning"]=bool(missing and missing>1)
    q["validated"]=True

# Locally selected log only: no arbitrary remote filesystem read.
LOG_HEADER=re.compile(r"^(?:\d{4}-\d\d-\d\dT)?\d\d:\d\d:\d\d:\d{3}\s+\[\s*\d+\]\s+\|\s*(ERROR|WARN(?:ING)?|INFO|DEBUG|FATAL)\s*\|\s*(.*)$")
LOG_NAMES=("ReShade.log","ReShade.log[0-9]*","dxgi.log","d3d11.log","d3d12.log","d3d9.log","opengl32.log","vulkan.log")
LOG_SCAN_LIMIT=16*1024*1024
LOG_OUTPUT_LIMIT=256*1024
BENCH_ERROR=re.compile(r"\b(?:error|fatal|exception|crash(?:ed)?|fail(?:ed|ure|ing)?|device.removed|device.hung|out.of.memory|not supported|could not|cannot|invalid argument|assertion|0x8[0-9a-f]{7})\b",re.I)
BENCH_WARN=re.compile(r"\b(?:warn(?:ing)?|fallback|disabled|unavailable|unsupported)\b",re.I)
BENCH_CONTEXT=re.compile(r"\b(?:D3D12|DXGI|PSO|DLSS|FG|Streamline|frame generation|framegen|ray tracing|DXR|swapchain|GPU|adapter|ReShade)\b",re.I)

def log_records(data,source,include_context=True):
    """Filter relevant records only, retaining multiline ReShade diagnostics."""
    if source=="reshade":
        records=[];current=None
        for line in data.splitlines():
            m=LOG_HEADER.match(line)
            if m:
                if current is not None:records.append(current)
                level=m.group(1)
                current=["warning" if level.startswith("WARN") else "error" if level in ("ERROR","FATAL") else "info",line]
            elif current is not None:
                current[1]+="\n"+line
        if current is not None:records.append(current)
        return [(level,text) for level,text in records if level in ("warning","error")]
    records=[]
    for line in data.splitlines():
        if BENCH_ERROR.search(line):level="error"
        elif BENCH_WARN.search(line):level="warning"
        elif include_context and BENCH_CONTEXT.search(line):level="info"
        else:continue
        records.append((level,line))
    return records

def compiler_diagnostics(data):
    records=log_records(data,"reshade")
    return ("\n\n".join(text for _,text in records)+"\n") if records else "No ReShade errors or warnings found in selected log.\n"

def log_candidates(directories):
    paths=[]
    for directory in directories:
        if directory is None:continue
        for pattern in LOG_NAMES:
            try:
                for path in directory.glob(pattern):
                    try:
                        check_local(path)
                        st=path.stat()
                        if stat.S_ISREG(st.st_mode):paths.append((st.st_mtime_ns,path))
                    except (OSError,BridgeError):pass
            except OSError:pass
    return list(dict.fromkeys(path for _,path in sorted(paths,key=lambda v:v[0],reverse=True)))[:32]

def discover_log(shader):
    candidates=log_candidates(list(shader.parents)[:5])
    return candidates[0] if candidates else None

def process_image_path(pid):
    # Query only the locally selected process; no shell or process memory read.
    if not pid or os.name!="nt":return None
    import ctypes as c
    from ctypes import wintypes as w
    kernel=c.WinDLL("kernel32",use_last_error=True)
    kernel.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];kernel.OpenProcess.restype=w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes=[w.HANDLE,w.DWORD,w.LPWSTR,c.POINTER(w.DWORD)]
    kernel.QueryFullProcessImageNameW.restype=w.BOOL
    kernel.CloseHandle.argtypes=[w.HANDLE]
    handle=kernel.OpenProcess(0x1000,False,pid)
    if not handle:return None
    try:
        buf=c.create_unicode_buffer(32768);size=w.DWORD(len(buf))
        if kernel.QueryFullProcessImageNameW(handle,0,buf,c.byref(size)):return Path(buf.value)
    finally:kernel.CloseHandle(handle)
    return None

def log_cursor(path):
    try:
        with check_local(path).open("rb") as f:
            st=os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):return None
            size=st.st_size
            head=f.read(min(size,256))
            f.seek(max(0,size-256));tail=f.read(min(size,256))
            return (st.st_dev,st.st_ino,size,head,tail,st.st_mtime_ns)
    except (OSError,BridgeError):return None

def read_log_slice(path,previous=None,force_new=False):
    """Read appended bytes, or a bounded tail after truncation/replacement."""
    with check_local(path).open("rb") as f:
        st=os.fstat(f.fileno());size=st.st_size
        if not stat.S_ISREG(st.st_mode):raise BridgeError("Diagnostic source is not a regular file")
        offset=0
        if previous is not None and not force_new:
            dev,ino,oldsize,head,tail,_=previous
            if (dev,ino)==(st.st_dev,st.st_ino) and size>=oldsize:
                same_head=f.read(len(head))==head
                f.seek(max(0,oldsize-len(tail)))
                if same_head and f.read(len(tail))==tail:offset=oldsize
        start=max(offset,size-LOG_SCAN_LIMIT)
        f.seek(start)
        data=f.read(min(LOG_SCAN_LIMIT,size-start))
    # If the bounded tail starts mid-record, do not mislabel it as a new error.
    if start>offset and b"\n" in data:data=data.split(b"\n",1)[1]
    return data.decode("utf-8-sig",errors="replace"),start>offset

def redact_diagnostic(text,local_paths=(),secrets_to_hide=()):
    for value in sorted((str(v) for v in (*local_paths,*secrets_to_hide) if v),key=len,reverse=True):
        text=re.sub(re.escape(value),"<redacted>",text,flags=re.I)
        # Shader compilers may use forward slashes on Windows.
        alt=value.replace("\\","/")
        if alt!=value:text=re.sub(re.escape(alt),"<redacted>",text,flags=re.I)
    # Redact common absolute paths, credentials and contact identifiers; preserve
    # compiler filename/line information where it appears outside an absolute path.
    text=re.sub(r'(?i)(?:[A-Z]:[\\/]|\\\\)[^\r\n"\'<>|]*?(?=(?:\s+(?:at|with|error|warning|failed)\b)|["\'<>|]|\r|\n|$)',"<local-path>",text)
    text=re.sub(r'(?i)\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]+|Bearer\s+[A-Za-z0-9._~+/-]+=*)',"<credential>",text)
    text=re.sub(r'(?i)\b(?:password|passwd|token|api[_-]?key|secret|authorization)\s*[:=]\s*(?:"[^"]*"|\'[^\']*\'|[^\s,;]+)',"<credential>",text)
    text=re.sub(r'(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b',"<email>",text)
    text=re.sub(r"(?i)(https?://[^\s?]+)\?[^\s\"'<>]+",r"\1?<redacted>",text)
    return text

def diagnostic_payload(records,local_paths=(),secrets_to_hide=()):
    counts={level:sum(1 for kind,_ in records if kind==level) for level in ("error","warning","info")}
    lines=[];used=0;truncated=False
    for level,text in reversed(records):
        safe=redact_diagnostic(text,local_paths,secrets_to_hide)
        raw=(f"[{level.upper()}] "+safe+"\n").encode("utf-8")
        if len(raw)>16384:raw=raw[:16384]+b"\n[Record truncated.]\n";truncated=True
        if used+len(raw)>LOG_OUTPUT_LIMIT:truncated=True;break
        lines.append(raw);used+=len(raw)
    payload=b"\n".join(reversed(lines))
    if truncated:payload=b"[Older or oversized diagnostic records omitted.]\n"+payload
    # A short error/warning preview is useful even before fetching full log files.
    preview=[]
    for level,text in reversed(records):
        if level=="info":continue
        safe=redact_diagnostic(text,local_paths,secrets_to_hide)
        preview.append({"level":level,"message":safe[:1000]})
        if len(preview)>=5:break
    return payload,counts,list(reversed(preview)),truncated

class Session:
    def __init__(self,box,shader,pid,minutes,log_path,recover_original=False,benchmark=None,log_explicit=False):
        self.update_root=None
        self.update_info=None
        self.update_after_close=False
        self.cleanup_ok=False
        self.installer=None
        self.box,self.shader,self.pid=box,shader,pid
        self.control_only=shader is None
        self.log_path=log_path
        self.log_explicit=log_explicit
        image=benchmark if benchmark is not None else process_image_path(pid)
        self.log_directories=([image.parent] if image is not None else [])
        if shader is not None and not self.log_directories:self.log_directories.extend(list(shader.parents)[:5])
        if log_path is not None and log_path.parent not in self.log_directories:self.log_directories.append(log_path.parent)
        self.benchmark=benchmark
        self.benchmark_manifest_cache=None
        self.benchmark_manifest_signature=None
        self.benchmark_launch_generation=0
        self.benchmark_last_exit=None
        self.last_job_diagnostics=None
        self.last_log_signature=None
        self.last_log_result=None
        self.colourspace=None
        self.colourspace_client=None
        self.child=None
        self.benchmark_config=dict(BENCH_DEFAULTS)
        self.standalone_base=None # comparison baseline saved before standalone revisions
        self.last_diagnostics=None
        self.root=check_local(Path(os.environ["LOCALAPPDATA"])/"X36Bridge")
        self.root.mkdir(parents=True,exist_ok=True)
        self.session=secrets.token_hex(16)
        self.dir=self.root/self.session
        self.dir.mkdir()
        self.lock=self.root/"active.lock" # compatibility marker for old bridge versions
        self.guard=SessionGuard(self.root/"session.guard")
        self.backup=shader.with_name("."+SHADER+".bridge-original.bak") if shader is not None else None
        self.journal=shader.with_name("."+SHADER+".bridge-state.json") if shader is not None else None
        self.candidate=shader.with_name(CANDIDATE) if shader is not None else None
        self.candidate_journal=shader.with_name("."+CANDIDATE+".bridge-state.json") if shader is not None else None
        self.recover_original=recover_original
        self.recovery_reload=False
        self.touched=False
        self.last_job=0
        self.job_cancel=threading.Event()
        self.job_monitor_stop=threading.Event()
        self.job_monitor=None
        self.progress_lock=threading.Lock()
        self.progress_info={}
        self.stop_event=threading.Event()
        self.box.cancel_event=self.stop_event
        self.original=None
        self.current_hash=None
        # Zero is an explicit local opt-in to a session without an overall deadline.
        # Keep the short renewable add-on lease and all per-operation deadlines.
        self.end=math.inf if minutes==0 else time.monotonic()+minutes*60
        self.expiry=None if minutes==0 else int(time.time()+minutes*60)
        self.seq=0
        self.owns_lock=False
        self.ready=False
        self.keep_display_until=0.
        self.display_refresh_ok=None
        self.heartbeat_stop=threading.Event()
        self.heartbeat_thread=None
        self.lease_lock=threading.Lock()
    def benchmark_capture_available(self):
        root=getattr(self,"benchmark_capture_root",None)
        if root is None or not self.benchmark_running():return False
        try:return bounded_read(check_local(root/"ready.txt"),64).decode("ascii").strip()==str(self.child.pid)
        except (BridgeError,OSError,ValueError):return False

    def benchmark_running(self):
        child=self.child
        return child is not None and child.poll() is None

    def benchmark_clear_ipc(self):
        # A newly started add-on begins at sequence zero. Never replay a
        # previous process's command or trust its ready marker.
        self.ready=False
        for name in ("ready.txt","command.txt"):
            (self.dir/name).unlink(missing_ok=True)
        for p in self.dir.glob("*.result"):
            if re.fullmatch(r"[0-9]+\.result",p.name):p.unlink(missing_ok=True)
        for pattern in ("*.armed","*.reset"):
            for p in self.dir.glob(pattern):
                if re.fullmatch(r"[0-9]+\.(?:armed|reset)",p.name):p.unlink(missing_ok=True)

    def benchmark_stop(self,cleanup=False):
        if self.child is None:return
        already_exited=not self.benchmark_running()
        forced=False
        if self.benchmark_running():
            # Restore settings before closing when the profiler is connected.
            if not cleanup and (self.dir/"ready.txt").exists():
                try:self.local("shutdown 0",timeout=12)
                except BridgeError:pass
            hwnd=benchmark_window(self.child.pid)
            if hwnd:
                try:benchmark_message(hwnd,0,close=True)
                except BridgeError:pass
            try:self.child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                forced=True
                self.child.terminate()
                self.child.wait(timeout=8)
        self.benchmark_last_exit={"pid":self.child.pid,"exit_code":self.child.poll(),"exited_before_bridge_close":already_exited,"terminated_by_bridge":forced}
        self.child=None
        if not cleanup:self.keep_display_until=time.monotonic()+120
        self.pid=0
        self.benchmark_clear_ipc()
        self.lease(cleanup)

    def benchmark_state(self):
        running=self.benchmark_running()
        result={"running":running,"pid":self.child.pid if running else None,
                "config":dict(self.benchmark_config),
                "addon_connected":running and (self.dir/"ready.txt").exists()}
        if self.child is not None and not running:result["exit_code"]=self.child.poll()
        if running:
            hwnd=benchmark_window(self.child.pid)
            if hwnd:
                try:result["runtime"]=benchmark_read_state(hwnd)
                except BridgeError:result["runtime_control_available"]=False
        return result

    def reset_benchmark_scene(self,hwnd):
        if benchmark_message(hwnd,1)!=1:raise BridgeError("Scene reset rejected")
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            self.check_stop()
            if not benchmark_decode(benchmark_message(hwnd,0))["reset_pending"]:return
            self.stop_event.wait(.05)
        raise BridgeError("Scene reset was not consumed by render loop")

    def benchmark_capabilities(self):
        if self.benchmark is None:raise BridgeError("Benchmark mode was not authorized locally")
        path=check_local(self.benchmark)
        st=path.stat()
        signature=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)
        if signature!=self.benchmark_manifest_signature:
            self.benchmark_manifest_cache=query_benchmark_manifest(path)
            self.benchmark_manifest_signature=signature
        return {"status":"ok",**self.benchmark_manifest_cache}

    def benchmark_execute(self,job,staged=False):
        if self.benchmark is None:
            raise BridgeError("Benchmark mode was not authorized locally")
        op=job["op"]
        if op=="benchmark_capabilities":
            result=self.benchmark_capabilities()
            self.box.put("benchmark-capabilities.json",json_bytes({"session":self.session,**result}))
            return result
        config=job.get("config",{})
        if op=="benchmark_close":
            self.close_benchmark_and_restore()
            self.keep_display_until=0.
        elif op in ("benchmark_start","benchmark_restart"):
            validate_benchmark_config(config)
            if op=="benchmark_start" and self.benchmark_running():
                raise BridgeError("Benchmark already running; use benchmark_restart")
            desired=merge_benchmark_config(self.benchmark_config,config)
            argv=benchmark_argv(desired)
            self.keep_display_until=time.monotonic()+120
            if staged:self.benchmark_stop()
            else:self.close_benchmark_and_restore()
            self.benchmark_clear_ipc()
            self.check_stop()
            # No shell, no remote paths, and no mailbox credentials in child env.
            env={k:v for k,v in os.environ.items() if k.upper() not in ("X36_BRIDGE_TOKEN","X36_ACTIONS_TOKEN","GH_TOKEN","GITHUB_TOKEN")}
            exe=check_local(self.benchmark)
            # Capture locally; only filtered and redacted diagnostic records leave the machine.
            launch_log=check_local(self.dir/"benchmark-launch.log")
            self.benchmark_launch_generation+=1
            self.benchmark_capture_root=check_local(self.dir/("benchmark-capture-"+str(self.benchmark_launch_generation)))
            self.benchmark_capture_root.mkdir()
            self.benchmark_capture_seq=0
            env.pop("X36_FW_SETTINGS",None)
            if getattr(self,"warp_flags",None):env["X36_FW_SETTINGS"]=self.warp_flags
            env["X36_BENCH_CAPTURE_DIR"]=str(self.benchmark_capture_root)
            env.pop("X36_BENCH_CAPTURE_REQUEST",None)
            self.benchmark_last_exit=None
            with launch_log.open("wb") as output:
                # A frozen PyInstaller parent changes Windows DLL lookup.
                # Reset it only while spawning the independent benchmark.
                import ctypes
                kernel=ctypes.WinDLL("kernel32",use_last_error=True)
                set_dir=kernel.SetDllDirectoryW
                set_dir.argtypes=[ctypes.c_wchar_p];set_dir.restype=ctypes.c_int
                frozen=getattr(sys,"frozen",False)
                if frozen and not set_dir(None):raise BridgeError("Cannot reset child DLL search path")
                try:
                    self.child=subprocess.Popen([str(exe),*argv],cwd=str(exe.parent),env=env,
                                                stdin=subprocess.DEVNULL,stdout=output,
                                                stderr=subprocess.STDOUT,shell=False,
                                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
                finally:
                    if frozen:set_dir(sys._MEIPASS)
            self.pid=self.child.pid
            self.benchmark_config=desired
            self.lease()
            deadline=time.monotonic()+45
            while time.monotonic()<deadline and self.benchmark_running():
                self.check_stop()
                if (self.dir/"ready.txt").exists():break
                self.stop_event.wait(.25)
            if not self.benchmark_running():
                print("Benchmark launch log:",launch_log,flush=True)
                raise BridgeError("Benchmark exited during launch; inspect the local benchmark-launch.log")
            self.ready=(self.dir/"ready.txt").exists()
            # Fullscreen must be applied at creation, not by resizing an
            # existing swapchain. Require a host which supports --fullscreen.
            if desired.get("fullscreen") is True:
                deadline=time.monotonic()+30
                while time.monotonic()<deadline and self.benchmark_running():
                    self.check_stop()
                    hwnd=benchmark_window(self.child.pid)
                    if hwnd:
                        state=benchmark_read_state(hwnd)
                        if state.get("rendered_frame"):
                            if not state["fullscreen"]:
                                raise BridgeError("Host did not start fullscreen; install the updated benchmark")
                            break
                    self.stop_event.wait(.2)
                else:
                    raise BridgeError("Benchmark did not render in fullscreen; inspect local launch log")
        elif op in ("benchmark_reset","benchmark_set"):
            if not self.benchmark_running():raise BridgeError("Benchmark is not running")
            hwnd=benchmark_window(self.child.pid)
            if not hwnd:raise BridgeError("Benchmark main window not ready")
            state=benchmark_read_state(hwnd)
            if op=="benchmark_reset":
                self.reset_benchmark_scene(hwnd)
            else:
                if state["fixed_scene"]:raise BridgeError("Fixed scene; use benchmark_restart with new config")
                apply_live_transaction(lambda key,value:benchmark_message(hwnd,BENCH_LIVE[key],value),
                    lambda:benchmark_read_state(hwnd),time.sleep,self.check_stop,config)
                # Commit launch preferences only after all runtime values match.
                if "argv" not in self.benchmark_config:
                    for key,value in config.items():
                        if key=="fullscreen":continue
                        if key in BENCH_LIVE_ENUMS:
                            self.benchmark_config[key]=BENCH_LIVE_ENUMS[key][live_value(key,value)]
                        else:self.benchmark_config[key]=bool(value)
        return {"status":"ok","benchmark":self.benchmark_state()}

    def lease(self,cleanup=False):
        if not cleanup and time.monotonic()>=self.end:
            raise BridgeError("Session expired")
        expiry=int(time.time())+30
        if not cleanup and self.expiry is not None:
            expiry=min(self.expiry+30,expiry)
        with self.lease_lock:
            pid=self.pid if self.benchmark is None or self.benchmark_running() else 0
            atomic_write(self.root/"lease.txt",f"{self.session} {pid} {expiry}\n".encode())
    def display_needed(self,now):
        return self.benchmark is not None and (now<self.keep_display_until or self.benchmark_running())

    def heartbeat(self):
        # Bridge restart gaps between automated benchmark runs. A one-shot
        # idle reset never leaves an unlimited session holding a power lease.
        next_display=0.
        while not self.heartbeat_stop.wait(3):
            now=time.monotonic()
            if os.name=="nt" and now>=next_display and self.display_needed(now):
                next_display=now+15
                try:
                    import ctypes
                    self.display_refresh_ok=bool(ctypes.windll.kernel32.SetThreadExecutionState(0x1 | 0x2))  # ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
                except (OSError,AttributeError):
                    self.display_refresh_ok=False
            try:self.lease()
            except Exception:return
    def check_stop(self):
        if self.stop_event.is_set():raise StopRequested()
        if time.monotonic()>=self.end:raise StopRequested()
        if self.job_cancel.is_set():raise JobCancelled()
    def write_journal(self,hashes):
        atomic_write(self.journal,json_bytes({"schema":1,"original_sha256":sha(self.original),
                                              "allowed_current":list(dict.fromkeys(hashes)),
                                              "touched":self.touched}))
    def remove_candidate(self):
        if not self.candidate.exists():
            if self.candidate_journal.exists():
                check_local(self.candidate_journal)
                self.candidate_journal.unlink()
            return
        try:
            journal=json.loads(bounded_read(self.candidate_journal,8192))
            if journal.get("schema")!=1 or journal.get("sha256")!=sha(bounded_read(self.candidate,MAX_SHADER)):
                raise BridgeError("Candidate ownership cannot be verified")
        except (OSError,ValueError,AttributeError,BridgeError):
            raise BridgeError("Reserved candidate file is not a verified bridge file; inspect it locally before removing") from None
        self.candidate.unlink()
        self.candidate_journal.unlink(missing_ok=True)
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
        if self.benchmark:
            guard=check_local(self.benchmark.parent/".x36-deploy"/"pending.json")
            if guard.exists():
                if not self.installer:raise BridgeError("Restart with --deploy to recover interrupted installation")
                recovering=self.installer.history(guard)
                if any(n.lower()==SHADER.lower() for n in recovering):
                    baseline=next(b for n,b in recovering.items() if n.lower()==SHADER.lower())
                    atomic_write(check_local(self.backup),baseline)
                    atomic_write(check_local(self.journal),json_bytes({"schema":1,"original_sha256":sha(baseline),"allowed_current":[sha(baseline)],"touched":True}))
                self.installer.recover()
        if not self.control_only:
            self.remove_candidate()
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
        scope=sha((self.box.repo+"\n"+self.box.branch).encode())
        self.box.outbox=ResultOutbox(self.root/"outbox"/scope)
        self.flush_results()
        # The mailbox is usable even if no effect runtime or compiled shader exists.
        if not self.update_info:self.publish("ready",0,addon_connected=False)
        try:self.box.put("protocol.json",json_bytes(operation_manifest()|{"session":self.session}))
        except (BridgeError,OSError):
            if self.update_info:raise
        if self.benchmark is not None:
            try:
                manifest=self.benchmark_capabilities()
                self.box.put("benchmark-capabilities.json",json_bytes({"session":self.session,**manifest}))
            except (BridgeError,OSError):
                try:self.box.put("benchmark-capabilities.json",json_bytes({"session":self.session,"available":False,"reason":"Benchmark capability query failed"}))
                except BridgeError:pass
        self.diagnostics()
        if self.update_info:
            config=self.update_info.pop("config")
            if config is not None:
                validate_benchmark_config(config)
                self.benchmark_config=config
                self.benchmark_execute({"op":"benchmark_start"},staged=True)
                self.verify_launch()
            self.check_stop()
            if not self.publish("ready",0,addon_connected=self.benchmark_running()):
                raise BridgeError("Cannot confirm bridge online")
            atomic_write(self.update_root/"ready",self.session.encode())
        print("Session:",self.session,flush=True)
        print("Tell ChatGPT the mailbox repository and session ID.",flush=True)
        if self.benchmark is not None:print("Benchmark control enabled; the benchmark may be stopped.",flush=True)
        else:print("Keep the game running.",flush=True)
        print("Press Q or Ctrl+C to stop cleanly (including during a test).",flush=True)
    def diagnostic_sources(self,all_candidates=False):
        if self.log_explicit:
            reshade=[self.log_path] if self.log_path is not None else []
        else:
            reshade=log_candidates(self.log_directories)
            if self.log_path is not None and self.log_path not in reshade and log_cursor(self.log_path) is not None:
                reshade.append(self.log_path)
        sources=[("reshade",path) for path in (reshade if all_candidates else reshade[:1])]
        if self.benchmark is not None:sources.append(("benchmark",self.dir/"benchmark-launch.log"))
        return sources

    def diagnostic_checkpoint(self):
        return {"files":{path:log_cursor(path) for _,path in self.diagnostic_sources(True)},
                "generation":self.benchmark_launch_generation,"time":time.time_ns(),
                "last_exit":self.benchmark_last_exit}

    def diagnostic_snapshot(self,checkpoint=None):
        sources={};payloads={}
        local_paths=[Path.home(),self.dir,*self.log_directories]
        token=getattr(self.box,"token",None)
        for source,path in self.diagnostic_sources():
            try:
                cursor=log_cursor(path)
                if cursor is None:continue
                previous=checkpoint["files"].get(path) if checkpoint else None
                if checkpoint and previous is None and cursor[-1]<checkpoint["time"]:continue
                force_new=bool(checkpoint and source=="benchmark" and checkpoint["generation"]!=self.benchmark_launch_generation)
                data,tail_limited=read_log_slice(path,previous,force_new)
                records=log_records(data,source)
                payload,counts,preview,output_limited=diagnostic_payload(records,local_paths+[path.parent],(token,))
                sources[source]={"available":True,"counts":counts,"preview":preview,
                                 "truncated":tail_limited or output_limited}
                payloads[source]=payload
            except (OSError,BridgeError):
                sources[source]={"available":False,"message":"Diagnostic log could not be read"}
        exit_info=self.benchmark_last_exit
        if self.child is not None and self.child.poll() is not None:
            exit_info={"pid":self.child.pid,"exit_code":self.child.poll(),"exited_before_bridge_close":True,"terminated_by_bridge":False}
        if checkpoint and exit_info==checkpoint["last_exit"]:exit_info=None
        return sources,payloads,exit_info

    def diagnostics(self):
        # Cheap unchanged check for periodic polls; an explicit request also
        # gets the most recent pointer even when no new records were produced.
        signature=(tuple((source,path,log_cursor(path)) for source,path in self.diagnostic_sources()),
                   self.benchmark_launch_generation,self.benchmark_last_exit,
                   self.child.poll() if self.child is not None else None)
        if signature==self.last_log_signature and self.last_log_result is not None:
            return dict(self.last_log_result,last_job_diagnostics=self.last_job_diagnostics)
        sources,payloads,exit_info=self.diagnostic_snapshot()
        result={"log_available":sources.get("reshade",{}).get("available",False),
                "benchmark_log_available":sources.get("benchmark",{}).get("available",False)}
        try:
            digest=sha(json_bytes({"sources":sources,"benchmark_exit":exit_info})+b"".join(payloads.values()))
            if digest!=self.last_diagnostics:
                root="diagnostics/"+self.session+"/"+digest[:16]+"/"
                for source,payload in payloads.items():
                    filename="compiler-errors.txt" if source=="reshade" else "benchmark-diagnostics.txt"
                    sources[source]["files"]=self.box.upload(root+filename,payload)
                self.box.put("diagnostics.json",json_bytes({"session":self.session,
                    "files":sources.get("reshade",{}).get("files",[]),"log_available":result["log_available"],
                    "truncated":any(v.get("truncated",False) for v in sources.values()),"sha256":digest,
                    "sources":sources,"benchmark_exit":exit_info}))
                self.last_diagnostics=digest
            result.update({"diagnostics":"x36-bridge/diagnostics.json","diagnostic_sources":list(sources)})
            self.last_log_signature=signature;self.last_log_result=result
            return dict(result,last_job_diagnostics=self.last_job_diagnostics)
        except (BridgeError,OSError):
            return dict(result,message="Diagnostic upload failed",last_job_diagnostics=self.last_job_diagnostics)

    def job_diagnostics(self,job,checkpoint):
        sources,payloads,exit_info=self.diagnostic_snapshot(checkpoint)
        result={"scope":"new_since_job_start","sources":sources,"benchmark_exit":exit_info}
        root="results/"+self.session+"/"+str(job["id"])+"/"
        # Include the preview in the actual job result even if the optional log
        # upload fails. The entire report is bounded; no arbitrary stdout.
        try:
            for source,payload in payloads.items():
                if payload:sources[source]["files"]=self.box.upload(root+source+"-diagnostics.txt",payload)
            self.box.put(root+"diagnostics.json",json_bytes(result))
            result["summary"]=PREFIX+"/"+root+"diagnostics.json"
            self.last_job_diagnostics=result["summary"]
        except (BridgeError,OSError):
            result["upload_failed"]=True
        return result

    def flush_results(self,limit=32):
        self.outbox_upload_failed=False
        try:return self.box.outbox.flush(self.box.send,limit)
        except (BridgeError,OSError):
            self.outbox_upload_failed=True
            print("Result publication deferred; local outbox retained.",flush=True)
            return len(self.box.outbox.files)

    def set_progress(self,phase,**fields):
        with self.progress_lock:self.progress_info={"phase":phase,**fields}

    def monitor_job(self,box,jid,cancellable):
        last_progress=None
        while not self.job_monitor_stop.is_set() and not self.stop_event.is_set():
            try:
                if cancellable and cancel_matches(box.read_json("cancel.json",1024),self.session,jid) and not self.job_monitor_stop.is_set():
                    self.job_cancel.set()
                with self.progress_lock:progress=dict(self.progress_info)
                if self.job_cancel.is_set():progress["cancel_requested"]=True
                if progress!=last_progress and not self.job_monitor_stop.is_set():
                    box.send(f"progress/{self.session}/{jid}.json",json_bytes({"session":self.session,"id":jid,**progress}))
                    last_progress=progress
            except (BridgeError,OSError,ValueError):pass
            except StopRequested:return
            if self.job_monitor_stop.wait(3):return

    def start_job_monitor(self,job):
        self.job_cancel.clear();self.job_monitor_stop.clear()
        self.set_progress("executing",operation=job["op"])
        self.job_monitor=threading.Thread(target=self.monitor_job,
            args=(self.box,job["id"],self.benchmark is not None and job["op"] in CANCELLABLE_JOBS),daemon=True)
        self.job_monitor.start()

    def stop_job_monitor(self):
        self.job_monitor_stop.set()
        if self.job_monitor is not None:self.job_monitor.join()
        self.job_monitor=None

    def publish(self,state,jid,**extra):
        try:self.box.status({"schema":1,"session":self.session,"state":state,"last_job":jid,
                         "expires_unix":self.expiry,"unlimited_session":self.expiry is None,
                         "benchmark_display_refresh_ok":getattr(self,"display_refresh_ok",None),
                         "bridge_update_enabled":getattr(self,"update_root",None) is not None,
                         "bridge_build":bridge_update.REVISION,"bridge_run":bridge_update.RUN,
                         "bridge_update_result":getattr(self,"update_info",None),
                         "deployment_enabled":bool(getattr(self,"installer",None)),
                         "shader_sha256":self.current_hash,
                         "bridge_protocol":BRIDGE_PROTOCOL,"protocol_manifest":PREFIX+"/protocol.json","queued_jobs":True,"remote_benchmark_cancellation":True,"durable_result_outbox":True,"gpu_telemetry_optional":self.benchmark is not None,"test_plan_supported":self.benchmark is not None,"compile_preset_controls":True,"generic_profile":True,"uniform_metadata":True,"frame_capture":self.benchmark is not None,"capture_provider":"benchmark_addon_v1","transactional_test_settings":True,"benchmark_capability_query":self.benchmark is not None,"log_diagnostics_v2":True,"test_matrix_supported":self.benchmark is not None,"comparison_mode":"precompiled_pair_v1",
                         "universal_controls":True,"effects_control":True,"fps_profiling":True,
                         "flexible_benchmark_config":True,"control_only":self.control_only,
                          "colourspace_measurement":self.colourspace is not None,
                          "colourspace_limits":self.colourspace,
                          "colourspace_restart_enabled":bool(self.colourspace and self.colourspace.get("auto_restart")),
                          "colourspace_connected":bool(self.colourspace_client and self.colourspace_client.sock is not None),
                         "benchmark_control":self.benchmark is not None,
                         "benchmark_capabilities_path":PREFIX+"/benchmark-capabilities.json" if self.benchmark is not None else None,
                         "benchmark_phase_sync":False,
                         "benchmark_scene_reset":self.benchmark is not None,
                         "benchmark_auto_close":False,
                         "benchmark_close_after":self.benchmark is not None,
                         "benchmark_persistent":self.benchmark is not None,
                         "benchmark_running":self.benchmark_running(),
                         "benchmark_pid":self.child.pid if self.benchmark_running() else None,
                         "benchmark_candidate_prelaunch":self.benchmark is not None,**extra})
        except (BridgeError,OSError):
            print("Mailbox status publication deferred.",flush=True)
            return False
        return True
    # Only known, static profiler reasons may leave the machine; never
    # forward arbitrary response text, paths or environment data.
    LOCAL_ERRORS = ("Clear temporary preprocessor definitions before configuration changes","Matching runtime compile/preset ABI required","Restore temporary ReShade overrides before compile or preset operations","Invalid compile/preset request","Invalid compile/preset response","Current preset unavailable","Compile/preset catalog too large","Clear temporary preprocessor definitions before preset changes","Clear temporary preprocessor definitions before comparison","Compilation failed; previous saved state restored","Compilation failed; restoration not verified","Saved definitions restored but compilation failed","Compile/preset reload or restoration timed out","Profile state snapshot unavailable","Invalid generic profile request","Requested technique must be loaded and enabled","Profile target changed during capture","Capture timed out or overlay opened","Runtime capture could not be armed","Runtime frame capture failed or unsupported format","Runtime frame capture write failed","Runtime frame capture unavailable","Job scope changed unexpectedly","Cannot begin job scope","Job scope restoration not verified","Cancelled by scope cleanup","Matching generic runtime configuration ABI required","Configuration outside authorized runtime scope","Matching runtime cache cleanup ABI required","Matching runtime configuration ABI required","Restore temporary ReShade overrides before configuration changes","ReShade runtime is busy","Save or discard unsaved preset changes first","Unsupported ReShade configuration setting or value","ReShade config saved but effect compilation failed","ReShade config saved but reload timed out","ReShade control unavailable during comparison or measurement","Invalid ReShade control request","ReShade technique not found","ReShade uniform not found or not editable","ReShade uniform type or shape mismatch","ReShade control readback mismatch","ReShade catalog response too large","Local lease ended","Cancelled by local shutdown","Pair restoration not confirmed; restart game or reload ReShade","Some original settings could not be restored","Cancelled by pair cleanup","Baseline restoration not verified","Pair preparation/switch timed out; inspect diagnostics and effect loading settings","Pair requires matching scalar uniform schemas, synchronized settings and only X36 enabled","Baseline reactivation failed","Pair verification failed","Pair changed or reloaded unexpectedly","Original file restored; reload/render or settings could not be verified","Shutdown reload timed out","Local operation timed out","Reload finished but target missing or disabled; inspect compiler diagnostics","Target effect not ready","Comparison invalidated by reload or settings change","Profiler did not save valid logs","Profiler is busy","Disable Performance Mode and SkipLoadingDisabledEffects, enable only X36 and use equal effective preprocessor definitions","Pair invalid or technique switch failed","Pair invalidated","Original settings not fully restored","Job settings not fully restored","Job settings already active","Missing numeric value","Setting not allowed","Setting missing","No settings","Setting readback mismatch","Invalid capture duration or warmup","Enable X36 effect first; comparison must remain valid","Unknown operation")
    RELOAD_FAILURES=("Reload compilation failed","Reload technique missing","Reload technique disabled",
                     "Reload render unconfirmed","Reload completion timeout")
    PAIR_ERRORS = ("Pair compiled definitions unavailable","Reload global effects disabled","Benchmark reload requires an active unmodified baseline","Could not acknowledge pair window","Pair scene reset acknowledgement timed out","Pair scene reset acknowledgement invalid","Invalid pair window or technique switch failed","Install matching ReShade DLL with candidate timestamp support","Pair requires SkipLoadingDisabledEffects disabled","Pair requires Performance Mode disabled","Pair requires only baseline X36 enabled","Pair compile definitions differ before reload","Pair compile definitions differ after reload","Pair baseline schema unavailable","Pair candidate schema unavailable","Preloaded candidate not found; inspect compiler diagnostics","Pair baseline readback unavailable","Pair candidate readback unavailable","Pair candidate activation failed","Pair exclusive activation failed")
    PAIR_UNIFORMS = frozenset(["EnableEOTFBoost","APLInputMode","APLReferenceWhiteNits","CompensationFreezeAPLPercent","MaxAPLBoostStrength","EnablePerAPLBoostStrength","APLBoostStrength03","APLBoostStrength05","APLBoostStrength07","APLBoostStrength10","APLBoostStrength14","APLBoostStrength18","APLBoostStrength22","APLBoostStrength25","APLBoostStrength35","APLBoostStrength50","BoostRollOff","BoostRollOffShape","EnableHighlightDetailRecovery","APLMeasurementRate","TransitionSpeed","TransitionFallScale","EnableNeuralSharpen","NeuralSharpenIntensity","NeuralSharpenMotionBoost","EnableColorPreservingBoostMode","HDRSaturationPercent","SIGNAL_REFERENCE_NITS","EnablePQHDRLUT","PQHDRLUTInputColorSpace","ShowOSD","OSDBrightness","ShowAPLGraph","GraphShowBT2390Reference","GraphUseFullFieldWindowProjection","GraphProjectionWindowSize","GraphAPLIndex","GraphInputSignalLimitNits","GraphAxisMaxNits","GraphOpacity","GraphUsePQSpace"])
    @classmethod
    def safe_local_reason(cls,raw):
        if raw in cls.RELOAD_FAILURES:return raw
        if re.fullmatch(r"Pair definition mismatch:[A-Za-z_][A-Za-z0-9_]{0,127}",raw):return raw
        if raw in cls.LOCAL_ERRORS or raw in cls.PAIR_ERRORS or raw in ("Measurement idle requires all techniques disabled and overlay closed","Measurement requires verified raw idle or freshly rendered X36","Measurement restoration failed","Measurement state changed","Measurement requires only X36 active, overlay closed and a rendered baseline","Measurement settings snapshot unavailable","Finish measurement before another operation"):return raw
        m=re.fullmatch(r"(Pair (?:baseline|candidate) (?:schema|readback)) (missing|extra|type|value):([A-Za-z_]\w*)",raw)
        if m:
            # Unknown identifiers are not sent to the mailbox, only the
            # stage and mismatch category. Known X36 controls are allowed.
            return m[1]+" "+m[2]+":"+ (m[3] if m[3] in cls.PAIR_UNIFORMS else "(unrecognized uniform)")
        return "Game add-on rejected or failed operation"

    def local(self,command,timeout=65,cleanup=False,on_armed=None):
        if not cleanup:self.check_stop()
        self.lease(cleanup)
        if self.benchmark is not None and not self.benchmark_running():
            raise BridgeError("Benchmark is not running")
        if not (self.dir/"ready.txt").exists():
            raise BridgeError("Game add-on not connected; compiler diagnostics remain available")
        self.ready=True
        self.seq+=1
        atomic_write(self.dir/"command.txt",f"{self.seq} {command}\n".encode("ascii"))
        result=self.dir/(str(self.seq)+".result")
        armed=self.dir/(str(self.seq)+".armed")
        reset=self.dir/(str(self.seq)+".reset")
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
                    reason=self.safe_local_reason(raw[1] if len(raw)>1 else "")
                    raise BridgeError(command.split()[0]+": "+reason)
                return raw[1]
            if on_armed is not None and armed.exists():
                if bounded_read(armed,64)!=b"armed\n":raise BridgeError("Invalid pair window acknowledgement")
                on_armed()
                atomic_write(reset,b"reset\n")
                on_armed=None
            if cleanup:time.sleep(.05)
            else:self.stop_event.wait(.05)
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
            if self.control_only and (self.dir/"ready.txt").exists():self.local("restore",timeout=10,cleanup=cleanup)
            return
        if self.current_hash!=sha(self.original):
            self.replace(self.original)
            if self.ready:self.local("measurement_reload_idle" if self.colourspace is not None else "reload",cleanup=cleanup)
        if self.ready:self.local("restore",timeout=10,cleanup=cleanup)
    def wait_baseline_ready(self):
        # The lease ready marker confirms IPC, not compilation or rendering.
        # Wait until X36 has actually rendered on the updated profiler.
        deadline=time.monotonic()+45
        while time.monotonic()<deadline:
            self.check_stop()
            if not self.benchmark_running():raise BridgeError("Benchmark exited before X36 was ready")
            status=self.local("status",timeout=10).split()
            if {"technique_found","effects_enabled","technique_enabled"}<=set(status):
                if "pair_diagnostics_v2" not in status or "baseline_rendered" in status:return
            self.stop_event.wait(.25)
        raise BridgeError("X36 technique did not become active and render; inspect preset and compiler diagnostics")

    def close_benchmark_and_restore(self):
        # Explicit close/restart, final measurement, or failed measurement.
        # Restore canonical bytes after exit.
        if self.benchmark is None:return
        try:
            self.benchmark_stop(cleanup=self.stop_event.is_set() or getattr(self,"job_cancel",threading.Event()).is_set() or time.monotonic()>=self.end)
        finally:
            if not self.benchmark_running():
                self.restore(cleanup=True)
                self.remove_candidate()
                self.standalone_base=None

    def benchmark_measurement_end(self,job,reused):
        # Record the measured PID before closing, not the subsequent idle PID.
        result={"benchmark_pid":self.child.pid,"benchmark_reused":reused,
                "benchmark_closed":False,"close_after":job.get("close_after",False)}
        if job.get("close_after",False):
            self.close_benchmark_and_restore()
            if self.benchmark_running():
                raise BridgeError("Benchmark closure not confirmed")
            if self.original is None or sha(bounded_read(self.shader,MAX_SHADER))!=sha(self.original):
                raise BridgeError("Original shader restoration not confirmed")
            result.update({"benchmark_closed":True,"restored_original":True})
        return result

    def reload_benchmark(self):
        # Only the owned host may be restarted. Keep staged bytes and the
        # exact launch arguments, and never retry cancellation or scope errors.
        has_v2="benchmark_reload_v2" in self.local("status",timeout=10).split()
        try:
            return self.local("reload_benchmark" if has_v2 else "reload",timeout=70)
        except BridgeError as exc:
            allowed=({"reload_benchmark: "+r for r in self.RELOAD_FAILURES} if has_v2
                     else {"reload: Reload finished but target missing or disabled; inspect compiler diagnostics",
                           "reload: Local operation timed out"})
            if str(exc) not in allowed:raise
            reason=str(exc)
        self.check_stop()
        if sha(bounded_read(self.shader,MAX_SHADER))!=self.current_hash:raise BridgeError("Shader changed outside bridge")
        state=self.benchmark_execute({"op":"benchmark_start" if not self.benchmark_running() else "benchmark_restart"},staged=True)
        if not state["benchmark"]["addon_connected"]:raise BridgeError(reason+"; restart failed to connect")
        try:self.wait_baseline_ready()
        except BridgeError as exc:raise BridgeError(reason+"; restart failed: "+str(exc)) from exc
        return reason+"; recovered by benchmark restart"

    def prepare_standalone(self,job,running):
        commit=job.get("shader_commit")
        if not commit:return False
        data=fetch_shader(commit)
        self.check_stop()
        current=bounded_read(self.shader,MAX_SHADER)
        if sha(current)!=self.current_hash:raise BridgeError("Shader changed outside bridge")
        if data==current:return False
        if self.standalone_base is None:self.standalone_base=current
        self.replace(data)
        if running:self.reload_result=self.reload_benchmark()
        return running

    def restore_comparison_base(self,running):
        if self.standalone_base is None:return
        if self.current_hash!=sha(self.standalone_base):
            self.replace(self.standalone_base)
            if running:self.reload_result=self.reload_benchmark()
        self.standalone_base=None

    def stage_pair(self,job):
        self.remove_candidate()
        original=bounded_read(self.shader,MAX_SHADER)
        if sha(original)!=self.current_hash:raise BridgeError("Baseline shader changed outside bridge")
        candidate=fetch_shader(job["shader_commit"])
        if candidate==original:raise BridgeError("Candidate and baseline are identical; use distinct revisions")
        isolated,resources=candidate_source(candidate)
        self.check_stop()
        check_local(self.candidate)
        # Journal ownership before publishing the temporary effect.
        atomic_write(self.candidate_journal,json_bytes({"schema":1,"sha256":sha(isolated)}))
        atomic_write(self.candidate,isolated)
        return original,candidate,isolated,resources

    def profile_local(self,command,seconds,warm,enabled,timeout,on_armed=None):
        if not enabled:
            return Path(self.local(command,timeout=timeout,on_armed=on_armed)),{"requested":False}
        sampler=TelemetryWindow(True,warm,duration=seconds)
        def armed():
            on_armed()
            sampler.start()
        if on_armed is None:sampler.start()
        try:
            folder=Path(self.local(command,timeout=timeout,on_armed=armed if on_armed is not None else None))
        finally:
            telemetry=sampler.finish()
        return folder,telemetry

    def compare(self,job,prepared=None,matrix=None):
        # The canonical shader stays untouched throughout the pair.
        self.check_stop()
        capabilities=self.local("status",timeout=10).split()
        if "precompiled_pair_v1" not in capabilities:
            raise BridgeError("Install the updated comparison-aware profiler add-on")
        combined_window="pair_window_v1" in capabilities
        if matrix is not None and "pair_matrix_v1" not in capabilities:
            raise BridgeError("Install matching profiler add-on for precompiled test matrices")
        if self.benchmark is not None and "job_settings_v1" not in capabilities:
            raise BridgeError("Install matching persistent bridge profiler add-on")
        scene_hwnd=None
        scene_workload=None
        if self.benchmark is not None:
            if not self.benchmark_running():
                raise BridgeError("Benchmark is not running")
            scene_hwnd=benchmark_window(self.child.pid)
            if not scene_hwnd:
                raise BridgeError("Benchmark main window not ready")
            def workload():
                current=benchmark_read_state(scene_hwnd)
                verify_workload(job,current)
                if current.get("reset_pending") or not current.get("rendered_frame",True):
                    raise BridgeError("Benchmark scene not ready")
                if any(current.get(k) for k in ("hdr_stats","gpu_profile","inspection_zoom")):
                    raise BridgeError("Disable H/G diagnostics and reset zoom before comparisons")
                return {k:v for k,v in current.items() if k not in
                        ("reset_pending","rendered_frame")}
            scene_workload=workload()
        staged_before_launch=prepared is not None
        original,candidate,isolated,resources=prepared if staged_before_launch else self.stage_pair(job)
        if sha(bounded_read(self.shader,MAX_SHADER))!=sha(original) or sha(bounded_read(self.candidate,MAX_SHADER))!=sha(isolated):
            raise BridgeError("Shader source changed during comparison preparation")
        preloaded=staged_before_launch and "pair_preloaded_v1" in capabilities
        settings=job.get("settings",{})
        def capture_case(case_job):
            windows=[];pending=[]
            seconds=case_job.get("seconds",5);warm=case_job.get("warmup_ms",2000)
            rounds=case_job.get("rounds",5)
            for i in range(rounds):
                self.check_stop()
                label="A" if i%2==0 else "B"
                if hasattr(self,"progress_lock"):self.set_progress("comparison_window",window=i+1,total=rounds,variant=label)
                print(f"Compare {i+1}/{rounds}: {label}",flush=True)
                if scene_hwnd and workload()!=scene_workload:
                    raise BridgeError("Benchmark workload changed between comparison windows")
                setup_start=time.monotonic()
                setup_ms=None
                def reset_window():
                    nonlocal setup_ms
                    if workload()!=scene_workload:
                        raise BridgeError("Benchmark workload changed before scene reset")
                    self.reset_benchmark_scene(scene_hwnd)
                    setup_ms=(time.monotonic()-setup_start)*1000
                    print(f"Scene reset confirmed: {label}; warmup {warm} ms; setup {setup_ms:.1f} ms",flush=True)
                if combined_window:
                    folder,telemetry=self.profile_local(f"pair_window {label} {seconds} {warm} {int(bool(scene_hwnd))}",seconds,warm,case_job.get("telemetry",False),
                                           timeout=seconds+45,on_armed=reset_window if scene_hwnd else None)
                else:
                    self.local("pair_select "+label,timeout=15)
                    if scene_hwnd:reset_window()
                    folder,telemetry=self.profile_local(f"profile {seconds} {warm}",seconds,warm,case_job.get("telemetry",False),timeout=seconds+35)
                report,compact,raw=profile_report(folder,Path(os.environ["LOCALAPPDATA"])/"X36Profiler")
                if scene_hwnd:
                    if workload()!=scene_workload:
                        raise BridgeError("Benchmark workload changed during comparison")
                    report["scene_reset"]=True
                    report["switch_to_reset_ms"]=setup_ms
                report["combined_window"]=combined_window
                report["gpu_telemetry"]=telemetry
                # ReShade's raw metadata identifies the actual captured effect.
                meta=raw["session.txt"].decode("utf-8-sig")
                expected=SHADER if label=="A" else CANDIDATE
                if ("Effect: "+expected) not in meta.splitlines():
                    raise BridgeError("Captured the wrong effect")
                require_valid_profile_samples(report,"Comparison window")
                validate_capture_quality(report,seconds,scene_workload)
                if windows and report["first_settings"]!=windows[0]["first_settings"]:
                    raise BridgeError("Comparison windows have different recorded settings")
                report.update({"variant":label,"window":i+1,"shader_sha256":sha(original if label=="A" else candidate),
                               "loaded_sha256":sha(original if label=="A" else isolated)})
                windows.append(report);pending.append((compact,raw if case_job.get("raw",False) else {}))
            self.local("pair_verify",timeout=10)
            if sha(bounded_read(self.shader,MAX_SHADER))!=sha(original) or sha(bounded_read(self.candidate,MAX_SHADER))!=sha(isolated):
                raise BridgeError("Shader source changed during comparison")
            return windows,pending

        cases=[]
        try:
            if matrix is None and settings:
                command="set_job"
                self.local(command+" "+" ".join(f"{n} {float(v):.17g}" for n,v in settings.items()),timeout=10)
            self.local("pair_load_preloaded" if preloaded else "pair_load",timeout=125)
            if matrix is None:
                windows,pending=capture_case(job)
            else:
                pending_bytes=0
                for name,case_job in matrix:
                    self.check_stop()
                    command="pair_case"+"".join(f" {n} {float(v):.17g}" for n,v in case_job.get("settings",{}).items())
                    self.local(command,timeout=10)
                    windows,pending=capture_case(case_job)
                    pending_bytes+=sum(len(compact)+sum(len(v) for v in raw.values()) for compact,raw in pending)
                    if pending_bytes>128*1024*1024:
                        raise BridgeError("Test matrix capture payload too large; split the matrix")
                    cases.append((name,case_job,windows,pending))
        finally:
            self.local("pair_end",timeout=15,cleanup=True)
            if matrix is None and settings:self.local("restore_job",timeout=10,cleanup=True)
            self.remove_candidate()
        # Restore A first, then optionally release GPU/display before any
        # timing uploads. Keep the process alive by default.
        benchmark_result=self.benchmark_measurement_end(job,not staged_before_launch) if scene_hwnd else {}
        # Upload only after all windows: no GitHub round trips between A/B captures.
        base=Session.result_root(self,job)
        if matrix is not None:
            results=[]
            for i,(name,case_job,windows,pending) in enumerate(cases,1):
                path=base+f"cases/{i}/"
                for n,(window,(compact,raw)) in enumerate(zip(windows,pending),1):
                    dest=path+f"windows/{n}/"
                    window["timing_files"]=self.box.upload(dest+"timings.csv",compact)
                    if raw:window["raw_files"]={k:self.box.upload(dest+k,data) for k,data in raw.items()}
                    self.box.put(dest+"summary.json",json_bytes(window))
                case={"status":"ok","name":name,"index":i,"requested_settings":case_job.get("settings",{}),
                      "seconds":case_job.get("seconds",5),"warmup_ms":case_job.get("warmup_ms",2000),
                      "rounds":len(windows),"windows":windows,"comparison":comparison_report(windows)}
                self.box.put(path+"summary.json",json_bytes(case))
                results.append({"name":name,"index":i,"summary":path+"summary.json","comparison":case["comparison"]["aggregate"]})
            report={"status":"ok","mode":"compare","cases":results,"pair_reused":True,"baseline_sha256":sha(original),
                    "candidate_commit":job["shader_commit"],"candidate_sha256":sha(candidate),
                    "candidate_staged_before_launch":staged_before_launch,"pair_reload_skipped":preloaded,
                    "scene_reset_per_window":True,"scene_workload":scene_workload,"restored_baseline":True,**benchmark_result}
            self.box.put(base+"summary.json",json_bytes(report))
            return report
        seconds=job.get("seconds",5);warm=job.get("warmup_ms",2000);rounds=job.get("rounds",5)
        for i,(report,(compact,raw)) in enumerate(zip(windows,pending),1):
            path=base+"windows/"+str(i)+"/"
            report["timing_files"]=self.box.upload(path+"timings.csv",compact)
            if job.get("raw",False):
                report["raw_files"]={n:self.box.upload(path+n,data) for n,data in raw.items()}
            self.box.put(path+"summary.json",json_bytes(report))
        report={"status":"ok","comparison_mode":"precompiled_pair_v1","baseline_sha256":sha(original),
                "candidate_commit":job["shader_commit"],"candidate_sha256":sha(candidate),
                "candidate_loaded_sha256":sha(isolated),"isolated_textures":resources,
                "seconds":seconds,"warmup_ms":warm,"rounds":rounds,"requested_settings":settings,
                "windows":windows,"comparison":comparison_report(windows),"restored_baseline":True,
                "phase_synchronized":False,"scene_reset_per_window":bool(scene_hwnd),
                "measurement_clock":"wall_time","combined_window":combined_window,
                "candidate_staged_before_launch":staged_before_launch,"pair_reload_skipped":preloaded}
        if scene_hwnd:
            report["scene_workload"]=scene_workload
            report.update(benchmark_result)
        self.box.put(base+"summary.json",json_bytes(report))
        return report
    def restart_colourspace(self):
        # Restart only the locally authorized localhost Servant connection.
        # Never launch/kill applications, reset a profile, or change generator settings.
        if not self.colourspace or not self.colourspace.get("auto_restart") or not self.colourspace.get("connect_first"):
            raise BridgeError("ColourSpace restart requires local --colourspace-auto-restart authorization")
        self.check_stop()
        client=None
        scoped=False
        result={"status":"error","black_cleanup":{"status":"not_attempted"}}
        try:
            self.local("measurement_idle",timeout=10)
            self.restore()
            if self.original is None or sha(bounded_read(self.shader,MAX_SHADER))!=sha(self.original):
                raise BridgeError("Original shader source not verified for ColourSpace restart")
            # Verify raw idle across the black measurement, exactly as for profiling.
            scoped=True
            if self.local("measurement_begin raw",timeout=10).split()!=["verified"]:
                raise BridgeError("Raw restart snapshot not verified")
            self.local("measurement_verify",timeout=5)
            if self.colourspace_client is not None:self.colourspace_client.close()
            self.colourspace_client=None
            self.check_stop()
            client=colourspace_measure.Servant(self.colourspace["port"],
                min(self.end,time.monotonic()+30),self.check_stop,self.colourspace["quoted_xml"])
            client.connect()
            self.check_stop()
            result["black_cleanup"]=client.blank()
            if result["black_cleanup"]["status"]!="acknowledged":
                raise BridgeError("Restart black cleanup not confirmed; inspect DogeGen locally")
            self.check_stop()
            self.local("measurement_verify",timeout=5)
            result["status"]="ok"
        except StopRequested:
            raise
        except (BridgeError,colourspace_measure.ServantError,OSError,ValueError) as e:
            result["message"]=str(e) if isinstance(e,(BridgeError,colourspace_measure.ServantError)) else type(e).__name__
        finally:
            # Do not keep a connection if restoration or any verification failed.
            restored=True
            if scoped:
                try:self.local("measurement_end",timeout=10,cleanup=True)
                except Exception:restored=False
            try:self.restore(cleanup=True)
            except Exception:restored=False
            result["restored_baseline"]=restored
            if not restored:
                result["status"]="error"
                result["message"]="Restart baseline restoration failed"
            if not restored or result["black_cleanup"]["status"]=="unconfirmed":
                result["requires_local_inspection"]=True
            if client is not None:
                if result["status"]=="ok" and not self.stop_event.is_set():
                    self.colourspace_client=client
                else:client.close()
        result["connected"]=bool(self.colourspace_client and self.colourspace_client.sock is not None)
        return result

    def execute_measurement(self,job):
        if self.colourspace is None or self.benchmark is not None:
            raise BridgeError("Measurement requires locally authorized ColourSpace mode")
        colourspace_measure.validate(job,self.colourspace)
        if self.colourspace.get("auto_restart") and not (self.colourspace_client and self.colourspace_client.sock is not None):
            raise BridgeError("ColourSpace disconnected; send colourspace_restart before measuring")
        caps=self.local("status",timeout=10).split()
        if "colourspace_idle_v2" not in caps:
            raise BridgeError("Install the updated ColourSpace idle-mode X36 add-on")
        self.local("measurement_idle",timeout=10)
        self.restore()
        commit=job.get("shader_commit")
        settings=dict(job.get("settings",{}))
        attempted=False
        scoped=False
        candidate_hash=None
        self.colourspace_blank_result={"status":"not_attempted"}
        output={"status":"ok","variant":job["variant"],"shader_commit":commit,
                "requested_settings":settings,"bits":10,"range":"FULL","transfer":"ST2084",
                "primaries":"BT2020","rows":[]}
        def verify():
            if sha(bounded_read(self.shader,MAX_SHADER))!=candidate_hash:
                raise BridgeError("Shader file changed during measurement")
            self.local("measurement_verify",timeout=5)
        def save(data,state):
            output["rows"]=list(data)
            output["measurement_state"]=state
            output["completed_count"]=len(data)
            atomic_write(self.dir/("colourspace-"+str(job["id"])+".json"),json_bytes(output))
        try:
            # Reload candidates while all techniques remain disabled. A normal
            # ReShade reload may reset the enable state from the active preset.
            # Activate only after the new revision is compiled in idle mode.
            if commit:
                data=fetch_shader(commit)
                self.check_stop()
                if sha(data)!=self.current_hash:
                    self.replace(data)
                    self.local("measurement_reload_idle")
            if job["variant"]=="shader":
                attempted=True
                self.local("measurement_prepare",timeout=10)
                deadline=time.monotonic()+45
                while time.monotonic()<deadline:
                    self.check_stop()
                    active=self.local("status",timeout=5).split()
                    if {"technique_found","effects_enabled","technique_enabled","baseline_rendered"}<=set(active):
                        break
                    self.stop_event.wait(.2)
                else:
                    raise BridgeError("X36 did not render after temporary activation")
            if job["variant"]=="shader":
                if "colourspace_uniforms_v1" not in caps:
                    raise BridgeError("Install the updated ColourSpace uniform-discovery add-on")
                schema=self.local("measurement_uniforms",timeout=10).split()
                if not schema or schema[0]!="available":raise BridgeError("Measurement uniform schema unavailable")
                available=set(schema[1:])
                output["available_settings"]=sorted(available)
                # Explicit requested settings must exist; only automatically
                # suppressed overlays may be absent from compiled shaders.
                missing=sorted(set(settings)-available)
                if missing:raise BridgeError("Requested measurement setting missing: "+", ".join(missing))
                for name in ("ShowOSD","ShowAPLGraph"):
                    if name in available:settings[name]=False
                output["requested_settings"]=settings
                output["absent_overlay_uniforms"]=sorted({"ShowOSD","ShowAPLGraph"}-available)
                if settings:
                    scoped=True
                    self.local("set_job "+" ".join(f"{n} {float(v):.17g}" for n,v in settings.items()),timeout=10)
            candidate_hash=self.current_hash
            output["shader_sha256"]=candidate_hash
            attempted=True
            snapshot=self.local("measurement_begin "+job["variant"],timeout=10).split()
            if not snapshot or snapshot[0]!="verified":
                raise BridgeError("Measurement snapshot unavailable")
            actual={}
            for item in snapshot[1:]:
                key,value=item.split("=",1)
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",key):
                    raise BridgeError("Invalid measurement snapshot")
                value=float(value)
                if not math.isfinite(value):
                    raise BridgeError("Invalid measurement snapshot value")
                actual[key]=value
            if job["variant"]=="shader":
                if any(k not in actual or abs(actual[k]-float(v))>1e-5 for k,v in settings.items()):
                    raise BridgeError("Measurement setting snapshot mismatch")
                if any(actual.get(k,0)!=0 for k in ("ShowOSD","ShowAPLGraph")):
                    raise BridgeError("Measurement overlays not disabled")
            output["actual_settings"]=actual
            self.stop_event.wait(job.get("warmup_ms",2000)/1000)
            self.check_stop()
            verify()
            colourspace_measure.acquire(self,job,self.colourspace,verify,save,self.colourspace["quoted_xml"])
        except StopRequested:
            output["status"]="cancelled"
            save(output["rows"],"cancelled")
            raise
        except Exception as e:
            output["status"]="error"
            output["message"]=str(e) if isinstance(e,(BridgeError,colourspace_measure.ServantError)) else type(e).__name__
            save(output["rows"],"failed")
        finally:
            restored=True
            if attempted:
                try:self.local("measurement_end",timeout=10,cleanup=True)
                except Exception:restored=False
            # measurement_end restores scoped settings before disabling X36.
            try:self.restore(cleanup=True)
            except Exception:restored=False
            output["restored_baseline"]=restored
            output["black_cleanup"]=self.colourspace_blank_result
            if self.colourspace_blank_result["status"]=="unconfirmed":
                output["requires_local_inspection"]=True
                output["status"]="error" if output["status"]=="ok" else output["status"]
            if not restored:
                output["status"]="error"
                output["message"]="Measurement rollback could not be verified; inspect local ReShade state."
                output["requires_local_inspection"]=True
            save(output["rows"],output.get("measurement_state","failed"))
        # A failed acquisition closes the persistent socket. Recover once, only
        # after confirmed black and verified restoration, preserving partial rows.
        # Never replay a batch or recover after local cancellation.
        if (self.colourspace.get("auto_restart") and output["status"]=="error"
                and output["restored_baseline"] and output["black_cleanup"]["status"]=="acknowledged"
                and not output.get("requires_local_inspection")
                and not (self.colourspace_client and self.colourspace_client.sock is not None)):
            self.check_stop()
            output["automatic_restart"]=self.restart_colourspace()
            if output["automatic_restart"].get("requires_local_inspection"):
                output["requires_local_inspection"]=True
            save(output["rows"],output.get("measurement_state","failed"))
        return output

    def wait_addon_ready(self):
        deadline=time.monotonic()+45
        while time.monotonic()<deadline:
            self.check_stop()
            if not self.benchmark_running():raise BridgeError("Benchmark exited before add-on was ready")
            try:
                self.local("status",timeout=10)
            except BridgeError:
                self.stop_event.wait(.25)
                continue
            hwnd=benchmark_window(self.child.pid)
            if hwnd:
                try:
                    if benchmark_read_state(hwnd).get("rendered_frame",True):return
                except BridgeError:
                    return
            else:
                return
            self.stop_event.wait(.2)
        raise BridgeError("Benchmark add-on did not become ready")

    def apply_inline_controls(self,job):
        has_effects="effects_enabled" in job
        techs=job.get("techniques") or []
        unifs=job.get("uniforms") or []
        if not has_effects and not techs and not unifs:
            return False
        caps=self.local("status",timeout=10).split()
        if "universal_controls_v1" not in caps:
            raise BridgeError("Install matching universal ReShade profiler add-on")
        if has_effects and "effects_set_v1" not in caps:
            raise BridgeError("Install matching ReShade profiler add-on with effects_set support")
        for item in techs:
            parse_control_result("technique_set",self.local(control_command({"op":"technique_set",**item}),timeout=10))
        for item in unifs:
            parse_control_result("uniform_set",self.local(control_command({"op":"uniform_set",**item}),timeout=10))
        if has_effects:
            parse_control_result("effects_set",self.local(control_command({"op":"effects_set","enabled":job["effects_enabled"]}),timeout=10))
        return True

    def result_root(self,job):
        return getattr(self,"plan_step_root",None) or ("results/"+self.session+"/"+str(job["id"])+"/")

    def install_build(self,job):
        if self.benchmark is None or not getattr(self,'installer',None):
            raise BridgeError("Deployment needs local benchmark mode with --deploy")
        d=self.installer
        try:
            deploy.validate(job)
            rollback=job['op']=='deploy_rollback'
            changes=None if rollback else deploy.download(job,self.actions_token,self.check_stop)
        except (ValueError,KeyError,TypeError,RuntimeError,zipfile.BadZipFile,EOFError,zlib.error) as e:
            raise BridgeError(str(e) if type(e)==ValueError and str(e).isascii() and len(str(e))<110 else 'Bad deployment metadata or archive') from None
        self.check_stop()
        running=self.benchmark_running()
        self.close_benchmark_and_restore()
        self.benchmark_manifest_cache=self.benchmark_manifest_signature=None
        if d.pending.exists():raise RestorationError("Previous deployment incomplete. Restart in deployment mode")
        before=self.original
        try:
            if rollback:
                if not d.last.is_file():raise BridgeError("No previous installation to roll back")
                changes=d.history(d.last)
            if bounded_read(self.shader,MAX_SHADER)!=before:raise BridgeError("Shader changed outside bridge")
            files=d.begin(changes)
            self.original=bounded_read(self.shader,MAX_SHADER)
            self.current_hash=sha(self.original)
            self.check_stop()
            # Verify a rendered frame and profiler handshake before committing.
            if not rollback:
                self.benchmark_execute({'op':'benchmark_start'},staged=True)
                self.verify_launch()
                if not running:self.benchmark_stop()
            self.check_stop()
            atomic_write(self.backup,self.original)
            self.write_journal([self.current_hash])
            d.commit()
        except BaseException as ex:
            try:
                self.benchmark_stop(cleanup=True)
                d.recover()
                self.original=before
                self.current_hash=sha(before)
                atomic_write(self.backup,before)
                self.write_journal([self.current_hash])
            except Exception:
                raise RestorationError("Recovery incomplete. Inspect .x36-deploy before continuing") from None
            if isinstance(ex,(JobCancelled,StopRequested,KeyboardInterrupt)):raise
            raise BridgeError("Installation aborted. Original files retained. "+(str(ex) if isinstance(ex,(BridgeError,ValueError)) else type(ex).__name__)) from None
        if rollback and running:
            self.benchmark_execute({'op':'benchmark_start'},staged=True)
        return {'status':'ok','files_sha256':files,'rollback':rollback,'running':self.benchmark_running(),
                'commit':job.get('commit'),'artifact':job.get('artifact')}

    def verify_launch(self):
        deadline=time.monotonic()+15
        while self.benchmark_running() and time.monotonic()<deadline:
            self.check_stop()
            state=self.benchmark_state()
            if state['addon_connected'] and state.get('runtime',{}).get('rendered_frame'):
                return state['runtime']
            self.stop_event.wait(.2)
        raise BridgeError("Host render or profiler handshake failed")

    def framewarp(self,job):
        if self.benchmark is None or self.benchmark.name.lower()!='benchmarkhost12.exe':
            raise BridgeError("Frame Warp requires the D3D12 benchmark")
        previous=self.benchmark_config.copy()
        config=BENCH_DEFAULTS|{'dlss':'quality','fps':60}|job.get('config',{})
        quality=job['op']=='framewarp_compare'
        enabled=job.get('enabled',True)
        if quality:config.update(mode='pq',framegen=1)
        elif 'camera' not in job.get('config',{}):config['camera']='warp-spin'
        self.close_benchmark_and_restore()
        self.warp_flags='%d,%d,%d'%(enabled,job.get('advance',100),job.get('cap_ms',0))
        pairs=[]
        try:
            for camera in (['warp-probe','warp-reference'] if quality else [config['camera']]):
                self.benchmark_config=dict(BENCH_DEFAULTS)
                self.benchmark_execute({'op':'benchmark_start','config':config|{'camera':camera}})
                state=self.verify_launch()
                root=self.benchmark_capture_root
                if quality:
                    path=check_local(root/'pair.bin')
                    deadline=time.monotonic()+60
                    while not path.is_file():
                        self.check_stop()
                        if not self.benchmark_running() or time.monotonic()>deadline:
                            raise BridgeError("Missing frame 120 PQ pair. Check add-on, DLSS and NVIDIA Latewarp runtime")
                        self.stop_event.wait(.1)
                else:
                    self.stop_event.wait(job.get('warmup_ms',2000)/1000)
                    self.check_stop()
                    hwnd=benchmark_window(self.child.pid)
                    start=benchmark_message(hwnd,22)
                    deadline=time.monotonic()+job.get('seconds',8)
                    while time.monotonic()<deadline:
                        self.check_stop()
                        if not self.benchmark_running():raise BridgeError("Host exited during measurement")
                        self.stop_event.wait(.05)
                    end=benchmark_message(hwnd,22)
                    if end<=start:raise BridgeError("Install FrameWarp benchmark with frame counter")
                    # Drain buffered timing batches and per-slot GPU readbacks.
                    deadline=time.monotonic()+6
                    while benchmark_message(hwnd,22)<end+48 and time.monotonic()<deadline:
                        self.check_stop()
                        self.stop_event.wait(.1)
                state=self.verify_launch()
                if not state.get('dlss_enabled') or (config['framegen']>1 and
                    (not state.get('fg_active') or state.get('fg_multiplier')!=config['framegen'])):
                    raise BridgeError("Requested DLSS or frame generation state not confirmed")
                self.close_benchmark_and_restore()
                if quality:
                    pairs.append(bounded_read(path,135000000))
                    path.unlink()
                else:
                    events=root/'warp.csv'
                    if not (root/'host.csv').is_file():raise BridgeError("Missing benchmark timing log")
                    raw=bounded_read(events,32*1024**2) if events.exists() else b''
                    data=bounded_read(root/'host.csv',16*1024**2)
                    metrics=warp_report.timing(data,raw,start,end,enabled,config['framegen'],camera,state['output_resolution'][1],summarize)
                    (root/'host.csv').unlink()
                    events.unlink(missing_ok=True)
                    state['camera']=camera
                    report={'status':'ok','config':config,'enabled':enabled,'advance':job.get('advance',100),
                            'cap_ms':job.get('cap_ms',0),'metrics':metrics,'runtime':state}
                    if job.get('raw'):
                        base=self.result_root(job)
                        report['host_files']=self.box.upload(base+'host.csv',data)
                        if raw:report['warp_files']=self.box.upload(base+'warp.csv',raw)
                    return report
            return {'status':'ok','config':config|{'camera':['warp-probe','warp-reference']},
                    'yaw_deg':1,'frame':120,'pq_rgb10':warp_report.compare(*pairs,self.check_stop)}
        except (ValueError,struct.error,IndexError,TypeError) as e:
            raise BridgeError('Invalid Frame Warp sample. '+(str(e) if type(e)==ValueError and str(e).startswith(('No ','Invalid ','Missing ','Unmatched ','Warp ','Unexpected ','Host ')) else type(e).__name__)) from None
        finally:
            self.warp_flags=None
            self.benchmark_config=previous
            self.close_benchmark_and_restore()

    def execute(self,job):
        self.check_stop()
        if job["op"]=="bridge_update":
            if self.benchmark is None or not self.installer or not self.update_root:
                raise BridgeError("Start the benchmark deployment launcher to enable bridge updates")
            try:return bridge_update.stage(self,job,atomic_write)
            except (StopRequested,JobCancelled):raise
            except Exception as e:
                raise BridgeError(str(e) if type(e)==ValueError else "Bridge update check failed. Current session unchanged") from None
        if job["op"] in ("deploy","deploy_rollback"):return self.install_build(job)
        if job["op"] in ("framewarp_test","framewarp_compare"):return self.framewarp(job)
        if job["op"]=="protocol_discover":return {"status":"ok","manifest":operation_manifest()}
        if job["op"]=="gpu_telemetry":
            if self.benchmark is None or self.colourspace is not None:raise BridgeError("GPU telemetry requires locally authorized benchmark mode")
            sampler=TelemetryWindow(True)
            sampler.start()
            try:
                self.stop_event.wait(1.2)
                self.check_stop()
            finally:report=sampler.finish()
            return {"status":"ok","gpu_telemetry":report}
        if job.get("require") and self.benchmark is None:raise BridgeError("Workload requirements need a benchmark")
        if job["op"]=="test_plan":return self.test_plan(job)
        if job["op"]=="capture":return self.capture_frame(job)
        if job["op"]=="test_matrix":return self.test_matrix(job)
        if getattr(self,"control_only",False):
            if job["op"] not in CONTROL_OPS | {"status","diagnostics","logs","restore","finish","fps","profile","reshade_capabilities"}:
                raise BridgeError("Control-only session does not allow shader replacement or X36 profiling")
            if job["op"]=="fps" and (job.get("shader_commit") or job.get("settings")):
                raise BridgeError("Control-only session does not allow shader replacement or X36 profiling")
        if job["op"]=="measure":return self.execute_measurement(job)
        if job["op"]=="colourspace_restart":return self.restart_colourspace()
        if self.colourspace is not None and job["op"] not in ("status","diagnostics","logs","restore","finish"):
            raise BridgeError("Use measurement jobs in ColourSpace mode; use a separate profiling session for timing operations")
        if "config" in job and job["op"] in ("test","compare","fps","profile") and self.benchmark is None:
            raise BridgeError("Benchmark config requires locally authorized benchmark mode")
        if job.get("close_after",False) and self.benchmark is None:
            raise BridgeError("close_after requires locally authorized benchmark mode")
        if self.benchmark is not None and job["op"] in ("test","compare","fps","profile"):
            self.reload_result=None
            running=self.benchmark_running()
            config=job.get("config",{})
            validate_benchmark_config(config)
            desired=merge_benchmark_config(self.benchmark_config,config)
            benchmark_argv(desired)
            if running and desired!=self.benchmark_config:
                raise BridgeError("Benchmark launch config changed; use benchmark_restart explicitly")
            try:
                # Recover an unexpectedly exited owned process before staging.
                if not running and self.child is not None:
                    self.close_benchmark_and_restore()
                prepared=None
                reload_performed=False
                if job["op"]=="compare":
                    self.restore_comparison_base(running)
                    if not running:prepared=self.stage_pair(job)
                else:
                    reload_performed=self.prepare_standalone(job,running)
                if not running:
                    state=self.benchmark_execute({"op":"benchmark_start","config":config},staged=True)
                    if not state["benchmark"]["addon_connected"]:
                        raise BridgeError("Benchmark profiler did not connect")
                if job["op"] in ("fps","profile"):
                    self.wait_addon_ready()
                else:
                    self.wait_baseline_ready()
                self.recovery_reload=False
                if job["op"]=="compare":
                    return self.compare(job,prepared)
                return self.execute_job(job,benchmark_test=(not running,reload_performed))
            except BaseException:
                # Fail closed: never leave a partially prepared candidate or
                # pending profiler operation running after a failed job.
                self.close_benchmark_and_restore()
                raise
        return self.execute_job(job)

    def plan_diagnostics(self,checkpoint,buffer,path):
        try:
            sources,payloads,exit_info=self.diagnostic_snapshot(checkpoint)
            report={"sources":sources,"benchmark_exit":exit_info,"scope":"new_since_step_start"}
            for source,payload in payloads.items():
                if payload:sources[source]["files"]=buffer.upload(path+source+"-diagnostics.txt",payload)
            return report
        except (BridgeError,OSError,ValueError):
            return {"available":False,"message":"Step diagnostic collection unavailable"}

    def test_plan(self,job):
        if self.benchmark is None or self.colourspace is not None or self.control_only:
            raise BridgeError("Test plan requires locally authorized benchmark mode")
        steps=plan_steps(job)
        if self.benchmark_running():
            caps=self.local("status",timeout=10).split()
            if "temporary_defines_active" in caps:
                raise BridgeError("Clear existing temporary preprocessor definitions before test plan")
        # Validate all launch transitions before the first measurement.
        prior=dict(self.benchmark_config)
        isolated=not job.get("inherit_config",False)
        desired=dict(BENCH_DEFAULTS if isolated else prior)
        for _,config,_,_ in steps:
            desired=merge_benchmark_config(desired,config)
            benchmark_argv(desired)
        root=Session.result_root(self,job)
        original_box=self.box
        buffer=PlanBuffer(original_box,root+"steps/")
        results=[];failure=None;active_index=0;checkpoint=None
        generation=self.benchmark_launch_generation
        self.box=buffer
        try:
            for i,(name,config,preprocessor,sub) in enumerate(steps,1):
                active_index=i
                self.check_stop()
                self.plan_step_root=root+f"steps/{i}/"
                checkpoint=self.diagnostic_checkpoint()
                running=self.benchmark_running()
                current=dict(self.benchmark_config)
                fresh=isolated and i==1
                desired=merge_benchmark_config(BENCH_DEFAULTS if fresh else current,config)
                state=self.benchmark_state() if running and current!=desired else {}
                transition,live=plan_transition(current,desired,running,state.get("runtime"))
                if hasattr(self,"progress_lock"):self.set_progress("plan_step",step=i,total=len(steps),transition=transition)
                print(f"Plan step {i}/{len(steps)}: {name} [{transition}]",flush=True)
                if transition=="restart":
                    self.close_benchmark_and_restore()
                elif transition=="live":
                    self.benchmark_execute({"op":"benchmark_set","config":live})
                    if self.benchmark_config!=desired:
                        raise BridgeError("Live plan configuration not committed")
                if fresh and not self.benchmark_running():
                    self.benchmark_config=dict(BENCH_DEFAULTS)
                # A cold measurement can stage the requested shader before
                # launch. Capture/compile operations require a running host.
                if (preprocessor is not None or sub["op"]=="capture") and not self.benchmark_running():
                    launched=self.benchmark_execute({"op":"benchmark_start","config":config})
                    if not launched["benchmark"]["addon_connected"]:raise BridgeError("Benchmark profiler did not connect")
                    self.wait_addon_ready()
                if preprocessor is not None:
                    self.execute_job({"op":"preprocessor_set",**preprocessor})
                try:
                    effective=dict(sub)
                    if sub["op"]!="capture" and not self.benchmark_running():
                        effective["config"]=config
                    report=self.execute(effective)
                    if report.get("status")!="ok":raise BridgeError("Test plan step returned an error")
                finally:
                    if preprocessor is not None and self.benchmark_running():
                        try:self.execute_job({"op":"preprocessor_clear"})
                        except (BridgeError,OSError) as exc:
                            raise RestorationError("Plan compile override restoration not verified") from exc
                report["required_workload"]=sub.get("require",{})
                report["step_diagnostics"]=Session.plan_diagnostics(self,checkpoint,buffer,self.plan_step_root)
                report.update({"name":name,"index":i,"transition":transition,
                               "requested_config":config,"effective_launch_config":dict(self.benchmark_config),
                               "temporary_preprocessor":preprocessor})
                path=self.plan_step_root+"result.json"
                buffer.put(path,json_bytes(report))
                results.append({"name":name,"index":i,"transition":transition,"result":path,
                                "benchmark_pid":report.get("benchmark_pid"),"status":"ok"})
            if job.get("close_after",True):
                self.close_benchmark_and_restore()
                if self.benchmark_running():raise RestorationError("Plan benchmark closure not confirmed")
        except JobCancelled:
            failure={"step":active_index,"message":"Cancelled by remote agent","error_code":"CANCELLED"}
            try:self.close_benchmark_and_restore()
            except (BridgeError,OSError):failure["error_code"]="RESTORATION_FAILED"
        except (BridgeError,OSError,ValueError,KeyError) as exc:
            failure={"step":active_index,"message":str(exc) if isinstance(exc,BridgeError) else type(exc).__name__,
                     "error_code":"RESTORATION_FAILED" if isinstance(exc,RestorationError) else "PLAN_STEP_FAILED"}
            try:self.close_benchmark_and_restore()
            except (BridgeError,OSError):
                failure["error_code"]="RESTORATION_FAILED"
            if checkpoint is not None and self.plan_step_root is not None:
                failure["step_diagnostics"]=Session.plan_diagnostics(self,checkpoint,buffer,self.plan_step_root)
        except BaseException:
            self.close_benchmark_and_restore()
            raise
        finally:
            self.box=original_box
            self.plan_step_root=None
            if isolated and not self.benchmark_running():self.benchmark_config=prior
        # The timed windows are finished and cleanup has run. Publish files
        # only now, keeping normal per-case and per-window paths intact.
        report={"status":"error" if failure else "ok","inherit_config":not isolated,"steps":results,"completed_steps":len(results),
                "total_steps":len(steps),"benchmark_launches":self.benchmark_launch_generation-generation,
                "benchmark_closed":not self.benchmark_running(),"close_after":job.get("close_after",True)}
        if failure:
            report.update(failure)
            if failure["error_code"]=="RESTORATION_FAILED":report["requires_local_inspection"]=True
        buffer.flush()
        original_box.put(root+"summary.json",json_bytes(report))
        return report

    def capture_frame(self,job):
        # Only the locally authorized benchmark window, not arbitrary game,
        # desktop or other applications. No remote output paths.
        if self.benchmark is None or self.colourspace is not None or not self.benchmark_running():
            raise BridgeError("Frame capture requires the running locally authorized benchmark")
        caps=self.local("status",timeout=10).split()
        if not self.benchmark_capture_available():
            raise BridgeError("Install matching benchmark executable and ShaderBench.addon64 for frame capture")
        scoped=bool(job.get("settings") or job.get("uniforms") or job.get("techniques") or "effects_enabled" in job)
        if scoped and "scoped_controls_v1" not in caps:
            raise BridgeError("Install matching profiler add-on for scoped capture settings")
        hwnd=benchmark_window(self.child.pid)
        if not hwnd:raise BridgeError("Benchmark main window not ready")
        if benchmark_message(hwnd,20)!=0x39000001:
            raise BridgeError("Installed benchmark does not support capture IPC")
        scope_started=False
        folder=None
        stage={"before":1,"after":2,"both":3}[job.get("stage","after")]
        warm=job.get("warmup_ms",2000)
        try:
            if scoped:
                scope_started=True
                self.local("scope_begin",timeout=10)
                self.apply_inline_controls(job)
                if job.get("settings"):
                    self.local("set "+" ".join(f"{n} {float(v):.17g}" for n,v in job["settings"].items()),timeout=10)
                self.local("scope_verify",timeout=10)
            state=benchmark_read_state(hwnd)
            if state.get("inspection_zoom") or state.get("gpu_profile") or state.get("hdr_stats"):
                raise BridgeError("Disable benchmark diagnostics and inspection zoom before capture")
            if job.get("reset",True):self.reset_benchmark_scene(hwnd)
            deadline=time.monotonic()+warm/1000
            while time.monotonic()<deadline:
                self.check_stop()
                if not self.benchmark_running():raise BridgeError("Benchmark exited during capture warmup")
                self.stop_event.wait(min(.05,max(0,deadline-time.monotonic())))
            if scoped:self.local("scope_verify",timeout=10)
            verify_workload(job,benchmark_read_state(hwnd))
            self.benchmark_capture_seq+=1
            if self.benchmark_capture_seq>0x1fffffff:raise BridgeError("Capture sequence exhausted")
            folder=check_local(self.benchmark_capture_root/("capture-"+str(self.benchmark_capture_seq)))
            folder.mkdir()
            if benchmark_message(hwnd,21,self.benchmark_capture_seq*4+stage)!=1:
                raise BridgeError("Benchmark rejected capture arm")
            deadline=time.monotonic()+30
            while not (folder/"capture.txt").is_file():
                self.check_stop()
                if (folder/"error.txt").exists():raise BridgeError("Benchmark frame capture failed or unavailable")
                if not self.benchmark_running():raise BridgeError("Benchmark exited during frame capture")
                if time.monotonic()>=deadline:raise BridgeError("Benchmark capture timed out waiting for effect callbacks")
                self.stop_event.wait(.05)
            if scoped:self.local("scope_verify",timeout=10)
            after=benchmark_read_state(hwnd)
            verify_workload(job,after)
            for key in ("output_resolution","render_resolution","camera","lighting","fullscreen","fg_multiplier","dlss_enabled"):
                if after.get(key)!=state.get(key):
                    raise BridgeError("Benchmark workload changed during frame capture")
        except BaseException:
            # Close the owned benchmark if a pending capture cannot be safely
            # cancelled, including loss of local IPC.
            self.close_benchmark_and_restore()
            raise
        finally:
            if scope_started and self.benchmark_running():
                try:self.local("scope_end",timeout=15,cleanup=True)
                except (BridgeError,OSError) as exc:
                    self.close_benchmark_and_restore()
                    raise RestorationError("Capture settings restoration not verified; session requires recovery") from exc
        meta=capture_metadata(folder,self.benchmark_capture_root)
        if meta["mode"]!=stage:raise BridgeError("Capture stage mismatch")
        marker=folder/"bypass.txt"
        bypass=marker.is_file()
        if bypass and bounded_read(check_local(marker),16)!=b"1":raise BridgeError("Invalid bypass capture marker")
        result={"status":"ok","metadata":meta,"scene_workload":after,"scene_reset":job.get("reset",True),"warmup_ms":warm,
                "same_frame":stage==3,"benchmark_pid":self.child.pid,"capture_provider":"benchmark_addon_v1","bypass":bypass,"captures":{}}
        base=Session.result_root(self,job)
        for bit,name in ((1,"before"),(2,"after")):
            if not stage&bit:continue
            data=bounded_read(folder/(name+".raw"),CAPTURE_LIMIT)
            if len(data)!=meta["bytes"]:raise BridgeError("Incomplete captured frame")
            entry={"raw_sha256":sha(data),"native_bytes":len(data),"local_capture":True}
            hdr=hdrraw_capture(meta,data)
            if hdr is not None:
                # The existing benchmark analyzer can read this directly.
                atomic_write(folder/(name+".hdrraw"),hdr)
                entry["hdrraw_compatible"]=True
            else:entry["hdrraw_compatible"]=False
            transfer=job.get("transfer","preview")
            if transfer=="preview":
                png,w,h=capture_preview(meta,data)
                atomic_write(folder/(name+".png"),png)
                entry["preview"]=upload_capture_payload(self.box,base+name+".png",png)
                entry["preview"]["width"]=w;entry["preview"]["height"]=h
                entry["preview"]["view_transform"]="fixed SDR inspection preview"
            elif transfer=="raw":
                entry["native"]=upload_capture_payload(self.box,base+name+(".hdrraw" if hdr is not None else ".raw"),hdr if hdr is not None else data,True)
            result["captures"][name]=entry
        if bypass and stage==3 and result["captures"]["before"]["raw_sha256"]!=result["captures"]["after"]["raw_sha256"]:
            raise BridgeError("Bypass capture stages differ")
        return result

    def test_matrix(self,job):
        # One source revision and one benchmark launch configuration per matrix.
        if self.benchmark is None or self.colourspace is not None or self.control_only:
            raise BridgeError("Test matrix requires benchmark mode")
        self.reload_result=None
        cases=matrix_jobs(job)
        mode=job.get("mode","test")
        running=self.benchmark_running()
        config=job.get("config",{})
        desired=merge_benchmark_config(self.benchmark_config,config)
        benchmark_argv(desired)
        if running and desired!=self.benchmark_config:
            raise BridgeError("Benchmark launch config changed; use benchmark_restart explicitly")
        try:
            if not running and self.child is not None:self.close_benchmark_and_restore()
            prepared=None
            reloaded=False
            if mode=="compare":
                self.restore_comparison_base(running)
                if not running:prepared=self.stage_pair(job)
            else:
                reloaded=self.prepare_standalone(job,running)
            if not running:
                state=self.benchmark_execute({"op":"benchmark_start","config":config},staged=True)
                if not state["benchmark"]["addon_connected"]:
                    raise BridgeError("Benchmark profiler did not connect")
            if mode in ("fps","profile"):self.wait_addon_ready()
            else:self.wait_baseline_ready()
            self.recovery_reload=False
            if mode=="compare":return self.compare(job,prepared,matrix=cases)
            captures=[]
            pid=self.child.pid
            pending_bytes=0
            matrix_workload=None
            for i,(name,case_job) in enumerate(cases,1):
                self.check_stop()
                if not self.benchmark_running() or self.child.pid!=pid:
                    raise BridgeError("Benchmark process changed during matrix")
                if hasattr(self,"progress_lock"):self.set_progress("matrix_case",case=i,total=len(cases))
                print(f"Matrix case {i}/{len(cases)}: {name}",flush=True)
                result=self.execute_job(case_job,benchmark_test=(not running and i==1,reloaded and i==1),defer_upload=True)
                report,compact,raw=result
                if i==1:matrix_workload=report["scene_workload"]
                elif report["scene_workload"]!=matrix_workload:
                    raise BridgeError("Benchmark workload changed between matrix cases")
                pending_bytes+=len(compact)+sum(len(v) for v in raw.values())
                if pending_bytes>128*1024*1024:
                    raise BridgeError("Test matrix capture payload too large; split the matrix")
                captures.append((name,report,compact,raw))
            # Close only once, after the final capture and before any upload.
            lifecycle=self.benchmark_measurement_end(job,running)
            base=Session.result_root(self,job)
            results=[]
            for i,(name,report,compact,raw) in enumerate(captures,1):
                path=base+f"cases/{i}/"
                report.update({"name":name,"index":i})
                report["timing_files"]=self.box.upload(path+"timings.csv",compact)
                if raw:report["raw_files"]={k:self.box.upload(path+k,data) for k,data in raw.items()}
                self.box.put(path+"summary.json",json_bytes(report))
                results.append({"name":name,"index":i,"summary":path+"summary.json",
                                "metrics_ms":{k:v for k,v in report["metrics_ms"].items() if k!="passes"},
                                "fps":report.get("fps"),"requested_settings":report["requested_settings"]})
            report={"status":"ok","mode":mode,"cases":results,"shader_commit":job.get("shader_commit"),
                    "scene_reset_per_window":True,"scene_workload":matrix_workload,**lifecycle}
            self.box.put(base+"summary.json",json_bytes(report))
            return report
        except BaseException:
            self.close_benchmark_and_restore()
            raise

    def execute_job(self,job,benchmark_test=None,defer_upload=False):
        self.check_stop()
        op=job["op"]
        if op in BENCH_OPS:return self.benchmark_execute(job)
        if op=="reshade_capabilities":
            tokens=self.local("status",timeout=10).split()
            return {"status":"ok","capabilities":sorted(t for t in tokens if re.fullmatch(r"[a-z0-9_]+_v[0-9]+",t)),
                    "effects_enabled":"effects_enabled" in tokens,"generic_profile":"generic_profile_v1" in tokens,
                    "uniform_metadata":"uniform_metadata_v1" in tokens,
                    "frame_capture_supported":self.benchmark_capture_available(),
                    "capture_provider":"benchmark_addon_v1",
                    "catalog_operations":["techniques","uniforms","uniform_metadata","uniform_get"]}
        if op in CONTROL_OPS:
            caps=self.local("status",timeout=10).split()
            if "universal_controls_v1" not in caps:
                raise BridgeError("Install matching universal ReShade profiler add-on")
            if op in COMPILE_OPS and "compile_preset_v1" not in caps:
                raise BridgeError("Install matching ReShade DLL and add-on for compile/preset controls")
            if op=="uniform_metadata" and "uniform_metadata_v1" not in caps:
                raise BridgeError("Install matching profiler add-on for uniform metadata")
            if op=="effects_set" and "effects_set_v1" not in caps:
                raise BridgeError("Install matching ReShade profiler add-on with effects_set support")
            if op in CONFIG_OPS and "runtime_config_v1" not in caps:
                raise BridgeError("Install matching ReShade DLL and profiler add-on for configuration control")
            if op in ("config_get","config_set","performance_mode_set") and "generic_config_v1" not in caps:
                raise BridgeError("Install matching ReShade DLL and profiler add-on for generic configuration control")
            if op=="config_reload" and job.get("clear_cache",False) and "clean_reload_v1" not in caps:
                raise BridgeError("Install matching ReShade DLL and profiler add-on for cache cleanup")
            try:
                result=parse_control_result(op,self.local(control_command(job),timeout=255 if op in COMPILE_OPS else 130 if op in CONFIG_OPS else 10))
            except BridgeError as exc:
                if op in COMPILE_OPS and str(exc) in ("Compilation failed; restoration not verified","Saved definitions restored but compilation failed","Compile/preset reload or restoration timed out"):
                    raise RestorationError("Compile/preset restoration not verified; session requires recovery") from exc
                raise
            if op=="config_reload" and job.get("clear_cache",False) and "cache_cleanup" not in result:
                raise BridgeError("Cache cleanup acknowledgement missing")
            return {"status":"ok",**result}
        if op=="compare":return self.compare(job)
        if self.recovery_reload and op=="test":
            self.local("reload")
            self.recovery_reload=False
        if op in ("diagnostics","logs"):
            return {"status":"ok",**self.diagnostics()}
        if op=="status":
            try:
                status=self.local("status",timeout=10)
                tokens=status.split()
                return {"status":"ok","addon_connected":True,"technique_status":status,
                        "compare_supported":"precompiled_pair_v1" in tokens,
                        "pair_matrix_supported":"pair_matrix_v1" in tokens,
                        "scoped_controls_supported":"scoped_controls_v1" in tokens,
                        "generic_profile_supported":"generic_profile_v1" in tokens,
                        "uniform_metadata_supported":"uniform_metadata_v1" in tokens,
                        "compile_preset_supported":"compile_preset_v1" in tokens,
                        "temporary_defines_active":"temporary_defines_active" in tokens,
                        "frame_capture_supported":self.benchmark_capture_available(),
                        "capture_provider":"benchmark_addon_v1",
                        "effects_set_supported":"effects_set_v1" in tokens,
                        "fps_profile_supported":"fps_profile_v1" in tokens,
                        "runtime_config_supported":"runtime_config_v1" in tokens,
                        "clean_reload_supported":"clean_reload_v1" in tokens,
                        "generic_config_supported":"generic_config_v1" in tokens,**self.diagnostics()}
            except BridgeError:
                return {"status":"ok","addon_connected":False,**self.diagnostics()}
        if op=="reload":
            commit=job.get("shader_commit")
            if commit:
                data=fetch_shader(commit)
                self.check_stop()
                if sha(data)!=self.current_hash:self.replace(data)
            try:
                status=self.reload_benchmark() if self.benchmark is not None and self.benchmark_running() else self.local("reload")
                self.recovery_reload=False
                if commit and self.benchmark is not None:self.standalone_base=None
                return {"status":"ok","reload":status,"shader_commit":commit,**self.diagnostics()}
            except BridgeError as e:
                return {"status":"error","message":str(e),"shader_commit":commit,**self.diagnostics()}
        if op=="restore":
            self.restore()
            if self.ready:
                caps=self.local("status",timeout=10).split()
                if "temporary_defines_active" in caps:
                    self.local("preprocessor_clear",timeout=130,cleanup=True)
            self.standalone_base=None
            return {"status":"ok","restored":True}
        if op=="finish":
            return {"status":"ok","finish":True}
        fps_mode=(op=="fps")
        generic_profile=(op=="profile")
        commit=job.get("shader_commit")
        if commit and benchmark_test is None:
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
        caps=self.local("status",timeout=10).split()
        if generic_profile and "generic_profile_v1" not in caps:
            raise BridgeError("Install matching profiler add-on for generic profiling")
        if fps_mode and "fps_profile_v1" not in caps:
            raise BridgeError("Install matching FPS-profiling ReShade profiler add-on")
        if benchmark_test is not None and settings and "job_settings_v1" not in caps:
            raise BridgeError("Install matching persistent bridge profiler add-on")
        if benchmark_test is not None and not fps_mode and "job_settings_v1" not in caps:
            raise BridgeError("Install matching persistent bridge profiler add-on")
        seconds=job.get("seconds",10);warm=job.get("warmup_ms",2000)
        scoped=bool(settings or "effects_enabled" in job or job.get("techniques") or job.get("uniforms"))
        if scoped and "scoped_controls_v1" not in caps:
            raise BridgeError("Install matching profiler add-on for transactional test settings")
        scope_started=False
        scene_workload=None
        try:
            if scoped:
                # Mark before the request so a lost acknowledgement still
                # triggers idempotent cleanup. Session overrides stay intact.
                scope_started=True
                self.local("scope_begin",timeout=10)
            self.apply_inline_controls(job)
            if settings:
                command="set "+" ".join(f"{n} {float(v):.17g}" for n,v in settings.items())
                self.local(command,timeout=10)
            if scoped:self.local("scope_verify",timeout=10)
            if benchmark_test is not None:
                hwnd=benchmark_window(self.child.pid)
                if not hwnd:raise BridgeError("Benchmark main window not ready")
                def workload():
                    current=benchmark_read_state(hwnd)
                    verify_workload(job,current)
                    if current.get("reset_pending") or not current.get("rendered_frame",True):
                        raise BridgeError("Benchmark scene not ready")
                    if any(current.get(k) for k in ("hdr_stats","gpu_profile","inspection_zoom")):
                        raise BridgeError("Disable H/G diagnostics and reset zoom before tests")
                    return {k:v for k,v in current.items() if k not in ("reset_pending","rendered_frame")}
                scene_workload=workload()
                self.reset_benchmark_scene(hwnd)
                print(f"Scene reset confirmed: {op}; warmup {warm} ms",flush=True)
            profile_cmd=f"profile_fps {seconds} {warm}" if fps_mode else f"profile {seconds} {warm}"
            if generic_profile:
                target=job["target"]
                profile_cmd=f"profile_target {encode_control_name(target['effect'])} {encode_control_name(target['technique'])} {seconds} {warm}"
            folder,telemetry=self.profile_local(profile_cmd,seconds,warm,job.get("telemetry",False),timeout=seconds+35)
            tech_status=self.local("status",timeout=10)
            report,compact,raw=profile_report(folder,Path(os.environ["LOCALAPPDATA"])/"X36Profiler")
            report["gpu_telemetry"]=telemetry
            if generic_profile or benchmark_test is not None:
                require_valid_profile_samples(report)
            elif report["valid_without_overlay"]==0:
                raise BridgeError("No valid gameplay timing samples")
            validate_capture_quality(report,seconds,scene_workload,fps_only=fps_mode)
            if generic_profile:
                lines=raw["session.txt"].decode("utf-8-sig").splitlines()
                if "Effect: "+target["effect"] not in lines or "Technique: "+target["technique"] not in lines:
                    raise BridgeError("Captured the wrong effect or technique")
                report["target"]=target
                snapshot=bounded_read(folder/"profile_uniforms.csv",MAX_REPLY)
                raw["profile_uniforms.csv"]=snapshot
                entries=list(csv.DictReader(io.StringIO(snapshot.decode("utf-8-sig"))))
                report["verified_uniform_elements"]=len(entries)
                report["uniform_snapshot_sha256"]=sha(snapshot)
                report["profile_state_verified_at_boundaries"]=True
                report["first_settings"]={};report["last_settings"]={}
            if benchmark_test is not None:
                if workload()!=scene_workload:raise BridgeError("Benchmark workload changed during test")
                expected_effect="Effect: FPS_ONLY" if fps_mode else ("Effect: "+(target["effect"] if generic_profile else SHADER))
                if expected_effect not in raw["session.txt"].decode("utf-8-sig").splitlines():
                    raise BridgeError("Captured the wrong effect")
                if not fps_mode and report["first_settings"]!=report["last_settings"]:
                    raise BridgeError("Test contains changed settings")
                if self.shader is not None and sha(bounded_read(self.shader,MAX_SHADER))!=self.current_hash:
                    raise BridgeError("Shader source changed during test")
            if scoped:self.local("scope_verify",timeout=10)
        finally:
            if scope_started:
                if self.benchmark is not None and not self.benchmark_running():
                    raise BridgeError("Benchmark exited before test settings restoration")
                try:self.local("scope_end",timeout=15,cleanup=True)
                except (BridgeError,OSError) as exc:
                    raise RestorationError("Test settings restoration not verified; session requires recovery") from exc
        base=Session.result_root(self,job)
        # Write summary first, so it remains accessible even if optional raw transfer fails.
        report.update({"status":"ok","shader_commit":commit,"shader_sha256":self.current_hash,
                       "requested_settings":settings,"technique_status":tech_status,
                       "seconds":seconds,"warmup_ms":warm,"settings_scope_restored":scoped})
        if "effects_enabled" in job:report["requested_effects_enabled"]=job["effects_enabled"]
        if "techniques" in job:report["requested_techniques"]=job["techniques"]
        if "uniforms" in job:report["requested_uniforms"]=job["uniforms"]
        if benchmark_test is not None:
            cold,reloaded=benchmark_test
            benchmark_result=({"benchmark_pid":self.child.pid,"benchmark_reused":not cold,"benchmark_closed":False,"close_after":False}
                              if defer_upload else self.benchmark_measurement_end(job,not cold))
            report.update({**benchmark_result,"candidate_staged_before_launch":bool(cold and commit),
                           "shader_reload_performed":reloaded,"reload_result":getattr(self,"reload_result",None),"scene_reset":True,
                           "scene_workload":scene_workload,
                           "restored_baseline":self.standalone_base is None,
                           "measurement_mode":"fps" if fps_mode else "profile" if generic_profile else "standalone"})

        if defer_upload:
            return report,compact,raw if job.get("raw",False) else ({"profile_uniforms.csv":raw["profile_uniforms.csv"]} if generic_profile else {})
        self.box.put(base+"summary.json",json_bytes(report))
        report["timing_files"]=self.box.upload(base+"timings.csv",compact)
        if job.get("raw",False):
            report["raw_files"]={n:self.box.upload(base+n,data) for n,data in raw.items()}
        elif generic_profile:report["uniform_snapshot_files"]=self.box.upload(base+"profile_uniforms.csv",raw["profile_uniforms.csv"])
        return report
    def loop(self):
        last=0
        upload_pending=False
        while not self.stop_event.is_set() and time.monotonic()<self.end:
            self.lease()
            pending=self.flush_results()
            if pending:
                upload_pending=True
                if self.outbox_upload_failed and self.benchmark_running():self.close_benchmark_and_restore()
                self.stop_event.wait(3);continue
            if upload_pending:
                self.publish("ready",last,pending_result_files=0,**({"result":"results/"+self.session+"/"+str(last)+"/result.json"} if last else {}))
                upload_pending=False
            obj=None
            try:
                obj=self.box.queued_request(self.session,last)
                job=validate_job(obj,self.session,last)
            except (BridgeError,ValueError,TypeError) as e:
                print("Mailbox read/validation:",str(e),flush=True)
                # Reject identifiable invalid requests rather than leaving
                # the agent waiting indefinitely for a result.
                if isinstance(obj,dict) and obj.get("session")==self.session and type(obj.get("id")) is int and last<obj["id"]<=1000000000:
                    last=obj["id"];self.last_job=last
                    path="results/"+self.session+"/"+str(last)+"/result.json"
                    rejection={"status":"error","error_code":"INVALID_REQUEST","message":str(e) if isinstance(e,BridgeError) else "Invalid request payload","session":self.session,"id":last}
                    self.box.put(path,json_bytes(rejection))
                    pending=self.flush_results()
                    upload_pending=bool(pending)
                    self.publish("upload_pending" if pending else "ready",last,result=path,pending_result_files=pending)
                self.stop_event.wait(3);continue
            self.check_stop()
            if job:
                last=job["id"]
                self.last_job=last
                print("Running job",last,job["op"],flush=True)
                self.publish("running",last)
                checkpoint=self.diagnostic_checkpoint()
                self.start_job_monitor(job)
                try:
                    result=self.execute(job)
                except JobCancelled:
                    result={"status":"error","error_code":"CANCELLED","message":"Cancelled by remote agent"}
                    try:self.close_benchmark_and_restore()
                    except (BridgeError,OSError):
                        result.update({"error_code":"RESTORATION_FAILED","requires_local_inspection":True})
                except (BridgeError,OSError,ValueError,KeyError) as e:
                    # Report only controlled error messages; never expose local filesystem paths.
                    result={"status":"error","message":str(e) if isinstance(e,BridgeError) else type(e).__name__,**self.diagnostics()}
                    result["error_code"]="RESTORATION_FAILED" if isinstance(e,RestorationError) else "OPERATION_FAILED"
                    if isinstance(e,RestorationError):result["requires_local_inspection"]=True
                    print("Job failed:",result["message"],flush=True)
                finally:
                    self.stop_job_monitor()
                    self.job_cancel.clear()
                if job["op"] not in ("status","diagnostics","logs","benchmark_capabilities","gpu_telemetry","protocol_discover","finish"):
                    try:result["job_diagnostics"]=self.job_diagnostics(job,checkpoint)
                    except (BridgeError,OSError,ValueError):
                        result["job_diagnostics"]={"available":False,"message":"Job diagnostics could not be collected"}
                result.update({"session":self.session,"id":last})
                self.box.put("results/"+self.session+"/"+str(last)+"/result.json",json_bytes(result))
                pending=self.flush_results()
                upload_pending=bool(pending)
                if self.outbox_upload_failed and self.benchmark_running():self.close_benchmark_and_restore()
                if job["op"]=="bridge_update" and result.get("update")=="staged":
                    if not pending:
                        self.check_stop()
                        self.update_after_close=True
                        break
                    print("Result pending. Retry update after mailbox recovery.",flush=True)
                if job["op"]=="finish" or result.get("requires_local_inspection"):break
                self.publish("upload_pending" if pending else "ready",last,result="results/"+self.session+"/"+str(last)+"/result.json",pending_result_files=pending,
                             addon_connected=(self.dir/"ready.txt").exists() and
                             (self.benchmark is None or self.benchmark_running()))
            connected=(self.dir/"ready.txt").exists() and (self.benchmark is None or self.benchmark_running())
            if connected and not self.ready:
                self.ready=True
                self.publish("ready",last,addon_connected=True)
            self.diagnostics()
            self.stop_event.wait(3)
    def close(self):
        # Do not let a second Q or Ctrl+C interrupt local rollback.
        self.stop_event.set()
        self.heartbeat_stop.set()
        self.stop_job_monitor()
        if self.heartbeat_thread:self.heartbeat_thread.join()
        if self.colourspace_client is not None:self.colourspace_client.close()
        if not self.owns_lock:
            self.guard.release()
            return
        print("Stopping bridge; restoring original shader and settings...",flush=True)
        restored=False
        runtime_restored=None
        try:
            if self.control_only:
                restored=True # no shader file was touched
                if (self.dir/"ready.txt").exists():
                    try:self.local("shutdown 0",timeout=35,cleanup=True);runtime_restored=True
                    except Exception:runtime_restored=False;print("Runtime restoration not confirmed.",flush=True)
            elif self.original is not None:
                if self.current_hash!=sha(self.original):
                    self.replace(self.original)
                restored=sha(bounded_read(self.shader,MAX_SHADER))==sha(self.original)
                if self.benchmark is not None and not self.benchmark_running():
                    runtime_restored=True # no live runtime remains
                elif (self.dir/"ready.txt").exists():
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
                if runtime_restored is not False:
                    self.remove_candidate()
                if restored and runtime_restored is not False:
                    self.backup.unlink(missing_ok=True)
                    self.journal.unlink(missing_ok=True)
                    self.cleanup_ok=True
        except Exception:
            print("Automatic restore could not be fully confirmed. Original backup retained.",flush=True)
        finally:
            if self.benchmark is not None:
                try:self.benchmark_stop(cleanup=True)
                except Exception:print("Benchmark process exit could not be confirmed.",flush=True)
            # Release local control first, independent of GitHub availability.
            for path in (self.root/"lease.txt",self.lock):
                try:path.unlink(missing_ok=True)
                except OSError:pass
            self.box.cancel_event=None
            try:
                if self.box.outbox is not None:self.flush_results(limit=8)
                self.publish("closed",self.last_job,original_restored=restored,runtime_restored=runtime_restored)
            except Exception:
                print("Local session closed; mailbox close status could not be published.",flush=True)
            finally:
                self.guard.release()
                self.owns_lock=False
        print("Session closed. No more remote operations.",flush=True)

def self_test():
    guard=Session.__new__(Session)
    guard.benchmark=None
    guard.keep_display_until=120
    guard.child=None
    assert not guard.display_needed(0)
    guard.benchmark=True
    assert guard.display_needed(119) and not guard.display_needed(120)
    guard.benchmark_running=lambda:True
    assert guard.display_needed(999)
    from types import SimpleNamespace
    import tempfile
    sid="a"*32
    manifest=operation_manifest()
    assert set(manifest["operations"])==CONTROL_OPS|BENCH_OPS|{"bridge_update","deploy","deploy_rollback","framewarp_test","framewarp_compare","status","diagnostics","logs","restore","finish","protocol_discover","reshade_capabilities","reload","test","fps","profile","compare","test_matrix","test_plan","capture","gpu_telemetry","measure","colourspace_restart"}
    assert len(json_bytes(manifest))<400000
    assert validate_job({"session":sid,"id":1,"op":"protocol_discover"},sid,0)
    # Runtime discovery must report live benchmark capture readiness, not a
    # retired native ReShade capture capability or a stale process marker.
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)
        fake=SimpleNamespace(check_stop=lambda:None,recovery_reload=False,
            local=lambda *args,**kwargs:"effects_enabled generic_profile_v1 uniform_metadata_v1",
            diagnostics=lambda:{},benchmark_capture_root=root,
            child=SimpleNamespace(pid=123,poll=lambda:None))
        fake.benchmark_running=lambda:Session.benchmark_running(fake)
        fake.benchmark_capture_available=lambda:Session.benchmark_capture_available(fake)
        marker=root/"ready.txt"
        def check_capture_capability(expected):
            caps=Session.execute_job(fake,{"op":"reshade_capabilities"})
            status=Session.execute_job(fake,{"op":"status"})
            assert caps["status"]=="ok" and caps["effects_enabled"] and caps["generic_profile"] and caps["uniform_metadata"]
            assert caps["frame_capture_supported"] is expected
            assert caps["capture_provider"]=="benchmark_addon_v1"
            assert caps["frame_capture_supported"]==status["frame_capture_supported"]
            assert caps["capture_provider"]==status["capture_provider"]
        check_capture_capability(False)
        marker.write_bytes(b"456")
        check_capture_capability(False)
        marker.write_bytes(b"123")
        check_capture_capability(True)
        fake.child.poll=lambda:0
        check_capture_capability(False)
        fake.child=None
        fake.benchmark_capture_root=None
        check_capture_capability(False)
    for op,entry in manifest["operations"].items():
        schema=entry["inputSchema"]
        assert set(schema["required"])<=set(schema["properties"])
        assert schema["additionalProperties"] is False
    queued={"session":sid,"jobs":[{"id":3,"op":"fps"},{"id":2,"op":"test"}]}
    assert queue_requests(None,queued,sid,0)["id"]==2
    assert queue_requests({"session":sid,"id":1,"op":"status"},queued,sid,0)["id"]==1
    assert queue_requests(None,queued,sid,3) is None
    try:queue_requests({"session":sid,"id":2,"op":"fps"},queued,sid,0)
    except BridgeError:pass
    else:raise AssertionError("Conflicting queue IDs accepted")
    assert cancel_matches({"session":sid,"id":2},sid,2) and not cancel_matches({"session":sid,"id":3},sid,2)
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)/"outbox";out=ResultOutbox(root)
        base="results/"+sid+"/1/"
        out.put(base+"result.json",b"done")
        out.put(base+"timings.csv",b"data")
        try:out.put(base+"../bad",b"x")
        except BridgeError:pass
        else:raise AssertionError("Invalid outbox path accepted")
        out=ResultOutbox(root)
        sent=[]
        def broken(name,data):raise BridgeError("offline")
        try:out.flush(broken)
        except BridgeError:pass
        assert len(out.files)==2
        assert out.flush(lambda n,d:sent.append(n),1)==1 and sent==[base+"timings.csv"]
        assert ResultOutbox(root).flush(lambda n,d:sent.append(n))==0 and sent[-1]==base+"result.json"
    assert validate_job({"session":sid,"id":1,"op":"gpu_telemetry"},sid,0)
    tjob={"session":sid,"id":1,"op":"test","telemetry":True}
    assert validate_job(tjob,sid,0)==tjob
    assert matrix_jobs(tjob|{"op":"test_matrix","cases":[{},{"telemetry":False}]})[1][1]["telemetry"] is False
    try:validate_job(tjob|{"telemetry":1},sid,0)
    except BridgeError:pass
    else:raise AssertionError("Invalid telemetry flag accepted")
    ts=telemetry_summary([{"graphics_clock_mhz":v,"clock_event_mask":m} for v,m in [(2500,0),(2500,4),(2200,32)]])
    assert ts["metrics"]["graphics_clock_mhz"]["median"]==2500 and ts["clock_event_mask_union"]==36 and len(ts["warnings"])==3
    assert TelemetryWindow(False).finish()=={"requested":False}
    absent=TelemetryWindow(True,reader_factory=lambda:SimpleNamespace(name=None,reason="unavailable",close=lambda:None))
    absent.start();absent.worker.join(2)
    assert absent.finish()["reason"]=="unavailable"
    sampled=TelemetryWindow(True,reader_factory=lambda:SimpleNamespace(name="Mock GPU",reason=None,sample=lambda:{"graphics_clock_mhz":2500,"temperature_c":60},close=lambda:None))
    sampled.start()
    deadline=time.monotonic()+2
    while not sampled.samples and time.monotonic()<deadline:time.sleep(.01)
    observed=sampled.finish()
    assert observed["available"] and observed["sample_count"]>=1 and observed["metrics"]["graphics_clock_mhz"]["median"]==2500 and not observed["adapter_match_verified"]
    plan={"session":sid,"id":1,"op":"test_plan","steps":[
        {"name":"DLAA","config":{"dlss":"dlaa"},"job":{"op":"fps","seconds":5}},
        {"name":"night","config":{"lighting":"night"},"job":{"op":"test_matrix","cases":[{},{}]}},
        {"name":"compile","preprocessor":{"effect":"Example.fx","definitions":{"FEATURE":"1"}},"job":{"op":"capture","transfer":"local"}}]}
    assert validate_job(plan,sid,0)==plan and len(plan_steps(plan))==3
    for invalid in (plan|{"steps":[]},plan|{"steps":[{"job":{"op":"finish"}}]},
                    plan|{"steps":[{"job":{"op":"test_plan","steps":[]}}]},
                    plan|{"steps":[{"job":{"op":"fps","close_after":True}}]},
                    plan|{"steps":[{"job":{"op":"fps","config":{}}}]},
                    plan|{"steps":[{"job":{"op":"compare","shader_commit":"a"*40},"preprocessor":{"effect":"Example.fx","definitions":{"A":"1"}}}]}):
        try:validate_job(invalid,sid,0)
        except BridgeError:pass
        else:raise AssertionError("Invalid plan accepted")
    current=dict(BENCH_DEFAULTS);runtime={"fixed_scene":False}
    assert plan_transition(current,current,False)==("start",{})
    assert plan_transition(current,current,True)==("reuse",{})
    assert plan_transition(current,current|{"lighting":"night"},True,runtime)==("live",{"lighting":"night"})
    assert plan_transition(current,current|{"framegen":4},True,runtime)==("restart",{})
    assert plan_transition(current,current|{"lighting":"future"},True,runtime)==("restart",{})
    assert plan_transition(current,current|{"lighting":"night"},True,{"fixed_scene":True})==("restart",{})
    writes=[]
    sink=SimpleNamespace(put=lambda name,data:writes.append((name,data)))
    deferred=PlanBuffer(sink,"steps/")
    assert deferred.upload("steps/1/timings.csv",b"sample\n")==[PREFIX+"/steps/1/timings.csv"]
    assert not writes
    deferred.flush()
    assert writes==[("steps/1/timings.csv",b"sample\n")]
    # Exercise the actual orchestration method without a GPU or mailbox.
    events=[]
    fake=SimpleNamespace(benchmark=object(),colourspace=None,control_only=False,session=sid,
        benchmark_config=dict(BENCH_DEFAULTS),benchmark_launch_generation=0,child=None,
        plan_step_root=None,check_stop=lambda:None,diagnostic_checkpoint=lambda:{},
        diagnostic_snapshot=lambda checkpoint:({}, {}, None))
    fake.box=SimpleNamespace(put=lambda name,data:events.append(("upload",name)))
    fake.benchmark_running=lambda:fake.child is not None
    fake.local=lambda *a,**k:"compile_preset_v1"
    fake.benchmark_state=lambda:{"runtime":{"fixed_scene":False}}
    def plan_launch(job):
        fake.benchmark_config=merge_benchmark_config(fake.benchmark_config,job.get("config",{}))
        if job["op"]=="benchmark_start":
            fake.benchmark_launch_generation+=1
            fake.child=SimpleNamespace(pid=fake.benchmark_launch_generation)
        events.append((job["op"],fake.child.pid))
        return {"benchmark":{"addon_connected":True}}
    fake.benchmark_execute=plan_launch
    fake.wait_addon_ready=lambda:None
    fake.execute_job=lambda job:events.append((job["op"],fake.child.pid)) or {"status":"ok"}
    def plan_close():
        events.append(("close",fake.child.pid if fake.child else None))
        fake.child=None
    fake.close_benchmark_and_restore=plan_close
    def plan_run(job):
        if not fake.benchmark_running():plan_launch({"op":"benchmark_start","config":job.get("config",{})})
        events.append(("capture",fake.child.pid))
        fake.box.put(Session.result_root(fake,job)+"timings.csv",b"sample")
        return {"status":"ok","benchmark_pid":fake.child.pid}
    fake.execute=plan_run
    full_plan=plan|{"steps":plan["steps"]+[{"name":"new FG","config":{"framegen":4},"job":{"op":"fps"}}]}
    report=Session.test_plan(fake,full_plan)
    assert report["status"]=="ok" and report["benchmark_launches"]==2 and report["benchmark_closed"]
    assert [s["transition"] for s in report["steps"]]==["start","live","reuse","restart"]
    assert [e[1] for e in events if e[0]=="capture"]==[1,1,1,2]
    assert ("preprocessor_set",1) in events and ("preprocessor_clear",1) in events
    assert max(i for i,e in enumerate(events) if e[0]=="capture")<min(i for i,e in enumerate(events) if e[0]=="upload")
    # A previous paused chart must not contaminate the next measurement.
    prior=dict(BENCH_DEFAULTS,patterns=True,paused=True,extra_args=["--custom"])
    fake.benchmark_config=prior.copy()
    observed=[]
    def record(job):
        result=plan_run(job)
        observed.append((dict(fake.benchmark_config),job["require"]))
        return result
    fake.execute=record
    required={"fg_active":True,"fg_multiplier":2,"output_resolution":[3440,1440]}
    isolated=plan|{"require":required,"steps":[{"job":{"op":"test"},"require":{"patterns":False}}]}
    assert validate_job(isolated,sid,0)
    assert Session.test_plan(fake,isolated)["status"]=="ok"
    assert observed[-1]==(BENCH_DEFAULTS,required|{"patterns":False}) and fake.benchmark_config==prior
    assert Session.test_plan(fake,isolated|{"inherit_config":True})["status"]=="ok"
    assert observed[-1][0]==prior
    verify_workload(isolated,required)
    for wrong in ({},required|{"fg_active":False},required|{"fg_multiplier":1},required|{"output_resolution":[1920,1080]}):
        try:verify_workload(isolated,wrong)
        except BridgeError:pass
        else:raise AssertionError("Wrong workload accepted")
    for bad in ({"fg_active":1},{"fg_multiplier":True},{"unknown":False},{"output_resolution":[0,1]}):
        try:validate_job(isolated|{"require":bad},sid,0)
        except BridgeError:pass
        else:raise AssertionError("Invalid requirement accepted")
    assert matrix_jobs(tjob|{"mode":"test","require":required,"cases":[{}]})[0][1]["require"]==required
    assert Session.safe_local_reason("Pair definition mismatch:ADVANCED_CONTRAST_RECOVERY").endswith("RECOVERY")
    assert "private" not in Session.safe_local_reason("Pair definition mismatch:private=123")
    with tempfile.TemporaryDirectory() as td:
        staged=Path(td)/"test.fx";staged.write_bytes(b"test")
        restarted=[]
        host=SimpleNamespace(check_stop=lambda:None,benchmark_running=lambda:True,shader=staged,
            current_hash=sha(b"test"),RELOAD_FAILURES=Session.RELOAD_FAILURES,
            benchmark_execute=lambda job,staged:restarted.append((job,staged)) or {"benchmark":{"addon_connected":True}},
            wait_baseline_ready=lambda:restarted.append("verified"))
        def reload_stub(cmd,timeout):
            if cmd=="status":return "benchmark_reload_v2"
            assert cmd=="reload_benchmark"
            raise BridgeError("reload_benchmark: "+failure)
        host.local=reload_stub
        failure="Reload technique missing"
        assert "recovered" in Session.reload_benchmark(host)
        assert restarted==[({"op":"benchmark_restart"},True),"verified"]
        failure="Reload global effects disabled"
        try:Session.reload_benchmark(host)
        except BridgeError:pass
        else:raise AssertionError("Unsafe automatic retry")
        assert len(restarted)==2
        def legacy_reload_stub(cmd,timeout):
            if cmd=="status":return "technique_found effects_enabled technique_enabled"
            assert cmd=="reload"
            raise BridgeError("reload: Reload finished but target missing or disabled; inspect compiler diagnostics")
        host.local=legacy_reload_stub
        assert "recovered" in Session.reload_benchmark(host)
        assert len(restarted)==4
    events.clear();fake.benchmark_config=dict(BENCH_DEFAULTS)
    def failing_plan(job):
        if job["op"]=="test_matrix":raise BridgeError("mock failed capture")
        return plan_run(job)
    fake.execute=failing_plan
    failed=Session.test_plan(fake,plan)
    assert failed["status"]=="error" and failed["step"]==2 and failed["completed_steps"]==1 and failed["benchmark_closed"]
    assert not any(e[0]=="preprocessor_set" for e in events)
    assert any(e[0]=="upload" and e[1].endswith("steps/1/result.json") for e in events)
    compile_job={"session":sid,"id":1,"op":"preprocessor_set","effect":"Example.fx","definitions":{"FEATURE":"1","SCALE":"(2.0 + 1.0)"}}
    assert validate_job(compile_job,sid,0)==compile_job
    assert control_command(compile_job).startswith("preprocessor_set 4578616d706c652e6678 2 ")
    for bad in (compile_job|{"definitions":{"X":"1\n#include"}},compile_job|{"definitions":{"X":"\"C:/test\""}},compile_job|{"definitions":{}},
                {"session":sid,"id":1,"op":"preset_load","name":"../Preset.ini"}):
        try:validate_job(bad,sid,0)
        except BridgeError:pass
        else:raise AssertionError("Invalid compile/preset request accepted")
    assert parse_control_result("preprocessor_list","compile_catalog 46454154555245 31")=={"definitions":[{"name":"FEATURE","value":"1"}]}
    assert parse_control_result("preset_list","compile_catalog 412e696e69")["presets"]==["A.ini"]
    assert parse_control_result("preprocessor_clear","Temporary definitions cleared")["temporary"]
    generic={"session":sid,"id":1,"op":"profile","target":{"effect":"Example.fx","technique":"ExampleTechnique"},"seconds":5}
    assert validate_job(generic,sid,0)==generic
    assert len(matrix_jobs(generic|{"op":"test_matrix","mode":"profile","cases":[{},{}]}))==2
    for bad in (generic|{"settings":{"Gain":1}},generic|{"target":{"effect":"Example.fx"}},generic|{"target":{"effect":"Bad\nname","technique":"T"}}):
        try:validate_job(bad,sid,0)
        except BridgeError:pass
        else:raise AssertionError("Invalid generic profile accepted")
    metadata=parse_control_result("uniform_metadata","metadata float 1 1 0 1 0.5 ui_min=0 ui_max=2 ui_label=4761696e")
    assert metadata["values"]==[0.5] and metadata["annotations"]=={"ui_min":0,"ui_max":2,"ui_label":"Gain"}
    assert control_command({"op":"uniform_metadata","effect":"A.fx","uniform":"Gain"}).startswith("uniform_metadata ")
    cap={"session":sid,"id":1,"op":"capture","stage":"both","transfer":"preview"}
    assert validate_job(cap,sid,0)==cap
    for bad in (cap|{"path":"C:/test"},cap|{"stage":"bad"},cap|{"reset":1}):
        try:validate_job(bad,sid,0)
        except BridgeError:pass
        else:raise AssertionError("Invalid capture request accepted")
    meta={"width":2,"height":1,"pixel_format":1,"color_space":1}
    native=struct.pack("<II",0xc0000000,0xffffffff)
    hdr=hdrraw_capture(meta,native)
    assert hdr[:24]==struct.pack("<8sIIII",b"HDRRAW1\0",2,1,2,4) and hdr[24:]==native
    png,w,h=capture_preview(meta,native)
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and (w,h)==(2,1)
    live={"taa":True,"ao":True}
    def send_test(key,value):
        if key=="taa" and value==0:return 0
        live[key]=bool(value);return 1
    try:apply_live_transaction(send_test,lambda:dict(live),lambda _:None,lambda:None,{"ao":False,"taa":False})
    except BridgeError:pass
    else:raise AssertionError("Rejected live transaction succeeded")
    assert live=={"taa":True,"ao":True}
    apply_live_transaction(send_test,lambda:dict(live),lambda _:None,lambda:None,{"ao":False})
    assert live["ao"] is False
    quality={"valid_without_overlay":120,"capture_quality":{"stop_reason":"capture ended","last_sample_elapsed_ms":1000,"recorded_settings_changed":False,"missing_technique_submissions":0}}
    validate_capture_quality(quality,1,{"fg_active":False})
    assert quality["capture_quality"]["validated"]
    for delta in ({"stop_reason":"effect reloaded"},{"last_sample_elapsed_ms":100},{"recorded_settings_changed":True},{"missing_technique_submissions":3}):
        bad=quality|{"capture_quality":quality["capture_quality"]|delta}
        try:validate_capture_quality(bad,1,{"fg_active":False})
        except BridgeError:pass
        else:raise AssertionError("Invalid capture accepted")
    j={"session":sid,"id":1,"op":"test","shader_commit":"b"*40,"settings":{"EnableNeuralSharpen":True,"HDRSaturationPercent":120},"seconds":3}
    assert validate_job(j,sid,0)==j
    matrix={"session":sid,"id":2,"op":"test_matrix","shader_commit":"b"*40,"settings":{"Gain":1},"cases":[{"name":"off","settings":{"Gain":0}},{"name":"on","settings":{"Other":2}}],"close_after":True}
    assert validate_job(matrix,sid,1)==matrix
    assert [sub["settings"] for _,sub in matrix_jobs(matrix)]==[{"Gain":0},{"Gain":1,"Other":2}]
    assert all(not sub["close_after"] for _,sub in matrix_jobs(matrix))
    pair_matrix=matrix|{"mode":"compare","rounds":3}
    assert len(matrix_jobs(pair_matrix))==2
    for bad in (matrix|{"cases":[]},matrix|{"cases":[{"config":{"fps":1}}]},matrix|{"cases":[{"shader_commit":"a"*40}]},matrix|{"mode":"compare","rounds":9,"cases":[{}]*6},matrix|{"close_after":1}):
        try:validate_job(bad,sid,1)
        except BridgeError:pass
        else:raise AssertionError("Invalid matrix accepted")
    assert validate_job(j|{"settings":{"EnableHighlightDetailRecovery":2,"CustomUniform":42.5}},sid,0)["settings"]["EnableHighlightDetailRecovery"]==2
    u={"session":sid,"id":1,"op":"uniform_set","effect":"Custom Effect.fx","uniform":"Tint","values":[0.5,1.0,2.0]}
    assert validate_job(u,sid,0)==u
    assert control_command(u).startswith("uniform_set ")
    assert parse_control_result("techniques","catalog 1 1 546573742e6678,466f6f,1")["entries"][0]["technique"]=="Foo"
    for bad in (u|{"values":[float("inf")]},u|{"effect":"bad\nname"},u|{"index":-1},u|{"path":"C:/"}):
        try:validate_job(bad,sid,0)
        except BridgeError:pass
        else:raise AssertionError("Invalid universal control accepted")
    assert validate_job(j|{"close_after":True},sid,0)["close_after"] is True
    assert validate_job(j|{"close_after":False},sid,0)["close_after"] is False
    assert validate_job(j|{"op":"compare","close_after":True},sid,0)["close_after"] is True
    for bad in ({"close_after":1},{"close_after":"true"},{"close_after":None}):
        try:validate_job(j|bad,sid,0)
        except BridgeError:pass
        else:raise AssertionError("Invalid close_after accepted")
    for op in ("status","finish","reload","benchmark_start","benchmark_close"):
        try:validate_job({"session":sid,"id":1,"op":op,"close_after":True},sid,0)
        except BridgeError:pass
        else:raise AssertionError("close_after accepted on non-measurement operation")
    assert validate_job(j,sid,1) is None
    assert validate_job(j,"c"*32,0) is None
    for bad in [{"shader_commit":"../x"}, {"settings":{"Bad Name":1}}, {"settings":{"Other":"3"}}, {"seconds":1000}, {"op":"shell"}, {"path":"C:/"}]:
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
    sample=b'#include "ReShade.fxh"\ntexture TexA { Width=1; }; // TexA\ntexture3D TexB < source="TexA"; > { Width=2; };\ntechnique EOTF_Boost_1D_APL_LUT { pass Main_Boost { RenderTarget=TexA; } }\n'
    isolated,names=candidate_source(sample)
    assert names==["TexA","TexB"] and b"RenderTarget=X36BridgeB_TexA" in isolated
    assert b'// TexA' in isolated and b'source="TexA"' in isolated
    assert b"pass Main_Boost" in isolated and CANDIDATE_TECHNIQUE.encode() in isolated
    auto_header = (b"#define X36_TEXTURE_JOIN_IMPL(name, suffix) name ## suffix\n"
                   b"#define X36_TEXTURE_JOIN(name, suffix) X36_TEXTURE_JOIN_IMPL(name, suffix)\n"
                   b"#define TexA X36_TEXTURE_JOIN(X36_TexA_, __FILE_NAME_HASH__)\n"
                   b"#define TexB X36_TEXTURE_JOIN(X36_TexB_, __FILE_NAME_HASH__)\n")
    auto_sample = auto_header + sample
    assert candidate_source(auto_sample) == (isolated, names)
    for bad in (auto_sample.replace(b"X36_TexB_", b"X36_TexA_"),
                auto_sample.replace(b"#define TexB X36_TEXTURE_JOIN(X36_TexB_, __FILE_NAME_HASH__)\n", b""),
                auto_sample + b"\n#define OTHER(a,b) a ## b\n"):
        try:candidate_source(bad)
        except BridgeError:pass
        else:raise AssertionError("Unsafe automatic texture naming accepted")
    for bad in (sample.replace(b"Width=1",b"pooled=true"),sample.replace(b"ReShade.fxh",b"Other.fxh")):
        try:candidate_source(bad)
        except BridgeError:pass
        else:raise AssertionError("Unsafe pair source accepted")
    pair={"session":sid,"id":2,"op":"compare","shader_commit":"b"*40,"rounds":5}
    assert validate_job(pair,sid,1)==pair
    try:validate_job(pair|{"rounds":4},sid,1)
    except BridgeError:pass
    else:raise AssertionError("Non-bracketed comparison accepted")
    windows=[{"metrics_ms":{k:{"median":v} for k in ("technique_ms","sum_pass_ms","outside_pass_ms")}} for v in (.2,.17,.22)]
    assert abs(comparison_report(windows)["aggregate"]["technique_ms"]["median_saving_ms"]-.04)<1e-9
    assert summarize([1,2,3])["median"]==2
    assert Session.safe_local_reason("Pair candidate schema missing:EnableNeuralSharpen")=="Pair candidate schema missing:EnableNeuralSharpen"
    assert Session.safe_local_reason("Pair candidate schema extra:private_name")=="Pair candidate schema extra:(unrecognized uniform)"
    assert Session.safe_local_reason("Pair candidate readback unavailable")=="Pair candidate readback unavailable"
    assert Session.safe_local_reason("C:/unapproved/local/file")=="Game add-on rejected or failed operation"
    sample="12:00:00:001 [ 1234] | INFO  | unrelated\n12:00:00:002 [ 1234] | ERROR | Failed to compile 'X.fx':\nX.fx(10, 4): error X3000\n12:00:00:003 [ 1234] | WARN  | Successfully compiled 'Y.fx' with warnings:\nwarning X4000\n12:00:00:004 [ 1234] | INFO  | unrelated secret"
    diag=compiler_diagnostics(sample)
    assert "X3000" in diag and "X4000" in diag and "unrelated" not in diag
    runtime_warn="12:00:00:005 [ 1234] | WARN  | Device warning: resources unavailable\n"
    assert log_records(runtime_warn,"reshade")[0][0]=="warning"
    bench=log_records("[D3D12] PSO failure 0x80070057\n[DLSS] initialization failed\n[FG] running\nunrelated text","benchmark")
    assert [level for level,_ in bench]==["error","error","info"]
    assert "private-token" not in redact_diagnostic("token=private-token",(),("private-token",))
    with tempfile.TemporaryDirectory() as td:
        log=Path(td)/"ReShade.log";log.write_bytes(b"old log\n")
        cursor=log_cursor(log)
        with log.open("ab") as out:out.write(b"new issue\n")
        assert read_log_slice(log,cursor)==("new issue\n",False)
        log.write_bytes(b"new file after restart\n")
        assert read_log_slice(log,cursor)==("new file after restart\n",False)
        assert log_candidates([Path(td)])[0]==log
        # New-job diagnostics must exclude historical compiler failures and
        # include current runtime warnings, even if the log is later rotated.
        log.write_text("12:00:00:001 [ 1234] | ERROR | old failure\n",encoding="utf-8")
        previous=log_cursor(log)
        with log.open("a",encoding="utf-8") as out:out.write(runtime_warn)
        records=log_records(read_log_slice(log,previous)[0],"reshade")
        assert len(records)==1 and records[0][0]=="warning" and "old failure" not in records[0][1]
        payload,counts,preview,truncated=diagnostic_payload(records)
        assert counts=={"error":0,"warning":1,"info":0} and not truncated and preview[0]["level"]=="warning"
    assert validate_job({"session":sid,"id":2,"op":"logs"},sid,1)
    cap_job={"session":sid,"id":2,"op":"benchmark_capabilities"}
    assert validate_job(cap_job,sid,1)==cap_job
    manifest={"schema":1,"protocol":"QDOLED_BENCH_CAPABILITIES_V1","application":"QDOLEDShaderBenchHost","options":[{"flag":"--capabilities","available_in_build":True},{"flag":"--future-feature","available_in_build":True}]}
    assert parse_benchmark_manifest(json_bytes(manifest))==manifest
    for bad in (manifest|{"schema":999},manifest|{"options":[]},manifest|{"options":manifest["options"]*2}):
        try:parse_benchmark_manifest(json_bytes(bad))
        except BridgeError:pass
        else:raise AssertionError("Invalid manifest accepted")
    with tempfile.TemporaryDirectory() as td:
        exe=Path(td)/"BenchmarkHost12.exe";exe.write_bytes(b"old executable")
        assert not benchmark_supports_manifest(exe)
        exe.write_bytes(b"x"*(1024*1024-5)+BENCH_CAPABILITIES_MARKER)
        assert benchmark_supports_manifest(exe)
    assert validate_job({"session":sid,"id":2,"op":"reload","shader_commit":"b"*40},sid,1)
    assert validate_job({"session":sid,"id":2,"op":"diagnostics"},sid,1)
    sample='"Game.exe","42","Console","1","1 K"\n"game.EXE","43","Console","1","1 K"\n"OtherGame.exe","99","Console","1","1 K"\n"Game.exe","invalid"'
    assert parse_processes(sample,"Game.exe")==[42,43]
    assert parse_processes(sample,"OtherGame.exe")==[99]
    assert parse_processes("INFO: No tasks are running","Game.exe")==[]
    b={"session":sid,"id":2,"op":"benchmark_start","config":{"framegen":2,"dlss":"quality","fps":60}}
    assert validate_job(b,sid,1)==b
    assert benchmark_argv({"framegen":2,"dlss":"quality","fps":60})==["--framegen","2","--dlss","quality","--fps","60","--no-artifact-stress"]
    assert BENCH_DEFAULTS["fullscreen"] is True
    assert "--fullscreen" in benchmark_argv({"fullscreen":True}) and "--fullscreen" not in benchmark_argv({"fullscreen":False})
    assert "--fullscreen" in benchmark_argv(BENCH_DEFAULTS)
    assert validate_job(b|{"config":{"fullscreen":False}},sid,1)["config"]["fullscreen"] is False
    assert benchmark_argv({"fullscreen":1})[:2]==["--fullscreen","1"]
    raw={"argv":["--future-mode","--rt=next","--fps","5000"]}
    assert benchmark_argv(raw)==raw["argv"]
    assert merge_benchmark_config(BENCH_DEFAULTS,raw)==raw
    assert merge_benchmark_config(raw,{})==raw
    assert merge_benchmark_config(raw,{"fps":999})["fps"]==999
    for bad in ({"argv":["--image=x.png"]},{"argv":["--output","x"]},{"argv":[],"fps":5}):
        try:validate_benchmark_config(bad)
        except BridgeError:pass
        else:raise AssertionError("Unsafe raw argv accepted")
    assert benchmark_decode(0x36000000|1024|16)["camera"]=="static"
    live_sl=benchmark_argv({"dlss":"quality","framegen":2,"paused":True,"patterns":True,"hdr_stats":True,
                            "fixed_scene_step":True,"width":0,"height":0})
    assert all(f in live_sl for f in ("--freeze-animation","--patterns","--hdr-stats","--fixed-scene-step","--width","--height"))
    assert benchmark_decode_features(0,0,0) is None
    f=benchmark_decode_features(0x37000000|1|2|4|16|(2<<8),2293|(960<<16),3440|(1440<<16))
    assert f["render_resolution"]==[2293,960] and f["output_resolution"]==[3440,1440] and f["fg_active"] and f["fg_multiplier"]==2
    assert benchmark_decode_features(0x37000000,0,0)["render_resolution"] is None
    # The host, not the transport, decides whether these workloads are supported.
    for config in ({"framegen":2,"mode":"scrgb"},{"dlss":"quality","mode":"sdr"},
                   {"dlss":"quality","taa":False},{"rt":"future_mode","fps":5000,"width":20000,"framegen":12}):
        assert benchmark_argv(config)
    for bad in ({"exe":"cmd.exe"},{"config":{"path":"C:/"}},
                {"config":{"dlss":"--image"}},{"config":{"fps":float("inf")}},
                {"op":"benchmark_set","config":{"framegen":2}}):
        try:validate_job(b|bad,sid,1)
        except BridgeError:pass
        else:raise AssertionError("Unsafe benchmark request accepted")
    # The final-measurement helper preserves the measured PID and only
    # reports closure after process exit and verified original bytes.
    from types import SimpleNamespace
    with tempfile.TemporaryDirectory() as td:
        shader=Path(td)/"test.fx";shader.write_bytes(b"candidate")
        calls=[]
        owner=SimpleNamespace(child=SimpleNamespace(pid=42),shader=shader,original=b"original")
        owner.benchmark_running=lambda:owner.child is not None
        def close_measurement():
            calls.append("close")
            owner.child=None
            shader.write_bytes(owner.original)
        owner.close_benchmark_and_restore=close_measurement
        assert Session.benchmark_measurement_end(owner,{},True)=={
            "benchmark_pid":42,"benchmark_reused":True,"benchmark_closed":False,"close_after":False}
        assert calls==[] and shader.read_bytes()==b"candidate"
        final=Session.benchmark_measurement_end(owner,{"close_after":True},True)
        assert final=={"benchmark_pid":42,"benchmark_reused":True,"benchmark_closed":True,
                      "close_after":True,"restored_original":True}
        assert calls==["close"] and not owner.benchmark_running()
        owner.child=SimpleNamespace(pid=43)
        owner.close_benchmark_and_restore=lambda:None
        try:Session.benchmark_measurement_end(owner,{"close_after":True},False)
        except BridgeError:pass
        else:raise AssertionError("Unconfirmed benchmark closure reported as successful")
        owner.close_benchmark_and_restore=lambda:setattr(owner,"child",None)
        shader.write_bytes(b"candidate")
        try:Session.benchmark_measurement_end(owner,{"close_after":True},False)
        except BridgeError:pass
        else:raise AssertionError("Unrestored original reported as restored")
    game=SimpleNamespace(benchmark=None,colourspace=None,check_stop=lambda:None)
    try:Session.execute(game,{"op":"test","close_after":True})
    except BridgeError:pass
    else:raise AssertionError("Game close_after accepted")
    # Persistent launch ordering, reuse, standalone dispatch and failure cleanup.
    from types import SimpleNamespace
    events=[]
    prepared=(b"A",b"B",b"isolated",["TexA"])
    running=False
    def launch(j,staged=False):
        nonlocal running
        assert staged
        events.append("launch")
        running=True
        return {"benchmark":{"addon_connected":True}}
    def cleanup():
        nonlocal running
        events.append("cleanup")
        running=False
    fake=SimpleNamespace(benchmark=object(),colourspace=None,child=None,benchmark_config=dict(BENCH_DEFAULTS),
        recovery_reload=False,check_stop=lambda:None,benchmark_running=lambda:running,
        restore_comparison_base=lambda r:events.append(("base",r)),
        stage_pair=lambda j:(events.append("stage"),prepared)[1],
        benchmark_execute=launch,wait_baseline_ready=lambda:events.append("ready"),
        compare=lambda j,p:(events.append("compare"),{"prepared":p})[1],
        prepare_standalone=lambda j,r:(events.append(("test_stage",r)),r)[1],
        execute_job=lambda j,benchmark_test:{"test":benchmark_test},
        close_benchmark_and_restore=cleanup)
    assert Session.execute(fake,{"op":"compare"})["prepared"]==prepared
    assert events==[("base",False),"stage","launch","ready","compare"]
    events.clear()
    assert Session.execute(fake,{"op":"compare"})["prepared"] is None
    assert events==[("base",True),"ready","compare"]
    events.clear()
    assert Session.execute(fake,{"op":"test"})["test"]==(False,True)
    assert events==[("test_stage",True),"ready"]
    events.clear()
    running=False
    assert Session.execute(fake,{"op":"test"})["test"]==(True,False)
    assert events==[("test_stage",False),"launch","ready"]
    events.clear()
    running=False
    def fail_launch(j,staged=False):
        events.append("launch")
        raise BridgeError("test launch failure")
    fake.benchmark_execute=fail_launch
    try:Session.execute(fake,{"op":"compare"})
    except BridgeError:pass
    else:raise AssertionError("Launch failure swallowed")
    assert events==[("base",False),"stage","launch","cleanup"]
    # A matrix starts/stages once, captures all cases, closes once, then uploads.
    matrix_events=[]
    matrix_fake=SimpleNamespace(benchmark=object(),colourspace=None,control_only=False,child=None,
        benchmark_config=dict(BENCH_DEFAULTS),session=sid,check_stop=lambda:None)
    matrix_fake.benchmark_running=lambda:matrix_fake.child is not None
    matrix_fake.prepare_standalone=lambda job,running:(matrix_events.append("stage"),False)[1]
    def matrix_launch(job,staged=False):
        matrix_events.append("launch")
        matrix_fake.child=SimpleNamespace(pid=123)
        return {"benchmark":{"addon_connected":True}}
    matrix_fake.benchmark_execute=matrix_launch
    matrix_fake.wait_baseline_ready=lambda:matrix_events.append("ready")
    def matrix_capture(job,benchmark_test,defer_upload=False):
        assert defer_upload and not job["close_after"]
        matrix_events.append(("capture",benchmark_test))
        return {"metrics_ms":{},"requested_settings":job["settings"],"scene_workload":{"camera":"static"}},b"timing",{}
    matrix_fake.execute_job=matrix_capture
    matrix_fake.benchmark_measurement_end=lambda job,reused:(matrix_events.append("finish"),{"benchmark_pid":123})[1]
    matrix_fake.close_benchmark_and_restore=lambda:matrix_events.append("cleanup")
    matrix_fake.box=SimpleNamespace(upload=lambda *a:(matrix_events.append("upload"),[])[1],
                                    put=lambda *a:matrix_events.append("put"))
    result=Session.test_matrix(matrix_fake,matrix)
    assert len(result["cases"])==2 and matrix_events[:6]==["stage","launch","ready",("capture",(True,False)),("capture",(False,False)),"finish"]
    assert matrix_events.count("launch")==1 and matrix_events.count("finish")==1
    matrix_events.clear()
    def matrix_fail(job,benchmark_test,defer_upload=False):
        raise BridgeError("test failure")
    matrix_fake.execute_job=matrix_fail
    try:Session.test_matrix(matrix_fake,matrix)
    except BridgeError:pass
    else:raise AssertionError("Matrix failure swallowed")
    assert matrix_events==["stage","ready","cleanup"]
    assert validate_job(pair|{"config":{"dlss":"quality","framegen":2}},sid,1)
    try:validate_job(pair|{"config":{"path":"C:/"}},sid,1)
    except BridgeError:pass
    else:raise AssertionError("Unsafe measurement config accepted")
    # Configuration payloads are generic; the native endpoint enforces the local security scope.
    cfg={"session":sid,"id":2,"op":"config_set","section":"GENERAL","key":"PerformanceMode","value":True}
    assert validate_job(cfg,sid,1)==cfg
    assert control_command(cfg)=="config_write 47454e4552414c 506572666f726d616e63654d6f6465 1 31"
    pm={"session":sid,"id":2,"op":"performance_mode_set","enabled":True}
    assert validate_job(pm,sid,1)==pm and control_command(pm)==control_command(cfg)
    assert parse_control_result("config_get","config_values 1 31")=={"found":True,"values":["1"],"value":1}
    assert parse_control_result("config_get","config_missing")["found"] is False
    assert config_elements([True, -3, 1.25, "future enum", ""])==["1","-3","1.25","future enum",""]
    assert parse_control_result("config_set","ReShade config applied and effects reloaded")["effects_reloaded"]
    reload_job={"session":sid,"id":2,"op":"config_reload"}
    assert validate_job(reload_job,sid,1)
    assert control_command(reload_job)=="config_reload"
    assert control_command(validate_job(reload_job|{"clear_cache":False},sid,1))=="config_reload"
    assert control_command(validate_job(reload_job|{"clear_cache":True},sid,1))=="config_reload 1"
    assert parse_control_result("config_reload","ReShade config applied and effects reloaded; native cache cleanup invoked")["cache_cleanup"]=="invoked"
    assert parse_control_result("config_reload","ReShade config applied and effects reloaded; cache disabled")["cache_cleanup"]=="skipped_cache_disabled"
    for flag in (1,0,"true",None,[],{}):
        try:validate_job(reload_job|{"clear_cache":flag},sid,1)
        except BridgeError:pass
        else:raise AssertionError("Invalid cache cleanup flag accepted")
    assert validate_job(cfg|{"key":"FutureSetting","value":[-10,2.5,"future"]},sid,1)
    assert validate_job(cfg|{"value":123456789},sid,1)
    for bad in (cfg|{"value":{}},cfg|{"value":float("inf")},cfg|{"value":"bad\nvalue"},
                cfg|{"section":[]},pm|{"enabled":1}):
        try:validate_job(bad,sid,1)
        except BridgeError:pass
        else:raise AssertionError("Unsafe configuration accepted")
    # Global effects toggle, inline controls, fps op, flexible benchmark parameters and FPS stats.
    ef={"session":sid,"id":2,"op":"effects_set","enabled":False}
    assert validate_job(ef,sid,1)==ef
    assert control_command(ef)=="effects_set 0"
    assert parse_control_result("effects_set","ReShade control applied")=={"applied":True}
    try:validate_job(ef|{"enabled":0},sid,1)
    except BridgeError:pass
    else:raise AssertionError("Non-bool effects_set accepted")
    fps_job={"session":sid,"id":3,"op":"fps","seconds":5,"warmup_ms":1000,
             "effects_enabled":False,
             "techniques":[{"effect":"Other.fx","technique":"TechA","enabled":True}],
             "uniforms":[{"effect":"Other.fx","uniform":"Gain","values":[1.25]}],
             "config":{"rt":"high","fps":0,"sun_scale":1.5,"custom_flag":True,"extra_args":["--future-opt","42"]}}
    assert validate_job(fps_job,sid,2)==fps_job
    argv_flex=benchmark_argv(fps_job["config"])
    assert "--rt" in argv_flex and "high" in argv_flex and "--sun-scale" in argv_flex and "1.5" in argv_flex
    assert "--custom-flag" in argv_flex and "--future-opt" in argv_flex and "42" in argv_flex
    for bad_cfg in ({"extra_args":["--image","C:/x.png"]},{"extra_args":["../evil"]},
                    {"custom":"C:/bad"},{"custom":"--flag"},{"image":"foo.png"},{"done_file":"x"}):
        try:validate_benchmark_config(bad_cfg)
        except BridgeError:pass
        else:raise AssertionError(f"Unsafe flexible benchmark config accepted: {bad_cfg}")
    fake.benchmark_execute=launch
    fake.wait_addon_ready=lambda:events.append("addon_ready")
    events.clear()
    running=False
    assert Session.execute(fake,{"op":"fps"})["test"]==(True,False)
    assert events==[("test_stage",False),"launch","addon_ready"]
    with tempfile.TemporaryDirectory() as td:
        prof=Path(td)/"cap";prof.mkdir()
        (prof/"frames.csv").write_text(
            "frame,read_frame,elapsed_ms,unix_us,previous_present_interval_ms,width,height,marker,overlay_open,status,timestamp_hz,technique_ms,sum_pass_ms,outside_pass_ms,host_epoch,host_frame\n"
            "1,1,10,100,10.0,3440,1440,0,0,ok,10000000,0,0,0,,\n"
            "2,2,30,200,20.0,3440,1440,0,0,ok,10000000,0,0,0,,\n",encoding="utf-8")
        (prof/"passes.csv").write_text("frame,pass_index,pass_name,start_ticks,end_ticks,start_relative_ms,end_relative_ms,pass_ms,gap_before_ms\n",encoding="utf-8")
        (prof/"session.txt").write_bytes(b"Effect: FPS_ONLY\r\nStop reason: capture ended\r\nPresent callbacks without target submission: 7\r\n")
        rep,_,_=profile_report(prof,Path(td))
        assert abs(rep["fps"]["from_mean_interval"]-(1000.0/15.0))<1e-6
        primary=rep["present_callback_metrics"]
        assert rep["fps_primary_metric"]=="present_callback_metrics.rate_hz"
        assert abs(primary["rate_hz"]-2000.0/30.0)<1e-6
        assert primary["interval_count"]==2 and primary["total_interval_ms"]==30
        assert primary["rendered_fps"] is None and primary["displayed_fps"] is None
        assert abs(rep["fps"]["p01_low"]-50.0)<1.0
        assert rep["capture_quality"]["stop_reason"]=="capture ended"
        assert rep["capture_quality"]["missing_technique_submissions"]==7
        validate_capture_quality(rep,.03,{"fg_active":True},fps_only=True)
        # Paired callbacks are common with FG: 0.25/10.75 ms gives about
        # 182 callbacks/s, not the >2000 average reciprocal interval.
        frames_path=prof/"frames.csv"
        original_frames=frames_path.read_text(encoding="utf-8")
        frames_path.write_text(original_frames.replace(",10.0,3440",",0.25,3440").replace(",20.0,3440",",10.75,3440"),encoding="utf-8")
        paired,_,_=profile_report(prof,Path(td))
        assert abs(paired["present_callback_metrics"]["rate_hz"]-2000.0/11.0)<1e-6
        assert abs(paired["present_callback_metrics"]["rate_hz"]-paired["fps"]["from_mean_interval"])<1e-6
        assert paired["fps"]["mean"]>2000
        frames_path.write_text(original_frames.replace(",10.0,3440",",0,3440").replace(",20.0,3440",",0,3440"),encoding="utf-8")
        empty,_,_=profile_report(prof,Path(td))
        assert empty["present_callback_metrics"]=={"rate_hz":None,"interval_count":0,"total_interval_ms":0,"rendered_fps":None,"displayed_fps":None}
        assert empty["fps"] is None
        frames_path.write_text(original_frames,encoding="utf-8")
        (prof/"session.txt").write_bytes(b"Stop reason: effect reloaded\r\nPresent callbacks without target submission: 0\r\n")
        failed,_,_=profile_report(prof,Path(td))
        try:validate_capture_quality(failed,.03,{"fg_active":True},fps_only=True)
        except BridgeError as exc:assert "effect reloaded" in str(exc)
        else:raise AssertionError("Premature capture accepted")
    # Invalid timestamps, incomplete drains and overlay-contaminated samples
    # must remain fatal; report the exact reason without leaking local paths.
    require_valid_profile_samples({"valid_without_overlay":2,"submitted":2,"statuses":{"ok":2}})
    for status in ("query_not_ready","query_identity_mismatch","invalid_timestamps","duplicate_technique","drain_incomplete"):
        try:require_valid_profile_samples({"valid_without_overlay":2,"submitted":3,"statuses":{"ok":2,status:1}})
        except BridgeError as exc:assert "valid 2/3" in str(exc) and status+"=1" in str(exc)
        else:raise AssertionError("Invalid GPU sample accepted")
    try:require_valid_profile_samples({"valid_without_overlay":1,"submitted":2,"statuses":{"ok":2}},"Comparison window")
    except BridgeError as exc:assert "overlay_excluded=1" in str(exc)
    else:raise AssertionError("Overlay sample accepted")
    try:require_valid_profile_samples({"valid_without_overlay":0,"submitted":0,"statuses":{}})
    except BridgeError as exc:assert "no rows" in str(exc)
    else:raise AssertionError("Empty profile accepted")
    print("Bridge self-test passed")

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
    if sys.argv[1:]==["--bridge-build"]:
        print(json.dumps({"run":bridge_update.RUN,"commit":bridge_update.REVISION,"handoff":1}))
        return
    if sys.argv[1:2]==["--supervise"]:
        if os.name!="nt" or not getattr(sys,"frozen",False):raise BridgeError("Use the packaged Windows launcher")
        return bridge_update.supervise(sys.argv[2:],atomic_write,check_local,SessionGuard)
    parser=argparse.ArgumentParser(description="Manual ReShade runtime control and X36 profiling bridge")
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--describe-protocol",action="store_true",help="Print machine-readable job schemas and exit")
    parser.add_argument("--control-only",action="store_true",help="Control any loaded ReShade effect without a local X36 shader file")
    parser.add_argument("--colourspace",action="store_true",help="Authorize local ColourSpace Servant HDR measurements")
    parser.add_argument("--colourspace-port",type=int,default=20102)
    parser.add_argument("--colourspace-connect-first",action="store_true",help="Connect to Servant before manually starting DogeGen; keep socket for session")
    parser.add_argument("--colourspace-auto-restart",action="store_true",help="Authorize one automatic safe Servant reconnect after failed batch and remote colourspace_restart")
    parser.add_argument("--colourspace-init-scratch",action="store_true",help="Locally authorize init profile once on a disposable scratch profile; may reset profile")
    parser.add_argument("--colourspace-cal-window",action="store_true",help="Opt in to calWindow on/off")
    parser.add_argument("--colourspace-quoted-xml",action="store_true",help="Use quoted XML version attribute instead of vendor sample syntax")
    parser.add_argument("--colourspace-max-patch-nits",type=float,default=1500)
    parser.add_argument("--colourspace-max-bg-nits",type=float,default=400)
    parser.add_argument("--colourspace-max-area",type=float,default=100)
    parser.add_argument("--colourspace-max-patches",type=int,default=32)
    parser.add_argument("--repo",help="Dedicated private GitHub mailbox (mspeedo/name)")
    target=parser.add_mutually_exclusive_group()
    target.add_argument("--game",help="Exact running Windows executable name, e.g. Game.exe")
    target.add_argument("--pid",type=int,help="Explicit running game process ID")
    target.add_argument("--benchmark",type=Path,help="Locally authorized BenchmarkHost12.exe or BenchmarkHost.exe; start stopped")
    parser.add_argument("--wait-game",type=int,default=0,metavar="SECONDS",help="Wait up to this many seconds for --game (0-300)")
    parser.add_argument("--minutes",type=int,help="Session duration, 1-60 minutes, or 0 for no overall expiry (default 20)")
    parser.add_argument("--log",type=Path,help="Local ReShade log path; auto-detected if omitted")
    parser.add_argument("--deploy",action="store_true",help="Allow verified mspeedo builds in benchmark mode")
    parser.add_argument("--proxy",choices=["dxgi.dll","d3d12.dll","ReShade64.dll"],default="dxgi.dll")
    parser.add_argument("--actions-token-file",type=Path,help="Local token with Actions read on build repositories")
    parser.add_argument("--token-file",type=Path,help="Local file containing mailbox-only GitHub token; otherwise X36_BRIDGE_TOKEN or prompt")
    parser.add_argument("--yes",action="store_true",help="Authorize this manually launched session without interactive prompts")
    parser.add_argument("--recover-original",action="store_true",help="Explicitly restore a previous unverified original backup before starting")
    args=parser.parse_args()
    if args.self_test:
        self_test();return
    if args.describe_protocol:
        print(json.dumps(operation_manifest(),indent=2));return
    if os.name!="nt":raise BridgeError("Windows only")
    if args.control_only and (args.benchmark or args.colourspace or args.recover_original):raise BridgeError("Control-only is for a locally running game or PID, without shader replacement")
    if args.colourspace and args.benchmark:raise BridgeError("ColourSpace mode requires a locally running pattern generator, not the benchmark")
    if args.colourspace_connect_first and not (args.colourspace and args.game and args.yes):raise BridgeError("Connect-first requires --colourspace --game and --yes")
    if args.colourspace_auto_restart and not args.colourspace_connect_first:raise BridgeError("ColourSpace auto-restart requires --colourspace-connect-first")
    if args.colourspace_init_scratch and not args.colourspace_connect_first:raise BridgeError("Scratch initialization requires --colourspace-connect-first")
    if args.colourspace_cal_window and not args.colourspace:raise BridgeError("Calibration window requires --colourspace")
    if args.colourspace:
        colourspace_measure.number(args.colourspace_port,1,65535)
        colourspace_measure.number(args.colourspace_max_patch_nits,1,10000)
        colourspace_measure.number(args.colourspace_max_bg_nits,1,10000)
        colourspace_measure.number(args.colourspace_max_area,.1,100)
        colourspace_measure.number(args.colourspace_max_patches,1,64)
        print("ColourSpace: use a scratch profiling window with a connected probe, Servant mode and a full-screen PQ FULL 10-bit DogeGen. Configure settling delay in ColourSpace. Measurements are appended; no remote profile erasure.")
        print("Measurement jobs may temporarily disable X36 or replace it with a commit from the shader repository. Input limits do not guarantee post-shader luminance limits.")
    if not 0<=args.wait_game<=300:raise BridgeError("Wait must be 0-300 seconds")
    if args.wait_game and not args.game:raise BridgeError("--wait-game requires --game")
    folder=Path(sys.executable if getattr(sys,"frozen",False) else __file__).absolute().parent
    shader=None if args.control_only else check_local(folder/SHADER)
    if shader is not None and not shader.is_file():
        raise BridgeError("Place the bridge beside EOTF_Boost_X36.fx")
    benchmark=None
    if args.benchmark:
        benchmark=check_local(args.benchmark.expanduser().absolute())
        if benchmark.name.casefold() not in ("benchmarkhost12.exe","benchmarkhost.exe") or not benchmark.is_file():
            raise BridgeError("Select the installed BenchmarkHost12.exe or BenchmarkHost.exe locally")
    print("ReShade Bridge: mailbox can discover, toggle and configure loaded techniques, editable uniforms and supported persistent runtime settings.")
    if not args.control_only:print("X36 profiling mode also permits controlled replacement of the canonical X36 shader.")
    if benchmark:print("Benchmark mode: mailbox can launch, configure and close only the locally selected benchmark.")
    print("Private mailbox receives requested ReShade control metadata, profile timing data and compiler diagnostics. No screen captures, arbitrary files or shell access.")
    if args.deploy:
        if not benchmark:raise BridgeError("--deploy requires benchmark mode")
        print("Deployment authorized: verified mspeedo artifacts can replace the selected host, proxy, add-ons and shaders and run in the benchmark.")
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
    preconnected=None
    if args.colourspace_connect_first:
        preconnected=colourspace_measure.Servant(args.colourspace_port,time.monotonic()+600,lambda:None,args.colourspace_quoted_xml)
        preconnected.connect()
        print("ColourSpace connected. Start DogeGen now, connect the generator and fullscreen it. Keep all effects disabled.",flush=True)
        input("Press Enter after DogeGen is connected and ready (Ctrl+C to cancel): ")
        if args.colourspace_init_scratch:
            if input("This can reset the current ColourSpace profile. Type INIT to authorize only a disposable scratch profile: ").strip()!="INIT":
                preconnected.close();return
            preconnected.send("command",command="init profile")
    if benchmark is not None:
        pid=0
    elif args.pid is not None:
        pid=args.pid
    elif args.game:
        print("Looking for game:",args.game,flush=True)
        pid=find_game(args.game,args.wait_game)
        print("Selected game PID:",pid,flush=True)
    else:
        if args.yes:raise BridgeError("--yes requires --game or --pid")
        pid=int(input("Game process ID (Task Manager > Details): ").strip())
    minutes=args.minutes if args.minutes is not None else (20 if args.yes else int(input("Session minutes (0 = unlimited, 1-60, default 20): ").strip() or "20"))
    if not 0<=minutes<=60 or not (pid==0 if benchmark is not None else 1<=pid<=0xffffffff):
        raise BridgeError("Invalid session settings")
    log_explicit=args.log is not None
    image=benchmark if benchmark else process_image_path(pid)
    detected=log_candidates([image.parent]) if image is not None else []
    log=check_local(args.log.expanduser().absolute()) if args.log else (detected[0] if detected else (check_local(benchmark.parent/"ReShade.log") if benchmark else (discover_log(shader) if shader is not None else None)))
    if not args.yes and args.log is None:
        chosen=input("ReShade log path (Enter = "+(str(log) if log else "no log") + "): ").strip().strip('"')
        if chosen:
            log=check_local(Path(chosen).expanduser().absolute());log_explicit=True
    print("ReShade errors/warnings and selected benchmark diagnostic records will be sent to the private mailbox, with best-effort redaction.")
    if minutes==0:
        print("Unlimited session authorized locally: no overall expiry. Press Q or Ctrl+C to stop; short add-on lease and operation timeouts remain active.",flush=True)
    if not args.yes and input("Type START to authorize this manually controlled session: ").strip().casefold()!="start":
        return
    box=Mailbox(repo,token)
    session=Session(box,shader,pid,minutes,log,args.recover_original,benchmark,log_explicit)
    if args.deploy:
        session.installer=deploy.Installer(benchmark,shader,args.proxy,check_local,atomic_write)
        session.actions_token=bounded_read(args.actions_token_file.expanduser().absolute(),8192).decode("utf-8-sig").strip() if args.actions_token_file else os.environ.get("X36_ACTIONS_TOKEN","").strip() or token
    update_dir=os.environ.pop("X36_UPDATE_ROOT","")
    handoff=os.environ.pop("X36_HANDOFF","")
    if args.deploy and args.yes and update_dir and getattr(sys,"frozen",False):
        session.update_root=check_local(Path(update_dir).absolute())
        if handoff:
            previous=json.loads(handoff)
            if previous["state"]=="updated" and (previous["run"]!=bridge_update.RUN or previous["commit"]!=bridge_update.REVISION):
                raise BridgeError("Bridge version mismatch")
            if previous["end"] is not None:
                session.end=min(session.end,previous["end"])
                session.expiry=previous["expiry"]
                session.check_stop()
            session.update_info={k:previous[k] for k in ("state","previous_session","config")}
    if args.colourspace:
        session.colourspace={"port":args.colourspace_port,"max_patch_nits":args.colourspace_max_patch_nits,
                             "max_bg_nits":args.colourspace_max_bg_nits,"max_area":args.colourspace_max_area,
                             "max_patches":args.colourspace_max_patches,"quoted_xml":args.colourspace_quoted_xml,
                             "connect_first":args.colourspace_connect_first,"cal_window":args.colourspace_cal_window,
                             "scratch_init":args.colourspace_init_scratch,"auto_restart":args.colourspace_auto_restart}
        session.colourspace_client=preconnected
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
        proceed=session.update_after_close and not session.stop_event.is_set()
        try:session.close()
        finally:
            if preconnected:preconnected.close()
            session.stop_event.set()
            keys.join(timeout=1)
            for sig,handler in old_handlers.items():signal.signal(sig,handler)

    if proceed and session.cleanup_ok and not session.benchmark_running() and time.monotonic()<session.end:
        return bridge_update.EXIT_UPDATE

if __name__=="__main__":
    exit_code=0
    try: exit_code=main() or 0
    except Exception as e:
        print("Bridge error:",str(e))
        exit_code=1
    except KeyboardInterrupt:
        exit_code=130
    if getattr(sys,"frozen",False) and "--self-test" not in sys.argv and "--bridge-build" not in sys.argv and "--describe-protocol" not in sys.argv and "--yes" not in sys.argv:
        input("Press Enter to close.")
    raise SystemExit(exit_code)
