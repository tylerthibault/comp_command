"""Exercise actual SDK negotiation, discovery, tool calls, owner CLI, and reconnect."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

class MCPWorkflow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name).resolve()
        self.root=self.base/"workspace"; self.root.mkdir()
        self.cfg=self.base/"private"/"config.json"
        self.project=Path(__file__).resolve().parents[1]
        self.cmd=[sys.executable,"-m","compcommand","--config",str(self.cfg)]
        setup=subprocess.run(self.cmd+["setup","--workspace","demo","--root",str(self.root),"--writable"],
                             cwd=self.project,capture_output=True,text=True,check=True)
        self.assertTrue(json.loads(setup.stdout)["workspaces"][0]["writable"])
        self.body=json.loads(self.cfg.read_text())
        self.body["workspaces"]["demo"]["tasks"]={
            "verify":{"argv":[sys.executable,"-c","from pathlib import Path; print(Path('hello.txt').read_text())"],
                       "timeout_sec":8},
            "slow":{"argv":[sys.executable,"-c","import time;time.sleep(1);print('survived reconnect')"],
                     "timeout_sec":8,"auto_approve":True}}
        self.cfg.write_text(json.dumps(self.body))
        self.params=StdioServerParameters(command=sys.executable,args=self.cmd[1:]+["serve"],
                                          cwd=str(self.project))
    @staticmethod
    def payload(response):
        assert not response.isError,response.content
        if response.structuredContent:
            return response.structuredContent.get("result",response.structuredContent)
        return json.loads(response.content[0].text)
    async def test_full_session(self):
        async with stdio_client(self.params) as (rx,tx):
            async with ClientSession(rx,tx) as client:
                init=await client.initialize()
                self.assertEqual(init.serverInfo.name,"CompCommand")
                tools=(await client.list_tools()).tools
                names={t.name for t in tools}
                self.assertEqual(names,{"list_workspaces","list_files","read_text","read_chunk","search_text",
                                       "write_text","patch_text","create_directory","request_task","list_jobs","job_status","job_output","cancel_job",
                                       "bridge_health","job_summary","read_text_excerpt","git_status","git_diff",
                                       "file_info","copy_file","move_file","trash_file","list_trash","restore_file",
                                       "probe_media","sample_frames","audio_activity","transcribe_media","scene_changes","preview_file_ops",
                                       "visual_status","visual_stop","visual_snapshot","visual_click","visual_scroll","visual_type","visual_navigate","visual_native_press","visual_native_set"})
                self.assertTrue(next(t for t in tools if t.name=="read_text").annotations.readOnlyHint)
                self.assertFalse(next(t for t in tools if t.name=="request_task").annotations.readOnlyHint)
                async def call(name,**kw):
                    return self.payload(await client.call_tool(name,kw))
                self.assertEqual((await call("list_workspaces"))["workspaces"][0]["name"],"demo")
                self.assertEqual((await call("bridge_health"))["version"],"0.4.0")
                self.assertFalse((await call("visual_status"))["active"])
                self.assertTrue((await client.call_tool("visual_snapshot",{})).isError)
                self.assertFalse((await call("visual_stop"))["active"])
                first=await call("write_text",workspace="demo",path="hello.txt",text="initial",expected_sha256=None)
                read=await call("read_text",workspace="demo",path="hello.txt")
                self.assertEqual(read["sha256"],first["sha256"])
                excerpt=await call("read_text_excerpt",workspace="demo",path="hello.txt",start_line=1,line_count=1)
                self.assertEqual(excerpt["text"],"initial")
                self.assertEqual(excerpt["sha256"],first["sha256"])
                await call("write_text",workspace="demo",path="hello.txt",text="verified by task",expected_sha256=read["sha256"])
                for path in ("../../etc/passwd",".env","/etc/passwd"):
                    response=await client.call_tool("read_text",{"workspace":"demo","path":path})
                    self.assertTrue(response.isError)
                response=await client.call_tool("request_task",{"workspace":"demo","task":"rm"})
                self.assertTrue(response.isError)
                r=await call("request_task",workspace="demo",task="verify")
                self.assertEqual(r["status"],"pending_approval")
                self.assertEqual((await call("job_status",job_id=r["id"]))["status"],"pending_approval")
                subprocess.run(self.cmd+["approve",r["id"]],cwd=self.project,check=True,capture_output=True)
                for _ in range(80):
                    status=await call("job_status",job_id=r["id"])
                    if status["status"]=="succeeded": break
                    await asyncio.sleep(.1)
                self.assertEqual(status["status"],"succeeded")
                self.assertIn("verified by task",(await call("job_output",job_id=r["id"]))["text"])
                report=await call("job_summary",job_id=r["id"],tail_bytes=8)
                self.assertEqual(report["status"],"succeeded")
                self.assertTrue(report["earlier_output_available"])
                self.assertEqual(report["tail"],"by task\n")
                f=await call("file_info",workspace="demo",path="hello.txt")
                preview=await call("preview_file_ops",workspace="demo",paths=["hello.txt"])
                self.assertEqual(preview["files"][0]["version"],f["version"])
                copied=await call("copy_file",workspace="demo",source="hello.txt",destination="copy.txt",expected_version=f["version"])
                moved=await call("move_file",workspace="demo",source="copy.txt",destination="moved.txt",expected_version=copied["version"])
                trashed=await call("trash_file",workspace="demo",path="moved.txt",expected_version=moved["version"])
                self.assertFalse((self.root/"moved.txt").exists())
                items=await call("list_trash",workspace="demo")
                self.assertEqual(items["items"][0]["id"],trashed["id"])
                restored=await call("restore_file",workspace="demo",trash_id=trashed["id"],expected_version=trashed["version"])
                self.assertEqual((self.root/"moved.txt").read_text(),"verified by task")
                # Live local configuration revocation: a persistent server cannot use old permission.
                self.body["workspaces"]["demo"]["writable"]=False
                self.cfg.write_text(json.dumps(self.body))
                response=await client.call_tool("write_text",{"workspace":"demo","path":"x.txt","text":"no","expected_sha256":None})
                self.assertTrue(response.isError)
                self.assertFalse((self.root/"x.txt").exists())
                # Audit excludes contents and credentials.
                audit=(self.cfg.parent/"state"/"audit.jsonl").read_text()
                self.assertIn('"operation": "write_text"',audit)
                self.assertNotIn("verified by task",audit)
    async def test_background_job_survives_reconnect(self):
        async with stdio_client(self.params) as (rx,tx):
            async with ClientSession(rx,tx) as client:
                await client.initialize()
                r=self.payload(await client.call_tool("request_task",{"workspace":"demo","task":"slow"}))
                self.assertIn(r["status"],{"queued","running"})
        async with stdio_client(self.params) as (rx,tx):
            async with ClientSession(rx,tx) as client:
                await client.initialize()
                for _ in range(80):
                    s=self.payload(await client.call_tool("job_status",{"job_id":r["id"]}))
                    if s["status"]=="succeeded": break
                    await asyncio.sleep(.1)
                self.assertEqual(s["status"],"succeeded")
                out=self.payload(await client.call_tool("job_output",{"job_id":r["id"]}))
                self.assertIn("survived reconnect",out["text"])
    async def test_cli_configuration(self):
        other=self.base/"other"; other.mkdir()
        result=subprocess.run(self.cmd+["workspace-add","--workspace","another","--root",str(other)],
                              cwd=self.project,capture_output=True,text=True,check=True)
        self.assertFalse(json.loads(result.stdout)["workspaces"][0]["writable"])
        result=subprocess.run(self.cmd+["task-add","--workspace","another","--name","check","--timeout","10","--env","CI=true","--",
                                        sys.executable,"-c","print('ok')"],cwd=self.project,capture_output=True,text=True,check=True)
        self.assertFalse(json.loads(result.stdout)["auto_approve"])
        bad=subprocess.run(self.cmd+["task-add","--workspace","another","--name","bad","--","not-absolute"],
                           cwd=self.project,capture_output=True,text=True)
        self.assertNotEqual(bad.returncode,0)
        bad=subprocess.run(self.cmd+["workspace-add","--workspace","duplicate","--root",str(other)],
                           cwd=self.project,capture_output=True,text=True)
        self.assertNotEqual(bad.returncode,0)
    async def test_mcp_media_images(self):
        import shutil
        ffmpeg=shutil.which("ffmpeg"); ffprobe=shutil.which("ffprobe")
        if not ffmpeg or not ffprobe: self.skipTest("optional local FFmpeg absent")
        protocols=subprocess.run([ffmpeg,"-protocols"],capture_output=True,text=True,check=True)
        if "fd" not in protocols.stdout.split(): self.skipTest("modern fd protocol unavailable")
        self.body["workspaces"]["demo"]["media"]={"ffmpeg":ffmpeg,"ffprobe":ffprobe}
        self.cfg.write_text(json.dumps(self.body))
        subprocess.run([ffmpeg,"-hide_banner","-loglevel","error","-f","lavfi","-i","color=c=red:s=320x180:d=2:r=10","-c:v","mpeg4","-y",str(self.root/"fixture.mp4")],check=True,capture_output=True)
        async with stdio_client(self.params) as (rx,tx):
            async with ClientSession(rx,tx) as client:
                await client.initialize()
                r=self.payload(await client.call_tool("probe_media",{"workspace":"demo","path":"fixture.mp4"}))
                self.assertEqual(r["duration_seconds"],2.0)
                result=await client.call_tool("sample_frames",{"workspace":"demo","path":"fixture.mp4","timestamps":[0,1],"width":320})
                self.assertFalse(result.isError,result.content)
                self.assertEqual([c.type for c in result.content],["text","image","image"])
                self.assertEqual(result.content[1].mimeType,"image/jpeg")
                self.assertEqual(len(json.loads(result.content[0].text)["frames"]),2)
    async def test_cli_doctor(self):
        result=subprocess.run(self.cmd+["doctor"],cwd=self.project,check=True,capture_output=True,text=True)
        self.assertTrue(json.loads(result.stdout)["ok"])

if __name__=="__main__": unittest.main()
