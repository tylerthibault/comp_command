"""Owner-local automatic sign-in and combined launcher integration tests."""
import base64
import html
import http.client
import json
import os
from pathlib import Path
import re
import signal
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlencode, urlsplit

from compcommand.dashboard import create_dashboard
from compcommand.dashboard_session import COOKIE_NAME, open_dashboard_browser
from compcommand.core import Bridge

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


class LocalDashboardSession(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name).resolve()
        self.base = base
        self.project = base/"project"; self.project.mkdir()
        private = base/"private"; private.mkdir(mode=0o700)
        self.config = private/"config.json"
        self.config.write_text(json.dumps({"version":1,"workspaces":{"demo":{
            "root":str(self.project),"writable":False,"tasks":{}}}}))
        self.config.chmod(0o600)
        self.dashboard = create_dashboard(self.config)
        self.worker = threading.Thread(target=self.dashboard.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_dashboard)

    def stop_dashboard(self):
        self.dashboard.shutdown(); self.worker.join(timeout=5); self.dashboard.server_close()

    def request(self, path="/", *, method="GET", body=None, headers=None, browser=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.dashboard.server_port, timeout=5)
        try:
            hdr={"Host":self.dashboard.browser_session.authority if browser else self.dashboard.authority}
            hdr.update(headers or {})
            conn.request(method,path,body=body,headers=hdr)
            res=conn.getresponse()
            return res.status, dict(res.getheaders()), res.read().decode()
        finally:
            conn.close()

    def token_url(self):
        uri=self.dashboard.browser_session.launch_file()
        file=Path(unquote(urlsplit(uri).path))
        self.assertEqual(file.stat().st_mode & 0o777,0o600)
        self.assertEqual(file.parent.stat().st_mode & 0o777,0o700)
        content=file.read_text()
        url=html.unescape(re.search(r'url=([^"]+)"',content).group(1))
        self.assertNotIn(self.dashboard.browser_session._token,uri)
        return url, file

    def test_secure_bootstrap_and_csrf(self):
        url, file=self.token_url(); parsed=urlsplit(url); path=parsed.path+"?"+parsed.query
        self.assertEqual(self.request()[0],401)
        self.assertEqual(self.request("/launch?token=wrong")[0],403)
        self.assertEqual(self.request(path,browser=False)[0],403)
        self.assertEqual(self.request(path,headers={"Sec-Fetch-Mode":"cors","Sec-Fetch-Dest":"empty"})[0],403)
        status, headers, _=self.request(path,headers={"Sec-Fetch-Mode":"navigate",
            "Sec-Fetch-Dest":"document","Sec-Fetch-Site":"cross-site"})
        self.assertEqual(status,200)
        cookie=headers["Set-Cookie"].split(";",1)[0]
        self.assertTrue(cookie.startswith(COOKIE_NAME+"=")); self.assertIn("HttpOnly",headers["Set-Cookie"])
        self.assertIn("SameSite=Strict",headers["Set-Cookie"])
        self.assertNotIn("Domain=",headers["Set-Cookie"])
        self.assertEqual(headers["Referrer-Policy"],"no-referrer")
        self.assertFalse(file.exists(),"One-time launch file remains after redemption")
        self.assertEqual(self.request(path)[0],403,"One-time token should not replay")
        self.assertEqual(self.request(headers={"Cookie":cookie})[0],200)
        self.assertEqual(self.request(headers={"Cookie":cookie},browser=False)[0],401)
        self.assertEqual(self.request(headers={"Cookie":cookie+"; "+cookie})[0],401)
        self.assertEqual(self.request(headers={"Cookie":cookie,"Sec-Fetch-Site":"cross-site"})[0],403)
        # Session authentication does not grant cross-origin or tokenless forms.
        fields={"action":"workspace_policy","workspace":"demo","policy":"writable"}
        hdr={"Cookie":cookie,"Origin":self.dashboard.browser_session.url.rstrip("/"),
             "Content-Type":"application/x-www-form-urlencoded"}
        self.assertEqual(self.request(method="POST",body=urlencode(fields),headers=hdr)[0],403)
        fields["csrf"]=self.dashboard.csrf
        from compcommand.dashboard import _workspace_revision
        fields["revision"]=_workspace_revision(Bridge(self.config),"demo")
        self.assertEqual(self.request(method="POST",body=urlencode(fields),headers=dict(hdr,Origin=self.dashboard.url.rstrip("/")))[0],403)
        self.assertEqual(self.request(method="POST",body=urlencode(fields),headers=hdr)[0],303)
        self.assertTrue(Bridge(self.config).workspace("demo")[1]["writable"])
        # Explicit manual local Basic fallback still works.
        auth="Basic "+base64.b64encode(("owner:"+self.dashboard.owner_password).encode()).decode()
        self.assertEqual(self.request(headers={"Authorization":auth},browser=False)[0],200)

    def test_expired_bootstrap_and_no_logged_secret(self):
        url,file=self.token_url(); parsed=urlsplit(url)
        self.dashboard.browser_session._expires=time.monotonic()-1
        self.assertEqual(self.request(parsed.path+"?"+parsed.query)[0],403)
        self.assertFalse(file.exists())
        with patch("compcommand.dashboard_session.sys.stdin.isatty",return_value=False), \
             patch("compcommand.dashboard_session.sys.stdout.isatty",return_value=False), \
             patch("builtins.print") as log:
            self.assertFalse(open_dashboard_browser(self.dashboard,open_browser=False))
            self.assertNotIn(self.dashboard.owner_password,str(log.call_args_list))

    @unittest.skipIf(sync_playwright is None,"optional Playwright browser test dependency absent")
    def test_actual_browser_signs_in_from_private_file_and_submits_form(self):
        with sync_playwright() as p:
            executable=Path(os.environ.get("COMPCOMMAND_TEST_CHROMIUM") or p.chromium.executable_path)
            if not executable.is_file(): self.skipTest("optional Chromium executable absent")
            browser=p.chromium.launch(executable_path=str(executable),args=["--no-sandbox"])
            try:
                ctx=browser.new_context()
                page=ctx.new_page()
                page.goto(self.dashboard.browser_session.launch_file(),wait_until="commit")
                page.wait_for_url(self.dashboard.browser_session.url,timeout=12000)
                page.get_by_role("heading",name=re.compile("demo")).wait_for(timeout=12000)
                self.assertIn("demo",page.locator("main").inner_text())
                cookies=ctx.cookies(self.dashboard.browser_session.url)
                session=[c for c in cookies if c["name"]==COOKIE_NAME]
                self.assertEqual(len(session),1)
                self.assertTrue(session[0]["httpOnly"])
                self.assertEqual(session[0]["sameSite"],"Strict")
                self.assertEqual(session[0]["domain"],self.dashboard.browser_session.authority.split(":")[0])
                self.assertNotIn("token=",page.url)
                with page.expect_navigation(timeout=12000):
                    page.get_by_text("Allow edits",exact=True).click()
                self.assertTrue(Bridge(self.config).workspace("demo")[1]["writable"])
                page.reload()
                self.assertIn("demo",page.locator("main").inner_text())
            finally: browser.close()

    def test_owner_dashboard_bind_never_requires_reverse_dns(self):
        with patch("socket.getfqdn",side_effect=AssertionError("Unexpected reverse DNS")):
            with create_dashboard(self.config) as dashboard:
                self.assertEqual(dashboard.server_name,"127.0.0.1")
                self.assertGreater(dashboard.server_port,0)
                self.assertEqual(dashboard.url,f"http://127.0.0.1:{dashboard.server_port}/")

    @staticmethod
    def cli_args(config, client, *extra):
        # run_module executes the same package __main__ as -m. The watchdog
        # gives native CI a Python stack if startup ever hangs before output.
        diagnostic = ("import faulthandler,runpy;"
                      "faulthandler.dump_traceback_later(8);"
                      "runpy.run_module('compcommand',run_name='__main__',alter_sys=True)")
        return [sys.executable,"-c",diagnostic,"--config",str(config),
                "start","--no-browser","--client",str(client),*extra]

    def test_combined_cli_exit_and_interrupt(self):
        # A local synthetic executable mimics the official client's doctor
        # and run stages, never contacts a real service or uses real keys.
        # Canonicalize Darwin's /var/folders temporary paths. A /bin/sh
        # fixture also avoids depending on CI Python.framework launcher or
        # dynamic-library environment variables that production strips.
        client=self.base/"fake-client"
        marker=self.base/"started"
        client.write_text("#!/bin/sh\n"
            'if [ "$1" = doctor ]; then exit 0; fi\n'
            f'printf "%s" "$$" > {shlex.quote(str(marker))}\n'
            "exec /bin/sleep 45\n")
        client.chmod(0o700)
        env={**os.environ,"CONTROL_PLANE_API_KEY":"fixture-not-a-secret"}
        args=self.cli_args(self.config,client,"--reconnect","0")
        process=subprocess.Popen(args,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        try:
            end=time.monotonic()+12
            while not marker.exists() and process.poll() is None and time.monotonic()<end:
                time.sleep(.05)
            if not marker.exists():
                if process.poll() is None:
                    process.terminate()
                output,_=process.communicate(timeout=12)
                self.fail(f"Combined launcher never started its client (exit={process.returncode}):\n{output}")
            child_pid=int(marker.read_text())
            self.assertNotEqual(process.poll(),0)
            process.send_signal(signal.SIGINT)
            output,_=process.communicate(timeout=12)
            self.assertEqual(process.returncode,130)
            self.assertIn("Ctrl+C stops both",output)
            self.assertNotIn("fixture-not-a-secret",output)
            self.assertNotIn("One-session passcode:",output)
            port=int(re.search(r"dashboard: http://127\.0\.0\.1:(\d+)/",output).group(1))
            conn=http.client.HTTPConnection("127.0.0.1",port,timeout=1)
            with self.assertRaises(OSError): conn.connect()
            conn.close()
            with self.assertRaises(ProcessLookupError): os.kill(child_pid,0)
        finally:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=10)
        # Normal tunnel exit also closes the dashboard.
        client.write_text("#!/bin/sh\nexit 0\n")
        result=subprocess.run(args,env=env,capture_output=True,text=True,timeout=12)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        port=int(re.search(r"dashboard: http://127\.0\.0\.1:(\d+)/",result.stdout).group(1))
        conn=http.client.HTTPConnection("127.0.0.1",port,timeout=1)
        with self.assertRaises(OSError): conn.connect()
        conn.close()

    def test_first_run_combined_creates_only_empty_private_config(self):
        missing=self.base/"new-owner"/"config.json"
        client=self.base/"fake-first-client"
        client.write_text("#!/bin/sh\nexit 0\n")
        client.chmod(0o700)
        env={**os.environ,"CONTROL_PLANE_API_KEY":"fixture-not-a-secret"}
        result=subprocess.run(self.cli_args(missing,client),env=env,
              capture_output=True,text=True,timeout=12)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(json.loads(missing.read_text()),{"version":1,"workspaces":{}})
        self.assertEqual(missing.stat().st_mode&0o777,0o600)
        self.assertEqual(missing.parent.stat().st_mode&0o777,0o700)
        # Preserve the safety boundary: a first-run config must not be
        # created through a symlinked private directory.
        actual=self.base/"other-owner"; actual.mkdir(mode=0o700)
        alias=self.base/"alias-owner"; alias.symlink_to(actual,target_is_directory=True)
        refused=subprocess.run(self.cli_args(alias/"config.json",client),env=env,
              capture_output=True,text=True,timeout=12)
        self.assertEqual(refused.returncode,1,refused.stdout+refused.stderr)
        self.assertIn("non-symlinked config directory",refused.stderr)
        self.assertFalse((actual/"config.json").exists())
        before=self.config.read_bytes()
        result=subprocess.run(self.cli_args(self.config,client),env=env,
              capture_output=True,text=True,timeout=12)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.config.read_bytes(),before)
