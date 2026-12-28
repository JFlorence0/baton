"""`baton app`: who may ask, which project is shown, live jobs, and starting and closing it."""
import json
import os
import re
import signal
import socket
import stat
import unittest

from app_helpers import AppTest, wait_for


class WhoMayAsk(AppTest):
    def setUp(self):
        super().setUp()
        self.open_app()

    def test_only_this_launchs_secret_opens_anything(self):
        for path in ("/", "/dashboard", "/api/state", "/api/job?id=x", "/?key=wrong", "/api/state?key=" + self.key):
            status, headers, text = self.ask("GET", path, secret=False)
            self.assertEqual(status, 403, path)
            self.assertNotIn("Set-Cookie", headers)
            self.assertNotIn(str(self.project), text)
        for cookie in ("baton-1=" + self.key, self.cookie + "x", self.cookie.split("=")[0] + "="):
            self.assertEqual(self.ask("GET", "/api/state", headers={"Cookie": cookie})[0], 403, cookie)
        self.assertEqual(self.ask("POST", "/api/project", {"path": "x"}, secret=False)[0], 403)
        self.assertEqual(self.ask("GET", "/")[0], 200)

    def test_a_new_launch_has_a_new_secret(self):
        old, key = self.cookie, self.key
        self.close_app()
        self.open_app()
        self.assertNotEqual(self.key, key)
        self.assertEqual(self.ask("GET", "/api/state", headers={"Cookie": f"baton-{self.port}={old.split('=')[1]}"})[0], 403)

    def test_the_secret_moves_to_a_cookie_no_script_or_other_site_gets(self):
        status, headers, _ = self.ask("GET", f"/?key={self.key}", secret=False)
        self.assertEqual((status, headers["Location"]), (303, "/"))
        for flag in ("HttpOnly", "SameSite=Strict"):
            self.assertIn(flag, headers["Set-Cookie"])
        for f in self.home.rglob("*"):  # and it's never written down
            if f.is_file():
                self.assertNotIn(self.key.encode(), f.read_bytes(), f)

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

    def test_the_page_runs_only_its_own_script_and_loads_nothing(self):
        _, headers, html = self.ask("GET", "/")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
        self.assertRegex(policy, r"default-src 'none'.*script-src 'sha256-[^']+';.*connect-src 'self'")
        self.assertEqual(html.count("<script"), 1)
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
        self.assertEqual((s["project"], [j["id"] for j in s["other"]]), (here, [mine]))
        self.assertEqual({p["name"]: p["needs"] for p in s["projects"]}, {"project": 1, "planner": 1})  # the count for the other one
        self.assertNotIn("last week", json.dumps(s))
        self.assertIn("isn't in this project", self.get(f"job?id={theirs}", 400)["error"])
        self.post("project", path=str(planner.resolve()))
        self.assertEqual([j["id"] for j in self.get("state")["other"]], [theirs])
        self.get(f"job?id={mine}", 400)
        self.close_app()
        self.open_app()
        self.assertEqual(self.get("state")["project"], str(planner.resolve()))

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
        self.assertEqual((d["status"], d["can"], d["next"]), ("stopped", ["retry", "handover"], "gpt-6.2-sol medium"))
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
        self.assertIn("Claude 5-hour is 90% used, Codex 10%, so starting on gpt-6.2-sol medium", last["switched"])
        self.assertEqual((last["plans"], last["events"][0]["text"]), (last["switched"], last["switched"]))

    def test_a_job_whose_baton_died_says_so_and_can_be_retried(self):
        self.scenario(claude=["hangs"])
        run_id = self.start_outside()
        os.kill(self.saved(run_id)["pid"], signal.SIGKILL)
        self.open_app()
        d = wait_for(lambda: self.get(f"job?id={run_id}"), what="the job")
        self.assertEqual((d["status"], d["can"]), ("interrupted", ["retry", "handover", "dismiss"]))
        self.assertIn("Baton ended before the job did", d["report"])


class StartingAndClosing(AppTest):
    def test_it_opens_the_browser_and_keeps_its_files_private(self):
        self.open_app()
        address = wait_for(lambda: self.opened.exists() and self.opened.read_text().strip(), what="the browser")
        self.assertEqual(address, f"http://{self.host}/?key={self.key}")
        for f in (self.home / "app").iterdir():
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f)
        self.assertEqual(stat.S_IMODE((self.home / "app").stat().st_mode), 0o700)

    def test_a_second_one_only_opens_the_first_ones_page_again(self):
        self.open_app()
        wait_for(lambda: self.opened.exists(), what="the browser")
        code, out = self.baton("app", env=self.app_env())
        self.assertEqual(code, 0, out)
        self.assertIn("already running", out)
        wait_for(lambda: len(set(self.opened.read_text().split())) == 1 and len(self.opened.read_text().split()) == 2, what="the page to open again")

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
