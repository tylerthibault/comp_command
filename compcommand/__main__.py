"""Local owner CLI and stdio entrypoint."""
import argparse
import json
import os
from pathlib import Path
import sys
from .core import Bridge, BridgeError, MAX_FILE, default_config, private_dir, require
from .jobs import Jobs, dump_atomic, ACTIVE, JOB_ID
from . import __version__

def save_config(path,data):
    require(len(json.dumps(data).encode("utf-8"))<=MAX_FILE,"Configuration exceeds size limit.")
    dump_atomic(path,data)

def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(prog="compcommand")
    parser.add_argument("--config",type=Path,default=default_config())
    parser.add_argument("--version",action="version",version=__version__)
    sub=parser.add_subparsers(dest="command",required=True)
    setup=sub.add_parser("setup",help="Create one owner-selected workspace (read-only by default).")
    setup.add_argument("--workspace",required=True)
    setup.add_argument("--root",required=True,type=Path)
    setup.add_argument("--writable",action="store_true")
    extra=sub.add_parser("workspace-add",help="Locally authorize an additional specific project.")
    extra.add_argument("--workspace",required=True)
    extra.add_argument("--root",required=True,type=Path)
    extra.add_argument("--writable",action="store_true")
    sub.add_parser("doctor")
    sub.add_parser("serve",help="Start an MCP stdio server; no network port.")
    sub.add_parser("jobs")
    dashboard=sub.add_parser("dashboard",help="Open the owner-only dashboard on a loopback address.")
    dashboard.add_argument("--no-browser",action="store_true")
    connection=sub.add_parser("connect",help="Start the configured official tunnel (local only).")
    connection.add_argument("--client",type=Path,help="Absolute trusted tunnel-client executable path.")
    connection.add_argument("--profile",default="compcommand")
    connection.add_argument("--reconnect",type=int,default=3,help="Bounded retries after an established session exits (0–5).")
    combined=sub.add_parser("start",help="Start the owner dashboard and secure tunnel together.")
    combined.add_argument("--no-browser",action="store_true",help="Keep the dashboard local without opening a browser.")
    combined.add_argument("--client",type=Path,help="Absolute trusted tunnel-client executable path.")
    combined.add_argument("--profile",default="compcommand")
    combined.add_argument("--reconnect",type=int,default=3,help="Bounded retries after an established session exits (0–5).")
    permit=sub.add_parser("workspace-permission",help="Change file access for an existing workspace locally.")
    permit.add_argument("--workspace",required=True)
    permit.add_argument("--mode",choices=("read-only","writable"),required=True)
    remove=sub.add_parser("workspace-remove",help="Revoke workspace access; never delete project files.")
    remove.add_argument("--workspace",required=True)
    remove_task=sub.add_parser("task-remove",help="Revoke a named task; active jobs must be cancelled separately.")
    remove_task.add_argument("--workspace",required=True)
    remove_task.add_argument("--name",required=True)
    media=sub.add_parser("media-configure",help="Locally enable optional media inspection for one project.")
    media.add_argument("--workspace",required=True)
    media.add_argument("--ffmpeg",type=Path,required=True)
    media.add_argument("--ffprobe",type=Path,required=True)
    media.add_argument("--whisper-cli",type=Path)
    media.add_argument("--whisper-model",type=Path)
    media_off=sub.add_parser("media-disable",help="Revoke local media tools for a project.")
    media_off.add_argument("--workspace",required=True)
    add=sub.add_parser("task-add",help="Locally configure a fixed command. No remote command arguments.")
    add.add_argument("--workspace",required=True)
    add.add_argument("--name",required=True)
    add.add_argument("--timeout",type=int,default=300)
    add.add_argument("--auto-approve",action="store_true")
    add.add_argument("--replace",action="store_true")
    add.add_argument("--env",action="append",default=[],metavar="NAME=VALUE",
                     help="Fixed allowlisted build variable; never enter a credential.")
    add.add_argument("argv",nargs=argparse.REMAINDER)
    inspect=sub.add_parser("inspect",help="Show exact current command and approval policy for a job.")
    inspect.add_argument("job")
    for name in ("approve","cancel","status","output","_worker"):
        p=sub.add_parser(name); p.add_argument("job")
    args=parser.parse_args()
    cfg=args.config.expanduser().absolute()
    try:
        if args.command=="setup":
            from .core import NAME,within
            private_dir(cfg.parent)
            require(NAME.fullmatch(args.workspace),"Invalid workspace name.")
            require(not cfg.exists() and not cfg.is_symlink(),"Configuration exists; edit locally rather than replacing it.")
            root=args.root.expanduser().resolve(strict=True)
            require(root.is_dir() and root.stat().st_uid==os.getuid() and
                    not within(Path.home().resolve(),root) and not within(cfg.parent,root)
                    and not within(root,cfg.parent) and not within(Path(__file__).resolve().parent,root),
                    "Choose a specific, owner-owned project directory outside config and the runtime.")
            result={"version":1,"workspaces":{args.workspace:{"root":str(root),"writable":args.writable,"tasks":{}}}}
            fd=os.open(cfg,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,"w") as f: json.dump(result,f,indent=2); f.write("\n")
            b=Bridge(cfg)
            print(json.dumps({"created":str(cfg),"workspaces":b.workspaces()},indent=2)); return
        if args.command in {"dashboard","start"} and not cfg.exists() and not cfg.is_symlink():
            # First-run GUI setup starts with an empty authorization list.
            # Never replace an existing file (including symlinks).
            require(cfg.parent.resolve()==cfg.parent,"Use the real, non-symlinked config directory.")
            private_dir(cfg.parent)
            try:
                fd=os.open(cfg,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            except FileExistsError:
                pass  # Another owner-local launcher created it; validate below.
            else:
                with os.fdopen(fd,"w") as f:
                    json.dump({"version":1,"workspaces":{}},f,indent=2); f.write("\n")
        b=Bridge(cfg)
        if args.command=="dashboard":
            from .dashboard import serve_dashboard
            serve_dashboard(cfg,open_browser=not args.no_browser); return
        if args.command=="start":
            from .launcher import start
            sys.exit(start(cfg,args.client,args.profile,args.reconnect,open_browser=not args.no_browser))
        if args.command=="connect":
            from .connection import connect
            sys.exit(connect(args.client,args.profile,args.reconnect))
        if args.command in {"workspace-permission","workspace-remove","task-remove"}:
            with b.mutation():
                b=Bridge(cfg)
                _,workspace=b.workspace(args.workspace,allow_unavailable=True)
                if args.command in {"workspace-remove","task-remove"}:
                    jobs=Jobs(b)
                    for file in jobs.dir.glob("*.json"):
                        if not JOB_ID.fullmatch(file.stem): continue
                        job=jobs._get(file.stem)
                        require(not (job["workspace"]==args.workspace and job["status"] in ACTIVE and
                                     (args.command=="workspace-remove" or job["task"]==args.name)),
                                "Cancel or finish active jobs before removing authorization.")
                if args.command=="workspace-permission":
                    workspace["writable"]=args.mode=="writable"
                elif args.command=="workspace-remove":
                    del b.data["workspaces"][args.workspace]
                else:
                    require(args.name in workspace.get("tasks",{}),"Unknown task.")
                    del workspace["tasks"][args.name]
                save_config(cfg,b.data)
            print(json.dumps({"workspaces":Bridge(cfg).workspaces()},indent=2)); return
        if args.command in {"media-configure","media-disable"}:
            with b.mutation():
                b=Bridge(cfg); _,workspace=b.workspace(args.workspace,allow_unavailable=True)
                if args.command=="media-disable":
                    workspace.pop("media",None)
                else:
                    require(bool(args.whisper_cli)==bool(args.whisper_model),"Whisper executable and model are an optional pair.")
                    from .media import _owner_path
                    media={}
                    for name,path in (("ffmpeg",args.ffmpeg),("ffprobe",args.ffprobe),("whisper_cli",args.whisper_cli),("whisper_model",args.whisper_model)):
                        if path is None: continue
                        path=path.expanduser()
                        require(len(str(path))<=2048,"Media path is too long.")
                        _owner_path(b,str(path),name,name!="whisper_model")
                        require(name!="whisper_cli" or path.name=="whisper-cli","Select the local whisper.cpp whisper-cli executable.")
                        media[name]=str(path)
                    workspace["media"]=media
                save_config(cfg,b.data)
            print(json.dumps({"workspaces":Bridge(cfg).workspaces()},indent=2)); return
        if args.command=="workspace-add":
            from .core import NAME,within
            root=args.root.expanduser().resolve(strict=True)
            require(NAME.fullmatch(args.workspace) and root.is_dir() and root.stat().st_uid==os.getuid() and
                    not within(Path.home().resolve(),root) and not within(cfg.parent,root)
                    and not within(root,cfg.parent) and not within(Path(__file__).resolve().parent,root),
                    "Choose a valid workspace name and specific, owner-owned project directory.")
            with b.mutation():
                b=Bridge(cfg)
                require(args.workspace not in b.roots and len(b.roots)<32 and
                        not any(within(root,p) or within(p,root) for p,_ in b.roots.values()),
                        "Workspace name already exists, overlaps an existing root, or limit reached.")
                b.data["workspaces"][args.workspace]={"root":str(root),"writable":args.writable,"tasks":{}}
                save_config(cfg,b.data)
            print(json.dumps({"workspaces":Bridge(cfg).workspaces()},indent=2)); return
        if args.command=="task-add":
            from .core import NAME,TASK_ENV_KEYS
            command=args.argv[1:] if args.argv[:1]==["--"] else args.argv
            require(NAME.fullmatch(args.name) and 1<=len(command)<=64 and 1<=args.timeout<=3600 and
                    len(command[0])<=2048 and os.path.isabs(command[0]) and os.access(command[0],os.X_OK) and
                    Path(command[0]).is_file() and all(len(x)<=2048 and "\x00" not in x for x in command),
                    "Use a valid task name, an existing absolute executable, and 1–3600 second timeout.")
            env={}
            for entry in args.env:
                key,sep,value=entry.partition("=")
                require(sep and key in TASK_ENV_KEYS and key not in env and len(value)<=4096 and "\x00" not in value,
                        "Invalid, duplicate, or unapproved build environment variable.")
                env[key]=value
            with b.mutation():
                b=Bridge(cfg)
                _,workspace=b.workspace(args.workspace)
                tasks=workspace.setdefault("tasks",{})
                require(args.name not in tasks or args.replace,"Task already exists; use --replace explicitly.")
                require(len(tasks)<32 or args.name in tasks,"Workspace already has 32 tasks.")
                tasks[args.name]={"argv":command,"timeout_sec":args.timeout,"auto_approve":args.auto_approve,"env":env}
                save_config(cfg,b.data)
            Bridge(cfg)
            print(json.dumps({"workspace":args.workspace,"task":args.name,"argv":command,
                              "auto_approve":args.auto_approve,"env_names":sorted(env)},indent=2)); return
        if args.command=="serve":
            from .server import make_server
            make_server(cfg).run(transport="stdio"); return
        if args.command=="doctor":
            from .server import make_server
            make_server(cfg)
            print(json.dumps({"version":__version__,"config":str(cfg),"workspaces":b.workspaces(),"transport":"stdio","ok":True},indent=2)); return
        jobs=Jobs(b)
        if args.command=="_worker": jobs.worker(args.job); return
        if args.command=="jobs": result=jobs.list(local=True)
        elif args.command=="inspect":
            job=jobs._get(args.job); root,t,signature=jobs._task(job["workspace"],job["task"])
            result={**jobs.status(args.job),"root":str(root),"argv":t["argv"],
                    "timeout_sec":t.get("timeout_sec",300),"auto_approve":t.get("auto_approve",False),
                    "same_policy":signature==job["signature"],"env_names":sorted(t.get("env",{}))}
        elif args.command=="approve": result=jobs.approve(args.job)
        elif args.command=="cancel": result=jobs.cancel(args.job,local=True)
        elif args.command=="status": result=jobs.status(args.job,local=True)
        elif args.command=="output": result=jobs.output(args.job,local=True)
        print(json.dumps(result,indent=2))
    except (BridgeError,OSError) as e:
        print(f"CompCommand: {e}",file=sys.stderr); sys.exit(1)
def start_main():
    """Optional installed ccstart entry point."""
    sys.argv[1:1] = ['start']
    main()

if __name__=="__main__": main()
