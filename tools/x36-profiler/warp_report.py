"""Frame Warp benchmark metrics. No screenshots or credentials in reports."""
import math
import statistics
import struct

CAMERAS=['warp-mouse','warp-spin','warp-snap','warp-reverse','warp-walk']

def samples(data,cols):
    result=[]
    for line in data.splitlines():
        row=list(map(float,line.split(b',')))
        if len(row)!=cols or not all(map(math.isfinite,row)):
            raise ValueError('Invalid timing row')
        result.append(row)
    return result

def timing(host,events,start,end,enabled,fg,cam,height,summary):
    frames=[r for r in samples(host,4) if start<r[0]<=end]
    if len(frames)<8 or any(r[3]!=int(fg>1) or r[2]<=0 for r in frames):
        raise ValueError('Missing host frames or wrong FG state')
    if any(b[0]!=a[0]+1 for a,b in zip(frames,frames[1:])):
        raise ValueError('Host sequence interrupted')
    dt=[r[2] for r in frames]
    rows=[r for r in samples(events,13) if frames[0][0]<=r[1]<=frames[-1][0]]
    if any(r[2]!=CAMERAS.index(cam)+1 or r[7]<0 for r in rows):
        raise ValueError('Invalid camera or timer')
    if not enabled and rows:raise ValueError('Unexpected active Frame Warp')
    report={'host_ms':summary(dt),'host_fps':1000/statistics.mean(dt)}
    med=statistics.median(dt)
    report['host_intervals_over_1_5x_median']=sum(v>1.5*med for v in dt)
    if not enabled:return report
    if not any(r[4] for r in rows):raise ValueError('No confirmed warps')
    if fg>1 and not any(r[3] and r[4] for r in rows):raise ValueError('No generated frame warps')
    report['logged_submissions']=len(rows)
    report['unwarped_submissions']=sum(not r[4] for r in rows)
    report['sequence_gaps']=sum(max(0,b[0]-a[0]-1) for a,b in zip(rows,rows[1:]))
    report['submission_interval_ms']=summary([b[5]-a[5] for a,b in zip(rows,rows[1:]) if b[0]==a[0]+1])
    for generated,k in enumerate(['real','generated']):
        use=[r for r in rows if r[3]==generated and r[4]]
        if not use:continue
        report[k]={label:summary([r[i] for r in use]) for i,label in
                   [(6,'cpu_record_ms'),(7,'gpu_ms'),(8,'target_lead_ms'),(9,'submitted_yaw_deg')]}
        errors=[abs(r[10]) for r in use if r[11]]
        if errors:
            report[k]['submission_error_deg']=summary(errors)
            report[k]['center_error_px']=summary([height*.5*math.tan(math.radians(e))/math.tan(.5) for e in errors if e<89])
    return report

def compare(probe,ref,check):
    w,h,m,f=struct.unpack_from('<4I',probe)
    if (m,f)!=(6,120) or struct.unpack_from('<4I',ref)!=(w,h,7,120) or not 1<=w*h<=16777216:
        raise ValueError('Unmatched capture')
    n=w*h
    if len(probe)!=16+8*n or len(ref)!=16+4*n:raise ValueError('Incomplete pair')
    a=memoryview(probe)[16:].cast('I')
    b=memoryview(ref)[16:].cast('I')
    totals=[[0]*6 for _ in range(3)]
    def error(x,y):
        return abs((x&1023)-(y&1023))+abs(((x>>10)&1023)-((y>>10)&1023))+abs(((x>>20)&1023)-((y>>20)&1023))
    for y in range(h):
        if y%32==0:check()
        for x in range(w):
            i=y*w+x
            before,after=error(a[i],b[i]),error(a[i+n],b[i])
            t=totals[0 if x<w*.05 else 2 if x>=w*.95 else 1]
            t[0]+=1;t[1]+=before;t[2]+=after;t[3]+=after>before;t[4]+=after>=3*32;t[5]+=error(a[i],a[i+n])>0
    totals.append(list(map(sum,zip(*totals))))
    if not totals[-1][5] or not totals[-1][1]:raise ValueError('Warp or reference did not change RGB')
    return {k:dict(pixels=count,before_mae=b0/(count*3),after_mae=b1/(count*3),
                   worse_fraction=worse/count,large_error_fraction=large/count,changed_fraction=changed/count)
            for k,(count,b0,b1,worse,large,changed) in zip(['left_5pct','center','right_5pct','full'],totals) if count}
