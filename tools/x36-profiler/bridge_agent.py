#!/usr/bin/env python3
"""Provider-neutral client for the private ReShade bridge mailbox.

No listener, local execution or access to the benchmark PC is provided here.
Optional MCP stdio adapter exposes the same bounded client operations.
"""
import argparse
import base64
import json
import os
import re
import sys
import time

from x36_bridge import (Mailbox, BridgeError, PREFIX, BRIDGE_PROTOCOL,
                        json_bytes, validate_job, result_path_valid, QUEUE_LIMIT,
                        CANCELLABLE_JOBS)

def valid_session(value):
    return isinstance(value,str) and re.fullmatch(r"[a-f0-9]{32}",value) is not None

def valid_id(value):
    return type(value) is int and 1<=value<=1000000000

class AgentClient:
    def __init__(self,box,session):
        if not valid_session(session):raise BridgeError("Explicit authorized session ID required")
        self.box=box;self.session=session

    def status(self,active=False):
        status=self.box.read_json("status.json",65536)
        if not isinstance(status,dict) or status.get("session")!=self.session:
            raise BridgeError("Mailbox status does not match the selected session")
        if active and (status.get("state") not in ("ready","running","upload_pending")
                or (status.get("expires_unix") is not None and time.time()>=status["expires_unix"])):
            raise BridgeError("Selected session is not active")
        return status

    def discover(self):
        status=self.status()
        manifest=self.box.read_json("protocol.json",450000)
        if not isinstance(manifest,dict) or manifest.get("session")!=self.session or manifest.get("bridge_protocol")!=status.get("bridge_protocol"):
            raise BridgeError("Protocol manifest unavailable or stale; update bridge or retry discovery")
        capabilities=self.box.read_json("benchmark-capabilities.json",450000) if status.get("benchmark_control") else None
        if not isinstance(capabilities,dict) or capabilities.get("session")!=self.session:capabilities=None
        return {"status":status,"protocol":manifest,"benchmark_capabilities":capabilities}

    def submit(self,jid,job):
        # Caller chooses a stable ID so a lost network acknowledgement can be
        # retried with exactly the same payload. Never silently allocate a
        # replacement ID or switch to a new session.
        if not valid_id(jid) or not isinstance(job,dict) or set(job)&{"id","session"}:
            raise BridgeError("Supply job ID separately and omit session/id from job")
        full=job|{"session":self.session,"id":jid}
        if len(json_bytes(full))>8192:raise BridgeError("Job exceeds request limit")
        if validate_job(full,self.session,0) is None:raise BridgeError("Invalid job")
        for attempt in range(3):
            status=self.status(active=True)
            if status.get("bridge_protocol")!=BRIDGE_PROTOCOL:
                raise BridgeError("Agent client and bridge protocol versions differ")
            meta=self.box.get("queue.json")
            queue=None
            if meta is not None:
                if meta.get("encoding")!="base64" or meta.get("size",0)>65536:raise BridgeError("Invalid queue document")
                data=base64.b64decode(meta["content"])
                if len(data)>65536:raise BridgeError("Queue document exceeds limit")
                queue=json.loads(data)
            pending=[]
            accepted=status.get("last_job",0)
            if type(accepted) is not int:raise BridgeError("Invalid status job ID")
            if queue is not None and not isinstance(queue,dict):raise BridgeError("Invalid queue document")
            if isinstance(queue,dict) and queue.get("session")==self.session:
                if set(queue)!={"session","jobs"} or not isinstance(queue["jobs"],list) or len(queue["jobs"])>QUEUE_LIMIT:raise BridgeError("Invalid queue")
                seen=set()
                for existing in queue["jobs"]:
                    if not isinstance(existing,dict) or "session" in existing or not valid_id(existing.get("id")) or existing["id"] in seen:raise BridgeError("Invalid queued job")
                    seen.add(existing["id"])
                    if existing["id"]==jid:
                        if existing!=job|{"id":jid}:raise BridgeError("Conflicting job ID")
                        return {"published":True,"already_present":True,"session":self.session,"id":jid}
                    if existing["id"]>accepted:pending.append(existing)
            legacy=self.box.request()
            if isinstance(legacy,dict) and legacy.get("session")==self.session and valid_id(legacy.get("id")):
                if legacy["id"]==jid:
                    if legacy!=full:raise BridgeError("Conflicting legacy job ID")
                    return {"published":True,"already_present":True,"session":self.session,"id":jid}
                if legacy["id"]>accepted and legacy["id"]>=jid:
                    raise BridgeError("Job ID must exceed pending legacy request")
            if jid<=max([accepted]+[item["id"] for item in pending]):
                raise BridgeError("Job ID already accepted or not above queued IDs; inspect results")
            if len(pending)>=QUEUE_LIMIT:raise BridgeError("Queue full")
            pending.append(job|{"id":jid})
            data=json_bytes({"session":self.session,"jobs":pending})
            if len(data)>65536:raise BridgeError("Queue exceeds transport limit")
            body={"message":"Bridge agent: queue job "+str(jid),"branch":self.box.branch,"content":base64.b64encode(data).decode("ascii")}
            if meta is not None:body["sha"]=meta["sha"]
            try:
                self.box.api("/contents/"+PREFIX+"/queue.json","PUT",body)
                return {"published":True,"already_present":False,"session":self.session,"id":jid}
            except BridgeError as exc:
                if not any("HTTP "+str(code) in str(exc) for code in (409,422)) or attempt==2:raise
        raise BridgeError("Queue update conflict")

    def progress(self,jid):
        if not valid_id(jid):raise BridgeError("Invalid job ID")
        value=self.box.read_json(f"progress/{self.session}/{jid}.json",65536)
        return {"available":value is not None,"progress":value}

    def result(self,jid):
        if not valid_id(jid):raise BridgeError("Invalid job ID")
        value=self.box.read_json(f"results/{self.session}/{jid}/result.json",450000)
        if value is not None and (not isinstance(value,dict) or value.get("session")!=self.session or value.get("id")!=jid):
            raise BridgeError("Result identity mismatch")
        return {"available":value is not None,"result":value}

    def cancel(self,jid):
        if not valid_id(jid):raise BridgeError("Invalid job ID")
        status=self.status(active=True)
        if not status.get("remote_benchmark_cancellation") or not status.get("benchmark_control") or status.get("state")!="running" or status.get("last_job")!=jid:
            raise BridgeError("Only the active authorized benchmark job can be cancelled")
        self.box.put("cancel.json",json_bytes({"session":self.session,"id":jid}))
        return {"cancellation_requested":True,"session":self.session,"id":jid}

    def artifact(self,jid,path,offset=0,length=32768):
        if not valid_id(jid) or type(offset) is not int or offset<0 or type(length) is not int or not 1<=length<=65536:
            raise BridgeError("Invalid artifact range")
        if not isinstance(path,str):raise BridgeError("Invalid artifact path")
        if path.startswith(PREFIX+"/"):path=path[len(PREFIX)+1:]
        if not result_path_valid(path) or not path.startswith(f"results/{self.session}/{jid}/"):
            raise BridgeError("Artifact must belong to selected session/job")
        meta=self.box.get(path)
        if meta is None:return {"available":False}
        if meta.get("encoding")!="base64" or meta.get("size",0)>450000:raise BridgeError("Invalid artifact")
        data=base64.b64decode(meta["content"])
        if len(data)>450000 or offset>len(data):raise BridgeError("Invalid artifact range or size")
        end=min(len(data),offset+length)
        return {"available":True,"encoding":"base64","data":base64.b64encode(data[offset:end]).decode("ascii"),
                "offset":offset,"next_offset":end if end<len(data) else None,"size":len(data)}

def build_mcp_server(client):
    # Optional official SDK; the bridge and ordinary CLI are stdlib-only.
    try:from mcp.server.fastmcp import FastMCP
    except ImportError:raise BridgeError("Install the optional MCP Python SDK in the agent environment") from None
    server=FastMCP("ReShade benchmark bridge")
    @server.tool()
    def discover() -> dict:
        """Discover session, full operation schemas and installed benchmark options."""
        return client.discover()
    @server.tool()
    def submit(job_id: int, job: dict) -> dict:
        """Publish a validated job to the queue. Use increasing stable IDs and operation fields from discover; do not include session/id in job. Publishing is not execution confirmation."""
        return client.submit(job_id,job)
    @server.tool()
    def status() -> dict:
        """Read the selected session's current status."""
        return client.status()
    @server.tool()
    def progress(job_id: int) -> dict:
        """Read best-effort progress for the given job."""
        return client.progress(job_id)
    @server.tool()
    def result(job_id: int) -> dict:
        """Read terminal result if published; unavailable means not yet published."""
        return client.result(job_id)
    @server.tool()
    def cancel(job_id: int) -> dict:
        """Request cooperative cancellation of the active benchmark job."""
        return client.cancel(job_id)
    @server.tool()
    def artifact(job_id: int,path: str,offset: int=0,length: int=32768) -> dict:
        """Read a bounded base64 byte range of a result artifact from the selected job."""
        return client.artifact(job_id,path,offset,length)
    return server

def mcp_server(client):
    build_mcp_server(client).run(transport="stdio")

def self_test(check_mcp=False):
    from types import SimpleNamespace
    sid="a"*32
    status={"session":sid,"state":"ready","last_job":0,"bridge_protocol":BRIDGE_PROTOCOL}
    store={}
    def meta(path):
        if path not in store:return None
        return {"sha":"mock","encoding":"base64","size":len(store[path]),"content":base64.b64encode(store[path]).decode()}
    def api(path,method,body):
        assert path=="/contents/"+PREFIX+"/queue.json" and method=="PUT"
        store["queue.json"]=base64.b64decode(body["content"])
    def read(path,limit):
        return status if path=="status.json" else json.loads(store[path]) if path in store else None
    box=SimpleNamespace(read_json=read,get=meta,request=lambda:None,api=api,branch="main",put=lambda p,d:store.update({p:d}))
    c=AgentClient(box,sid)
    assert c.submit(1,{"op":"status"})["published"]
    assert c.submit(1,{"op":"status"})["already_present"]
    try:c.submit(1,{"op":"finish"})
    except BridgeError:pass
    else:raise AssertionError("Conflicting ID accepted")
    assert c.submit(2,{"op":"fps","seconds":5})["published"]
    assert len(json.loads(store["queue.json"])["jobs"])==2
    status["last_job"]=1
    assert c.submit(3,{"op":"status"})["published"]
    assert [j["id"] for j in json.loads(store["queue.json"])["jobs"]]==[2,3]
    assert not c.result(3)["available"]
    path=f"results/{sid}/3/timings.csv"
    store[path]=b"123456"
    assert base64.b64decode(c.artifact(3,PREFIX+"/"+path,2,2)["data"])==b"34"
    try:c.artifact(3,"results/"+sid+"/2/timings.csv")
    except BridgeError:pass
    else:raise AssertionError("Cross-job artifact accepted")
    status.update({"last_job":3,"state":"running","benchmark_control":True,"remote_benchmark_cancellation":True})
    assert c.cancel(3)["cancellation_requested"]
    assert json.loads(store["cancel.json"])=={"session":sid,"id":3}
    status["session"]="b"*32
    try:c.submit(4,{"op":"status"})
    except BridgeError:pass
    else:raise AssertionError("Stale session accepted")
    if check_mcp:
        import asyncio
        server=build_mcp_server(c)
        async def verify_tools():
            tools=await server.list_tools()
            assert {tool.name for tool in tools}=={"discover","submit","status","progress","result","cancel","artifact"}
            submit=next(tool for tool in tools if tool.name=="submit")
            assert set(submit.inputSchema["properties"])=={"job_id","job"}
        asyncio.run(verify_tools())
    print("Agent client tests passed")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo",default=os.environ.get("X36_BRIDGE_REPO"))
    parser.add_argument("--session",default=os.environ.get("X36_BRIDGE_SESSION"))
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--check-mcp",action="store_true",help="Include optional MCP SDK tool registration in self-test")
    parser.add_argument("command",nargs="?",choices=("discover","status","submit","progress","result","cancel","artifact","mcp"))
    parser.add_argument("--id",type=int)
    parser.add_argument("--job",help="JSON operation object without session/id; '-' reads stdin")
    parser.add_argument("--path")
    parser.add_argument("--offset",type=int,default=0)
    parser.add_argument("--length",type=int,default=32768)
    args=parser.parse_args()
    if args.self_test:self_test(args.check_mcp);return
    token=os.environ.get("X36_BRIDGE_TOKEN")
    if not args.repo or not valid_session(args.session) or not token or not args.command:
        raise BridgeError("Set repo, explicit session and X36_BRIDGE_TOKEN in the agent environment")
    client=AgentClient(Mailbox(args.repo,token),args.session)
    if args.command=="mcp":mcp_server(client);return
    if args.command=="submit":
        if args.job is None:raise BridgeError("Submit requires --job")
        value=client.submit(args.id,json.loads(sys.stdin.read(8193) if args.job=="-" else args.job))
    elif args.command=="artifact":value=client.artifact(args.id,args.path,args.offset,args.length)
    elif args.command in ("discover","status"):value=getattr(client,args.command)()
    else:value=getattr(client,args.command)(args.id)
    print(json.dumps(value,indent=2,allow_nan=False))

if __name__=="__main__":
    try:main()
    except (BridgeError,ValueError,OSError) as exc:
        print("Agent client error: "+(str(exc) if isinstance(exc,BridgeError) else type(exc).__name__),file=sys.stderr)
        sys.exit(1)
