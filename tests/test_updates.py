"""Owner-local update flow tests with a local fake official repository."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
from unittest.mock import patch, Mock
import unittest
from compcommand.updates import Updates, version_tuple
from compcommand.core import BridgeError
import test_dashboard

class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cfg = self.root/"config.json"
        self.cfg.write_text('{"version":1,"workspaces":{}}'); self.cfg.chmod(0o600)
        self.updates = Updates(self.cfg); self.addCleanup(self.updates.close)
    def until(self, state):
        end = time.monotonic()+5
        while time.monotonic()<end:
            if self.updates.snapshot()[0] in state: return self.updates.snapshot()
            time.sleep(.01)
        self.fail(str(self.updates.snapshot()))
    def clone(self, checkout, version="9.0.0"):
        checkout.mkdir()
        (checkout/"pyproject.toml").write_text('[project]\nname="compcommand"\nversion="'+version+'"\n')
        (checkout/"scripts").mkdir()
        (checkout/"scripts/install.sh").write_text("#!/bin/sh\nexit 0\n")
        return "a"*40
    def test_owner_review_then_exact_version(self):
        with patch.object(self.updates,"_clone",side_effect=self.clone):
            self.updates.check()
            self.assertEqual(self.until({"available","failed"})[0],"available")
            with self.assertRaises(BridgeError): self.updates.install("b"*40)
            with patch("compcommand.updates.install_prefix",return_value=self.root), patch("compcommand.updates.busy",return_value=False), patch.object(self.updates,"_install") as run:
                self.updates.install("a"*40)
                time.sleep(.05)
                self.assertEqual(self.updates.snapshot()[0],"installing")
                run.assert_called_once()
                with self.assertRaises(BridgeError): self.updates.install("a"*40)
    def test_no_downgrade(self):
        with patch.object(self.updates,"_clone",side_effect=lambda p:self.clone(p,"0.1.0")):
            self.updates.check()
            self.assertEqual(self.until({"current","failed"})[0],"current")
            with self.assertRaises(BridgeError): self.updates.install("a"*40)
    def test_invalid_release(self):
        with patch.object(self.updates,"_clone",side_effect=lambda p:self.clone(p,"not-a-version")):
            self.updates.check()
            self.assertEqual(self.until({"current","failed"})[0],"failed")
    def test_busy_blocks_restart(self):
        self.updates.state="installed"
        self.updates.restart=lambda:None
        with patch("compcommand.updates.busy",return_value=True):
            with self.assertRaises(BridgeError): self.updates.request_restart()
        with patch("compcommand.updates.busy",return_value=False):
            self.assertIs(self.updates.restart,self.updates.request_restart())

    def stage_real_fixture(self, bad=False):
        stage=self.root/"stage"; stage.mkdir()
        checkout=stage/"source"
        self.clone(checkout)
        script=checkout/"scripts/install.sh"
        script.write_text("""#!/bin/sh
set -eu
p="$COMPCOMMAND_INSTALL_DIR"
mkdir -p "$p/runtime.new/bin"
printf '#!/bin/sh\n echo %s\n' VERSION > "$p/runtime.new/bin/compcommand"
chmod +x "$p/runtime.new/bin/compcommand"
ln -s "$p/runtime.new" "$p/.new"
"$PYTHON" -c 'import os,sys; os.replace(sys.argv[1],sys.argv[2])' "$p/.new" "$p/current"
""".replace("VERSION","8.0.0" if bad else "9.0.0"))
        subprocess.run(["git","init","-q",str(checkout)],check=True)
        subprocess.run(["git","-C",str(checkout),"add","."],check=True)
        subprocess.run(["git","-C",str(checkout),"-c","user.name=Test","-c","user.email=test@example.invalid","commit","-qm","Fixture"],check=True)
        commit=subprocess.check_output(["git","-C",str(checkout),"rev-parse","HEAD"],text=True).strip()
        prefix=self.root/"runtime"; prefix.mkdir()
        old=prefix/"runtime.old"; old.mkdir()
        (prefix/"current").symlink_to(old)
        self.updates.stage=stage; self.updates.state="available"; self.updates.version="9.0.0"; self.updates.commit=commit
        with patch("compcommand.updates.install_prefix",return_value=prefix), patch("compcommand.updates.busy",return_value=False):
            self.updates.install(commit)
            self.until({"installed","failed"})
        return prefix,old

    def test_real_install_switch_and_preserves_config(self):
        original=self.cfg.read_bytes()
        prefix,old=self.stage_real_fixture()
        self.assertEqual(self.updates.snapshot()[0],"installed",self.updates.log)
        self.assertEqual((prefix/"current").resolve(),prefix/"runtime.new")
        self.assertTrue(old.is_dir())
        self.assertEqual(original,self.cfg.read_bytes())

    def test_version_mismatch_rolls_back(self):
        prefix,old=self.stage_real_fixture(bad=True)
        self.assertEqual(self.updates.snapshot()[0],"failed")
        self.assertEqual((prefix/"current").resolve(),old)

    def test_combined_launcher_reexecs_only_after_restart(self):
        import compcommand.launcher as launcher
        runtime = self.root/"runtime.old"; runtime.mkdir()
        fake=Mock()
        fake.__enter__=Mock(return_value=fake); fake.__exit__=Mock(return_value=False)
        fake.updates = Mock()
        def fake_connect(*args):
            fake.updates.restart()
            return 130
        with patch.object(launcher,"create_dashboard",return_value=fake), patch.object(launcher,"open_dashboard_browser"), patch.object(launcher,"connect",side_effect=fake_connect), patch.object(launcher.os,"kill") as kill, patch.object(launcher.os,"execv") as execv, patch("sys.prefix",str(runtime)):
            launcher.start(self.cfg, profile="compcommand", reconnect=2)
            kill.assert_called_once()
            exe,argv=execv.call_args.args
            self.assertEqual(exe,str(self.root/"current/bin/compcommand"))
            self.assertEqual(argv[1:],[ "--config",str(self.cfg),"start","--profile","compcommand","--reconnect","2"])
            fake.shutdown.assert_called_once()

    def test_stable_versions_numeric(self):
        self.assertGreater(version_tuple("0.10.0"),version_tuple("0.9.9"))
        with self.assertRaises(BridgeError): version_tuple("0.4.0-rc1")

class UpdateHTTPTests(unittest.TestCase):
    setUp = test_dashboard.DashboardTests.setUp
    save = test_dashboard.DashboardTests.save
    close_server = test_dashboard.DashboardTests.close_server
    request = test_dashboard.DashboardTests.request
    post = test_dashboard.DashboardTests.post
    # Reuse the real HTTP setup without rerunning inherited dashboard cases.
    def test_restart_only_after_install(self):
        # The restart callback runs after the response is sent, on the server thread.
        import threading
        finished = threading.Event()
        restart = Mock(side_effect=finished.set)
        self.server.updates.restart = restart
        self.assertEqual(self.post("update_restart")[0],400)
        self.server.updates.state="installed"
        self.assertEqual(self.post("update_restart",csrf="bad")[0],403)
        self.assertEqual(self.post("update_restart")[0],200)
        self.assertTrue(finished.wait(2), "Restart callback did not run.")
        restart.assert_called_once()

    def test_project_update_uses_existing_task(self):
        import sys
        from compcommand.core import Bridge
        from compcommand.dashboard import _workspace_revision
        self.body["workspaces"]["demo"]["tasks"]["update-demo"]={"argv":[sys.executable,"-c","print('test update')"],"timeout_sec":10}
        self.save()
        self.assertIn("Prepare project update",self.request(path="/updates")[1])
        rev=_workspace_revision(Bridge(self.cfg),"demo")
        form=dict(workspace="demo",task="update-demo",revision=rev)
        status,_,headers=self.post("project_update",**form)
        self.assertEqual(status,303)
        self.assertIn("Approve exact command",self.request(path=headers["Location"])[1])
        self.assertEqual(self.post("project_update",**form)[0],400)
        self.assertIn("View current update job",self.request(path="/updates")[1])

    def test_update_auth_and_review(self):
        status,body,_=self.request(path="/updates")
        self.assertEqual(status,200); self.assertIn("Check for updates",body)
        self.assertEqual(self.request(path="/updates",authenticate=False)[0],401)
        self.assertEqual(self.post("update_check",csrf="invalid")[0],403)
        self.assertEqual(self.post("update_check",headers={"Origin":"https://evil.example"})[0],403)
        self.assertEqual(self.post("update_install",commit="a"*40)[0],400)
        with patch.object(self.server.updates,"check") as check:
            self.assertEqual(self.post("update_check")[0],303)
            check.assert_called_once()
        self.server.updates.state="available"; self.server.updates.version="9.0.0"; self.server.updates.commit="a"*40
        self.assertIn("Install update",self.request(path="/updates")[1])
        with patch.object(self.server.updates,"install") as install:
            self.assertEqual(self.post("update_install",commit="a"*40)[0],303)
            install.assert_called_once_with("a"*40)
