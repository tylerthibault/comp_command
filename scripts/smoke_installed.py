"""Smoke-test the installed console script from outside its source tree."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main(executable):
    executable=str(Path(executable).absolute())
    with tempfile.TemporaryDirectory() as temp:
        base=Path(temp).resolve()
        project=base/"sandbox"; project.mkdir()
        config=base/"config"/"config.json"
        cmd=[executable,"--config",str(config)]
        subprocess.run(cmd+["setup","--workspace","sandbox","--root",str(project),"--writable"],
                       cwd=base,check=True,capture_output=True)
        subprocess.run(cmd+["task-add","--workspace","sandbox","--name","verify","--timeout","10","--",
                            sys.executable,"-c","from pathlib import Path; print(Path('test.txt').read_text())"],
                       cwd=base,check=True,capture_output=True)
        params=StdioServerParameters(command=executable,args=cmd[1:]+["serve"],cwd=str(base))
        async with stdio_client(params) as (rx,tx):
            async with ClientSession(rx,tx) as c:
                await c.initialize()
                async def call(name,**args):
                    r=await c.call_tool(name,args)
                    if r.isError: raise RuntimeError(r.content)
                    return r.structuredContent.get("result",r.structuredContent) if r.structuredContent else json.loads(r.content[0].text)
                assert (await call("list_workspaces"))["workspaces"][0]["name"]=="sandbox"
                assert (await call("bridge_health"))["version"]=="0.3.1"
                await call("write_text",workspace="sandbox",path="test.txt",text="installed smoke",expected_sha256=None)
                info=await call("file_info",workspace="sandbox",path="test.txt")
                copied=await call("copy_file",workspace="sandbox",source="test.txt",destination="copy.txt",expected_version=info["version"])
                trash=await call("trash_file",workspace="sandbox",path="copy.txt",expected_version=copied["version"])
                assert not (project/"copy.txt").exists()
                await call("restore_file",workspace="sandbox",trash_id=trash["id"],expected_version=trash["version"])
                assert (project/"copy.txt").read_text()=="installed smoke"
                r=await call("request_task",workspace="sandbox",task="verify")
                assert r["status"]=="pending_approval"
                subprocess.run(cmd+["approve",r["id"]],cwd=base,check=True,capture_output=True)
                for _ in range(100):
                    s=await call("job_status",job_id=r["id"])
                    if s["status"]=="succeeded": break
                    if s["status"] in {"failed","cancelled","timed_out","launch_failed"}: raise RuntimeError(s)
                    await asyncio.sleep(.1)
                assert s["status"]=="succeeded",s
                assert "installed smoke" in (await call("job_output",job_id=r["id"]))["text"]
    print("Installed console script: real MCP edit → copy/trash/restore → approved job → output passed.")

if __name__=="__main__":
    asyncio.run(main(sys.argv[1]))
