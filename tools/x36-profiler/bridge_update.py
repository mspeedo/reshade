"""One fixed update channel. No user-supplied URLs, branches or executable names."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import deploy
from deploy import require, digest

try:
    from bridge_build import RUN, REVISION
except ImportError:
    RUN,REVISION=0,'source'

CHANNEL='feat/bridge-deploy'
WORKFLOW='x36-colourspace.yml'
ARTIFACT='X36-Deploy-Bridge-win64'
EXE='X36Bridge.exe'
EXIT_UPDATE=62

def latest(token,check):
    def api(suffix):
        url='https://api.github.com/repos/mspeedo/reshade/actions/'+suffix
        return json.loads(deploy.read_url(url,token,8*1024**2,check))
    runs=api('workflows/'+WORKFLOW+'/runs?branch=feat%2Fbridge-deploy&event=push&status=success&per_page=5')
    candidates=[r for r in runs['workflow_runs'] if
        r['head_branch']==CHANNEL and r['path']=='.github/workflows/'+WORKFLOW and
        r['actor']['login'].lower()=='mspeedo' and r['triggering_actor']['login'].lower()=='mspeedo'
        and r['event']=='push' and r['conclusion']=='success']
    require(candidates,'No successful trusted bridge build')
    r=max(candidates,key=lambda x:x['run_number'])
    return r,api

def fetch(run,api,token,check):
    matches=[a for a in api('runs/%d/artifacts'%run['id'])['artifacts']
             if a['name']==ARTIFACT and not a['expired'] and a['workflow_run']['id']==run['id']]
    require(len(matches)==1,'Bridge artifact missing, expired or ambiguous')
    job=dict(repo='reshade',artifact=matches[0]['id'],commit=run['head_sha'],files=[EXE])
    # Deliberately separate from deploy.validate, which rejects controller files.
    return deploy.artifact_files(job,token,check)[EXE]

def stage(session,job,write):
    run,api=latest(session.actions_token,session.check_stop)
    rev=run['head_sha']
    require(job.get('commit',rev)==rev,'Latest successful build differs from requested commit')
    info={'status':'ok','commit':rev,'run_number':run['run_number'],'run_id':run['id']}
    if run['run_number']<=RUN:
        return info|{'update':'already_current'}
    image=fetch(run,api,session.actions_token,session.check_stop)
    require(image.startswith(b'MZ'),'Invalid controller package')
    session.check_stop()
    root=session.update_root
    write(root/'candidate.bin',image)
    handoff={'sha256':digest(image),'commit':rev,'run':run['run_number'],
             'end':None if session.expiry is None else session.end,
             'expiry':session.expiry,'previous_session':session.session,
             'config':session.benchmark_config if session.benchmark_running() else None}
    write(root/'request.json',json.dumps(handoff,allow_nan=False).encode())
    return info|{'update':'staged','benchmark_resume':handoff['config'] is not None}

def clean_env():
    env=dict(os.environ)
    env['PYINSTALLER_RESET_ENVIRONMENT']='1'
    for k in ('X36_UPDATE_ROOT','X36_HANDOFF'):
        env.pop(k,None)
    return env

def probe(exe,handoff):
    env={k:v for k,v in clean_env().items() if k.upper() not in
         ('X36_BRIDGE_TOKEN','X36_ACTIONS_TOKEN','GH_TOKEN','GITHUB_TOKEN')}
    def run(flag):
        return subprocess.check_output([str(exe),flag],env=env,timeout=90,stderr=subprocess.STDOUT)
    meta=json.loads(run('--bridge-build'))
    require(meta=={'run':handoff['run'],'commit':handoff['commit'],'handoff':1},'Wrong bridge build')
    run('--self-test')

def restore(exe,backup,marker,write):
    old=backup.read_bytes()
    meta=json.loads(marker.read_bytes())
    require(digest(old)==meta['old'] and digest(exe.read_bytes()) in (meta['old'],meta['new']),
            'Bridge changed locally. Inspect backup before continuing')
    write(exe,old)
    marker.unlink()

def activate(exe,backup,marker,root,write,launch,test=probe):
    handoff=json.loads((root/'request.json').read_bytes())
    image=(root/'candidate.bin').read_bytes()
    require(digest(image)==handoff['sha256'],'Staged bridge changed')
    old=exe.read_bytes()
    write(backup,old)
    write(marker,json.dumps({'old':digest(old),'new':digest(image)}).encode())
    try:
        write(exe,image)
        require(digest(exe.read_bytes())==handoff['sha256'],'Bridge write failed')
        test(exe,handoff)
        result=launch(handoff,'updated')
        if result is not None:
            marker.unlink(missing_ok=True)
            return result
    except (OSError,ValueError,subprocess.SubprocessError) as e:
        print('Bridge update failed:',type(e).__name__,flush=True)
    restore(exe,backup,marker,write)
    print('Previous bridge restored.',flush=True)
    return launch(handoff,'rolled_back')

def supervise(args,write,local,guard_class):
    import ctypes
    import tempfile
    import signal
    if '--token-file' not in args and not os.environ.get('X36_BRIDGE_TOKEN'):
        import getpass
        token=getpass.getpass('Private mailbox token: ').strip()
        require(bool(token),'Mailbox token required')
        os.environ['X36_BRIDGE_TOKEN']=token
    folder=Path(sys.executable).parent
    require(Path(sys.executable).name.lower()=='x36launcher.exe','Use Start-BenchmarkDeploy.bat')
    require('--yes' in args and '--deploy' in args and '--benchmark' in args,'Deployment launcher requires unattended benchmark settings')
    exe=local(folder/EXE)
    backup=local(folder/'X36Bridge.previous')
    marker=local(folder/'.x36-activation.json')
    # Win32 inherited DLL search directory must not point into this launcher's bundle.
    ctypes.windll.kernel32.SetDllDirectoryW(None)
    lock=guard_class(folder/'.x36-launcher.lock')
    lock.acquire()
    try:
        if marker.exists():restore(exe,backup,marker,write)
        with tempfile.TemporaryDirectory(prefix='X36Bridge-') as td:
            root=Path(td)
            ready=root/'ready'
            def launch(handoff=None,state=None):
                env=clean_env()
                env['X36_UPDATE_ROOT']=str(root)
                if handoff:
                    if handoff['end'] is not None and time.monotonic()>=handoff['end']:
                        return 0
                    env['X36_HANDOFF']=json.dumps(handoff|{'state':state})
                ready.unlink(missing_ok=True)
                p=subprocess.Popen([str(exe),*args],env=env)
                if handoff:
                    while p.poll() is None and not ready.exists():time.sleep(.15)
                    if not ready.exists():return None
                    if state=='updated':marker.unlink(missing_ok=True)
                return p.wait()
            # The child receives console stops. Interruption never requests an update.
            signal.signal(signal.SIGINT,lambda *_:None)
            if hasattr(signal,'SIGBREAK'):signal.signal(signal.SIGBREAK,lambda *_:None)
            code=launch()
            while code==EXIT_UPDATE:
                code=activate(exe,backup,marker,root,write,launch)
            return 1 if code is None else code
    finally:
        lock.release()
