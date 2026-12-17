"""Windows CI exercises file replacement and the actual packaged controller CLI."""
import json, tempfile, subprocess, os
from pathlib import Path
import bridge_update as u
from x36_bridge import atomic_write

def main():
    image=Path('dist',u.EXE).read_bytes()
    assert u.RUN==int(os.environ['GITHUB_RUN_NUMBER']) and u.REVISION==os.environ['GITHUB_SHA']
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)
        exe=root/u.EXE
        exe.write_bytes(b'old version')
        (root/'candidate.bin').write_bytes(image)
        (root/'request.json').write_text(json.dumps({'run':u.RUN,'commit':u.REVISION,'sha256':u.digest(image)}))
        def ready(handoff,state):
            assert state=='updated'
            manifest=json.loads(subprocess.check_output([str(exe),'--describe-protocol'],timeout=45))
            assert 'bridge_update' in manifest['operations']
            return 0
        args=(exe,root/'previous',root/'pending',root,atomic_write)
        assert u.activate(*args,ready)==0
        assert exe.read_bytes()==image
        print('Packaged controller replaced, pinned version and self-test verified, protocol ready')
        exe.write_bytes(b'old version')
        def reject(h,state):
            if state=='updated':return None
            assert state=='rolled_back' and exe.read_bytes()==b'old version'
            return 0
        assert u.activate(*args,reject,lambda *_:None)==0
        print('Restored prior executable after simulated startup failure')

if __name__=='__main__':main()
