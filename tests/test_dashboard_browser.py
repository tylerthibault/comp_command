"""Optional real Chromium browser regression, not a simulated HTTP header test."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest

from compcommand.core import Bridge
from compcommand.dashboard import create_dashboard

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "optional Playwright browser test dependency absent")
class DashboardBrowser(unittest.TestCase):
    def test_real_browser_register_project(self):
        with tempfile.TemporaryDirectory() as temp, sync_playwright() as p:
            executable=Path(os.environ.get("COMPCOMMAND_TEST_CHROMIUM") or p.chromium.executable_path)
            if not executable.is_file(): self.skipTest("optional Chromium executable absent")
            base=Path(temp).resolve(); private=base/"private"; private.mkdir(mode=0o700)
            config=private/"config.json"; config.write_text(json.dumps({"version":1,"workspaces":{}}));config.chmod(0o600)
            project=base/"project";project.mkdir()
            with create_dashboard(config) as dashboard:
                worker=threading.Thread(target=dashboard.serve_forever,daemon=True);worker.start()
                try:
                    browser=p.chromium.launch(executable_path=str(executable),args=["--no-sandbox"])
                    try:
                        context=browser.new_context(http_credentials={"username":"owner","password":dashboard.owner_password})
                        page=context.new_page();page.goto(dashboard.url)
                        page.get_by_role("link",name="Updates",exact=True).click()
                        self.assertIn("Running version",page.locator("main").inner_text())
                        from unittest.mock import patch
                        with patch.object(dashboard.updates,"check") as check:
                            page.get_by_role("button",name="Check for updates").click()
                            check.assert_called_once()
                        dashboard.updates.state="available"
                        dashboard.updates.version="9.0.0"; dashboard.updates.commit="a"*40
                        page.get_by_role("link",name="Refresh status").click()
                        self.assertIn("9.0.0",page.locator("main").inner_text())
                        with patch.object(dashboard.updates,"install") as install:
                            page.get_by_role("button",name="Install update").click()
                            install.assert_called_once_with("a"*40)
                        page.get_by_role("link",name="Dashboard",exact=True).click()
                        page.get_by_role("link",name="+ Project setup wizard").click()
                        page.get_by_label("Project name").fill("browser-project")
                        page.get_by_label("Project directory").fill(str(project))
                        page.get_by_role("button",name="Next: permissions & tasks").click()
                        page.get_by_label("Read and edit").check()
                        page.get_by_label("Task name").fill("test")
                        import sys
                        page.get_by_label("Executable path").fill(sys.executable)
                        page.get_by_label("Fixed arguments").fill("-c\nprint('browser task')")
                        page.get_by_role("button",name="Next: review access").click()
                        self.assertIn("Owner approval",page.locator("main").inner_text())
                        self.assertNotIn("browser-project",Bridge(config).roots)
                        page.get_by_label("I authorize the reviewed project configuration.").check()
                        with page.expect_navigation() as navigation:
                            page.get_by_role("button",name="Authorize project").click()
                        self.assertEqual(navigation.value.status,200)
                        self.assertIn("browser-project",page.locator("main").inner_text())
                        self.assertTrue(Bridge(config).workspace("browser-project")[1]["writable"])
                        self.assertFalse(Bridge(config).workspace("browser-project")[1]["tasks"]["test"]["auto_approve"])
                        page.get_by_role("link",name="Edit task test").click()
                        self.assertEqual(json.loads(page.get_by_label("Exact arguments as JSON array").input_value()),
                                         [sys.executable,"-c","print('browser task')"])
                        page.get_by_label("Allow this exact task to start without future approval").check()
                        page.get_by_role("button",name="Save task changes").click()
                        self.assertEqual(len(Bridge(config).workspace("browser-project")[1]["tasks"]),1)
                        self.assertTrue(Bridge(config).workspace("browser-project")[1]["tasks"]["test"]["auto_approve"])
                        self.assertIn("Auto-approved",page.locator("main").inner_text())
                        page.get_by_role("link",name="Edit task test").click()
                        self.assertTrue(page.get_by_label("Allow this exact task to start without future approval").is_checked())
                        page.get_by_label("Allow this exact task to start without future approval").uncheck()
                        page.get_by_label("Timeout seconds").fill("45")
                        page.get_by_role("button",name="Save task changes").click()
                        task=Bridge(config).workspace("browser-project")[1]["tasks"]["test"]
                        self.assertEqual(task["timeout_sec"],45)
                        self.assertFalse(task["auto_approve"])
                        with page.expect_navigation() as navigation:
                            page.get_by_role("button",name="Make read-only").click()
                        self.assertEqual(navigation.value.status,200)
                        self.assertFalse(Bridge(config).workspace("browser-project")[1]["writable"])
                    finally:
                        browser.close()
                finally:
                    dashboard.shutdown();worker.join(timeout=3)

if __name__=='__main__': unittest.main()
