"""`baton app`: a page on this computer to chat, start baton jobs and watch them. One server, for one person.

It listens on 127.0.0.1 only. Every request must name that address as its Host, come from this page or from no
page at all, and carry the secret made for this launch. The jobs it starts are ordinary background baton runs in
their own sessions, so closing the page or stopping the app never stops one.
"""
import fcntl
import hmac
import json
import os
import re
import secrets
import signal
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import chats, config, dashboard, jobs, runs, usage, watch
from .chats import No
from .config import ConfigError

# The same one each time, so your browser remembers the notification setting; any other if it's taken. Tests set it to 0.
PORT = int(os.environ.get("BATON_APP_PORT") or 8377)
BODY_MAX = 1_000_000
PICKED_UP = 20    # seconds for a job to be going again
GROK_EVERY = 600  # seconds between asking Grok for its plan usage, if you use Grok
PAGE = Path(__file__).with_name("app.html")


def folder():
    where = runs.home() / "app"
    where.mkdir(parents=True, exist_ok=True)
    return where


class App:
    """What the page can see and do. Everything except the project list is about the selected project."""

    def __init__(self, started_in):
        self.lock = threading.RLock()
        self.watch = watch.Watch()
        self.chats = chats.Chats(self.watch)
        self.settings_file = folder() / "settings.json"
        try:
            self.settings = json.loads(self.settings_file.read_text())
        except (OSError, ValueError):
            self.settings = {}
        self.settings = {"project": self.settings.get("project"), "added": [p for p in self.settings.get("added") or [] if isinstance(p, str)]}
        if Path(started_in, config.PROJECT_FILE).exists() and str(started_in) not in self.settings["added"]:
            self.settings["added"].append(str(started_in))
        known = self.projects(self.watch.runs())
        if self.settings["project"] not in known:
            self.settings["project"] = str(started_in) if str(started_in) in known else (known[0] if known else None)
        runs.save_private(self.settings_file, self.settings)

    # Projects
    def projects(self, every):
        """Folders baton has run in or you added, that still exist. The most recently used come first."""
        used = [r.state["project"] for r in reversed(every)]
        return [p for p in dict.fromkeys(used + self.settings["added"]) if os.path.isdir(p)]

    @property
    def project(self):
        return self.settings["project"]

    def choose(self, body):
        with self.lock:
            path = text_of(body, "path")
            if path not in self.projects(self.watch.runs()):
                raise No("That project isn't in the list.")
            self.settings["project"] = path
            runs.save_private(self.settings_file, self.settings)
        return {}

    def add(self, body):
        given = text_of(body, "path")
        path = Path(given).expanduser()
        if not path.is_absolute():
            raise No("Give the folder's full path, starting with / or ~.")
        if not path.is_dir():
            raise No("There's no folder there.")
        path = path.resolve()
        if not (path / config.PROJECT_FILE).is_file():
            raise No("That folder has no .baton.json. Add one first (copy baton.example.json), then try again.")
        try:
            config.load(path)
        except ConfigError as e:
            raise No(f"Its settings have a mistake: {e}")
        with self.lock:
            if str(path) not in self.settings["added"]:
                self.settings["added"].append(str(path))
                runs.save_private(self.settings_file, self.settings)
        return {"path": str(path)}

    # What the page shows
    def state(self, _):
        every, mine = self.watch.runs(), self.chats.jobs()
        here, needs = {}, {}
        for r in every:
            status = watch.status_of(r)
            if r.state["project"] == self.project:
                here[r.id] = watch.brief(r, status)
            if watch.needs_you(r, status):
                needs[r.state["project"]] = needs.get(r.state["project"], 0) + 1
        problem = None
        if self.project:
            try:
                self.watch.config(self.project)
            except ConfigError as e:
                problem = f"This project's settings have a mistake, so nothing can start: {e}"
        plans, thresholds = self.watch.plans(self.project or "")
        others = [j for j in reversed(here.values()) if j["id"] not in mine]
        shown = [j for i, j in enumerate(others) if i < watch.OTHERS_SHOWN or j["status"] == "running" or (j["status"] in watch.NEEDS_YOU and not j["dismissed"])]
        return {"project": self.project, "problem": problem, "plans": plans, "thresholds": thresholds,
                "chats": self.chats.listed(self.project, here), "other": shown, "older": len(others) - len(shown),
                "projects": [{"path": p, "name": os.path.basename(p) or p, "needs": needs.get(p, 0)} for p in self.projects(every)]}

    def job(self, query):
        run = self.run(query.get("id"))
        chat = self.chats.jobs().get(run.id)
        return dict(self.watch.detail(run), chat=chat and {"id": chat["id"], "title": chat["title"]})

    def chat(self, query):
        return self.chats.shown(self.project, query.get("id"))

    # Chatting
    def send(self, body):
        chat = text_of(body, "chat") if body.get("chat") else None
        return {"chat": self.chats.send(self.project, chat, text_of(body, "text"), body.get("direct") is True)}

    def quiet(self, body):
        self.chats.stop(self.project, text_of(body, "chat"))

    def override(self, body):
        self.chats.yours(self.project, text_of(body, "chat"), text_of(body, "message"), "refused")

    def start(self, body):
        self.chats.yours(self.project, text_of(body, "chat"), text_of(body, "message"), "held")

    def run(self, run_id):
        run = self.project and self.watch.run(run_id, self.project)
        if not run:
            raise No("That job isn't in this project.")
        return run

    def dashboard(self):
        cfg = self.watch.config_or_example(self.project or "")
        return dashboard.render(dashboard.collect(self.project or "", cfg))

    # One job: each of these only when its page offers it
    def stop(self, body):
        starting = body.get("job")
        chat = self.chats.jobs().get(starting) if isinstance(starting, str) else None
        if chat and chat["project"] == self.project and not self.watch.run(starting, self.project):
            jobs.stop_starting(starting)  # it's still choosing a route, so there's no run to keep
            return
        done, said = jobs.stop(runs.Run(self.offered(body, "stop").dir))
        if not done:
            raise No(said[0].upper() + said[1:])

    def answer(self, body):
        text = text_of(body, "text")
        self.pick_up(body, "answer", [], " -" if text == "-" else text)  # a bare - would mean stdin

    def retry(self, body):
        self.pick_up(body, "retry", [])

    def hand_over(self, body):
        self.pick_up(body, "handover", ["--switch"])

    def dismiss(self, body):
        run = runs.Run(self.offered(body, "dismiss").dir)
        run.state["dismissed"] = runs.now()
        run.write_state()

    def offered(self, body, what):
        run = self.run(body.get("job"))
        if what not in self.watch.detail(run)["can"]:
            raise No(f"That job is {watch.status_of(run).replace('_', ' ')} now, so that can't be done.")
        return run

    def pick_up(self, body, what, flags, answer=None):
        """`baton continue` in the background, like a chat outside would do it. Returns once it's going."""
        run = self.offered(body, what)
        with self.lock:
            if run.id in self.chats.moving:
                raise No("That's already on its way.")
            self.chats.moving.add(run.id)
        try:
            onward = self.watch.detail(run)["next"]
            if watch.status_of(run) == "running":
                done, said = jobs.stop(runs.Run(run.dir))
                if not done:
                    raise No(said[0].upper() + said[1:])
            child = jobs.spawn(["continue", *flags, "--", run.id] + ([answer] if answer else []), run.id, cwd=self.project)
            threading.Thread(target=child.wait, daemon=True).start()
            until = time.time() + PICKED_UP
            while time.time() < until:
                ended = child.returncode is not None  # looked at first: it may save its number and end in between
                if runs.Run(run.dir).state.get("pid") == child.pid:
                    break
                if ended:
                    raise No(jobs.outcome(run.id)[2][-1500:] or "Baton ended without picking it up, and didn't say why.")
                time.sleep(0.1)
        finally:
            self.chats.moving.discard(run.id)
        chat, task = self.chats.jobs().get(run.id), chats.short(run.state["task"], 60)
        if chat:
            did = {"answer": f"answered “{task}”: {answer}", "retry": f"picked “{task}” up again", "handover": f"handed “{task}” to {onward}"}[what]
            self.chats.add(chat, "note", text=f"You {did}", tell=f"The person {did} (job {run.id})")

    READS = {"api/state": state, "api/job": job, "api/chat": chat}
    ACTS = {"api/project": choose, "api/project/add": add, "api/chat/send": send, "api/chat/stop": quiet,
            "api/chat/override": override, "api/chat/start": start,
            "api/job/stop": stop, "api/job/answer": answer, "api/job/retry": retry, "api/job/handover": hand_over, "api/job/dismiss": dismiss}
    ANYWHERE = ("api/project", "api/project/add")  # the ones that aren't about the project the page is showing

    def act(self, path, body):
        if path not in self.ANYWHERE and body.get("project") != self.project:
            raise No("This project was changed in another tab. Reload the page.")
        return self.ACTS[path](self, body) or {}

    def post_reports(self):
        """Every second, page open or not: what became of the chats' jobs."""
        while True:
            try:
                self.chats.tick()
            except Exception:
                traceback.print_exc()
            time.sleep(1)

    def keep_grok_fresh(self):
        """Grok keeps its usage nowhere, so it's asked now and then, away from the page's own requests."""
        while True:
            try:
                usage.refresh_grok(self.watch.runs(), self.watch.config_or_example(self.project or ""))
            except Exception:
                traceback.print_exc()
            time.sleep(GROK_EVERY)


def text_of(body, key):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise No("That was empty.")
    if len(value) > chats.TEXT_MAX:
        raise No(f"That's too long: {len(value):,} characters, and the limit is {chats.TEXT_MAX:,}.")
    return value.replace("\0", "").strip()


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "baton", ""
    timeout = 30

    def do_GET(self):
        url = urlsplit(self.path)
        if not self.from_here(post=False):
            return self.refuse()
        given = parse_qs(url.query).get("key", [""])[0]
        if url.path == "/" and given:
            if not self.server.is_secret(given):
                return self.refuse()
            self.send_response(303)  # the secret moves from the address to a cookie no script can read
            self.send_header("Set-Cookie", f"{self.server.cookie}={self.server.secret}; HttpOnly; SameSite=Strict; Path=/")
            self.send_header("Location", "/")
            return self.finish_with(b"", "text/plain")
        if not self.has_secret():
            return self.refuse()
        try:
            if url.path == "/":
                return self.page(self.server.page, "frame-ancestors 'none'")
            if url.path == "/dashboard":
                return self.page(self.server.app.dashboard(), "frame-ancestors 'self'")
            read = App.READS.get(url.path.lstrip("/"))
            if not read:
                return self.json({"error": "There's nothing here."}, 404)
            return self.json(read(self.server.app, {k: v[0] for k, v in parse_qs(url.query).items()}))
        except No as e:
            return self.json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page went away
        except Exception as e:
            return self.failed(e)

    def do_POST(self):
        if not self.from_here(post=True) or not self.has_secret():
            return self.refuse()
        path = urlsplit(self.path).path.lstrip("/")
        try:
            size = int(self.headers.get("Content-Length") or -1)
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json" or not 0 <= size <= BODY_MAX:
                return self.json({"error": "That's too long to send, or isn't what this page sends."}, 400)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except ValueError:
            return self.json({"error": "That couldn't be read."}, 400)
        if path not in App.ACTS:
            return self.json({"error": "There's nothing here."}, 404)
        try:
            return self.json(self.server.app.act(path, body))
        except (No, ConfigError) as e:
            return self.json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            return self.failed(e)

    # Who's asking
    def from_here(self, post):
        """The Host must be this server's own address, so a name that points at 127.0.0.1 gets nothing (DNS
        rebinding). Anything another website makes your browser send names that site, or says it's cross-site."""
        if self.headers.get_all("Host") != [self.server.host]:
            return False
        origin = self.headers.get("Origin")
        if origin != f"http://{self.server.host}" and (post or origin is not None):
            return False
        return self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")

    def has_secret(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self.server.cookie and self.server.is_secret(value):
                return True
        return False

    def refuse(self):
        self.send_response(403)
        self.finish_with(b"This page belongs to one launch of baton. Run `baton app` to open it.\n", "text/plain; charset=utf-8")

    # What it gets
    def json(self, data, status=200):
        self.send_response(status)
        self.finish_with(json.dumps(data).encode(), "application/json")

    def page(self, html, policy):
        self.send_response(200)
        self.send_header("Content-Security-Policy", policy)
        self.finish_with(html.encode(), "text/html; charset=utf-8")

    def finish_with(self, body, kind):
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                            ("Cross-Origin-Resource-Policy", "same-origin"), ("Cross-Origin-Opener-Policy", "same-origin")):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def failed(self, e):
        traceback.print_exc()
        self.json({"error": f"Baton hit a mistake of its own: {type(e).__name__}. The terminal running `baton app` has the details."}, 500)

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, app):
        self.app, self.secret = app, secrets.token_urlsafe(32)
        try:
            super().__init__(("127.0.0.1", PORT), Handler)
        except OSError:
            super().__init__(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server_address[1]}"
        self.cookie = f"baton-{self.server_address[1]}"  # cookies are shared by every port, so the name says which
        self.page = page()

    def is_secret(self, given):
        return hmac.compare_digest(given.encode(), self.secret.encode())

    @property
    def address(self):
        return f"http://{self.host}/?key={self.secret}"

    def handle_error(self, request, client_address):
        pass  # a browser that hung up


def page():
    """app.html, allowed to run its own script and nothing else (by its hash)."""
    html = PAGE.read_text()
    return html.replace("__SCRIPT_HASH__", dashboard.script_hash(re.search(r"<script>(.*?)</script>", html, re.S).group(1)), 1)


def serve(project):
    """Run until Ctrl-C. A second `baton app` only asks the first to open its page again."""
    lock = open(folder() / "lock", "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        try:
            process = json.loads(lock.read())
        except ValueError:
            process = {}
        if not jobs.alive(process):
            print("baton: the app is just starting in another window. Try again in a moment.")
            return 1
        os.kill(process["pid"], signal.SIGUSR1)
        print("baton: the app is already running, so its page was opened again.")
        return 0
    app = App(project)
    server = Server(app)
    told = {"end": False, "open": True}  # set by signals, read below: a handler must not take a lock
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: told.update(end=True))
    signal.signal(signal.SIGUSR1, lambda *_: told.update(open=True))
    lock.seek(0)
    lock.truncate()
    lock.write(json.dumps({"pid": os.getpid(), "started": runs.started_at(os.getpid())}))
    lock.flush()
    for work in (server.serve_forever, app.keep_grok_fresh, app.post_reports):
        threading.Thread(target=work, daemon=True).start()
    print(f"baton app: {server.address}\nPress Ctrl-C to stop the page. Jobs keep running without it.", flush=True)
    while not told["end"]:
        if told["open"]:
            told["open"] = False
            if not webbrowser.open(server.address):
                print("baton: couldn't open a browser. Open the address above yourself.", flush=True)
        time.sleep(0.2)
    server.shutdown()
    app.chats.close()
    print("\nbaton: the page is closed. Jobs keep running; `baton app` shows them again.")
    return 0
