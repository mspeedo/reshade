"""Transactional installer for locally authorized benchmark sessions."""
import hashlib
import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile

REPOS = ('QD-OLED-APL-FIXER', 'reshade', 'workbench')
LIMIT = 128 * 1024 * 1024
def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None

def require(cond, msg):
    if not cond:
        raise ValueError(msg)

def kind(name):
    require(isinstance(name,str) and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_ .+-]{0,117}\.[A-Za-z0-9]+',name)
            and '..' not in name and not re.fullmatch(r'(?i:con|prn|aux|nul|com\d|lpt\d)',name.split('.')[0].rstrip()),
            'Unsafe filename')
    n=name.lower()
    if n.endswith(('.fx','.fxh')):
        require('bridgecandidate' not in n,'Reserved shader')
        return 'shader'
    if n.endswith('.addon64'):return 'addon'
    if n in ('reshade64.dll','dxgi.dll','d3d12.dll'):return 'proxy'
    if n=='reflex2warp_input.exe':return 'helper'
    if n in ('benchmarkhost12.exe','benchmarkhost.exe'):return 'host'
    raise ValueError('Unsupported file')

def validate(j):
    keys=set(j)-{'op','session','id'}
    if j['op']=='deploy_rollback':
        require(not keys,'No rollback arguments')
        return
    require(keys in ({'repo','commit','files','artifact'}, {'repo','commit','files'}),'Unexpected deployment fields')
    require(j['repo'] in REPOS and isinstance(j['commit'],str) and re.fullmatch('[a-f0-9]{40}',j['commit']),'Pin a trusted repository and commit')
    files=j['files']
    require(isinstance(files,list) and 1<=len(files)<=24,'Invalid file list')
    kinds=[kind(n) for n in files]
    require(len({n.lower() for n in files})==len(files) and kinds.count('proxy')<=1,'Duplicate destination')
    if 'artifact' in j:
        require(type(j['artifact']) is int and 0<j['artifact']<2**63,'Invalid artifact id')
    else:
        require(j['repo']==REPOS[0] and set(kinds)=={'shader'},'Direct source only for Shaders/')
    for k in kinds:
        if k=='proxy':require(j['repo']=='reshade','Proxy requires ReShade build')
        if k=='host':require(j['repo']==REPOS[0],'Host requires benchmark build')
        if k=='helper':require(j['repo']=='workbench' and 'reflex2warp.addon64' in files,'Helper requires matching add-on')

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):return None

def read_url(url,token,limit,check,archive=False):
    headers={'User-Agent':'X36Bridge','Accept':'application/vnd.github+json'}
    if token:headers['Authorization']='Bearer '+token
    opener=urllib.request.build_opener(NoRedirect())
    try:
        try:
            response=opener.open(urllib.request.Request(url,headers=headers),timeout=30)
        except urllib.error.HTTPError as e:
            if not archive or e.code!=302:raise
            target=e.headers['Location']
            u=urllib.parse.urlsplit(target)
            require(u.scheme=='https' and u.hostname and not u.username and u.port in (None,443)
                    and u.hostname.endswith(('.blob.core.windows.net','.githubusercontent.com','.actions.githubusercontent.com')),
                    'Unexpected artifact host')
            response=opener.open(target,timeout=45)  # signed URL, no bearer token
        with response:
            data=bytearray()
            while True:
                check()
                block=response.read(262144)
                if not block:break
                data.extend(block)
                require(len(data)<=limit,'Download too large')
            return bytes(data)
    except urllib.error.HTTPError as e:
        raise ValueError('GitHub HTTP %d. Check Actions read access and artifact expiry'%e.code) from None
    except (OSError,urllib.error.URLError):
        raise ValueError('Download failed') from None

def artifact_files(j,token,check):
    root='https://api.github.com/repos/mspeedo/'+j['repo']+'/actions/'
    url=root+'artifacts/'+str(j['artifact'])
    a=json.loads(read_url(url,token,2**20,check))
    run_id=a['workflow_run']['id']
    require(type(run_id) is int and a['id']==j['artifact'] and not a['expired'],'Invalid artifact')
    run=json.loads(read_url(root+'runs/'+str(run_id),token,4*2**20,check))
    repo='mspeedo/'+j['repo']
    require(run['head_sha']==j['commit'] and run['conclusion']=='success'
            and run['event'] in ('push','workflow_dispatch') and run['head_repository']['full_name']==repo
            and run['repository']['full_name']==repo and run['actor']['login'].lower()=='mspeedo'
            and run['triggering_actor']['login'].lower()=='mspeedo','Untrusted build or revision mismatch')
    archive=read_url(url+'/zip',token,LIMIT,check,True)
    require(a.get('digest')=='sha256:'+digest(archive),'GitHub archive digest mismatch')
    result={}
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        for name in j['files']:
            entries=[x for x in z.infolist() if x.filename.split('/')[-1].lower()==name.lower()]
            require(len(entries)==1 and 0<entries[0].file_size<=LIMIT-sum(map(len,result.values())),'Missing, duplicate or oversized member')
            result[name]=z.read(entries[0])  # never extract paths
    return result

def download(j,token,check):
    if 'artifact' in j:
        data=artifact_files(j,token,check)
    else:
        prefix='https://raw.githubusercontent.com/mspeedo/'+REPOS[0]+'/'+j['commit']+'/Shaders/'
        data={n:read_url(prefix+urllib.parse.quote(n),None,2**20,check) for n in j['files']}
    for n,b in data.items():
        if kind(n)=='shader':
            require(0<len(b)<=2**20 and b'\0' not in b,'Invalid shader')
            b.decode('utf-8-sig')
        else:
            require(b[:2]==b'MZ' and len(b)>64,'Not a PE file')
            i=int.from_bytes(b[60:64],'little')
            require(b[i:i+6]==b'PE\0\0\x64\x86' and len(b)>i+24 and
                    bool(b[i+23]&32)==(kind(n) in ('addon','proxy')),'Wrong binary architecture or type')
    return data

class Installer:
    def __init__(self,host,shader,proxy,local,write):
        self.host,self.shader,self.proxy=host,shader,proxy
        self.local,self.write=local,write
        self.root=local(host.parent/'.x36-deploy')
        self.pending=self.root/'pending.json'
        self.last=self.root/'last.json'

    def path(self,n):
        k=kind(n)
        if k=='host':
            require(n.lower()==self.host.name.lower(),'Select the same host locally')
            return self.local(self.host)
        if k=='shader':
            return self.local(self.shader if n.lower()==self.shader.name.lower() else self.shader.parent/n)
        return self.local(self.host.parent/(self.proxy if k=='proxy' else n))

    def get(self,p):
        p=self.local(p)
        if not p.exists():return None
        require(p.is_file() and p.stat().st_size<=LIMIT,'Unexpected deployment file')
        return p.read_bytes()

    def save(self,p,data):
        if data is None:self.local(p).unlink(missing_ok=True)
        else:self.write(self.local(p),data)

    def history(self,p):
        manifest=json.loads(self.get(p))
        require(manifest['proxy']==self.proxy and manifest['shader']==str(self.shader) and manifest['host']==str(self.host),'Use original deployment locations')
        result={}
        for n,(old,new) in manifest['files'].items():
            current=digest(self.get(self.path(n)))
            require(current==new or (p==self.pending and current==old),'Local changes prevent rollback')
            if old is not None:
                require(re.fullmatch('[0-9a-f]{64}',old),'Invalid backup')
                data=self.get(self.root/old)
                require(digest(data)==old,'Corrupt backup')
            else:data=None
            result[n]=data
        return result

    def recover(self):
        if not self.pending.exists():return
        for n,b in self.history(self.pending).items():self.save(self.path(n),b)
        self.pending.unlink()

    def begin(self,changes):
        self.root.mkdir(exist_ok=True)
        require(not self.pending.exists(),'Incomplete previous deployment')
        files={}
        for n,b in changes.items():
            p=self.path(n)
            old=self.get(p)
            if old is not None:self.save(self.root/digest(old),old)
            files[n]=[digest(old),digest(b)]
        self.save(self.pending,json.dumps(dict(proxy=self.proxy,host=str(self.host),shader=str(self.shader),files=files)).encode())
        for n,b in changes.items():
            p=self.path(n)
            require(digest(self.get(p))==files[n][0],'File changed during deployment')
            self.save(p,b)
            require(digest(self.get(p))==files[n][1],'Installed hash mismatch')
        return files

    def commit(self):
        self.local(self.pending).replace(self.local(self.last))
        try:
            keep={a for a,b in json.loads(self.get(self.last))['files'].values()}
            for p in self.root.iterdir():
                if re.fullmatch('[a-f0-9]{64}',p.name) and p.name not in keep:self.local(p).unlink()
        except (ValueError,OSError):pass
