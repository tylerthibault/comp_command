"""Real loopback HTTP dashboard and owner approval integration tests."""
import base64
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlencode, urlsplit

from compcommand.core import Bridge, BridgeError
from compcommand.dashboard import create_dashboard, _workspace_revision
from compcommand.jobs import Jobs


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()/"project"; self.root.mkdir()
        private=self.root.parent/"private"; private.mkdir(mode=0o700)
        self.cfg=private/"config.json"
        self.body={"version":1,"workspaces":{"demo":{"root":str(self.root),"writable":False,"tasks":{
            "test":{"argv":[sys.executable,"-c","print('<script>dashboard test</script>')"],"timeout_sec":10}}}}}
        self.save()
        self.server=create_dashboard(self.cfg)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def save(self):
        self.cfg.write_text(json.dumps(self.body)); self.cfg.chmod(0o600)

    def close_server(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(timeout=3)

    def request(self,method="GET",path="/",body=None,headers=None,authenticate=True):
        conn=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=10)
        try:
            hdr={}
            if authenticate:
                hdr["Authorization"] = "Basic " + base64.b64encode(("owner:"+self.server.owner_password).encode()).decode()
            hdr.update(headers or {})
            conn.request(method,path,body=body,headers=hdr)
            reply=conn.getresponse()
            return reply.status,reply.read().decode(),dict(reply.getheaders())
        finally: conn.close()

    def post(self, action, *, csrf=None, headers=None, authenticate=True, **data):
        if action in {"workspace_policy", "register_task", "edit_task", "remove_task", "configure_media", "remove_media"} and "revision" not in data:
            data["revision"] = _workspace_revision(Bridge(self.cfg),data["workspace"])
        form=urlencode({"action":action,"csrf":self.server.csrf if csrf is None else csrf,**data})
        hdr={"Content-Type":"application/x-www-form-urlencoded","Origin":self.server.url.rstrip("/")}
        hdr.update(headers or {})
        return self.request("POST",body=form,headers=hdr,authenticate=authenticate)

    def wait(self,jid):
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            j=Jobs(Bridge(self.cfg)).status(jid,local=True)
            if j['status'] in {'succeeded','failed','launch_failed','timed_out','cancelled'}:
                return j
            time.sleep(.05)
        self.fail('Job never finished.')

    def test_loopback_dashboard_render_security_headers(self):
        self.assertEqual(self.server.server_address[0],"127.0.0.1")
        self.assertGreater(self.server.server_port,0)
        response,text,headers=self.request()
        self.assertEqual(response,200)
        self.assertIn("COMP</span>COMMAND",text)
        self.assertIn("demo",text); self.assertIn("Read-only",text)
        self.assertIn("Local approval",text); self.assertIn("Register a project",text)
        self.assertIn("&lt;script&gt;dashboard test&lt;/script&gt;",text)
        self.assertNotIn("<script>dashboard test</script>",text)
        self.assertEqual(headers["X-Frame-Options"],"DENY")
        self.assertEqual(headers["Cache-Control"],"no-store")
        self.assertEqual(headers["Referrer-Policy"],"same-origin")
        self.assertIn("default-src 'none'",headers["Content-Security-Policy"])

    def test_visual_owner_only_session(self):
        from test_visual import FakeBrowser
        from compcommand.visual import client
        self.server.visual.browser_factory=FakeBrowser
        self.assertIn("Visual Control",self.request(path="/visual")[1])
        self.assertEqual(self.request(path="/visual",authenticate=False)[0],401)
        self.assertEqual(self.post("visual_browser",url="https://example.com",consent="yes",csrf="wrong")[0],403)
        self.assertEqual(self.post("visual_browser",url="https://example.com")[0],400)
        self.assertFalse(client(Bridge(self.cfg),"status")["active"])
        self.assertEqual(self.post("visual_browser",url="https://example.com",consent="yes")[0],303)
        self.assertTrue(client(Bridge(self.cfg),"status")["paused"])
        self.assertEqual(self.post("visual_resume")[0],303)
        self.assertFalse(client(Bridge(self.cfg),"status")["paused"])
        self.assertEqual(self.post("visual_pause")[0],303)
        self.assertTrue(client(Bridge(self.cfg),"status")["paused"])
        self.assertEqual(self.post("visual_stop")[0],303)
        self.assertFalse(client(Bridge(self.cfg),"status")["active"])

    def test_local_owner_session_authentication(self):
        status,text,headers=self.request(authenticate=False)
        self.assertEqual(status,401)
        self.assertIn("Basic",headers["WWW-Authenticate"])
        self.assertNotIn(self.server.csrf,text); self.assertNotIn(self.server.owner_password,text)
        self.assertNotIn(str(self.root),text)
        self.assertEqual(self.request(headers={"Authorization":"Basic bm90OnZhbGlk"})[0],401)
        self.assertEqual(self.request(headers={"Authorization":"Basic !invalid"})[0],401)
        job=Jobs(Bridge(self.cfg)).request("demo","test"); jid=job["id"]
        status,text,_=self.request(path=f"/job?id={jid}",authenticate=False)
        self.assertEqual(status,401); self.assertNotIn("dashboard test",text)
        self.assertEqual(self.post("approve",job=jid,authenticate=False)[0],401)
        self.assertEqual(Jobs(Bridge(self.cfg)).status(jid)["status"],"pending_approval")
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",authenticate=False)[0],401)
        self.assertFalse(Bridge(self.cfg).workspace("demo")[1]["writable"])

    def test_unavailable_workspace_owner_revoke(self):
        # Owner controls remain available even if an external project volume disappears.
        self.root.rmdir()
        response,text,_=self.request()
        self.assertEqual(response,200); self.assertIn("Unavailable",text)
        with self.assertRaises(BridgeError): Bridge(self.cfg).workspace("demo")
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="remove")[0],303)
        self.assertNotIn("demo",Bridge(self.cfg).roots)

    def test_same_origin_csrf_and_host_enforced(self):
        self.assertEqual(self.request(headers={"Host":"attacker.example"})[0],403)
        self.assertEqual(self.request(headers={"Sec-Fetch-Site":"cross-site"})[0],403)
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",csrf="invalid")[0],403)
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",headers={"Origin":"https://attacker.example"})[0],403)
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",headers={"Origin":""})[0],403)
        self.assertEqual(self.request("POST",body="action=approve",headers={"Content-Type":"application/x-www-form-urlencoded"})[0],403)
        self.assertFalse(Bridge(self.cfg).workspace("demo")[1]["writable"])

    def test_privacy_mode_null_origin_requires_same_origin_and_csrf(self):
        for site in (None,"cross-site","same-site","none"):
            hdr={"Origin":"null"}
            if site: hdr["Sec-Fetch-Site"]=site
            self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",headers=hdr)[0],403)
        hdr={"Origin":"null","Sec-Fetch-Site":"same-origin"}
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",headers=hdr,authenticate=False)[0],401)
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",headers=hdr,csrf="invalid")[0],403)
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",headers={"Origin":"https://attacker.example","Sec-Fetch-Site":"same-origin"})[0],403)
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable",headers=hdr)[0],303)
        self.assertTrue(Bridge(self.cfg).workspace("demo")[1]["writable"])

    def test_register_workspace_policy_remove_and_scope(self):
        project=self.root.parent/"second"; project.mkdir()
        self.assertEqual(self.post("register_workspace",name="next",root=str(project))[0],303)
        self.assertFalse(Bridge(self.cfg).workspace("next")[1]["writable"])
        self.assertEqual(self.post("workspace_policy",workspace="next",policy="writable")[0],303)
        self.assertTrue(Bridge(self.cfg).workspace("next")[1]["writable"])
        self.assertEqual(self.post("register_workspace",name="too_broad",root=str(self.root.parent),writable="yes")[0],400)
        self.assertEqual(self.post("register_workspace",name="danger",root=str(Path.home()),writable="yes")[0],400)
        self.assertEqual(self.post("register_workspace",name="duplicate",root=str(project))[0],400)
        self.assertEqual(self.post("workspace_policy",workspace="next",policy="remove")[0],303)
        self.assertNotIn("next",Bridge(self.cfg).roots); self.assertTrue(project.exists())

    def test_stale_workspace_revision_refused(self):
        old = _workspace_revision(Bridge(self.cfg), "demo")
        self.assertEqual(self.post("workspace_policy", workspace="demo", policy="writable")[0],303)
        result=self.post("workspace_policy",workspace="demo",policy="remove",revision=old)
        self.assertEqual(result[0],400); self.assertIn("Workspace authorization changed",result[1])
        self.assertIn("demo",Bridge(self.cfg).roots)

    def test_media_owner_configuration_enable_disable_and_validation(self):
        # Fake executable paths are valid for configuration only; actual media module checks again at use.
        model=self.root.parent/"model.bin"; model.write_bytes(b"test model")
        whisper=self.root.parent/"whisper-cli"; whisper.write_text("#!/bin/sh\nexit 0\n"); whisper.chmod(0o700)
        valid={"workspace":"demo","ffmpeg":sys.executable,"ffprobe":sys.executable}
        invalid=dict(valid,ffprobe="relative")
        self.assertEqual(self.post("configure_media",**invalid)[0],400)
        invalid=dict(valid,ffmpeg=str(model))
        self.assertEqual(self.post("configure_media",**invalid)[0],400)
        self.assertEqual(self.post("configure_media",whisper_cli=str(whisper),**valid)[0],400)
        self.assertEqual(self.post("configure_media",whisper_model=str(model),**valid)[0],400)
        self.assertEqual(self.post("configure_media",whisper_cli=sys.executable,whisper_model=str(model),**valid)[0],400)
        local_exe=self.root/"ffmpeg"; local_exe.write_text("#!/bin/sh\nexit 0\n"); local_exe.chmod(0o700)
        self.assertEqual(self.post("configure_media",**dict(valid,ffmpeg=str(local_exe)))[0],400)
        self.assertEqual(self.post("configure_media",whisper_cli=str(whisper),whisper_model=str(model),**valid)[0],303)
        media=Bridge(self.cfg).workspace("demo")[1]["media"]
        self.assertEqual(media["whisper_model"],str(model))
        response,text,_=self.request()
        self.assertEqual(response,200); self.assertIn("Media inspection · Enabled",text)
        stale = _workspace_revision(Bridge(self.cfg),"demo")
        self.assertEqual(self.post("configure_media",**valid)[0],303)
        self.assertNotIn("whisper_model",Bridge(self.cfg).workspace("demo")[1]["media"])
        self.assertEqual(self.post("remove_media",workspace="demo",revision=stale)[0],400)
        self.assertEqual(self.post("remove_media",workspace="demo")[0],303)
        self.assertNotIn("media",Bridge(self.cfg).workspace("demo")[1])
        self.assertIn("Media inspection · Not configured",self.request()[1])

    def test_register_task_fixed_args_and_explicit_auto_approval(self):
        data={"workspace":"demo","name":"build","argv":json.dumps([sys.executable,"-c","print('build')"]),"timeout":"15","env":"{\"CI\":\"true\"}"}
        self.assertEqual(self.post("register_task",**data)[0],303)
        w=Bridge(self.cfg).workspace("demo")[1]
        self.assertFalse(w["tasks"]["build"]["auto_approve"])
        self.assertEqual(w["tasks"]["build"]["env"],{"CI":"true"})
        self.assertEqual(self.post("register_task",**data)[0],400)
        self.assertEqual(self.post("register_task",replace="yes",auto_approve="yes",**data)[0],303)
        self.assertTrue(Bridge(self.cfg).workspace("demo")[1]["tasks"]["build"]["auto_approve"])
        bad=dict(data,name="invalid",argv='["git","status"]')
        self.assertEqual(self.post("register_task",**bad)[0],400)
        bad=dict(data,name="invalid",env='{"CONTROL_PLANE_API_KEY":"never"}')
        self.assertEqual(self.post("register_task",**bad)[0],400)
        self.assertEqual(self.post("remove_task",workspace="demo",name="build")[0],303)
        self.assertNotIn("build",Bridge(self.cfg).workspace("demo")[1]["tasks"])

    def test_edit_existing_task_approval_and_command(self):
        self.body["workspaces"]["demo"]["tasks"]["test"]["env"]={"CI":"true"}
        self.save()
        original=Bridge(self.cfg).workspace("demo")[1]["tasks"]["test"]
        path="/task?workspace=demo&name=test"
        self.assertEqual(self.request(path=path,authenticate=False)[0],401)
        result=self.request(path=path)
        self.assertEqual(result[0],200)
        self.assertIn("Edit task: test",result[1])
        self.assertIn("&lt;script&gt;dashboard test&lt;/script&gt;",result[1])
        self.assertIn("&quot;CI&quot;: &quot;true&quot;",result[1])
        self.assertIn("Save task changes",result[1])
        fields=dict(workspace="demo",name="test",argv=json.dumps(original["argv"]),
                    env=json.dumps(original["env"]),timeout="10")
        self.assertEqual(self.post("edit_task",authenticate=False,**fields)[0],401)
        self.assertEqual(self.post("edit_task",csrf="bad",**fields)[0],403)
        self.assertEqual(self.post("edit_task",headers={"Origin":"https://example.test"},**fields)[0],403)
        self.assertEqual(self.post("edit_task",**dict(fields,name="missing"))[0],400)
        self.assertEqual(self.post("edit_task",**dict(fields,argv='["git","status"]'))[0],400)
        self.assertEqual(self.post("edit_task",**dict(fields,env='{"API_KEY":"no"}'))[0],400)
        self.assertEqual(Bridge(self.cfg).workspace("demo")[1]["tasks"],{"test":original})
        pending=Jobs(Bridge(self.cfg)).request("demo","test")
        self.assertEqual(self.post("edit_task",auto_approve="yes",**fields)[0],400)
        self.assertEqual(Jobs(Bridge(self.cfg)).status(pending["id"])["status"],"pending_approval")
        Jobs(Bridge(self.cfg)).cancel(pending["id"],local=True)
        stale=_workspace_revision(Bridge(self.cfg),"demo")
        self.assertEqual(self.post("edit_task",auto_approve="yes",**fields)[0],303)
        updated=Bridge(self.cfg).workspace("demo")[1]["tasks"]
        self.assertEqual(updated,{"test":dict(original,auto_approve=True)})
        self.assertIn("Auto-approved",self.request()[1])
        self.assertIn('name="auto_approve" value="yes" checked', self.request(path=path)[1])
        self.assertEqual(self.post("edit_task",revision=stale,**fields)[0],400)
        new=Jobs(Bridge(self.cfg)).request("demo","test")
        self.assertNotEqual(new["status"],"pending_approval")
        self.assertEqual(self.wait(new["id"])["status"],"succeeded")
        changed=dict(fields,argv=json.dumps([sys.executable,"-c","print('edited')"]),timeout="22")
        self.assertEqual(self.post("edit_task",**changed)[0],303)
        task=Bridge(self.cfg).workspace("demo")[1]["tasks"]["test"]
        self.assertEqual(task,{"argv":json.loads(changed["argv"]),"env":{"CI":"true"},"timeout_sec":22,"auto_approve":False})
        self.assertEqual(Jobs(Bridge(self.cfg)).request("demo","test")["status"],"pending_approval")
        self.assertFalse(Bridge(self.cfg).workspace("demo")[1]["writable"])

    def test_wizard_review_atomic_setup_and_exact_named_task(self):
        import re
        project=self.root.parent/"wizard-project";project.mkdir()
        st=project.stat();identity=json.dumps([st.st_dev,st.st_ino])
        self.assertEqual(self.request(path="/setup",authenticate=False)[0],401)
        self.assertEqual(self.request(path="/setup")[0],200)
        self.assertEqual(self.post("wizard_project",name="new-project",root=str(project))[0],200)
        form=dict(name="new-project",root=str(project),identity=identity,revision="",access="writable",
                  media="yes",ffmpeg=sys.executable,ffprobe=sys.executable,
                  task_name="local-test",task_executable=sys.executable,task_args="-c\nprint('hello')",
                  task_timeout="30",task_env="CI=true")
        self.assertEqual(self.post("wizard_review",**dict(form,task_env="API_KEY=private"))[0],400)
        status,html,_=self.post("wizard_review",**form)
        self.assertEqual(status,200);self.assertIn("Review and authorize",html)
        self.assertIn("local-test",html);self.assertIn("Owner approval",html)
        self.assertNotIn("new-project",Bridge(self.cfg).roots)
        draft=re.search(r'name="draft" value="([^"]+)"',html).group(1)
        self.assertEqual(self.post("wizard_commit",draft=draft)[0],400)
        self.assertEqual(self.post("wizard_commit",draft=draft,confirm="yes",csrf="bad")[0],403)
        self.assertNotIn("new-project",Bridge(self.cfg).roots)
        self.assertEqual(self.post("wizard_commit",draft=draft,confirm="yes")[0],303)
        policy=Bridge(self.cfg).workspace("new-project")[1]
        self.assertTrue(policy["writable"]);self.assertIn("media",policy)
        self.assertEqual(policy["tasks"]["local-test"],{"argv":[sys.executable,"-c","print('hello')"],"timeout_sec":30,"env":{"CI":"true"},"auto_approve":False})
        self.assertEqual(self.post("wizard_commit",draft=draft,confirm="yes")[0],400)
        job=Jobs(Bridge(self.cfg)).request("new-project","local-test")
        self.assertEqual(job["status"],"pending_approval")

    def test_wizard_existing_project_preserves_tasks_and_refuses_stale_review(self):
        import re
        old=Bridge(self.cfg).workspace("demo")[1]
        self.assertIn("Existing tasks will be preserved",self.request(path="/setup?workspace=demo")[1])
        st=self.root.stat()
        form=dict(name="demo",root=str(self.root),identity=json.dumps([st.st_dev,st.st_ino]),
                  revision=_workspace_revision(Bridge(self.cfg),"demo"),access="writable")
        status,html,_=self.post("wizard_review",**form);self.assertEqual(status,200)
        draft=re.search(r'name="draft" value="([^"]+)"',html).group(1)
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="writable")[0],303)
        self.assertEqual(self.post("wizard_commit",draft=draft,confirm="yes")[0],400)
        form.update(revision=_workspace_revision(Bridge(self.cfg),"demo"),access="read-only")
        status,html,_=self.post("wizard_review",**form);self.assertEqual(status,200)
        draft=re.search(r'name="draft" value="([^"]+)"',html).group(1)
        self.assertEqual(self.post("wizard_commit",draft=draft,confirm="yes")[0],303)
        policy=Bridge(self.cfg).workspace("demo")[1]
        self.assertFalse(policy["writable"]);self.assertEqual(policy["tasks"],old["tasks"])
        self.assertEqual(self.post("wizard_project",name="unsafe",root=str(Path.home()))[0],400)
        self.assertEqual(self.post("wizard_project",name="overlap",root=str(self.root))[0],400)

    def test_inspect_approve_runs_exact_task_and_escapes_output(self):
        job=Jobs(Bridge(self.cfg)).request("demo","test"); jid=job["id"]
        self.assertEqual(job["status"],"pending_approval")
        response,text,_=self.request(path=f"/job?id={jid}")
        self.assertEqual(response,200); self.assertIn("Approve exact command",text)
        self.assertIn("Exact current argument array",text); self.assertIn("&lt;script&gt;dashboard test&lt;/script&gt;",text)
        response,_,headers=self.post("approve",job=jid)
        self.assertEqual(response,303); self.assertEqual(headers["Location"],f"/job?id={jid}")
        self.assertEqual(self.wait(jid)["status"],"succeeded")
        response,text,_=self.request(path=f"/job?id={jid}")
        self.assertEqual(response,200); self.assertIn("Captured output",text)
        self.assertIn("&lt;script&gt;dashboard test&lt;/script&gt;",text)
        self.assertNotIn("<script>",text); self.assertNotIn("Approve exact command",text)

    def test_pending_cancel_and_changed_policy(self):
        jobs=Jobs(Bridge(self.cfg)); jid=jobs.request("demo","test")["id"]
        self.assertEqual(self.post("workspace_policy",workspace="demo",policy="remove")[0],400)
        self.assertEqual(self.post("remove_task",workspace="demo",name="test")[0],400)
        self.body["workspaces"]["demo"]["tasks"]["test"]["argv"]=[sys.executable,"-c","print('different')"]
        self.save()
        response,text,_=self.request(path=f"/job?id={jid}")
        self.assertEqual(response,200); self.assertIn("Original task policy changed",text)
        self.assertNotIn("Approve exact command",text)
        self.assertEqual(self.post("approve",job=jid)[0],400)
        self.assertEqual(self.post("cancel",job=jid)[0],303)
        self.assertEqual(jobs.status(jid,local=True)["status"],"cancelled")

    def test_invalid_job_and_form(self):
        self.assertEqual(self.request(path="/job?id=../../config.json")[0],400)
        self.assertEqual(self.request(path="/unknown")[0],404)
        self.assertEqual(self.post("arbitrary_command",argv="rm -rf /")[0],400)
        self.assertEqual(self.post("approve",job="../config.json")[0],400)
        self.assertEqual(self.request("POST",body="a"*(64*1024+1),headers={"Origin":self.server.url.rstrip('/'),"Content-Type":"application/x-www-form-urlencoded"})[0],400)
        self.assertEqual(self.request("POST",body=f"csrf={self.server.csrf}&csrf=extra",headers={"Origin":self.server.url.rstrip('/'),"Content-Type":"application/x-www-form-urlencoded"})[0],400)

if __name__=="__main__": unittest.main()
