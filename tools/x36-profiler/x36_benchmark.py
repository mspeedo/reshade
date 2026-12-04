"""Pure, bounded statistical analysis for X36 bridge captures.
Primary decisions use unfiltered medians. Filtering is descriptive, not a way
to discard regressions. Repeated runs, not individual frames, are evidence.
"""
import math
import statistics

MIN_SAMPLES = 120
MIN_GAIN_MS = 0.001
DRIFT_LIMIT = 0.01

def percentile(values, p):
    s = sorted(values)
    i = (len(s)-1)*p
    j = int(i)
    return s[j]+(s[min(j+1,len(s)-1)]-s[j])*(i-j)

def describe(values):
    v = sorted(x for x in values if math.isfinite(x))
    if not v:
        return None
    n = len(v)
    trim = int(n*.1)
    med = statistics.median(v)
    return dict(n=n, mean=statistics.mean(v), median=med,
                trimmed_mean_10pct=statistics.mean(v[trim:n-trim]),
                mad=statistics.median(abs(x-med) for x in v),
                p95=percentile(v,.95), p99=percentile(v,.99),
                min=v[0], max=v[-1])

def capture_metrics(rows, by_frame, names):
    """Only finite, nonnegative timing data from complete valid frames."""
    def num(value):
        try:
            v = float(value)
            return v if math.isfinite(v) and v >= 0 else None
        except (ValueError,TypeError):
            return None
    data = []
    for r in rows:
        t = num(r.get("technique_ms"))
        if t is None:
            continue
        p = by_frame[r["frame"]]
        values = {k:num(r.get(k)) for k in ("technique_ms","sum_pass_ms","outside_pass_ms")}
        values.update({"pass:"+n:num(p.get(n,{}).get("pass_ms")) for n in names})
        data.append(values)
    return data

def metric_stats(data, cutoff=None):
    if cutoff is not None:
        data = [r for r in data if r["technique_ms"] <= cutoff]
    keys = sorted({k for r in data for k in r})
    return {k:describe([r[k] for r in data if r.get(k) is not None]) for k in keys}

def spike_contributors(data, controls, cutoff):
    """Dominant excess timestamp component, not a FrameGen identity claim."""
    medians={k:v["median"] for k,v in controls.items() if v and (k.startswith("pass:") or k=="outside_pass_ms")}
    counts={}
    for row in data:
        if row["technique_ms"]<=cutoff:continue
        excess={k:row[k]-v for k,v in medians.items() if row.get(k) is not None}
        dominant=max(excess,key=excess.get) if excess else "unattributed"
        if not excess or excess[dominant]<=0:dominant="unattributed"
        counts[dominant]=counts.get(dominant,0)+1
    return counts

def block_medians(data,key):
    # Contiguous blocks expose within-capture variation without treating
    # thousands of correlated GPU frames as independent experiments.
    n=len(data)
    if n<MIN_SAMPLES:return None
    blocks=[]
    for i in range(8):
        v=[r[key] for r in data[n*i//8:n*(i+1)//8] if r.get(key) is not None]
        if v:blocks.append(statistics.median(v))
    return describe(blocks)

def compare(a, b, c, target="technique_ms"):
    """A/B/A comparison with a common baseline-derived spike cutoff."""
    raw = [metric_stats(x["data"]) for x in (a,b,c)]
    totals = [m.get("technique_ms") for m in raw]
    target_stats = [m.get(target) for m in raw]
    result = {"target":target,"raw":raw,"decision":"inconclusive"}
    if any(v is None or v["n"] < MIN_SAMPLES for v in totals+target_stats):
        result["reason"]="insufficient_samples_or_missing_metric"
        return result
    ta,tb,tc = [v["median"] for v in totals]
    ma,mb,mc = [v["median"] for v in target_stats]
    base = (ma+mc)/2
    total_base = (ta+tc)/2
    if base <= 0 or total_base <= 0:
        result["reason"]="zero_baseline"
        return result
    # Threshold based on the pooled controls only, never on candidate timing.
    pool = [r["technique_ms"] for x in (a,c) for r in x["data"]]
    median = statistics.median(pool)
    mad = statistics.median(abs(x-median) for x in pool)
    cutoff = median + max(.060, 8*mad)
    result.update(baseline_drift_pct=abs(ta-tc)/total_base*100,
                  target_drift_pct=abs(ma-mc)/base*100,
                  gain_ms=base-mb, gain_pct=(base-mb)/base*100,
                  total_gain_ms=total_base-tb, total_gain_pct=(total_base-tb)/total_base*100,
                  spike_cutoff_ms=cutoff,
                  filtered=[metric_stats(x["data"],cutoff) for x in (a,b,c)],
                  spike_counts=[sum(r["technique_ms"]>cutoff for r in x["data"]) for x in (a,b,c)],
                  spike_contributors=[spike_contributors(x["data"],metric_stats(a["data"]+c["data"]),cutoff) for x in (a,b,c)],
                  target_block_medians=[block_medians(x["data"],target) for x in (a,b,c)])
    signatures = [x["signature"] for x in (a,b,c)]
    if not all(x["stable"] for x in (a,b,c)) or signatures[0]!=signatures[1] or signatures[1]!=signatures[2]:
        result["reason"]="settings_or_capture_context_changed"
    elif abs(ta-tc)/total_base > DRIFT_LIMIT or abs(ma-mc)>max(MIN_GAIN_MS,base*DRIFT_LIMIT):
        result["reason"]="baseline_drift"
    elif mb <= min(ma,mc)-MIN_GAIN_MS and tb <= total_base*(1+DRIFT_LIMIT):
        result["decision"]="promising"
        result["reason"]="beats_both_controls"
    elif mb >= max(ma,mc)+MIN_GAIN_MS or tb > total_base*(1+DRIFT_LIMIT):
        result["decision"]="regression"
        result["reason"]="slower_than_controls"
    else:
        result["decision"]="no_measurable_gain"
        result["reason"]="within_noise_or_measurement_floor"
    return result

def self_test():
    def run(t, p=None, signature="same", stable=True):
        return {"data":[{"technique_ms":t,"pass:Main_Boost":p if p is not None else t} for _ in range(150)],
                "signature":signature,"stable":stable}
    a=run(.24,.12); b=run(.235,.116); c=run(.24,.12)
    assert compare(a,b,c,"pass:Main_Boost")["decision"]=="promising"
    assert compare(a,run(.26,.116),c,"pass:Main_Boost")["decision"]=="regression"
    assert compare(a,b,run(.25,.12))["reason"]=="baseline_drift"
    assert compare(a,run(.235,.116,"different"),c)["reason"]=="settings_or_capture_context_changed"
    assert compare(a,a,a)["decision"]=="no_measurable_gain"
    b["data"] += [{"technique_ms":.8,"pass:Main_Boost":.6}]*20
    r=compare(a,b,c)
    assert r["spike_counts"]==[0,20,0] and r["filtered"][1]["technique_ms"]["n"]==150
    assert describe([1,2,3])["median"]==2
