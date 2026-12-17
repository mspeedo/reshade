"""Integration check using a previous completed build. Never loads the downloaded DLL."""
import json
import os
from pathlib import Path
import tempfile
import deploy
from x36_bridge import check_local, atomic_write

def main():
    token=os.environ['GH_TOKEN']
    url='https://api.github.com/repos/mspeedo/reshade/actions/'
    def api(path):
        return json.loads(deploy.read_url(url+path,token,8*2**20,lambda:None))
    import bridge_update
    run,lookup=bridge_update.latest(token,lambda:None)
    exe=bridge_update.fetch(run,lookup,token,lambda:None)
    assert exe.startswith(b'MZ')
    print('Verified controller from trusted workflow run',run['id'])
    runs=api('runs?branch=feat%2Fbridge-deploy&status=success&event=push&per_page=5')
    for run in runs['workflow_runs']:
        for a in api('runs/%d/artifacts'%run['id'])['artifacts']:
            if a['expired'] or a['name']!='X36-Deploy-Bridge-win64':continue
            j=dict(op='deploy',repo='reshade',artifact=a['id'],commit=run['head_sha'],files=['X36Profiler.addon64'])
            deploy.validate(j)
            files=deploy.download(j,token,lambda:None)
            with tempfile.TemporaryDirectory() as td:
                root=Path(td)
                file=root/'X36Profiler.addon64'
                file.write_bytes(b'old addon')
                d=deploy.Installer(root/'BenchmarkHost12.exe',root/'X.fx','dxgi.dll',check_local,atomic_write)
                d.begin(files)
                d.commit()
                assert file.read_bytes()==files[file.name]
                d.begin(d.history(d.last))
                d.commit()
                assert file.read_bytes()==b'old addon'
            print('Verified artifact',a['id'],'from',run['head_sha'],'and restored previous bytes')
            return
    print('No previous nonexpired build to test')

if __name__=='__main__':main()
