"""`baton app`: who may ask, which project is shown, live jobs, and starting and closing it."""
import json
import os
import re
import signal
import socket
import stat
import struct
import sys
import unittest

from app_helpers import AppTest, wait_for
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import app  # noqa: E402


class WhoMayAsk(AppTest):
    def setUp(self):
        super().setUp()
        self.open_app()

    def test_only_a_signed_in_browser_gets_anything(self):
        value = self.cookie.split("=")[1]
        for path in ("/", "/dashboard", "/api/state", "/api/job?id=x", "/?code=wrong", "/?key=" + value, "/api/state?code=" + self.sign_in_code()):
            status, headers, text = self.ask("GET", path, secret=False)
            self.assertEqual(status, 403, path)
            self.assertNotIn("Set-Cookie", headers)
            self.assertNotIn(str(self.project), text)
        for cookie in ("baton-1=" + value, self.cookie + "x", self.cookie.split("=")[0] + "="):
            self.assertEqual(self.ask("GET", "/api/state", headers={"Cookie": cookie})[0], 403, cookie)
        self.assertEqual(self.ask("POST", "/api/project", {"path": "x"}, secret=False)[0], 403)
        self.assertEqual(self.ask("GET", "/")[0], 200)

    def test_another_name_for_this_computer_is_refused(self):
        for host in (f"localhost:{self.port}", f"evil.test:{self.port}", "127.0.0.1", "127.0.0.1:1", None):
            self.assertEqual(self.ask("GET", "/api/state", headers={"Host": host})[0], 403, host)

    def test_other_websites_can_neither_read_nor_send(self):
        for origin in ("http://evil.test", "null", f"http://localhost:{self.port}", f"https://{self.host}"):
            self.assertEqual(self.ask("GET", "/api/state", headers={"Origin": origin})[0], 403, origin)
            self.assertEqual(self.ask("POST", "/api/project/add", {"path": str(self.project)}, headers={"Origin": origin})[0], 403, origin)
        self.assertEqual(self.ask("POST", "/api/project/add", {"path": str(self.project)}, headers={"Origin": None})[0], 403)
        for site in ("cross-site", "same-site"):
            self.assertEqual(self.ask("GET", "/api/state", headers={"Sec-Fetch-Site": site})[0], 403, site)

    def test_a_form_or_a_huge_or_broken_body_is_refused(self):
        self.assertEqual(self.ask("POST", "/api/project", {"path": "x"}, headers={"Content-Type": "text/plain"})[0], 400)
        self.assertEqual(self.ask("POST", "/api/project", ["x"])[0], 400)
        self.assertEqual(self.ask("POST", "/api/project", {}, headers={"Content-Length": "1100000"})[0], 400)
        self.assertEqual(self.ask("POST", "/api/nothing", {})[0], 404)
        self.assertEqual(self.ask("GET", "/../../etc/hosts")[0], 404)

    def test_it_listens_on_this_computer_only(self):
        for family, _, _, _, address in socket.getaddrinfo(socket.gethostname(), self.port, socket.AF_INET, socket.SOCK_STREAM):
            if address[0].startswith("127."):
                continue
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(2)
                self.assertNotEqual(s.connect_ex(address), 0, address)

    def test_the_manifest_and_icons_need_no_sign_in_and_nothing_else_comes_with_them(self):
        self.assertEqual(sorted(app.OPEN), ["/logo/baton-icon-192.png", "/logo/baton-icon-512.png", "/logo/baton-icon.png",
                                            "/logo/baton-logo-dark-slate.svg", "/logo/baton-logo-light-slate.svg", "/manifest.webmanifest"])
        for path, kind in app.OPEN.items():
            status, headers, _ = self.ask("GET", path, secret=False)
            self.assertEqual((status, headers["Content-Type"], headers["Cache-Control"]), (200, kind, "no-store"), path)
            self.assertEqual(self.ask("GET", path, secret=False, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
            self.assertEqual(self.ask("GET", path, secret=False, headers={"Host": "evil.test"})[0], 403)
        for path in ("", "../dashboard.png", "%2e%2e/dashboard.png", "/etc/hosts", "nope.svg", "baton-logo-dark-plum.svg"):
            self.assertEqual(self.ask("GET", "/logo/" + path, secret=False)[0], 403, path)
            self.assertEqual(self.ask("GET", "/logo/" + path)[0], 404, path)

    def test_the_manifests_icons_are_the_sizes_it_says(self):
        manifest = json.loads(self.ask("GET", "/manifest.webmanifest", secret=False)[2])
        self.assertEqual((manifest["name"], manifest["display"], manifest["display_override"], manifest["start_url"]), ("Baton", "standalone", ["window-controls-overlay"], "/"))
        self.assertEqual([i["sizes"] for i in manifest["icons"]], ["192x192", "512x512", "1024x1024"])
        for icon in manifest["icons"]:
            data = (app.LOGO / icon["src"].rpartition("/")[2]).read_bytes()
            self.assertEqual("{}x{}".format(*struct.unpack(">II", data[16:24])), icon["sizes"])

    def test_the_page_runs_only_its_own_script_and_loads_only_its_logo(self):
        _, headers, html = self.ask("GET", "/")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
        self.assertRegex(policy, r"default-src 'none'.*script-src 'sha256-[^']+';.*connect-src 'self'")
        self.assertEqual(html.count("<script"), 1)
        self.assertIn("img-src 'self'", policy)
        logo = r'(?:href|src|srcset)="/logo/([^"]+)"'
        self.assertEqual(set(re.findall(logo, html)), set(app.LOGO_FILES) - {"baton-icon-192.png", "baton-icon-512.png"})
        html = html.replace('<link rel="manifest" href="/manifest.webmanifest">', "", 1)
        html = re.sub(r'<link rel="[a-z-]+"(?: type="image/svg\+xml")? LOGO(?: media="[^"]+")?>', "", re.sub(logo, "LOGO", html))
        for loads in ("http://", "https://", "src=", "<link", "@import", "url(", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function("):
            self.assertNotIn(loads, html)


class Projects(AppTest):
    def test_one_project_at_a_time_and_it_is_remembered(self):
        planner = self.other_project()
        self.scenario(claude=["error"])
        self.baton("run", "feature: add a timer to each step")
        mine, theirs = self.state()["id"], None
        self.baton("run", "feature: copy last week's plan", cwd=planner)
        theirs = self.state()["id"]
        self.open_app()
        here = str(self.project.resolve())
        self.assertEqual(self.post("project", path=here), {})
        s = self.get("state")
        self.assertEqual((s["project"], s["other"], s["done"]["count"], s["done"]["failed"], s["done"]["dot"]["kind"]), (here, [], 1, 1, "asks"))
        self.assertEqual([j["id"] for j in self.get("done?n=40")["jobs"]], [mine])
        self.assertEqual({p["name"]: p["needs"] for p in s["projects"]}, {"project": 1, "planner": 1})  # the count for the other one
        self.assertEqual({p["name"]: p["running"] for p in s["projects"]}, {"project": 0, "planner": 0})
        self.assertNotIn("last week", json.dumps(s))
        self.assertIn("isn't in this project", self.get(f"job?id={theirs}", 400)["error"])
        self.post("project", path=str(planner.resolve()))
        self.assertEqual([j["id"] for j in self.get("done?n=40")["jobs"]], [theirs])
        self.get(f"job?id={mine}", 400)
        self.close_app()
        self.open_app()
        self.assertEqual(self.get("state")["project"], str(planner.resolve()))

    def test_up_to_three_are_picked_and_that_is_remembered(self):
        self.open_app()
        here = str(self.project.resolve())
        self.post("project/add", path=here)
        self.post("project", path=here)
        a, b, c = (self.post("project/add", path=str(self.other_project(n)))["path"] for n in ("a", "b", "c"))
        self.assertEqual((self.get("state")["picked"], self.get("state")["picks"]), ([here], 3))  # adding a folder only lists it
        self.assertIn("At least one", self.post("project/pick", 400, path=here, on=False)["error"])
        self.post("project/pick", path=b, on=True)
        self.post("project", path=a)  # opening one picks it too
        self.assertEqual((self.get("state")["picked"], self.get("state")["project"]), ([here, b, a], a))
        for what, more in (("project/pick", {"on": True}), ("project", {})):
            self.assertIn("Untick one", self.post(what, 400, path=c, **more)["error"])
        for wrong in ({"path": c}, {"path": c, "on": "yes"}, {"path": str(self.tmp / "nowhere"), "on": True}, {"on": True}):
            self.post("project/pick", 400, **wrong)
        self.post("project/pick", path=a, on=False)  # the open one: the one before it opens
        self.post("project/pick", path=c, on=True)
        self.assertEqual((self.get("state")["picked"], self.get("state")["project"]), ([here, b, c], b))
        self.close_app()
        self.open_app()
        self.assertEqual((self.get("state")["picked"], self.get("state")["project"]), ([here, b, c], b))
        self.close_app()
        settings = self.home / "app" / "settings.json"
        old = {k: v for k, v in json.loads(settings.read_text()).items() if k != "picked"}
        settings.write_text(json.dumps(dict(old, project=c)))  # as baton left it before there were tabs
        self.open_app()
        self.assertEqual((self.get("state")["picked"], self.get("state")["project"]), ([c], c))

    def test_add_folder_takes_only_a_folder_with_working_baton_settings(self):
        self.open_app()
        bare = self.tmp / "bare"
        bare.mkdir()
        for path, says in ((str(bare), "no .baton.json"), ("planner", "full path"), (str(self.tmp / "nowhere"), "no folder"), ("  ", "empty")):
            self.assertIn(says, self.post("project/add", 400, path=path)["error"])
        (bare / ".baton.json").write_text("{nope")
        self.assertIn("mistake", self.post("project/add", 400, path=str(bare))["error"])
        self.post("project", 400, path=str(bare))  # and one that isn't listed can't be chosen
        added = self.post("project/add", path=str(self.other_project()))["path"]
        self.post("project", path=added)
        self.assertEqual(self.get("state")["project"], added)

    def test_a_mistake_in_the_settings_is_said_and_the_page_still_works(self):
        self.open_app()
        self.set_config(default_route="nope")
        self.assertIn("default_route 'nope' is not a route", self.get("state")["problem"])


class LiveJobs(AppTest):
    def test_a_job_started_outside_is_shown_live_and_then_with_its_report(self):
        self.scenario(claude=["hangs"])
        run_id = self.start_outside()
        wait_for(lambda: (self.fake / "hanging").exists(), what="the worker")
        self.open_app()
        [job] = self.get("state")["other"]
        self.assertEqual((job["id"], job["status"], job["model"], job["route"]), (run_id, "running", "sonnet medium", "feature"))
        d = self.get(f"job?id={run_id}")
        self.assertEqual((d["can"], d["report"], len(d["files"]), d["model_id"]), (["stop", "handover"], "", 1, "claude-sonnet-5-6"))
        self.assertLess(d["last"] - d["since"], 30)
        self.baton("stop", run_id)
        d = self.get(f"job?id={run_id}")
        self.assertEqual((d["status"], d["can"], d["next"]), ("stopped", ["retry", "stronger", "handover"], "gpt-6.2-sol medium"))
        self.assertIn("You stopped it", d["report"])

    def test_everything_that_happened_is_there_in_order(self):
        self.scenario(claude=["limit_midway"], codex=["ok"])
        self.baton("run", "feature: add a timer to each step")
        self.open_app()
        d = self.get(f"job?id={self.state()['id']}")
        kinds = [e["kind"] for e in d["events"]]
        self.assertEqual(kinds, ["edit", "handoff", "edit", "test", "said"])
        self.assertIn("usage limit ran out", d["events"][1]["text"])
        self.assertEqual(d["switched"], "took over from sonnet medium (claude) when its usage limit ran out")
        self.assertEqual([e["t"] for e in d["events"]], sorted(e["t"] for e in d["events"]))
        self.assertEqual((d["handoffs"], d["tests"], d["can"], d["events"][3]["ok"]), (1, "passed", [], True))
        self.assertIn("mismatches: none", d["proof"])

    def test_it_says_why_this_route_and_this_model(self):
        cfg = json.loads((self.project / ".baton.json").read_text())
        cfg["routes"]["feature"]["balance"] = "yes"
        self.set_config(routes=cfg["routes"], balance={"claude_check_after_minutes": 60})
        # A first run leaves Claude's and Codex's numbers, and the next one starts on the backup because of them.
        self.scenario(claude=[{"do": "ok", "usage": {"five_hour": [90, 9000], "seven_day": [5, 600000]}}],
                      codex=["sort:feature", {"do": "ok", "usage": {"five_hour": [10, 9000], "seven_day": [5, 600000]}}])
        self.baton("run", "add a timer")
        self.baton("run", "small: fix a typo")
        self.baton("run", "feature: add a sound")
        self.open_app()
        first, _, last = [self.get(f"job?id={r.name}") for r in self.runs()]
        self.assertEqual((first["why"], first["switched"]), ("the fake sorter said so", ""))
        self.assertIn("gpt-6-luna: ", first["reason"])
        self.assertEqual((last["model"], last["why"]), ("gpt-6.2-sol medium", "named at the start of the task"))
        self.assertIn("Claude is 90% used and Codex is 10% used, more than 20 points apart, so starting on gpt-6.2-sol medium", last["switched"])
        self.assertEqual((last["plans"], last["events"][0]["text"]), (last["switched"], last["switched"]))

    def test_a_job_whose_baton_died_says_so_and_can_be_retried(self):
        self.scenario(claude=["hangs"])
        run_id = self.start_outside()
        os.kill(self.saved(run_id)["pid"], signal.SIGKILL)
        self.open_app()
        d = wait_for(lambda: self.get(f"job?id={run_id}"), what="the job")
        self.assertEqual((d["status"], d["can"]), ("interrupted", ["retry", "stronger", "handover", "dismiss"]))
        self.assertIn("Baton ended before the job did", d["report"])


class StartingAndClosing(AppTest):
    def test_it_opens_the_browser_and_keeps_its_files_private(self):
        self.open_app()
        address = wait_for(lambda: self.opened.exists() and self.opened.read_text().strip(), what="the browser")
        self.assertRegex(address, rf"^http://{self.host}/\?code=[\w-]{{32}}$")
        for f in (self.home / "app").rglob("*"):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o700 if f.is_dir() else 0o600, f)
        self.assertEqual(stat.S_IMODE((self.home / "app").stat().st_mode), 0o700)

    def test_a_second_one_only_opens_the_first_ones_page_again(self):
        self.open_app()
        wait_for(lambda: self.opened.exists(), what="the browser")
        code, out = self.baton("app", env=self.app_env())
        self.assertEqual(code, 0, out)
        self.assertIn("already running", out)
        first, second = self.opened.read_text().split()
        self.assertEqual(first.split("?")[0], second.split("?")[0])
        self.assertNotEqual(first, second)  # each with a code of its own
        self.assertEqual(self.ask("GET", second.partition(self.host)[2], secret=False)[0], 303)

    def test_closing_it_leaves_jobs_running_and_reopening_shows_them(self):
        self.scenario(claude=["hangs"])
        run_id = self.start_outside()
        for how in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.open_app()
            self.close_app(how)
            self.assertEqual(self.saved(run_id)["status"], "running")
        self.open_app()
        self.assertEqual(self.get("state")["other"][0]["status"], "running")

    def test_a_worker_cannot_open_it(self):
        self.assertEqual(self.baton("app", env=dict(self.app_env(), BATON_WORKER="1"))[0], 2)


if __name__ == "__main__":
    unittest.main()
