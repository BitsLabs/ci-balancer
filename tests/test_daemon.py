"""The service, with made-up builders that can fail on purpose, and once with a real one."""
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(TESTS), TESTS]
from cib import daemon  # noqa: E402
from cib.builder import BuilderError, ConnectionLost, new_attempt  # noqa: E402
from cib.daemon import KEEP_DAYS, LOST_AFTER, MAX_TRIES, UNCLEAN_AFTER, UNWANTED, Daemon, Problem  # noqa: E402
from cib.schedule import QUIET_WAIT  # noqa: E402
from cib.snapshot import Snapshot  # noqa: E402
from test_runner import git, write  # noqa: E402

GB = 1024
CLEAN = {"clean": True, "exit_code": None, "leftovers": [], "finished": 0}


class World:
    """All made-up builders. Each remembers what really runs on it, as a real one would."""

    def __init__(self):
        self.hosts, self.started, self.steps, self.asked, self.workspaces = {}, [], [], [], []

    def add(self, name, cpus=16, memory=32 * GB):
        self.hosts[name] = {"up": True, "jobs": {}, "fail": {}, "load": {
            "cpus": cpus, "memory": memory, "busy_cpus": 0, "own_cpus": 0, "memory_free": memory - GB, "own_memory": 0,
            "disk_free": 0.5, "io_pressure": 0}}

    def end(self, name, attempt, state="passed", **more):
        code = {"passed": 0, "failed": 1}.get(state)
        self.hosts[name]["jobs"][attempt] = dict(CLEAN, exit_code=code, state=state, **more)


class FakeBuilder:
    world = None

    def __init__(self, ssh, root, name):
        self.name, self.h = name, self.world.hosts[ssh]

    def reach(self, step):
        self.world.steps.append((self.name, step))
        fail = self.h["fail"].get(step)
        if isinstance(fail, list):
            fail = fail.pop(0) if fail else None
        if not self.h["up"]:
            raise ConnectionLost("no route")
        if callable(fail):
            fail = fail()
        if fail:
            raise fail

    def call(self, op, **r):
        self.reach(op)
        return dict(self.h["load"]) if op == "load" else []

    def who(self, attempt, project, snapshot, job):
        return {"attempt": attempt, "workspace": (project, snapshot.root, job)}

    def prepare(self, attempt, project, snapshot, fresh, job):
        self.world.asked.append(("prepare", project, snapshot.head, fresh))
        self.world.workspaces.append((project, snapshot.root, job))
        self.reach("prepare")

    def launch(self, who, snapshot, *args):
        self.world.asked.append(("launch", *args))
        if who["workspace"] not in self.world.workspaces:
            raise BuilderError("workspace", "it was not prepared")  # as a real builder would
        self.reach("launch")
        if who["attempt"] not in self.h["jobs"]:
            self.h["jobs"][who["attempt"]] = {"state": "running"}
            self.world.started.append(who["attempt"])
        self.reach("launch-reply")

    def status(self, attempt):
        self.reach("status")
        return dict(self.h["jobs"].get(attempt, {"state": "unknown"}))

    def cancel(self, attempt):
        self.reach("cancel")
        job = self.h["jobs"].get(attempt)
        if job is None or job["state"] in ("running", "lost"):
            self.h["jobs"][attempt] = dict(CLEAN, state="cancelled", **({"was_lost": True} if job and job["state"] == "lost" else {}))
        elif not job["clean"] and not self.h.get("stuck"):
            job["clean"] = True
        return dict(self.h["jobs"][attempt])

    def abandon(self, who):
        self.cancel(who["attempt"])

    def log(self, attempt, offset):
        self.reach("log")
        return self.h.get("log", b"log of %s\n" % attempt.encode())[offset:offset + 60000]


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir, self.time = t.name, 1e6
        self.world = FakeBuilder.world = World()
        self.addCleanup(setattr, daemon, "retry", daemon.retry)
        real = daemon.retry
        daemon.retry = lambda action, attempts=5: real(action, attempts, pause=0)
        self.addCleanup(setattr, daemon, "log", daemon.log)
        daemon.log = lambda text: None

    def host(self, name, projects='["*p"]', extra="", **size):
        self.world.add(name, **size)
        write(self.dir, "hosts/%s.toml" % name, 'projects = ["p", "q", "r"]\n' + extra)

    def daemon(self, **kw):
        kw = dict(dict(connect=FakeBuilder, now=lambda: self.time, spawn=lambda f, *a: f(*a)), **kw)
        self.d = Daemon(self.dir + "/home", self.dir + "/hosts", **kw)
        self.addCleanup(self.d.only.close)
        return self.d

    def restart(self):
        self.d.only.close()
        self.d.store.close()
        return self.daemon()

    def repo(self, project="p", config="", where=None):
        r = os.path.join(self.dir, where or project)
        os.makedirs(r)
        git(r, "init", "-q", "-b", "main")
        write(r, "cib.toml", 'project = "%s"\n[jobs.ci]\ncpus = 2\nmemory_mb = 1024\n%s' % (project, config))
        git(r, "add", "-A")
        git(r, "commit", "-qm", "first")
        return r

    def ask(self, op, **r):
        reply = self.d.answer(dict(r, v=1, op=op))
        if "error" in reply:
            raise Problem(reply["error"])
        return reply["ok"]

    def submit(self, repo, **r):
        return self.ask("submit", checkout=repo, **r)["id"]

    def poll(self, *names, times=1):
        for _ in range(times):
            for name in names or list(self.d.hosts):
                self.d.poll(self.d.hosts[name])

    def turn(self):
        """One round of looking and handing out."""
        self.poll()
        self.d.schedule()

    def job(self, id):
        return self.ask("status", id=id)

    def state(self, id):
        return self.job(id)["state"]


class Messages(Case):
    def setUp(self):
        super().setUp()
        self.host("x")
        self.daemon()
        self.r = self.repo()

    def inbox(self, folder=None, **r):
        return self.ask("inbox", folder=folder or self.r, **r)

    def test_question_and_answer(self):
        id = self.submit(self.r)
        self.ask("tell", folder=self.r, text="is x broken?")
        self.assertEqual(self.inbox(), [])  # it is for the maintainer, not for the one who wrote it
        got = self.inbox(self.dir, maintainer=True)
        self.assertEqual([(m["sender"], m["text"], m["at"]) for m in got], [(self.r, "is x broken?", self.time)])
        self.assertEqual(self.job(id)["messages"], 0)
        self.ask("tell", folder=self.dir, to=self.r, text="no")
        self.assertEqual(self.job(id)["messages"], 1)
        self.assertEqual([(m["sender"], m["text"]) for m in self.inbox()], [(self.dir, "no")])
        self.assertEqual(self.inbox(self.dir), [])

    def test_the_maintainer_also_gets_what_is_sent_to_the_folder(self):
        self.ask("tell", folder=self.r, to=self.dir, text="thanks")
        self.assertEqual([m["text"] for m in self.inbox(self.dir, maintainer=True)], ["thanks"])

    def test_a_message_is_new_until_it_was_read(self):
        for text in ("one", "two"):
            self.ask("tell", folder=self.dir, to=self.r, text=text)
        first = self.inbox()
        self.assertEqual([m["text"] for m in self.inbox()], ["one", "two"])  # whoever asked may never have got them
        self.ask("read", ids=[first[0]["id"]])
        self.assertEqual([m["text"] for m in self.inbox()], ["two"])
        self.assertEqual([m["text"] for m in self.inbox(all=True)], ["one", "two"])
        self.restart()
        self.assertEqual([m["text"] for m in self.inbox()], ["two"])

    def test_who_waits_gets_it_at_once(self):
        self.ask("tell", folder=self.r, text="old")
        self.ask("read", ids=[m["id"] for m in self.inbox(maintainer=True)])
        waits, answers, real = threading.Event(), [], self.d.changed.wait
        self.d.changed.wait = lambda seconds: (waits.set(), real(seconds))
        waiter = threading.Thread(target=lambda: answers.append(self.inbox(self.dir, maintainer=True, all=True, seconds=60)))
        waiter.start()
        self.assertTrue(waits.wait(20))
        self.ask("tell", folder=self.r, text="hello")
        waiter.join(20)
        self.assertEqual([[m["text"] for m in a] for a in answers], [["old", "hello"]])
        self.assertEqual(self.inbox(seconds=0.1), [])

    def test_mistakes(self):
        for r, words in ((dict(text=" \n"), "empty"), (dict(text="x" * 10001), "10000"),
                         (dict(text="x", to=self.dir + "/nowhere"), "no folder"), (dict(text="x", to=""), "no folder"),
                         (dict(text="x", to=self.r + "/cib.toml"), "no folder")):
            with self.assertRaisesRegex(Problem, words):
                self.ask("tell", folder=self.r, **r)
        self.assertEqual(self.inbox(self.dir, maintainer=True), [])
        self.ask("tell", folder=self.r, text="x" * 10000)
        self.assertEqual(len(self.inbox(self.dir, maintainer=True)[0]["text"]), 10000)

    def test_folder_names_that_cannot_be_shown(self):
        """An answer could not be addressed, or the name would pass for other output."""
        os.mkdir(self.dir + "/e")
        for name in ("e\n", "e\nRESULT: PASS", "e\r", "e\x1b[2J", "e\udcff"):
            for repo in (False, True):
                with self.subTest(name, repo=repo):
                    folder = self.dir + "/" + name
                    os.makedirs(folder, exist_ok=True)
                    if repo:
                        git(folder, "init", "-q")
                    with self.assertRaisesRegex(Problem, "in its name"):
                        self.ask("tell", folder=folder, text="x")
                    with self.assertRaisesRegex(Problem, "in its name"):
                        self.ask("tell", folder=self.r, to=folder, text="x")
                    with self.assertRaisesRegex(Problem, "in its name" if repo else "not inside a git"):
                        self.submit(folder)
        self.assertEqual(self.inbox(self.dir + "/e", maintainer=True), [])

    def test_folder_names_with_invisible_characters(self):
        """Emoji and some languages need them, but in an address they could mislead."""
        r = self.repo(where="e\u200cf\u202e")
        self.assertEqual(self.job(self.submit(r))["checkout"], r)
        for folders in (dict(folder=r), dict(folder=self.r, to=r)):
            with self.assertRaisesRegex(Problem, "in its name"):
                self.ask("tell", text="x", **folders)

    def test_folder_that_goes_away(self):
        with unittest.mock.patch("os.path.isdir", lambda path: True), self.assertRaisesRegex(Problem, "cannot use"):
            self.ask("tell", folder=self.dir + "/gone", text="x")

    def test_text_that_is_not_unicode(self):
        self.ask("tell", folder=self.r, text="a\udcffb")
        self.assertEqual([m["text"] for m in self.inbox(self.dir, maintainer=True)], ["a?b"])

    def test_old_ones_are_deleted(self):
        self.ask("tell", folder=self.r, text="old")
        self.time += KEEP_DAYS * 86400 - 1
        self.ask("tell", folder=self.r, text="new")
        self.d.tidy()
        self.assertEqual(len(self.inbox(maintainer=True)), 2)
        self.time += 2
        self.d.tidy()
        self.assertEqual([m["text"] for m in self.inbox(maintainer=True)], ["new"])


class Unwanted(Case):
    """Nobody asks about a waiting job any more, for example because the agent that sent it has quit."""

    def setUp(self):
        super().setUp()
        self.host("x")
        self.daemon()
        self.world.hosts["x"]["load"]["busy_cpus"] = 15
        self.r = self.repo()
        self.id = self.submit(self.r)
        self.d.schedule()

    def pass_time(self, seconds):
        for _ in range(int(seconds // 50)):
            self.time += 50
            self.d.schedule()

    def left(self, id=None):
        """The state, without asking the service."""
        return self.d.store.get(id or self.id)["state"]

    def test_it_is_cancelled_after_two_hours(self):
        self.pass_time(UNWANTED - 50)
        self.assertEqual(self.left(), "queued")
        self.pass_time(50)
        job = self.job(self.id)
        self.assertEqual((job["state"], self.world.started, os.listdir(self.d.home + "/snapshots")), ("cancelled", [], []))
        self.assertIn("nobody asked about it for 2 hours", job["reason"])

    def test_every_question_about_it_counts(self):
        for ask in (lambda: self.ask("status", id=self.id), lambda: self.ask("wait", id=self.id, seconds=0),
                    lambda: self.ask("list", checkout=self.r), lambda: self.submit(self.r)):
            self.pass_time(UNWANTED - 50)
            ask()
        self.pass_time(UNWANTED - 50)
        self.assertEqual(self.left(), "queued")
        self.ask("list")  # everybody's jobs: says nothing about this one
        self.pass_time(50)
        self.assertEqual(self.left(), "cancelled")

    def test_it_can_be_kept(self):
        write(self.r, "n.txt", "x")
        kept = self.submit(self.r, keep=True)
        self.assertEqual(self.submit(self.r), kept)  # sending it again takes nothing back
        self.pass_time(UNWANTED * 2)
        self.assertEqual((self.left(), self.left(kept)), ("cancelled", "queued"))

    def test_a_waiting_job_can_be_kept_later(self):
        self.assertEqual(self.submit(self.r, keep=True), self.id)
        self.pass_time(UNWANTED * 2)
        self.assertEqual(self.left(), "queued")

    def test_time_in_which_nobody_could_ask_does_not_count(self):
        self.pass_time(UNWANTED - 50)
        for jump in (UNWANTED * 5, -3600):  # the computer slept, or its clock was set back
            self.time += jump
            self.d.schedule()
            self.assertEqual(self.left(), "queued")
            self.pass_time(UNWANTED - 50)
        self.restart()
        self.pass_time(UNWANTED - 50)
        self.assertEqual(self.left(), "queued")
        self.pass_time(100)
        self.assertEqual(self.left(), "cancelled")

    def test_who_waits_for_it_learns_it_at_once(self):
        waits, answers, real = threading.Event(), [], self.d.changed.wait
        self.d.changed.wait = lambda seconds: (waits.set(), real(seconds))
        waiter = threading.Thread(target=lambda: answers.append(self.ask("wait", id=self.id, seconds=60)))
        waiter.start()
        self.assertTrue(waits.wait(20))
        self.pass_time(UNWANTED + 50)
        waiter.join(20)
        self.assertEqual([a["state"] for a in answers], ["cancelled"])
        waiter.join()

    def test_a_job_sent_back_to_the_queue_begins_again(self):
        self.d.store.move(self.id, "queued", "launching", self.time, host="x")
        self.pass_time(UNWANTED * 2)
        self.d.store.move(self.id, "launching", "queued", self.time)
        self.pass_time(UNWANTED - 50)
        self.assertEqual(self.left(), "queued")
        self.pass_time(100)
        self.assertEqual(self.left(), "cancelled")

    def test_a_started_job_goes_on(self):
        self.world.hosts["x"]["load"]["busy_cpus"] = 0
        self.turn()
        self.pass_time(UNWANTED * 2)
        self.assertEqual(self.left(), "running")


class Life(Case):
    def test_from_submit_to_result(self):
        self.host("x")
        self.daemon()
        id = self.submit(self.repo())
        self.assertEqual(self.job(id)["waiting"], ["x: offline"])
        self.turn()
        self.assertEqual((self.state(id), self.job(id)["host"], self.world.started), ("running", "x", [id + "-1"]))
        for state in ("passed", "failed", "timeout"):
            self.world.end("x", self.job(id)["attempt"], state)
            self.turn()
            job = self.job(id)
            self.assertEqual((job["state"], job["result"]["state"]), (state, state))
            with open(job["log"]) as f:
                self.assertEqual(f.read(), "log of %s\n" % job["attempt"])
            self.assertEqual(os.listdir(self.d.home + "/snapshots"), [])
            id = self.submit(self.dir + "/p")
            self.turn()

    def test_everything_asked_for_reaches_the_builder(self):
        self.host("x")
        self.daemon()
        r = self.repo("p", 'command = "old"\ntimeout_minutes = 2\nsetup = "make images"\n')
        old = git(r, "rev-parse", "HEAD")
        write(r, "cib.toml", 'project = "p"\n[jobs.ci]\ncommand = "new"\n')
        git(r, "commit", "-qam", "second")
        self.submit(r, commit=old, fresh=True)
        self.turn()
        self.assertEqual(self.world.asked, [("prepare", "p", old, True), ("launch", "old", 2, 1024, 120, "make images")])

    def test_git_settings_of_the_service_do_not_matter(self):
        """It may have been started by a git hook."""
        self.host("x")
        self.daemon()
        r, other = self.repo("p"), self.repo("q")
        with unittest.mock.patch.dict(os.environ, GIT_DIR=other + "/.git", GIT_WORK_TREE=other):
            job = self.ask("submit", checkout=r)
        self.assertEqual((job["project"], job["checkout"]), ("p", os.path.realpath(r)))

    def test_jobs_of_a_project_side_by_side(self):
        self.host("x", extra="jobs_per_project = 2\n")
        self.daemon()
        r = self.repo(config='[jobs.a]\n[jobs.b]\n')
        first, second, third = (self.submit(r, job=name) for name in ("a", "b", "ci"))
        self.turn()
        self.d.schedule()
        self.assertEqual([self.state(j) for j in (first, second, third)], ["running", "running", "queued"])
        self.assertEqual(self.world.workspaces, [("p", os.path.realpath(r), "a"), ("p", os.path.realpath(r), "b")])
        write(r, "n.txt", "x")
        again = self.submit(r, job="b")  # other files, but the workspace of a running job
        self.world.end("x", first + "-1")
        self.ask("cancel", id=third)
        self.turn()
        self.assertEqual(self.state(again), "queued")
        self.world.end("x", second + "-1")
        self.turn()
        self.assertEqual(self.state(again), "running")

    def test_long_log_keeps_its_end(self):
        self.host("x")
        self.daemon()
        id = self.submit(self.repo())
        self.turn()
        log = b"".join(b"%07d\n" % n for n in range(40000))
        self.world.hosts["x"]["log"] = log
        self.world.end("x", id + "-1")
        self.poll()
        with open(self.job(id)["log"], "rb") as f:
            self.assertEqual(f.read(), log[-200000:])

    def test_mistakes_are_refused_at_once(self):
        self.host("x", cpus=10)
        self.daemon()
        self.poll()
        r = self.repo()
        for change, args, message in (
                ('project = "z"\n[jobs.ci]\n', {}, "no builder accepts project 'z'"),
                ('project = "p"\n[jobs.ci]\ncpus = 9.5\n', {}, "big enough"),
                ('project = "p"\n[jobs.ci]\nhosts = ["y"]\n', {}, "no builder is called 'y'"),
                ('project = "p"\n[jobs.ci]\n', {"host": "y"}, "no builder is called 'y'"),
                ('project = "p"\n[jobs.ci]\n', {"job": "other"}, "no job 'other'")):
            write(r, "cib.toml", change)
            with self.assertRaisesRegex(Problem, message):
                self.submit(r, **args)
        write(r, "cib.toml", 'project = "p"\n[jobs.ci]\n')
        write(r, ".env", "x")
        with self.assertRaisesRegex(Problem, "look like secrets"):
            self.submit(r)
        with self.assertRaisesRegex(Problem, "not inside a git repository"):
            self.submit(self.dir)
        self.assertEqual((self.ask("list"), os.listdir(self.d.home + "/snapshots"), os.listdir(self.d.home + "/tmp")), ([], [], []))

    def test_allowed_file_is_no_secret(self):
        self.host("x")
        self.daemon()
        r = self.repo("p", '[snapshot]\nallow = [".env"]\n')
        write(r, ".env", "x")
        self.assertEqual(self.state(self.submit(r)), "queued")

    def test_same_files_are_not_queued_twice(self):
        self.host("x")
        self.daemon()
        r = self.repo()
        first = self.ask("submit", checkout=r)
        again = self.ask("submit", checkout=r)
        self.assertEqual((first["new"], again["new"], again["id"]), (True, False, first["id"]))
        self.assertEqual(os.listdir(self.d.home + "/snapshots"), [first["id"]])
        write(r, "a.txt", "x")
        self.assertNotEqual(self.submit(r), first["id"])

    def test_lists_and_changes(self):
        self.host("x")
        self.daemon()
        a, b = self.repo("p"), self.repo("q")
        one, two = self.submit(a), self.submit(b)
        os.mkdir(a + "/sub")
        self.assertEqual([j["id"] for j in self.ask("list")], [one, two])
        os.rename(b, a + "-2")  # a neighbour whose name begins the same
        three = self.submit(a + "-2")
        self.assertEqual([j["id"] for j in self.ask("list", checkout=a + "-2")], [three])
        self.assertEqual([j["id"] for j in self.ask("list", checkout=a + "/sub")], [one])
        self.assertTrue(self.ask("same", id=one))
        write(a, "new.txt", "x")
        self.assertFalse(self.ask("same", id=one))
        write(a, "x.key", "a file that looks like a secret is no reason to say nothing")
        self.assertFalse(self.ask("same", id=one))

    def test_old_things_are_deleted(self):
        self.host("x")
        self.daemon()
        id = self.submit(self.repo())
        self.turn()
        self.world.end("x", id + "-1")
        self.turn()
        self.assertEqual(self.world.steps.count(("x", "expire")), 1)
        self.time += 86401
        self.poll()
        self.assertEqual(self.world.steps.count(("x", "expire")), 2)
        self.time += KEEP_DAYS * 86400
        self.d.tidy()
        self.assertEqual((self.ask("list"), os.listdir(self.d.home + "/logs")), ([], []))


class Cancel(Case):
    def setUp(self):
        super().setUp()
        self.host("x")
        self.daemon()
        self.id = self.submit(self.repo())

    def test_queued(self):
        self.ask("cancel", id=self.id)
        self.turn()
        self.assertEqual((self.state(self.id), self.world.started, os.listdir(self.d.home + "/snapshots")), ("cancelled", [], []))

    def test_running(self):
        self.turn()
        self.ask("cancel", id=self.id)
        self.assertEqual(self.state(self.id), "running")  # until the builder has really stopped it
        self.poll()
        self.assertEqual(self.state(self.id), "cancelled")

    def test_while_it_is_being_prepared(self):
        self.world.hosts["x"]["fail"]["prepare"] = lambda: self.ask("cancel", id=self.id) and None
        self.turn()
        self.assertEqual((self.state(self.id), self.world.started), ("cancelled", []))

    def test_stopped_by_the_balancer_while_being_prepared(self):
        self.world.hosts["x"]["fail"]["prepare"] = lambda: self.d.store.stop(self.id, "memory ran low")
        self.turn()
        self.assertEqual((self.state(self.id), self.job(self.id)["reason"], self.world.started), ("infra", "memory ran low", []))

    def test_job_that_finished_first_keeps_its_result(self):
        self.turn()
        self.world.end("x", self.id + "-1", "failed")
        self.ask("cancel", id=self.id)
        self.poll()
        self.assertEqual(self.state(self.id), "failed")

    def test_job_stopped_on_the_builder_is_not_a_user_cancel(self):
        self.turn()
        self.world.end("x", self.id + "-1", "cancelled")
        self.poll()
        self.assertEqual((self.state(self.id), self.job(self.id)["reason"]), ("infra", "the job was stopped on x"))


class Trouble(Case):
    def running(self, *hosts):
        for name in hosts or ("x",):
            self.host(name)
        self.daemon()
        id = self.submit(self.repo())
        self.turn()
        self.assertEqual(self.state(id), "running")
        return id, self.job(id)["host"]

    def test_short_outage_changes_nothing(self):
        id, _ = self.running()
        self.world.hosts["x"]["up"] = False
        self.poll(times=2)
        self.assertEqual((self.state(id), self.d.hosts["x"].online), ("running", True))
        self.poll()
        self.assertEqual((self.state(id), self.d.hosts["x"].online), ("lost", False))
        self.world.hosts["x"]["up"] = True
        self.poll()
        self.assertEqual((self.state(id), self.d.hosts["x"].online), ("running", True))
        self.world.end("x", id + "-1")
        self.poll()
        self.assertEqual(self.state(id), "passed")
        self.assertEqual(self.world.started, [id + "-1"])

    def test_only_failures_in_a_row_count(self):
        id, _ = self.running()
        for up in (False, False, True, False, False):
            self.world.hosts["x"]["up"] = up
            self.poll()
        self.assertEqual((self.state(id), self.d.hosts["x"].online), ("running", True))

    def test_remains_are_remembered_until_they_are_gone(self):
        self.host("x")
        self.daemon()
        self.d.store.must_clean("x", "old-1")
        for answer in (dict(CLEAN, state="running", clean=None), dict(CLEAN, state="cancelled", clean=False)):
            with unittest.mock.patch.object(FakeBuilder, "cancel", lambda *_: answer):
                self.poll()
            self.assertEqual(self.d.store.to_clean("x"), ["old-1"], answer)
        self.poll()
        self.assertEqual(self.d.store.to_clean("x"), [])

    def test_failed_start_that_cannot_be_called_off(self):
        self.host("x")
        self.daemon()
        self.poll()
        self.world.hosts["x"]["fail"].update(prepare=[ConnectionLost("x")] * 9, cancel=[ConnectionLost("x")])
        id = self.submit(self.repo())
        self.d.schedule()
        self.assertEqual((self.state(id), self.d.store.to_clean("x")), ("queued", [id + "-1"]))

    def test_saved_snapshot_is_gone(self):
        self.host("x")
        self.daemon()
        id = self.submit(self.repo())
        shutil.rmtree(self.d.snapshot(id))
        self.turn()
        self.assertEqual(self.state(id), "infra")
        self.assertIn("snapshot is unreadable", self.job(id)["reason"])

    def test_unused_snapshots_are_deleted_at_the_start(self):
        self.host("x")
        self.daemon()
        id = self.submit(self.repo())
        os.makedirs(self.d.snapshot("orphan"))
        write(self.d.home, "tmp/rest", "x")
        self.restart()
        self.assertEqual((os.listdir(self.d.home + "/snapshots"), os.listdir(self.d.home + "/tmp")), ([id], []))

    def test_dead_builder_and_its_return(self):
        id, _ = self.running()
        self.world.hosts["x"]["up"] = False
        self.poll(times=3)
        self.time += LOST_AFTER
        self.poll()
        self.assertEqual(self.state(id), "lost")
        self.time += 1
        self.poll()
        self.assertEqual((self.state(id), self.job(id)["reason"]), ("infra", "x did not come back"))
        # It comes back with the old job still running and hard to stop.
        other = self.submit(self.repo("q"))
        self.restart()
        self.world.hosts["x"]["up"] = True
        self.world.hosts["x"]["fail"]["cancel"] = [BuilderError("internal", "x")]
        self.turn()
        self.assertEqual((self.state(other), self.ask("hosts")[0]["to_clean"]), ("queued", [id + "-1"]))
        self.turn()
        self.assertEqual(self.world.hosts["x"]["jobs"][id + "-1"]["state"], "cancelled")
        self.assertEqual((self.state(other), self.state(id), self.ask("hosts")[0]["to_clean"]), ("running", "infra", []))

    def test_queued_jobs_go_elsewhere(self):
        id, where = self.running("x", "y")
        other = {"x": "y", "y": "x"}[where]
        self.world.hosts[other]["up"] = False
        self.poll(other, times=3)
        late = self.submit(self.repo("q"))
        self.turn()
        self.assertEqual(self.job(late)["host"], where)

    def test_start_fails_on_one_builder_and_moves_to_the_next(self):
        for error in (ConnectionLost("x"), BuilderError("internal", "disk full")):
            self.world.hosts.clear()
            self.host("x", cpus=64)
            self.host("y")
            self.world.hosts["x"]["fail"]["prepare"] = [error] * 9
            d = self.daemon()
            id = self.submit(self.dir + "/p" if os.path.isdir(self.dir + "/p") else self.repo())
            self.turn()
            job = self.job(id)
            self.assertEqual((job["state"], job["host"], job["attempt"]), ("running", "y", id + "-2"))
            self.assertEqual(self.world.hosts["x"]["jobs"][id + "-1"]["state"], "cancelled")  # can never start there
            d.only.close()
            shutil.rmtree(self.dir + "/home")

    def test_start_that_always_fails_ends(self):
        self.host("x")
        self.world.hosts["x"]["fail"]["prepare"] = [BuilderError("internal", "disk full")] * 99
        self.daemon()
        id = self.submit(self.repo())
        for _ in range(MAX_TRIES + 2):
            self.turn()
        self.assertEqual((self.state(id), self.job(id)["tries"]), ("infra", MAX_TRIES))
        self.assertIn("disk full", self.job(id)["reason"])

    def test_lost_reply_never_runs_a_job_twice(self):
        for step, attempt in (("launch-reply", "-1"), ("launch", "-2")):
            self.world.hosts.clear()
            self.world.started.clear()
            self.host("x")
            self.world.hosts["x"]["fail"][step] = [ConnectionLost("cut")] * 5
            d = self.daemon()
            id = self.submit(self.dir + "/p" if os.path.isdir(self.dir + "/p") else self.repo())
            self.turn()
            self.assertEqual(self.state(id), "launching")
            self.turn()
            self.turn()
            self.assertEqual((self.state(id), self.world.started), ("running", [id + attempt]), step)
            d.only.close()
            shutil.rmtree(self.dir + "/home")

    def test_restart_of_the_service(self):
        id, _ = self.running()
        queued = self.submit(self.repo("q", 'hosts = ["x"]\nquiet = true\n'))
        self.world.end("x", id + "-1", "failed")
        self.restart()
        self.turn()
        self.assertEqual((self.state(id), self.state(queued)), ("failed", "running"))
        self.assertEqual(self.world.started, [id + "-1", queued + "-1"])

    def test_restart_in_the_middle_of_a_start(self):
        self.host("x")
        self.daemon(spawn=lambda *_: None)  # the start never gets anywhere
        id = self.submit(self.repo())
        self.turn()
        self.assertEqual(self.state(id), "launching")
        self.poll()
        self.assertEqual(self.state(id), "launching")  # a start in progress is left alone
        self.restart()
        self.turn()
        self.assertEqual((self.state(id), self.world.started), ("running", [id + "-2"]))
        self.assertEqual(self.world.hosts["x"]["jobs"][id + "-1"]["state"], "cancelled")

    def test_supervisor_died(self):
        id, _ = self.running()
        self.world.hosts["x"]["jobs"][id + "-1"] = {"state": "lost"}
        self.poll()
        self.assertEqual(self.state(id), "infra")
        self.assertIn("supervisor died", self.job(id)["reason"])

    def test_record_vanished(self):
        id, _ = self.running()
        self.world.hosts["x"]["jobs"].clear()
        self.poll()
        self.assertEqual((self.state(id), self.job(id)["reason"]), ("infra", "x has no record of the job"))

    def test_unclean_job_is_no_result_until_it_is_clean(self):
        id, _ = self.running()
        h = self.world.hosts["x"]
        self.world.end("x", id + "-1", "passed", **{})
        h["jobs"][id + "-1"].update(clean=False, finished=self.time)
        h["stuck"] = True
        self.poll()
        self.assertEqual(self.state(id), "running")
        h["stuck"] = False
        self.poll()
        self.assertEqual(self.state(id), "passed")

    def test_unclean_for_too_long(self):
        id, _ = self.running()
        h = self.world.hosts["x"]
        self.world.end("x", id + "-1", "passed")
        h["jobs"][id + "-1"].update(clean=False, finished=self.time)
        h["stuck"] = True
        self.poll()
        self.time += UNCLEAN_AFTER + 1
        self.poll()
        self.assertEqual((self.state(id), self.job(id)["reason"]), ("infra", "cleanup did not finish on x"))
        self.assertIsNone(self.ask("hosts")[0]["load"])  # and nothing new starts beside the remains

    def test_cleanup_that_never_works_ends_as_well(self):
        """The builder calls each attempt to clean up "just finished", or cannot even answer."""
        for failure in ("unclean", "error"):
            self.world.hosts.clear()
            self.host("x")
            d = self.daemon()
            id = self.submit(self.dir + "/p" if os.path.isdir(self.dir + "/p") else self.repo())
            self.turn()
            attempt = id + "-1"
            jobs = self.world.hosts["x"]["jobs"]
            jobs[attempt] = {"state": "lost"}

            def cancel(_, a):
                if failure == "error":
                    raise BuilderError("internal", "disk full")
                return dict(CLEAN, state="cancelled", clean=False, was_lost=True, finished=self.time)
            with unittest.mock.patch.object(FakeBuilder, "cancel", cancel):
                self.poll()
                self.assertEqual(self.state(id), "running")
                self.time += UNCLEAN_AFTER + 1
                self.poll()
            self.assertEqual((self.state(id), self.ask("hosts")[0]["to_clean"]), ("infra", [attempt]), failure)
            d.only.close()
            shutil.rmtree(self.dir + "/home")

    def test_docker_does_not_answer(self):
        self.host("x")
        self.world.hosts["x"]["fail"]["load"] = [BuilderError("docker", "x")] * 2
        self.daemon()
        id = self.submit(self.repo())
        self.turn()
        self.assertEqual(self.job(id)["waiting"], ["x: load unknown"])

    def test_old_load_is_not_trusted(self):
        self.host("x")
        self.daemon()
        self.poll()
        self.time += 91
        id = self.submit(self.repo())
        self.d.schedule()
        self.assertEqual(self.state(id), "queued")

    def test_result_survives_a_lost_log(self):
        id, _ = self.running()
        self.world.end("x", id + "-1")
        self.world.hosts["x"]["fail"]["log"] = [ConnectionLost("cut")]
        self.poll()
        self.assertEqual(self.state(id), "passed")
        with open(self.job(id)["log"]) as f:
            self.assertIn("could not be read", f.read())


class Overtaken(Case):
    """Two threads that look at the same start: the slower one must not touch the next try."""

    def setUp(self):
        super().setUp()
        self.host("x")
        self.pending = []
        self.daemon(spawn=lambda f, *a: self.pending.append((f, a)))
        self.id = self.submit(self.repo())
        self.turn()
        self.first = self.job(self.id)

    def test_slow_look_at_an_old_try(self):
        self.d.starting.clear()  # as after a restart
        self.d.attend(self.d.hosts["x"], self.first)
        self.d.schedule()
        self.assertEqual(self.job(self.id)["tries"], 2)
        self.d.attend(self.d.hosts["x"], self.first)
        self.d.schedule()
        job = self.job(self.id)
        self.assertEqual((job["state"], job["tries"], len(self.pending)), ("launching", 2, 2))
        for f, a in self.pending:
            f(*a)
        self.assertEqual((self.state(self.id), self.world.started), ("running", [self.id + "-2"]))

    def test_end_of_an_old_start_does_not_expose_the_new_one(self):
        f, a = self.pending.pop()
        self.world.hosts["x"]["fail"]["prepare"] = [BuilderError("internal", "x")]
        real = self.d.again

        def again(*args):
            real(*args)
            self.d.hosts["x"].load = self.load
            self.d.schedule()  # the next try begins before the old thread is through
        self.load = self.d.hosts["x"].load
        self.d.again = again
        f(*a)
        self.assertEqual(self.job(self.id)["tries"], 2)
        self.poll()
        self.assertEqual(self.job(self.id)["tries"], 2)  # not taken for an abandoned start


class History(Case):
    def setUp(self):
        super().setUp()
        self.time = 1e6 // 3600 * 3600
        self.host("x", cpus=8)
        self.daemon()
        self.load = self.world.hosts["x"]["load"]

    def look(self, busy, own, after=0):
        self.time += after
        self.load.update(busy_cpus=busy, own_cpus=own, memory_free=22 * GB, io_pressure=busy)
        self.poll()

    def test_load_and_jobs_by_period(self):
        self.look(3, 0, after=-3600)
        begin = self.time = self.time + 3600
        self.look(2, 1)
        id = self.submit(self.repo())
        self.turn()  # looks as well: 2 and 1 again
        self.look(5, 1, after=3000)
        self.look(8, 4, after=1200)  # in the next hour
        self.world.end("x", id + "-1")
        self.poll()
        self.look(1, 0, after=7200)
        rows = self.ask("history", hours=24)["x"]
        self.assertEqual([(r["at"] - begin, r["cpus"], r["busy_cpus"], r["own_cpus"]) for r in rows if r["looks"]],
                         [(-3600, 8, 3, 0), (0, 8, 3.5, 1), (3600, 8, 8, 4), (10800, 8, 1, 0)])
        self.assertEqual(rows.pop(0)["jobs"], [])  # it had not started yet
        self.assertEqual((rows[0]["memory"], rows[0]["memory_used"], rows[0]["io_pressure"]), (32 * GB, 10 * GB, 3.5))
        self.assertEqual([[(j["id"], j["state"]) for j in r["jobs"]] for r in rows], [[(id, "passed")], [(id, "passed")], [], []])
        self.assertEqual((rows[2]["looks"], rows[2]["busy_cpus"], rows[2]["offline"]), (0, None, None))  # nobody looked

    def test_frequent_looks_do_not_count_more(self):
        """There are more looks while a job runs, and fewer while a builder is offline."""
        for _ in range(9):
            self.look(6, 6)
        self.look(0, 0, after=300)
        self.world.hosts["x"]["up"] = False
        self.time += 300
        self.poll(times=2)
        self.time += 300
        self.poll()
        row, = self.ask("history", hours=24)["x"]
        self.assertEqual((row["busy_cpus"], row["own_cpus"], row["offline"]), (3, 3, 0.5))

    def test_first_period_is_whole(self):
        self.look(4, 0)
        self.time += 3700
        self.look(1, 0)
        self.assertEqual([r["busy_cpus"] for r in self.ask("history", hours=1)["x"] if r["looks"]], [4, 1])

    def test_length_of_the_periods(self):
        for minutes in range(0, 120, 5):
            self.look(1, 0, after=300)
        for hours, seconds in ((1, 300), (2, 300), (12, 1800), (24, 3600), (336, 50400)):
            rows = self.ask("history", hours=hours)["x"]
            self.assertEqual({r["seconds"] for r in rows}, {seconds}, hours)
            self.assertLessEqual(len(rows), 25)
            self.assertGreater(rows[0]["at"] + seconds, self.time - hours * 3600)

    def test_time_offline(self):
        self.look(4, 0)
        self.world.hosts["x"]["up"] = False
        self.poll(times=3)
        self.assertEqual([(r["offline"], r["busy_cpus"]) for r in self.ask("history", hours=1)["x"]], [(0.75, 4)])
        self.time += 300
        self.poll()
        self.assertEqual([(r["offline"], r["cpus"], r["busy_cpus"]) for r in self.ask("history", hours=24)["x"]], [(0.875, 8, 4)])

    def test_look_at_a_builder_that_was_removed_meanwhile(self):
        old = self.d.hosts["x"]
        for up in (True, False):
            self.world.hosts["x"]["up"] = up
            self.d.hosts.pop("x", None)
            self.d.poll(old)
        self.assertEqual(self.d.store.history(0), [])

    def test_one_builder_and_bad_requests(self):
        self.host("y")
        self.d.reload()
        self.look(1, 0)
        self.submit(self.repo(), host="y")
        self.turn()
        self.assertEqual({name: len(rows[0]["jobs"]) for name, rows in self.ask("history", hours=1).items()}, {"x": 0, "y": 1})
        self.assertEqual(list(self.ask("history", hours=1, host="y")), ["y"])
        for bad in (dict(hours=0), dict(hours=float("nan")), dict(hours=337), dict(hours=1, host="z")):
            with self.assertRaisesRegex(Problem, "no builder is" if "host" in bad else "hours must"):
                self.ask("history", **bad)

    def test_old_looks_go_with_the_old_jobs(self):
        self.look(1, 0)
        self.time += KEEP_DAYS * 86400 + 300
        self.d.tidy()
        self.assertEqual(self.d.store.history(0), [])


class HostFiles(Case):
    """hosts/ is part of a git repository, so files may change or vanish at any time."""

    def setUp(self):
        super().setUp()
        self.host("x")
        self.daemon()
        self.r = self.repo()
        self.id = self.submit(self.r)
        self.turn()
        with open(self.dir + "/hosts/x.toml") as f:
            self.text = f.read()

    def test_vanished_file_ends_nothing(self):
        os.unlink(self.dir + "/hosts/x.toml")
        for restart in (False, True):
            if restart:
                self.restart()
            self.turn()
            self.assertEqual((self.state(self.id), self.ask("hosts")[0]["drained"]), ("running", True))
        with self.assertRaisesRegex(Problem, "no builder accepts|big enough"):
            self.submit(self.repo("q"))
        write(self.dir, "hosts/x.toml", self.text)
        self.turn()
        self.assertEqual((self.state(self.id), self.ask("hosts")[0]["drained"]), ("running", False))
        os.unlink(self.dir + "/hosts/x.toml")
        self.world.end("x", self.id + "-1")
        self.turn()
        self.turn()
        self.assertEqual((self.state(self.id), self.ask("hosts")), ("passed", []))

    def test_remains_are_cleaned_up_even_without_the_file(self):
        self.world.end("x", self.id + "-1")
        self.turn()
        self.d.store.must_clean("x", "old-1")
        os.unlink(self.dir + "/hosts/x.toml")
        self.d.schedule()
        self.turn()
        self.assertEqual((self.d.store.to_clean("x"), self.world.hosts["x"]["jobs"]["old-1"]["state"]), ([], "cancelled"))

    def test_slow_look_at_the_old_place_judges_nothing_at_the_new_one(self):
        self.world.end("x", self.id + "-1")
        self.turn()
        self.world.add("other")
        ids = []

        def moved():
            """While the old look waits for its answer, the builder moves and gets a job and remains."""
            write(self.dir, "hosts/x.toml", self.text + 'ssh = "other"\n')
            self.d.reload()
            write(self.r, "n.txt", str(len(ids)))
            ids.append(self.submit(self.r))
            self.turn()
            self.d.store.must_clean("x", "old-1")
        for alive in (True, False):
            write(self.dir, "hosts/x.toml", self.text)
            self.d.reload()
            self.poll()
            old = self.d.hosts["x"]
            old.failures = 9
            self.world.hosts["x"]["fail"]["load"] = lambda: moved() or (None if alive else ConnectionLost("x"))
            self.d.poll(old)
            self.world.hosts["x"]["fail"].clear()
            self.assertEqual((self.state(ids[-1]), self.d.store.to_clean("x")), ("running", ["old-1"]), alive)
            self.world.end("other", ids[-1] + "-1")
            self.poll()
            self.assertEqual((self.state(ids[-1]), self.d.store.to_clean("x")), ("passed", []))

    def test_broken_file_when_the_service_starts(self):
        write(self.dir, "hosts/new.toml", "nonsense")
        self.restart()
        self.world.end("x", self.id + "-1")
        self.turn()
        self.assertEqual((self.state(self.id), [h["name"] for h in self.ask("hosts")]), ("passed", ["x"]))
        write(self.r, "n.txt", "x")
        self.submit(self.r)

    def test_settings_saved_by_an_older_version(self):
        """It saved null for spare_cpus. A broken file at the first start after the update brings that back."""
        old = dict(self.d.store.known()["x"], spare_cpus=None)
        del old["jobs_per_project"]  # and it did not know this one
        self.d.store.know("x", old)
        write(self.dir, "hosts/y.toml", "nonsense")
        self.restart()
        self.world.end("x", self.id + "-1")
        self.turn()
        write(self.r, "n.txt", "x")
        id = self.submit(self.r)
        self.turn()
        self.assertEqual(self.state(id), "running")

    def test_broken_file_does_not_hide_that_another_is_gone(self):
        os.unlink(self.dir + "/hosts/x.toml")
        write(self.dir, "hosts/y.toml", "nonsense")
        for restart in (False, True):
            if restart:
                self.restart()
            self.turn()
            self.assertEqual([(h["name"], h["drained"]) for h in self.ask("hosts")], [("x", True)])
            self.assertEqual(self.state(self.id), "running")

    def test_removal_during_a_reload_stays(self):
        real = daemon.config.load_hosts
        done = []

        def slow(folder):
            found = real(folder)
            if not done:
                t = threading.Thread(target=lambda: done.append(self.ask("remove", name="x", force=True)))
                t.start()
                t.join(1)  # it may have to wait for the reload
                self.addCleanup(t.join)
                self.t = t
            return found
        with unittest.mock.patch.object(daemon.config, "load_hosts", slow):
            self.d.reload()
            self.t.join()
            self.d.reload()
        self.assertEqual((self.ask("hosts"), self.d.store.known()), ([], {}))

    def test_new_place_waits_for_the_jobs_at_the_old_one(self):
        self.world.add("other")
        for change in ('ssh = "other"\n', 'root = "/elsewhere"\n'):
            write(self.dir, "hosts/x.toml", self.text + change + "spare_cpus = 5\n")
            self.turn()
            h = self.d.hosts["x"]
            self.assertEqual((self.state(self.id), h.settings["ssh"], h.settings["root"], h.settings["spare_cpus"]),
                             ("running", "x", ".cib", 5))
        self.world.end("x", self.id + "-1")
        self.turn()
        self.turn()
        self.assertEqual((self.state(self.id), self.d.hosts["x"].settings["root"]), ("passed", "/elsewhere"))

    def test_other_changes_apply_at_once_and_keep_the_builder(self):
        before = self.d.hosts["x"]
        write(self.dir, "hosts/x.toml", self.text + "spare_cpus = 7\n")
        self.turn()
        self.assertIs(self.d.hosts["x"], before)
        self.assertEqual(before.settings["spare_cpus"], 7)


class Memory(Case):
    def setUp(self):
        super().setUp()
        self.host("x")
        self.daemon()
        self.ids = []
        for p in ("p", "q"):
            self.ids.append(self.submit(self.repo(p)))
            self.turn()
            self.time += 1
        self.load = self.world.hosts["x"]["load"]

    def test_newest_job_is_stopped_when_memory_runs_low(self):
        self.load["memory_free"] = 2048
        self.poll(times=2)
        self.assertEqual([self.state(i) for i in self.ids], ["running", "running"])
        self.load["memory_free"] = 2047
        self.poll()
        self.poll()
        self.assertEqual([self.state(i) for i in self.ids], ["running", "infra"])
        self.assertIn("running out of memory", self.job(self.ids[1])["reason"])

    def test_one_at_a_time(self):
        self.load["memory_free"] = 100
        with unittest.mock.patch.object(FakeBuilder, "cancel", lambda *_: {"state": "running"}):  # it takes a while
            self.poll(times=3)
        self.assertEqual([self.job(i)["cancel"] for i in self.ids], [False, True])


    def test_no_second_job_is_stopped_while_one_is_ending(self):
        self.ask("cancel", id=self.ids[0])
        self.load["memory_free"] = 100
        with unittest.mock.patch.object(FakeBuilder, "cancel", lambda *_: {"state": "running"}):
            self.poll(times=2)
        self.assertEqual([self.job(i)["cancel"] for i in self.ids], [True, False])


class Fairness(Case):
    def test_first_come_first_served_and_room_is_kept(self):
        self.host("x", cpus=8)  # 7 for jobs
        self.daemon()
        order, repos = [], {p: self.repo(p, "cpus = 4\n".replace("cpus = 4\n", "")) for p in "pqr"}
        for p, count in (("p", 3), ("q", 1), ("r", 1)):
            for n in range(count):
                write(repos[p], "n.txt", "%s%d" % (p, n))
                self.submit(repos[p])
                self.time += 1
        self.world.hosts["x"]["load"]["busy_cpus"] = 4  # by others: room for one job of 2
        for _ in range(9):
            self.turn()
            running = [j for j in self.ask("list") if j["state"] == "running"]
            self.assertLessEqual(len(running), 1)
            for j in running:
                order.append(j["project"])
                self.world.end("x", j["attempt"])
            self.time += 1
        self.assertEqual("".join(order), "pppqr")

    def test_busy_or_full_builder_gets_nothing(self):
        self.host("x")
        self.daemon()
        id = self.submit(self.repo())
        for change, why in (({"busy_cpus": 14}, "CPUs"), ({"disk_free": 0.1}, "disk is free"),
                            ({"memory_free": 4500}, "MB free"), ({"io_pressure": 90}, "disk overloaded")):
            before = dict(self.world.hosts["x"]["load"])
            self.world.hosts["x"]["load"].update(change)
            self.turn()
            self.assertEqual(self.state(id), "queued")
            self.assertIn(why, self.job(id)["waiting"][0])
            self.world.hosts["x"]["load"] = before
        self.turn()
        self.assertEqual(self.state(id), "running")


class Timing(Case):
    def test_noisy_run_is_marked(self):
        self.host("x")
        self.daemon()
        r = self.repo("p", "quiet = true\n")
        for noise_at in (None, "during", "from the start"):
            load = self.world.hosts["x"]["load"]
            load["busy_cpus"] = 5 if noise_at == "from the start" else 0
            id = self.submit(r)
            self.turn()
            if noise_at == "from the start":
                self.assertEqual(self.state(id), "queued")
                self.time += QUIET_WAIT
                self.turn()
            self.assertEqual(self.state(id), "running")
            load["busy_cpus"] = 5 if noise_at == "during" else 0
            self.poll()
            self.world.end("x", self.job(id)["attempt"])
            self.poll()
            self.assertEqual((self.state(id), self.job(id)["noisy"]), ("passed", noise_at is not None), noise_at)


class HostCommands(Case):
    def setUp(self):
        super().setUp()
        self.host("x")
        self.host("y")
        self.daemon()
        self.poll()

    def test_drain(self):
        self.ask("drain", name="x")
        self.ask("drain", name="y")
        id = self.submit(self.repo())
        self.restart()
        self.turn()
        self.assertEqual(self.state(id), "queued")
        self.ask("drain", name="y", on=False)
        self.d.schedule()
        self.assertEqual(self.job(id)["host"], "y")
        self.ask("drain", name="y")
        self.world.end("y", id + "-1")
        self.poll()
        self.assertEqual(self.state(id), "passed")  # a drained builder finishes what it has

    def test_remove(self):
        id = self.submit(self.repo(), host="x")
        self.d.schedule()
        with self.assertRaisesRegex(Problem, "still has jobs"):
            self.ask("remove", name="x")
        waiting = self.submit(self.repo("q", 'hosts = ["x"]\n'))
        self.world.hosts["x"]["fail"]["prepare"] = [ConnectionLost("x")]
        self.world.hosts["x"]["up"] = False
        self.assertEqual(self.ask("remove", name="x", force=True), {"ended": [id], "stuck": [waiting]})
        self.assertEqual((self.state(id), [h["name"] for h in self.ask("hosts")]), ("infra", ["y"]))
        self.ask("drain", name="y")
        self.ask("remove", name="y")
        self.assertEqual((self.ask("hosts"), self.d.store.drained()), ([], set()))
        with self.assertRaisesRegex(Problem, "no builder is called"):
            self.ask("remove", name="x")
        # Added again: the old job is stopped before anything new starts.
        write(self.dir, "hosts/x.toml", 'projects = ["q"]\n')
        self.world.hosts["x"]["up"] = True
        self.world.hosts["x"]["fail"] = {}
        self.d.schedule()
        self.turn()
        self.assertEqual(self.world.hosts["x"]["jobs"][id + "-1"]["state"], "cancelled")
        self.assertEqual(self.state(waiting), "running")

    def test_remove_during_a_start(self):
        """The job has ended for its owner, so it must not run on."""
        for step in ("prepare", "launch"):
            self.host("z")
            self.d.reload()
            self.poll()
            self.world.started.clear()
            self.world.hosts["z"]["fail"][step] = lambda: self.ask("remove", name="z", force=True) and None
            id = self.submit(self.dir + "/p" if os.path.isdir(self.dir + "/p") else self.repo(), host="z")
            self.d.schedule()
            self.assertEqual(self.state(id), "infra", step)
            self.assertEqual(self.world.hosts["z"]["jobs"][id + "-1"]["state"], "cancelled", step)
            self.assertEqual(self.world.started, [id + "-1"] if step == "launch" else [])

    def test_new_builder_and_broken_file(self):
        self.host("z")
        write(self.dir, "hosts/y.toml", "nonsense")
        self.d.schedule()
        self.assertEqual(set(self.d.hosts), {"x", "y"})  # nothing changes until the file is fixed
        os.unlink(self.dir + "/hosts/y.toml")
        self.d.schedule()
        self.assertEqual(set(self.d.hosts), {"x", "z"})


class Requests(Case):
    def test_bad_requests(self):
        self.daemon()
        for request, message in (({"v": 9, "op": "ping"}, "version 1"), ({"v": 1, "op": "nonsense"}, "unknown operation"),
                                 ({"v": 1, "op": "status", "id": "x"}, "no such job"), ({"v": 1}, "unknown operation"),
                                 ({"v": 1, "op": "status"}, "internal error")):
            self.assertIn(message, self.d.answer(request)["error"])

    def test_only_one_service(self):
        self.daemon()
        with self.assertRaisesRegex(Problem, "already running"):
            Daemon(self.dir + "/home", self.dir + "/hosts")

    def test_for_real(self):
        """Socket, threads and a real job on this host."""
        write(self.dir, "hosts/here.toml", 'ssh = "local"\nroot = "%s/cib"\nprojects = ["p"]\nspare_cpus = 0\n'
                                           'spare_memory_mb = 0\nspare_disk_percent = 0\n' % self.dir)
        home, r = self.dir + "/home", self.repo("p", 'command = "cat a.txt"\n')
        write(r, "cib.toml", 'project = "p"\n[jobs.ci]\ncommand = "cat a.txt"\ncpus = 0.01\nmemory_mb = 1\n')
        write(r, "a.txt", "hello\n")
        code = ("import sys; sys.path.insert(0, %r)\nfrom cib import daemon, schedule\nschedule.MAX_IO = 101\n"
                "schedule.outside = lambda host: 0\n"  # this host may be busy; that is tested elsewhere
                "daemon.Daemon(%r, %r).serve()" % (os.path.dirname(TESTS), home, self.dir + "/hosts"))
        p = subprocess.Popen([sys.executable, "-B", "-c", code], stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.stderr.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(p.stderr.readline(), "ready\n")
        threading.Thread(target=p.stderr.read, daemon=True).start()
        self.assertEqual((os.stat(home).st_mode & 0o777, os.stat(home + "/socket").st_mode & 0o777), (0o700, 0o600))

        def ask(op, raw=None, **r):
            s = socket.socket(socket.AF_UNIX)
            s.connect(home + "/socket")
            s.sendall((raw or json.dumps(dict(r, op=op, v=1))).encode() + b"\n")
            with s, s.makefile() as f:
                return json.loads(f.readline())
        self.assertIn("one line of JSON", ask("", raw="{nonsense")["error"])
        id = ask("submit", checkout=r)["ok"]["id"]
        end = time.time() + 100
        with open(self.dir + "/hosts/here.toml") as f:  # a builder that is added while the service runs
            write(self.dir, "hosts/second.toml", f.read().replace('/cib"', '/cib2"'))
        while True:
            job = ask("wait", id=id, seconds=5)["ok"]
            if job["state"] not in ("queued", "launching", "running") or time.time() > end:
                break
        self.assertEqual((job["state"], job["reason"]), ("passed", None), job)
        with open(job["log"]) as f:
            self.assertEqual(f.read(), "hello\n")
        while [h["online"] for h in ask("hosts")["ok"]] != [True, True]:
            self.assertLess(time.time(), end)
            time.sleep(0.5)


class Expire(Case):
    """The builder's side: real files, no jobs."""

    def test_only_old_unused_things_go(self):
        from cib.builder import Builder
        b, r = Builder("local", self.dir + "/cib"), {p: self.repo(p) for p in ("p", "q", "r", "unclean", "lost", "running")}
        attempts, bases = {}, {}
        for p in r:
            attempts[p] = new_attempt()
            with Snapshot(r[p]) as s:
                who = b.prepare(attempts[p], p, s)
                bases[p] = "%s/cib/ws/%s" % (self.dir, who["workspace"])
                if p in "pq":  # the others are still held by an attempt that was never launched
                    b.launch(who, s, "mkdir -p out/a; touch out/a/b; chmod 500 out/a", 1, 64, 60)
                    self.assertEqual(b.wait(attempts[p], 100, 0.1)["state"], "passed")
        write(bases["unclean"], "owner", json.dumps(attempts["q"]))
        for p in ("lost", "running"):
            write(self.dir, "cib/jobs/%s/lock" % attempts[p], "")
        held = open("%s/cib/jobs/%s/lock" % (self.dir, attempts["running"]))
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX)
        self.assertEqual([b.status(attempts[p])["state"] for p in ("lost", "running")], ["lost", "running"])
        for p in r:
            os.utime(bases[p], (1, 1))
        def change(attempt, **changes):
            result = "%s/cib/jobs/%s/result.json" % (self.dir, attempt)
            with open(result) as f:
                state = json.load(f)
            with open(result, "w") as f:
                json.dump(dict(state, **changes), f)
        change(attempts["p"], finished=1)
        change(attempts["q"], finished=1, clean=False)  # its remains may still be there
        os.mkdir(self.dir + "/cib/jobs/.new-abc")  # a start in progress
        busy = open(bases["q"] + "/lock")
        self.addCleanup(busy.close)
        fcntl.flock(busy, fcntl.LOCK_EX)
        self.assertEqual(set(b.call("expire", days=14)), {"jobs/" + attempts["p"], "ws/" + os.path.basename(bases["p"]), "ws/" + os.path.basename(bases["r"])})
        self.assertEqual([os.path.isdir(bases[p] + "/src") for p in r], [False, True, False, True, True, True])
        self.assertEqual((b.status(attempts["p"])["state"], b.status(attempts["q"])["state"]), ("unknown", "passed"))
        self.assertEqual(b.call("expire", days=14), [])
        with Snapshot(r["p"]) as s:  # the workspace can be used again
            b.abandon(b.prepare(new_attempt(), "p", s))


if __name__ == "__main__":
    unittest.main()
