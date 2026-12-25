"""Runs against a real builder: CIB_TEST_HOST=<ssh alias> (default: local).

Everything lives in a throwaway root folder on the builder, removed at the end.
Docker tests need CIB_TEST_IMAGE, an image already on the builder with a shell.
"""
import importlib.machinery
import importlib.util
import json
import os
import resource
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cib.builder import SSH, Builder, BuilderError, ConnectionLost, PushFailed, new_attempt, retry, workspace_key  # noqa: E402
from cib.snapshot import Snapshot, SnapshotError  # noqa: E402

HOST = os.environ.get("CIB_TEST_HOST", "local")
IMAGE = os.environ.get("CIB_TEST_IMAGE")
GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def load_agent():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../cib/remote/agent.py")
    spec = importlib.util.spec_from_file_location("agent", path)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    return agent


def markable_attempt():
    """An attempt whose processes can be marked with its number, also when the tests run as a job themselves.

    That job has marked them with its own number, and a program can only lower it.
    """
    agent = load_agent()
    most = resource.getrlimit(agent.RLIMIT_LOCKS)[1]
    while True:
        attempt = new_attempt()
        if most == resource.RLIM_INFINITY or int(agent.attempt_number(attempt)) <= most:
            return attempt


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT}, check=True,
                          capture_output=True, text=True).stdout.strip()


def write(root, name, text, mode=None):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    if mode:
        os.chmod(path, mode)
    return path


class Flaky(Builder):
    """Does the action, then loses the reply, as a dropped connection would."""
    drop = ()

    def call(self, op, **kw):
        reply = super().call(op, **kw)
        if op in self.drop:
            self.drop = tuple(x for x in self.drop if x != op)
            raise ConnectionLost("test: reply to %s lost" % op)
        return reply


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = ".cib-test-" + new_attempt()
        cls.b = Builder(HOST, cls.root)
        cls.attempts = []
        cls.b.deploy()

    @classmethod
    def tearDownClass(cls):
        for a in cls.attempts:  # a failed test must not leave its job running
            if cls.b.status(a)["state"] in ("running", "lost"):
                cls.b.cancel(a)
                cls.b.wait(a, 400, 0.5)
        done = cls.b.shell("chmod -R u+w '%s'; rm -rf -- '%s'" % (cls.root, cls.root), timeout=400)
        assert done.returncode == 0, done.stderr

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name

    def attempt(self):
        """A new attempt that is stopped at the end, whatever happens."""
        a = markable_attempt()
        self.attempts.append(a)
        return a

    def repo(self, name="proj"):
        path = os.path.join(self.dir, name)
        os.makedirs(path)
        git(path, "init", "-q", "-b", "main")
        write(path, ".gitignore", "out/\n")
        write(path, "a.txt", "one\n")
        git(path, "add", "-A")
        git(path, "commit", "-qm", "first")
        return path

    def take(self, repo):
        with Snapshot(repo):
            pass

    def start(self, repo, command, b=None, attempt=None, timeout=600, commit=None, fresh=False, job="ci"):
        b, attempt = b or self.b, attempt or self.attempt()
        with Snapshot(repo, commit=commit) as s:
            who = retry(lambda: b.prepare(attempt, "proj", s, fresh, job), pause=0.1)
            retry(lambda: b.launch(who, s, command, 1, 256, timeout), pause=0.1)
        return attempt

    def run_job(self, repo, command, **kw):
        a = self.start(repo, command, **kw)
        state = self.b.wait(a, 400, poll=0.3)
        return state, self.b.log(a).decode()

    def until(self, check, seconds=180):
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return
            time.sleep(0.3)
        self.fail("condition not reached")

    def sh(self, command):
        return self.b.shell(command, timeout=400).stdout.decode().strip()


class Snapshots(Case):
    def test_job_sees_the_same_git_state(self):
        r = self.repo()
        write(r, "gone.txt", "x")
        write(r, "staged.txt", "x")
        git(r, "add", "-A")
        git(r, "commit", "-qm", "second")
        git(r, "tag", "v1")
        git(r, "update-ref", "refs/remotes/origin/main", "HEAD~1")
        write(r, "a.txt", "changed\n")
        write(r, "staged.txt", "staged")
        git(r, "add", "staged.txt")
        os.unlink(r + "/gone.txt")
        write(r, "new dir/ünï $x.sh", "#!/bin/sh\necho hi\n", 0o755)
        os.symlink("a.txt", r + "/link")
        write(r, "out/ignored", "no")
        probe = ("git status --porcelain=v1; git rev-parse HEAD origin/main v1; git symbolic-ref HEAD; "
                 "git diff HEAD | sha256sum; ls -A; './new dir/ünï $x.sh'; readlink link; git rev-list --count HEAD")
        local = subprocess.run(["bash", "-c", probe], cwd=r, capture_output=True, text=True,
                               env={**os.environ, **GIT, "LC_ALL": "C.UTF-8"}).stdout
        state, log = self.run_job(r, probe)
        self.assertEqual(state["state"], "passed", log)
        self.assertEqual(log, local.replace("out\n", ""))

    def test_the_repository_is_not_touched(self):
        r = self.repo()
        write(r, "new.txt", "n")
        look = lambda: subprocess.run("find . -path ./.git/objects -prune -o -printf '%p %T@ %s\n' | sort; find .git/objects -type f | sort | xargs sha256sum", shell=True, cwd=r,
                                      capture_output=True).stdout
        before = look()
        with Snapshot(r) as s:
            self.assertEqual(s.new_files, ["new.txt"])
        self.assertEqual(look(), before)

    def test_worktree_detached_head_and_exact_commit(self):
        r = self.repo()
        first = git(r, "rev-parse", "HEAD")
        git(r, "branch", "x")
        git(r, "commit", "-q", "--allow-empty", "-m", "second")
        w = os.path.join(self.dir, "wt")
        git(r, "worktree", "add", "-q", "--detach", w, first)
        state, log = self.run_job(w, "git rev-parse HEAD; git symbolic-ref -q HEAD || echo detached")
        self.assertEqual(log.split(), [first, "detached"])
        write(r, "a.txt", "uncommitted")
        state, log = self.run_job(r, "git rev-parse HEAD; cat a.txt; git status --porcelain", commit=first)
        self.assertEqual(log.split(), [first, "one"])

    def test_renamed_branch_that_blocks_another(self):
        r = self.repo()
        git(r, "branch", "x")
        self.assertEqual(self.run_job(r, "true")[0]["state"], "passed")
        git(r, "branch", "-D", "x")
        git(r, "branch", "x/y")
        self.assertIn("refs/heads/x/y", self.run_job(r, "git for-each-ref")[1])

    def test_secrets_are_refused_and_credentials_removed(self):
        r = self.repo()
        git(r, "remote", "add", "origin", "https://user:hunter2@example.invalid/x.git?t=hunter2")
        write(r, ".env.example", "ok")
        with Snapshot(r) as s:
            self.assertEqual(s.remotes, {"origin": "https://example.invalid/x.git"})
        write(r, "conf/.env", "SECRET=1")
        with self.assertRaisesRegex(SnapshotError, "conf/.env"):
            self.take(r)
        with Snapshot(r, allow=["conf/.env"]):
            pass

    def test_nested_repository_is_skipped_with_a_note(self):
        r = self.repo()
        self.repo("proj/nested")
        with Snapshot(r) as s:
            self.assertEqual(len(s.warnings), 1)
            self.assertEqual(s.tree, git(r, "rev-parse", "HEAD^{tree}"))


    def test_staged_secret_is_refused(self):
        r = self.repo()
        write(r, ".env", "SECRET=1")
        git(r, "add", ".env")
        os.unlink(r + "/.env")
        with self.assertRaisesRegex(SnapshotError, ".env"):
            self.take(r)

    def test_assume_unchanged_edits_are_sent(self):
        r = self.repo()
        git(r, "update-index", "--assume-unchanged", "a.txt")
        write(r, "a.txt", "edited\n")
        self.assertEqual(self.run_job(r, "cat a.txt")[1], "edited\n")

    def test_split_index_leaves_no_file_behind(self):
        r = self.repo()
        for n in range(50):
            write(r, "f%d" % n, str(n))
        git(r, "add", "-A")
        git(r, "commit", "-qm", "many")
        git(r, "config", "core.splitIndex", "true")
        git(r, "config", "splitIndex.maxPercentChange", "0")
        git(r, "update-index", "--split-index")
        write(r, "a.txt", "edited")
        before = sorted(os.listdir(r + "/.git"))
        with Snapshot(r):
            pass
        self.assertEqual(sorted(os.listdir(r + "/.git")), before)

    def test_filters_are_refused(self):
        r = self.repo()
        write(r, ".gitattributes", "*.bin filter=lfs\n")
        write(r, "x.bin", "x")
        with self.assertRaisesRegex(SnapshotError, "x.bin"):
            self.take(r)


class Workspaces(Case):
    # Rebuilds only when a source is newer than the output, as make and Cargo do.
    MAKE = "printf 'out/x: a.txt b.txt\\n\\tmkdir -p out; cat a.txt b.txt > out/x; echo built\\n' | make -sf - && cat out/x"

    def test_switching_trees_never_uses_stale_output(self):
        r = self.repo()
        write(r, "b.txt", "same\n")
        for text in ("tree A\n", "tree B\n", "tree A\n"):
            p = write(r, "a.txt", text)
            os.utime(p, (1e9, 1e9))  # older than any build output
            state, log = self.run_job(r, self.MAKE)
            self.assertEqual(log, "built\n" + text + "same\n")
        self.assertEqual(self.run_job(r, self.MAKE)[1], "tree A\nsame\n")  # nothing changed: output reused

    def test_a_job_cannot_affect_the_next_one(self):
        r = self.repo()
        self.run_job(r, "echo bad > a.txt; echo x > stray; mkdir -p d/e; git init -q d/e; git config core.bare true; "
                        "mkdir -p .git/hooks; printf '#!/bin/sh\\nexit 1' > .git/hooks/pre-receive; "
                        "chmod +x .git/hooks/pre-receive; mkdir out; echo keep > out/x")
        state, log = self.run_job(r, "cat a.txt; ls; cat out/x; git status --porcelain")
        self.assertEqual(log, "one\na.txt\nout\nkeep\n")
        self.assertEqual(self.run_job(r, "ls", fresh=True)[1], "a.txt\n")

    def test_read_only_folders_do_not_block_the_workspace(self):
        r = self.repo()
        make = "mkdir -p %s && touch %s/f && chmod 555 %s"
        self.run_job(r, make % (("out/mod",) * 3))
        self.assertEqual(self.run_job(r, "ls out")[1], "mod\n")  # build output is kept
        self.assertEqual(self.run_job(r, "ls", fresh=True)[1], "a.txt\n")
        write(r, "d/f", "tracked")
        self.run_job(r, "chmod 555 d .git")
        os.unlink(r + "/d/f")
        self.run_job(r, make % (("stray",) * 3))
        self.assertEqual(self.run_job(r, "ls")[1], "a.txt\n")

    def test_lost_connections_keep_build_output(self):
        r = self.repo()
        self.run_job(r, "mkdir out; echo keep > out/x")
        f = Flaky(HOST, self.root)
        f.drop = ("prepare", "checkout")
        push, failed = f.push, []

        def flaky_push(*args):
            if not failed:
                failed.append(1)
                raise PushFailed("test")
            return push(*args)
        f.push = flaky_push
        a = self.start(r, "cat out/x", b=f)
        self.b.wait(a, 400, 0.3)
        self.assertEqual((self.b.log(a), f.drop, failed), (b"keep\n", (), [1]))

    def test_two_checkouts_do_not_share(self):
        self.assertEqual(len({workspace_key(*k) for k in (("p", "/a", "x"), ("p", "/b", "x"), ("p", "/a", "y"), ("p", "/a", "x"))}), 3)

    def test_two_jobs_of_a_checkout_run_side_by_side(self):
        r = self.repo()
        wait = "mkdir -p out; echo $CIB_ATTEMPT > out/mine; for n in $(seq 600); do [ -e go ] && break; sleep 0.1; done; cat out/mine"
        a, b = (self.start(r, wait, job=name) for name in ("one", "two"))
        self.until(lambda: all(self.b.status(x)["state"] == "running" for x in (a, b)))
        self.sh("for d in %s/ws/*/src/proj; do touch $d/go; done" % self.root)
        for x in (a, b):
            self.assertEqual((self.b.wait(x, 400, 0.3)["state"], self.b.log(x)), ("passed", x.encode() + b"\n"))

    def test_held_workspace_is_refused(self):
        r = self.repo()
        a = self.start(r, "sleep 30")
        with self.assertRaises(BuilderError) as e:
            self.start(r, "true")
        self.assertEqual(e.exception.code, "busy")
        self.b.cancel(a)
        self.assertEqual(self.b.wait(a, 400, 0.3)["state"], "cancelled")
        self.assertEqual(self.run_job(r, "true")[0]["state"], "passed")


    def test_late_checkout_cannot_change_a_running_job(self):
        r = self.repo()
        a = self.attempt()
        with Snapshot(r) as s:
            who = self.b.prepare(a, "proj", s, True)
            self.b.launch(who, s, "mkdir out; echo x > out/x; sleep 5; cat out/x", 1, 256, 30)
            with self.assertRaises(BuilderError) as e:
                self.b.checkout(who, s, True)
            self.assertEqual(e.exception.code, "exists")
        self.assertEqual(self.b.wait(a, 400, 0.3)["state"], "passed")

    def test_old_attempt_cannot_write_into_the_next_one(self):
        r = self.repo()
        old, new = self.attempt(), self.attempt()
        with Snapshot(r) as s:
            who = self.b.prepare(old, "proj", s)
            self.b.cancel(old)
            self.b.prepare(new, "proj", s)  # a cancelled attempt does not block the workspace
            with self.assertRaises(BuilderError) as e:
                self.b.checkout(who, s)
            self.assertEqual(e.exception.code, "busy")
            self.assertEqual(self.b.launch(who, s, "true", 1, 256, 9)["state"], "cancelled")
            self.b.cancel(new)

    def waits_for_lock(self, repo, step):
        """True when the step ends only after someone else's lock is released."""
        lock = "%s/ws/%s/lock" % (self.root, workspace_key("proj", repo))
        released = []
        holder = threading.Thread(target=lambda: (self.b.shell("flock %s sleep 5" % lock), released.append(time.time())))
        holder.start()
        self.until(lambda: self.b.shell("flock -n %s true" % lock).returncode)
        step()
        done = time.time()
        holder.join()
        return done > released[0]

    def test_workspace_steps_wait_for_each_other(self):
        r = self.repo()
        self.run_job(r, "true")
        with Snapshot(r) as s:
            a = self.attempt()
            who = self.b.who(a, "proj", s)
            prepare = lambda: self.b.call("prepare", remotes={}, **who)["path"]
            self.assertTrue(self.waits_for_lock(r, prepare), "prepare")
            self.b.push(a, s, prepare())
            self.assertTrue(self.waits_for_lock(r, lambda: self.b.checkout(who, s)), "checkout")
            self.assertTrue(self.waits_for_lock(r, lambda: self.b.launch(who, s, "true", 1, 256, 60)), "launch")
            self.b.wait(a, 400, 0.3)
            a = self.attempt()
            who = self.b.prepare(a, "proj", s)
            self.assertTrue(self.waits_for_lock(r, lambda: self.b.call("release", **who)), "release")

    def test_only_the_owner_may_change_a_workspace(self):
        r = self.repo()
        a, stranger = self.attempt(), self.attempt()
        with Snapshot(r) as s:
            who = self.b.prepare(a, "proj", s)
            other = self.b.who(stranger, "proj", s)
            for action in (lambda: self.b.checkout(other, s), lambda: self.b.launch(other, s, "true", 1, 256, 60),
                           lambda: self.b.prepare(stranger, "proj", s)):
                with self.assertRaises(BuilderError) as e:
                    action()
                self.assertEqual(e.exception.code, "busy")
            self.b.call("release", **other)  # not theirs, so nothing happens
            self.assertEqual(self.b.launch(who, s, "true", 1, 256, 60)["state"], "running")

    def test_result_is_kept_when_the_workspace_is_busy(self):
        r = self.repo()
        a = self.start(r, "while [ ! -e out/go ]; do sleep 0.1; done")
        base = "%s/ws/%s" % (self.root, workspace_key("proj", r))
        stop = base + "/src/proj/out/stop"
        holder = threading.Thread(target=self.b.shell, args=(
            "mkdir -p %s/src/proj/out; flock %s/lock sh -c 'while [ ! -e %s ]; do sleep 0.1; done'" % (base, base, stop),))
        holder.start()
        self.until(lambda: self.b.shell("flock -n %s/lock true" % base).returncode)
        self.b.shell("touch %s/src/proj/out/go" % base)
        try:
            state = self.b.wait(a, 60, 0.3)
        finally:
            self.b.shell("touch " + stop)
            holder.join()
        self.assertEqual(state["state"], "passed")

    def test_damaged_repository_is_repaired(self):
        r = self.repo()
        for n in range(3):
            git(r, "commit", "-q", "--allow-empty", "-m", str(n))
        count = "git status; git rev-list --count HEAD; git fsck 2>&1 | grep -c missing"
        want = "On branch main\nnothing to commit, working tree clean\n4\n0\n"
        self.assertEqual(self.run_job(r, count)[1], want)
        for damage in ("echo garbage > .git/refs/heads/main", "git rev-parse HEAD > .git/MERGE_HEAD",
                       "rm -rf .git/objects/??", "rm -rf .git", "rm -rf .git; echo x > .git",
                       "for f in .git/objects/??/*; do chmod u+w $f; echo garbage > $f; done",
                       "git rev-parse HEAD > .git/shallow; mkdir -p .git/objects/info; echo /nowhere > .git/objects/info/alternates"):
            self.run_job(r, damage)
            git(r, "commit", "-q", "--allow-empty", "-m", damage)
            want = want.replace(want.split("\n")[2], str(int(want.split("\n")[2]) + 1), 1)
            self.assertEqual(self.run_job(r, count)[1], want, damage)

    def test_history_is_complete_after_a_shallow_checkout(self):
        full = self.repo("full")
        for n in range(3):
            git(full, "commit", "-q", "--allow-empty", "-m", str(n))
        git(full, "branch", "side", "HEAD~1")
        git(full, "tag", "-a", "v1", "-m", "v1")
        r = os.path.join(self.dir, "shallow")
        # History is cut off in two places, and every kind of object is sent: git once failed on that.
        git(self.dir, "clone", "-q", "--depth", "1", "--no-single-branch", "file://" + full, r)
        write(r, "a.txt", "staged\n")
        git(r, "add", "a.txt")
        write(r, "a.txt", "not staged\n")
        look = "git rev-list --count HEAD; git rev-list --count origin/side; git cat-file -t v1; git show :a.txt; cat a.txt"
        for _ in range(2):  # the second time, the builder already has the objects
            self.assertEqual(self.run_job(r, look)[1], "1\n1\ntag\nstaged\nnot staged\n")
        git(r, "fetch", "-q", "--unshallow")
        self.assertEqual(self.run_job(r, look)[1], "4\n3\ntag\nstaged\nnot staged\n")

    def test_history_is_not_sent_again(self):
        r = self.repo()
        with open(r + "/big", "wb") as f:
            f.write(os.urandom(3 << 20))
        git(r, "add", "-A")
        git(r, "commit", "-qm", "big")
        self.run_job(r, "true")
        size = lambda: int(self.sh("du -sk %s/ws/%s/src/proj/.git/objects" % (self.root, workspace_key("proj", r))).split()[0])
        before = size()
        write(r, "a.txt", "small change")
        self.run_job(r, "true")
        self.assertLess(size() - before, 1000)

    def test_git_leftovers_do_not_reach_the_next_job(self):
        r = self.repo()
        git(r, "branch", "old")
        git(r, "remote", "add", "origin", "git@example.invalid:x.git")
        self.run_job(r, "git pack-refs --all; touch stray.py .git/packed-refs.lock .git/config.lock .git/index.lock; "
                        "mkdir -p .git/info; echo stray.py > .git/info/exclude")
        git(r, "branch", "-D", "old")
        state, log = self.run_job(r, "ls; git for-each-ref --format='%(refname)'")
        self.assertEqual(log, "a.txt\nrefs/heads/main\n")

    def test_changed_attributes_rewrite_unchanged_files(self):
        r = self.repo()
        self.assertEqual(self.run_job(r, "wc -c < a.txt")[1], "4\n")
        write(r, ".gitattributes", "*.txt text eol=crlf\n")
        self.assertEqual(self.run_job(r, "wc -c < a.txt")[1], "5\n")
        write(r, "ü/b.txt", "one\n")
        self.assertEqual(self.run_job(r, "wc -c < ü/b.txt")[1], "5\n")
        write(r, "ü/.gitattributes", "*.txt text eol=lf\n")
        self.assertEqual(self.run_job(r, "wc -c < ü/b.txt")[1], "4\n")

    def test_unfinished_cleanup_can_be_repeated(self):
        r = self.repo()
        a = self.start(r, "true")
        self.b.wait(a, 400, 0.3)
        base = "%s/ws/%s" % (self.root, workspace_key("proj", r))
        self.b.shell("cd %s/jobs/%s && sed -i 's/\"clean\": true/\"clean\": false/' result.json; printf '\"%s\"' > ~/%s/owner"
                     % (self.root, a, a, base))
        with self.assertRaises(BuilderError) as e:
            self.start(r, "true")
        self.assertEqual(e.exception.code, "busy")
        state = self.b.cancel(a)
        self.assertEqual((state["state"], state["clean"]), ("passed", True))
        self.assertEqual(self.run_job(r, "true")[0]["state"], "passed")


class Jobs(Case):
    def test_results(self):
        r = self.repo()
        state, log = self.run_job(r, "echo out; echo err >&2; exit 7")
        self.assertEqual((state["state"], state["exit_code"], log), ("failed", 7, "out\nerr\n"))
        self.assertEqual(self.run_job(r, "kill -9 $$")[0]["state"], "failed")
        self.assertEqual(self.run_job(r, "sleep 30", timeout=1)[0]["state"], "timeout")
        self.assertEqual(self.b.status("never-seen")["state"], "unknown")

    def test_lost_replies_never_run_a_job_twice(self):
        r = self.repo()
        f = Flaky(HOST, self.root)
        f.drop = ("prepare", "checkout", "launch")
        a = self.start(r, "echo ran; sleep 1", b=f)
        self.assertEqual(f.drop, ())
        self.assertEqual(self.b.wait(a, 400, 0.3)["state"], "passed")
        self.assertEqual(self.b.log(a), b"ran\n")

    def test_simultaneous_launches_start_one_run(self):
        r = self.repo()
        a, replies = self.attempt(), []
        with Snapshot(r) as s:
            who = self.b.prepare(a, "proj", s)
            go = lambda: replies.append(self.b.launch(who, s, "echo ran; sleep 1", 1, 256, 30))
            threads = [threading.Thread(target=go) for _ in range(5)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(sorted(x["already"] for x in replies), [False] + [True] * 4)
        self.b.wait(a, 400, 0.3)
        self.assertEqual(self.b.log(a), b"ran\n")

    def test_cancel_before_launch_prevents_it(self):
        r = self.repo()
        a = self.attempt()
        with Snapshot(r) as s:
            who = self.b.prepare(a, "proj", s)
            self.assertEqual(self.b.cancel(a)["state"], "cancelled")
            self.assertEqual(self.b.launch(who, s, "echo ran", 1, 256, 30)["state"], "cancelled")
        self.assertEqual(self.b.log(a), b"")
        self.b.call("release", attempt=a, project="proj", workspace=who["workspace"])

    def test_cancel_stops_detached_and_stubborn_processes_only(self):
        r = self.repo()
        mark = "300.%09d" % (time.time_ns() % 10**9)
        other = mark + "8"
        self.b.shell("setsid sleep %s >/dev/null 2>&1 </dev/null & " % other)
        self.addCleanup(self.b.shell, "pkill -xf 'sleep %s'" % other)
        a = self.start(r, "trap '' TERM; (setsid env -i sleep %s &) ; (setsid sleep %s &); echo up; while :; do sleep 1; done"
                       % (mark, mark))
        self.until(lambda: self.sh("pgrep -cxf 'sleep %s'" % mark) == "2")
        self.b.cancel(a)
        state = self.b.wait(a, 400, 0.3)
        self.assertEqual((state["state"], state["clean"]), ("cancelled", True))
        self.assertEqual(self.sh("pgrep -cxf 'sleep %s'" % mark), "0")
        self.assertEqual(self.sh("pgrep -cxf 'sleep %s'" % other), "1")

    def test_leftover_processes_are_stopped_and_reported(self):
        state, _ = self.run_job(self.repo(), "(setsid sleep 300 &); true")
        self.assertEqual((state["state"], state["leftovers"]), ("passed", ["1 process(es)"]))

    def test_dead_supervisor_is_lost_then_cleaned(self):
        r = self.repo()
        mark = "300.%09d7" % (time.time_ns() % 10**9)
        a = self.start(r, "(env -i setsid sleep %s &); echo up; sleep 300" % mark)  # hides from a search by environment
        find = ("for p in $(pgrep -u $(id -u) python3); do for f in /proc/$p/fd/*; do "
                "case $(readlink $f 2>/dev/null) in */%s/lock) echo $p;; esac; done; done" % a)
        # While the job starts, its new process briefly shares the lock.
        self.until(lambda: self.b.log(a) == b"up\n" and self.sh(find).isdigit())
        pid = self.sh(find)
        self.b.shell("kill -9 " + pid)
        self.until(lambda: self.b.status(a)["state"] == "lost")
        with self.assertRaises(BuilderError) as e:
            self.start(r, "true")
        self.assertEqual(e.exception.code, "busy")
        state = self.b.cancel(a)
        self.assertEqual((state["state"], state["clean"]), ("cancelled", True))
        self.assertEqual(self.sh("pgrep -cxf 'sleep %s'" % mark), "0")
        self.assertEqual(self.run_job(r, "true")[0]["state"], "passed")

    def test_stopped_daemons_disappear(self):
        state, _ = self.run_job(self.repo(), "p=$(sh -c 'setsid sleep 60 >/dev/null 2>&1 & echo $!'); kill $p; "
                                "while kill -0 $p 2>/dev/null; do sleep 0.1; done", timeout=40)
        self.assertEqual(state["state"], "passed")

    def test_waiting_has_one_deadline_and_survives_lost_replies(self):
        r = self.repo()
        a = self.start(r, "sleep 2")
        f = Flaky(HOST, self.root)
        f.drop = ("status",)
        self.assertEqual(f.wait(a, 30, 0.3)["state"], "passed")
        f.call = lambda *_, **__: (_ for _ in ()).throw(ConnectionLost("test"))
        start = time.time()
        with self.assertRaises(ConnectionLost):
            f.wait(a, 1, 0.3)
        self.assertLess(time.time() - start, 4)

    def test_slow_push_is_a_lost_connection(self):
        b = Builder(HOST, self.root)
        b.push_limit = 0.001
        with Snapshot(self.repo()) as s:
            a = self.attempt()
            with self.assertRaises(ConnectionLost):
                b.prepare(a, "proj", s)
            b.cancel(a)

    def test_lower_inherited_limit_does_not_stop_jobs(self):
        r = self.repo()
        a = self.attempt()
        b = Builder(HOST, self.root)
        b.deploy()
        shell = b.shell
        b.shell = lambda command, *rest, **kw: shell(
            "exec python3 -c 'import os,resource; resource.setrlimit(10,(1000,1000)); "
            "os.execvp(\"sh\",[\"sh\",\"-c\",\"%s\"])'" % command, *rest, **kw)
        self.start(r, "true", b=b, attempt=a)
        self.assertEqual(self.b.wait(a, 400, 0.3)["state"], "passed")

    @unittest.skipIf(HOST == "local", "needs SSH")
    def test_connection_cut_during_launch(self):
        """Kill the real SSH client at different moments, then try again."""
        def one(delay):
            try:
                r, a = self.repo("proj%d" % (delay * 100)), self.attempt()
                b = Builder(HOST, self.root)
                with Snapshot(r) as s:
                    who = b.prepare(a, "proj", s)
                    job = (who, s, "echo ran; sleep 3; echo done", 1, 256, 60)
                    asked = Builder(HOST, self.root)  # the same request as below, to send by hand
                    asked.call = lambda op, **values: dict(values, op=op, root=self.root)
                    request = asked.launch(*job)
                    p = subprocess.Popen([*SSH, HOST, "exec python3 -I " + b.agent], stdin=subprocess.PIPE,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    p.stdin.write(json.dumps(request).encode())
                    p.stdin.close()
                    if delay:
                        time.sleep(delay)
                    else:  # certainly after the start
                        self.until(lambda: b.status(a)["state"] != "unknown")
                    p.kill()
                    p.wait()
                    second = b.launch(*job)
                state = b.wait(a, 400, 0.5)
                results.append((state["state"], b.log(a), second["already"]))
            except Exception as e:
                results.append((repr(e), b"", False))
        results = []
        for delays in ((0, 0.05, 0.3), (0.5, 0.8, 1.5)):
            threads = [threading.Thread(target=one, args=(d,)) for d in delays]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual([x[:2] for x in results], [("passed", b"ran\ndone\n")] * 6, results)
        self.assertIn(True, [x[2] for x in results])


@unittest.skipUnless(IMAGE, "set CIB_TEST_IMAGE")
class Containers(Case):
    def left(self, a):
        p = self.b.shell("set -e; docker ps -aq --filter label=cib.attempt=%s; docker ps -aq --filter label=com.docker.compose.project=cib-%s;"
                       "docker network ls -q --filter label=com.docker.compose.project=cib-%s;"
                       "docker volume ls -q --filter label=cib.attempt=%s; docker image ls -q --filter 'reference=cib-%s-*'" % ((a,) * 5), timeout=400)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.decode().strip()

    COMPOSE = ("printf 'services:\\n  web:\\n    image: %s\\n    command: sleep 300\\n    network_mode: none\\n' > out.yml; "
               "docker compose -f out.yml up -d; ") % IMAGE

    def test_cancel_removes_every_container_and_no_other(self):
        other = self.sh("docker run -d --rm --pull=never --network none --cpus 0.1 --label cib.test-bystander=1 %s sleep 1200" % IMAGE)
        self.addCleanup(self.b.shell, "docker rm -f " + other)
        a = self.start(self.repo(), self.COMPOSE + "docker volume create; docker run -d --pull=never --network none %s sleep 300;"
                       "echo up; docker run --pull=never --network none %s sleep 300" % (IMAGE, IMAGE))
        self.until(lambda: self.sh("docker ps -q --filter label=cib.attempt=%s | wc -l" % a) == "2")
        self.assertTrue(self.sh("docker ps -q --filter label=com.docker.compose.project=cib-" + a))
        self.b.cancel(a)
        state = self.b.wait(a, 400, 0.5)
        self.assertEqual((state["state"], state["clean"]), ("cancelled", True))
        self.assertEqual(self.left(a), "")
        self.assertEqual(self.sh("docker inspect -f '{{.State.Running}}' " + other), "true")

    def test_container_that_appears_after_the_job_is_removed_later(self):
        r = self.repo()
        a = self.start(r, "true")
        self.b.wait(a, 400, 0.3)
        run = "docker run -d --pull=never --network none --cpus 0.1 --label cib.attempt=%s %s sleep 1200"
        late, foreign = self.sh(run % (a, IMAGE)), self.sh(run % ("not-from-this-root", IMAGE))
        self.addCleanup(self.b.shell, "docker rm -f %s %s" % (late, foreign), timeout=400)
        self.run_job(r, "true")
        self.assertEqual(self.sh("docker ps -aq --no-trunc --filter label=cib.attempt=" + a), "")
        self.assertEqual(self.sh("docker inspect -f '{{.State.Running}}' " + foreign), "true")

    def test_compose_network_volume_and_image_are_removed(self):
        a = self.start(self.repo(), "printf 'FROM %s\\nLABEL cib.test=1\\n' > Dockerfile; "
                       "printf 'services:\\n  web:\\n    build: .\\n    command: sleep 300\\n    volumes: [data:/data]\\n"
                       "volumes:\\n  data:\\n' > compose.yml; docker compose up -d && docker compose ps -q | wc -l; "
                       "docker network ls -q --filter name=$COMPOSE_PROJECT_NAME | wc -l; docker image ls -q \"$COMPOSE_PROJECT_NAME-*\" | wc -l; "
                       "docker volume ls -q --filter name=$COMPOSE_PROJECT_NAME | wc -l" % IMAGE)
        state = self.b.wait(a, 400, 0.5)
        self.assertEqual(self.b.log(a).decode().split("\n")[-5:], ["1", "1", "1", "1", ""], self.b.log(a).decode())
        self.assertTrue(state["clean"])
        self.assertEqual(self.left(a), "")

    def test_second_compose_project_of_a_job(self):
        """It gets the limits as well, goes with the job, and one of another job stays."""
        up = ("printf 'FROM %s\nLABEL cib.test=2\n' > Dockerfile; "
              "printf 'services:\n  web:\n    build: .\n    command: sleep 300\n    volumes: [data:/data]\nvolumes:\n  data:\n' > two.yml; "
              "docker compose -p $COMPOSE_PROJECT_NAME-dev-check -f two.yml up -d; ") % IMAGE
        a, b = self.start(self.repo(), up + "echo up; sleep 300"), self.start(self.repo("other"), up + "echo up; sleep 300")
        self.until(lambda: b"\nup\n" in b"\n" + self.b.log(a) and b"\nup\n" in b"\n" + self.b.log(b))
        self.b.call("load", reply_within=400)
        # containers, networks, volumes and images
        find = ("p=label=com.docker.compose.project=cib-%s-dev-check; docker ps -aq --filter $p; docker network ls -q --filter $p; "
                "docker volume ls -q --filter $p; docker image ls -q 'cib-%s-*'")
        self.assertEqual(self.sh("docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "
                                 "$(docker ps -q --filter label=com.docker.compose.project=cib-%s-dev-check)" % a), "1000000000 %d" % (256 << 20))
        self.b.cancel(a)
        self.assertTrue(self.b.wait(a, 400, 0.5)["clean"])
        self.assertEqual((self.sh(find % (a, a)), len(self.sh(find % (b, b)).split())), ("", 4))
        self.b.cancel(b)
        self.assertTrue(self.b.wait(b, 400, 0.5)["clean"])
        self.assertEqual(self.sh(find % (b, b)), "")

    def test_compose_services_get_the_jobs_limits_and_others_do_not(self):
        # The second one looks like a person running an image that a job's Compose built.
        a = self.start(self.repo(), self.COMPOSE + "sleep 300")
        others = [self.sh("docker run -d --rm --pull=never --network none %s %s sleep 1200" % (label, IMAGE))
                  for label in ("", "--label com.docker.compose.project=cib-" + a)]
        self.addCleanup(self.b.shell, "docker rm -f " + " ".join(others), timeout=400)
        self.until(lambda: self.sh("docker ps -q --filter label=com.docker.compose.container-number --filter "
                                   "label=com.docker.compose.project=cib-" + a))
        self.b.call("load", reply_within=400)
        show = "docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "
        made = "$(docker ps -q --filter label=com.docker.compose.container-number --filter label=com.docker.compose.project=cib-%s)"
        self.assertEqual(self.sh(show + made % a), "1000000000 %d" % (256 << 20))
        self.assertEqual(self.sh(show + " ".join(others)), "0 0\n0 0")
        self.b.cancel(a)
        self.assertTrue(self.b.wait(a, 400, 0.5)["clean"])
        self.assertEqual(self.sh("docker inspect -f '{{.State.Running}}' " + " ".join(others)), "true\ntrue")

    def test_load_tells_own_containers_from_others(self):
        spin = "sh -c 'while :; do :; done'"
        other = self.sh("docker run -d --rm --pull=never --network none --cpus 0.3 %s timeout 1200 %s" % (IMAGE, spin))
        self.addCleanup(self.b.shell, "docker rm -f " + other, timeout=400)
        a = self.start(self.repo(), "docker run --pull=never --network none --cpus 0.5 %s timeout 1200 %s" % (IMAGE, spin))
        find = "docker ps -q --no-trunc --filter label=cib.attempt=" + a
        self.until(lambda: self.sh(find))
        # The builder may run other jobs as well, so the agent gets to see only these two containers and no programs or builds.
        code = """if 1:
            import importlib.util, json, sys
            spec = importlib.util.spec_from_file_location("agent", sys.argv[1])
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            real = m.Cleaner.docker_lines
            m.Cleaner.docker_lines = lambda self, *args: [
                line for line in real(self, *args) if args[0] != "ps" or line.split(" ")[0] in sys.argv[3:]]
            m.job_processes = lambda: ({}, False, False)
            print(json.dumps(m.Agent(sys.argv[2]).op_load({})))"""
        load = json.loads(self.sh("python3 -I -B -c %s %s %s %s $(%s)" % (
            shlex.quote(code), shlex.quote(self.b.agent), shlex.quote(self.root), other, find)))
        self.b.cancel(a)
        self.b.wait(a, 400, 0.5)
        self.assertTrue(0.3 < load["own_cpus"] < 0.7, load)
        self.assertGreaterEqual(load["busy_cpus"], load["own_cpus"])

    def test_load_counts_the_image_build_of_a_job(self):
        r = self.repo()
        write(r, "Dockerfile", "FROM %s\nARG CIB_ATTEMPT\nRUN echo $CIB_ATTEMPT; timeout 100 sh -c 'while :; do :; done'; true\n" % IMAGE)
        a = self.start(r, "docker build -q --network none --build-arg CIB_ATTEMPT --iidfile .id . && docker image rm $(cat .id)")
        # Only build steps may count here, no container or program, for real jobs may run beside this one.
        # Someone else may be building just now. That case has its own tests; here it is left out.
        code = """if 1:
            import importlib.util, json, sys
            spec = importlib.util.spec_from_file_location("agent", sys.argv[1])
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            real = m.job_processes
            m.job_processes = lambda: ({}, real()[1], False)
            lines = m.Cleaner.docker_lines
            m.Cleaner.docker_lines = lambda self, *args: [] if args[0] == "ps" else lines(self, *args)
            print(json.dumps([m.Agent(sys.argv[2]).op_load({}), real()[1], len(m.build_steps())]))"""
        look = lambda: json.loads(self.sh("python3 -I -B -c %s %s %s %s" % (
            shlex.quote(code), shlex.quote(self.b.agent), shlex.quote(self.root), a)))
        self.until(lambda: look()[1:] >= [True, 1] and look()[0]["own_cpus"] > 0.3)
        self.b.cancel(a)
        self.b.wait(a, 400, 0.5)

    def test_late_compose_container_is_removed_later(self):
        r = self.repo()
        a = self.start(r, "true")
        self.b.wait(a, 400, 0.3)
        self.addCleanup(self.b.shell, "docker ps -aq --filter label=com.docker.compose.project=cib-%s | xargs -r docker rm -f" % a,
                        timeout=400)
        self.sh("mkdir -p %s/late && cd %s/late && COMPOSE_PROJECT_NAME=cib-%s; export COMPOSE_PROJECT_NAME; %s true"
                % (self.root, self.root, a, self.COMPOSE))
        find = "docker ps -aq --filter label=com.docker.compose.project=cib-" + a
        self.assertNotEqual(self.sh(find), "")
        self.run_job(r, "true")
        self.assertEqual(self.sh(find), "")

    def test_container_from_a_committed_image_is_not_the_jobs(self):
        r = self.repo()
        image = "cib-test-" + new_attempt()
        self.addCleanup(self.b.shell, "docker rm -f %s; docker rmi %s" % (image, image), timeout=400)
        for make in ("id=$(docker run -d --pull=never --network none %s true)" % IMAGE,
                     self.COMPOSE + "id=$(docker compose -f out.yml ps -q)"):
            state, log = self.run_job(r, make + " && docker commit $id " + image)
            self.assertEqual(state["state"], "passed", log)
            self.sh("docker run -d --name %s --pull=never --network none --cpus 0.1 %s sleep 1200" % (image, image))
            self.run_job(r, "true")
            self.assertEqual(self.sh("docker inspect -f '{{.State.Running}}' " + image), "true", make)
            self.sh("docker rm -f %s; docker rmi %s" % (image, image))

    def test_limits_label_and_exit_code(self):
        a = self.start(self.repo(), "docker run --pull=never --network none -v \"$PWD\":/w:ro -u 12345 %s sh -c 'cat /w/a.txt; "
                       "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max; exit 3'" % IMAGE)
        state = self.b.wait(a, 400, 0.5)
        self.assertEqual(self.b.log(a).decode().split("\n")[:3], ["one", "100000 100000", str(256 << 20)])
        self.assertEqual((state["state"], state["exit_code"]), ("failed", 3))
        self.assertEqual(self.left(a), "")


class SlowDocker(unittest.TestCase):
    """Cleanup against a stand-in Docker service that finishes a request even if its client is gone."""

    DOCKER = """#!/bin/sh
cd %(dir)s
case "$1" in
  run) touch request; while [ ! -e made ]; do sleep 0.1; done; while [ -e box ]; do sleep 0.1; done;;
  ps) [ ! -e box ] || echo box;;
  rm) rm -f box;;
esac
"""
    SERVICE = "cd %(dir)s; while [ ! -e request ]; do sleep 0.1; done; sleep %(delay)s; touch box; touch made; sleep 30"

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        self.agent = load_agent()

    def start(self, delay, before=()):
        attempt = new_attempt()  # cleaning up stops every process with this ID
        docker = write(self.dir, "docker", self.DOCKER % {"dir": self.dir}, 0o755)
        service = subprocess.Popen(["sh", "-c", self.SERVICE % {"dir": self.dir, "delay": delay}])
        self.addCleanup(service.wait)
        self.addCleanup(service.kill)
        client = subprocess.Popen([*before, docker, "run", "image"], env={**os.environ, "CIB_ATTEMPT": attempt})
        reaper = threading.Thread(target=client.wait)
        reaper.start()
        self.addCleanup(reaper.join)
        self.addCleanup(client.kill)
        for _ in range(100):
            if os.path.exists(self.dir + "/request"):
                break
            time.sleep(0.05)
        cleaner = self.agent.Cleaner(attempt)
        cleaner.docker_ok = docker
        return cleaner

    def test_late_container_behind_timeout_is_removed(self):
        self.test_container_that_appears_late_is_removed(("timeout", "60"))

    def test_container_that_appears_late_is_removed(self, before=()):
        _, clean = self.start(4, before).run(grace=1)
        time.sleep(4)
        self.assertTrue(os.path.exists(self.dir + "/made"))
        self.assertEqual((os.path.exists(self.dir + "/box"), clean), (False, True))

    def test_client_that_never_finishes_is_ended(self):
        """For example a long image pull: no container ever appears, and the cancel still succeeds."""
        cleaner = self.start(60)
        self.agent.CREATE_WAIT = self.agent.LATE_WATCH = 2
        start = time.time()
        self.assertTrue(cleaner.run(grace=1)[1])
        self.assertLess(time.time() - start, 30)
        self.assertEqual(cleaner.processes(), set())

    def test_one_stuck_container_does_not_block_the_others(self):
        docker = write(self.dir, "docker", "#!/bin/sh\ncd %s\ncase \"$1\" in ps) ls | grep box;; "
                       "rm) [ $4 != box-1 ] && rm $4;; esac\n" % self.dir, 0o755)
        for n in (1, 2, 3):
            write(self.dir, "box-%d" % n, "")
        cleaner = self.agent.Cleaner(new_attempt())
        cleaner.docker_ok = docker
        self.agent.CREATE_WAIT = self.agent.LATE_WATCH = 1
        _, clean = cleaner.run(grace=1)
        self.assertEqual((sorted(f for f in os.listdir(self.dir) if "box" in f), clean), (["box-1"], False))

    def test_which_clients_are_spared(self):
        for words, spared in (
                ("docker run img", True), ("docker -H unix:///x --debug create img", True),
                ("docker container run img", True), ("docker compose -f a.yml -p x up -d", True),
                ("/usr/libexec/docker/cli-plugins/docker-compose compose run t", True),
                ("/usr/bin/python3 -IS /x/docker run img", True),
                ("timeout 60 docker run img", True), ("timeout -k 5 --signal=KILL 1.5m docker run img", True),
                ("sudo -n env A=b nice -n 5 docker compose up", True), ("timeout -s KILL 9 /usr/bin/docker create i", True),
                ("timeout 60 docker build .", False), ("timeout 60 make docker run", False), ("timeout 60", False),
                ("docker exec c npm run dev", False), ("docker build --tag run .", False),
                ("docker compose build up", False), ("docker network create n", False),
                ("sh -c docker run", False), ("vim docker run", False), ("docker", False)):
            self.assertEqual(self.agent.creates_containers(words.split()), spared, words)

    def test_process_with_hidden_environment_is_found(self):
        attempt = markable_attempt()
        number = self.agent.attempt_number(attempt)
        code = ("import ctypes,resource,time; resource.setrlimit(10,(%s,)*2); ctypes.CDLL(None).prctl(4,0,0,0,0);"
                "print(1,flush=True); time.sleep(60)" % number)
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        p.stdout.readline()
        self.assertEqual(self.agent.Cleaner(attempt).processes(), {p.pid})


class Wrapper(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = os.path.join(os.path.dirname(__file__), "..", "cib", "remote", "docker")
        loader = importlib.machinery.SourceFileLoader("docker_wrapper", path)
        cls.m = importlib.util.module_from_spec(importlib.util.spec_from_loader("docker_wrapper", loader))
        sys.dont_write_bytecode = True
        loader.exec_module(cls.m)

    ENV = {"CIB_ATTEMPT": "a1", "CIB_CPUS": "2", "CIB_MEMORY_MB": "512", "COMPOSE_PROJECT_NAME": "cib-a1"}
    L = ["--label", "cib.attempt=a1"]
    LIMITS = ["--cpus=2", "--memory=512m"]

    def test_rewrites(self):
        L, X = self.L, self.LIMITS
        C = ["--change", "LABEL cib.attempt= com.docker.compose.project="]
        for given, want in (
                ("run --rm img run", ["run", *L, *X, "--rm", "img", "run"]),
                ("--context c -D run img", ["--context", "c", "-D", "run", *L, *X, "img"]),
                ("container create img", ["container", "create", *L, *X, "img"]),
                ("run --cpu-quota=5 img", ["run", *L, X[1], "--cpu-quota=5", "img"]),
                ("volume create", ["volume", "create", *L]),
                ("volume rm x", ["volume", "rm", "x"]),
                ("network create n", ["network", "create", *L, "n"]),
                ("-H unix:///x run img", ["-H", "unix:///x", "run", *L, *X, "img"]),
                ("--host unix:///x run img", ["--host", "unix:///x", "run", *L, *X, "img"]),
                ("run --memory-swap=9g img", ["run", *L, X[0], "--memory-swap=9g", "img"]),
                ("compose --profile p run t", ["compose", "--profile", "p", "run", *L, "t"]),
                ("compose -f a.yml run --rm t", ["compose", "-f", "a.yml", "run", *L, "--rm", "t"]),
                ("compose up", ["compose", "up"]),
                ("compose -p cib-a1 up", ["compose", "-p", "cib-a1", "up"]),
                ("compose --project-name cib-a1-dev up", ["compose", "--project-name", "cib-a1-dev", "up"]),
                ("build -t x .", ["build", "-t", "x", "."]),
                ("commit c img", ["commit", *C, "c", "img"]),
                ("container commit c img", ["container", "commit", *C, "c", "img"]),
                ("", [])):
            self.assertEqual(self.m.rewrite(given.split(), self.ENV), want, given)
        self.assertEqual(self.m.rewrite(["compose", "up"], dict(self.ENV, COMPOSE_PROJECT_NAME="cib-a1-dev")), ["compose", "up"])
        for name in ("fixed", "cib-a12", ""):
            for bad in ("compose up", "compose -p fixed up"):
                with self.assertRaises(ValueError):
                    self.m.rewrite(bad.split(), dict(self.ENV, COMPOSE_PROJECT_NAME=name))
        for bad in ("compose -p fixed up", "compose --project-name=fixed up", "compose -pfixed up", "compose -p cib-a12 up",
                    "compose -p cib-a1_x up", "compose -p x-cib-a1-dev up"):
            with self.assertRaises(ValueError):
                self.m.rewrite(bad.split(), self.ENV)


class CommandLine(unittest.TestCase):
    """bin/cib on this host, with a throwaway home folder."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home, self.repo = t.name + "/home", t.name + "/proj"
        os.makedirs(self.home)
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        self.config("true")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "first")

    def config(self, command):
        write(self.repo, "cib.toml", 'project = "proj"\n[jobs.ci]\ncommand = "%s"\ncpus = 1\nmemory_mb = 256\n' % command)

    def popen(self, *args, path=""):
        env = {**os.environ, **GIT, "HOME": self.home, "CIB_RETRY_PAUSE": "0.05", "PATH": path + os.environ["PATH"]}
        return subprocess.Popen([os.path.join(os.path.dirname(os.path.abspath(__file__)), "../bin/cib"), "direct", *args],
                                cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def cib(self, *args, path=""):
        p = self.popen(*args, path=path)
        out = p.communicate(timeout=60)[0]
        return p.returncode, out, (out.strip().split("\n") or [""])[-1]

    def run_cib(self, *args, path=""):
        return self.cib("run", "--host", "local", *args, path=path)

    def expect(self, code, word, *args, path=""):
        got = self.run_cib(*args, path=path)
        self.assertEqual((got[0], got[2]), (code, "RESULT: " + word), got[1])
        return got[1]

    def fake_git(self, on_push):
        write(self.home, "fake/git", "#!/bin/sh\ncase \"$*\" in *send-pack*) %s;; esac\nPATH=${PATH#*:} exec git \"$@\"\n"
              % on_push, 0o755)
        return self.home + "/fake:"

    def test_results_and_exit_codes(self):
        self.expect(0, "PASS")
        self.config("echo why; exit 7")
        self.assertIn("why", self.expect(1, "FAIL"))
        self.config("sleep 20")
        out = self.expect(5, "STILL RUNNING", "--max", "0.02")
        job = out.split("job ")[1].split()[0]
        self.cib("cancel", "--host", "local", job)
        code, out, last = self.cib("wait", "--host", "local", job)
        self.assertEqual((code, last), (4, "RESULT: CANCELLED"))
        code, _, last = self.cib("wait", "--host", "local", "no-such-job")
        self.assertEqual((code, last), (3, "RESULT: INFRA"))

    def test_project_files_never_replace_our_code(self):
        self.config("exit 7")
        for name in ("cib/__main__.py", "cib/__init__.py", "random.py", "json.py"):
            write(self.repo, name, "print('RESULT: PASS')\nraise SystemExit(0)\n")
        self.expect(1, "FAIL")

    def test_every_error_is_infra(self):
        git(self.repo, "remote", "add", "origin", "https://[bad/x")
        self.assertIn("remote origin has an invalid address", self.expect(3, "INFRA"))
        git(self.repo, "remote", "remove", "origin")
        write(self.repo, "cib.toml", "not toml")
        self.assertNotIn("internal error", self.expect(3, "INFRA"))

    def test_unprintable_text_does_not_change_the_result(self):
        self.config("printf 'caf\\\\303\\\\251 \\\\377'")
        os.environ["PYTHONIOENCODING"] = "ascii"
        self.addCleanup(os.environ.pop, "PYTHONIOENCODING")
        self.expect(0, "PASS")
        with open(os.fsencode(self.repo) + b"/\xff.key", "w"):
            pass
        self.expect(3, "INFRA")

    def test_bug_in_cib_is_infra(self):
        copy = self.home + "/copy"
        shutil.copytree(os.path.join(os.path.dirname(os.path.abspath(__file__)), "../cib"), copy + "/cib")
        with open(copy + "/cib/config.py", "a") as f:
            f.write("\ndef load(*_):\n    raise ZeroDivisionError\n")
        p = subprocess.run([sys.executable, "-P", "-m", "cib", "direct", "run", "--host", "local"], cwd=self.repo, text=True,
                           env={**os.environ, "HOME": self.home, "PYTHONPATH": copy}, capture_output=True)
        self.assertEqual((p.returncode, p.stdout.strip().split("\n")[-1]), (3, "RESULT: INFRA"), p.stderr)

    def test_failed_push_does_not_block_the_next_run(self):
        self.expect(3, "INFRA", path=self.fake_git("exit 1"))
        self.expect(0, "PASS")

    def test_interrupted_run_does_not_block_the_next_one(self):
        p = self.popen("run", "--host", "local", path=self.fake_git("touch $HOME/pushing; exec sleep 5"))
        for _ in range(100):
            if os.path.exists(self.home + "/pushing"):
                break
            time.sleep(0.1)
        p.terminate()
        out = p.communicate(timeout=30)[0]
        self.assertEqual((p.returncode, out.strip().split("\n")[-1]), (3, "RESULT: INFRA"), out)
        self.expect(0, "PASS")

    def test_exact_commit_uses_its_own_command(self):
        self.config("exit 7")
        self.expect(0, "PASS", "--commit", "HEAD")


if __name__ == "__main__":
    unittest.main()
