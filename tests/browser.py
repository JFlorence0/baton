"""Headless Chrome driven over a pipe (its DevTools protocol), for what only a real page can show: dropping, pasting and
picking files. Standard library only, and it opens no port."""
import base64
import json
import os
import select
import subprocess
import time


# Test browsers can inherit a temporary HOME without a keychain.
CHROME_FLAGS = ("--headless=new", "--disable-gpu", "--no-first-run", "--use-mock-keychain", "--password-store=basic")


class Browser:
    def __init__(self, chrome, folder, address, before=""):  # before: a script that runs ahead of the page's own, on every load
        there, self.out = os.pipe()
        self.back, here = os.pipe()

        def wire():  # Chrome reads commands on 3 and answers on 4
            a, b = os.dup(there), os.dup(here)
            os.dup2(a, 3)
            os.dup2(b, 4)
        self.proc = subprocess.Popen([chrome, *CHROME_FLAGS, "--window-size=1200,900", "--remote-debugging-pipe",
                                      f"--user-data-dir={folder}", "about:blank"], preexec_fn=wire, close_fds=False,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(there)
        os.close(here)
        self.n, self.left, self.session = 0, b"", None
        try:
            self.connect(address, before)
        except BaseException:
            self.close()
            raise

    def connect(self, address, before):
        target = next(t for t in self.do("Target.getTargets")["targetInfos"] if t["type"] == "page")["targetId"]
        self.session = self.do("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        self.do("Page.enable")
        if before:
            self.do("Page.addScriptToEvaluateOnNewDocument", source=before)
        self.do("Page.navigate", url=address)
        self.wait("document.readyState === 'complete' && !document.querySelector('#composer.away')")

    def do(self, method, **params):
        self.n += 1
        ask = dict({"id": self.n, "method": method, "params": params}, **({"sessionId": self.session} if self.session else {}))
        os.write(self.out, json.dumps(ask).encode() + b"\0")
        until = time.time() + 20
        while time.time() < until:
            while b"\0" in self.left:
                one, self.left = self.left.split(b"\0", 1)
                said = json.loads(one)
                if said.get("id") == self.n:
                    if "error" in said:
                        raise AssertionError(f"{method}: {said['error']}")
                    return said["result"]
            if select.select([self.back], [], [], 1)[0]:
                chunk = os.read(self.back, 1 << 20)
                if not chunk:  # EOF stays readable, even when Chrome aborted before loading the page.
                    raise AssertionError(f"Chrome closed its pipe during {method} (exit code {self.proc.poll()})")
                self.left += chunk
        raise AssertionError(f"Chrome didn't answer {method}")

    def js(self, code):
        """What this expression gives, waiting for it if it's a promise."""
        got = self.do("Runtime.evaluate", expression=code, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in got:
            raise AssertionError(got["exceptionDetails"])
        return got["result"].get("value")

    def wait(self, code, seconds=10):
        until = time.time() + seconds
        while time.time() < until:
            got = self.js(code)
            if got:
                return got
            time.sleep(0.05)
        raise AssertionError(f"waited {seconds}s for {code}")

    def press(self, key, code, number, modifiers=0):
        """One key, as you'd press it. modifiers: 1 Option, 2 Control, 4 Command, 8 Shift."""
        for kind in ("rawKeyDown", "keyUp"):
            self.do("Input.dispatchKeyEvent", type=kind, key=key, code=code, windowsVirtualKeyCode=number, modifiers=modifiers)

    def drop(self, paths, x=700, y=300):
        """Files dragged in from outside the browser, as the system would."""
        data = {"items": [], "files": [str(p) for p in paths], "dragOperationsMask": 1}
        for kind in ("dragEnter", "dragOver"):
            self.do("Input.dispatchDragEvent", type=kind, x=x, y=y, data=data)
        hint = self.js("!document.getElementById('drop-here').hidden")
        self.do("Input.dispatchDragEvent", type="drop", x=x, y=y, data=data)
        return hint

    def pick(self, button, paths):
        """Press a button that opens the file picker, and choose these."""
        self.do("Page.setInterceptFileChooserDialog", enabled=True)
        self.do("Runtime.evaluate", expression=f"{button}.click()", userGesture=True)
        node = self.do("Runtime.evaluate", expression="document.getElementById('pick-pics')")["result"]["objectId"]
        self.do("DOM.setFileInputFiles", files=[str(p) for p in paths], objectId=node)

    def paste(self, files=(), text=""):
        """A paste with these files [(name, type, bytes)] and text. The computer's own clipboard isn't touched."""
        made = [[name, kind, base64.b64encode(data).decode()] for name, kind, data in files]
        return self.js("(function (files, text) { var d = new DataTransfer(); if (text) d.setData('text/plain', text);"
                       " files.forEach(function (f) { d.items.add(new File([Uint8Array.from(atob(f[2]), function (c) { return c.charCodeAt(0); })], f[0], { type: f[1] })); });"
                       " var e = new ClipboardEvent('paste', { clipboardData: d, bubbles: true, cancelable: true });"
                       f" document.getElementById('text').dispatchEvent(e); return e.defaultPrevented; }})({json.dumps(made)}, {json.dumps(text)})")

    def shot(self, path):
        with open(path, "wb") as f:
            f.write(base64.b64decode(self.do("Page.captureScreenshot", format="png")["data"]))

    def close(self):
        self.proc.kill()
        self.proc.wait()
        os.close(self.out)
        os.close(self.back)
