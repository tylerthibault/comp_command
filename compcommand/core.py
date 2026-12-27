"""Workspace access. Only owner-configured POSIX directories; no arbitrary paths."""
import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

MAX_FILE = 512 * 1024
MAX_CHUNK = 256 * 1024
MAX_SCAN = 10000
TASK_ENV_KEYS = {"PATH","FFMPEG_PATH","FFPROBE_PATH","REELFORGE_DESKTOP_EXECUTABLE","NODE_ENV","CI","LANG","LC_ALL","npm_config_cache","JAVA_HOME","GOPATH","GOROOT","VIRTUAL_ENV","PYTHONUTF8","PYTHONUNBUFFERED","CMAKE_BUILD_TYPE","DOTNET_ROOT"}
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}\Z")
BLOCKED = {"node_modules", "__pycache__", "vendor", "dist", "build", "desktop-build",
           "credentials", "secrets", "id_rsa", "id_ed25519", "keychain", "keychains"}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".sqlite", ".sqlite3", ".db")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

class BridgeError(Exception):
    """A safe, user-readable refusal."""

def require(ok, message):
    if not ok:
        raise BridgeError(message)

def sha(data):
    return hashlib.sha256(data).hexdigest()

def within(child, parent):
    return child == parent or parent in child.parents

def parts(path, allow_root=False):
    require(isinstance(path,str) and len(path)<=1024, "Invalid relative path.")
    if path=="" and allow_root:
        return []
    require(not path.startswith("/") and "\\" not in path and ":" not in path and
            not any(ord(c)<32 or ord(c)==127 for c in path), "Use a workspace-relative path.")
    result=path.split("/")
    require(len(result)<=32, "Path has too many components.")
    for p in result:
        q=p.casefold()
        require(p not in {"",".",".."} and not p.startswith(".") and len(p.encode("utf-8"))<=255 and
                q not in BLOCKED and not q.endswith(SECRET_SUFFIXES) and
                not q.startswith(("secret.", "credentials.", "token.")),
                "Path contains a hidden, protected, or invalid component.")
    return result

def default_config():
    return Path.home()/".config"/"compcommand"/"config.json"

def private_dir(path):
    path=Path(path)
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    s=path.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_uid==os.getuid() and not s.st_mode&0o077,
            "CompCommand private directory must be owned by you with mode 0700.")
    return path

def private_file(path):
    s=Path(path).lstat()
    require(stat.S_ISREG(s.st_mode) and s.st_uid==os.getuid() and not s.st_mode&0o077 and s.st_nlink==1,
            "Configuration must be a private regular file (mode 0600).")

class Bridge:
    def __init__(self, config=None):
        self.config=Path(config or default_config()).absolute()
        try:
            require(self.config.parent.resolve()==self.config.parent,
                    "Use the real, non-symlinked config directory.")
            private_dir(self.config.parent)
            private_file(self.config)
            with self.config.open("rb") as f: raw=f.read(MAX_FILE+1)
            require(len(raw)<=MAX_FILE, "Configuration too large.")
            self.data=json.loads(raw)
        except (OSError,ValueError) as e:
            raise BridgeError("Cannot load owner configuration. Run setup and check permissions.") from e
        require(isinstance(self.data,dict) and self.data.get("version")==1 and
                isinstance(self.data.get("workspaces"),dict) and len(self.data["workspaces"])<=32,
                "Invalid CompCommand configuration.")
        self.roots={}
        home=Path.home().resolve()
        for n,w in self.data["workspaces"].items():
            require(NAME.fullmatch(n) and isinstance(w,dict) and isinstance(w.get("root"),str) and
                    isinstance(w.get("writable",False),bool), "Invalid workspace configuration.")
            p=Path(w["root"]).expanduser()
            require(p.is_absolute(),"Workspace root must be absolute.")
            # Config roots were canonicalized by the owner at registration. An unavailable
            # or ejected project must not disable all the other independent projects.
            # Never follow a replacement symlink to a different root.
            try:
                resolved=p.resolve(strict=False)
                if resolved!=p: s=None
                else:
                    try: s=p.stat()
                    except OSError: s=None
            except (OSError,RuntimeError):
                s=None
            require((s is None or (stat.S_ISDIR(s.st_mode) and s.st_uid==os.getuid())) and
                    not within(home,p) and not within(self.config.parent,p)
                    and not within(p,self.config.parent) and not within(Path(__file__).resolve().parent,p) and p!=Path("/"),
                    "Choose a specific project directory, never home, system root, or config/state.")
            require(not any(within(p,q) or within(q,p) for q,_ in self.roots.values()),
                    "Workspace roots must not overlap.")
            self.roots[n]=(p,(s.st_dev,s.st_ino) if s is not None else None)
            if "media" in w:
                media=w["media"]
                require(isinstance(media,dict) and set(media) in ({"ffmpeg","ffprobe"},{"ffmpeg","ffprobe","whisper_cli","whisper_model"}) and
                        all(isinstance(v,str) and os.path.isabs(v) and 0<len(v)<=2048 and "\x00" not in v for v in media.values()),
                        "Media needs fixed absolute FFmpeg/FFprobe paths and an optional local Whisper executable/model pair.")
            ts=w.get("tasks",{})
            require(isinstance(ts,dict) and len(ts)<=32,"Invalid task list.")
            for tn,t in ts.items():
                require(NAME.fullmatch(tn) and isinstance(t,dict) and isinstance(t.get("argv"),list) and
                        1<=len(t["argv"])<=64 and all(isinstance(x,str) and len(x)<=2048 and "\x00" not in x for x in t["argv"]) and
                        os.path.isabs(t["argv"][0]) and type(t.get("timeout_sec",300)) is int and
                        1<=t.get("timeout_sec",300)<=3600 and isinstance(t.get("auto_approve",False),bool),
                        "Tasks require an absolute executable, fixed argument list, and bounded timeout.")
                env=t.get("env",{})
                require(isinstance(env,dict) and all(k in TASK_ENV_KEYS and isinstance(v,str) and
                        len(v)<=4096 and "\x00" not in v for k,v in env.items()),
                        "Task env permits only approved build-variable names and bounded values.")
        self.state=private_dir(self.config.parent/"state")
    def workspace(self,n,write=False,allow_unavailable=False):
        require(isinstance(n,str) and n in self.roots,"Unknown or disabled workspace.")
        w=self.data["workspaces"][n]
        require(self.roots[n][1] is not None or (allow_unavailable and not write),"Workspace unavailable; reconnect its local storage or revoke it locally.")
        require(not write or w.get("writable",False),"Workspace is read-only.")
        return self.roots[n][0],w
    def workspaces(self):
        return [{"name":n,"writable":w.get("writable",False),"tasks":sorted(w.get("tasks",{})),
                 **({"media":{"configured":True,"transcription_configured":"whisper_cli" in w["media"]}} if "media" in w else {}),
                 **({"available":False} if self.roots[n][1] is None else {})}
                for n,w in sorted(self.data["workspaces"].items())]
    @contextlib.contextmanager
    def directory(self,n,path="",write=False):
        root,_=self.workspace(n,write)
        path_parts=parts(path,True)
        fd=None
        try:
            fd=os.open(root,DIR_FLAGS)
            s=os.fstat(fd)
            require((s.st_dev,s.st_ino)==self.roots[n][1], "Workspace changed; reopen connection.")
            for p in path_parts:
                child=os.open(p,DIR_FLAGS,dir_fd=fd)
                os.close(fd); fd=child
            yield fd
        except OSError as e:
            raise BridgeError("Directory unavailable, unsafe, or permission denied.") from e
        finally:
            if fd is not None: os.close(fd)
    @contextlib.contextmanager
    def file(self,n,path):
        ps=parts(path)
        with self.directory(n,"/".join(ps[:-1])) as d:
            fd=None
            try:
                fd=os.open(ps[-1],FILE_FLAGS,dir_fd=d)
                st=os.fstat(fd)
                require(stat.S_ISREG(st.st_mode) and st.st_nlink==1,"Only regular, single-link files are allowed.")
                yield fd,st
            except OSError as e:
                raise BridgeError("File unavailable, unsafe, or permission denied.") from e
            finally:
                if fd is not None: os.close(fd)
    @contextlib.contextmanager
    def mutation(self):
        with (self.state/"mutations.lock").open("a",encoding="utf-8") as f:
            fcntl.flock(f,fcntl.LOCK_EX)
            yield
    def list_files(self,n,path="",offset=0,limit=100):
        require(type(offset) is int and 0<=offset<MAX_SCAN and type(limit) is int and 1<=limit<=200,"Invalid pagination.")
        with self.directory(n,path) as fd:
            names=[]; truncated=False
            with os.scandir(fd) as it:
                for i,e in enumerate(it):
                    if i>=MAX_SCAN:
                        truncated=True; break
                    try:
                        parts(e.name)
                        s=e.stat(follow_symlinks=False)
                        if stat.S_ISDIR(s.st_mode): typ="directory"
                        elif stat.S_ISREG(s.st_mode) and s.st_nlink==1: typ="file"
                        else: continue
                        names.append({"name":e.name,"type":typ,
                                      **({"bytes":s.st_size} if typ=="file" else {})})
                    except (BridgeError,OSError): continue
            names.sort(key=lambda e:(e["type"]!="directory",e["name"].casefold(),e["name"]))
            end=offset+limit
            return {"path":path,"entries":names[offset:end],
                    "next_offset":end if end<len(names) else None,"truncated":truncated}
    def read_text(self,n,path):
        with self.file(n,path) as (fd,s):
            require(s.st_size<=MAX_FILE,"File exceeds text limit. Use read_chunk.")
            with os.fdopen(os.dup(fd),"rb") as f: data=f.read(MAX_FILE+1)
            after=os.fstat(fd)
            require((s.st_size,s.st_mtime_ns)==(after.st_size,after.st_mtime_ns),"File changed during read; retry.")
            require(len(data)<=MAX_FILE,"File exceeds text limit. Use read_chunk.")
            try: text=data.decode("utf-8")
            except UnicodeDecodeError as e: raise BridgeError("Not a UTF-8 text file. Use read_chunk.") from e
            require("\x00" not in text,"Not a text file. Use read_chunk.")
            return {"path":path,"text":text,"sha256":sha(data),"bytes":len(data)}
    def read_excerpt(self,n,path,start_line=1,line_count=80):
        """Return a small line-numbered slice and the full-file hash for safe edits."""
        require(type(start_line) is int and start_line>=1 and type(line_count) is int and
                1<=line_count<=200,"Invalid line range (1–200 lines).")
        full=self.read_text(n,path)
        rows=full["text"].splitlines(keepends=True)
        require(start_line<=len(rows)+1,"Start line is past the file.")
        result=[]; count=0; long_line=False
        for line in rows[start_line-1:start_line-1+line_count]:
            size=len(line.encode("utf-8"))
            if count+size>16384:
                long_line=size>16384 and not result
                break
            result.append(line); count+=size
        end=start_line-1+len(result)
        return {"path":path,"sha256":full["sha256"],"bytes":full["bytes"],"start_line":start_line,
                "end_line":end,"total_lines":len(rows),"text":"".join(result),
                "next_line":end+1 if end<len(rows) and result else None,
                "truncated_long_line":long_line}
    def read_chunk(self,n,path,offset=0,length=MAX_CHUNK):
        require(type(offset) is int and offset>=0 and type(length) is int and 1<=length<=MAX_CHUNK,"Invalid chunk bounds.")
        with self.file(n,path) as (fd,s):
            require(offset<=s.st_size,"Offset is past end of file.")
            os.lseek(fd,offset,os.SEEK_SET)
            data=os.read(fd,length)
            after=os.fstat(fd)
            require((s.st_size,s.st_mtime_ns)==(after.st_size,after.st_mtime_ns),"File changed during transfer; retry.")
            end=offset+len(data)
            return {"path":path,"base64":base64.b64encode(data).decode(),
                    "offset":offset,"next_offset":end if end<s.st_size else None,
                    "total_bytes":s.st_size,"mtime_ns":str(s.st_mtime_ns)}
    def write_text(self,n,path,text,expected_sha256):
        ps=parts(path); data=text.encode("utf-8")
        require(len(data)<=MAX_FILE and "\x00" not in text,"Text exceeds size limit or contains NUL.")
        require(expected_sha256 is None or bool(re.fullmatch("[0-9a-f]{64}",expected_sha256)),"Expected hash must be SHA-256 or null.")
        with self.mutation(),self.directory(n,"/".join(ps[:-1]),True) as fd:
            name=ps[-1]; orig=None
            try:
                old=os.open(name,FILE_FLAGS,dir_fd=fd)
            except FileNotFoundError:
                require(expected_sha256 is None,"File disappeared; read again.")
            except OSError as e:
                raise BridgeError("Unsafe or inaccessible destination.") from e
            else:
                with os.fdopen(old,"rb") as f:
                    orig=os.fstat(f.fileno())
                    require(stat.S_ISREG(orig.st_mode) and orig.st_nlink==1 and orig.st_size<=MAX_FILE,"Unsafe or oversized destination.")
                    old_data=f.read(MAX_FILE+1)
                    require(len(old_data)<=MAX_FILE and expected_sha256 is not None and sha(old_data)==expected_sha256,
                            "File already exists or changed; read it and supply its current hash.")
            temp=".compcommand-"+uuid.uuid4().hex
            try:
                tmp=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
                with os.fdopen(tmp,"wb") as f:
                    if orig: os.fchmod(f.fileno(),stat.S_IMODE(orig.st_mode)&0o777)
                    f.write(data); f.flush(); os.fsync(f.fileno())
                if orig is None:
                    os.link(temp,name,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
                else:
                    now=os.stat(name,dir_fd=fd,follow_symlinks=False)
                    require((orig.st_dev,orig.st_ino,orig.st_mtime_ns,orig.st_size,orig.st_nlink)==
                            (now.st_dev,now.st_ino,now.st_mtime_ns,now.st_size,now.st_nlink),
                            "Destination changed; read again.")
                    os.replace(temp,name,src_dir_fd=fd,dst_dir_fd=fd)
            except OSError as e:
                raise BridgeError("Could not commit file safely; read destination before retrying.") from e
            finally:
                try: os.unlink(temp,dir_fd=fd)
                except FileNotFoundError: pass
        return {"path":path,"sha256":sha(data),"bytes":len(data),"created":orig is None}
    def patch_text(self,n,path,old,new,expected_sha256):
        require(isinstance(old,str) and 0<len(old)<=MAX_FILE and isinstance(new,str) and len(new)<=MAX_FILE,
                "Patch requires nonempty old text and bounded new text.")
        current=self.read_text(n,path)
        require(expected_sha256==current["sha256"],"File changed; read it again.")
        require(current["text"].count(old)==1,"Old text must appear exactly once; choose a more specific block.")
        return self.write_text(n,path,current["text"].replace(old,new,1),expected_sha256)
    def mkdir(self,n,path):
        ps=parts(path)
        with self.mutation(),self.directory(n,"/".join(ps[:-1]),True) as fd:
            try: os.mkdir(ps[-1],mode=0o700,dir_fd=fd)
            except OSError as e: raise BridgeError("Cannot create directory; destination may already exist.") from e
        return {"path":path,"created":True}
    def search_text(self,n,query,case_sensitive=True,path=""):
        require(isinstance(query,str) and 1<=len(query)<=256 and "\n" not in query,"Search for one literal string (1–256 characters).")
        self.workspace(n); parts(path,True)
        matches=[]; files=0; consumed=0; directories=0; cut=False
        pending=[path]
        term=query if case_sensitive else query.casefold()
        while pending and files<500 and directories<200 and consumed<12*MAX_FILE and len(matches)<100:
            directory=pending.pop(); directories+=1
            try: listing=self.list_files(n,directory,0,200)
            except BridgeError:
                if directory==path: raise
                continue
            if listing["next_offset"] is not None or listing["truncated"]: cut=True
            for entry in listing["entries"]:
                rel="/".join(filter(None,[directory,entry["name"]]))
                if entry["type"]=="directory": pending.append(rel); continue
                if files>=500 or consumed>=12*MAX_FILE or len(matches)>=100:
                    cut=True; break
                files+=1
                if entry["bytes"]>MAX_FILE: continue
                try: r=self.read_text(n,rel)
                except BridgeError: continue
                consumed+=r["bytes"]
                for line_num,line in enumerate(r["text"].splitlines(),1):
                    if term in (line if case_sensitive else line.casefold()):
                        matches.append({"path":rel,"line":line_num,"text":line[:300]})
                        if len(matches)>=100: cut=True; break
        return {"matches":matches,"files_examined":files,"truncated":cut or bool(pending) or consumed>=12*MAX_FILE}
    def audit(self,operation,success,workspace=None):
        # No contents, paths, query strings, arguments or credentials.
        with (self.state/"audit.jsonl").open("a",encoding="utf-8") as f:
            fcntl.flock(f,fcntl.LOCK_EX)
            f.write(json.dumps({"time":time.time(),"operation":operation,"success":success,
                                "workspace":workspace if workspace in self.roots else None})+"\n")
