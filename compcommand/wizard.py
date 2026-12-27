"""Owner-only project setup wizard. No changes until the final reviewed save."""
import copy
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import threading
import time
from urllib.parse import urlencode

from .core import Bridge, BridgeError, MAX_FILE, NAME, TASK_ENV_KEYS, require, within
from .dashboard import (_button, _flag, _form, _media_path, _one, _page,
                        _save_config, _workspace_revision, esc)
from .media import _owner_path

DRAFT_TTL = 1800
MAX_DRAFTS = 24
TOOL_PATH = "/opt/homebrew/opt/ffmpeg-full/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def _tool(name):
    # Fixed installed executable locations, not the project PATH.
    return shutil.which(name, path=TOOL_PATH) or ""


def _identity(path):
    st = path.stat()
    return (st.st_dev, st.st_ino)


def _validate_root(b, name, path, existing=False):
    require(NAME.fullmatch(name) and isinstance(path, str) and 0 < len(path) <= 2048,
            "Choose a valid project name and directory.")
    root = Path(path).expanduser()
    require(root.is_absolute(), "Choose an absolute project directory.")
    root = root.resolve(strict=True)
    require(root.is_dir() and root.stat().st_uid == os.getuid(), "Project must be an owner-owned directory.")
    require(not within(Path.home().resolve(), root) and not within(b.config.parent, root)
            and not within(root, b.config.parent) and not within(Path(__file__).resolve().parent, root)
            and root != Path("/"), "Choose a specific project directory outside home root, configuration and runtime.")
    if existing:
        require(name in b.roots and b.roots[name][0] == root and b.roots[name][1] == _identity(root),
                "Existing project directory changed. Refresh and review.")
    else:
        require(name not in b.roots and len(b.roots) < 32 and not any(
            within(root, p) or within(p, root) for p, _ in b.roots.values()),
            "Workspace name exists, overlaps another project, or the limit has been reached.")
    return root


def _presets(root):
    """Inspect only a bounded package manifest from the selected project; never run it."""
    result = {}
    git = _tool("git")
    if git and ((root / ".git").is_dir() or (root / ".git").is_file()):
        result["git-status"] = {"argv": [git, "status", "--short", "--branch"], "timeout_sec": 60, "env": {}, "auto_approve": False}
    npm = _tool("npm")
    manifest = root / "package.json"
    if npm and not manifest.is_symlink():
        try:
            fd = os.open(manifest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                st = os.fstat(f.fileno())
                require(stat.S_ISREG(st.st_mode) and st.st_size <= MAX_FILE, "Not a bounded package manifest.")
                raw = f.read(MAX_FILE + 1)
            if len(raw) <= MAX_FILE:
                scripts = json.loads(raw).get("scripts", {})
                if isinstance(scripts, dict):
                    for name in ("test", "build", "lint", "typecheck", "format:check"):
                        if isinstance(scripts.get(name), str):
                            result["npm-" + name.replace(":", "-")] = {
                                "argv": [npm, "run", name], "timeout_sec": 1800, "env": {}, "auto_approve": False}
        except (OSError, ValueError, AttributeError, TypeError, BridgeError):
            pass
    python = _tool("python3")
    if python and (root / "tests").is_dir():
        result["python-tests"] = {"argv": [python, "-m", "unittest", "discover", "-s", "tests"],
                                  "timeout_sec": 1800, "env": {}, "auto_approve": False}
    return result


def _task_validate(task):
    argv = task["argv"]
    require(isinstance(argv, list) and 1 <= len(argv) <= 64 and
            all(isinstance(x, str) and len(x) <= 2048 and "\x00" not in x for x in argv)
            and os.path.isabs(argv[0]) and os.access(argv[0], os.X_OK) and Path(argv[0]).is_file()
            and type(task["timeout_sec"]) is int and 1 <= task["timeout_sec"] <= 3600,
            "Choose an existing absolute executable, at most 64 fixed arguments, and timeout from 1 to 3600 seconds.")


def _media_validate(b, root, settings):
    for key, value in settings.items():
        actual = Path(_owner_path(b, value, key, executable=key != "whisper_model"))
        require(not within(actual, root) and not within(Path(os.path.normpath(value)), root),
                "Media executables and models must be outside the project and other editable workspaces.")
    if "whisper_cli" in settings:
        require(Path(settings["whisper_cli"]).name == "whisper-cli",
                "Choose the offline whisper.cpp whisper-cli executable.")


def _step_header(n, title, description):
    progress = "".join('<span class="{}">{}. {}</span>'.format(
        "active" if i == n else "done" if i < n else "", i, esc(label))
        for i, label in enumerate(("Project", "Permissions & tasks", "Review"), 1))
    return ('<p><a href="/">← Dashboard</a></p><section class="card wizard">'
            f'<div class="wizard-progress">{progress}</div>'
            f'<h2>{esc(title)}</h2><p class="muted">{esc(description)}</p>')


def _browse(path):
    """Only show directories, through the authenticated owner-local dashboard."""
    home = Path.home().resolve()
    folder = Path(path or str(home)).expanduser().resolve(strict=True)
    volumes = Path("/Volumes")
    allowed = within(folder, home) or volumes.exists() and within(folder, volumes.resolve())
    require(allowed and folder.is_dir(), "Browse your home folder or mounted volumes; an absolute folder can also be entered manually.")
    nodes = []
    try:
        for child in folder.iterdir():
            if child.name.startswith(".") or child.is_symlink():
                continue
            try:
                if child.is_dir() and child.stat().st_uid == os.getuid():
                    nodes.append(child)
            except OSError:
                continue
    except OSError:
        pass
    nodes.sort(key=lambda x: x.name.casefold())
    nav = []
    if folder != home and folder != volumes and (within(folder.parent, home) or volumes.exists() and within(folder.parent, volumes.resolve())):
        nav.append(f'<a class="button" href="/setup?{esc(urlencode({"directory":str(folder.parent)}))}">↑ Parent folder</a>')
    for path in (home, home / "Developer", home / "Documents", volumes):
        if path.is_dir():
            nav.append(f'<a class="button" href="/setup?{esc(urlencode({"directory":str(path)}))}">{esc(path.name or "Home")}</a>')
    listing = "".join(f'<a class="wizard-folder" href="/setup?{esc(urlencode({"directory":str(p)}))}">📁 {esc(p.name)} <span>›</span></a>' for p in nodes[:120])
    return folder, '<div class="actions">' + "".join(nav) + '</div><div class="wizard-folders">' + (listing or '<p class="muted">No subfolders to show.</p>') + '</div>' + ('<p class="muted">Showing the first 120 folders. You can enter the exact path below.</p>' if len(nodes) > 120 else '')


def start(server, query):
    b = Bridge(server.config)
    existing = _one(query, "workspace", "")
    if existing:
        root, _ = b.workspace(existing)
        return options(server, existing, str(root), _workspace_revision(b, existing))
    folder, listing = _browse(_one(query, "directory", ""))
    name = re.sub(r"[^A-Za-z0-9_-]", "-", folder.name).lower()[:64]
    name = "" if folder == Path.home().resolve() else name
    body = (_step_header(1, "Choose your project", "Browse to a specific folder, or paste its absolute path. No access is granted yet.")
            + f'<p class="muted">Browsing <code>{esc(folder)}</code></p>' + listing
            + _form(server.csrf, "wizard_project", body=
                    f'<label class="field">Project name<input name="name" required maxlength="64" value="{esc(name)}" placeholder="my-project"></label>'
                    f'<label class="field">Project directory<input name="root" required maxlength="2048" value="{esc(folder)}"></label>'
                    + _button("Next: permissions & tasks","primary")) + '</section>')
    return _page("Project setup", body)


def options(server, name, path, revision=""):
    b = Bridge(server.config)
    root = _validate_root(b, name, path, bool(revision))
    current = b.workspace(name)[1] if revision else {}
    if revision:
        require(revision == _workspace_revision(b, name), "Project authorization changed. Start the wizard again.")
    existing_tasks = current.get("tasks", {})
    media = current.get("media", {})
    presets = _presets(root)
    rows = []
    for key, task in presets.items():
        if key in existing_tasks:
            continue
        rows.append(f'<label class="wizard-choice"><input type="checkbox" name="preset_{esc(key)}" value="yes"><span><strong>{esc(key)}</strong><small><code>{esc(json.dumps(task["argv"]))}</code></small></span></label>')
    if existing_tasks:
        rows.insert(0, '<p class="good">Existing tasks will be preserved: ' + esc(", ".join(sorted(existing_tasks))) + '</p>')
    fields = [
        ("ffmpeg", "FFmpeg executable", media.get("ffmpeg", _tool("ffmpeg"))),
        ("ffprobe", "FFprobe executable", media.get("ffprobe", _tool("ffprobe"))),
        ("whisper_cli", "Optional Whisper executable", media.get("whisper_cli", "")),
        ("whisper_model", "Optional Whisper model path", media.get("whisper_model", "")),
    ]
    media_inputs = "".join(f'<label class="field">{esc(label)}<input name="{key}" maxlength="2048" value="{esc(value)}"></label>' for key,label,value in fields)
    writable = bool(current.get("writable"))
    html = (
        '<h3>1. File access</h3><p class="muted">Applies only inside the selected project. Protected paths stay blocked.</p>'
        f'<label class="wizard-choice"><input type="radio" name="access" value="read-only" {"checked" if not writable else ""}><span><strong>Read only</strong><small>Read, search and inspect files.</small></span></label>'
        f'<label class="wizard-choice"><input type="radio" name="access" value="writable" {"checked" if writable else ""}><span><strong>Read and edit</strong><small>Create, modify, rename, copy and move files; use recoverable Trash. No permanent remote delete.</small></span></label>'
        '<h3>2. Media inspection</h3>'
        f'<label class="wizard-choice"><input type="checkbox" name="media" value="yes" {"checked" if media else ""}><span><strong>Allow local video and audio inspection</strong><small>Metadata, timestamps, sampled frames, audio activity and optionally offline transcription.</small></span></label>'
        '<div class="grid">' + media_inputs + '</div><p class="muted">Tools must already be installed; model is optional. No paid API or download is started.</p>'
        '<h3>3. Reusable tasks</h3><p class="muted">Select detected project tasks. Every new task requires your local approval to run unless you explicitly allow unattended use below.</p>'
        + ("".join(rows) or '<p class="muted">No new standard tasks detected. Add a custom task below.</p>')
        + '<details open><summary>Add a custom task (optional)</summary>'
        '<div class="grid"><label class="field">Task name<input name="task_name" maxlength="64" placeholder="update-project"></label>'
        '<label class="field">Executable path<input name="task_executable" maxlength="2048" placeholder="e.g. /bin/bash"></label></div>'
        '<label class="field">Fixed arguments (one per line)<textarea name="task_args" placeholder="Full path to an existing script"></textarea></label>'
        '<label class="field">Optional build variables (NAME=value, one per line)<textarea name="task_env" placeholder="CI=true"></textarea></label><label class="field">Timeout (seconds)<input name="task_timeout" type="number" min="1" max="3600" value="1800"></label>'
        '<label><input type="checkbox" name="task_auto" value="yes"> Allow this custom task to run without my future approval (optional)</label>'
        '<p class="muted warn">A task executes with your OS account privileges, not within a file sandbox. Only authorize commands you trust. Do not enter API keys or secrets.</p></details>'
        + _button("Next: review access","primary"))
    hidden = {"name":name, "root":str(root), "revision":revision, "identity":json.dumps(_identity(root))}
    return _page("Project setup",_step_header(2,"Choose permissions and tasks",f"{name} · {root}") + _form(server.csrf,"wizard_review",hidden,html) + '</section>')


def review(server, form):
    b = Bridge(server.config)
    name, path, revision = _one(form,"name",""), _one(form,"root",""), _one(form,"revision","")
    root = _validate_root(b,name,path,bool(revision))
    require(json.loads(_one(form,"identity","[]")) == list(_identity(root)), "Project directory changed. Start again.")
    if revision:
        require(revision == _workspace_revision(b,name), "Project authorization changed. Start again.")
    current = copy.deepcopy(b.workspace(name)[1]) if revision else {"root":str(root),"tasks":{}}
    access = _one(form,"access","")
    require(access in ("read-only","writable"), "Choose a file access level.")
    current["writable"] = access == "writable"
    tasks = current.setdefault("tasks",{})
    presets = _presets(root)
    for key, task in presets.items():
        if _flag(form,"preset_"+key):
            require(key not in tasks,"A task already has that name; existing tasks cannot be replaced here.")
            _task_validate(task); tasks[key] = task
    # Refuse tampered or stale preset choices rather than silently dropping them.
    require(all(not k.startswith("preset_") or k[7:] in presets for k in form), "Detected tasks changed. Review again.")
    custom = _one(form,"task_name","").strip()
    exe = _one(form,"task_executable","").strip()
    args = _one(form,"task_args","")
    auto = _flag(form,"task_auto")
    env_text=_one(form,"task_env","")
    if custom or exe or args.strip() or auto or env_text.strip():
        require(NAME.fullmatch(custom) and custom not in tasks, "Choose a unique custom task name.")
        exe = str(Path(exe).expanduser())
        argv = [exe] + [str(Path(arg).expanduser()) if arg.startswith("~/") else arg for arg in args.splitlines() if arg != ""]
        env={}
        for line in env_text.splitlines():
            if not line.strip(): continue
            key,sep,value=line.partition("=")
            require(sep and key in TASK_ENV_KEYS and key not in env and len(value)<=4096 and "\x00" not in value,
                    "Build variables must be allowlisted and must not contain credentials.")
            env[key]=value
        task = {"argv":argv,"timeout_sec":int(_one(form,"task_timeout","1800")),"auto_approve":auto,"env":env}
        _task_validate(task); tasks[custom] = task
    require(len(tasks)<=32,"Too many tasks. A project supports up to 32.")
    if _flag(form,"media"):
        settings = {k:_media_path(str(Path(_one(form,k,"")).expanduser())) for k in ("ffmpeg","ffprobe")}
        cli, model = _one(form,"whisper_cli",""), _one(form,"whisper_model","")
        require(bool(cli)==bool(model),"Choose both local Whisper executable and model, or neither.")
        if cli:
            settings["whisper_cli"]=_media_path(str(Path(cli).expanduser()))
            settings["whisper_model"]=_media_path(str(Path(model).expanduser()),executable=False)
        _media_validate(b,root,settings);current["media"]=settings
    else:
        current.pop("media",None)
    draft = {"name":name,"root":str(root),"identity":_identity(root),"revision":revision,"policy":current,"expires":time.monotonic()+DRAFT_TTL}
    key = server.setup_drafts.add(draft)
    auth = "Read and edit" if current["writable"] else "Read only"
    media_review = ("<pre>"+esc(json.dumps(current["media"],indent=2))+"</pre>" if "media" in current else "<p>Disabled</p>")
    task_review = "".join(f'<div class="wizard-review-task"><strong>{esc(k)}</strong> <span class="tag {"warn" if t.get("auto_approve") else ""}">{"Unattended" if t.get("auto_approve") else "Owner approval"}</span><pre>{esc(json.dumps(t["argv"],ensure_ascii=False))}</pre><small>Timeout: {esc(t.get("timeout_sec",300))} seconds · Build variables: {esc(json.dumps(t.get("env",{}),ensure_ascii=False) if t.get("env") else "none")}</small></div>' for k,t in sorted(tasks.items())) or "<p>No tasks authorized.</p>"
    html = (_step_header(3,"Review and authorize","Confirm exactly which folder, tools and tasks may be used. Nothing has been saved yet.")
            + f'<h3>Project</h3><p><strong>{esc(name)}</strong><br><code>{esc(root)}</code></p><h3>File access</h3><p>{esc(auth)}</p><h3>Media inspection</h3>{media_review}<h3>Tasks</h3>{task_review}'
            + '<p class="warn">Task execution is not OS-sandboxed. Only authorize commands you trust, and retain manual approval for builds and installs unless you deliberately choose otherwise.</p>'
            + _form(server.csrf,"wizard_commit",{"draft":key},'<label><input type="checkbox" required name="confirm" value="yes"> I authorize the reviewed project configuration.</label>'+_button("Authorize project","primary"))
            + '<p><a href="/">Cancel without saving</a></p></section>')
    return _page("Review project",html)


class Drafts:
    def __init__(self):
        self.lock=threading.Lock();self.values={}
    def add(self,draft):
        with self.lock:
            self.values={k:v for k,v in self.values.items() if v["expires"]>time.monotonic()}
            while len(self.values)>=MAX_DRAFTS:
                self.values.pop(next(iter(self.values)))
            key=secrets.token_urlsafe(24); self.values[key]=draft;return key
    def take(self,key):
        with self.lock:
            draft=self.values.pop(key,None)
        require(draft and draft["expires"]>time.monotonic(),"Review expired or was already used. Open the wizard again.")
        return draft


def commit(server, form):
    require(_flag(form,"confirm"),"Confirm the reviewed authorization.")
    draft=server.setup_drafts.take(_one(form,"draft",""))
    b=Bridge(server.config)
    with b.mutation():
        b=Bridge(server.config)
        name, revision=draft["name"],draft["revision"]
        root=_validate_root(b,name,draft["root"],bool(revision))
        require(_identity(root)==draft["identity"],"Project directory changed since review.")
        if revision:
            require(revision==_workspace_revision(b,name),"Project configuration changed since review.")
        policy=draft["policy"]
        old_tasks=b.workspace(name)[1].get("tasks",{}) if revision else {}
        for key,task in policy.get("tasks",{}).items():
            if key not in old_tasks: _task_validate(task)
        if "media" in policy:
            _media_validate(b,root,policy["media"])
        b.data["workspaces"][name]=policy
        _save_config(b)
