"""`docker compose ... up` in a terminal card, against a pretend docker (fakes/docker). No real Docker is asked anything."""
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app_helpers import wait_for
from helpers import FAKES, ROOT
from terminal_helpers import TerminalTest

sys.path.insert(0, str(ROOT))
from baton import app, compose, jobs, keeper, terminals  # noqa: E402

UP, STARTING, UNCHECKED = "Docker is running", "Starting containers", "Finished. Baton couldn't check the containers."


class Shop:
    """The pretend docker's folder, and what a test does to it from outside."""

    def __init__(self, tmp):
        self.folder, self.bin = tmp / "docker", tmp / "docker-bin"
        self.folder.mkdir()
        self.bin.mkdir()
        (self.bin / "docker").write_text(f"#!/bin/sh\nexec {shlex.join([sys.executable, str(FAKES / 'docker')])} \"$@\"\n")
        (self.bin / "docker").chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", FAKE_DOCKER=str(self.folder))
        self.sells(web={}, db={})

    def sells(self, **services):
        (self.folder / "services.json").write_text(json.dumps(services))

    def docker(self, *args):
        subprocess.run(["docker", *args], env=self.env, check=True, capture_output=True, timeout=30)

    def containers(self):
        path = self.folder / "containers.json"
        return {c["Name"][1:]: c for c in json.loads(path.read_text()).values()} if path.exists() else {}

    def set(self, name, **state):
        """One container changes by itself."""
        self.change(lambda every: every[name]["State"].update(state))

    def lose(self, name):
        self.change(lambda every: every.pop(name))

    def change(self, how):
        with open(self.folder / "lock", "w") as lock:  # the pretend docker's own
            fcntl.flock(lock, fcntl.LOCK_EX)
            every = self.containers()
            how(every)
            fresh = self.folder / "from-test"
            fresh.write_text(json.dumps({c["Id"]: c for c in every.values()}))
            os.replace(fresh, self.folder / "containers.json")

    def status(self):
        return {name: c["State"]["Status"] for name, c in self.containers().items()}

    def calls(self):
        path = self.folder / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def told(self):
        """The calls that change something, in their order."""
        return [c["args"] for c in self.calls() if {"up", "stop", "ctrl-c"} & set(c["args"])]


class Recognizing(unittest.TestCase):
    def test_what_is_recognized(self):
        for command in ("docker compose up", "docker-compose up", "docker compose up -d web db", "docker compose -f a.yml -p shop up --build",
                        "cd ~/shop && docker compose up", "cd $HOME/shop\nexport STAGE=dev\n\nSTAGE=dev docker compose up", "docker compose \\\n  -f a.yml \\\n  up -d\n",
                        "STAGE='my shop' && docker compose --file=a.yml up --scale web=2", 'cd "my shop" && docker compose up'):
            self.assertTrue(compose.recognize(command), command)

    def test_what_is_not(self):
        for command in ("docker compose up | tee log", "docker compose up || true", "docker compose up &", "docker compose up > log", "(docker compose up)",
                        "docker compose up; ls", "docker compose up && ls", "docker compose up\nls", "ls && docker compose up", "cd $SHOP && docker compose up",
                        "docker compose -f $FILE up", "docker compose -f `ls` up", "docker compose -f *.yml up", "docker compose -f - up", "docker compose up --dry-run",
                        "docker compose --dry-run up", "docker compose up --no-start", "docker compose up --surprise", "docker compose --surprise up", "docker compose ps",
                        "docker compose down", "docker compose", "docker ps", "echo docker compose up", "sudo docker compose up", "cd - && docker compose up",
                        "cd a b && docker compose up", "docker compose up # note", "docker compose up 'web", "export A='x\\\ny' && docker compose up", "", "&&"):
            self.assertIsNone(compose.recognize(command), command)

    def test_what_it_starts(self):
        up = compose.recognize("docker compose -fa.yml --profile dev up -d --no-deps --no-build --scale web=3 web")[3]
        self.assertEqual((up.base, up.services, up.scale), (["docker", "compose", "-f", "a.yml", "--profile", "dev"], ["web"], {"web": 3}))
        self.assertEqual((up.detached, up.dependencies, up.build), (True, False, False))
        services = {"web": {"depends_on": {"db": {}}, "deploy": {"replicas": 2}}, "db": {}, "mail": {}, "off": {"scale": 0}}
        found = lambda command: compose.expected(compose.recognize(command)[3], services)  # noqa: E731
        self.assertEqual(found("docker compose up web"), {"web": 2, "db": 1})
        self.assertEqual(found("docker compose up --no-deps web"), {"web": 2})
        self.assertEqual(found("docker compose up"), {"web": 2, "db": 1, "mail": 1})
        self.assertEqual([compose.seconds(x) for x in ("10s", "1m30s", "500ms", "1h0m0s")], [10, 90, 0.5, 3600])


class Watching(unittest.TestCase):
    """compose.Watch by itself."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.shop = Shop(self.tmp)

    def watch(self, command="docker compose up -d"):
        return compose.Watch(compose.recognize(command)[3], str(self.tmp), self.shop.env)

    def up(self, *args):
        self.shop.docker("compose", "up", "-d", *args)

    def test_old_containers_do_not_count(self):
        self.up()
        watch = self.watch("docker compose up")
        self.assertTrue(watch.check())
        self.assertEqual((watch.line, watch.ready), (STARTING, False))
        self.up("--force-recreate", "web")
        watch.check()
        self.assertFalse(watch.ready)  # db is still the old one
        self.up("--force-recreate", "db")
        watch.check()
        self.assertEqual((watch.line, watch.ready), (UP, True))

    def test_kept_ones_count_once_compose_says_so(self):
        self.up()
        watch = self.watch("docker compose up")
        watch.output(b" Container shop-web-1  Running\n Container shop-db-1  Run")
        watch.output(b"ning\n")
        watch.check()
        self.assertFalse(watch.ready)
        watch.output(b"Attaching to db-1, web-1\n")
        watch.check()
        self.assertTrue(watch.ready)
        self.assertFalse(watch.active)  # the ready containers predate this run
        half = self.watch("docker compose up")
        half.output(b" Container shop-web-1  Running\nAttaching to web-1\nshop-db-1 Running\n")  # the last is a service's own words
        half.check()
        self.assertFalse(half.ready)

    def test_detached_is_ready_only_once_up_has_ended(self):
        watch = self.watch()
        self.up()
        self.assertTrue(watch.check())
        self.assertEqual((watch.line, watch.ready), (STARTING, False))
        self.assertTrue(watch.check(True))
        self.assertTrue(watch.ready)

    def test_every_container_of_a_service(self):
        self.shop.sells(web={"scale": 2})
        self.up()
        watch = self.watch("docker compose up --scale web=3")
        self.assertEqual(watch.counts, {"web": 3})
        self.assertTrue(watch.check(True))  # two are up, so there is still something to stop
        self.assertEqual((watch.line, watch.ready), (UNCHECKED, False))

    def test_the_others_can_be_stopped_when_one_is_missing(self):
        watch = self.watch()
        self.up()
        self.shop.lose("shop-db-1")
        self.assertTrue(watch.check(True))
        self.assertEqual(watch.line, UNCHECKED)
        self.assertTrue(watch.stop())
        self.assertEqual(self.shop.status(), {"shop-web-1": "exited"})
        self.assertFalse(watch.check(True))

    def test_a_named_service_whose_profile_is_off(self):
        self.shop.sells(web={"profiles": ["extra"]}, db={})
        watch = self.watch("docker compose up -d web")
        self.up("web")
        watch.check(True)
        self.assertEqual((watch.counts, watch.ready), ({"web": 1}, True))
        self.assertEqual(self.watch().counts, {"db": 1})

    def test_a_service_that_should_go_on_is_not_a_one_time_container(self):
        for sign in ({"ports": [{"target": 80}]}, {"restart": "unless-stopped"}, {"healthcheck": {"test": ["CMD", "true"]}}):
            self.shop.sells(web=dict(sign, **{"x-fake": {"exit": 0}}), db={})
            watch = self.watch()
            self.up("--force-recreate")
            watch.check(True)
            self.assertEqual((watch.line, watch.failed), ("shop-web-1 stopped with exit code 0", True), sign)
        awaited = {"setup": {"healthcheck": {"test": ["CMD", "true"]}}, "web": {"depends_on": {"setup": {"condition": "service_completed_successfully"}}},
                   "db": {"healthcheck": {"disable": True}}}
        self.assertEqual(compose.lasting(awaited), set())

    def test_health_checks(self):
        self.shop.sells(web={"x-fake": {"health": "starting"}})
        watch = self.watch()
        self.up()
        self.assertTrue(watch.check(True))
        self.assertEqual((watch.line, watch.ready), (STARTING, False))
        self.shop.set("shop-web-1", Health={"Status": "healthy"})
        watch.check(True)
        self.assertEqual((watch.line, watch.ready), (UP, True))
        self.shop.set("shop-web-1", Health={"Status": "unhealthy"})
        self.assertTrue(watch.check(True))
        self.assertEqual((watch.line, watch.failed, watch.ready), ("shop-web-1 is unhealthy", True, False))

    def test_one_time_containers(self):
        self.shop.sells(web={}, setup={"x-fake": {"exit": 0}})
        watch = self.watch()
        self.up()
        self.assertTrue(watch.check(True))
        self.assertTrue(watch.ready)
        self.shop.sells(web={}, setup={"x-fake": {"exit": 3}})
        watch = self.watch()
        self.up("--force-recreate")
        self.assertTrue(watch.check(True))
        self.assertEqual((watch.line, watch.failed), ("shop-setup-1 stopped with exit code 3", True))
        self.shop.sells(setup={"x-fake": {"exit": 0}})
        watch = self.watch()
        self.up("--force-recreate")
        self.assertFalse(watch.check(True))
        self.assertEqual((watch.line, watch.failed, watch.ready), ("", False, False))

    def test_building_only_with_something_to_build(self):
        self.shop.sells(web={"build": {"context": "."}}, db={})
        self.assertEqual(self.watch("docker compose up").line, "Building")
        self.assertEqual(self.watch("docker compose up db").line, STARTING)
        self.assertEqual(self.watch("docker compose up --no-build").line, STARTING)

    def test_docker_that_stops_answering(self):
        watch = self.watch()
        self.up()
        watch.check(True)
        (self.shop.folder / "off").touch()
        self.assertTrue(watch.check(True))
        self.assertEqual((watch.line, watch.ready), ("Running", False))
        self.assertFalse(watch.active)
        self.assertFalse(watch.stop())
        (self.shop.folder / "off").unlink()
        watch.check(True)
        self.assertEqual(watch.line, UP)
        self.assertTrue(watch.active)
        attached = self.watch("docker compose up")
        (self.shop.folder / "off").touch()
        self.assertTrue(attached.check())
        self.assertEqual(attached.line, "Running")
        with self.assertRaises(compose.ERRORS):
            self.watch()
        (self.shop.folder / "off").unlink()
        never = self.watch()
        (self.shop.folder / "off").touch()
        self.assertEqual([(never.check(True), never.line) for _ in range(3)], [(True, UNCHECKED), (True, UNCHECKED), (False, UNCHECKED)])

    def test_stop_leaves_the_old_ones(self):
        self.up("db")
        watch = self.watch("docker compose -p shop up -d")
        self.up()
        watch.check(True)
        self.shop.set("shop-web-1", StartedAt="after its restart policy")  # still this run's
        self.assertTrue(watch.stop())
        self.assertEqual(self.shop.status(), {"shop-db-1": "running", "shop-web-1": "exited"})
        self.assertEqual((self.shop.told()[-1], watch.kept), (["compose", "-p", "shop", "stop", "web"], ["shop-db-1"]))
        self.assertTrue(watch.check(True))  # still watching db, but nothing left that belongs to us
        self.assertFalse(watch.active)

    def test_stop_leaves_an_old_container_of_the_same_service(self):
        self.up("web")
        self.shop.sells(web={"scale": 2})
        watch = self.watch()
        self.up()
        watch.check(True)
        self.assertTrue(watch.stop())
        self.assertEqual(self.shop.status(), {"shop-web-1": "running", "shop-web-2": "exited"})

    def test_how_long_stop_waits(self):
        for grace, wait in (({}, 70), ({"stop_grace_period": "1m30s"}, 150), ({"stop_grace_period": "1h0m0s"}, 600)):
            self.shop.sells(web=grace, db={})
            watch = self.watch()
            self.up()
            given, run = [], watch.run
            with mock.patch.object(watch, "run", lambda args, timeout=10: (given.append(timeout) if "stop" in args else None, run(args, timeout))[1]):
                self.assertTrue(watch.stop())
            self.assertEqual(given, [wait])


class Reminder(unittest.TestCase):
    """Exercise the card routes with a real helper and fake Docker, without an app server."""

    def test_attached_then_detached_on_run_again(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tmp = Path(temp.name)
        shop = Shop(tmp)
        shop.docker("compose", "up", "-d", "db")
        env = mock.patch.dict(os.environ, BATON_HOME=str(tmp / "home"), HOME=str(tmp))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BATON_WORKER", None)
        server = app.App.__new__(app.App)
        prefix = f"export PATH={shlex.quote(str(shop.bin))}\nexport FAKE_DOCKER={shlex.quote(str(shop.folder))}\n"
        name = "Open the shop"

        def finish():
            for t in terminals._all():
                if t.going:
                    terminals.stop(t.id)
                    wait_for(lambda: not terminals._one(t.id).going)
        self.addCleanup(finish)

        def card(after):
            t = terminals._one(terminal)
            with mock.patch.object(terminals, "time") as clock:
                clock.time.return_value = t.began + after
                return t.card()

        server.act("api/commands/save", dict(name=name, command=prefix + "docker compose up web", folder=str(tmp)))
        terminal = server.act("api/terminals/start", dict(name=name))["started"]
        wait_for(lambda: card(0)["line"] == UP, what="attached Compose")
        self.assertFalse(card(3599.99)["ask_docker"])
        self.assertEqual((card(3600)["ask_docker"], card(3600)["dot"]), (True, "asks"))
        server.act("api/terminals/keep", dict(id=terminal))
        for seconds in (3601, 7200):
            self.assertFalse(card(seconds)["ask_docker"])
            self.assertEqual(card(seconds)["can"], ["stop"])
        server.act("api/terminals/stop", dict(id=terminal))
        wait_for(lambda: card(7201)["line"] == "Stopped")
        self.assertFalse(card(7201)["ask_docker"])

        server.act("api/commands/save", dict(was=name, name=name, command=prefix + "docker compose up -d", folder=str(tmp)))
        first = terminal
        terminal = server.act("api/terminals/again", dict(id=first))["started"]
        self.assertNotEqual(first, terminal)
        wait_for(lambda: card(0)["line"] == UP, what="detached Compose")
        self.assertTrue(terminals._one(terminal).state["ended"])
        self.assertFalse(card(1)["ask_docker"])
        self.assertTrue(card(3601)["ask_docker"])
        self.assertIsNone(card(3601)["ended"])
        server.act("api/terminals/stop", dict(id=terminal))
        wait_for(lambda: card(3602)["line"] == "Stopped")
        self.assertEqual(shop.status(), {"shop-db-1": "running", "shop-web-1": "exited"})
        self.assertEqual(shop.told().count(["compose", "stop", "web"]), 2)


class Cards(TerminalTest):
    """The whole way: the page's requests, the helper and a login shell that finds the pretend docker first."""

    def setUp(self):
        super().setUp()
        self.shop = Shop(self.tmp)
        (self.user / ".zprofile").write_text(f"export PATH={shlex.quote(str(self.shop.bin))}:$PATH FAKE_DOCKER={shlex.quote(str(self.shop.folder))}\n")
        if not keeper.shell("")[0].endswith("zsh"):
            self.skipTest("this account's shell isn't zsh, which is the one that reads .zprofile")

    def tearDown(self):
        for c in self.shop.containers():
            self.shop.set(c, Status="exited")
        super().tearDown()

    def test_attached_from_start_to_stop(self):
        self.shop.sells(web={"build": {}}, db={})
        (self.shop.folder / "hold").touch()
        self.save("Shop", "cd shop && STAGE='made up' docker compose -p shop up")
        (self.project / "shop").mkdir()
        shop = self.start("Shop")
        card = self.until(shop, "Building")
        self.assertEqual((card["dot"], card["can"]), ("live", ["stop"]))
        (self.shop.folder / "hold").unlink()
        card = self.until(shop, UP)
        self.assertEqual((card["dot"], card["can"], card["ended"], card["tail"]), ("live", ["stop"], None, ""))
        self.assertEqual({(c["cwd"], c["stage"]) for c in self.shop.calls()}, {(str((self.project / "shop").resolve()), "made up")})
        for file in (self.home / "terminals" / shop).iterdir():
            self.assertNotIn("FAKE_DOCKER", file.read_text(), file.name)  # its environment isn't saved
        self.shop.set("shop-db-1", Status="exited", ExitCode=9)
        card = self.until(shop, "shop-db-1 stopped with exit code 9", 20)
        self.assertEqual((card["dot"], card["can"]), ("asks", ["stop"]))
        self.assertIn("Attaching to", card["tail"])
        self.post("terminals/stop", id=shop)
        card = self.until(shop, "Stopped", 30)
        self.assertEqual((card["dot"], card["can"], card["note"]), ("off", ["again", "close"], ""))
        self.assertEqual(self.shop.told()[:2], [["compose", "-p", "shop", "up"], ["compose", "-p", "shop", "stop", "web"]])
        self.assertLessEqual(self.shop.told().count(["ctrl-c"]), 1)  # none, when `up` had ended by then
        self.assertEqual(set(self.shop.status().values()), {"exited"})

    def test_stopped_before_there_is_a_container(self):
        (self.shop.folder / "hold").touch()
        shop = self.start("Shop", "docker compose up")
        wait_for(lambda: ["compose", "up"] in self.shop.told(), what="up to start")
        self.until(shop, STARTING)
        self.post("terminals/stop", id=shop)
        self.assertEqual(self.until(shop, "Stopped", 30)["note"], "")
        self.assertEqual(self.shop.told(), [["compose", "up"], ["ctrl-c"]])

    def test_ctrl_c_still_follows_when_docker_refuses_to_stop(self):
        (self.shop.folder / "stubborn").touch()
        shop = self.start("Shop", "docker compose up")
        self.until(shop, UP)
        self.post("terminals/stop", id=shop)
        self.assertIn("may still be running", self.until(shop, "Stopped", 30)["note"])
        stop = ["compose", "stop", "db", "web"]
        self.assertEqual(self.shop.told(), [["compose", "up"], stop, ["ctrl-c"], stop])

    def test_detached_goes_on_after_up_ends(self):
        self.shop.docker("compose", "up", "-d", "db")
        shop = self.start("Shop", "docker compose up -d", ready="The shop is open")
        card = self.until(shop, "The shop is open")
        wait_for(lambda: self.state_of(shop)["ended"], what="up to end")
        self.assertEqual((card["dot"], card["can"], card["ended"]), ("live", ["stop"], None))
        self.assertEqual(self.post("terminals/start", name="Shop"), {"running": shop})
        self.close_app()
        self.open_app()
        card = self.card(shop)
        self.assertEqual(card["line"], "The shop is open")
        self.assertEqual(card["project"], {"name": self.project.name, "path": str(self.project.resolve())})
        self.post("terminals/stop", id=shop)
        card = self.until(shop, "Stopped", 30)
        self.assertEqual((card["can"], card["note"]), (["again", "close"], "Still running, because this command didn't start them: shop-db-1."))
        self.assertEqual(self.shop.status(), {"shop-db-1": "running", "shop-web-1": "exited"})
        self.assertNotIn(["ctrl-c"], self.shop.told())

    def test_detached_whose_containers_all_go_down(self):
        self.shop.sells(web={})
        shop = self.start("Shop", "docker compose up -d")
        self.until(shop, UP)
        self.shop.set("shop-web-1", Status="exited", ExitCode=2)
        self.until(shop, "shop-web-1 stopped with exit code 2", 20)
        card = wait_for(lambda: self.card(shop)["can"] == ["again", "close"] and self.card(shop), what="the card to let go")
        self.assertEqual((card["line"], card["dot"]), ("shop-web-1 stopped with exit code 2", "asks"))

    def test_docker_that_is_off(self):
        (self.shop.folder / "off").touch()
        off = self.start("Shop", "docker compose up")
        self.assertIn("Cannot connect", self.until(off, "Failed with exit code 1")["tail"])
        (self.shop.folder / "off").unlink()
        shop = self.start("Stand", "docker compose up -d")
        self.until(shop, UP)
        (self.shop.folder / "off").touch()
        self.post("terminals/stop", id=shop)
        card = self.until(shop, UNCHECKED, 30)  # and it doesn't stay in the way
        self.assertEqual(card["can"], ["again", "close"])
        self.assertIn("may still be running", card["note"])

    def test_without_a_first_look_it_only_says_running(self):
        (self.shop.folder / "services.json").rename(self.shop.folder / "away")
        go = self.shop.folder / "hold"
        go.touch()
        (self.shop.bin / "docker").write_text(f"#!/bin/sh\n[ \"$2\" = up ] || exit 1\nwhile [ -e '{go}' ]; do sleep 0.1; done\n")
        plain = self.start("Shop", "docker compose up")
        self.until(plain, "Running")
        behind = self.start("Stand", "docker compose up -d", ready="The stand is open")
        go.unlink()
        self.until(plain, "Finished")
        self.until(behind, UNCHECKED)

    def test_a_folder_that_is_not_there(self):
        shop = self.start("Shop", "cd nowhere && docker compose up")
        self.until(shop, "Failed with exit code 1")
        self.assertEqual(self.shop.calls(), [])

    def test_a_command_that_is_not_recognized_runs_as_it_is(self):
        shop = self.start("Shop", "docker compose up -d; echo done")
        self.until(shop, "Finished")
        self.assertEqual([c["args"] for c in self.shop.calls()], [["compose", "up", "-d"]])

    def test_an_alias_or_function_named_docker_is_used_and_not_checked(self):
        for n, own in enumerate(("alias docker='docker --context pantry'", 'docker() { command docker --context pantry "$@" }')):
            (self.user / ".zshrc").write_text(own + "\n")
            before = len(self.shop.calls())
            shop = self.start(f"Shop {n}", "docker compose up -d")
            self.until(shop, UNCHECKED)
            self.assertEqual([c["args"] for c in self.shop.calls()[before:]], [["--context", "pantry", "compose", "up", "-d"]])

    def test_a_container_that_went_down_is_still_named_once_up_has_ended(self):
        shop = self.start("Shop", "docker compose up")
        self.until(shop, UP)
        self.shop.set("shop-web-1", Status="exited", ExitCode=9)
        self.until(shop, "shop-web-1 stopped with exit code 9", 20)
        self.shop.set("shop-db-1", Status="exited", ExitCode=0)
        self.assertEqual(self.until(shop, "Finished")["note"], "shop-web-1 stopped with exit code 9.")

    def test_a_quick_ending_is_not_missed(self):
        """The command may end right when it's let go, so by then its containers have to be watched."""
        folder = self.tmp / "keeper"
        folder.mkdir()
        (folder / "about.json").write_text(json.dumps({"name": "Shop", "command": "docker compose up -d"}))
        k = keeper.Keeper(folder)
        k.state["docker"] = {"line": "Running", "note": "", "failed": False, "ready": False, "detached": True, "on": False}
        k.proc, k.family = mock.Mock(returncode=0), keeper.Family(None)
        watch = mock.Mock(line=STARTING, failed=False, ready=False, active=False, confirmed=None, check=mock.Mock(return_value=False))
        k.follow(mock.Mock(before=lambda: watch, go=lambda: k.note_ending(1.0)))
        watch.check.assert_called_once_with(True)

    def test_when_the_helper_was_ended(self):
        shop = self.start("Shop", "docker compose up -d")
        self.until(shop, UP)
        helper = self.state_of(shop)["helper"]
        os.kill(helper["pid"], signal.SIGKILL)
        wait_for(lambda: not jobs.alive(helper), what="the helper to go")
        card = self.card(shop)
        self.assertEqual((card["line"], card["can"]), (UNCHECKED, ["again", "close"]))


if __name__ == "__main__":
    unittest.main()
