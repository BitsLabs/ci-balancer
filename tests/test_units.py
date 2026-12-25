"""Fast tests of single parts, on this host, without a builder or Docker."""
import configparser
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
TOP = os.path.dirname(TESTS)
sys.path[:0] = [TOP, TESTS]
import run  # noqa: E402
from cib import __main__ as cli, builder, check, client, config, direct  # noqa: E402
from cib.builder import Builder, BuilderError, ConnectionLost, new_attempt  # noqa: E402
from cib.snapshot import Frozen, Snapshot, SnapshotError  # noqa: E402
from test_runner import git, write  # noqa: E402

AGENT = TOP + "/cib/remote/agent.py"


def load_agent():
    spec = importlib.util.spec_from_file_location("agent", AGENT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Folder(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        self.repo = self.dir + "/proj"
        os.mkdir(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        write(self.repo, "a.txt", "one\n")
        write(self.repo, "cib.toml", 'project = "proj"\n[jobs.ci]\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "first")

    def local(self):
        """A builder on this host whose files vanish with the test."""
        return Builder("local", self.dir + "/cib")


class FakeBuilder:
    """Records what the command line asks for."""
    host, name, root = "ssh-alias", "somewhere", ".cib"
    result = {"state": "passed", "exit_code": 0, "clean": True, "leftovers": [], "tree": "t"}

    def __init__(self, *_):
        self.calls, self.fail, self.text = [], {}, b"hello\n"

    def _do(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def who(self, attempt, project, snapshot, job):
        return {"attempt": attempt, "project": project, "job": job}

    def prepare(self, attempt, project, snapshot, fresh, job):
        self._do("prepare", project, fresh, job)
        self.prepared = job

    def launch(self, who, snapshot, *args):
        self._do("launch", *args)
        if who["job"] != self.prepared:
            raise BuilderError("workspace", "it was not prepared")  # as a real builder would

    def abandon(self, who):
        self._do("abandon")

    def wait(self, attempt, limit):
        self._do("wait", limit)
        return self.result

    def status(self, attempt):
        return self.result

    cancel = status

    def log(self, attempt, offset=0):
        return self.text[offset:offset + 1000]


class Install(Folder):
    def install(self):
        """Returns (what it printed, the commands it ran)."""
        out = io.StringIO()
        with mock.patch.dict(os.environ, HOME=self.dir), mock.patch.object(cli.subprocess, "run") as run, \
                mock.patch.object(cli, "ask", return_value={"pid": 1}), contextlib.redirect_stdout(out):
            os.environ.pop("CIB_HOSTS", None)
            self.assertEqual(cli.install(), 0)
        return out.getvalue(), run

    def test_command_and_folder_for_builders(self):
        link = self.dir + "/.local/bin/cib"
        for _ in range(2):  # again after an update
            self.install()
            self.assertEqual(os.path.realpath(link), os.path.realpath(os.path.dirname(TESTS) + "/bin/cib"))
            self.assertTrue(os.path.isdir(self.dir + "/.config/cib/hosts"))
        os.unlink(link)
        other = self.dir + "/pipx/bin/cib"
        write(self.dir, "pipx/bin/cib", "another program")
        os.symlink(other, link)
        self.assertIn("is another program", self.install()[0])
        self.assertEqual(os.readlink(link), other)
        os.unlink(other)  # a link to nothing, such as to a checkout that was moved
        self.install()
        self.assertEqual(os.path.realpath(link), os.path.realpath(os.path.dirname(TESTS) + "/bin/cib"))
        write(self.dir, "old/bin/cib", "")
        write(self.dir, "old/cib/remote/agent.py", "")
        os.unlink(link)
        os.symlink(self.dir + "/old/bin/cib", link)
        self.install()
        self.assertEqual(os.path.realpath(link), os.path.realpath(os.path.dirname(TESTS) + "/bin/cib"))
        os.unlink(link)
        write(self.dir, ".local/bin/cib", "another program")
        self.assertIn("is another program", self.install()[0])
        with open(link) as f:
            self.assertEqual(f.read(), "another program")

    def test_hint_if_the_command_is_not_found(self):
        for path, hint in (("/usr/bin", True), ("/usr/bin:" + self.dir + "/.local/bin", False)):
            with mock.patch.dict(os.environ, PATH=path):
                self.assertEqual("is not in your PATH" in self.install()[0], hint)

    def test_folder_name_with_special_characters(self):
        self.assertEqual(cli.unit("/a b/50%/cib").split("ExecStart=")[1].split("\n")[0], '"/a b/50%%/cib" serve')

    def test_jobs_outlive_a_restart_of_the_service(self):
        """By default systemd ends every process of a service with it, and so the jobs on this host."""
        run = self.install()[1]
        unit = configparser.ConfigParser()
        unit.optionxform = str
        unit.read(self.dir + "/.config/systemd/user/cib.service")
        service = dict(unit["Service"])
        self.assertTrue(os.access(service["ExecStart"].split('"')[1], os.X_OK))
        self.assertEqual((service["KillMode"], service["OOMPolicy"], service["Restart"]), ("process", "continue", "always"))
        self.assertIn(["systemctl", "--user", "restart", "cib"], [c.args[0] for c in run.call_args_list])


class CommandLineParts(Folder):
    def setUp(self):
        super().setUp()
        self.b = FakeBuilder()

    def cib(self, *args):
        """Returns (exit code, output) of one command."""
        with mock.patch.object(direct, "Builder", lambda *_: self.b):
            return self.cib_with_builder(*args)

    def cib_with_builder(self, *args):
        out = io.TextIOWrapper(io.BytesIO(), "utf-8", write_through=True)
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            with mock.patch.object(sys, "argv", ["cib", "direct", *args]), \
                    mock.patch.object(cli.signal, "signal"), contextlib.redirect_stdout(out), \
                    mock.patch.object(direct, "retry", lambda action: action()):
                code = cli.main()
        finally:
            os.chdir(old)
        out.seek(0)
        return code, out.read()

    def result(self, **changes):
        self.b.result = dict(self.b.result, **changes)
        code, out = self.cib("wait", "--host", "h", "a1")
        return code, out.strip().split("\n")[-1], out

    def test_why_setup_failed_is_shown(self):
        out = self.result(state="infra", reason="setup failed 3 times")[2]
        self.assertIn("setup failed 3 times", out)
        self.assertNotIn("Error", out)

    def test_each_state_has_one_meaning(self):
        for changes, code, word in (
                ({}, 0, "PASS"),
                ({"state": "failed", "exit_code": 2}, 1, "FAIL"),
                ({"state": "timeout"}, 1, "FAIL"), ({"state": "infra", "reason": "setup failed"}, 3, "INFRA"),
                ({"state": "cancelled"}, 4, "CANCELLED"),
                ({"state": "running"}, 5, "STILL RUNNING"),
                ({"state": "lost"}, 3, "INFRA"),
                ({"state": "unknown"}, 3, "INFRA"),
                ({"state": "passed", "clean": False}, 3, "INFRA"),
                ({"state": "failed", "clean": False}, 3, "INFRA")):
            self.b = FakeBuilder()
            self.assertEqual(self.result(**changes)[:2], (code, "RESULT: " + word), changes)

    def test_leftovers_and_whole_log_tail_are_shown(self):
        self.b.text = b"".join(b"line %d\n" % n for n in range(5000))
        out = self.result(leftovers=["2 container(s)"])[2]
        self.assertIn("2 container(s)", out)
        self.assertEqual(out.split("\n")[:41][0], "line 4960")
        self.assertIn("line 4999\n", out)

    def test_settings_reach_the_builder(self):
        write(self.repo, "cib.toml", 'project = "p"\n[jobs.x]\ncommand = "run me"\nsetup = "get it"\ncpus = 3\nmemory_mb = 777\ntimeout_minutes = 2\n')
        self.assertEqual(self.cib("run", "--host", "h", "--fresh", "--max", "4", "x")[0], 0)
        self.assertEqual(self.b.calls, [("prepare", "p", True, "x"), ("launch", "run me", 3, 777, 120, "get it"), ("wait", 240.0)])
        self.b.calls.clear()
        self.cib("run", "--host", "h", "x")
        self.assertEqual(self.b.calls[0], ("prepare", "p", False, "x"))

    def test_host_file_decides_where_files_go(self):
        made = []

        def make(*args):
            made.append(args)
            return self.b
        hosts = {"h": {"ssh": "alias", "root": "/disk/cib"}}
        with mock.patch.object(direct.config, "load_hosts", {config.hosts_folder(): hosts}.__getitem__), mock.patch.object(direct, "Builder", make):
            for args in (("run", "--host", "h"), ("wait", "--host", "h", "a1"), ("run", "--host", "other")):
                self.cib_with_builder(*args)
        self.assertEqual(made, [("alias", "/disk/cib", "h"), ("alias", "/disk/cib", "h"), ("other",)])

    def test_commands_to_run_later_name_the_host_as_the_user_did(self):
        self.b.name = "box"
        self.assertRegex(self.result(state="running")[2], r"cib direct wait --host box a1\b")

    def test_log_path_is_shown_as_it_is(self):
        for root, path in ((".cib", " ~/.cib/jobs/a1/log"), ("/disk/cib", " /disk/cib/jobs/a1/log")):
            self.b.root = root
            self.assertIn(path, self.result()[2])

    def test_interrupts(self):
        self.b.fail = {"wait": KeyboardInterrupt()}
        self.assertEqual(self.cib("run", "--host", "h")[0], 5)
        self.assertNotIn(("abandon",), self.b.calls)
        for step in ("prepare", "launch"):
            self.b = FakeBuilder()
            self.b.fail = {step: KeyboardInterrupt()}
            self.assertEqual(self.cib("run", "--host", "h")[0], 3)
            self.assertEqual(self.b.calls[-1], ("abandon",))

    def test_unreachable_builder_leaves_a_hint(self):
        self.b.fail = {"launch": ConnectionLost("x"), "abandon": ConnectionLost("x")}
        code, out = self.cib("run", "--host", "h")
        self.assertEqual(code, 3)
        self.assertRegex(out, r"cib direct cancel --host h \d{8}t")

    def test_status_cancel_and_usage(self):
        self.b.result = dict(self.b.result, state="failed")
        self.assertEqual(self.cib("status", "--host", "h", "a1"), (0, "failed\n"))
        self.assertEqual(self.cib("cancel", "--host", "h", "a1")[0], 0)
        for args in ((), ("run",), ("nonsense",), ("wait", "--host", "h")):
            quiet = io.TextIOWrapper(io.BytesIO(), "utf-8")
            with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(quiet):
                self.cib(*args)
            self.assertEqual(e.exception.code, 2)


class Config(Folder):
    def test_defaults_and_allow(self):
        self.assertEqual(config.load(self.repo, "ci"), ("proj", {
            "command": "make ci", "cpus": 2, "memory_mb": 4096, "timeout_minutes": 60, "platform": "linux",
            "hosts": None, "quiet": False, "setup": ""}, []))
        write(self.repo, "cib.toml", 'project = "p"\n[jobs.ci]\n[snapshot]\nallow = ["x.key"]\n')
        self.assertEqual(config.load(self.repo, "ci")[2], ["x.key"])

    def test_mistakes_are_named(self):
        job = 'project = "p"\n[jobs.ci]\n'
        for text, message in (
                ("jobs = 3", "tables"), ("jobs = {ci = 3}", "tables"), ("snapshot = 3\n" + job, "tables"),
                ("not toml", "cib.toml"), ("[jobs.ci]", "project"), ('project = "p"', "no job 'ci'"),
                (job + "cpu = 3", "unknown settings.*cpu"), (job + "cpus = 0", "cpus.*positive"),
                (job + "memory_mb = -1", "memory_mb.*positive"), (job + 'timeout_minutes = "9"', "timeout_minutes.*positive"),
                (job + "cpus = true", "cpus.*positive"), (job + "timeout_minutes = inf", "timeout_minutes.*positive"),
                (job + "memory_mb = nan", "memory_mb.*positive"), (job + 'platform = "windows"', "platform 'windows'"),
                (job + 'hosts = "x"', "hosts"), (job + "hosts = []", "hosts"), (job + "quiet = 1", "quiet"),
                (job + "command = 3", "command"), (job + "setup = 3", "setup"), (job + 'command = " "', "command"),
                (job + '[snapshot]\nallow = "x.key"', "allow"),
                (job + "[snapshot]\nallow = [3]", "allow")):
            write(self.repo, "cib.toml", text)
            with self.assertRaisesRegex(config.ConfigError, message, msg=text):
                config.load(self.repo, "ci")
        os.unlink(self.repo + "/cib.toml")
        with self.assertRaisesRegex(config.ConfigError, "no cib.toml"):
            config.load(self.repo, "ci")
        with self.assertRaisesRegex(config.ConfigError, "no cib.toml in"):
            git(self.repo, "rm", "-q", "--cached", "cib.toml")
            git(self.repo, "commit", "-qm", "gone")
            config.load(self.repo, "ci", "HEAD")


class Hosts(Folder):
    def test_settings_and_defaults(self):
        write(self.dir, "hosts/one.toml", 'ssh = "local"\nroot = "/srv/cib"\nspare_cpus = 3\n'
                                          'spare_memory_mb = 9000\nspare_disk_percent = 20\nprojects = ["p"]\njobs_per_project = 3\n')
        write(self.dir, "hosts/two.toml", "")
        write(self.dir, "hosts/notes.txt", "not a host")
        got = config.load_hosts(self.dir + "/hosts")
        self.assertEqual(got, {
            "one": {"ssh": "local", "root": "/srv/cib", "spare_cpus": 3, "spare_memory_mb": 9000, "spare_disk_percent": 20,
                    "projects": ["p"], "jobs_per_project": 3},
            "two": {"ssh": "two", "root": ".cib", "spare_cpus": 1, "spare_memory_mb": 4096, "spare_disk_percent": 15,
                    "projects": [], "jobs_per_project": 1}})
        self.assertEqual(config.load_hosts(self.dir + "/none"), {})

    def test_mistakes_are_named(self):
        for text, message in (("x = 1", "unknown settings.*x"), ('projects = "p"', "projects"), ("root = 3", "root"), ('root = ""', "root"),
                              ('root = "/srv/../etc"', "root"), ('root = "/"', "root"), ('ssh = "-oProxyCommand=x"', "ssh"),
                              ("spare_cpus = -1", "spare_cpus"), ("jobs_per_project = 0", "jobs_per_project"),
                              ("jobs_per_project = 1.5", "jobs_per_project"), ("jobs_per_project = true", "jobs_per_project"), ("spare_disk_percent = 101", "spare_disk_percent"),
                              ("spare_memory_mb = true", "spare_memory_mb"), ("not toml", "h.toml")):
            write(self.dir, "hosts/h.toml", text)
            with self.assertRaisesRegex(config.ConfigError, message, msg=text):
                config.load_hosts(self.dir + "/hosts")

    def test_home_does_not_depend_on_host_files(self):
        with mock.patch.dict(os.environ, HOME="/h"), mock.patch.object(config, "load_hosts", side_effect=AssertionError):
            os.environ.pop("CIB_HOME", None)
            self.assertEqual(config.home(), "/h/.local/state/cib")
            os.environ["CIB_HOME"] = "/other"
            self.assertEqual(config.home(), "/other")

    def test_folder_with_the_host_files(self):
        """Not in this repository: they say which machines someone has."""
        with mock.patch.dict(os.environ, HOME="/h"):
            os.environ.pop("CIB_HOSTS", None)
            self.assertEqual(config.hosts_folder(), "/h/.config/cib/hosts")
            os.environ["CIB_HOSTS"] = "/other"
            self.assertEqual(config.hosts_folder(), "/other")

    def test_the_examples_are_valid(self):
        examples = config.load_hosts(os.path.dirname(TESTS) + "/examples/hosts")
        self.assertEqual({name: h["ssh"] for name, h in examples.items()}, {"this-computer": "local", "builder1": "builder1"})
        with open(os.path.dirname(TESTS) + "/cib.toml.example") as f:
            write(self.repo, "cib.toml", f.read())
        self.assertEqual(config.load(self.repo, "ci")[0], "myproject")


class SnapshotParts(Folder):
    def refuse(self, message):
        with self.assertRaisesRegex(SnapshotError, message):
            with Snapshot(self.repo):
                pass

    def test_refusals(self):
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "update-index", "--add", "--cacheinfo", "160000,%s,sub" % head)
        os.mkdir(self.repo + "/sub")
        self.refuse("submodules.*sub")
        git(self.repo, "commit", "-qm", "sub")
        self.refuse("submodules.*sub")
        empty = self.dir + "/empty"
        os.mkdir(empty)
        git(empty, "init", "-q")
        with self.assertRaisesRegex(SnapshotError, "no commit yet"):
            with Snapshot(empty):
                pass

    def test_secret_names(self):
        for name in ("id_rsa", "id_ed25519", "ID_RSA", "Server.PEM", "x/tls.key", ".env", ".env.local", "a.p12",
                     "api_token", ".netrc", "credentials.json"):
            path = write(self.repo, name, "x")
            self.refuse(name)
            os.unlink(path)
        for name in ("id_rsa.pub", ".env.example", "keys.txt"):
            write(self.repo, name, "x")
        with Snapshot(self.repo) as s:
            self.assertEqual(len(s.new_files), 3)

    def test_changing_files_are_noticed(self):
        class Busy(Snapshot):
            reads = 0

            def _read(self):
                self.reads += 1
                if self.reads <= self.changes:
                    write(self.root, "a.txt", str(self.reads))
                return super()._read()
        with self.assertRaisesRegex(SnapshotError, "keep changing"):
            Busy.changes = 99
            with Busy(self.repo):
                pass
        Busy.changes = 4
        with Busy(self.repo) as s, Snapshot(self.repo) as calm:
            self.assertEqual(s.tree, calm.tree)

    def test_git_environment_of_a_hook_is_ignored(self):
        other = self.dir + "/other"
        shutil.copytree(self.repo, other)
        git(other, "commit", "-q", "--allow-empty", "-m", "other")
        with mock.patch.dict(os.environ, GIT_DIR=other + "/.git", GIT_INDEX_FILE=other + "/.git/index", GIT_WORK_TREE=other):
            with Snapshot(self.repo) as s:
                self.assertEqual(s.root, os.path.realpath(self.repo))
                head = s.head
        self.assertEqual(head, git(self.repo, "rev-parse", "HEAD"))

    def test_symbolic_refs_remotes_and_temporary_files(self):
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(self.repo, "remote", "add", "origin", self.dir + "/private")
        git(self.repo, "remote", "add", "up", "git@example.invalid:x.git")
        with Snapshot(self.repo) as s:
            self.assertEqual(s.symrefs, {"refs/remotes/origin/HEAD": "refs/remotes/origin/main"})
            self.assertEqual(sorted(s.refs), ["refs/heads/main", "refs/remotes/origin/main"])
            self.assertEqual(s.remotes, {"origin": "local-path-removed", "up": "git@example.invalid:x.git"})
            tmp = s.tmp
            self.assertTrue(os.path.isdir(tmp))
        self.assertFalse(os.path.exists(tmp))
        write(self.repo, ".env", "x")
        with mock.patch("tempfile.mkdtemp", return_value=self.dir + "/t"):
            os.mkdir(self.dir + "/t")
            self.refuse(".env")
        self.assertFalse(os.path.exists(self.dir + "/t"))


class FrozenSnapshot(Folder):
    """A saved snapshot is what gets tested, however long it waits."""

    def freeze(self, repo=None):
        with Snapshot(repo or self.repo) as s:
            s.save(self.dir + "/frozen")
        return Frozen(self.dir + "/frozen")

    def run_it(self, frozen, command):
        b, a = self.local(), new_attempt()
        who = b.prepare(a, "proj", frozen)
        b.launch(who, frozen, command, 1, 64, 60)
        state = b.wait(a, 100, 0.1)
        self.assertEqual((state["state"], state["tree"]), ("passed", frozen.tree), b.log(a))
        return b.log(a).decode()

    def test_nobody_else_can_read_it(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.freeze()
        self.assertEqual(os.stat(self.dir + "/frozen").st_mode & 0o777, 0o700)

    def test_commits_that_a_remote_has_are_not_copied(self):
        """Or every job in the queue would hold a copy of the whole history."""
        served = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "update-ref", "refs/remotes/origin/main", served)
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "own")
        own = git(self.repo, "rev-parse", "HEAD")
        self.freeze()
        repo = self.dir + "/frozen/repo"
        os.unlink(repo + "/objects/info/alternates")
        there = [subprocess.run(["git", "--git-dir", repo, "cat-file", "-e", sha], capture_output=True).returncode == 0
                 for sha in (own, served)]
        self.assertEqual(there, [True, False])

    def test_later_edits_do_not_reach_the_job(self):
        write(self.repo, "a.txt", "staged\n")
        git(self.repo, "add", "a.txt")
        write(self.repo, "a.txt", "changed\n")
        write(self.repo, "new.txt", "new\n")
        git(self.repo, "remote", "add", "up", "git@example.invalid:x.git")
        frozen = self.freeze()
        write(self.repo, "a.txt", "later\n")
        os.unlink(self.repo + "/new.txt")
        git(self.repo, "commit", "-qam", "later")
        self.assertEqual(self.run_it(frozen, "cat a.txt new.txt; git show :a.txt; git rev-parse --abbrev-ref HEAD; "
                                             "git log --format=%s; git remote"), "changed\nnew\nstaged\nmain\nfirst\nup\n")

    def test_git_settings_of_the_service_do_not_matter(self):
        with mock.patch.dict(os.environ, GIT_OBJECT_DIRECTORY="/nonexistent"):
            frozen = self.freeze()
            self.assertEqual(self.run_it(frozen, "cat a.txt"), "one\n")

    def test_commit_that_git_has_thrown_away_since(self):
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "second")
        write(self.repo, "a.txt", "staged\n")
        git(self.repo, "add", "a.txt")
        old = git(self.repo, "rev-parse", "HEAD")
        frozen = self.freeze()
        git(self.repo, "commit", "-q", "--amend", "-am", "other")
        write(self.repo, "a.txt", "later\n")
        git(self.repo, "commit", "-qa", "--amend", "-m", "third")
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        git(self.repo, "gc", "-q", "--prune=now")
        self.assertNotEqual(subprocess.run(["git", "cat-file", "-e", old], cwd=self.repo, capture_output=True).returncode, 0)
        self.assertEqual(self.run_it(frozen, "git log --format=%s; cat a.txt"), "second\nfirst\nstaged\n")

    def test_removed_worktree(self):
        git(self.repo, "worktree", "add", "-q", self.dir + "/tree", "-b", "side")
        write(self.dir + "/tree", "a.txt", "side\n")
        frozen = self.freeze(self.dir + "/tree")
        shutil.rmtree(self.dir + "/tree")
        self.assertEqual(self.run_it(frozen, "cat a.txt; git symbolic-ref HEAD"), "side\nrefs/heads/side\n")

    def test_shallow_checkout(self):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "second")
        git(self.repo, "branch", "side", "HEAD~1")
        git(self.dir, "clone", "-q", "--depth", "1", "--no-single-branch", "file://" + self.repo, self.dir + "/shallow")
        frozen = self.freeze(self.dir + "/shallow")
        git(self.dir + "/shallow", "fetch", "-q", "--unshallow")
        self.assertEqual(self.run_it(frozen, "git rev-list --count HEAD"), "1\n")

    def test_same_workspace_as_the_checkout(self):
        frozen = self.freeze()
        with Snapshot(self.repo) as s:
            self.assertEqual(Builder.who("a", "p", s), Builder.who("a", "p", frozen))


class BuilderParts(Folder):
    def test_job_details(self):
        b, a = self.local(), new_attempt()
        git(self.repo, "remote", "add", "up", "git@example.invalid:x.git")
        with Snapshot(self.repo) as s:
            who = b.prepare(a, "proj", s)
            for command in ("", "  "):
                with self.assertRaises(BuilderError) as e:
                    b.launch(who, s, command, 1, 64, 60)
                self.assertEqual(e.exception.code, "bad-request")
            b.launch(who, s, "touch f; stat -c %a f; nice; git remote get-url up", 1, 64, 60)
            state = b.wait(a, 100, 0.1)
            self.assertEqual((state["tree"], state["head"]), (s.tree, s.head))
        self.assertEqual(b.log(a), b"644\n%d\ngit@example.invalid:x.git\n" % min(19, os.nice(0) + 10))

    def test_launch_needs_a_finished_checkout(self):
        b, a = self.local(), new_attempt()
        with Snapshot(self.repo) as s:
            who = b.who(a, "proj", s)
            b.call("prepare", remotes={}, **who)
            with self.assertRaisesRegex(BuilderError, "not ready"):
                b.launch(who, s, "true", 1, 64, 60)
            self.assertEqual(b.status(a)["state"], "unknown")

    def test_which_failures_are_tried_again(self):
        """Each case: what the steps answer in turn, the repair flags sent, and how it ends."""
        push, damaged, other = builder.PushFailed("x"), BuilderError("workspace", "x"), BuilderError("internal", "x")
        lost = ConnectionLost("x")
        for answers, repairs, end in (
                ([None], [False], None),
                ([push, None], [False, False], None),
                ([push, push, None], [False, False, True], None),
                ([push, push, push], [False, False, True], push),
                ([damaged, None], [False, True], None),
                ([damaged, damaged], [False, True], damaged),
                ([push, damaged, None], [False, False, True], None),
                ([push, other], [False, False], other),
                ([damaged, other], [False, True], other),
                ([other], [False], other),
                ([lost], [False], lost),
                ([push, lost], [False, False], lost)):
            b, sent, left = Builder("local"), [], list(answers)

            def call(op, **kw):
                if op == "prepare":
                    sent.append(kw["repair"])
                    if not left:
                        raise AssertionError("too many tries")
                    if isinstance(left[0], Exception) and left[0] is not push:
                        raise left.pop(0)
                return {"path": "p"}

            def send(*_):
                answer = left.pop(0)
                if answer:
                    raise answer
            with mock.patch.object(b, "call", call), mock.patch.object(b, "push", send), Snapshot(self.repo) as s:
                try:
                    b.prepare("a1", "proj", s)
                    got = None
                except (ConnectionLost, BuilderError) as e:
                    got = e
            self.assertEqual((sent, got), (repairs, end), answers)

    def test_folder_deleted_on_the_builder(self):
        b = self.local()
        b.call("load")
        shutil.rmtree(self.dir + "/cib")
        with self.assertRaises(ConnectionLost):
            b.call("load")
        self.assertIn("cpus", b.call("load"))

    def test_two_threads_share_a_builder(self):
        """One forgets the installed agent just when the other wants to use it."""
        b = self.local()
        b.call("load")

        class Shared(type(b)):
            @property
            def agent(self):
                found, self.path = self.path, None  # gone right after this look
                return found

            @agent.setter
            def agent(self, value):
                self.path = value
        path = b.__dict__.pop("agent")
        b.__class__, b.path = Shared, path
        self.assertIn("cpus", b.call("load"))

    def test_abandon_stops_a_job_that_did_start(self):
        b, a = self.local(), new_attempt()
        with Snapshot(self.repo) as s:
            who = b.prepare(a, "proj", s)
            b.launch(who, s, "sleep 300", 1, 64, 600)
            b.abandon(who)
            self.assertEqual(b.wait(a, 100, 0.1)["state"], "cancelled")
            b.prepare(new_attempt(), "proj", s)

    def test_cancel_lets_the_project_clean_up(self):
        b, a = self.local(), new_attempt()
        with Snapshot(self.repo) as s:
            who = b.prepare(a, "proj", s)
            b.launch(who, s, "trap 'sleep 1; echo cleaned; exit' TERM; echo up; while :; do sleep 0.1; done", 1, 64, 600)
        while b.log(a) != b"up\n":
            time.sleep(0.1)
        b.cancel(a)
        self.assertEqual(b.wait(a, 100, 0.1)["state"], "cancelled")
        self.assertIn(b"cleaned\n", b.log(a))

    def test_agent_versions_never_mix(self):
        b = self.local()
        b.deploy()
        copy = self.dir + "/copy"
        shutil.copytree(TOP + "/cib/remote", copy + "/remote")
        with open(copy + "/remote/docker", "a") as f:
            f.write("# changed\n")
        with mock.patch.object(builder, "HERE", copy):
            c = self.local()
            c.deploy()
        self.assertNotEqual(b.agent, c.agent)
        self.assertEqual(open(b.agent).read(), open(c.agent).read())

    def test_connection_problems(self):
        with self.assertRaises(ConnectionLost):
            self.local().shell("sleep 5", timeout=0.2)
        write(self.dir, "bin/ssh", "#!/bin/sh\necho \"$@\" >> %s/args\nexit 255\n" % self.dir, 0o755)
        with mock.patch.dict(os.environ, PATH=self.dir + "/bin:" + os.environ["PATH"]), Snapshot(self.repo) as s:
            b = Builder("far")
            with self.assertRaises(ConnectionLost):
                b.shell("true")
            with self.assertRaises(ConnectionLost):
                b.push("a1", s, "path")
        with open(self.dir + "/args") as f:
            calls = f.read().strip().split("\n")
        self.assertEqual(len(calls), 2)
        for call in calls:
            for option in ("BatchMode=yes", "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes"):
                self.assertIn(option, call)


class AgentParts(Folder):
    def setUp(self):
        super().setUp()
        self.m = load_agent()
        self.agent = self.m.Agent(self.dir + "/cib")
        self.id = new_attempt()  # cleaning up stops every process with this ID, also those of a test running beside this one

    def finished(self, attempt, **result):
        os.makedirs(self.agent.job(attempt))
        write(self.agent.job(attempt), "lock", "")
        if result:
            write(self.agent.job(attempt), "result.json", json.dumps(result))

    def test_files_are_proved_after_the_checkout(self):
        b, a = self.local(), new_attempt()
        real = self.agent.git

        def tampering(src, *args, **kw):
            out = real(src, *args, **kw)
            if args[0] == "clean":
                write(src, "a.txt", "other\n")
            return out
        with Snapshot(self.repo) as s:
            who = b.who(a, "proj", s)
            b.push(a, s, self.agent.op_prepare(dict(who, remotes={}))["path"])
            request = dict(who, tree=s.tree, index_tree=s.index_tree, head=s.head, branch=s.branch, refs=s.refs, symrefs={})
            with mock.patch.object(self.agent, "git", tampering), self.assertRaisesRegex(self.m.Refused, "do not match"):
                self.agent.op_checkout(request)
            self.assertEqual(self.agent.op_checkout(request), {"tree": s.tree})

    def test_waiting_for_a_workspace_ends(self):
        self.m.LOCK_WAIT = 0.3
        who = {"attempt": self.id, "project": "proj", "workspace": "w", "remotes": {}}
        self.agent.op_prepare(who)
        with open(self.agent.ws(who)[0] + "/lock") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(self.m.Refused) as e:
                self.agent.op_prepare(who)
        self.assertEqual(e.exception.code, "busy")

    def test_sweep_touches_only_finished_jobs(self):
        self.finished("done", state="passed", clean=True)
        self.finished("unclean", state="passed", clean=False)
        self.finished("lost")
        self.finished("busy")
        self.finished("composed", state="failed", clean=True)
        self.finished("image-only", state="passed", clean=True)
        for name in ("two", "x-1", "x"):
            self.finished(name, state="passed", clean=True)
        made = self.m.COMPOSE_MADE
        cleaned = []

        class Cleaner:
            docker_ok = True

            def __init__(self, attempt):
                self.attempt = attempt

            def docker(self, *args):
                if "attempt" in args[-1]:
                    return ["done", "unclean", "lost", "busy", "elsewhere", "../done"]
                return ["cib-composed", "cib-elsewhere", "other", "cib-two-" + "long-" * 30, "cib-x-1-dev", "cib-../done-dev"] + ([] if made in args else ["cib-image-only"])

            def run(self):
                cleaned.append(self.attempt)
        self.m.Cleaner = Cleaner
        with open(self.agent.job("busy") + "/lock") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.agent.sweep()
        self.assertEqual(sorted(cleaned), ["composed", "done", "two", "x-1"])

    def test_job_that_ends_during_a_status_check_is_not_lost(self):
        self.finished(self.id, state="passed", clean=True)
        real, looks = self.m.read_json, []

        def slow(path):
            looks.append(path)
            return None if len(looks) == 1 else real(path)
        with mock.patch.object(self.m, "read_json", slow):
            self.assertEqual(self.agent.state(self.id)["state"], "passed")

    def test_one_quiet_look_is_not_enough(self):
        cleaner = self.m.Cleaner(self.id)
        cleaner.docker_ok = "docker"
        looks = iter([["x"], [], ["late"]])
        removed = []
        with mock.patch.object(cleaner, "processes", set), mock.patch.object(cleaner, "objects", lambda *_: next(looks, [])), \
                mock.patch.object(cleaner, "docker", lambda *args: removed.append(args[-1])):
            self.assertEqual(cleaner.stop(1), ({"x", "late"}, True))

    def test_sweep_trouble_does_not_stop_the_next_job(self):
        def broken(*_):
            raise OSError("no docker")
        who = {"attempt": self.id, "project": "proj", "workspace": "w", "remotes": {}}
        with mock.patch.object(self.m.Cleaner, "docker", broken), \
                mock.patch.object(self.m.shutil, "which", lambda *_, **kw: "docker"):
            self.assertTrue(self.agent.op_prepare(who)["path"])

    def test_links_in_the_repository_folder_are_not_followed(self):
        who = {"attempt": self.id, "project": "proj", "workspace": "w", "remotes": {}}
        dot = self.agent.op_prepare(who)["path"] + "/.git"
        outside = self.dir + "/outside"
        write(outside, "objects/keep", "x")
        shutil.rmtree(dot + "/refs")
        os.symlink(outside, dot + "/refs")
        self.agent.op_prepare(who)
        self.assertFalse(os.path.islink(dot + "/refs"))
        shutil.rmtree(dot)
        os.symlink(outside, dot)
        self.agent.op_prepare(who)
        self.assertFalse(os.path.islink(dot))
        self.assertEqual([os.listdir(outside), os.listdir(outside + "/objects")], [["objects"], ["keep"]])

    def test_only_real_folders_are_made_writable(self):
        outside, top = self.dir + "/outside", self.dir + "/top"
        os.makedirs(outside)
        os.makedirs(top + "/a/b")
        os.symlink(outside, top + "/a/link")
        for path in (outside, top + "/a/b", top + "/a"):
            os.chmod(path, 0o500)
        self.m.make_writable(top)
        self.assertEqual([os.stat(p).st_mode & 0o777 for p in (outside, top + "/a/b", top + "/a")], [0o500, 0o700, 0o700])

    def test_cancel_of_a_lost_job_frees_the_workspace_only_when_clean(self):
        who = {"attempt": self.id, "project": "proj", "workspace": "w"}
        self.agent.op_prepare(dict(who, remotes={}))
        self.finished(self.id)
        write(self.agent.job(self.id), "spec.json", json.dumps(who))
        base = self.agent.ws(who)[0]
        for clean, holder in ((False, self.id), (True, None)):
            with mock.patch.object(self.m.Cleaner, "run", lambda *_: ([], clean)):
                state = self.agent.op_cancel({"attempt": self.id})
            self.assertEqual((state["clean"], self.agent.holder(base)), (clean, holder))

    def test_only_one_cancel_cleans_up(self):
        self.finished(self.id, state="passed", clean=False)
        write(self.agent.job(self.id), "spec.json", "{}")
        with open(self.agent.job(self.id) + "/lock") as f, \
                mock.patch.object(self.m.Cleaner, "run", side_effect=AssertionError("cleaned twice")):
            fcntl.flock(f, fcntl.LOCK_EX)
            self.m.signal.alarm(30)  # waiting for the lock would never end
            self.addCleanup(self.m.signal.alarm, 0)
            self.assertFalse(self.agent.op_cancel({"attempt": self.id})["clean"])

    def looks(self, *found, cleaner=None):
        """What stop() removes when docker ps answers like this in turn, and then finds nothing."""
        cleaner = cleaner or self.m.Cleaner(self.id)
        cleaner.docker_ok = "docker"
        left = list(found)

        def objects(*_):
            answer = left.pop(0) if left else []
            if isinstance(answer, Exception):
                raise answer
            return answer
        with mock.patch.object(cleaner, "objects", objects), mock.patch.object(cleaner, "docker", lambda *_: []):
            return cleaner.stop(1)

    def test_when_a_quiet_docker_counts(self):
        with mock.patch.object(self.m.Cleaner, "processes", lambda _: set()):
            trouble = OSError("no answer")
            self.assertEqual(self.looks(trouble, trouble, trouble, ["x"]), ({"x"}, True))
            self.assertEqual(self.looks([], ["x"], [], ["late"]), ({"x", "late"}, True))

    def test_longer_watch_after_a_docker_command_was_killed(self):
        self.m.CREATE_WAIT, self.m.LATE_WATCH = -1, 4
        client = subprocess.Popen(["sleep", "60"])
        self.addCleanup(client.kill)
        cleaner = self.m.Cleaner(self.id)
        with mock.patch.object(cleaner, "processes", lambda: set() if client.poll() is not None else {client.pid}), \
                mock.patch.object(cleaner, "creates", lambda pid: True):
            self.assertEqual(self.looks(*[[]] * 5, ["late"], cleaner=cleaner), ({"late"}, True))

    def test_what_cannot_be_removed_is_not_clean(self):
        def docker(stuck):
            def answer(*args):
                if args[0] == stuck:
                    if args[1] == "rm" or stuck == "image":
                        raise OSError("in use")
                    return ["x"]
                return []
            return answer
        with mock.patch.object(self.m.time, "sleep"), mock.patch.object(self.m.Cleaner, "stop", lambda *_: (set(), True)), \
                mock.patch.object(self.m.Cleaner, "processes", lambda _: set()):
            for stuck in ("nothing", "network", "volume", "image"):
                cleaner = self.m.Cleaner(self.id)
                cleaner.docker_ok = "docker"
                with mock.patch.object(cleaner, "docker", docker(stuck)):
                    self.assertEqual(cleaner.run(), ([], stuck == "nothing"), stuck)

    def test_container_from_a_compose_image_is_not_the_jobs(self):
        cleaner = self.m.Cleaner("a1")  # only its list of containers is asked for

        def docker(*args):
            if "label=cib.attempt=a1" in args:
                return ["own"]
            made = ["composed cib-a1", "second cib-a1-dev-check", "neighbour cib-a12", "third cib-b1-cib-a1", "person "]
            return made if self.m.COMPOSE_MADE in args else made + ["foreign cib-a1"]
        with mock.patch.object(cleaner, "docker_lines", docker):
            self.assertEqual(cleaner.objects("ps", "-a"), ["composed", "own", "second"])

    def supervise(self, changes, command, setup="", timeout=60):
        """Run a supervisor in its own process with parts of the agent replaced."""
        code = textwrap.dedent("""
            import importlib.util, sys, os
            spec = importlib.util.spec_from_file_location("agent", %r); m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m); a = m.Agent(%r); who = {"project": "proj", "workspace": "w"}
            a.op_prepare(dict(who, attempt=%r, remotes={})); base, src = a.ws(who)
            os.close(a.claim(%r, {}))
            %s
            m.Supervisor(a, {"attempt": %r, "tree": "t", "head": "h", "command": %r, "cpus": 1, "memory_mb": 1,
                             "timeout": %r, "setup": %r}, base, src).run()
            print(a.holder(base))
        """) % (AGENT, self.dir + "/cib", self.id, self.id, changes, self.id, command, timeout, setup)
        out = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        return self.agent.state(self.id), out.stdout.strip()

    def log(self):
        with open(self.agent.job(self.id) + "/log") as f:
            return f.read()

    def test_setup_runs_first_and_is_tried_again(self):
        """A broken download says nothing about the code."""
        state, holder = self.supervise("m.SETUP_PAUSE = 0", "echo job; cat n", setup="echo setup $CIB; echo x >> n; [ $(wc -l < n) = 3 ]")
        self.assertEqual((state["state"], state["exit_code"], holder), ("passed", 0, "None"))
        self.assertEqual([line for line in self.log().splitlines() if not line.startswith("cib: ")], ["setup 1"] * 3 + ["job", "x", "x", "x"])

    def test_setup_that_never_works_is_no_failure_of_the_code(self):
        state, holder = self.supervise("m.SETUP_PAUSE = 0", "echo job", setup="echo setup; exit 7")
        self.assertEqual((state["state"], state["exit_code"], state["clean"], holder), ("infra", 7, True, "None"))
        self.assertIn("setup", state["reason"])
        self.assertEqual((self.log().count("setup\n"), "job\n" in self.log()), (3, False))

    def test_setup_past_the_time_limit(self):
        state, _ = self.supervise("", "echo job", setup="sleep 100", timeout=1)
        self.assertEqual((state["state"], "time limit" in state["reason"]), ("infra", True))

    def test_setup_that_writes_too_much(self):
        state, _ = self.supervise("m.MAX_LOG = 1000", "echo job", setup="yes; sleep 100")
        self.assertEqual((state["state"], "too much output" in state["reason"]), ("infra", True), state)

    def test_slow_setup_takes_no_time_from_the_job(self):
        clock = "real = m.time.time; m.time.time = lambda: real() + 500 * len([f for f in os.listdir(src) if f.startswith('late')])"
        for job, end in (("touch late2; sleep 1", "passed"), ("touch late2 late3; sleep 100", "timeout")):
            shutil.rmtree(self.dir + "/cib")
            self.agent = self.m.Agent(self.dir + "/cib")
            state, _ = self.supervise(clock, job, setup="touch late1; sleep 1", timeout=600)
            self.assertEqual(state["state"], end, state)

    def test_failed_try_of_setup_leaves_nothing_running(self):
        """What it left could disturb the next try or the job."""
        left = "[ -e tried ] && exit; touch tried; setsid sleep 987 & echo $! > pid; exit 1"
        state, _ = self.supervise("m.SETUP_PAUSE = 0", "! kill -0 $(cat pid)", setup=left)
        self.assertEqual((state["state"], state["clean"]), ("passed", True), self.log())

    def test_failed_try_of_setup_that_cannot_be_cleaned_up(self):
        state, _ = self.supervise("m.SETUP_PAUSE = 0; m.Cleaner.run = lambda *a, **k: ([], False)", "echo job", setup="echo setup; exit 1")
        self.assertEqual((state["state"], state["clean"], "could not be removed" in state["reason"]), ("infra", False, True), state)
        self.assertEqual((self.log().count("setup\n"), "job\n" in self.log()), (1, False))

    def test_cancel_during_setup(self):
        for setup in ("touch %s/cancel; sleep 100", "touch %s/cancel; exit 1"):  # while it runs, and before the next try
            shutil.rmtree(self.dir + "/cib")
            self.agent = self.m.Agent(self.dir + "/cib")
            state, _ = self.supervise("m.SETUP_PAUSE = 50", "echo job", setup=setup % self.agent.job(self.id))
            self.assertEqual((state["state"], "job\n" in self.log()), ("cancelled", False))
            self.assertLess(state["finished"] - state["started"], 30)  # it does not wait for the pause to end

    def test_workspace_stays_held_after_a_failed_cleanup(self):
        state, holder = self.supervise("m.Cleaner.run = lambda *_: ([], False)", "true")
        self.assertEqual((state["state"], state["clean"], holder), ("passed", False, self.id))

    def test_slow_cleanup_is_tried_again(self):
        """On a host with an overloaded disk, docker may need more time than one round allows."""
        state, holder = self.supervise(
            'r = [(["1 network(s)"], False), ([], False), (["2 container(s)"], True)]; m.Cleaner.run = lambda *_: r.pop(0)', "true")
        self.assertEqual((state["state"], state["clean"], state["leftovers"], holder),
                         ("passed", True, ["1 network(s)", "2 container(s)"], "None"))

    def test_workspace_is_free_after_a_good_cleanup(self):
        self.assertEqual(self.supervise("", "true")[1], "None")

    def test_endless_log_ends_the_job(self):
        state, _ = self.supervise("m.MAX_LOG = 1000", "yes")
        self.assertEqual((state["state"], state["reason"]), ("failed", "log-limit"))


class LoadParts(Folder):
    """op_load against made-up /proc and cgroup files that change while it measures."""

    def setUp(self):
        super().setUp()
        self.m = load_agent()
        self.agent = self.m.Agent(self.dir + "/cib")
        self.m.PROC, self.m.CGROUPS = self.dir + "/proc", self.dir + "/groups"
        self.asked = []
        self.containers, self.docker_error = {
            "aa": "a1   n1", "bb": " cib-a2 1 n2", "cc": " other 1 n3", "dd": "   n4",
            "ee": " cib-a2  n5"}, None  # ee: someone runs an image that a job's Compose built
        self.processes, self.steps = {}, {}
        write(self.m.PROC, "meminfo", "MemTotal: 16384000 kB\nMemFree: 1 kB\nMemAvailable: 8192000 kB\n")
        write(self.m.PROC, "pressure/io", "some avg10=1.00 avg60=12.50 avg300=3.00 total=5\nfull avg10=0.00 avg60=9.00 avg300=0.00 total=1\n")
        self.clock = 0
        self.tick(0)
        for name, value in (("sleep", self.tick), ("monotonic", lambda: self.clock)):
            p = mock.patch.object(self.m.time, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("cpu_count", lambda: 8), ("sysconf", lambda _: 100)):
            p = mock.patch.object(self.m.os, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tick(self, seconds):
        """Per second: 3 cores busy, 1 waiting for the disk, 4 idle. Each container uses half a core."""
        self.clock += seconds
        t = int(self.clock * 100)
        # user nice system idle iowait irq softirq steal guest guest_nice; guest is already part of user
        write(self.m.PROC, "stat", "cpu  %d 0 %d %d %d 0 0 0 %d 0\ncpu0 1 1\n" % (2 * t, t, 4 * t, t, t))
        for name in self.containers:
            group = "system.slice/docker-%s.scope" % name
            write(self.m.CGROUPS, group + "/cpu.stat", "usage_usec %d\nuser_usec 1\n" % (self.clock * 500000))
            write(self.m.CGROUPS, group + "/memory.current", str(300 << 20))
            write(self.m.CGROUPS, group + "/memory.stat", "anon 5\ninactive_file %d\n" % (100 << 20))
        for name, cores in self.steps.items():
            group = "system.slice/system.slice:docker:" + name
            write(self.m.CGROUPS, group + "/cpu.stat", "usage_usec %d\n" % (self.clock * cores * 1e6))
            write(self.m.CGROUPS, group + "/memory.current", str(50 << 20))
            write(self.m.CGROUPS, group + "/memory.stat", "inactive_file 0\n")
        for pid, p in self.processes.items():
            self.process(pid, **p)

    def process(self, pid, command="make ci", job="", cores=0, children=0, parent=1, group="/user.slice", since=0, state="S", hidden=False):
        """Write one entry of /proc. It uses this many cores itself and has already waited for children that used some ticks."""
        used = int((self.clock - since) * cores * 100)
        write(self.m.PROC, "%d/stat" % pid, "%d (a) b) %s %d %s %d 0 %d 0 0\n" % (pid, state, parent, " ".join("0" * 9), used, children))
        write(self.m.PROC, "%d/environ" % pid, "A=1\0" + ("CIB_ATTEMPT=%s\0" % job if job else ""))
        write(self.m.PROC, "%d/cmdline" % pid, command.replace(" ", "\0") + "\0")
        write(self.m.PROC, "%d/cgroup" % pid, "0::%s\n" % group)
        write(self.m.PROC, "%d/smaps_rollup" % pid, "0-1 ---p 0 0:0 0 [rollup]\nRss: 90000 kB\nPss: 40960 kB\nPss_Anon:   20480 kB\nPss_File: 9 kB\n")
        if state == "Z":  # its other files are empty or refuse to be read
            write(self.m.PROC, "%d/cmdline" % pid, "")
        if hidden or state == "Z":
            for name in ("environ", "smaps_rollup"):
                os.unlink(self.m.PROC + "/%d/%s" % (pid, name))
                os.makedirs(self.m.PROC + "/%d/%s" % (pid, name), exist_ok=True)  # reading it raises an OSError

    def docker(self, *args):
        self.asked.append(args)
        if self.docker_error:
            raise self.docker_error
        if args[0] == "update":
            return []
        if args[0] == "info":
            return [self.dir]
        return ["%s %s" % x for x in self.containers.items()]

    def load(self, which="docker"):
        with mock.patch.object(self.m.shutil, "which", lambda *_, **kw: which), \
                mock.patch.object(self.m.Cleaner, "docker_lines", lambda _, *args: self.docker(*args)):
            return self.agent.op_load({})

    def test_measured_values(self):
        got = self.load()
        disk = os.statvfs(self.dir)
        self.assertAlmostEqual(got.pop("disk_free"), disk.f_bavail / disk.f_blocks, 1)
        self.assertEqual(got, {"cpus": 8, "memory": 16000, "busy_cpus": 3, "own_cpus": 1, "memory_free": 8000,
                               "own_memory": 400, "io_pressure": 12.5})

    def own(self, **containers):
        """(cores, MB) that count as the balancer's, without the two containers of the other tests."""
        self.containers = containers
        self.tick(0)
        got = self.load()
        return got["own_cpus"], got["own_memory"]

    def test_programs_a_job_runs_itself(self):
        self.processes = {10: dict(job="a1", cores=0.5), 11: dict(command="make ci", cores=2),
                          # These count with their container and their build step, if at all.
                          12: dict(job="a1", cores=1, group="/system.slice/docker-aa.scope"),
                          13: dict(job="a1", cores=1, group="/system.slice/system.slice:docker:s1")}
        self.assertEqual(self.own(), (0.5, 20))

    def while_measuring(self, change):
        """Cores that count as the balancer's when this happens in the middle."""
        real = self.tick

        def tick(seconds):
            if seconds:
                change()
            real(seconds)
        with mock.patch.object(self.m.time, "sleep", tick):
            return self.own()[0]

    def end(self, *pids):
        for pid in pids:
            del self.processes[pid]
            shutil.rmtree(self.m.PROC + "/%d" % pid)

    def test_program_and_its_parent_end_while_measuring(self):
        self.clock = 100
        self.processes = {10: dict(job="a1"), 11: dict(job="a1", parent=10), 12: dict(job="a1", cores=1, parent=11)}

        def change():
            self.end(11, 12)
            self.processes[10]["children"] = 10100
        self.assertEqual(self.while_measuring(change), 0.5)

    def test_programs_that_hide_their_environment(self):
        """Zombies, programs of another user, and those started without one: known by their parent."""
        for how in (dict(state="Z"), dict(hidden=True), dict()):
            self.clock = 100
            self.processes = {10: dict(job="a1"), 11: dict(cores=1, parent=10, **how), 12: dict(cores=1, parent=11, **how)}
            if how.get("state") == "Z":
                self.processes[11]["cores"] = self.processes[12]["cores"] = 0
                self.processes[11]["children"], self.processes[12]["children"] = 5000, 5000

            def change():
                self.end(11, 12)
                self.processes[10]["children"] = 10000 if how.get("state") == "Z" else 20100
            self.assertEqual(self.while_measuring(change), 0 if how.get("state") == "Z" else 0.5, how)

    def test_parents_that_go_round_in_a_circle(self):
        """Numbers are used again while the list is read, so it may not fit together."""
        self.processes = {10: dict(job="a1", cores=0.5, parent=11), 11: dict(parent=12), 12: dict(parent=11), 13: dict(parent=12)}
        self.assertEqual(self.own()[0], 0.5)

    def test_never_more_than_the_host_did(self):
        self.processes = {10: dict(job="a1", cores=50)}
        self.assertEqual(self.own()[0], 3)

    def test_program_that_ends_while_measuring(self):
        """Its whole time goes to its parent then, not only what it used in these seconds."""
        self.clock = 100
        self.processes = {10: dict(job="a1"), 11: dict(job="a1", cores=1, parent=10), 12: dict(job="a1", cores=1, parent=7)}
        real = self.tick

        def tick(seconds):
            if seconds:
                for pid in (11, 12):
                    del self.processes[pid]
                    shutil.rmtree(self.m.PROC + "/%d" % pid)
                self.processes[10]["children"] = 10100  # number 11 ran for one more second
            real(seconds)
        with mock.patch.object(self.m.time, "sleep", tick):
            self.assertEqual(self.own()[0], 0.5)

    def test_image_builds_of_jobs(self):
        """Docker's builder works for everybody, so its work is a job's only if nobody else is building."""
        self.steps = {"s1": 0.5}
        ours = dict(job="a1", command="/usr/bin/docker build .")
        for others, count in (([], 1), (["docker run --name build x", "docker ps", "vim docker build"], 1),
                              (["docker build ."], 0), (["docker --debug buildx build ."], 0), (["docker image build ."], 0),
                              (["docker-buildx buildx bake"], 0), (["/usr/bin/docker compose -f x build"], 0),
                              (["docker compose up --build"], 0), (["docker-compose up"], 0), (["sudo docker build ."], 0),
                              (["docker builder build ."], 0), (["docker system dial-stdio"], 0)):
            self.processes = {10: ours, **{20 + n: dict(command=c) for n, c in enumerate(others)}}
            self.assertEqual(self.own(), (0.5 * count, 20 + 50 * count), others)
            shutil.rmtree(self.m.PROC + "/20", ignore_errors=True)
            shutil.rmtree(self.m.PROC + "/21", ignore_errors=True)
            shutil.rmtree(self.m.PROC + "/22", ignore_errors=True)
        self.processes = {10: dict(job="a1")}  # it builds nothing, so someone else does, whom we do not see
        self.assertEqual(self.own(), (0, 20))

    def test_builder_in_a_container(self):
        self.processes = {10: dict(job="a1", command="docker buildx build .")}
        self.assertEqual(self.own(bb="   buildx_buildkit_mine0", cc="   my_buildx_buildkit_0"), (0.5, 220))

    def test_build_step_that_starts_while_measuring(self):
        self.processes = {10: dict(job="a1", command="docker build .")}
        real = self.tick

        def tick(seconds):
            if seconds:
                self.steps = {"new": 0.25}
            real(seconds)
        with mock.patch.object(self.m.time, "sleep", tick):
            self.assertEqual(self.own()[0], 0.25)

    def test_someone_else_starts_to_build_while_measuring(self):
        self.processes, self.steps = {10: dict(job="a1", command="docker build .")}, {"s1": 0.5}
        real = self.tick

        def tick(seconds):
            if seconds:
                self.processes[20] = dict(command="docker build .")
            real(seconds)
        with mock.patch.object(self.m.time, "sleep", tick):
            self.assertEqual(self.own()[0], 0)

    def test_someone_else_stops_building_while_measuring(self):
        self.processes, self.steps = {10: dict(job="a1", command="docker build ."), 20: dict(command="docker build .")}, {"s1": 0.5}
        self.assertEqual(self.while_measuring(lambda: self.end(20)), 0)

    def test_own_containers_without_limits_get_the_jobs(self):
        """Compose services and image builds do not get them from the wrapper."""
        for attempt in ("a1", "a2"):
            write(self.agent.job(attempt), "spec.json", '{"cpus": 1.5, "memory_mb": 700}')
        for name, cpus, memory in (("aa", "max 100000", "max"), ("bb", "50000 100000", "max"),
                                   ("cc", "max 100000", "max"), ("dd", "max 100000", "max"), ("ee", "max 100000", "max")):
            group = "system.slice/docker-%s.scope" % name
            write(self.m.CGROUPS, group + "/cpu.max", cpus + "\n")
            write(self.m.CGROUPS, group + "/memory.max", memory + "\n")
        memory = ("--memory", "700m", "--memory-swap", "1400m")
        for project in ("cib-a2", "cib-a2-dev-check"):
            self.containers["bb"], self.asked = " %s 1 n2" % project, []
            self.load()
            self.assertEqual([a for a in self.asked if a[0] == "update"],
                             [("update", "--cpus", "1.5", *memory, "aa"), ("update", *memory, "bb")], project)

    def test_trouble_with_limits_does_not_stop_the_measuring(self):
        write(self.agent.job("a1"), "spec.json", '{"attempt": "a1"}')  # cancelled before it was launched
        write(self.agent.job("a2"), "spec.json", '{"cpus": 1, "memory_mb": 1}')
        for name in ("aa", "bb"):
            write(self.m.CGROUPS, "system.slice/docker-%s.scope/cpu.max" % name, "max 100000")
            write(self.m.CGROUPS, "system.slice/docker-%s.scope/memory.max" % name, "max")
        real = self.docker

        def docker(*args):
            if args[0] == "update":
                self.failed = True
                raise OSError("it has just ended")
            return real(*args)
        with mock.patch.object(self, "docker", docker):
            self.assertEqual(self.load()["cpus"], 8)
        self.assertTrue(self.failed)

    def test_container_that_ends_while_measuring(self):
        real = self.tick

        def tick(seconds):
            shutil.rmtree(self.m.CGROUPS + "/system.slice/docker-aa.scope")
            del self.containers["aa"]
            real(seconds)
        with mock.patch.object(self.m.time, "sleep", tick):
            got = self.load()
        self.assertEqual((got["own_cpus"], got["own_memory"]), (0.5, 200))

    def test_fullest_disk_counts(self):
        real = os.statvfs
        full = mock.Mock(f_bavail=1, f_blocks=100)
        for path in (self.dir + "/docker", self.agent.root):
            with mock.patch.object(self.m.os, "statvfs", lambda p: full if p == path else real(self.dir)), \
                    mock.patch.object(self, "docker", lambda *a: [self.dir + "/docker"] if a[0] == "info" else []):
                self.assertEqual(self.load()["disk_free"], 0.01, path)

    def test_docker_that_does_not_answer_is_no_load(self):
        for error in (OSError("x"), subprocess.TimeoutExpired("docker", 60)):
            self.docker_error = error
            with self.assertRaisesRegex(self.m.Refused, "docker"):
                self.load()

    def test_host_without_docker(self):
        self.docker_error = AssertionError("called docker")
        got = self.load(which=None)
        self.assertEqual((got["own_cpus"], got["own_memory"], got["busy_cpus"]), (0, 0, 3))


class RealLoad(Folder):
    def test_this_host(self):
        got = self.local().call("load")
        self.assertEqual(got["cpus"], os.cpu_count())
        self.assertTrue(0 <= got["own_cpus"] and 0 <= got["busy_cpus"] <= got["cpus"] * 1.02, got)  # the kernel counts in ticks
        self.assertTrue(0 < got["memory_free"] < got["memory"] and 0 <= got["disk_free"] <= 1, got)
        self.assertTrue(0 <= got["io_pressure"] <= 100, got)


class WrapperProcess(Folder):
    def docker(self, *args, **env):
        write(self.dir, "bin/docker", "#!/bin/sh\necho real \"$@\"\nexit 7\n", 0o755)
        env = {"PATH": TOP + "/cib/remote:" + self.dir + "/bin:/usr/bin:/bin", "CIB_ATTEMPT": "a1", "CIB_CPUS": "2",
               "CIB_MEMORY_MB": "9", "COMPOSE_PROJECT_NAME": "cib-a1", **env}
        p = subprocess.run(["docker", *args], env=env, capture_output=True, text=True)
        return p.returncode, p.stdout

    def test_runs_the_real_docker_and_keeps_its_exit_code(self):
        self.assertEqual(self.docker("run", "img"), (7, "real run --label cib.attempt=a1 --cpus=2 --memory=9m img\n"))

    def test_refusal_is_an_error_and_runs_nothing(self):
        for args, env in ((("compose", "-p", "x", "up"), {}), (("compose", "up"), {"COMPOSE_PROJECT_NAME": "x"})):
            self.assertEqual(self.docker(*args, **env), (125, ""))

    def test_missing_docker(self):
        self.assertEqual(self.docker("ps", PATH=TOP + "/cib/remote")[0], 127)


class RunScript(unittest.TestCase):
    """The script that runs the tests must never call a bad run good."""

    def outcome(self, body, limit=60):
        with tempfile.TemporaryDirectory() as d:
            if body is not None:
                write(d, "test_x.py", "import os, time, unittest\n" + body)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                good = run.run_all(d, 2, limit)
            return good, out.getvalue().strip().split("\n")[-1], out.getvalue()

    def test_outcomes(self):
        case = "class T(unittest.TestCase):\n    def test_a(self):\n        %s\n    def test_b(self): pass\n"
        for text, good, summary in (
                ("pass", True, "2 tests: 2 ok, 0 FAILED, 0 skipped"),
                ("self.skipTest('x')", True, "2 tests: 1 ok, 0 FAILED, 1 skipped"),
                ("self.fail()", False, "2 tests: 1 ok, 1 FAILED, 0 skipped"),
                ("os._exit(0)", False, "2 tests: 1 ok, 1 FAILED, 0 skipped"),
                ("os.kill(os.getpid(), 9)", False, "2 tests: 1 ok, 1 FAILED, 0 skipped"),
                ("raise SystemExit(0)", False, "2 tests: 1 ok, 1 FAILED, 0 skipped")):
            got = self.outcome(case % text)
            self.assertEqual((got[0], got[1].startswith(summary)), (good, True), got[2])

    def test_exit_code(self):
        for body, code in (("pass", 0), ("self.fail()", 1)):
            with tempfile.TemporaryDirectory() as d:
                shutil.copy(TESTS + "/run.py", d)
                write(d, "test_x.py", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): %s\n" % body)
                p = subprocess.run([sys.executable, "-B", d + "/run.py"], capture_output=True, text=True)
            self.assertEqual(p.returncode, code, p.stdout + p.stderr)

    def test_nothing_to_run_and_broken_files_are_failures(self):
        self.assertFalse(self.outcome(None)[0])
        self.assertFalse(self.outcome("class T(unittest.TestCase): pass\n")[0])
        self.assertFalse(self.outcome("import no_such_module\n")[0])

    def test_slow_test_fails_but_still_cleans_up(self):
        with tempfile.TemporaryDirectory() as d:
            good = self.outcome("class T(unittest.TestCase):\n    def test_a(self):\n"
                                "        self.addCleanup(open(%r, 'w').close)\n        self.addCleanup(open, %r, 'w')\n"
                                "        time.sleep(60)\n" % (d + "/x", d + "/cleaned"), limit=3)[0]
            self.assertEqual((good, os.path.exists(d + "/cleaned")), (False, True))


if __name__ == "__main__":
    unittest.main()
