"""Owner-only loopback dashboard. Never exported over MCP or another listener."""
import base64
import binascii
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
import json
import os
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

from . import __version__
from .core import Bridge, BridgeError, MAX_FILE, NAME, TASK_ENV_KEYS, require, sha, within
from .jobs import ACTIVE, JOB_ID, Jobs, dump_atomic
from .dashboard_session import DashboardSession, open_dashboard_browser
from .updates import Updates

MAX_FORM = 64 * 1024


def esc(value):
    return html.escape(str(value), quote=True)


def _one(form, name, default=None):
    values = form.get(name, [])
    require(len(values) <= 1, "Ambiguous form field.")
    return values[0] if values else default


def _flag(form, name):
    value = _one(form, name)
    require(value in (None, "yes"), "Invalid checkbox value.")
    return value == "yes"


def _save_config(bridge):
    require(len(json.dumps(bridge.data).encode("utf-8")) <= MAX_FILE,
            "Configuration would exceed the allowed size.")
    dump_atomic(bridge.config, bridge.data)


def _workspace_revision(b, name):
    root, w = b.workspace(name, allow_unavailable=True)
    return sha(json.dumps([str(root), b.roots[name][1], w], sort_keys=True).encode())


def _require_current(b, name, form):
    require(_one(form, "revision", "") == _workspace_revision(b, name),
            "Workspace authorization changed since this form was opened. Refresh and review it again.")


def _has_active_jobs(bridge, workspace, task=None):
    # Jobs.list() returns at most 100 rows; older active jobs must still block revocation.
    jobs = Jobs(bridge)
    for p in jobs.dir.glob("*.json"):
        if not JOB_ID.fullmatch(p.stem): continue
        j = jobs._get(p.stem)
        if j["workspace"] == workspace and (task is None or j["task"] == task) and j["status"] in ACTIVE:
            return True
    return False


def _register_workspace(config, form):
    name = _one(form, "name", "")
    path = _one(form, "root", "")
    require(NAME.fullmatch(name) and path and len(path) <= 2048, "Enter a valid workspace name and path.")
    root = Path(path).expanduser()
    require(root.is_absolute(), "Enter an absolute project directory.")
    root = root.resolve(strict=True)
    require(root.is_dir() and root.stat().st_uid == os.getuid(), "Project must be an owner-owned directory.")
    b = Bridge(config)
    with b.mutation():
        b = Bridge(config)
        require(not within(Path.home().resolve(), root) and not within(b.config.parent, root)
                and not within(root, b.config.parent) and not within(Path(__file__).resolve().parent, root),
                "Choose a specific project folder outside home root, configuration, and runtime.")
        require(name not in b.roots and len(b.roots) < 32 and
                not any(within(root, p) or within(p, root) for p, _ in b.roots.values()),
                "Workspace name exists, overlaps another project, or the limit has been reached.")
        b.data["workspaces"][name] = {"root": str(root), "writable": _flag(form, "writable"), "tasks": {}}
        _save_config(b)
    return "Workspace registered."


def _workspace_policy(config, form):
    name = _one(form, "workspace", "")
    policy = _one(form, "policy", "")
    require(policy in {"read-only", "writable", "remove"}, "Unknown workspace policy.")
    b = Bridge(config)
    with b.mutation():
        b = Bridge(config)
        _, w = b.workspace(name, allow_unavailable=True)
        _require_current(b, name, form)
        if policy == "remove":
            require(not _has_active_jobs(b, name),
                    "Cancel or finish active jobs before removing this workspace.")
            del b.data["workspaces"][name]
        else:
            w["writable"] = policy == "writable"
        _save_config(b)
    return "Workspace authorization updated. No project files were deleted."


def _register_task(config, form, *, editing=False):
    workspace = _one(form, "workspace", "")
    name = _one(form, "name", "")
    require(NAME.fullmatch(name), "Invalid task name.")
    try:
        argv = json.loads(_one(form, "argv", ""))
        env = json.loads(_one(form, "env", "{}") or "{}")
        timeout = int(_one(form, "timeout", "300"))
    except (ValueError, TypeError):
        raise BridgeError("Use a JSON argument array, JSON environment object and integer timeout.") from None
    require(isinstance(argv, list) and 1 <= len(argv) <= 64 and
            all(isinstance(x, str) and len(x) <= 2048 and "\x00" not in x for x in argv)
            and os.path.isabs(argv[0]) and os.access(argv[0], os.X_OK) and Path(argv[0]).is_file()
            and 1 <= timeout <= 3600, "Use an existing absolute executable, up to 64 fixed arguments, and a 1–3600 second timeout.")
    require(isinstance(env, dict) and all(k in TASK_ENV_KEYS and isinstance(v, str) and len(v) <= 4096 and "\x00" not in v
                for k, v in env.items()), "Environment accepts only allowlisted build variables. Do not put in credentials.")
    b = Bridge(config)
    with b.mutation():
        b = Bridge(config)
        _, w = b.workspace(workspace, allow_unavailable=True)
        _require_current(b, workspace, form)
        tasks = w.setdefault("tasks", {})
        if editing:
            require(name in tasks, "Unknown task. Refresh the dashboard.")
            require(not _has_active_jobs(b, workspace, name),
                    "Cancel or finish active jobs before editing this task.")
        else:
            require(name not in tasks or _flag(form, "replace"), "Task exists; check Replace to change it explicitly.")
        require(len(tasks) < 32 or name in tasks, "Workspace already has 32 tasks.")
        tasks[name] = {"argv": argv, "env": env, "timeout_sec": timeout, "auto_approve": _flag(form, "auto_approve")}
        _save_config(b)
    return "Existing task updated." if editing else "Fixed owner task saved."


def _edit_task(config, form):
    return _register_task(config, form, editing=True)


def _remove_task(config, form):
    workspace = _one(form, "workspace", "")
    name = _one(form, "name", "")
    b = Bridge(config)
    with b.mutation():
        b = Bridge(config)
        _, w = b.workspace(workspace, allow_unavailable=True)
        _require_current(b, workspace, form)
        require(name in w.get("tasks", {}), "Unknown task.")
        require(not _has_active_jobs(b, workspace, name), "Cancel or finish active jobs before removing this task.")
        del w["tasks"][name]
        _save_config(b)
    return "Task authorization removed."


def _media_path(value, executable=True):
    require(isinstance(value, str) and 0 < len(value) <= 2048 and not any(ord(c) < 32 or ord(c) == 127 for c in value)
            and os.path.isabs(value) and Path(value).is_file() and os.access(value, os.X_OK if executable else os.R_OK),
            "Configure existing absolute paths to local executables and a readable model file.")
    return value


def _configure_media(config, form):
    from .media import _owner_path
    workspace = _one(form, "workspace", "")
    settings = {key: _media_path(_one(form, key, "")) for key in ("ffmpeg", "ffprobe")}
    cli = _one(form, "whisper_cli", "")
    model = _one(form, "whisper_model", "")
    require(bool(cli) == bool(model), "Local Whisper requires both its executable and model file, or neither.")
    if cli:
        require(Path(cli).name == "whisper-cli", "Choose the offline whisper.cpp whisper-cli executable.")
        settings["whisper_cli"] = _media_path(cli)
        settings["whisper_model"] = _media_path(model, executable=False)
    b = Bridge(config)
    with b.mutation():
        b = Bridge(config)
        _, w = b.workspace(workspace, allow_unavailable=True)
        _require_current(b, workspace, form)
        for key, value in settings.items():
            _owner_path(b, value, key, executable=key != "whisper_model")
        w["media"] = settings
        _save_config(b)
    return "Local media inspection authorized."


def _remove_media(config, form):
    workspace = _one(form, "workspace", "")
    b = Bridge(config)
    with b.mutation():
        b = Bridge(config)
        _, w = b.workspace(workspace, allow_unavailable=True)
        _require_current(b, workspace, form)
        require("media" in w, "Media inspection is not configured.")
        del w["media"]
        _save_config(b)
    return "Media inspection authorization removed."


STYLE = '''
.task-row{border:1px solid var(--line);border-radius:8px;padding:12px;margin:8px 0}.task-row details{margin-bottom:0}.task-approval{background:#14273a;border:1px solid var(--line);border-radius:8px;padding:12px;margin:8px 0}.task-approval h3{margin-bottom:10px}.task-approval p{margin-bottom:0}
.wizard-progress{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-bottom:20px}.wizard-progress span{border-bottom:3px solid #35465a;padding:9px 4px;color:#9db0c5;font-size:13px}.wizard-progress span.active{border-color:#56d9de;color:#e2ffff;font-weight:700}.wizard-progress span.done{border-color:#528b77;color:#a9dfcb}.wizard h3{margin-top:16px}.wizard-choice{display:flex;align-items:start;gap:10px;padding:10px;border:1px solid #35465a;border-radius:8px;cursor:pointer}.wizard-choice span{display:grid;gap:3px}.wizard-choice small,.wizard-review-task small{color:#a6b6c8;font-weight:400}.wizard-folders{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:6px;max-height:270px;overflow:auto;border:1px solid #35465a;padding:10px;margin:12px 0}.wizard-folder{display:flex;justify-content:space-between;gap:10px;background:#163045;padding:9px;border-radius:6px}.wizard-review-task{padding:10px;border-bottom:1px solid #344557}

:root{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color-scheme:dark;--bg:#0b111b;--card:#111c2b;--line:#25364a;--muted:#94a7bd;--accent:#56d9de;--purple:#b79aff;--text:#e9f0f8}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at top left,#14283b,var(--bg) 50%);color:var(--text);min-height:100vh}main{max-width:1100px;margin:auto;padding:30px 24px 60px}header{display:flex;align-items:center;justify-content:space-between;gap:16px}header h1{font-weight:750;font-size:31px;letter-spacing:-1px;margin:8px 0}.mark{color:var(--accent)}.brand{font-size:12px;letter-spacing:3px;font-weight:700;color:var(--purple)}p{line-height:1.5}.muted{color:var(--muted);font-size:13px}.tag{font-size:12px;color:var(--muted);padding:5px 9px;border:1px solid var(--line);border-radius:6px;white-space:nowrap}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;margin:15px 0;padding:20px;overflow:auto}.workspace{border-bottom:1px solid var(--line);padding:15px 0}.workspace:last-child{border:0}.row{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.stack{display:grid;gap:8px}.actions{display:flex;gap:7px;flex-wrap:wrap}.inline{display:inline}.good{color:#7de5a4}.warn{color:#ffcb78}h2{font-size:19px;margin-top:0}h3{font-size:16px;margin:0}a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}button,.button{font:inherit;color:var(--text);background:#24354a;border:1px solid #415672;border-radius:7px;padding:8px 13px;cursor:pointer;text-decoration:none;display:inline-block}button:hover,.button:hover{background:#304760;text-decoration:none}.primary{background:#15686f;border-color:#3eabb0;font-weight:650}.danger{border-color:#8f4456;color:#ffb5c2}input:not([type=checkbox]),select,textarea{width:100%;padding:8px 10px;background:#0c1420;color:var(--text);border:1px solid var(--line);border-radius:6px;font:inherit}label{display:block;font-size:13px;font-weight:600}.field{display:grid;gap:5px}textarea,code,pre{font-family:ui-monospace,SFMono-Regular,Consolas,monospace}textarea{min-height:66px;font-size:12px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}details{margin:13px 0}summary{cursor:pointer;color:var(--accent);font-weight:600}table{width:100%;border-collapse:collapse;font-size:13px;text-align:left}th{color:var(--muted);font-weight:600}td,th{padding:10px 8px;border-bottom:1px solid var(--line)}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#080e18;padding:12px;border-radius:6px;margin:7px 0;font-size:12px}code{overflow-wrap:anywhere;color:#d9c6ff}.flash{border:1px solid #367a70;background:#102b2a;padding:12px;border-radius:8px}.error{border-color:#9b4c5f;background:#321d27}footer{font-size:12px;color:var(--muted);margin-top:24px}.title{margin:0;color:var(--muted)}.job-status{font-weight:600}@media(max-width:650px){.grid{grid-template-columns:1fr}main{padding:16px}header{align-items:start;flex-direction:column}.card{padding:14px}.table{overflow:auto}}
'''


def _page(title, body):
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)} · CompCommand</title><style>{STYLE}</style></head><body><main>'
            '<header><div><div class="brand">PRIVATE DEVELOPMENT BRIDGE</div><h1><span class="mark">COMP</span>COMMAND</h1>'
            f'<p class="title">Owner control panel</p></div><span class="tag good">● Local session · v{esc(__version__)}</span></header>'
            + body + '<footer>Local device only. Remote MCP clients cannot change permissions or approve jobs. '
            'Approved tasks run with your account privileges, not in an OS sandbox. Same-account local processes are not a security boundary.</footer></main></body></html>')


def _form(token, action, hidden=None, body="", inline=False):
    hidden = dict(hidden or {})
    hidden.update(csrf=token, action=action)
    fields = "".join(f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">' for k, v in hidden.items())
    return f'<form method="post" action="/" class="{"inline" if inline else "stack"}">{fields}{body}</form>'


def _button(text, css=""):
    return f'<button type="submit" class="{esc(css)}">{esc(text)}</button>'


def _task_panel(token, workspace, tasks, revision):
    html_parts = []
    for name, task in sorted(tasks.items()):
        auth = "Auto-approved" if task.get("auto_approve", False) else "Local approval"
        edit_url = esc(urlencode({"workspace":workspace, "name":name}))
        html_parts.append(f'<div class="task-row"><div class="row"><div><strong>{esc(name)}</strong> '
                          f'<span class="tag {"good" if task.get("auto_approve", False) else "warn"}">{esc(auth)}</span></div>'
                          f'<a class="button" href="/task?{edit_url}" aria-label="Edit task {esc(name)}">Edit task</a></div>'
                          '<details><summary>Command details</summary>'
                          f'<p class="muted">Exact argv · timeout {task.get("timeout_sec",300)} s</p>'
                          f'<pre>{esc(json.dumps(task["argv"], ensure_ascii=False, indent=2))}</pre>'
                          f'<p class="muted">Build variables: {esc(", ".join(sorted(task.get("env",{}))) or "none")}</p>'
                          + _form(token, "remove_task", {"workspace":workspace,"name":name,"revision":revision}, _button("Revoke task", "danger")) + '</details></div>')
    if not tasks: html_parts.append('<p class="muted">No approved tasks configured.</p>')
    form = ('<label class="field">Task name<input name="name" required maxlength="64" placeholder="test"></label>'
            '<label class="field">Exact arguments as JSON array<textarea name="argv" required placeholder=\'["/usr/bin/git","status","--short"]\'></textarea></label>'
            '<label class="field">Timeout seconds<input name="timeout" type="number" min="1" max="3600" value="300" required></label>'
            '<label class="field">Optional build variables as JSON object<textarea name="env">{}</textarea></label>'
            '<p class="muted">No shell command string. Each argument is fixed; use an absolute executable. Never enter API keys or credentials. '
            'The allowlisted command may execute code outside this project under your OS account.</p>'
            '<label><input type="checkbox" name="replace" value="yes"> Explicitly replace an existing task with this name</label>'
            '<label><input type="checkbox" name="auto_approve" value="yes"> Allow this exact task to start without future approval</label>'
            + _button("Register fixed task", "primary"))
    html_parts.append('<details><summary>Register a task</summary>' + _form(token,"register_task",{"workspace":workspace,"revision":revision},form) + '</details>')
    return "".join(html_parts)


def _task_edit_page(b, token, workspace, name):
    _, policy = b.workspace(workspace, allow_unavailable=True)
    require(name in policy.get("tasks", {}), "Unknown task.")
    task = policy["tasks"][name]
    checked = " checked" if task.get("auto_approve", False) else ""
    body = (f'<section class="card"><div class="row"><h2>Edit task: {esc(name)}</h2>'
            '<a class="button" href="/">Cancel</a></div>'
            f'<p class="muted">Project: <strong>{esc(workspace)}</strong>. Edit the existing task without changing its name.</p>')
    form = ('<label class="field">Exact arguments as JSON array'
            f'<textarea name="argv" required>{esc(json.dumps(task["argv"], ensure_ascii=False, indent=2))}</textarea></label>'
            '<label class="field">Timeout seconds'
            f'<input name="timeout" type="number" min="1" max="3600" value="{task.get("timeout_sec",300)}" required></label>'
            '<label class="field">Optional build variables as JSON object'
            f'<textarea name="env">{esc(json.dumps(task.get("env",{}), ensure_ascii=False, indent=2))}</textarea></label>'
            '<p class="muted">Use an absolute executable and fixed arguments. Never include credentials.</p>'
            '<div class="task-approval"><h3>Approval mode</h3>'
            f'<label><input type="checkbox" name="auto_approve" value="yes"{checked}> Allow this exact task to start without future approval</label>'
            '<p class="muted">Only enable for tasks you trust. The command can run changed project code outside this project with your account privileges. Existing jobs must finish or be cancelled before changes can be saved.</p></div>'
            + _button("Save task changes", "primary"))
    return _page("Edit task", body + _form(token, "edit_task",
                    {"workspace":workspace, "name":name, "revision":_workspace_revision(b, workspace)}, form) + '</section>')


def _media_panel(token, workspace, media, revision):
    settings = media if isinstance(media, dict) else {}
    status = "Enabled" if settings else "Not configured"
    form = ('<p class="muted">Optional project-local media inspection. Use paths to trusted, locally installed tools only. '
            'This does not install dependencies, download a model, or grant access to arbitrary media outside the project. '
            'Only configure programs you trust to run with your account privileges.</p>'
            '<div class="grid">')
    for key, label, hint, required in (
            ("ffmpeg", "FFmpeg executable", "/opt/homebrew/bin/ffmpeg", True),
            ("ffprobe", "FFprobe executable", "/opt/homebrew/bin/ffprobe", True),
            ("whisper_cli", "Optional Whisper CLI", "/opt/homebrew/bin/whisper-cli", False),
            ("whisper_model", "Optional Whisper model", "/Users/me/Models/ggml-base.en.bin", False)):
        form += (f'<label class="field">{esc(label)}<input name="{key}" maxlength="2048" '
                 f'value="{esc(settings.get(key,""))}" placeholder="{esc(hint)}" {"required" if required else ""}></label>')
    form += ('</div><p class="muted">Whisper transcription is offline and optional. Supply both its executable and model or leave both blank.</p>'
             + _button("Save media authorization", "primary"))
    hidden={"workspace":workspace,"revision":revision}
    return (f'<details><summary>Media inspection · {status}</summary>'
            + _form(token,"configure_media",hidden,form)
            + (_form(token,"remove_media",hidden,_button("Revoke media authorization","danger")) if settings else "")
            + '</details>')


def _workspace_panel(b, token):
    out = ['<section class="card"><div class="row"><h2>Projects</h2><div class="actions"><span class="tag">' + str(len(b.roots)) + ' authorized</span><a class="button primary" href="/setup">+ Project setup wizard</a></div></div>']
    for w in b.workspaces():
        name = w["name"]; root, policy = b.workspace(name, allow_unavailable=True); writable = w["writable"]
        availability = '<span class="tag warn">Unavailable</span>' if not w.get("available", True) else ""
        revision = _workspace_revision(b, name)
        out.append(f'<div class="workspace"><div class="row"><div><h3>{esc(name)} <span class="tag {"good" if writable else ""}">{"Editable files" if writable else "Read-only files"}</span> {availability}</h3>'
                   f'<p class="muted"><code>{esc(root)}</code></p></div><div class="actions">'
                   + _form(token,"workspace_policy",{"workspace":name,"policy":"read-only" if writable else "writable","revision":revision},
                           _button("Make read-only" if writable else "Allow edits"),inline=True)
                   + f'<a class="button" href="/setup?{esc(urlencode({"workspace":name}))}">Setup wizard</a>' + _form(token,"workspace_policy",{"workspace":name,"policy":"remove","revision":revision},_button("Remove access","danger"),inline=True)
                   + '</div></div>' + _task_panel(token,name,policy.get("tasks",{}),revision) + _media_panel(token,name,policy.get("media"),revision) + '</div>')
    registration = ('<div class="grid"><label class="field">Project name<input name="name" maxlength="64" required placeholder="reelforge"></label>'
                    '<label class="field">Absolute project directory<input name="root" maxlength="2048" required placeholder="~/Developer/Project"></label></div>'
                    '<label><input type="checkbox" name="writable" value="yes"> Allow edits to approved project files</label>'
                    '<p class="muted">Only a specific project folder may be registered. Read-only is the default for file tools. Owner-approved tasks may still write files or run external commands under your OS account.</p>'
                    + _button("Register project","primary"))
    out.append('<details><summary>Register a project</summary>'+_form(token,"register_workspace",body=registration)+'</details></section>')
    return "".join(out)


def _jobs_panel(jobs, token):
    rows=jobs.list(local=True)
    pending=sum(j["status"]=="pending_approval" for j in rows)
    running=sum(j["status"] in {"queued","running","cancelling"} for j in rows)
    out=[f'<section class="card"><div class="row"><h2>Jobs <span class="tag warn">{pending} pending</span> <span class="tag">{running} active</span></h2><a class="button" href="/">Refresh</a></div>']
    if not rows: return out[0]+'<p class="muted">No jobs submitted yet.</p></section>'
    out.append('<div class="table"><table><thead><tr><th>Project</th><th>Task</th><th>Status</th><th>Submitted</th><th>Exit</th><th></th></tr></thead><tbody>')
    for j in rows:
        when=time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(j["created_at"]))
        status=esc(j["status"].replace("_"," ")); css="warn" if j["status"]=="pending_approval" else "good" if j["status"]=="succeeded" else ""
        out.append(f'<tr><td>{esc(j["workspace"])}</td><td>{esc(j["task"])}</td><td class="{css}">{status}</td><td>{esc(when)}</td><td>{esc(j["exit_code"] if j["exit_code"] is not None else "–")}</td>'
                   f'<td><a class="button" href="/job?{esc(urlencode({"id":j["id"]}))}">Inspect</a></td></tr>')
    out.append('</tbody></table></div></section>')
    return "".join(out)


def _job_panel(jobs, token, job_id, offset=0):
    row=jobs.status(job_id,local=True)
    out=[f'<p><a href="/">← All jobs and projects</a></p><section class="card"><div class="row"><h2>{esc(row["workspace"])} / {esc(row["task"])}</h2>'
         f'<span class="tag">{esc(row["status"].replace("_"," "))}</span></div><p class="muted">Job {esc(job_id)} · Exit code: {esc(row["exit_code"] if row["exit_code"] is not None else "–")}</p>']
    same=False
    try:
        stored=jobs._get(job_id)
        root, task, sig=jobs._task(row["workspace"],row["task"])
        same=sig==stored["signature"]
        out.append(f'<p class="muted">Working directory</p><code>{esc(root)}</code><p class="muted">Exact current argument array</p>'
                   f'<pre>{esc(json.dumps(task["argv"],ensure_ascii=False,indent=2))}</pre>'
                   f'<p class="muted">Timeout {task.get("timeout_sec",300)} seconds · Build variables: {esc(", ".join(sorted(task.get("env",{}))) or "none")} · '
                   f'{"Auto-approved" if task.get("auto_approve") else "Owner approval"}</p>')
    except BridgeError:
        out.append('<p class="warn">Task or workspace authorization is unavailable or was removed.</p>')
    if not same: out.append('<p class="warn">Original task policy changed. Cancel this job, then submit a new request.</p>')
    if row.get("warning"): out.append(f'<p class="warn">{esc(row["warning"])}</p>')
    out.append('<div class="actions">')
    if row["status"]=="pending_approval" and same:
        out.append(_form(token,"approve",{"job":job_id},_button("Approve exact command","primary"),inline=True))
    if row["status"] in ACTIVE:
        out.append(_form(token,"cancel",{"job":job_id},_button("Cancel job","danger"),inline=True))
    out.append(f'<a class="button" href="/job?{esc(urlencode({"id":job_id,"offset":offset}))}">Refresh</a></div></section>')
    output=jobs.output(job_id,offset,local=True)
    out.append('<section class="card"><h2>Captured output</h2><p class="muted">Bounded local output. Content is untrusted and may contain sensitive project data.</p>'
               f'<pre>{esc(output["text"] or "No output yet.")}</pre>')
    if output["output_truncated"]: out.append('<p class="warn">Output exceeded the job capture limit.</p>')
    if output["more_available"]:
        out.append(f'<a class="button" href="/job?{esc(urlencode({"id":job_id,"offset":output["next_offset"]}))}">Next output page</a>')
    out.append('</section>')
    return "".join(out)


def _updates_panel(server):
    state, message, version, commit = server.updates.snapshot()
    out = ['<section class="card"><div class="row"><h2>CompCommand updates</h2><a href="/">Dashboard</a></div>',
           f'<p>Running version <strong>{esc(__version__)}</strong></p>',
           '<p class="muted">Source: github.com/tylerthibault/comp_command · main. Only the local owner can install an update. Your projects, permissions and keys are retained.</p>',
           f'<p class="flash">{esc(message)}</p>']
    if version and commit:
        out.append(f'<p>Available version <strong>{esc(version)}</strong> · <code>{esc(commit)}</code></p>')
    if state == "available":
        out.append('<p>The installer runs repository-owned code and tests on your Mac. Only install a revision you trust. The previous runtime is retained.</p>')
        out.append(_form(server.csrf,"update_install",{"commit":commit},_button("Install update","primary")))
    elif state == "installed":
        if server.updates.restart is not None:
            out.append(_form(server.csrf,"update_restart",body=_button("Restart CompCommand","primary")))
        else:
            out.append('<p>Close the older ccr and ccw sessions, then launch ccstart once.</p>')
    elif state not in {"checking","installing","restarting"}:
        out.append(_form(server.csrf,"update_check",body=_button("Check for updates","primary")))
    if server.updates.log:
        out.append(f'<details><summary>Installer output</summary><pre>{esc(server.updates.log)}</pre></details>')
    out.append('<p><a class="button" href="/updates">Refresh status</a></p></section>')
    b = Bridge(server.config)
    jobs = Jobs(b)
    out.append('<section class="card"><h2>Project updates</h2><p class="muted">Use your existing registered update tasks. Review the exact command before it runs; no need to register it again.</p>')
    found = False
    for name,w in sorted(b.data["workspaces"].items()):
        for task,spec in sorted(w.get("tasks",{}).items()):
            if not task.startswith("update-") or task == "update-compcommand": continue
            found = True
            out.append(f'<div class="workspace"><h3>{esc(name)} · {esc(task)}</h3><pre>{esc(json.dumps(spec["argv"],ensure_ascii=False))}</pre>')
            if spec.get("auto_approve"):
                out.append('<p class="warn">This task is already configured for automatic approval; use the project wizard to require review before running.</p>')
            elif _has_active_jobs(b,name,task):
                active = next((jobs._get(p.stem) for p in jobs.dir.glob("*.json") if JOB_ID.fullmatch(p.stem) and
                               jobs._get(p.stem)["workspace"]==name and jobs._get(p.stem)["task"]==task and
                               jobs._get(p.stem)["status"] in ACTIVE),None)
                if active is not None:
                    out.append(f'<a class="button" href="/job?{esc(urlencode({"id":active["id"]}))}">View current update job</a>')
            else:
                out.append(_form(server.csrf,"project_update",{"workspace":name,"task":task,"revision":_workspace_revision(b,name)},_button("Prepare project update")))
            out.append("</div>")
    if not found: out.append('<p class="muted">No project update tasks are registered yet. Your CompCommand update above does not need one.</p>')
    out.append("</section>")
    return "".join(out)


def _visual_panel(server):
    from .native_visual import APPS
    status=server.visual.status()
    out=['<section class="card"><div class="row"><h2>Visual Control</h2><a href="/">Dashboard</a></div>',
        '<p class="muted">Browser and native-app control is separate from project permissions. Sessions last 15 minutes, begin paused, and require you to enable remote control locally. No existing browser profile or unrestricted desktop access.</p>']
    if status.get("active"):
        target=status.get("url",status.get("application",""))
        out.append(f'<p class="flash"><strong>{"Paused" if status.get("paused") else "Remote control enabled"}</strong> · {esc(target)} · {status["seconds_remaining"]} seconds left</p>')
        if status.get("paused"):
            out.append('<p>Sign in directly in the controlled window if needed. Then click Enable remote control below and return to the selected window. Never share passwords, two-factor codes, or other private information in chat.</p>')
            out.append(_form(server.csrf,"visual_resume",body=_button("Enable remote control","primary")))
        else:
            out.append(_form(server.csrf,"visual_pause",body=_button("Pause remote control","primary")))
        out.append(_form(server.csrf,"visual_stop",body=_button("Stop session","danger")))
        out.append('<p><a class="button" href="/visual">Refresh status</a></p>')
    else:
        out.append('<p class="tag">OFF · no remote visual access</p><h3>Browser</h3><p>Opens a new visible, temporary browser window. Only explicitly allowed HTTP(S) origins can load. No existing cookies or profile, file uploads, downloads, new tabs, or browser settings. Some sites require additional origins.</p>')
        out.append(_form(server.csrf,"visual_browser",body=('<label class="field">Start URL<input name="url" type="url" placeholder="https://example.com" required></label>'
            '<label class="field">Other approved origins (space-separated, optional)<input name="origins" placeholder="https://login.example.com"></label>'
            '<label><input type="checkbox" name="consent" value="yes" required> I authorize visual access to this temporary browser and its approved sites.</label>'
            +_button("Open controlled browser","primary"))))
        out.append('<h3>Native app (experimental, macOS)</h3><p>Open one supported application first, then grant macOS Accessibility permission only if prompted. Native control reads labels and interacts with selected accessibility controls, not the entire screen.</p>')
        options=''.join(f'<option value="{esc(k)}">{esc(v)}</option>' for k,v in APPS.items())
        out.append(_form(server.csrf,"visual_native",body=f'<label class="field">Running app<select name="app">{options}</select></label><label><input type="checkbox" name="consent" value="yes" required> I authorize interaction with this app’s supported controls.</label>'+_button("Prepare native session")))
    out.append('</section>')
    return ''.join(out)


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=False

    def __init__(self, config):
        self.config=Path(config).expanduser().absolute()
        Bridge(self.config)  # Validate before binding or launching the browser.
        from .wizard import Drafts
        self.setup_drafts=Drafts()
        self.updates=Updates(self.config)
        from .visual import Visual
        self.visual=Visual(self.config)
        self.csrf=secrets.token_urlsafe(32)
        self.owner_password=secrets.token_urlsafe(24)
        self._auth_value=("owner:"+self.owner_password).encode("ascii")
        super().__init__(("127.0.0.1",0), _DashboardHandler)
        self.authority=f"127.0.0.1:{self.server_port}"
        self.url=f"http://{self.authority}/"
        self.browser_session=DashboardSession(self.server_port)

    def server_bind(self):
        # HTTPServer.server_bind normally performs socket.getfqdn(host).
        # The owner dashboard is strictly IPv4 loopback and needs no reverse
        # DNS; hostname discovery may block on a Mac/offline resolver before
        # the combined launcher can even display its local session.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def server_close(self):
        if hasattr(self,"visual"): self.visual.close()
        if hasattr(self,"updates"): self.updates.close()
        if hasattr(self,"browser_session"):
            self.browser_session.close()
        super().server_close()


class _DashboardHandler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.0"
    server_version="CompCommand"
    sys_version=""

    def log_message(self, format, *args):
        # URLs, job IDs and error messages are never written into HTTP logs.
        pass

    def _headers(self, status=HTTPStatus.OK):
        self.send_response(status)
        if status==HTTPStatus.UNAUTHORIZED:
            self.send_header("WWW-Authenticate", 'Basic realm="CompCommand owner dashboard", charset="UTF-8"')
        self.send_header("Content-Type","text/html; charset=utf-8")
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        # no-referrer causes Chromium to send Origin: null on same-origin form POSTs.
        # Same-origin preserves the Origin header without sending referrers to other sites.
        self.send_header("Referrer-Policy","same-origin")
        self.send_header("Cross-Origin-Resource-Policy","same-origin")
        self.send_header("Connection","close")

    def _respond(self, content, status=HTTPStatus.OK):
        data=content.encode("utf-8")
        self._headers(status)
        self.send_header("Content-Length",str(len(data))); self.end_headers()
        self.wfile.write(data)

    def _error(self, message, status=HTTPStatus.BAD_REQUEST):
        self._respond(_page("Request refused",f'<section class="card"><p class="flash error">{esc(message)}</p><a href="/">Return to dashboard</a></section>'),status)

    def _valid_origin(self, post=False):
        host=self.headers.get_all("Host",[])
        if len(host)!=1 or host[0] not in (self.server.authority,self.server.browser_session.authority): return False
        if self.client_address[0]!="127.0.0.1": return False
        fetch_site=self.headers.get_all("Sec-Fetch-Site",[])
        if fetch_site not in ([],["same-origin"],["none"]): return False
        origins=self.headers.get_all("Origin",[])
        expected=[f"http://{host[0]}"]
        if not post:
            return not origins or origins==expected
        if origins==expected:
            return True
        # Privacy modes may suppress/null the Origin even on genuine same-origin
        # browser requests. Accept only an explicit browser-managed same-origin
        # fetch signal, never a different real origin, same-site or cross-site.
        # The caller must still authenticate and present the unpredictable CSRF token.
        return origins in ([],["null"]) and fetch_site==["same-origin"]

    def _authenticated(self):
        if self.server.browser_session.authenticated(self): return True
        # A fresh, random owner passcode is only printed in the launching terminal.
        # Loopback and CSRF alone cannot authenticate other local OS users.
        headers=self.headers.get_all("Authorization",[])
        if len(headers)!=1 or len(headers[0])>256:
            return False
        scheme, separator, value=headers[0].partition(" ")
        if not separator or scheme.lower()!="basic": return False
        try:
            supplied=base64.b64decode(value.encode("ascii"),validate=True)
        except (UnicodeError, ValueError, binascii.Error): return False
        return secrets.compare_digest(supplied,self.server._auth_value)

    def _main(self):
        b=Bridge(self.server.config)
        return _page("Dashboard",'<section class="card row"><div><h2>Visual Control</h2><p class="muted">Start, pause, or stop a controlled browser or native app.</p></div><a class="button primary" href="/visual">Visual Control</a></section><section class="card row"><div><h2>Software updates</h2><p class="muted">Install new CompCommand versions without registering tasks.</p></div><a class="button primary" href="/updates">Updates</a></section>'+_jobs_panel(Jobs(b),self.server.csrf)+_workspace_panel(b,self.server.csrf))

    def do_GET(self):
        try:
            if urlsplit(self.path).path=="/launch":
                self.server.browser_session.handle_launch(self); return
        except ValueError:
            self._error("Invalid dashboard URL."); return
        if not self._valid_origin():
            self._error("Only the direct local dashboard origin is permitted.",HTTPStatus.FORBIDDEN); return
        if not self._authenticated():
            self._error("Sign in with the owner passcode printed in your Terminal.",HTTPStatus.UNAUTHORIZED); return
        try:
            parsed=urlsplit(self.path)
            require(not parsed.scheme and not parsed.netloc, "Invalid dashboard URL.")
            if parsed.path=="/" and not parsed.query:
                self._respond(self._main())
            elif parsed.path=="/visual" and not parsed.query:
                self._respond(_page("Visual Control",_visual_panel(self.server)))
            elif parsed.path=="/updates" and not parsed.query:
                self._respond(_page("Updates", _updates_panel(self.server)))
            elif parsed.path=="/setup":
                from .wizard import start
                fields=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
                self._respond(start(self.server,fields))
            elif parsed.path=="/task":
                fields=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
                self._respond(_task_edit_page(Bridge(self.server.config),self.server.csrf,
                                        _one(fields,"workspace",""),_one(fields,"name","")))
            elif parsed.path=="/job":
                fields=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=2)
                jid=_one(fields,"id","")
                require(JOB_ID.fullmatch(jid),"Invalid job ID.")
                offset=int(_one(fields,"offset","0")); require(0<=offset<=1024*1024,"Invalid output offset.")
                self._respond(_page("Job",_job_panel(Jobs(Bridge(self.server.config)),self.server.csrf,jid,offset)))
            else:
                self._error("Page not found.",HTTPStatus.NOT_FOUND)
        except BridgeError as e: self._error(str(e))
        except (OSError, ValueError): self._error("Could not open requested data. Check local configuration.")

    def do_POST(self):
        if not self._valid_origin(post=True):
            self._error("Only a form from the local dashboard is permitted.",HTTPStatus.FORBIDDEN); return
        if not self._authenticated():
            self._error("Sign in with the owner passcode printed in your Terminal.",HTTPStatus.UNAUTHORIZED); return
        if self.path!="/": self._error("Page not found.",HTTPStatus.NOT_FOUND); return
        try:
            require(self.headers.get_all("Transfer-Encoding",[])==[],"Unsupported request encoding.")
            lengths=self.headers.get_all("Content-Length",[])
            require(len(lengths)==1 and lengths[0].isdigit(),"Invalid form length.")
            length=int(lengths[0]); require(0<length<=MAX_FORM,"Form exceeds size limit.")
            require(self.headers.get_content_type()=="application/x-www-form-urlencoded","Unsupported form encoding.")
            self.connection.settimeout(5)
            try: raw=self.rfile.read(length)
            except (OSError, TimeoutError): raise BridgeError("Incomplete form.") from None
            require(len(raw)==length,"Incomplete form.")
            form=parse_qs(raw.decode("utf-8"),keep_blank_values=True,max_num_fields=64)
            csrf=_one(form,"csrf","")
            if not secrets.compare_digest(csrf,self.server.csrf):
                self._error("Invalid dashboard form token.",HTTPStatus.FORBIDDEN); return
            action=_one(form,"action","")
            if action in ("visual_browser","visual_native","visual_pause","visual_resume","visual_stop"):
                if action in ("visual_browser","visual_native"):
                    require(_flag(form,"consent"),"Explicit owner visual control consent is required.")
                    require(self.server.updates.snapshot()[0] not in {"installing","restarting"},"Wait until the update completes.")
                    if action=="visual_browser":
                        self.server.visual.start_browser(_one(form,"url",""),_one(form,"origins",""))
                    else:
                        self.server.visual.start_native(_one(form,"app",""))
                elif action=="visual_pause": self.server.visual.pause(True)
                elif action=="visual_resume": self.server.visual.pause(False)
                else: self.server.visual.stop()
                location="/visual"
            elif action in ("update_check","update_install","update_restart"):
                if action in ("update_install","update_restart"):
                    self.server.visual.stop()
                updates = self.server.updates
                if action == "update_check": updates.check()
                elif action == "update_install": updates.install(_one(form,"commit",""))
                else:
                    restart = updates.request_restart()
                    try:
                        self._respond(_page("Restarting", '<section class="card"><h2>Restarting CompCommand</h2><p>The new dashboard will open automatically.</p></section>'))
                    finally: restart()
                    return
                location="/updates"
            elif action == "project_update":
                require(self.server.updates.snapshot()[0] not in {"installing","restarting"},
                        "Wait for the CompCommand update to finish.")
                name,task = _one(form,"workspace",""),_one(form,"task","")
                b = Bridge(self.server.config)
                _,w=b.workspace(name); _require_current(b,name,form)
                require(task.startswith("update-") and task!="update-compcommand" and task in w.get("tasks",{}) and
                        not w["tasks"][task].get("auto_approve"),"Choose an existing owner-reviewed project update task.")
                jobs=Jobs(b)
                _,_,signature=jobs._task(name,task)
                job=jobs.request(name,task,expected_signature=signature,force_manual=True,unique=True)
                location=f'/job?{urlencode({"id":job["id"]})}'
            elif action in ("wizard_project","wizard_review","wizard_commit"):
                from .wizard import options, review, commit
                if action=="wizard_project":
                    self._respond(options(self.server,_one(form,"name",""),_one(form,"root",""))); return
                if action=="wizard_review":
                    self._respond(review(self.server,form)); return
                commit(self.server,form); location="/"
            elif action in ("approve","cancel"):
                jid=_one(form,"job",""); require(JOB_ID.fullmatch(jid),"Invalid job ID.")
                jobs=Jobs(Bridge(self.server.config))
                if action=="approve":
                    require(self.server.updates.snapshot()[0] != "installing", "Wait for the software update to finish.")
                    jobs.approve(jid)
                else: jobs.cancel(jid,local=True)
                location=f'/job?{urlencode({"id":jid})}'
            elif action in {"register_workspace","workspace_policy","register_task","edit_task","remove_task","configure_media","remove_media"}:
                operations={"register_workspace":_register_workspace,"workspace_policy":_workspace_policy,
                            "register_task":_register_task,"edit_task":_edit_task,"remove_task":_remove_task,
                            "configure_media":_configure_media,"remove_media":_remove_media}
                operations[action](self.server.config,form)
                location="/"
            else: raise BridgeError("Unknown local dashboard action.")
            self._headers(HTTPStatus.SEE_OTHER); self.send_header("Location",location); self.send_header("Content-Length","0"); self.end_headers()
        except BridgeError as e: self._error(str(e))
        except (OSError,ValueError,TypeError,UnicodeError): self._error("Operation failed safely; check local configuration and form input.")


def create_dashboard(config):
    """Create a server for the local owner, bound to an ephemeral loopback port."""
    return _DashboardServer(config)


def serve_dashboard(config, open_browser=True):
    """Run the local owner dashboard until Ctrl+C. No network or MCP registration."""
    with create_dashboard(config) as server:
        open_dashboard_browser(server,open_browser)
        print("Press Ctrl+C to close.",flush=True)
        try: server.serve_forever(poll_interval=.25)
        except KeyboardInterrupt: pass
