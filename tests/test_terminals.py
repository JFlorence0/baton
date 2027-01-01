"""Commands started from a terminal card: by name only, watched by a helper of their own, stopped with all they started. Every command is made up."""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app_helpers import wait_for
from helpers import ROOT
from terminal_helpers import TerminalTest

sys.path.insert(0, str(ROOT))
from baton import app, commands, jobs, keeper, terminals  # noqa: E402

# Ignores being asked nicely, and says so once it does.
STUBBORN = "import signal, time\nfor s in (signal.SIGINT, signal.SIGTERM): signal.signal(s, signal.SIG_IGN)\nprint('ready', flush=True)\ntime.sleep(300)"


def gone(process):
    return not jobs.alive(process)


class Terminals(TerminalTest):
    # Starting
    def test_only_a_saved_name_starts_anything(self):
        mark = self.tmp / "ran.txt"
        raw = f"touch '{mark}'"
        self.assertEqual(self.post("terminals/start", name=raw), {"undefined": raw})
        self.save("Bake", raw)
        for more in ({"command": raw}, {"folder": "/"}, {"id": "x"}):
            self.assertIn("by its name", self.post("terminals/start", 400, name="Bake", **more)["error"])
        for name in (None, 3, ["Bake"]):
            self.post("terminals/start", 400, name=name)
        self.assertIn("Give the name", self.post("terminals/start", 400, name=" . ")["error"])
        self.assertEqual((self.get("terminals"), self.folders()), ({"terminals": []}, []))
        for path in ("start", "stop", "keep", "again", "close"):
            body = {"name": "Bake"} if path == "start" else {"id": "x"}
            self.assertEqual(self.ask("POST", f"/api/terminals/{path}", body, secret=False)[0], 403)
            self.assertEqual(self.ask("POST", f"/api/terminals/{path}", body, headers={"Origin": "http://evil.test"})[0], 403)
        for path in ("terminals", "terminals/output?id=x"):
            self.assertEqual(self.ask("GET", f"/api/{path}", secret=False)[0], 403)
        for wrong in ("../runs", "x", ""):
            self.assertIn("closed", self.get(f"terminals/output?id={wrong}", 400)["error"])
            self.assertIn("closed", self.post("terminals/close", 400, id=wrong)["error"])
        self.assertFalse(mark.exists())

    def test_it_ends_well_with_finished_or_your_own_words(self):
        plain = self.start("Bake", 'echo "bread in $PWD"')
        card = self.until(plain, "Finished")
        self.assertEqual((card["name"], card["dot"], card["can"], card["tail"], card["note"]), ("Bake", "seen", ["again", "close"], "", ""))
        self.assertGreaterEqual(card["ended"] + 1, card["began"])
        self.assertEqual(self.get(f"terminals/output?id={plain}")["output"], f"bread in {self.project.resolve()}\n")
        own = self.start("Stir", "true", ready="All stirred")
        self.until(own, "All stirred")
        self.assertEqual([t["name"] for t in self.get("terminals")["terminals"]], ["Stir", "Bake"])
        self.assertNotIn("Stir", self.ask("GET", "/api/state")[2])

    def test_a_failure_shows_its_code_and_last_lines(self):
        failed = self.start("Bake", "for n in 1 2 3 4 5 6 7 8 9 10; do echo line $n; done; echo burnt >&2; exit 7")
        card = self.until(failed, "Failed with exit code 7")
        self.assertEqual(card["tail"].split("\n"), [f"line {n}" for n in range(4, 11)] + ["burnt"])
        self.assertEqual((card["dot"], card["can"]), ("asks", ["again", "close"]))
        killed = self.start("Whisk", "kill -KILL $$")
        self.until(killed, "Ended from outside (SIGKILL)")

    def test_a_prompt_fails_and_does_not_wait(self):
        asks = self.start("Bake", "read answer || exit 3")
        self.until(asks, "Failed with exit code 3")
        terminal = self.start("Taste", "( : < /dev/tty ) 2>/dev/null || exit 4")
        self.until(terminal, "Failed with exit code 4")

    def test_a_folder_that_went_away(self):
        folder = self.tmp / "pantry"
        folder.mkdir()
        self.save("Bake", "true", folder=str(folder))
        folder.rmdir()
        self.assertIn("no folder", self.post("terminals/start", 400, name="Bake")["error"])
        self.assertEqual(self.folders(), [])

    def test_a_clean_environment_and_private_files(self):
        self.close_app()
        self.app = self.baton("app", wait=False, env=dict(self.app_env(), BATON_USER_UMASK="0o27", PANTRY_KEY="secret"))
        self.signed_in(self.app.stdout.readline())
        made = self.project / "made.txt"
        done = self.start("Bake", f"env; touch '{made}'; echo $(umask)")
        self.until(done, "Finished")
        text = self.get(f"terminals/output?id={done}")["output"]
        self.assertIn("FROM_ZSHRC=yes" if keeper.shell("")[0].endswith("zsh") else "HOME=", text)
        self.assertIn(f"HOME={self.user}\n", text)
        for unwanted in ("BATON_", "PANTRY_KEY", "ANTHROPIC_API_KEY"):
            self.assertNotIn(unwanted, text)
        self.assertEqual(stat.S_IMODE(made.stat().st_mode), 0o640)
        folder = self.home / "terminals" / done
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in (folder, folder.parent)}, {0o700})
        self.assertEqual({p.name: stat.S_IMODE(p.stat().st_mode) for p in folder.iterdir()},
                         {"about.json": 0o600, "state.json": 0o600, "output.log": 0o600})

    # One card for each name
    def test_one_card_for_each_name(self):
        first = self.start("Bake", "echo first; sleep 300")
        self.printed(first, "first")
        self.assertEqual(self.post("terminals/start", name="  BAKE. "), {"running": first})
        self.assertEqual(self.post("terminals/again", id=first), {"running": first})
        self.assertIn("Stop it first", self.post("terminals/close", 400, id=first)["error"])
        self.save("Bake", "echo second", was="Bake")
        self.assertEqual(self.get(f"terminals/output?id={first}")["command"], "echo first; sleep 300")  # what it started with
        self.post("terminals/stop", id=first)
        self.until(first, "Stopped")
        self.assertIn("isn't running", self.post("terminals/stop", 400, id=first)["error"])
        second = self.post("terminals/again", id=first)["started"]  # what the dictionary says now
        self.until(second, "Finished")
        self.assertEqual(self.get(f"terminals/output?id={second}")["output"], "second\n")
        self.assertEqual([f.name for f in self.folders()], [second])
        self.post("commands/delete", name="Bake")
        self.assertEqual(self.post("terminals/again", id=second), {"undefined": "Bake"})
        self.post("terminals/close", id=second, project="/another/tab")
        self.assertEqual((self.get("terminals")["terminals"], self.folders()), ([], []))

    # Stopping
    def test_stop_reaches_what_it_started_even_outside_its_group(self):
        away = f"'{sys.executable}' -c 'import os, time; os.setsid(); print(\"away\", os.getpid(), flush=True); time.sleep(300)'"
        busy = self.start("Bake", f"{away} & sh -c 'sleep 300 & echo oven $!; wait'")
        self.printed(busy, "oven")
        text = self.printed(busy, "away")["output"].split()
        pids = [int(text[text.index(word) + 1]) for word in ("oven", "away")]
        processes = [{"pid": pid, "started": jobs.terminal_start(pid)} for pid in pids]
        self.assertTrue(all(p["started"] for p in processes))
        wait_for(lambda: set(pids) <= {p["pid"] for p in self.state_of(busy)["processes"]}, what="the helper to have seen both")
        self.post("terminals/stop", id=busy)
        card = self.card(busy)
        self.assertIn(card["line"], ("Stopping", "Stopped"))
        self.assertEqual(card["can"], [] if card["line"] == "Stopping" else ["again", "close"])
        card = self.until(busy, "Stopped", 40)
        self.assertEqual((card["dot"], card["tail"]), ("off", ""))
        self.assertTrue(all(map(gone, processes)))

    def test_what_a_failed_command_left_running_can_be_stopped(self):
        left = self.start("Bake", "sleep 300 & exit 5")
        card = self.until(left, "Failed with exit code 5")
        self.assertEqual((card["can"], card["note"]), (["stop"], "Something it started is still running."))
        self.assertEqual(self.post("terminals/start", name="bake"), {"running": left})
        self.post("terminals/stop", id=left)
        card = wait_for(lambda: self.card(left)["can"] == ["again", "close"] and self.card(left), 40, "the rest to be stopped")
        self.assertEqual((card["line"], card["note"]), ("Failed with exit code 5", ""))

    def test_what_left_the_group_can_still_be_stopped_once_the_command_has_ended(self):
        left, process = self.left_behind()
        self.assertEqual(self.post("terminals/start", name="Bake"), {"running": left})
        self.assertIn("Stop it first", self.post("terminals/close", 400, id=left)["error"])
        self.stops(left, process)

    def test_what_left_the_group_can_be_stopped_without_the_helper(self):
        left, process = self.left_behind()
        helper = self.state_of(left)["helper"]
        os.kill(helper["pid"], signal.SIGKILL)
        wait_for(lambda: gone(helper), what="the helper to go")
        self.assertEqual(self.card(left)["can"], ["stop"])
        self.stops(left, process)

    def left_behind(self):
        """A command that has ended, and a process of its that had left its group."""
        go = self.tmp / "go"
        away = f"'{sys.executable}' -c 'import os, time; os.setsid(); print(\"away\", os.getpid(), flush=True); time.sleep(300)'"
        left = self.start("Bake", f"{away} & while [ ! -e '{go}' ]; do sleep 0.1; done")
        pid = int(self.printed(left, "away")["output"].split()[1])
        process = {"pid": pid, "started": jobs.terminal_start(pid)}
        wait_for(lambda: process in self.state_of(left)["processes"], what="the helper to have seen it")
        go.write_text("")
        card = self.until(left, "Finished")
        self.assertEqual((card["can"], card["note"]), (["stop"], "Something it started is still running."))
        time.sleep(keeper.LOOK + 0.5)  # the helper looks again, and keeps it
        state = self.state_of(left)
        self.assertEqual((state["processes"], gone(state["helper"])), ([process], False))
        return left, process

    def stops(self, left, process):
        self.post("terminals/stop", id=left)
        card = wait_for(lambda: self.card(left)["can"] == ["again", "close"] and self.card(left), 40, "the rest to be stopped")
        self.assertEqual((card["line"], card["note"], gone(process)), ("Finished", "", True))

    def test_one_that_lost_its_parent_before_any_look_is_found_by_the_output_it_holds(self):
        lost = (f"'{sys.executable}' -c 'import os, time; os.fork() and os._exit(0); os.setsid(); print(\"away\", os.getpid(), flush=True); "
                "time.sleep(300)'")
        def process(terminal):
            pid = int(self.printed(terminal, "away")["output"].split()[1])
            self.noted[pid] = jobs.terminal_start(pid)  # so that it ends with the test, also when baton doesn't find it
            return {"pid": pid, "started": self.noted[pid]}
        left = self.start("Bake", lost)
        away = process(left)
        card = self.until(left, "Finished")
        self.assertEqual((card["can"], card["note"]), (["stop"], "Something it started is still running."))
        self.post("terminals/stop", id=left)
        wait_for(lambda: self.card(left)["can"] == ["again", "close"], 40, "the rest to be stopped")
        self.assertTrue(gone(away))
        busy = self.start("Stir", f"{lost}; sleep 300")
        away = process(busy)
        self.post("terminals/stop", id=busy)  # once is enough
        wait_for(lambda: self.card(busy)["line"] == "Stopped" and self.card(busy)["can"] == ["again", "close"], 40, "all of it to be stopped")
        self.assertTrue(gone(away))

    def test_the_commands_text_is_not_in_the_process_list(self):
        words = "a whispered recipe"
        busy = self.start("Bake", f"SAID='{words}'\n# \"a note\" with $odd `signs`\necho \"it's ${{#SAID}} long\"; sleep 300; : {words}")
        self.assertEqual(self.printed(busy, "long")["output"], f"it's {len(words)} long\n")
        shells = {str(p["pid"]) for p in wait_for(lambda: self.state_of(busy)["processes"], what="its processes")}
        listed = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, errors="replace").stdout
        self.assertTrue(shells & {row.split()[0] for row in listed.splitlines() if row.strip()})
        self.assertNotIn(words, listed)
        self.post("terminals/stop", id=busy)
        self.until(busy, "Stopped", 40)

    @unittest.skipUnless(sys.platform == "darwin", "Mac original parent IDs")
    def test_orphan_with_closed_output_saves_its_work_on_ctrl_c(self):
        away = self.start("Bake", f"""exec '{sys.executable}' -c '
import os, signal, time
from pathlib import Path
while not Path("go").exists(): time.sleep(.02)
if os.fork(): os._exit(0)
os.setsid()
os.close(1)
os.close(2)
def save(*_):
    Path("saved").write_text("recipe")
    os._exit(0)
signal.signal(signal.SIGINT, save)
Path("child").write_text(str(os.getpid()))
time.sleep(30)'""")
        wait_for(lambda: self.state_of(away)["processes"], what="the shell's identity")
        (self.project / "go").touch()
        child = self.project / "child"
        pid = int(wait_for(lambda: child.exists() and child.read_text(), what="the orphan"))
        self.noted[pid] = jobs.terminal_start(pid)
        self.assertEqual(self.until(away, "Finished")["can"], ["stop"])
        self.post("terminals/stop", id=away)
        wait_for(lambda: self.card(away)["can"] == ["again", "close"], what="the orphan to finish")
        self.assertEqual((self.project / "saved").read_text(), "recipe")
        self.assertFalse(jobs.terminal_start(pid))

    # Without the app, and without the helper
    def test_it_goes_on_and_its_ending_is_noted_while_baton_is_closed(self):
        go = self.tmp / "go"
        long = self.start("Bake", "echo kneading; sleep 300")
        short = self.start("Stir", f"echo stirring; while [ ! -e '{go}' ]; do sleep 0.1; done; echo stirred; exit 6")
        self.printed(long, "kneading")
        self.printed(short, "stirring")
        self.close_app()
        go.write_text("")
        wait_for(lambda: self.state_of(short)["ended"], what="the ending")
        self.open_app()
        self.assertEqual(self.card(short)["line"], "Failed with exit code 6")
        self.assertIn("stirred", self.card(short)["tail"])
        self.assertEqual(self.card(long)["line"], "Running")
        self.post("terminals/stop", id=long)
        self.until(long, "Stopped")

    def test_when_the_helper_was_ended(self):
        busy = self.start("Bake", "sleep 300")
        wait_for(lambda: self.state_of(busy)["processes"], what="its processes")
        state = self.state_of(busy)
        os.kill(state["helper"]["pid"], signal.SIGKILL)
        wait_for(lambda: gone(state["helper"]), what="the helper to go")
        card = self.card(busy)
        self.assertEqual((card["line"], card["can"]), ("Running", ["stop"]))
        self.assertIn("helper is gone", card["note"])
        self.post("terminals/stop", id=busy)
        self.until(busy, "Stopped", 40)
        self.assertTrue(all(map(gone, state["processes"])))
        lost = self.start("Bake")
        wait_for(lambda: self.state_of(lost)["processes"], what="its processes")
        state = self.state_of(lost)
        for p in [state["helper"], *state["processes"]]:
            if not gone(p):
                os.kill(p["pid"], signal.SIGKILL)
        card = self.until(lost, "Ended, but it isn't known how")
        self.assertEqual((card["ended"], card["can"]), (None, ["again", "close"]))

    # Output
    def test_output_as_plain_text_and_only_when_there_is_more(self):
        go = self.tmp / "go"
        busy = self.start("Bake", f"printf '\\033[31mred\\033[0m\\r\\n10%%\\r20%%\\n<b>\\a'; while [ ! -e '{go}' ]; do sleep 0.1; done; echo more")
        seen = self.printed(busy, "<b>")
        self.assertEqual((seen["output"], seen["cut"]), ("red\n20%\n<b>", False))
        self.assertEqual(self.get(f"terminals/output?id={busy}&since={seen['mark']}"), {"same": True})
        go.write_text("")
        self.until(busy, "Finished")
        self.assertEqual(self.get(f"terminals/output?id={busy}&since={seen['mark']}")["output"], "red\n20%\n<b>more\n")


class Alone(unittest.TestCase):
    """The parts by themselves, without an app server."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_only_clear_foreground_docker_runs(self):
        for command in ("docker run redis", "docker container run --rm -it alpine sh",
                        "docker run --name=shop -p 8000:80 -e 'LABEL=two words' localhost:5000/web:latest",
                        "docker run --rm alpine echo -d"):
            self.assertTrue(terminals.foreground_docker(command), command)
        for command in ("docker run", "docker run --rm", "docker run --name redis", "docker run -d redis",
                        "docker run -itd redis", "docker container run --detach redis", "docker run --detach=true redis",
                        "docker run --sig-proxy=false redis", "docker run --unknown redis", "docker run $FLAGS redis",
                        "docker run 'bad", "docker build .", "docker ps", "docker compose run web", "docker logs -f web",
                        "echo docker run alpine", "sudo docker run alpine", "sh -c 'docker run redis'", "docker run redis &",
                        "docker run redis | cat", "docker run redis && sleep 1", "docker run redis\nsleep 1", "docker run $(echo redis)"):
            self.assertFalse(terminals.foreground_docker(command), command)

    def test_reminder_needs_the_actual_workload_and_stop(self):
        helper = {"pid": 40, "started": "mac:helper"}
        leader = {"pid": 42, "started": "mac:leader"}
        table = {40: dict(helper, parent=1, group=40), 42: dict(leader, parent=40, group=42)}
        state = keeper.beginning(helper=helper, group=42, processes=[leader])
        docker = dict(on=True, ready=True, active=True, detached=True, failed=False, line="Ready")

        def asks(command="docker run redis", running=table, **changes):
            (self.tmp / "about.json").write_text(json.dumps(dict(name="Docker" if command.startswith("sleep") else "Cache", command=command, began=1)))
            (self.tmp / "state.json").write_text(json.dumps(dict(state, **changes)))
            t = terminals.Terminal(self.tmp)
            with mock.patch.object(jobs, "terminal_start", return_value=leader["started"]):
                t.look(running)
            return t.card()["ask_docker"]

        self.assertTrue(asks())
        self.assertFalse(asks("sleep 10000"))
        self.assertFalse(asks("docker compose up"))
        self.assertFalse(asks("docker run -d redis"))
        self.assertFalse(asks(stopping=True))
        self.assertFalse(asks(ended=2, code=0))  # a leftover process still allows Stop
        self.assertFalse(asks(running={40: table[40]}))  # only the helper
        self.assertFalse(asks(running={40: table[40], 42: dict(table[42], started="mac:reused")}))
        detached = dict(ended=2, code=0, processes=[])
        self.assertTrue(asks("docker-compose up -d", docker=docker, **detached))
        self.assertFalse(asks("echo docker compose up", docker=docker, **detached))
        self.assertFalse(asks("docker compose up -d", docker=docker, running={}, **detached))
        self.assertFalse(asks("docker compose up -d", docker=dict(docker, on=False), **detached))
        self.assertFalse(asks("docker compose up -d", docker=dict(docker, active=False), **detached))
        self.assertFalse(asks("docker compose up -d", docker=docker, stopping=True, **detached))
        del docker["active"]  # a helper from before the update
        self.assertTrue(asks("docker compose up -d", docker=docker, **detached))
        self.assertFalse(asks("docker compose up -d", docker=dict(docker, ready=False), **detached))

    def test_cards_use_the_saved_folder_and_the_most_specific_known_project(self):
        parent = self.tmp / "bakery"
        nested = parent / "recipes"
        (nested / "dough").mkdir(parents=True)
        other = self.tmp / "bakery-extra"
        other.mkdir()
        alias = self.tmp / "current"
        alias.symlink_to(nested)
        server = app.App.__new__(app.App)
        server.settings = {"added": [str(parent)], "project": str(parent)}
        server.watch = mock.Mock()
        server.watch.runs.return_value = [mock.Mock(state={"project": str(nested)})]
        state = keeper.beginning(ended=2, code=0)
        with mock.patch.dict(os.environ, BATON_HOME=str(self.tmp), HOME=str(self.tmp)):
            for i, (name, metadata) in enumerate((
                ("Docker", {"folder": "~/current/dough/"}),
                ("Fallback", {"folder": str(other)}),
                ("Legacy", {}),
            )):
                session = self.tmp / "terminals" / f"20261230-133252-{i:04x}"
                session.mkdir(parents=True)
                (session / "about.json").write_text(json.dumps(dict(metadata, name=name, command="true", began=1)))
                status = dict(state, helper={"pid": 42, "started": "helper"},
                              docker={"on": True, "ready": True, "line": "Containers running", "failed": False, "detached": True}) if name == "Docker" else state
                (session / "state.json").write_text(json.dumps(status))
            with mock.patch.object(jobs, "processes", return_value={42: {"started": "helper", "parent": 1}}):
                cards = {c["name"]: c for c in server.terminals({})["terminals"]}
        self.assertEqual(cards["Docker"]["project"], {"name": nested.name, "path": str(nested)})
        self.assertEqual((cards["Docker"]["line"], cards["Docker"]["can"]), ("Containers running", ["stop"]))
        self.assertEqual(cards["Fallback"]["project"], {"name": other.name, "path": str(other)})
        self.assertNotIn("project", cards["Legacy"])
        self.assertEqual(cards["Legacy"]["can"], ["again", "close"])

    def program(self, code):
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, start_new_session=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        p.stdout.readline()
        return p

    def test_the_process_table_agrees_with_the_single_look(self):
        me = jobs.processes()[os.getpid()]
        self.assertEqual((me["parent"], me["group"], me["started"]), (os.getppid(), os.getpgrp(), jobs.terminal_start(os.getpid())))

    def test_only_the_child_holding_this_pipe_is_found(self):
        first, second = [self.program("import time; print('up', flush=True); time.sleep(30)") for _ in range(2)]
        self.assertEqual(keeper.holders(first.stdout.fileno()), {first.pid})
        self.assertIsNone(second.poll())

    def test_an_older_helper_needs_its_own_card_and_a_precise_identity(self):
        name = "20260101-000000-abcd"
        helper = {"pid": 50, "started": "Thu Jan  1 00:00:00 1970"}
        table = {50: {"started": "mac:0.000001:101"}}
        args = mock.Mock(returncode=0, stdout=f"{sys.executable} -m baton.keeper {name}")
        with mock.patch.object(jobs, "alive", return_value=True), mock.patch.object(subprocess, "run", return_value=args):
            self.assertIsNone(terminals._helper_start(helper, table, "another"))
            self.assertEqual(terminals._helper_start(helper, table, name), table[50]["started"])

    @unittest.skipUnless(sys.platform == "darwin", "Mac process identities")
    def test_reuse_within_one_second_and_between_lookup_and_delivery(self):
        child = self.program("import time; print('up', flush=True); time.sleep(30)")
        row = jobs.processes()[child.pid]
        started = row["started"]
        seconds, micros = started.split(":")[1].split(".")
        old = f"mac:{seconds}.{int(micros) ^ 1:06d}:{row['unique'] - 1}"
        family = keeper.Family(child.pid, [{"pid": child.pid, "started": old}])
        self.assertFalse(family.look(table={child.pid: row}))
        self.assertFalse(jobs.signal_process(child.pid, old, signal.SIGTERM))
        # Give the last check a stale version. Only the kernel can catch a change after this point.
        with mock.patch.object(jobs, "_mac_process", return_value=dict(row, version=row["version"] + 1)):
            self.assertFalse(jobs.signal_process(child.pid, started, signal.SIGTERM))
        self.assertIsNone(child.poll())
        self.assertTrue(jobs.signal_process(child.pid, started, signal.SIGTERM))
        self.assertEqual(child.wait(5), -signal.SIGTERM)

    def test_reparented_child_is_found_even_after_it_closed_output(self):
        parent = {"started": "then", "unique": 810, "original_parent": 500, "group": 50, "parent": 10}
        away = {"started": "later", "unique": 811, "original_parent": 810, "group": 51, "parent": 1}
        other = dict(away, unique=812, original_parent=809, parent=50)
        family = keeper.Family(50)
        family.look(sure=True, table={50: parent})
        self.assertEqual(family.look(table={51: away, 52: other}), {51: "later"})

    def test_a_reused_number_is_left_alone(self):
        other = self.program("import time; print('up', flush=True); time.sleep(300)")
        family = keeper.Family(other.pid, [{"pid": other.pid, "started": "Thu Jan  1 00:00:00 1970"}])
        with mock.patch.object(jobs, "signal_process", return_value=True) as kill, mock.patch("os.killpg") as killpg:
            self.assertTrue(family.stop(1))
        self.assertEqual((kill.called, killpg.called), (False, False))
        self.assertIsNone(other.poll())

    def test_the_groups_number_is_kept_until_what_is_in_it_was_noted(self):
        (self.tmp / "about.json").write_text(json.dumps({"name": "Bake", "command": "true", "folder": str(self.tmp)}))
        for ended_before in (False, True):
            k = keeper.Keeper(self.tmp)
            k.proc = subprocess.Popen(["/bin/sleep", "0" if ended_before else "0.5"], start_new_session=True)
            self.addCleanup(k.proc.wait)
            group = k.proc.pid
            if ended_before:
                time.sleep(0.5)
            k.ending, k.family = keeper.Ending(group), keeper.Family(group)
            if not ended_before:
                self.assertFalse(k.has_ended())
            looks = []  # whether its ending was taken by then, which lets go of the number
            left = {group + 1: {"parent": 1, "group": group, "started": "then"}}
            with mock.patch.object(jobs, "processes", lambda: looks.append(k.proc.returncode) or left):
                wait_for(k.has_ended, what="the ending")
            self.assertEqual((looks, k.proc.returncode, k.family.known), ([None], 0, {group + 1: "then"}))
            # Now that one ends too, and another program is given the number of the group
            other = {group: {"parent": 1, "group": group, "started": "later"}, group + 2: {"parent": group, "group": group, "started": "later"}}
            with mock.patch.object(jobs, "processes", lambda: other), mock.patch.object(jobs, "signal_process", return_value=True) as kill, mock.patch("os.killpg") as killpg:
                self.assertTrue(k.family.stop(0, k.has_ended))
            self.assertEqual((k.family.known, kill.called, killpg.called), ({}, False, False))

    def test_nothing_is_sent_after_a_look_that_was_too_long_ago(self):
        """As when the helper is held up between a look and the signal, and the numbers are given to other programs."""
        table, clock = {50: {"parent": 1, "group": 50, "started": "then"}, 60: {"parent": 50, "group": 60, "started": "then"}}, [1000.0]
        def slow():
            clock[0] += keeper.STALE + 1
            return table
        def quick():
            clock[0] += 0.1
            return table
        family = keeper.Family(50, [{"pid": 50, "started": "then"}])
        with mock.patch.object(jobs, "processes", slow), mock.patch.object(jobs, "signal_process", return_value=True) as kill, mock.patch("os.killpg") as killpg, \
                mock.patch.object(keeper, "time", mock.Mock(monotonic=lambda: clock[0])):
            self.assertFalse(family.stop(1))
            self.assertEqual((kill.called, killpg.called), (False, False))
            with mock.patch.object(jobs, "processes", quick):
                self.assertFalse(family.stop(1))
        killpg.assert_not_called()  # no unreaped leader in the app
        self.assertEqual(kill.call_args_list, [mock.call(pid, "then", how) for how in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL) for pid in (50, 60)])

    def test_one_that_shows_up_late_gets_its_own_time(self):
        first, late = {"parent": 1, "group": 50, "started": "then"}, {"parent": 50, "group": 50, "started": "later"}
        clock, sent = [1000.0], []
        def table():  # the late one cleans up after the first one was asked to end, and shows just before that one is forced
            clock[0] += 0.2
            asked = [when for pid, how, when in sent if (pid, how) == (50, signal.SIGTERM)]
            return {50: first, **({51: late} if asked and clock[0] > asked[0] + keeper.POLITE - 0.3 else {})}
        family = keeper.Family(50, [{"pid": 50, "started": "then"}])
        with mock.patch.object(jobs, "processes", table), mock.patch("os.killpg"), mock.patch.object(jobs, "signal_process", lambda pid, started, how: sent.append((pid, how, clock[0])) or True), \
                mock.patch.object(keeper, "time", mock.Mock(monotonic=lambda: clock[0])):
            self.assertFalse(family.stop(90))
        asked, forced = [(how, when) for pid, how, when in sent if pid == 51]
        self.assertEqual((asked[0], forced[0]), (signal.SIGTERM, signal.SIGKILL))
        self.assertGreaterEqual(asked[1], 1000 + 90 + keeper.POLITE - 0.3 + 90)
        self.assertGreaterEqual(forced[1] - asked[1], keeper.POLITE - 0.01)

    def test_every_shell_of_a_mac_runs_it_without_showing_it(self):
        words = "a whispered recipe"
        found = [s for s in ("/bin/zsh", "/bin/bash", "/bin/sh", "/bin/dash", "/bin/ksh", "/bin/tcsh", "/bin/csh", "/opt/homebrew/bin/fish", "/usr/local/bin/fish")
                 if os.access(s, os.X_OK)]
        self.assertTrue(found)
        for own in found:
            with self.subTest(own), tempfile.TemporaryFile() as file, mock.patch.object(keeper.pwd, "getpwuid", return_value=mock.Mock(pw_shell=own)):
                folder = self.tmp / "a cook's folder"
                folder.mkdir(exist_ok=True)
                run = keeper.quietly(f"echo '{words}'\necho two\nexit 3", file, folder)
                self.assertEqual([stat.S_IMODE(f.stat().st_mode) for f in folder.iterdir()], [0o600] if own.endswith("csh") else [])
                self.assertNotIn(words, " ".join(run))
                p = subprocess.run(run, env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   timeout=30, pass_fds=(file.fileno(),), start_new_session=True)
                self.assertEqual((p.returncode, p.stdout), (3, f"{words}\ntwo\n"), p.stderr)

    def test_an_unlisted_shell_gets_only_a_private_script_path(self):
        own = self.tmp / "recipe-shell"
        own.symlink_to("/bin/sh")
        with tempfile.TemporaryFile() as file, mock.patch.object(keeper.pwd, "getpwuid", return_value=mock.Mock(pw_shell=str(own))):
            run = keeper.quietly("echo secret-ingredients", file, self.tmp)
            self.assertNotIn("secret-ingredients", " ".join(run))
            self.assertEqual(stat.S_IMODE((self.tmp / "command").stat().st_mode), 0o600)
            p = subprocess.run(run, env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=10)
            self.assertEqual((p.returncode, p.stdout), (0, "secret-ingredients\n"), p.stderr)

    def test_one_that_left_the_group_hears_ctrl_c_and_gets_the_whole_wait(self):
        for with_others in (False, True):
            stubborn = self.program(STUBBORN)
            group, known = None, [stubborn]
            if with_others:  # that are still in the group, and end at the Ctrl+C
                known.append(self.program("import signal, time; signal.signal(signal.SIGINT, signal.SIG_DFL); print('up', flush=True); time.sleep(300)"))
                group = known[1].pid
            family = keeper.Family(group, [{"pid": p.pid, "started": jobs.terminal_start(p.pid)} for p in known], child=known[1] if with_others else None)
            sent, kill = [], jobs.signal_process
            with mock.patch.object(jobs, "signal_process", lambda pid, started, how: (sent.append((pid, how, time.monotonic())), kill(pid, started, how))[1]), \
                    mock.patch.object(keeper, "POLITE", 0.1):
                self.assertTrue(family.stop(1.5, stubborn.poll))
            self.assertEqual([one[:2] for one in sent], [(stubborn.pid, how) for how in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL)])
            self.assertGreaterEqual(sent[1][2] - sent[0][2], 1.4)

    def test_one_ctrl_c_then_asked_then_forced(self):
        stubborn = self.program(STUBBORN)
        family = keeper.Family(stubborn.pid, [{"pid": stubborn.pid, "started": jobs.terminal_start(stubborn.pid)}], child=stubborn)
        sent, kill, killpg = [], jobs.signal_process, os.killpg
        with mock.patch.object(jobs, "signal_process", lambda pid, started, how: (sent.append((pid, how)), kill(pid, started, how))[1]), \
                mock.patch("os.killpg", lambda pid, how: (sent.append(("group", pid, how)), killpg(pid, how))), \
                mock.patch.object(keeper, "POLITE", 0.5):
            self.assertTrue(family.stop(0.5, stubborn.poll))
        self.assertEqual(sent, [("group", stubborn.pid, signal.SIGINT), (stubborn.pid, signal.SIGTERM), (stubborn.pid, signal.SIGKILL)])
        self.assertEqual((keeper.wait_for("echo soup"), keeper.wait_for("Docker ps")), (15, 90))

    def test_nothing_is_sent_when_the_programs_cannot_be_seen(self):
        family = keeper.Family(1, [{"pid": 1, "started": "x"}])
        with mock.patch.object(jobs, "processes", side_effect=OSError), mock.patch.object(jobs, "signal_process", return_value=True) as kill, mock.patch("os.killpg") as killpg, \
                mock.patch.object(keeper, "POLITE", 0), mock.patch.object(keeper, "FORCE", 0):
            self.assertFalse(family.stop(0))
        self.assertEqual((kill.called, killpg.called), (False, False))

    def test_the_log_never_grows_past_two_files(self):
        now, old = self.tmp / "output.log", self.tmp / "output.old.log"
        with mock.patch.object(keeper, "LOG_MAX", 1000):
            log = keeper.Log(self.tmp)
            for n in range(700):
                log.write(b"%04d\n" % n)
                self.assertLessEqual(max(p.stat().st_size for p in (now, old) if p.exists()), 1000)
            log.write(b"x" * 2500 + b"\n")  # more than a whole file at once
            os.close(log.file)
        self.assertEqual((old.stat().st_size, now.stat().st_size), (1000, 1))
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in (now, old)}, {0o600})
        self.assertEqual(keeper.LOG_MAX, 1_000_000)

    def test_the_last_64_kb_are_shown_across_both_files(self):
        (self.tmp / "about.json").write_text(json.dumps({"name": "Bake", "command": "x", "began": time.time()}))
        (self.tmp / "output.old.log").write_text("".join(f"old {n}\n" for n in range(20000)))
        (self.tmp / "output.log").write_text("new\n")
        text, _, cut = terminals.Terminal(self.tmp).output()
        self.assertTrue(cut)
        self.assertTrue(text.startswith("old ") and text.endswith("old 19999\nnew\n"), text[:20])
        self.assertTrue(terminals.SHOWN - 20 < len(text) <= terminals.SHOWN)

    def test_one_line_that_is_longer_than_what_is_shown(self):
        (self.tmp / "about.json").write_text(json.dumps({"name": "Bake", "command": "x", "began": time.time()}))
        for end in ("", "\n", "\n\n"):
            (self.tmp / "output.log").write_text("first\n" + "x" * 70_000 + end)
            t = terminals.Terminal(self.tmp)
            text, _, cut = t.output()
            self.assertEqual((text, cut), ("x" * (terminals.SHOWN - len(end)) + end, True))
            self.assertEqual(t.tail(), "x" * terminals.TAIL_WIDTH + "…")
        (self.tmp / "output.log").write_text("\x1b[31m" + "x" * 70_000 + "\n\x1b[0m")  # what's after it can't be seen
        t = terminals.Terminal(self.tmp)
        self.assertEqual((t.output()[0], t.tail()), ("x" * (terminals.SHOWN - 5) + "\n", "x" * terminals.TAIL_WIDTH + "…"))
        (self.tmp / "output.log").write_text("x" * 70_000 + "\nburnt\n")
        self.assertEqual(terminals.Terminal(self.tmp).output()[0], "burnt\n")

    # Starting, with a helper but no app
    def kitchen(self, home):
        """A dictionary with one command in this home of baton's. Returns the file that shows it ran."""
        (self.tmp / "user").mkdir()
        patch = mock.patch.dict(os.environ, BATON_HOME=home, HOME=str(self.tmp / "user"))
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("BATON_WORKER", None)  # these tests may be run by one
        mark = self.tmp / "ran.txt"
        commands.save({"name": "Bake", "command": f"echo ran >> '{mark}'", "folder": str(self.tmp)})
        return mark

    def finished(self):
        """The one card there is, once nothing of it runs."""
        def look():
            card, = terminals.listed()["terminals"]
            return card["can"] == ["again", "close"] and card
        card = wait_for(look, what="the card to finish")
        helper = terminals._one(card["id"]).state["helper"]
        wait_for(lambda: gone(helper), what="the helper to go")
        return card

    def test_a_home_of_batons_given_from_the_folder_it_was_started_in(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        mark = self.kitchen("home")
        self.assertIn("started", terminals.start("Bake"))
        self.assertEqual((self.finished()["line"], mark.read_text()), ("Finished", "ran\n"))
        self.assertTrue((self.tmp / "home" / "terminals").is_dir())

    def test_a_helper_that_is_too_slow_never_starts_its_command(self):
        mark = self.kitchen(str(self.tmp / "home"))
        slow, noted = self.tmp / "slow", self.tmp / "slow.pid"
        slow.write_text(f"#!{sys.executable}\nimport os, sys, time\nopen({str(noted)!r}, 'w').write(str(os.getpid()))\ntime.sleep(3)\n"
                        f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n")
        slow.chmod(0o700)
        with mock.patch.object(terminals.sys, "executable", str(slow)), mock.patch.object(terminals, "STARTING", 1.5), \
                self.assertRaisesRegex(terminals.No, "too long to start"):
            terminals.start("Bake")
        self.assertEqual(jobs.terminal_start(int(noted.read_text())), "")
        self.assertEqual((terminals.listed(), list((self.tmp / "home" / "terminals").iterdir())), ({"terminals": []}, []))
        terminals.start("Bake")
        self.assertEqual((self.finished()["line"], mark.read_text()), ("Finished", "ran\n"))

    def test_a_slow_helper_is_left_alone_when_the_app_cannot_write(self):
        mark = self.kitchen(str(self.tmp / "home"))
        slow = self.tmp / "slow"
        slow.write_text(f"#!{sys.executable}\nimport os, sys, time\ntime.sleep(2)\nos.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n")
        slow.chmod(0o700)
        full = mock.patch.object(keeper, "claim", side_effect=OSError(24, "Too many open files"))
        with mock.patch.object(terminals.sys, "executable", str(slow)), mock.patch.object(terminals, "STARTING", 0.3), full:
            started = terminals.start("Bake")["started"]
            self.assertEqual(self.finished_line(), "Couldn't start")
            for change in (lambda: terminals.start("Bake"), lambda: terminals.close(started)):
                self.assertRaisesRegex(terminals.No, "Too many open files", change)
        wait_for(lambda: self.finished_line() == "Finished", what="the command to end after all")
        self.assertEqual((self.finished()["id"], mark.read_text()), (started, "ran\n"))

    def test_a_failed_folder_lookup_cannot_allow_a_second_start(self):
        self.kitchen(str(self.tmp / "home"))
        with mock.patch.object(Path, "iterdir", side_effect=OSError(24, "Too many open files")), mock.patch.object(terminals, "_start") as start:
            self.assertRaisesRegex(terminals.No, "can't check", terminals.start, "Bake")
        start.assert_not_called()

    def test_either_the_helper_starts_the_command_or_the_app_gives_up_on_it(self):
        mark = self.kitchen(str(self.tmp / "home"))
        folder = self.tmp / "home" / "terminals" / "20260101-000000-abcd"  # baton was closed while this one's helper was starting
        folder.mkdir(parents=True)
        (folder / "about.json").write_text(json.dumps(dict(commands.find("Bake"), began=time.time() - 60)))
        self.assertEqual(self.finished_line(), "Couldn't start")
        helper = keeper.Keeper(folder)  # it has read what to run by now
        claim = keeper.claim
        with mock.patch.object(keeper, "claim", lambda *given: claim(folder, helper.state) and claim(*given)):  # and is just ahead of the app
            self.assertEqual(terminals.start("Bake"), {"running": folder.name})
        self.assertEqual(self.finished_line(), "Running")
        (folder / "state.json").unlink()
        self.assertTrue(terminals._give_up(folder))  # the app is first
        with mock.patch("signal.signal"), mock.patch("sys.stderr"), mock.patch.object(keeper.subprocess, "Popen") as run:
            self.assertEqual(helper.run(), 2)
        self.assertEqual((run.called, mark.exists(), self.finished_line()), (False, False, "Couldn't start"))
        self.assertEqual({f.name for f in folder.iterdir()}, {"about.json", "state.json"})
        (folder / "state.json").write_text("damaged")
        terminals.close(folder.name)
        self.assertFalse(folder.exists())

    def finished_line(self):
        return terminals.listed()["terminals"][0]["line"]

    def test_control_characters_are_removed(self):
        for raw, plain in (("\x1b[1;32mok\x1b[0m", "ok"), ("\x1b]0;title\x07soup", "soup"), ("\x1b]8;;http://x.test\x1b\\link\x1b]8;;\x1b\\", "link"),
                           ("a\r\nb\r\n", "a\nb\n"), ("1%\r2%\r", "2%"), ("tab\there\x00\x08\x9b", "tab\there"), ("half \x1b[3", "half "), ("\x1b(Bé", "é")):
            self.assertEqual(terminals.clean(raw), plain, repr(raw))

    def test_a_worker_is_refused(self):
        mark = self.tmp / "ran.txt"
        folder = self.tmp / "terminals" / "20260101-000000-abcd"
        folder.mkdir(parents=True)
        (folder / "about.json").write_text(json.dumps({"name": "Bake", "command": f"touch '{mark}'", "folder": str(self.tmp), "ready": "", "began": 0}))
        env = dict(os.environ, BATON_HOME=str(self.tmp), HOME=str(self.tmp), BATON_WORKER="1")
        p = subprocess.run([sys.executable, "-m", "baton.keeper", folder.name], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stderr), (2, "baton: a worker can't start your saved commands.\n"))
        with mock.patch.dict(os.environ, BATON_HOME=str(self.tmp), BATON_WORKER="1"), self.assertRaises(terminals.No):
            terminals.start("Bake")
        self.assertEqual((mark.exists(), [f.name for f in folder.iterdir()]), (False, ["about.json"]))


if __name__ == "__main__":
    unittest.main()
