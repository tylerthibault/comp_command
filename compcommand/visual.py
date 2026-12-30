"""Short-lived, owner-started visual sessions. Remote tools never grant access."""
import concurrent.futures
import base64
import fcntl
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import secrets
import shutil
from socketserver import TCPServer
import sys
import threading
import time
from urllib.parse import urlsplit
from .core import Bridge, BridgeError, private_file, require
from .jobs import dump_atomic

MAX_REPLY = 8 * 1024 * 1024
MAX_REQUEST = 8192
SESSION_SECONDS = 15 * 60
WIDTH, HEIGHT = 1200, 800


def origin(url):
    """Only explicit HTTP(S) origins. Never allow dashboard or local files."""
    require(isinstance(url, str) and len(url) <= 2048 and not any(ord(c) < 33 or c == '\\' for c in url),
            "Enter a normal HTTP(S) URL.")
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower().rstrip(".")
        port = p.port
    except ValueError:
        raise BridgeError("Invalid browser URL.") from None
    require(p.scheme in {"http", "https"} and host and not p.username and not p.password
            and not p.netloc.endswith(".") and "%" not in p.netloc
            and host != "localhost" and not host.endswith(".localhost"), "Only an approved HTTP(S) origin is allowed; loopback is not supported.")
    # Chromium recognizes unusual numeric IP spellings. Refuse them instead of normalizing.
    try:
        addr = ipaddress.ip_address(host)
        require(not (addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_multicast
                     or getattr(addr, "ipv4_mapped", None)), "Loopback and link-local browser targets are not permitted.")
    except ValueError:
        require("." in host and not host.rsplit(".", 1)[-1].isdigit() and not host.startswith("0x")
                and all(x and x.replace("-", "").isascii() and x.replace("-", "").isalnum() for x in host.split(".")),
                "Use a fully qualified hostname or ordinary IP address.")
        # IDNA and alternate host representations are not accepted.
    return (p.scheme, host, port or (443 if p.scheme == "https" else 80))


def public_url(url):
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}{p.path}"  # no query tokens or fragments in metadata


def chrome_path():
    if sys.platform == "darwin":
        from pathlib import Path
        paths = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                 "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
        return next((p for p in paths if Path(p).is_file()), None)
    return shutil.which("chromium") or shutil.which("google-chrome")


class Browser:
    def __init__(self, url, additional="", *, headless=False, executable=None):
        self.origins = {origin(url)}
        self.origins.update(origin(x) for x in additional.split())
        require(len(self.origins) <= 8, "Choose up to eight explicit origins.")
        require(all(urlsplit(x).path in {"", "/"} and not urlsplit(x).query and not urlsplit(x).fragment
                    for x in additional.split()), "Additional sites must be origins, not page paths.")
        self.pw = self.browser = self.context = self.page = None
        self.snapshot_id = None
        self.snapshot_url = ""
        self.snapshot_time=0
        executable = executable or chrome_path()
        require(executable, "Install Chrome, Brave, or Edge first. No existing browser profile is accessed.")
        try:
            from playwright.sync_api import sync_playwright
            self.pw = sync_playwright().start()
            self.browser = self.pw.chromium.launch(executable_path=executable, headless=headless,
                timeout=15000, chromium_sandbox=not headless, args=["--disable-background-networking", "--disable-extensions"])
            self.context = self.browser.new_context(viewport={"width": WIDTH, "height": HEIGHT},
                accept_downloads=False, service_workers="block")
            self.context.set_default_timeout(3500)
            self.context.set_default_navigation_timeout(7000)
            self.context.route("**/*", self.route)
            # WebSockets can otherwise bypass HTTP request routing. May limit live logs.
            self.context.route_web_socket("**/*", lambda ws: ws.close())
            self.page = self.context.new_page()
            self.context.on("page", lambda page: page.close() if page != self.page else None)
            self.page.on("dialog", lambda dialog: dialog.dismiss())
            self.page.on("download", lambda download: download.cancel())
            self.page.on("filechooser", lambda chooser: chooser.set_files([]))
            self.page.goto(url, wait_until="domcontentloaded")
            self.check()
        except Exception as exc:
            self.close()
            if isinstance(exc, BridgeError): raise
            raise BridgeError("Browser could not start or open that approved site. Check Chrome installation and site access.") from None

    def allowed(self, url):
        try: return origin(url) in self.origins
        except BridgeError: return False

    def route(self, route):
        try:
            if self.allowed(route.request.url): route.continue_()
            else: route.abort()
        except Exception:
            pass

    def check(self):
        require(self.page and not self.page.is_closed() and self.allowed(self.page.url),
                "The controlled browser closed or left the approved site. Stop and start a new session locally.")
        require(len(self.context.pages)==1, "Unexpected browser tab. Stop and start locally.")

    def status(self):
        self.check()
        return {"kind": "browser", "url": public_url(self.page.url), "viewport": [WIDTH, HEIGHT]}

    def snapshot(self):
        self.check()
        # Hide credential inputs even if a website visually reveals a password.
        masks = []
        for frame in self.page.frames:
            masks.append(frame.locator('input[type=password], input[autocomplete*=password], input[autocomplete=one-time-code]'))
        data = self.page.screenshot(type="jpeg",quality=75,mask=masks,timeout=3500)
        self.check()
        self.snapshot_id = secrets.token_hex(16)
        self.snapshot_url = self.page.url
        self.snapshot_time=time.monotonic()
        return {**self.status(), "snapshot_id":self.snapshot_id, "jpeg":base64.b64encode(data).decode("ascii")}

    def action(self, op, data):
        self.check()
        require(self.snapshot_id and data.get("snapshot_id") == self.snapshot_id and self.page.url == self.snapshot_url and time.monotonic()-self.snapshot_time<=90,
                "Take a fresh visual snapshot before each action.")
        self.snapshot_id = None
        if op == "navigate":
            url=data.get("url")
            require(self.allowed(url), "Navigation outside the owner's approved origins is blocked.")
            self.page.goto(url,wait_until="domcontentloaded")
        elif op == "click":
            x,y=data.get("x"),data.get("y")
            require(type(x) is int and type(y) is int and 0<=x<WIDTH and 0<=y<HEIGHT,"Click must be inside the page viewport.")
            self.page.mouse.click(x,y)
        elif op == "scroll":
            dy=data.get("dy")
            require(type(dy) is int and -1200<=dy<=1200 and dy != 0,"Scroll by a nonzero amount up to 1200 pixels.")
            self.page.mouse.wheel(0,dy)
        elif op == "type":
            value=data.get("text")
            require(isinstance(value,str) and 0<len(value)<=1000 and not any(ord(c)<32 or ord(c)==127 for c in value),
                    "Enter up to 1000 ordinary text characters, without keyboard shortcuts or control characters.")
            # No script execution exposed. Fixed DOM check only; a remote client cannot
            # send keys to browser chrome, password fields, or system dialogs.
            permit = self.page.evaluate("""() => {
                let e=document.activeElement;
                return !!e && (e.tagName==='TEXTAREA' || (e.tagName==='INPUT' && ['text','search','email','url','tel','number'].includes(e.type)) || e.isContentEditable)
                  && !['current-password','new-password','one-time-code'].includes(e.autocomplete) && !e.readOnly && !e.disabled;
            }""")
            require(permit,"Select an ordinary text field. Enter passwords and codes yourself in the visible browser.")
            self.page.keyboard.insert_text(value)
        else: raise BridgeError("Unknown browser action.")
        self.check()
        return self.status()

    def close(self):
        for target in (self.context,self.browser):
            if target:
                try: target.close()
                except Exception: pass
        if self.pw:
            try: self.pw.stop()
            except Exception: pass


class _LoopbackServer(ThreadingHTTPServer):
    def server_bind(self):
        # No reverse DNS is needed for this private IPC endpoint. On macOS,
        # HTTPServer.server_bind calls getfqdn(), which can block for seconds.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Visual:
    """Local dashboard owns the session and one serial worker; no remote start."""
    def __init__(self, config, browser_factory=Browser, clock=time.monotonic):
        self.config=config
        self.state=Bridge(config).state
        self.browser_factory=browser_factory
        self.clock=clock
        self.backend=None
        self.deadline=0
        self.paused=True
        self.caller=None
        self.executor=None
        self.listener=None
        self.lock_file=None
        self.token=None
        self.guard=threading.Lock()
        self.start_lock=threading.Lock()
        self.stopping=threading.Event()
        self.watch=None

    def _start_broker(self):
        with self.start_lock:
            self._start_broker_locked()

    def _start_broker_locked(self):
        require(not self.stopping.is_set(),"Visual dashboard is closed.")
        if self.listener: return
        lock=(self.state/"visual.lock").open("a",encoding="utf-8")
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise BridgeError("Another CompCommand dashboard already owns visual control.") from None
        self.lock_file=lock
        self.token=secrets.token_urlsafe(32)
        self.executor=concurrent.futures.ThreadPoolExecutor(max_workers=1,thread_name_prefix="cc-visual")
        service=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                try:
                    require(self.path=="/action" and self.client_address[0]=="127.0.0.1"
                        and self.headers.get_all("Authorization",[])==["Bearer "+service.token]
                        and self.headers.get_all("Origin",[])==[]
                        and self.headers.get_all("Sec-Fetch-Site",[])==[]
                        and self.headers.get_content_type()=="application/json","Visual request refused.")
                    lengths=self.headers.get_all("Content-Length",[])
                    require(len(lengths)==1 and lengths[0].isdigit() and 0<int(lengths[0])<=MAX_REQUEST
                            and not self.headers.get_all("Transfer-Encoding",[]),"Invalid visual request length.")
                    self.connection.settimeout(3)
                    request=json.loads(self.rfile.read(int(lengths[0])))
                    require(isinstance(request,dict),"Invalid visual request.")
                    result=service.remote(request)
                    response={"ok":True,"result":result}
                except BridgeError as e: response={"ok":False,"error":str(e)}
                except Exception: response={"ok":False,"error":"Visual operation failed safely. Check the local dashboard."}
                payload=json.dumps(response).encode()
                if len(payload)>MAX_REPLY: payload=b'{"ok":false,"error":"Visual response too large."}'
                self.send_response(200); self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(payload))); self.end_headers()
                try: self.wfile.write(payload)
                except OSError: pass
        listener=None
        serving=False
        published=False
        try:
            listener=_LoopbackServer(("127.0.0.1",0),Handler)
            listener.daemon_threads=True
            dump_atomic(self.state/"visual.json",{"port":listener.server_port,"token":self.token})
            published=True
            self.listener=listener
            threading.Thread(target=listener.serve_forever,kwargs={"poll_interval":.2},daemon=True).start()
            serving=True
            self.watch=threading.Thread(target=self._watch,daemon=True)
            self.watch.start()
        except Exception:
            # Startup is all-or-nothing. Never leak a socket, executor, or
            # owner lock if registration, binding, or thread startup fails.
            if listener:
                if serving: listener.shutdown()
                listener.server_close()
            if published: (self.state/"visual.json").unlink(missing_ok=True)
            self.executor.shutdown(wait=True,cancel_futures=True)
            lock.close()
            self.listener=self.executor=self.lock_file=self.token=self.watch=None
            raise

    def _watch(self):
        while not self.stopping.wait(.5):
            if self.backend and self.clock()>=self.deadline:
                try: self._submit(self._expire, remote=True)
                except BridgeError: pass

    def _submit(self, fn, *, remote=False):
        require(self.executor is not None and not self.stopping.is_set(),"Visual control is off. Start a session in CCW.")
        acquired=self.guard.acquire(blocking=not remote)
        require(acquired,"Visual control is busy. Wait for the current action.")
        future=None
        try:
            future=self.executor.submit(fn)
            return future.result(timeout=25)
        except concurrent.futures.TimeoutError:
            self.paused=True
            raise BridgeError("Visual action timed out. Remote control was paused.") from None
        finally:
            if future is not None and not future.done():
                future.add_done_callback(lambda _:self.guard.release())
            else:self.guard.release()

    def _expire(self):
        if self.backend and self.clock()>=self.deadline: self._stop()

    def _stop(self):
        if self.backend:
            self.backend.close()
            self.backend=None
        self.deadline=0
        self.paused=True
        self.caller=None

    def start_browser(self,url,additional=""):
        origin(url)  # reject before starting broker
        self._start_broker()
        def start():
            self._stop()
            self.backend=self.browser_factory(url,additional)
            self.deadline=self.clock()+SESSION_SECONDS
            self.paused=True
            return self._status()
        return self._submit(start)

    def start_native(self, app):
        self._start_broker()
        def start():
            from .native_visual import Native
            self._stop()
            self.backend=Native(app)
            self.deadline=self.clock()+SESSION_SECONDS
            self.paused=True
            return self._status()
        return self._submit(start)

    def _status(self):
        self._expire()
        if not self.backend: return {"active":False}
        try: info=self.backend.status()
        except Exception:
            self._stop();return {"active":False}
        return {"active":True,"paused":self.paused,"seconds_remaining":max(0,int(self.deadline-self.clock())),**info}

    def status(self):
        if not self.executor: return {"active":False}
        return self._submit(self._status)

    def pause(self, paused=True):
        if paused: self.paused=True
        def change():
            require(self._status()["active"],"No active visual session.")
            self.paused=paused
            self.caller=None
            self.backend.snapshot_id=None
        self._submit(change)

    def stop(self):
        self.paused=True
        if self.executor: self._submit(self._stop)

    def remote(self,request):
        op=request.get("op")
        caller=request.get("caller")
        require(isinstance(caller,str) and 1<=len(caller)<=80,"Missing visual connection identity.")
        require(op in {"status","snapshot","click","scroll","type","navigate","native_press","native_set","stop"},
                "Unknown visual operation. Only the owner can start or enable a session.")
        def call():
            if op=="stop":
                self._stop();return {"active":False}
            status=self._status()
            if op=="status":
                if self.caller is not None and self.caller!=caller:
                    return {**{k:v for k,v in status.items() if k!="url"},"paused":True,"reconnect_requires_enable":True}
                return {k:v for k,v in status.items() if k!="url"} if status.get("paused") else status
            require(status["active"] and not status["paused"],"Visual control is paused, off or expired. Enable it locally in CCW.")
            require(self.caller in (None,caller),"The MCP connection changed. Pause and enable again in CCW.")
            if op=="snapshot":
                self.caller=caller
                return self.backend.snapshot()
            require(self.caller==caller,"Take a snapshot first on this connection.")
            return self.backend.action(op,request)
        return self._submit(call,remote=True)

    def close(self):
        # Serialize with broker initialization so dashboard shutdown cannot
        # race a partially constructed listener.
        with self.start_lock:
            if self.stopping.is_set(): return
            try:
                if self.executor: self.stop()
            finally:
                self.stopping.set()
                if self.listener:
                    self.listener.shutdown();self.listener.server_close()
                if self.executor:
                    self.executor.shutdown(wait=True,cancel_futures=True)
                if self.lock_file:
                    try: (self.state/"visual.json").unlink(missing_ok=True)
                    finally: self.lock_file.close()


def client(bridge,op,*,caller="local-test",**args):
    path=bridge.state/"visual.json"
    if not path.exists():
        if op in {"status","stop"}: return {"active":False}
        raise BridgeError("Visual control is off. The owner must start it in CCW.")
    con=None
    try:
        private_file(path)
        registration=json.loads(path.read_text(encoding="utf-8"))
        require(type(registration["port"]) is int and 1<=registration["port"]<=65535,"Invalid visual broker.")
        con=http.client.HTTPConnection("127.0.0.1",registration["port"],timeout=28)
        payload=json.dumps({"op":op,"caller":caller,**args}).encode()
        require(len(payload)<=MAX_REQUEST,"Visual request too large.")
        con.request("POST","/action",body=payload,headers={"Content-Type":"application/json","Authorization":"Bearer "+registration["token"]})
        response=con.getresponse(); raw=response.read(MAX_REPLY+1)
        require(response.status==200 and len(raw)<=MAX_REPLY,"Visual broker response refused.")
        body=json.loads(raw)
        require(body.get("ok"),body.get("error","Visual request refused."))
        return body["result"]
    except (OSError,ValueError,KeyError,http.client.HTTPException):
        if op in {"status","stop"}: return {"active":False}
        raise BridgeError("No active visual dashboard. Ask the owner to open CCW.") from None
    finally:
        if con: con.close()
