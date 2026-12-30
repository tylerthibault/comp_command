import base64
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from compcommand.core import Bridge, BridgeError
from compcommand.visual import Browser, Visual, client, origin, chrome_path
from compcommand.native_visual import Native

class FakeBrowser:
    def __init__(self,url,additional):
        self.url=url;self.closed=False;self.snapshot_id=None
    def status(self):return {"kind":"browser","url":self.url}
    def snapshot(self):
        self.snapshot_id="one-shot"
        return {**self.status(),"snapshot_id":self.snapshot_id,"jpeg":"aGVsbG8="}
    def action(self,op,data):
        if data.get("snapshot_id")!=self.snapshot_id or not self.snapshot_id:raise BridgeError("Stale snapshot")
        self.snapshot_id=None
        return {"action":op}
    def close(self):self.closed=True

class VisualTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name).resolve()
        cfg=base/"config.json";base.chmod(0o700);cfg.write_text('{"version":1,"workspaces":{}}');cfg.chmod(0o600)
        self.bridge=Bridge(cfg)
        self.now=100.
        self.v=Visual(cfg,browser_factory=FakeBrowser,clock=lambda:self.now)
        self.addCleanup(self.v.close)
    def test_scope_and_session(self):
        self.assertEqual(client(self.bridge,"status"),{"active":False})
        with self.assertRaises(BridgeError):client(self.bridge,"snapshot")
        self.v.start_browser("https://example.com")
        self.assertTrue(client(self.bridge,"status")["paused"])
        self.assertNotIn("url",client(self.bridge,"status"))
        with self.assertRaises(BridgeError):client(self.bridge,"snapshot")
        self.v.pause(False)
        result=client(self.bridge,"snapshot")
        token=result["snapshot_id"]
        self.assertTrue(client(self.bridge,"status",caller="new-connection")["reconnect_requires_enable"])
        with self.assertRaises(BridgeError):client(self.bridge,"snapshot",caller="new-connection")
        self.assertEqual(client(self.bridge,"click",snapshot_id=token,x=1,y=1)["action"],"click")
        with self.assertRaises(BridgeError):client(self.bridge,"click",snapshot_id=token,x=1,y=1)
        with self.assertRaises(BridgeError):client(self.bridge,"start_browser",url="https://example.org")
        self.v.pause(True)
        with self.assertRaises(BridgeError):client(self.bridge,"snapshot")
        self.v.pause(False)
        self.now+=901
        self.assertFalse(client(self.bridge,"status")["active"])
        with self.assertRaises(BridgeError):client(self.bridge,"snapshot")
    def test_stop_and_restart(self):
        self.v.start_browser("https://example.com")
        a=self.v.backend
        self.v.stop()
        self.assertTrue(a.closed)
        self.assertFalse(client(self.bridge,"status")["active"])
        self.v.start_browser("https://example.org")
        self.assertTrue(client(self.bridge,"status")["paused"])
        self.v.close()
        self.assertFalse(client(self.bridge,"status")["active"])
    def test_loopback_broker_bypasses_reverse_dns(self):
        from unittest.mock import patch
        # A slow or broken reverse resolver must not block owner startup.
        with patch("socket.getfqdn",side_effect=AssertionError("must not resolve loopback")):
            self.v.start_browser("https://example.com")
            self.assertTrue(client(self.bridge,"status")["paused"])
    def test_broker_registration_failure_releases_resources(self):
        from unittest.mock import patch
        with patch("compcommand.visual.dump_atomic",side_effect=OSError("simulated write failure")):
            with self.assertRaises(OSError):self.v.start_browser("https://example.com")
        self.assertIsNone(self.v.listener)
        self.assertIsNone(self.v.executor)
        self.assertIsNone(self.v.lock_file)
        self.assertFalse((self.bridge.state/"visual.json").exists())
        # The owner can retry without a leaked lock or half-created listener.
        self.v.start_browser("https://example.com")
        self.assertTrue(client(self.bridge,"status")["paused"])
    def test_origins(self):
        for invalid in ("file:///etc/passwd","http://localhost:8000","http://foo.localhost","http://127.0.0.1:9",
                        "http://127.1","http://2130706433","http://0x7f000001","http://[::1]",
                        "http://169.254.169.254","https://user:pass@example.com","https://example.com\\@other.com","http://example.com."):
            with self.subTest(url=invalid),self.assertRaises(BridgeError):origin(invalid)
        self.assertEqual(origin("https://example.com/test"),("https","example.com",443))
        self.assertEqual(origin("http://192.168.1.12:8000"),("http","192.168.1.12",8000))
    def test_local_dashboard_only(self):
        import http.client
        self.v.start_browser("https://example.com")
        reg=json.loads((self.bridge.state/"visual.json").read_text())
        for headers in ({"Content-Type":"application/json"},{"Content-Type":"application/json","Authorization":"Bearer "+reg["token"],"Origin":"https://evil.example"}):
            c=http.client.HTTPConnection("127.0.0.1",reg["port"],timeout=3)
            c.request("POST","/action",body='{"op":"status"}',headers=headers)
            r=c.getresponse();self.assertFalse(json.loads(r.read())["ok"]);c.close()

class FakeAX:
    def __init__(self):self.pressed=False;self.text="";self.valid=True
    def alive(self):return True
    def inspect(self):
        return "window",[("btn",{"id":1,"role":"AXButton","label":"Test","press":True,"editable":False}),
            ("field",{"id":2,"role":"AXTextField","label":"Name","press":False,"editable":True}),
            ("password",{"id":3,"role":"AXTextField","label":"Secure input (hidden)","press":False,"editable":False})]
    def verify(self,window,ref,node):return self.valid
    def press(self,ref):self.pressed=True
    def set_text(self,ref,value):self.text=value

class NativeTests(unittest.TestCase):
    def test_only_known_app_and_fresh_elements(self):
        with self.assertRaises(BridgeError):Native("com.apple.Terminal",adapter=FakeAX())
        ax=FakeAX();n=Native("com.apple.TextEdit",adapter=ax)
        token=n.snapshot()["snapshot_id"]
        n.action("native_press",{"snapshot_id":token,"element_id":1})
        self.assertTrue(ax.pressed)
        with self.assertRaises(BridgeError):n.action("native_press",{"snapshot_id":token,"element_id":1})
        token=n.snapshot()["snapshot_id"]
        n.action("native_set",{"snapshot_id":token,"element_id":2,"text":"Hello"})
        self.assertEqual(ax.text,"Hello")
        token=n.snapshot()["snapshot_id"]
        with self.assertRaises(BridgeError):n.action("native_set",{"snapshot_id":token,"element_id":3,"text":"Secret"})
        ax.valid=False
        token=n.snapshot()["snapshot_id"]
        with self.assertRaises(BridgeError):n.action("native_press",{"snapshot_id":token,"element_id":1})

@unittest.skipUnless(os.environ.get("COMPCOMMAND_TEST_VISUAL_BROWSER"),"explicit real Chromium test")
class BrowserTests(unittest.TestCase):
    def test_real_browser_snapshot_click_type_and_navigation(self):
        ip="127.0.0.1"
        class Fixture(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def do_GET(self):
                body=b'<html><style>button{position:absolute;left:20px;top:20px;width:120px;height:40px}input{position:absolute;left:20px;top:80px;width:200px;height:40px}</style><button onclick="this.innerText=\'Clicked\'">Click</button><input id="a"><input type="password" style="top:150px"></html>'
                self.send_response(200);self.send_header("Content-Type","text/html");self.end_headers();self.wfile.write(body)
        server=ThreadingHTTPServer((ip,0),Fixture)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        url=f"http://{ip}:{server.server_port}/"
        # Explicitly permit only the disposable loopback fixture for this test.
        from unittest.mock import patch
        real_origin=origin
        def fixture_origin(candidate):
            if candidate==url or candidate.startswith(url):return ("http",ip,server.server_port)
            return real_origin(candidate)
        patcher=patch("compcommand.visual.origin",side_effect=fixture_origin)
        patcher.start();self.addCleanup(patcher.stop)
        b=Browser(url,headless=True,executable=os.environ.get("COMPCOMMAND_TEST_CHROMIUM") or chrome_path())
        self.addCleanup(b.close)
        snap=b.snapshot();self.assertTrue(base64.b64decode(snap["jpeg"]).startswith(b"\xff\xd8"))
        b.action("click",{"snapshot_id":snap["snapshot_id"],"x":60,"y":30})
        self.assertEqual(b.page.locator("button").inner_text(),"Clicked")
        b.action("click",{"snapshot_id":b.snapshot()["snapshot_id"],"x":60,"y":90})
        b.action("type",{"snapshot_id":b.snapshot()["snapshot_id"],"text":"hello"})
        self.assertEqual(b.page.locator("#a").input_value(),"hello")
        b.action("click",{"snapshot_id":b.snapshot()["snapshot_id"],"x":60,"y":160})
        with self.assertRaises(BridgeError):b.action("type",{"snapshot_id":b.snapshot()["snapshot_id"],"text":"secret"})
        with self.assertRaises(BridgeError):b.action("navigate",{"snapshot_id":b.snapshot()["snapshot_id"],"url":"http://localhost/"})
