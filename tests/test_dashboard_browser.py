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
                        page.get_by_text("Register a project",exact=True).click()
                        page.get_by_label("Project name").fill("browser-project")
                        page.get_by_label("Absolute project directory").fill(str(project))
                        page.get_by_text("Allow edits to approved project files").click()
                        with page.expect_navigation() as navigation:
                            page.get_by_role("button",name="Register project").click()
                        self.assertEqual(navigation.value.status,200)
                        self.assertIn("browser-project",page.locator("main").inner_text())
                        self.assertTrue(Bridge(config).workspace("browser-project")[1]["writable"])
                        with page.expect_navigation() as navigation:
                            page.get_by_role("button",name="Make read-only").click()
                        self.assertEqual(navigation.value.status,200)
                        self.assertFalse(Bridge(config).workspace("browser-project")[1]["writable"])
                    finally:
                        browser.close()
                finally:
                    dashboard.shutdown();worker.join(timeout=3)

if __name__=='__main__': unittest.main()
