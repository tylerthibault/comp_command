"""Experimental Mac accessibility controls for explicit, known application bundles.

No global screen capture, keyboard, shell, AppleScript, clipboard, application
launch, or control of Finder, browser chrome, Terminal, or System Settings.
"""
import secrets
import sys
import time
from .core import BridgeError, require

APPS = {
    "com.thibaultsolutions.reelforge":"ReelForge",
    "com.apple.TextEdit":"TextEdit",
    "com.apple.Preview":"Preview",
    "com.apple.calculator":"Calculator",
    "com.apple.iWork.Pages":"Pages",
    "com.apple.iWork.Numbers":"Numbers",
    "com.apple.iWork.Keynote":"Keynote",
}
PRESS_ROLES={"AXButton","AXCheckBox","AXRadioButton","AXToggle","AXDisclosureTriangle","AXTab"}
TEXT_ROLES={"AXTextField","AXTextArea"}

class Native:
    def __init__(self, bundle, *, adapter=None):
        require(bundle in APPS,"Choose a supported native application.")
        self.bundle=bundle
        self.adapter=adapter or MacAX(bundle)
        self.snapshot_id=None
        self.nodes={}
        self.window=None

    def status(self):
        require(self.adapter.alive(),"The selected application closed. Start again locally.")
        return {"kind":"native","application":APPS[self.bundle]}

    def snapshot(self):
        self.status()
        self.window, nodes=self.adapter.inspect()
        require(self.window is not None,"Open a document or window in the selected application.")
        self.nodes={node["id"]:(ref,node) for ref,node in nodes}
        self.snapshot_id=secrets.token_hex(16)
        return {**self.status(),"snapshot_id":self.snapshot_id,"elements":[node for _,node in nodes]}

    def action(self,op,data):
        self.status()
        require(self.snapshot_id and self.snapshot_id==data.get("snapshot_id"),"Inspect the native window again before each action.")
        self.snapshot_id=None
        require(op in {"native_press","native_set"},"The native session supports only accessibility controls.")
        require(type(data.get("element_id")) is int and data["element_id"] in self.nodes,"Choose an element from the latest native snapshot.")
        ref,node=self.nodes[data["element_id"]]
        require(self.adapter.verify(self.window,ref,node),"The window or control changed. Inspect it again.")
        if op=="native_press":
            require(node.get("press"),"That control does not support pressing.")
            self.adapter.press(ref)
        else:
            value=data.get("text")
            require(node.get("editable") and isinstance(value,str) and 0<len(value)<=1000
                    and not any(ord(c)<32 or ord(c)==127 for c in value),"Choose an ordinary editable text field and enter up to 1000 plain characters.")
            self.adapter.set_text(ref,value)
        return self.status()

    def close(self):
        self.snapshot_id=None;self.nodes={};self.window=None

class MacAX:
    def __init__(self,bundle):
        require(sys.platform=="darwin","Native application controls require macOS.")
        try:
            import ApplicationServices as AX
            from AppKit import NSRunningApplication, NSWorkspace
            from CoreFoundation import CFEqual
        except ImportError:
            raise BridgeError("Native accessibility dependencies are unavailable. Update CompCommand on your Mac.") from None
        self.ax,self.equal=AX,CFEqual
        self.workspace=NSWorkspace.sharedWorkspace()
        require(AX.AXIsProcessTrusted(),"Grant CompCommand/Python Accessibility permission in macOS System Settings, then try again locally.")
        apps=NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle)
        require(len(apps)==1,"Open one instance of the chosen application first.")
        self.running=apps[0];self.pid=int(self.running.processIdentifier())
        self.app=AX.AXUIElementCreateApplication(self.pid)
        AX.AXUIElementSetMessagingTimeout(self.app,0.25)

    def alive(self):
        return not self.running.isTerminated() and self.ax.AXIsProcessTrusted()

    def get(self,ref,name):
        try:
            error,result=self.ax.AXUIElementCopyAttributeValue(ref,name,None)
            if error==0:return result
        except Exception: pass
        return None

    def label(self,ref):
        # Labels only, never AXValue, selection, document contents or password values.
        for attr in ("AXTitle","AXDescription","AXHelp"):
            v=self.get(ref,attr)
            if isinstance(v,str) and v:return v[:160]
        return ""

    def info(self,ref):
        role=self.get(ref,"AXRole") or ""
        subrole=self.get(ref,"AXSubrole") or ""
        secure="secure" in str(subrole).lower() or "password" in str(subrole).lower()
        enabled=self.get(ref,"AXEnabled")==True
        if secure:return {"role":str(role),"label":"Secure input (hidden)","press":False,"editable":False}
        try: err,actions=self.ax.AXUIElementCopyActionNames(ref,None)
        except Exception: err,actions=1,[]
        try: err2,editable=self.ax.AXUIElementIsAttributeSettable(ref,"AXValue",None)
        except Exception: err2,editable=1,False
        return {"role":str(role),"label":self.label(ref),
                "press":bool(enabled and role in PRESS_ROLES and err==0 and "AXPress" in (actions or [])),
                "editable":bool(enabled and role in TEXT_ROLES and err2==0 and editable)}

    def foreground(self):
        app=self.workspace.frontmostApplication()
        return app is not None and int(app.processIdentifier())==self.pid

    def inspect(self):
        require(self.foreground(),"Bring the selected application to the foreground before inspecting controls.")
        window=self.get(self.app,"AXFocusedWindow") or self.get(self.app,"AXMainWindow")
        if window is None:return None,[]
        require(self.get(window,"AXSubrole")!="AXDialog","Dismiss modal dialogs locally before using native control.")
        nodes=[];seen=0;deadline=time.monotonic()+8
        queue=[(window,0)]
        while queue and seen<100 and time.monotonic()<deadline:
            ref,depth=queue.pop(0);seen+=1
            node=self.info(ref)
            if node["label"] or node["press"] or node["editable"]:
                node["id"]=len(nodes)+1;nodes.append((ref,node))
            if depth<8 and node["role"] not in {"AXMenu","AXMenuBar","AXSheet","AXDialog"}:
                children=self.get(ref,"AXChildren") or []
                queue.extend((child,depth+1) for child in children[:35])
        return window,nodes

    def verify(self,window,ref,expected):
        if not self.foreground():return False
        current=self.get(self.app,"AXFocusedWindow") or self.get(self.app,"AXMainWindow")
        if current is None or not self.equal(current,window):return False
        if self.get(current,"AXSubrole")=="AXDialog":return False
        try:
            error,pid=self.ax.AXUIElementGetPid(ref,None)
            if error or pid!=self.pid:return False
            return self.info(ref)=={k:v for k,v in expected.items() if k!="id"}
        except Exception:return False

    def press(self,ref):
        require(self.ax.AXUIElementPerformAction(ref,"AXPress")==0,"The application refused the action.")

    def set_text(self,ref,value):
        require(self.ax.AXUIElementSetAttributeValue(ref,"AXValue",value)==0,"The application refused the text change.")
