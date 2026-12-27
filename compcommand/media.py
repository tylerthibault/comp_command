"""Opt-in, bounded local media inspection.

Only owner-configured executables and regular workspace files are used. FFmpeg
reads the already-open file descriptor with the seekable fd protocol (modern
FFmpeg); no network/file protocol, playlist, filter, or arbitrary CLI argument
is exposed remotely. Input demuxers are selected from a fixed allowlist.
"""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import tempfile
import time
import wave

from .core import BridgeError, parts, require, within

MAX_DIMENSION = 720
MAX_FRAMES = 6
MAX_WINDOW = 120.0
MAX_MEDIA_SIZE = 64 * 1024**3
MAX_FRAME_BYTES = 256 * 1024
MAX_LOG = 256 * 1024
MAX_TRANSCRIPT = 256 * 1024

# Force a demuxer so a malicious playlist renamed to .mp4 cannot be opened.
FORMATS = {
    ".mov": "mov", ".mp4": "mov", ".m4v": "mov", ".m4a": "mov",
    ".mkv": "matroska", ".webm": "matroska",
    ".wav": "wav", ".mp3": "mp3", ".flac": "flac", ".aac": "aac",
}

def _owner_path(b, value, label, executable=False):
    require(isinstance(value, str) and len(value)<=4096 and os.path.isabs(value)
            and "\x00" not in value, f"Configure an absolute {label} path locally.")
    try:
        path=Path(value).resolve(strict=True)
        s=path.stat()
    except OSError:
        raise BridgeError(f"Configured {label} is unavailable.") from None
    configured=Path(os.path.normpath(value))
    require(stat.S_ISREG(s.st_mode) and not any(within(path, root) or within(configured, root)
                    for root,_ in b.roots.values())
            and not within(path,b.config.parent) and not within(configured,b.config.parent),
            f"Configure {label} outside editable workspaces and CompCommand state.")
    if executable:
        require(os.access(path,os.X_OK),f"Configured {label} is not executable.")
    return str(path)

def _settings(b, workspace, transcription=False):
    _, w=b.workspace(workspace)
    cfg=w.get("media")
    require(isinstance(cfg,dict), "Local media inspection is disabled for this workspace. Configure it on the computer.")
    result={k:_owner_path(b,cfg.get(k),k,True) for k in ("ffmpeg","ffprobe")}
    if transcription:
        result["whisper_cli"]=_owner_path(b,cfg.get("whisper_cli"),"whisper-cli",True)
        result["whisper_model"]=_owner_path(b,cfg.get("whisper_model"),"Whisper model")
        require(Path(cfg["whisper_cli"]).name=="whisper-cli",
                "Configure the installed offline whisper.cpp whisper-cli executable.")
    return result

@contextmanager
def _input(b, workspace, path, transcription=False):
    parts(path)
    fmt=FORMATS.get(Path(path).suffix.lower())
    require(fmt is not None, "Unsupported media format. Use a regular MOV, MP4, M4A, MKV, WebM, WAV, MP3, FLAC or AAC file.")
    cfg=_settings(b,workspace,transcription)
    with b.file(workspace,path) as (fd,original):
        require(0<original.st_size<=MAX_MEDIA_SIZE, "Media file is empty or exceeds the 64 GiB safety limit.")
        yield cfg,fd,fmt,original
        current=os.fstat(fd)
        require((current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns,current.st_ctime_ns,current.st_nlink)==
                (original.st_dev,original.st_ino,original.st_size,original.st_mtime_ns,original.st_ctime_ns,original.st_nlink),
                "Media changed during inspection; try again.")

def _input_args(fmt, start=None, duration=None):
    args=["-protocol_whitelist","fd","-f",fmt,"-probesize","5000000","-analyzeduration","5000000"]
    if fmt=="mov":
        args.extend(["-enable_drefs","0","-use_absolute_path","0"])
    if start is not None:
        args.extend(["-ss",f"{start:.6f}"])
    if duration is not None:
        args.extend(["-t",f"{duration:.6f}"])
    return args+["-i","fd:"]

def _ffmpeg(cfg, verbose=False):
    return [cfg["ffmpeg"],"-hide_banner","-nostdin","-loglevel","info" if verbose else "error",
            "-max_alloc","134217728","-filter_threads","1","-threads","2"]

def _run(args, cwd, fd=None, *, timeout=30, out_limit=MAX_LOG, err_limit=MAX_LOG):
    """Capture bounded byte output, terminate the whole process group on limit."""
    if fd is not None:
        os.lseek(fd,0,os.SEEK_SET)
    try:
        proc=subprocess.Popen(args, stdin=fd if fd is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, cwd=cwd,
            env={"PATH":"/usr/bin:/bin","LANG":"C","LC_ALL":"C"},start_new_session=True)
    except OSError:
        raise BridgeError("Configured media program could not start.") from None
    out=bytearray(); err=bytearray(); completed=False
    deadline=time.monotonic()+timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout,selectors.EVENT_READ,(out,out_limit))
            selector.register(proc.stderr,selectors.EVENT_READ,(err,err_limit))
            while selector.get_map():
                remaining=deadline-time.monotonic()
                require(remaining>0,"Local media inspection timed out. Try a shorter segment.")
                for key,_ in selector.select(min(remaining,.25)):
                    block=os.read(key.fileobj.fileno(),65536)
                    if not block:
                        selector.unregister(key.fileobj)
                        continue
                    dst,limit=key.data
                    require(len(dst)+len(block)<=limit,"Local media program exceeded its output limit. Try a shorter segment.")
                    dst.extend(block)
        remaining=deadline-time.monotonic()
        require(remaining>0,"Local media inspection timed out. Try a shorter segment.")
        try: rc=proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise BridgeError("Local media inspection timed out. Try a shorter segment.") from None
        require(rc==0,"Local media program failed. Check media format and installed FFmpeg/Whisper compatibility.")
        completed=True
        return bytes(out),bytes(err)
    finally:
        if not completed or proc.poll() is None:
            try: os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError: pass
            proc.wait()
        proc.stdout.close(); proc.stderr.close()

def _finite(value, minimum, maximum, label):
    require(type(value) in (int,float) and minimum<=value<=maximum and math.isfinite(value),
            f"Invalid {label}; use {minimum}–{maximum}.")
    return float(value)

def _number(value):
    try:
        result=float(value)
        if not math.isfinite(result): return None
        return result
    except (TypeError,ValueError,OverflowError):
        return None

def _int(value):
    number=_number(value)
    return int(number) if number is not None and 0<=number<=2**53 else None

def _fps(value):
    if isinstance(value,str) and re.fullmatch(r"\d{1,12}/\d{1,12}",value):
        a,b=map(int,value.split("/"))
        if b: return round(a/b,3)
    return None

def _codec(value):
    return value if isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9_,.+-]{1,80}",value) else None

def _probe(b, cfg, fd, fmt, original, path):
    args=[cfg["ffprobe"],"-hide_banner","-v","error","-max_alloc","134217728"]+_input_args(fmt)+[
        "-show_entries","format=duration,format_name,bit_rate:stream=index,codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels,duration:stream_disposition=attached_pic",
        "-of","json"]
    output,_=_run(args,b.state,fd,timeout=20)
    try: raw=json.loads(output)
    except ValueError:
        raise BridgeError("Local media metadata could not be decoded.") from None
    require(isinstance(raw,dict) and isinstance(raw.get("streams"),list) and isinstance(raw.get("format"),dict),
            "Local media program returned malformed metadata.")
    info=raw["format"]
    streams=[]
    for item in raw["streams"][:32]:
        if not isinstance(item,dict) or item.get("codec_type") not in {"video","audio","subtitle","data"}: continue
        typ=item["codec_type"]
        stream={"index":_int(item.get("index")),"type":typ,"codec":_codec(item.get("codec_name"))}
        if typ=="video":
            stream.update(width=_int(item.get("width")),height=_int(item.get("height")),fps=_fps(item.get("avg_frame_rate")),
                          attached_picture=item.get("disposition",{}).get("attached_pic")==1)
        elif typ=="audio":
            stream.update(sample_rate=_int(item.get("sample_rate")),channels=_int(item.get("channels")))
        streams.append(stream)
    duration=_number(info.get("duration"))
    return {"path":path,"bytes":original.st_size,"duration_seconds":duration if duration is not None and duration>=0 else None,
            "container":_codec(info.get("format_name")),"bit_rate":_int(info.get("bit_rate")),
            "streams":streams,"stream_list_truncated":len(raw["streams"])>32}

def probe_media(b,workspace,path):
    """Return compact duration, source size, container, stream/codec information."""
    with _input(b,workspace,path) as (cfg,fd,fmt,s):
        return _probe(b,cfg,fd,fmt,s,path)

def sample_frames(b,workspace,path,timestamps,width=480):
    """Return a compact manifest and JPEGs at or near requested video times."""
    require(isinstance(timestamps,list) and 1<=len(timestamps)<=MAX_FRAMES,
            f"Specify 1–{MAX_FRAMES} timestamps.")
    times=[_finite(t,0,24*3600,"timestamp (seconds)") for t in timestamps]
    require(type(width) is int and 160<=width<=MAX_DIMENSION,f"Use a maximum frame dimension of 160–{MAX_DIMENSION} pixels.")
    require(len(set(times))==len(times),"Use distinct frame timestamps.")
    images=[]
    with _input(b,workspace,path) as (cfg,fd,fmt,s):
        meta=_probe(b,cfg,fd,fmt,s,path)
        require(any(r["type"]=="video" and not r.get("attached_picture") for r in meta["streams"]),
                "No video track is available.")
        for t in times:
            require(meta["duration_seconds"] is None or t<meta["duration_seconds"],"Frame timestamp is outside the video.")
            # Keep the entire frame and its aspect ratio. Output is always one JPEG.
            scale=f"scale=w='min({width},iw)':h='min({width},ih)':force_original_aspect_ratio=decrease"
            cmd=_ffmpeg(cfg)+_input_args(fmt,t)+["-map","0:V:0","-an","-sn","-dn","-frames:v","1",
                "-vf",scale,"-c:v","mjpeg","-q:v","5","-f","image2pipe","pipe:1"]
            data,_=_run(cmd,b.state,fd,timeout=20,out_limit=MAX_FRAME_BYTES)
            require(len(data)>=4 and data[:2]==b"\xff\xd8" and data[-2:]==b"\xff\xd9",
                    "No frame was decoded near that timestamp; choose another time.")
            images.append(data)
    return {"path":path,"frames":[{"requested_seconds":t,"mime_type":"image/jpeg","bytes":len(data)}
            for t,data in zip(times,images)],"timestamp_note":"Approximate sampled frame, not frame-accurate playback."},images

def _window(start,duration):
    return _finite(start,0,24*3600,"start (seconds)"),_finite(duration,1,MAX_WINDOW,"duration (seconds)")

def _effective_duration(meta,start,duration):
    if meta["duration_seconds"] is None: return duration
    require(start<meta["duration_seconds"],"Start time is outside the media.")
    return min(duration,meta["duration_seconds"]-start)

def audio_activity(b,workspace,path,start=0,duration=60):
    """Summarize mean/peak level and quiet spans (-40 dB, >=0.25 seconds)."""
    start,duration=_window(start,duration)
    with _input(b,workspace,path) as (cfg,fd,fmt,s):
        meta=_probe(b,cfg,fd,fmt,s,path)
        require(any(r["type"]=="audio" for r in meta["streams"]),"No audio track is available.")
        seconds=_effective_duration(meta,start,duration)
        cmd=_ffmpeg(cfg,True)+_input_args(fmt,start,seconds)+["-t",f"{seconds:.6f}","-map","0:a:0",
            "-vn","-sn","-dn","-af","silencedetect=noise=-40dB:d=0.25,volumedetect","-f","null","-"]
        _,log=_run(cmd,b.state,fd,timeout=40)
    lines=log.decode("utf-8",errors="replace")
    volume={}
    for key in ["mean_volume","max_volume"]:
        matches=re.findall(r"\b"+key+r":\s*(-?\d+(?:\.\d+)?)\s*dB",lines)
        volume[key+"_db"]=_number(matches[-1]) if matches else None
    spans=[]; beginning=None
    for kind,val in re.findall(r"\bsilence_(start|end):\s*(-?\d+(?:\.\d+)?)",lines):
        t=min(seconds,max(0,float(val)))
        if kind=="start": beginning=t
        elif beginning is not None:
            if t>=beginning: spans.append({"start":round(start+beginning,3),"end":round(start+t,3)})
            beginning=None
    if beginning is not None: spans.append({"start":round(start+beginning,3),"end":round(start+seconds,3)})
    return {"path":path,"start":start,"duration_seconds":round(seconds,3),**volume,
            "quiet_threshold_db":-40,"quiet_spans":spans[:100],"quiet_spans_truncated":len(spans)>100,
            "note":"Fixed amplitude threshold, not a speech detector."}

def scene_changes(b,workspace,path,start=0,duration=60,threshold=0.35):
    """Approximate scene cuts from a 5 fps, downscaled video analysis."""
    start,duration=_window(start,duration)
    threshold=_finite(threshold,0.1,0.9,"scene threshold")
    with _input(b,workspace,path) as (cfg,fd,fmt,s):
        meta=_probe(b,cfg,fd,fmt,s,path)
        require(any(r["type"]=="video" and not r.get("attached_picture") for r in meta["streams"]),"No video track is available.")
        seconds=_effective_duration(meta,start,duration)
        filters=f"scale=320:320:force_original_aspect_ratio=decrease,fps=5,select='gt(scene,{threshold:.3f})',showinfo"
        cmd=_ffmpeg(cfg,True)+_input_args(fmt,start,seconds)+["-t",f"{seconds:.6f}","-map","0:V:0",
            "-an","-sn","-dn","-vf",filters,"-f","null","-"]
        _,log=_run(cmd,b.state,fd,timeout=55)
    times=[]
    for value in re.findall(r"\bpts_time:(-?\d+(?:\.\d+)?)",log.decode("utf-8",errors="replace")):
        t=float(value)
        if 0<=t<=seconds: times.append(round(start+t,3))
    return {"path":path,"start":start,"duration_seconds":round(seconds,3),"threshold":threshold,
            "scene_change_seconds":times[:100],"truncated":len(times)>100,
            "note":"Approximate scene changes only; sampled at 5 fps."}

def transcribe_media(b,workspace,path,start=0,duration=60):
    """Optional local whisper.cpp transcription. No API, install or model download."""
    start,duration=_window(start,duration)
    with _input(b,workspace,path,True) as (cfg,fd,fmt,s):
        meta=_probe(b,cfg,fd,fmt,s,path)
        require(any(r["type"]=="audio" for r in meta["streams"]),"No audio track is available.")
        seconds=_effective_duration(meta,start,duration)
        cmd=_ffmpeg(cfg)+_input_args(fmt,start,seconds)+["-t",f"{seconds:.6f}","-map","0:a:0",
            "-vn","-sn","-dn","-ac","1","-ar","16000","-c:a","pcm_s16le","-f","s16le","pipe:1"]
        audio,_=_run(cmd,b.state,fd,timeout=40,out_limit=3840100)
        require(len(audio)>=2 and len(audio)%2==0,"No audio was decoded in that segment.")
    with tempfile.TemporaryDirectory(prefix="media-",dir=b.state) as tmp:
        wav=Path(tmp)/"audio.wav"
        with wave.open(str(wav),"wb") as writer:
            writer.setnchannels(1); writer.setsampwidth(2); writer.setframerate(16000); writer.writeframes(audio)
        output=Path(tmp)/"transcript"
        argv=[cfg["whisper_cli"],"--model",cfg["whisper_model"],"--file",str(wav),
              "--output-json","--output-file",str(output),"--threads","4","--language","auto","--no-prints"]
        _run(argv,tmp,timeout=180)
        try:
            result=output.with_suffix(".json")
            with result.open("rb") as f: raw=f.read(MAX_TRANSCRIPT+1)
            require(len(raw)<=MAX_TRANSCRIPT,"Transcript exceeds the output limit. Try a shorter segment.")
            body=json.loads(raw)
        except (OSError,ValueError):
            raise BridgeError("Whisper did not return valid JSON; verify the local whisper.cpp installation.") from None
    require(isinstance(body,dict) and isinstance(body.get("transcription"),list),"Whisper transcript has an unexpected format.")
    segments=[]; chars=0; truncated=False
    for item in body["transcription"]:
        if not isinstance(item,dict) or not isinstance(item.get("text"),str) or not isinstance(item.get("offsets"),dict): continue
        a=_number(item["offsets"].get("from")); z=_number(item["offsets"].get("to"))
        if a is None or z is None or a<0 or z<a or a/1000>seconds: continue
        t=item["text"].strip()
        if not t: continue
        if len(segments)>=100 or chars+len(t)>20000:
            truncated=True; break
        chars+=len(t)
        segments.append({"start":round(start+a/1000,3),"end":round(start+min(seconds,z/1000),3),"text":t})
    lang=body.get("result",{})
    lang=lang.get("language") if isinstance(lang,dict) else None
    return {"path":path,"start":start,"duration_seconds":round(seconds,3),"language":_codec(lang),
            "segments":segments,"truncated":truncated,"source":"Local whisper.cpp; machine transcript is not independently verified."}
