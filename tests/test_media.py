import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from compcommand.core import Bridge,BridgeError
from compcommand.media import probe_media,sample_frames,audio_activity,scene_changes,transcribe_media,_run

FFMPEG=shutil.which("ffmpeg")
FFPROBE=shutil.which("ffprobe")

def fd_supported():
    if not FFMPEG: return False
    p=subprocess.run([FFMPEG,"-hide_banner","-protocols"],capture_output=True,text=True,timeout=10)
    return "  fd\n" in p.stdout

class MediaConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name).resolve()
        self.project=root/"project"; self.project.mkdir()
        self.private=root/"private"; self.private.mkdir(mode=0o700)
        self.config=self.private/"config.json"
        self.defn={"version":1,"workspaces":{"demo":{"root":str(self.project),"writable":False,"tasks":{}}}}
        self.save()
        (self.project/"clip.mp4").write_bytes(b"not really a video")
    def save(self):
        self.config.write_text(json.dumps(self.defn)); self.config.chmod(0o600)
        return Bridge(self.config)
    def test_disabled_and_traversal(self):
        b=self.save()
        with self.assertRaisesRegex(BridgeError,"disabled"):
            probe_media(b,"demo","clip.mp4")
        for p in ("../clip.mp4","/tmp/clip.mp4",".hidden.mp4","token.mp4","playlist.m3u8"):
            with self.subTest(p=p),self.assertRaises(BridgeError):
                probe_media(b,"demo",p)
    def test_cannot_run_workspace_executable(self):
        fake=self.project/"ffmpeg";fake.write_text("#!/bin/sh\nexit 0\n");fake.chmod(0o700)
        self.defn["workspaces"]["demo"]["media"]={"ffmpeg":str(fake),"ffprobe":"/usr/bin/true"}
        with self.assertRaisesRegex(BridgeError,"outside"):
            probe_media(self.save(),"demo","clip.mp4")
    def test_bounds_rejected_before_process(self):
        b=self.save()
        for values,width in (([],480),([0]*7,480),([float("nan")],480),([0],1000),([0,0],480)):
            with self.subTest(values=values,width=width),self.assertRaises(BridgeError):
                sample_frames(b,"demo","clip.mp4",values,width)
        for func in (audio_activity,scene_changes,transcribe_media):
            for start,duration in ((-1,1),(0,121),(float("inf"),1),(0,0)):
                with self.subTest(func=func,start=start,duration=duration),self.assertRaises(BridgeError):
                    func(b,"demo","clip.mp4",start,duration)
    def test_process_timeout_and_output_cap(self):
        import sys
        with self.assertRaisesRegex(BridgeError,"timed out"):
            _run([sys.executable,"-c","import time;time.sleep(5)"],self.private,timeout=.15)
        with self.assertRaisesRegex(BridgeError,"output limit"):
            _run([sys.executable,"-c","print('x'*100000)"],self.private,out_limit=1024)
    def test_no_secret_environment(self):
        import sys
        old=os.environ.get("CONTROL_PLANE_API_KEY")
        try:
            os.environ["CONTROL_PLANE_API_KEY"]="private"
            content,_=_run([sys.executable,"-c","import os; print(os.environ.get('CONTROL_PLANE_API_KEY','absent'))"],self.private)
            self.assertEqual(content,b"absent\n")
        finally:
            if old is None: os.environ.pop("CONTROL_PLANE_API_KEY",None)
            else: os.environ["CONTROL_PLANE_API_KEY"]=old

@unittest.skipUnless(FFMPEG and FFPROBE and fd_supported(),"Modern FFmpeg/FFprobe fd protocol required")
class MediaFixtureTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name).resolve()
        self.project=self.home/"project"; self.project.mkdir()
        self.private=self.home/"private";self.private.mkdir(mode=0o700)
        self.config=self.private/"config.json"
        self.cfg={"ffmpeg":FFMPEG,"ffprobe":FFPROBE}
        self.defn={"version":1,"workspaces":{"demo":{"root":str(self.project),"writable":False,"tasks":{},"media":self.cfg}}}
        # Synthetic three-second fixture: red/blue abrupt cut and 1s silence, no protected media.
        subprocess.run([FFMPEG,"-hide_banner","-loglevel","error",
            "-f","lavfi","-i","color=red:s=320x200:d=1.5:r=15",
            "-f","lavfi","-i","color=blue:s=320x200:d=1.5:r=15",
            "-f","lavfi","-i","sine=frequency=440:duration=1",
            "-f","lavfi","-i","anullsrc=channel_layout=mono:sample_rate=44100:d=1",
            "-f","lavfi","-i","sine=frequency=440:duration=1",
            "-filter_complex","[0:v][1:v]concat=n=2:v=1:a=0[v];[2:a][3:a][4:a]concat=n=3:v=0:a=1[a]",
            "-map","[v]","-map","[a]","-c:v","mpeg4","-c:a","aac","-shortest",str(self.project/"clip.mp4")],
            check=True,timeout=30,capture_output=True)
    def bridge(self):
        self.config.write_text(json.dumps(self.defn));self.config.chmod(0o600)
        return Bridge(self.config)
    def test_real_probe_frames_audio_and_scenes(self):
        b=self.bridge()
        meta=probe_media(b,"demo","clip.mp4")
        self.assertAlmostEqual(meta["duration_seconds"],3,delta=.15)
        self.assertEqual(meta["streams"][0]["width"],320)
        self.assertEqual(len(meta["streams"]),2)
        manifest,images=sample_frames(b,"demo","clip.mp4",[.5,2.5],320)
        self.assertEqual(len(images),2)
        self.assertEqual(manifest["frames"][0]["requested_seconds"],.5)
        self.assertTrue(all(img.startswith(b"\xff\xd8") and img.endswith(b"\xff\xd9") for img in images))
        self.assertNotEqual(images[0],images[1])
        report=audio_activity(b,"demo","clip.mp4",0,3)
        self.assertTrue(any(abs(span["start"]-1)<.2 and abs(span["end"]-2)<.2 for span in report["quiet_spans"]),report)
        self.assertIsNotNone(report["mean_volume_db"])
        scene=scene_changes(b,"demo","clip.mp4",0,3,threshold=.1)
        self.assertTrue(any(abs(t-1.5)<.3 for t in scene["scene_change_seconds"]),scene)
        with self.assertRaises(BridgeError): sample_frames(b,"demo","clip.mp4",[5])
    def test_scope_and_forced_demuxer(self):
        outside=self.home/"outside.mp4";shutil.copyfile(self.project/"clip.mp4",outside)
        os.symlink(outside,self.project/"linked.mp4")
        os.link(outside,self.project/"hard.mp4")
        (self.project/"fake.mp4").write_text(f"ffconcat version 1.0\nfile '{outside}'\n")
        b=self.bridge()
        for path in ("linked.mp4","hard.mp4","fake.mp4"):
            with self.subTest(path=path),self.assertRaises(BridgeError): probe_media(b,"demo",path)
    def test_transcription_wrapper_and_cleanup(self):
        import sys
        model=self.home/"ggml-model.bin";model.write_bytes(b"fixture")
        binary=self.home/"whisper-cli"
        binary.write_text(f"""#!{sys.executable}
import json,sys,wave
from pathlib import Path
args=sys.argv[1:]
with wave.open(args[args.index("--file")+1],"rb") as f:
    assert f.getframerate()==16000 and f.getnchannels()==1
output=Path(args[args.index("--output-file")+1]).with_suffix(".json")
output.write_text(json.dumps({{"result":{{"language":"en"}},"transcription":[{{"offsets":{{"from":0,"to":500}},"text":" synthetic local fixture "}}]}}))
""")
        binary.chmod(0o700)
        self.cfg.update(whisper_cli=str(binary),whisper_model=str(model))
        b=self.bridge()
        report=transcribe_media(b,"demo","clip.mp4",1,2)
        self.assertEqual(report["segments"],[{"start":1.0,"end":1.5,"text":"synthetic local fixture"}])
        self.assertEqual(list(b.state.glob("media-*")),[])
    def test_unconfigured_whisper(self):
        with self.assertRaisesRegex(BridgeError,"whisper-cli"):
            transcribe_media(self.bridge(),"demo","clip.mp4",0,1)

if __name__=="__main__": unittest.main()
