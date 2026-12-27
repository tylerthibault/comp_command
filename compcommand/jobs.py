"""Durable, owner-approved task queue with bounded output and process lifetime."""
import contextlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
import uuid

from .core import Bridge, BridgeError, private_dir, require, sha

TERMINAL={"succeeded","failed","timed_out","cancelled","launch_failed"}
ACTIVE={"pending_approval","queued","running","cancelling"}
OUTPUT_LIMIT=1024*1024
JOB_ID=re.compile(r"[0-9a-f]{32}\Z")

def environment():
    # Do not inherit tunnel keys, cloud credentials, agent metadata, SSH_AUTH_SOCK, etc.
    env={"PATH":"/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
         "HOME":str(Path.home()),"LANG":"en_US.UTF-8"}
    for key in ("TMPDIR","USER","LOGNAME"):
        if key in os.environ: env[key]=os.environ[key]
    return env

def dump_atomic(path, payload):
    temp=path.with_name("."+path.name+"."+uuid.uuid4().hex)
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(payload,f); f.flush(); os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        temp.unlink(missing_ok=True)

class Jobs:
    def __init__(self,bridge):
        self.bridge=bridge; self.dir=private_dir(bridge.state/"jobs")
    def _path(self,job):
        require(isinstance(job,str) and JOB_ID.fullmatch(job),"Invalid job ID.")
        return self.dir/(job+".json")
    def _get(self,job):
        p=self._path(job)
        try:
            with p.open(encoding="utf-8") as f: return json.load(f)
        except (OSError,ValueError) as e: raise BridgeError("Job is missing or unavailable.") from e
    def _save(self,j):
        j["updated_at"]=time.time()
        dump_atomic(self._path(j["id"]),j)
    def _task(self,workspace,task):
        root,w=self.bridge.workspace(workspace)
        require(isinstance(task,str) and task in w.get("tasks",{}),"Task not configured by the owner.")
        t=w["tasks"][task]
        signature=sha(json.dumps({"root":str(root),"identity":self.bridge.roots[workspace][1],
                                  "writable":w.get("writable",False),"task":t},
                                 sort_keys=True).encode())
        return root,t,signature
    def _root_signature(self,workspace):
        root,_=self.bridge.workspace(workspace)
        return sha(json.dumps([str(root),self.bridge.roots[workspace][1]]).encode())
    def _visible(self,j,local=False):
        if not local:
            require(j.get("root_signature")==self._root_signature(j["workspace"]),
                    "Job belongs to a different or revoked workspace root.")
        return {k:v for k,v in j.items() if k not in {"signature","root_signature","cancel_requested"}}
    def list(self,local=False):
        rows=[]
        for p in self.dir.glob("*.json"):
            try:
                j=self._get(p.stem)
                if local or j["workspace"] in self.bridge.roots: rows.append(self._visible(j,local))
            except BridgeError: continue
        return sorted(rows,key=lambda j:j["created_at"],reverse=True)[:100]
    def request(self,workspace,task,*,expected_signature=None,force_manual=False,unique=False):
        # Fresh config even in a persistent server. Verify an owner-dashboard
        # reviewed task under the same lock that enqueues the job.
        self.bridge=Bridge(self.bridge.config)
        with self.bridge.mutation():
            self.bridge=Bridge(self.bridge.config)
            _,t,signature=self._task(workspace,task)
            require(expected_signature is None or expected_signature==signature,
                    "Task authorization changed since review.")
            active=[j for p in self.dir.glob("*.json") if JOB_ID.fullmatch(p.stem)
                    for j in [self._get(p.stem)] if j["status"] in ACTIVE]
            require(len(active)<25,"Too many active jobs; cancel or finish pending jobs locally.")
            require(not unique or not any(j["workspace"]==workspace and j["task"]==task for j in active),
                    "An update job already exists. Refresh to inspect it.")
            j={"id":uuid.uuid4().hex,"workspace":workspace,"task":task,"signature":signature,
               "root_signature":self._root_signature(workspace),
               "status":"pending_approval","created_at":time.time(),"exit_code":None,
               "output_truncated":False,"cancel_requested":False}
            self._save(j)
        if not force_manual and t.get("auto_approve",False):
            try: self.approve(j["id"],automatic=True)
            except BridgeError as e:
                status=self.status(j["id"]); status["warning"]=str(e); return status
        return self.status(j["id"])
    def approve(self,job,automatic=False):
        self.bridge=Bridge(self.bridge.config)
        with self.bridge.mutation():
            j=self._get(job)
            require(j["status"]=="pending_approval","Job is not pending approval.")
            _,t,signature=self._task(j["workspace"],j["task"])
            require(signature==j["signature"],"Task or workspace changed; cancel and submit a new job.")
            require(not automatic or t.get("auto_approve",False),"Automatic approval is disabled.")
            for p in self.dir.glob("*.json"):
                if p.stem==job or not JOB_ID.fullmatch(p.stem): continue
                other=self._get(p.stem)
                require(other["workspace"]!=j["workspace"] or other["status"] not in {"queued","running","cancelling"},
                        "Another task is already active in this workspace.")
            j["status"]="queued"; self._save(j)
            # Worker is a trusted installed module, not workspace-provided code.
            try:
                # Use the currently loaded trusted package, not cwd or PYTHONPATH.
                runner="import sys;sys.path.insert(0,sys.argv.pop(1));from compcommand.__main__ import main;main()"
                package_parent=str(Path(__file__).resolve().parent.parent)
                child=subprocess.Popen([sys.executable,"-I","-c",runner,package_parent,
                                       "--config",str(self.bridge.config),"_worker",job],
                                 stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                 start_new_session=True,close_fds=True,env=environment(),cwd=self.dir)
                threading.Thread(target=child.wait,daemon=True).start()
            except OSError as e:
                j["status"]="launch_failed"; self._save(j)
                raise BridgeError("Task worker could not start.") from e
        return self.status(job)
    def status(self,job,local=False):
        j=self._get(job)
        visible=self._visible(j,local)
        if j["status"] in {"running","queued","cancelling"} and time.time()-j["updated_at"]>15:
            visible["warning"]="Worker heartbeat is stale. Do not assume the task stopped or retry it blindly; inspect locally."
        return visible
    def output(self,job,offset=0,local=False):
        j=self._get(job); self._visible(j,local)
        require(type(offset) is int and 0<=offset<=OUTPUT_LIMIT,"Invalid output offset.")
        path=self.dir/(job+".log")
        try:
            with path.open("rb") as f:
                f.seek(offset); data=f.read(64*1024); end=f.tell(); size=os.fstat(f.fileno()).st_size
        except FileNotFoundError:
            data=b""; end=offset; size=0
        return {"id":job,"text":data.decode("utf-8","replace"),"next_offset":end,
                "more_available":end<size,"output_truncated":j["output_truncated"],"status":j["status"]}
    def summary(self,job,tail_bytes=4096):
        """Compact actual result, rather than rereading complete logs across the tunnel."""
        require(type(tail_bytes) is int and 0<=tail_bytes<=16384,"Invalid tail size (0–16384 bytes).")
        j=self._get(job); state=self.status(job)
        path=self.dir/(job+".log")
        try:
            with path.open("rb") as f:
                size=os.fstat(f.fileno()).st_size
                f.seek(max(0,size-tail_bytes)); data=f.read(tail_bytes)
        except FileNotFoundError:
            size=0; data=b""
        return {"id":job,"workspace":state["workspace"],"task":state["task"],
                "status":state["status"],"exit_code":state["exit_code"],
                "log_bytes":size,"tail":data.decode("utf-8","replace"),
                "earlier_output_available":size>tail_bytes,"output_truncated":state["output_truncated"],
                **({"warning":state["warning"]} if "warning" in state else {})}
    def cancel(self,job,local=False):
        with self.bridge.mutation():
            j=self._get(job); self._visible(j,local)
            require(j["status"] in ACTIVE,"Job is no longer active.")
            if j["status"]=="pending_approval":
                j["status"]="cancelled"
            else:
                j["cancel_requested"]=True; j["status"]="cancelling"
            self._save(j)
        return self.status(job,local)
    def worker(self,job):
        # Only a locally launched worker sees this CLI command. MCP does not expose it.
        with self.bridge.mutation():
            j=self._get(job)
            require(j["status"] in {"queued","cancelling"},"Worker is not queued.")
            if j["cancel_requested"]:
                j["status"]="cancelled"; self._save(j); return
            try:
                root,t,sig=self._task(j["workspace"],j["task"])
                require(sig==j["signature"],"Task changed.")
            except BridgeError:
                j["status"]="launch_failed"; self._save(j); return
            j["status"]="running"; self._save(j)
        proc=None; final="launch_failed"; truncated=False; code=None
        try:
            # Child process runs locally under the owner's OS account. This is NOT a sandbox.
            # No untrusted command arguments or shell evaluation are accepted through MCP.
            task_env=environment(); task_env.update(t.get("env",{}))
            proc=subprocess.Popen(t["argv"],cwd=root,env=task_env,stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                                  start_new_session=True,close_fds=True)
            deadline=time.monotonic()+t.get("timeout_sec",300)
            sel=selectors.DefaultSelector()
            sel.register(proc.stdout,selectors.EVENT_READ)
            written=0; last=0
            with (self.dir/(job+".log")).open("wb") as log:
                while True:
                    now=time.monotonic()
                    if now-last>.5:
                        with self.bridge.mutation():
                            j=self._get(job); j["output_truncated"]=truncated; self._save(j)
                        last=now
                        if j["cancel_requested"]:
                            final="cancelled"; break
                    if now>=deadline:
                        final="timed_out"; break
                    for key,_ in sel.select(.1):
                        data=os.read(key.fd,16384)
                        if not data:
                            sel.unregister(key.fileobj); continue
                        keep=data[:max(0,OUTPUT_LIMIT-written)]
                        if keep: log.write(keep); log.flush(); written+=len(keep)
                        if len(data)>len(keep): truncated=True
                    if proc.poll() is not None and not sel.get_map():
                        code=proc.returncode; final="succeeded" if code==0 else "failed"; break
            sel.close()
        except (OSError,ValueError):
            final="launch_failed"
        finally:
            if proc is not None:
                # Kill any leftover descendants in this process group, even if parent exited.
                with contextlib.suppress(ProcessLookupError): os.killpg(proc.pid,signal.SIGTERM)
                try: proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError): os.killpg(proc.pid,signal.SIGKILL)
                    proc.wait(timeout=2)
                # The main process may have exited while a descendant ignored SIGTERM.
                with contextlib.suppress(ProcessLookupError): os.killpg(proc.pid,signal.SIGKILL)
                if proc.stdout: proc.stdout.close()
                code=proc.returncode
            with self.bridge.mutation():
                j=self._get(job); j["status"]=final; j["exit_code"]=code
                j["output_truncated"]=truncated; self._save(j)
