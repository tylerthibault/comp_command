import asyncio
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

from compcommand.core import Bridge, BridgeError, MAX_FILE
from compcommand.jobs import Jobs

def digest(data):
    return hashlib.sha256(data).hexdigest()

class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = pathlib.Path(self.temp.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        self.private = self.home / "private"
        self.private.mkdir(mode=0o700)
        self.config = self.private / "config.json"
        self.body = {
            "version": 1,
            "workspaces": {"demo": {"root": str(self.root), "writable": True,
                "tasks": {
                    "test": {"argv": [sys.executable, "-c", "print('hello tests')"], "timeout_sec": 5},
                    "fail": {"argv": [sys.executable, "-c", "raise SystemExit(7)"], "timeout_sec": 5},
                    "timeout": {"argv": [sys.executable, "-c", "import time; time.sleep(10)"], "timeout_sec": 1},
                    "env": {"argv": [sys.executable, "-c", "import os;print(os.environ.get('CONTROL_PLANE_API_KEY','absent'))"], "timeout_sec": 5},
                }}}
        }
        self.save()
        self.bridge = Bridge(self.config)
        self.jobs = Jobs(self.bridge)
        (self.root / "hello.txt").write_text("hello world\n")
    def save(self):
        self.config.write_text(json.dumps(self.body))
        self.config.chmod(0o600)
    def wait_job(self, job):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            state = self.jobs.status(job)
            if state["status"] in {"succeeded", "failed", "timed_out", "cancelled", "launch_failed"}:
                return state
            time.sleep(.05)
        self.fail("task never finished")
    def test_list_scope_and_metadata(self):
        self.assertEqual(self.bridge.workspaces(), [{"name":"demo","writable":True,"tasks":["env","fail","test","timeout"]}])
        (self.root / ".env").write_text("PRIVATE")
        (self.root / "folder").mkdir()
        rows = self.bridge.list_files("demo")["entries"]
        self.assertEqual([r["name"] for r in rows], ["folder", "hello.txt"])
    def test_create_read_update_hash(self):
        r = self.bridge.write_text("demo","new.txt","abc",None)
        self.assertEqual(r["sha256"],digest(b"abc"))
        self.assertEqual(self.bridge.read_text("demo","new.txt")["text"],"abc")
        with self.assertRaises(BridgeError):
            self.bridge.write_text("demo","new.txt","bad",None)
        self.bridge.write_text("demo","new.txt","abcd",r["sha256"])
        with self.assertRaises(BridgeError):
            self.bridge.write_text("demo","new.txt","stale",r["sha256"])
        self.assertEqual((self.root/"new.txt").read_text(),"abcd")
    def test_patch(self):
        h=self.bridge.read_text("demo","hello.txt")["sha256"]
        r=self.bridge.patch_text("demo","hello.txt","world","Mac",h)
        self.assertEqual((self.root/"hello.txt").read_text(),"hello Mac\n")
        with self.assertRaises(BridgeError): self.bridge.patch_text("demo","hello.txt","Mac","PC",h)
        with self.assertRaises(BridgeError): self.bridge.patch_text("demo","hello.txt","l","L",r["sha256"])
    def test_conflicting_concurrent_edit(self):
        import concurrent.futures
        h=self.bridge.read_text("demo","hello.txt")["sha256"]
        def edit(value):
            try: return self.bridge.write_text("demo","hello.txt",value,h)["sha256"]
            except BridgeError: return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            hashes=list(pool.map(edit,["one","two","three","four"]))
        self.assertEqual(sum(x is not None for x in hashes),1)
    def test_running_cancel(self):
        self.body["workspaces"]["demo"]["tasks"]["timeout"]["timeout_sec"]=10
        self.save()
        r=self.jobs.request("demo","timeout"); self.jobs.approve(r["id"])
        for _ in range(50):
            if self.jobs.status(r["id"])["status"]=="running": break
            time.sleep(.05)
        self.jobs.cancel(r["id"])
        self.assertEqual(self.wait_job(r["id"])["status"],"cancelled")
    def test_output_cap(self):
        self.body["workspaces"]["demo"]["tasks"]["flood"]={"argv":[sys.executable,"-c","print('x'*2000000)"],"timeout_sec":10}
        self.save()
        r=self.jobs.request("demo","flood"); self.jobs.approve(r["id"])
        result=self.wait_job(r["id"])
        self.assertEqual(result["status"],"succeeded")
        self.assertTrue(result["output_truncated"])
        page=self.jobs.output(r["id"])
        self.assertEqual(len(page["text"]),65536)
        self.assertTrue(page["more_available"])
    def test_subfolder(self):
        self.bridge.mkdir("demo","sub")
        self.bridge.write_text("demo","sub/file.txt","data",None)
        self.assertEqual(self.bridge.read_text("demo","sub/file.txt")["text"],"data")
    def test_invalid_paths(self):
        for name in ("../outside","/etc/passwd","a/../hello.txt","a//b","a\\b",".env",".git/config","node_modules/file","secret.pem","a\x00b", "a\nb"):
            with self.subTest(name=name), self.assertRaises(BridgeError):
                self.bridge.read_text("demo",name)
    def test_symlink_hardlink_fifo_and_subdir(self):
        outside = self.home / "private.txt"; outside.write_text("secret")
        os.symlink(outside,self.root/"link.txt")
        os.symlink(self.home,self.root/"linkdir")
        os.link(outside,self.root/"hard.txt")
        os.mkfifo(self.root/"fifo")
        for name in ("link.txt","linkdir/private.txt","hard.txt","fifo"):
            with self.subTest(name=name), self.assertRaises(BridgeError):
                self.bridge.read_text("demo",name)
        for name in ("link.txt","linkdir/new.txt","hard.txt","fifo"):
            with self.subTest(name=name), self.assertRaises(BridgeError):
                self.bridge.write_text("demo",name,"new",digest(b"secret"))
        self.assertEqual(outside.read_text(),"secret")
    def test_read_only(self):
        self.body["workspaces"]["demo"]["writable"]=False; self.save()
        b=Bridge(self.config)
        with self.assertRaises(BridgeError): b.write_text("demo","new.txt","a",None)
        with self.assertRaises(BridgeError): b.mkdir("demo","new")
        self.assertEqual(b.read_text("demo","hello.txt")["text"],"hello world\n")
    def test_large_and_binary(self):
        (self.root/"huge.txt").write_bytes(b"x"*(MAX_FILE+1))
        (self.root/"binary.dat").write_bytes(b"\xff\xfe")
        for name in ("huge.txt","binary.dat"):
            with self.assertRaises(BridgeError): self.bridge.read_text("demo",name)
        with self.assertRaises(BridgeError): self.bridge.write_text("demo","huge2.txt","x"*(MAX_FILE+1),None)
    def test_search_bounded(self):
        (self.root/"second.txt").write_text("HELLO other\nhello again")
        (self.root/".secret").write_text("hello secret")
        result=self.bridge.search_text("demo","hello",False)
        self.assertEqual(len(result["matches"]),3)
        self.assertNotIn(".secret",json.dumps(result))
    def test_binary_download_chunk(self):
        data=b"\xff"*100
        (self.root/"binary.dat").write_bytes(data)
        import base64
        r=self.bridge.read_chunk("demo","binary.dat",10,20)
        self.assertEqual(base64.b64decode(r["base64"]),data[10:30])
        self.assertEqual(r["next_offset"],30)
    def test_unsafe_config(self):
        self.config.chmod(0o644)
        with self.assertRaises(BridgeError): Bridge(self.config)
        self.config.chmod(0o600)
        self.body["workspaces"]["demo"]["root"]=str(self.home)
        self.save()
        with self.assertRaises(BridgeError): Bridge(self.config)
    def test_job_requires_local_approval(self):
        r=self.jobs.request("demo","test")
        self.assertEqual(r["status"],"pending_approval")
        time.sleep(.1)
        self.assertEqual(self.jobs.status(r["id"])["status"],"pending_approval")
        self.jobs.approve(r["id"])
        result=self.wait_job(r["id"])
        self.assertEqual(result["status"],"succeeded")
        self.assertIn("hello tests",self.jobs.output(r["id"])["text"])
        with self.assertRaises(BridgeError): self.jobs.approve(r["id"])
    def test_job_fail_timeout_secret(self):
        os.environ["CONTROL_PLANE_API_KEY"]="must-not-leak"
        self.addCleanup(os.environ.pop,"CONTROL_PLANE_API_KEY",None)
        for task,status in (("fail","failed"),("timeout","timed_out"),("env","succeeded")):
            r=self.jobs.request("demo",task); self.jobs.approve(r["id"])
            result=self.wait_job(r["id"]); self.assertEqual(result["status"],status)
            if task=="fail": self.assertEqual(result["exit_code"],7)
            if task=="env": self.assertIn("absent",self.jobs.output(r["id"])["text"])
    def test_reject_changed_policy_and_cancel(self):
        r=self.jobs.request("demo","test")
        self.body["workspaces"]["demo"]["tasks"]["test"]["argv"]=[sys.executable,"-c","print('different')"]
        self.save()
        with self.assertRaises(BridgeError): self.jobs.approve(r["id"])
        self.jobs.cancel(r["id"])
        self.assertEqual(self.jobs.status(r["id"])["status"],"cancelled")
        with self.assertRaises(BridgeError): self.jobs.request("demo","rm -rf /")
        with self.assertRaises(BridgeError): self.jobs.status("../config.json")
    def test_fixed_build_env_and_reject_secrets(self):
        self.body["workspaces"]["demo"]["tasks"]["custom"]={
            "argv":[sys.executable,"-c","import os; print(os.environ['FFMPEG_PATH'])"],
            "timeout_sec":5,"env":{"FFMPEG_PATH":"/example/ffmpeg"}}
        self.save()
        job=self.jobs.request("demo","custom"); self.jobs.approve(job["id"])
        self.assertEqual(self.wait_job(job["id"])["status"],"succeeded")
        self.assertIn("/example/ffmpeg",self.jobs.output(job["id"])["text"])
        self.body["workspaces"]["demo"]["tasks"]["custom"]["env"]["CONTROL_PLANE_API_KEY"]="no"
        self.save()
        with self.assertRaises(BridgeError): Bridge(self.config)
    def test_revoked_job_root(self):
        job=self.jobs.request("demo","test")
        other=self.home/"other"; other.mkdir()
        self.body["workspaces"]["demo"]["root"]=str(other)
        self.save()
        new=Jobs(Bridge(self.config))
        with self.assertRaises(BridgeError): new.status(job["id"])
        with self.assertRaises(BridgeError): new.output(job["id"])
        self.assertEqual(new.list(),[])
        self.assertEqual(new.list(local=True)[0]["id"],job["id"])
        self.assertEqual(new.cancel(job["id"],local=True)["status"],"cancelled")
    def test_auto_approved_explicit(self):
        self.body["workspaces"]["demo"]["tasks"]["test"]["auto_approve"]=True
        self.save()
        r=Jobs(Bridge(self.config)).request("demo","test")
        result=self.wait_job(r["id"])
        self.assertEqual(result["status"],"succeeded")

if __name__=="__main__":
    unittest.main()
