#!/usr/bin/env python3
"""Analyze X36 profiler CSVs without external dependencies."""
import argparse
import csv
import math
import statistics
from collections import defaultdict, Counter
from pathlib import Path

def percentile(values, p):
    s = sorted(values)
    i = (len(s)-1)*p
    lo = int(i)
    hi = min(lo+1, len(s)-1)
    return s[lo]+(s[hi]-s[lo])*(i-lo)

def stats(values):
    return f"mean={statistics.mean(values):.4f} median={statistics.median(values):.4f} p95={percentile(values,.95):.4f} p99={percentile(values,.99):.4f} max={max(values):.4f} ms"

def corr(a,b):
    if len(a)<3 or not any(x!=a[0] for x in a) or not any(x!=b[0] for x in b):
        return "n/a"
    return f"{statistics.correlation(a,b):+.3f}"

def analyze(folder, include_overlay=False, settle_ms=250):
    with (folder/"frames.csv").open(newline="", encoding="utf-8-sig") as f:
        frames=list(csv.DictReader(f))
    with (folder/"passes.csv").open(newline="", encoding="utf-8-sig") as f:
        passes=list(csv.DictReader(f))
    print("Frame status:", dict(Counter(x["status"] for x in frames)))
    by_frame=defaultdict(dict)
    for p in passes:
        by_frame[p["frame"]][p["pass_name"]]=float(p["pass_ms"])
    keys=("EnableEOTFBoost","EnableHighlightDetailRecovery","EnableNeuralSharpen","NeuralSharpenIntensity",
          "NeuralSharpenMotionBoost","HDRSaturationPercent","EnableColorPreservingBoostMode",
          "APLMeasurementRate","APLInputMode","BoostRollOff","BoostRollOffShape","MaxAPLBoostStrength",
          "CompensationFreezeAPLPercent","TransitionSpeed","TransitionFallScale","APLReferenceWhiteNits",
          "SIGNAL_REFERENCE_NITS","EnablePQHDRLUT","ShowOSD","ShowAPLGraph")
    groups=defaultdict(list)
    excluded=Counter()
    previous=None
    settle_until=-math.inf
    for row in frames:
        config=tuple(row.get(k,"") for k in keys)
        elapsed=float(row["elapsed_ms"])
        # Exclude the overlay and transient frames immediately after a setting
        # change (including closing the overlay). Keep raw rows untouched.
        overlay=row.get("overlay_open","0")=="1"
        state=(config,overlay)
        if previous is not None and previous!=state:
            settle_until=elapsed+settle_ms
        previous=state
        if row["status"]!="ok": continue
        if overlay and not include_overlay:
            excluded["overlay"]+=1
        elif elapsed<settle_until:
            excluded["settling"]+=1
        else:
            groups[config].append(row)
    print("Excluded valid frames:",dict(excluded))
    for config,rows in groups.items():
        print(f"\n{len(rows)} frames | "+", ".join(f"{k}={v}" for k,v in zip(keys,config) if v!=""))
        for k in ("technique_ms","sum_pass_ms","outside_pass_ms","previous_present_interval_ms"):
            vs=[float(r[k]) for r in rows if r.get(k)]
            if vs: print(f"{k:34} {stats(vs)}")
        names=sorted({n for r in rows for n in by_frame[r["frame"]]})
        for name in names:
            vs=[by_frame[r["frame"]][name] for r in rows if name in by_frame[r["frame"]]]
            print(f"{name:42} {stats(vs)}")
        h="HL_Extract_And_Bilateral_H"; m="Main_Boost"
        paired=[(by_frame[r["frame"]][h],by_frame[r["frame"]][m]) for r in rows
                if h in by_frame[r["frame"]] and m in by_frame[r["frame"]]]
        if paired:
            a,b=zip(*paired)
            print("HL H vs Main correlation:",corr(a,b))
            print("HL H + Main: ",stats([x+y for x,y in paired]))
    # Match settings exactly except sharpening toggle, so accidental changes do not become A/B results.
    sharp=keys.index("EnableNeuralSharpen")
    for config,off in groups.items():
        if config[sharp] not in ("0","0.000000000"): continue
        matching=list(config);matching[sharp]="1.000000000" if "." in config[sharp] else "1"
        on=groups.get(tuple(matching))
        if not on: continue
        print(f"\nMatched sharpening A/B ({len(off)} off, {len(on)} on; unpaired live frames):")
        def mean(rs,k): return statistics.mean(float(r[k]) for r in rs)
        print(f"Technique mean delta: {mean(on,'technique_ms')-mean(off,'technique_ms'):+.4f} ms")
        for name in sorted(set.intersection(*(set(by_frame[r["frame"]]) for r in off+on))):
            a=statistics.mean(by_frame[r["frame"]][name] for r in off)
            b=statistics.mean(by_frame[r["frame"]][name] for r in on)
            print(f"{name:42} {a:.4f} -> {b:.4f} ({b-a:+.4f} ms)")
    print("\nCorrelation and A/B deltas are observational, not proof of GPU resource contention.")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("folder",nargs="?",type=Path)
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--include-overlay",action="store_true")
    p.add_argument("--settle-ms",type=float,default=250)
    args=p.parse_args()
    if args.self_test:
        assert percentile([0,1,2],.95)==1.9
        assert corr([1,2,3],[3,2,1])=="-1.000"
        print("Analyzer self-test passed.")
    elif args.folder:
        analyze(args.folder,args.include_overlay,max(0,args.settle_ms))
    else:
        p.error("provide a capture directory")
