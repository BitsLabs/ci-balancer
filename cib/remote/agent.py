"""Runs on a builder. One JSON request on stdin, one JSON reply on stdout.

Nothing here stays running except one supervisor per job. Standard library only.

Layout under the root folder (default ~/.cib, readable only by its owner):
  ws/<key>/src/<project>/   the workspace of one job of a checkout, reused so build output stays warm
  ws/<key>/lock             held while a step changes the workspace
  ws/<key>/owner            the attempt that holds the workspace
  ws/<key>/have             commits the workspace is known to hold in full
  ws/<key>/ready            which attempt and tree the workspace was prepared for
  jobs/<attempt>/           spec.json, lock, log, cancel, result.json

A job's state comes from two facts only: result.json exists (finished), or the
supervisor still holds the lock (running). Neither means the job was lost.
"""
import contextlib
import ctypes
import fcntl
import glob
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,80}\Z")
PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}\Z")
SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?\Z")
MAX_LOG = 1 << 30
RLIMIT_LOCKS = 10  # Linux ignores this limit but still hands it down to every child
CREATE_WAIT = 60  # seconds to let a docker command finish creating a container before it is killed
LATE_WATCH = 10  # seconds to watch for its container after that
LOCK_WAIT = 90  # seconds; less than callers wait for a reply
COMPOSE_MADE = "label=com.docker.compose.container-number"
PROC, CGROUPS = "/proc", "/sys/fs/cgroup"
MEASURE = 2  # seconds
CLEANUPS = 3  # rounds; a slow disk can make docker need more than one
SETUP_TRIES, SETUP_PAUSE = 3, 10  # the pause is in seconds
FINISHED = ("passed", "failed", "cancelled", "timeout", "infra")


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def check(pattern, value, what):
    if not isinstance(value, str) or not pattern.match(value):
        raise Refused("bad-request", "invalid %s: %r" % (what, value))
    return value


def write_atomic(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


class Agent:
    def __init__(self, root):
        self.root = os.path.join(os.path.expanduser("~"), root)
        for d in (self.root, self.root + "/ws", self.root + "/jobs"):
            os.makedirs(d, mode=0o700, exist_ok=True)

    # ---- workspaces

    def ws(self, r):
        base = os.path.join(self.root, "ws", check(NAME, r["workspace"], "workspace"))
        return base, os.path.join(base, "src", check(PROJECT, r["project"], "project"))

    def git(self, src, *args, index=None, ok=(0,), stdin=None):
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent", "LC_ALL": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_DIR": src + "/.git", "GIT_WORK_TREE": src}
        if index:
            env["GIT_INDEX_FILE"] = index
        p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=src, env=env,
                           input=stdin, capture_output=True, text=True, errors="surrogateescape")
        if p.returncode not in ok:
            raise Refused("workspace", "git %s failed: %s" % (args[0], p.stderr.strip()[-800:]))
        return p.stdout.strip()

    @contextlib.contextmanager
    def locked(self, base):
        """One step at a time per workspace, even if its SSH connection is long gone."""
        fd = os.open(base + "/lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            end = time.time() + LOCK_WAIT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.time() > end:
                        raise Refused("busy", "another step is still using the workspace")
                    time.sleep(0.2)
            yield
        finally:
            os.close(fd)

    def not_launched(self, attempt):
        state = self.state(attempt)["state"]
        if state != "unknown":
            raise Refused("exists", "attempt %s is already %s" % (attempt, state))

    def op_prepare(self, r):
        """Take the workspace for this attempt and get its repository ready for a push."""
        attempt = check(NAME, r["attempt"], "attempt")
        base, src = self.ws(r)
        os.makedirs(src, exist_ok=True)
        os.chmod(base, 0o700)
        os.chmod(src, 0o755)  # a container may read it as another user; base stays private
        with self.locked(base):
            self.not_launched(attempt)
            holder = self.holder(base)
            if holder and holder != attempt:
                state = self.state(holder)
                # A finished, cleaned-up job no longer needs the workspace.
                if not (state["state"] in FINISHED and state["clean"]):
                    raise Refused("busy", "workspace is held by %s (%s); if that job is dead, cancel it"
                                  % (holder, state["state"]))
            write_atomic(base + "/owner", attempt)
            self.sweep()
            self.unlink(base + "/ready")
            self.reset_repository(base, src, r["remotes"], r.get("repair"))
        return {"path": src}

    def reset_repository(self, base, src, remotes, repair):
        """Rebuild .git, keeping only the objects and the record of files written.

        A job may have left anything in there: broken refs, hooks, locks, a merge.
        With repair, the objects go too, and everything is sent again.
        """
        dot = src + "/.git"
        if os.path.islink(dot) or os.path.isfile(dot):
            os.unlink(dot)
        make_writable(dot)
        keep = () if repair else ("objects", "cib-index", "cib-attributes")
        for name in os.listdir(dot) if os.path.isdir(dot) else ():
            if name not in keep:
                path = os.path.join(dot, name)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
        shutil.rmtree(dot + "/objects/info", ignore_errors=True)  # may point to other repositories
        self.git(src, "init", "-q", "--template=")
        config = ["[core]", "\trepositoryformatversion = 0", "\tfilemode = true", "\tbare = false",
                  "\tlogallrefupdates = false", "[receive]", "\tdenyCurrentBranch = ignore",
                  "\tautogc = false", "\tshallowUpdate = true", "[gc]", "\tauto = 0"]
        with open(dot + "/config", "w") as f:
            f.write("\n".join(config) + "\n")
        for name, url in remotes.items():
            self.git(src, "config", "remote.%s.url" % name, url)
            self.git(src, "config", "remote.%s.fetch" % name, "+refs/heads/*:refs/remotes/%s/*" % name)
        # Offer the commits of the last snapshot, so that history is not sent again.
        have = [] if repair else read_json(base + "/have") or []
        if have:
            found = self.git(src, "cat-file", "--batch-check", stdin="\n".join(have) + "\n").split("\n")
            if not any(line.endswith(" missing") for line in found):
                self.git(src, "update-ref", "--stdin", "-z", stdin="".join(
                    "create refs/cib/have/%d\0%s\0" % (n, sha) for n, sha in enumerate(have)))

    def op_checkout(self, r):
        """Make refs and files exactly match the snapshot, then prove it."""
        attempt = check(NAME, r["attempt"], "attempt")
        base, src = self.ws(r)
        with self.locked(base):
            self.need_owner(base, attempt)
            self.not_launched(attempt)
            self.unlink(base + "/ready")
            self.unlink(base + "/have")
            try:
                tree = self.checkout(r, src)
            except Refused:
                make_writable(src)  # a job may have left read-only folders
                tree = self.checkout(r, src)
            if not os.path.exists(src + "/.git/shallow"):  # cut-off history must be sent in full later
                write_atomic(base + "/have", sorted({r["head"], *r["refs"].values()}))
            write_atomic(base + "/ready", {"attempt": attempt, "tree": tree})
        return {"tree": tree}

    def checkout(self, r, src):
        tree, index_tree, head = (check(SHA, r[k], k) for k in ("tree", "index_tree", "head"))
        os.umask(0o022)  # containers may read the sources as another user
        # The push only filled refs/cib. The real refs are written here, under the lock.
        self.git(src, "symbolic-ref", "HEAD", "refs/heads/cib-unset")
        self.delete_refs(src, lambda name: not name.startswith("refs/cib/"))
        self.git(src, "update-ref", "--stdin", "-z", stdin="".join(
            "create %s\0%s\0" % (name, check(SHA, sha, "ref")) for name, sha in r["refs"].items()))
        for name, target in r["symrefs"].items():
            self.git(src, "symbolic-ref", name, target)
        if r["branch"]:
            self.git(src, "symbolic-ref", "HEAD", r["branch"])
        else:
            self.git(src, "update-ref", "--no-deref", "HEAD", head)
        if self.git(src, "rev-parse", "HEAD") != head:
            raise Refused("workspace", "HEAD does not match the snapshot")
        # This index remembers what was written last time, so only files whose
        # content differs are written, and those get a new time. Build tools
        # that compare times then rebuild exactly what changed.
        dot = src + "/.git"
        index = dot + "/cib-index"
        fresh = r.get("fresh") or not os.path.exists(index)
        self.git(src, "read-tree", "--reset", "-u", tree, index=index)
        attributes = [line for line in self.git(src, "ls-tree", "-r", "-z", tree).split("\0")
                      if line.endswith(".gitattributes")]
        if fresh or read_json(dot + "/cib-attributes") != attributes:
            # Attributes change what git writes, so forget the old times and write every file.
            self.unlink(dot + "/cib-attributes")
            self.git(src, "read-tree", tree, index=index)
        self.git(src, "checkout-index", "-f", "-u", "-a", index=index)
        write_atomic(dot + "/cib-attributes", attributes)
        self.git(src, "clean", "-ffdxq" if fresh else "-ffdq", index=index)
        verify = dot + "/cib-verify"
        self.git(src, "read-tree", tree, index=verify)  # no cached times: every file is read
        self.git(src, "add", "-A", index=verify)
        got = self.git(src, "write-tree", index=verify)
        self.unlink(verify)
        if got != tree:
            raise Refused("workspace", "files do not match the snapshot (%s, expected %s)" % (got, tree))
        self.git(src, "read-tree", index_tree)
        self.git(src, "update-index", "-q", "--refresh", ok=(0, 1))
        self.delete_refs(src, lambda name: name.startswith("refs/cib/"))
        return got

    def delete_refs(self, src, wanted):
        names = [n for n in self.git(src, "for-each-ref", "--format=%(refname)").split("\n") if n and wanted(n)]
        self.git(src, "update-ref", "--no-deref", "--stdin", "-z", stdin="".join("delete %s\0\0" % n for n in names))

    def sweep(self):
        """Remove containers that Docker finished creating only after their job was cleaned up.

        This can happen when a job kills its own docker command on a slow host.
        """
        docker = Cleaner("sweep")
        if not docker.docker_ok:
            return
        try:
            listed = docker.docker("ps", "-a", "--filter", "label=cib.attempt", "--format", '{{.Label "cib.attempt"}}')
            projects = docker.docker("ps", "-a", "--filter", COMPOSE_MADE, "--format",
                                     '{{.Label "com.docker.compose.project"}}')
            for attempt in {*listed, *(self.job_of(p) for p in projects if p.startswith("cib-"))}:
                if NAME.match(attempt) and os.path.isdir(self.job(attempt)):
                    state = self.state(attempt)
                    if state["state"] in FINISHED and state["clean"]:
                        Cleaner(attempt).run()
        except (OSError, subprocess.TimeoutExpired) as e:
            print("sweep: %s" % e, file=sys.stderr)  # the next job tries again

    def job_of(self, project):
        """The attempt that a Compose project belongs to: cib-<attempt>, or that and "-<anything>"."""
        name = whole = project[4:]
        while name and not (NAME.match(name) and os.path.isdir(self.job(name))):
            name = name.rpartition("-")[0]
        return name or whole

    def op_load(self, r):
        """How busy this host is, and how much of that comes from the balancer's jobs.

        Anything that cannot be measured counts as someone else's work, so the
        answer does not promise more room than there is. There is one gap: a build
        that someone else starts without a docker command, over Docker's API, is
        taken for a job's if a job builds at the same time.
        """
        docker, own, builders, disks = Cleaner("load"), [], [], [self.root]
        if docker.docker_ok:
            try:
                disks += docker.docker_lines("info", "--format", "{{.DockerRootDir}}")
                for line in docker.docker_lines("ps", "--no-trunc", "--format", '{{.ID}} {{.Label "cib.attempt"}} '
                                                '{{.Label "com.docker.compose.project"}} '
                                                '{{.Label "com.docker.compose.container-number"}} {{.Names}}'):
                    name, attempt, project, number, called = line.split(" ")
                    if called.startswith("buildx_buildkit_"):
                        builders.append("%s/system.slice/docker-%s.scope/" % (CGROUPS, name))
                    if attempt or (number and project.startswith("cib-")):
                        own.append("%s/system.slice/docker-%s.scope/" % (CGROUPS, name))
                        self.limit(docker, own[-1], name, attempt or self.job_of(project))
            except (OSError, subprocess.TimeoutExpired) as e:
                raise Refused("docker", "docker does not answer: %s" % e)
        start, busy, used = time.monotonic(), busy_seconds(), {g: group_seconds(g) for g in own + builders + build_steps()}
        ours, building, others = job_processes()
        time.sleep(MEASURE)
        busy, passed = busy_seconds() - busy, time.monotonic() - start
        ours_now, building_now, others_now = job_processes()
        if (building or building_now) and not others and not others_now:
            own += builders + build_steps()
        # A step that is new did all its work just now; a container that is new to us may be old.
        used = {g: (group_seconds(g), used.get(g, 0)) for g in own}
        # The time of a process that ended is in its parent now, or in a parent further up.
        programs = (sum(p["seconds"] for p in ours_now.values())
                    - sum(p["seconds"] for pid, p in ours.items() if pid in ours_now or any(a in ours_now for a in ancestors(pid, ours))))
        own_cpus = (max(0, programs) + sum(now - before for now, before in used.values() if None not in (now, before))) / passed
        with open(PROC + "/meminfo") as f:
            memory = {line.split(":")[0]: int(line.split()[1]) // 1024 for line in f}
        with open(PROC + "/pressure/io") as f:
            pressure = float(re.search(r"^some .*avg60=([\d.]+)", f.read(), re.M).group(1))
        room = [os.statvfs(d) for d in disks]
        return {"cpus": os.cpu_count(), "memory": memory["MemTotal"], "memory_free": memory["MemAvailable"],
                "busy_cpus": round(busy / passed, 2), "io_pressure": pressure,
                "own_cpus": round(min(own_cpus, busy / passed), 2),
                "own_memory": sum(group_memory(g) for g in own) + sum(p["memory"] for p in ours_now.values()),
                "disk_free": min(d.f_bavail / d.f_blocks for d in room)}

    def op_expire(self, r):
        """Delete records and workspaces that nobody has used for some days."""
        old, gone = time.time() - r["days"] * 86400, []
        for attempt in os.listdir(self.root + "/jobs"):
            state = self.state(attempt) if NAME.match(attempt) else {"state": None}
            if state["state"] in FINISHED and state["clean"] and state["finished"] < old:
                shutil.rmtree(self.job(attempt))
                gone.append("jobs/" + attempt)
        for key in os.listdir(self.root + "/ws"):
            base = os.path.join(self.root, "ws", key)
            with open(base + "/lock", "a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if os.listdir(base) == ["lock"] or os.path.getmtime(base) > old:  # each job changes the folder
                    continue
                holder = self.holder(base)
                state = self.state(holder) if holder else {"state": "unknown"}
                # "unknown" was prepared long ago and never launched, or even its record has expired.
                if not (state["state"] == "unknown" or state["state"] in FINISHED and state["clean"]):
                    continue
                make_writable(base + "/src")
                shutil.rmtree(base + "/src", ignore_errors=True)  # a container may have left files of other users
                for name in os.listdir(base):
                    if name not in ("lock", "src"):
                        os.unlink(os.path.join(base, name))
                gone.append("ws/" + key)
        return gone

    def limit(self, docker, group, container, attempt):
        """Give a container the job's limits if it has none, as Compose services do."""
        spec = read_json(self.job(attempt) + "/spec.json") if NAME.match(attempt) else None
        if not spec or "cpus" not in spec:
            return
        options = []
        try:
            with open(group + "cpu.max") as f:
                if f.read().startswith("max"):
                    options += ["--cpus", str(spec["cpus"])]
            with open(group + "memory.max") as f:
                if f.read().startswith("max"):
                    options += ["--memory", "%dm" % spec["memory_mb"], "--memory-swap", "%dm" % (2 * spec["memory_mb"])]
            if options:
                docker.docker_lines("update", *options, container)
        except (OSError, subprocess.TimeoutExpired) as e:
            print("limit: %s" % e, file=sys.stderr)  # it may have ended; the next look tries again

    def op_release(self, r):
        """Give up a workspace whose job was never launched."""
        attempt = check(NAME, r["attempt"], "attempt")
        if self.state(attempt)["state"] in ("running", "lost"):
            raise Refused("busy", "job %s still holds the workspace" % attempt)
        self.release(self.ws(r)[0], attempt)
        return {}

    @staticmethod
    def holder(base):
        return read_json(base + "/owner")

    def need_owner(self, base, attempt):
        holder = self.holder(base)
        if holder != attempt:
            raise Refused("busy", "workspace is held by %s, not %s" % (holder, attempt))

    def release(self, base, attempt):
        if os.path.isdir(base):
            with self.locked(base):
                if self.holder(base) == attempt:
                    self.unlink(base + "/ready")
                    self.unlink(base + "/owner")

    @staticmethod
    def unlink(path):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

    # ---- jobs

    def job(self, attempt):
        return os.path.join(self.root, "jobs", check(NAME, attempt, "attempt"))

    def claim(self, attempt, spec):
        """Create the job folder in one step, already locked.

        Returns the lock's descriptor, or None when the attempt already exists.
        """
        tmp = tempfile.mkdtemp(dir=self.root + "/jobs", prefix=".new-")
        lock = os.open(tmp + "/lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        write_atomic(tmp + "/spec.json", spec)
        try:
            os.rename(tmp, self.job(attempt))  # fails if the folder exists
        except OSError:
            os.close(lock)
            shutil.rmtree(tmp)
            return None
        return lock

    def state(self, attempt):
        d = self.job(attempt)
        for _ in range(2):
            result = read_json(d + "/result.json")
            if result:
                return result
            try:
                fd = os.open(d + "/lock", os.O_RDWR)
            except FileNotFoundError:
                return {"state": "unknown"}
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"state": "running"}
            finally:
                os.close(fd)
            # The job may have finished between the two checks, so look once more.
        return {"state": "lost"}

    def op_launch(self, r):
        attempt = check(NAME, r["attempt"], "attempt")
        before = self.state(attempt)
        if before["state"] != "unknown":
            return dict(before, already=True)
        base, src = self.ws(r)
        with self.locked(base):
            spec, lock = self.accept(r, base, attempt)
        # From here on the job's own lock says that it runs.
        if lock is None:
            return dict(self.state(attempt), already=True)
        return self.start(spec, lock, base, src)

    def accept(self, r, base, attempt):
        self.need_owner(base, attempt)
        ready = read_json(base + "/ready")
        if not ready or ready["attempt"] != attempt or ready["tree"] != r["tree"]:
            raise Refused("workspace", "workspace is not ready for this snapshot")
        if not isinstance(r["command"], str) or not r["command"].strip():
            raise Refused("bad-request", "empty command")
        if not isinstance(r["setup"], str):
            raise Refused("bad-request", "setup is not text")
        spec = {k: r[k] for k in ("attempt", "workspace", "project", "tree", "head", "command", "setup",
                                  "cpus", "memory_mb", "timeout")}
        return spec, self.claim(attempt, spec)

    def start(self, spec, lock, base, src):
        attempt = spec["attempt"]
        sys.stdout.flush()
        if os.fork() == 0:
            os.setsid()
            if os.fork():
                os._exit(0)
            try:
                null = os.open(os.devnull, os.O_RDWR)
                errors = os.open(self.job(attempt) + "/supervisor.log",
                                 os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                os.dup2(null, 0)
                os.dup2(null, 1)
                os.dup2(errors, 2)
                Supervisor(self, spec, base, src).run()
            except BaseException:
                import traceback
                traceback.print_exc()
                sys.stderr.flush()
            os._exit(0)
        os.wait()
        os.close(lock)  # the supervisor keeps its own copy
        return {"state": "running", "already": False}

    def op_status(self, r):
        return self.state(r["attempt"])

    def op_log(self, r):
        """A piece of the log, starting at a byte offset."""
        import base64
        try:
            with open(self.job(r["attempt"]) + "/log", "rb") as f:
                f.seek(int(r["offset"]))
                data = f.read(min(int(r.get("limit", 1 << 20)), 1 << 20))
        except FileNotFoundError:
            data = b""
        return {"data": base64.b64encode(data).decode()}

    def op_cancel(self, r):
        """Ask a job to stop. Safe to repeat, and safe before the job was launched."""
        attempt = check(NAME, r["attempt"], "attempt")
        lock = self.claim(attempt, {"attempt": attempt})
        if lock is not None:  # never launched: leave a mark so that it never will be
            now = time.time()
            result = {"state": "cancelled", "exit_code": None, "started": now, "finished": now,
                      "clean": True, "leftovers": []}
            write_atomic(self.job(attempt) + "/result.json", result)
            os.close(lock)
            return result
        state = self.state(attempt)
        if state["state"] == "running":
            with open(self.job(attempt) + "/cancel", "w"):
                pass
        elif state["state"] == "lost" or not state.get("clean", True):
            # The supervisor died, for example in a reboot, or could not finish
            # cleaning up. Do it in its place.
            fd = os.open(self.job(attempt) + "/lock", os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return self.state(attempt)
            spec = read_json(self.job(attempt) + "/spec.json")
            leftovers, clean = Cleaner(attempt).run()
            if state["state"] == "lost":
                state = {"state": "cancelled", "was_lost": True, "exit_code": None, "started": None,
                         "finished": time.time(), "leftovers": leftovers}
            state["clean"] = clean
            if clean:
                write_atomic(self.job(attempt) + "/result.json", state)
                if "workspace" in spec:
                    self.release(self.ws(spec)[0], attempt)
            os.close(fd)
        return state


def make_writable(top):
    """Let the owner change every folder below top, without following links."""
    for folder, dirs, _ in os.walk(top):
        for path in [folder] + [os.path.join(folder, d) for d in dirs]:
            try:
                mode = os.lstat(path).st_mode
                if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
                    os.chmod(path, stat.S_IMODE(mode) | 0o700)
            except OSError:
                pass  # not ours; the step that needs it will say so


def busy_seconds():
    """Processor time this host has used since it started."""
    with open(PROC + "/stat") as f:
        user, nice, system, _idle, _iowait, irq, softirq, steal = map(int, f.readline().split()[1:9])
    return (user + nice + system + irq + softirq + steal) / os.sysconf("SC_CLK_TCK")


def build_steps():
    """The groups in which Docker's own builder runs the steps of image builds."""
    return [g + "/" for g in glob.glob(CGROUPS + "/system.slice/system.slice:docker:*")]


def job_processes():
    """Returns (the processes of jobs outside containers, does a job build an image, does someone else)."""
    seen = {}
    for pid in filter(str.isdigit, os.listdir(PROC)):
        try:
            with open("%s/%s/stat" % (PROC, pid)) as f:
                fields = f.read().rsplit(")", 1)[1].split()
            with open("%s/%s/cmdline" % (PROC, pid), "rb") as f:
                builds = builds_images(f.read().decode(errors="replace").rstrip("\0").split("\0"))
        except OSError:
            continue  # it has just ended
        try:
            with open("%s/%s/environ" % (PROC, pid), "rb") as f:
                marked = any(v.startswith(b"CIB_ATTEMPT=") for v in f.read().split(b"\0"))
        except OSError:
            marked = False  # a zombie, or another user's
        # Its own time, and that of children it has waited for.
        seen[int(pid)] = {"parent": int(fields[1]), "seconds": sum(map(int, fields[11:15])) / os.sysconf("SC_CLK_TCK"),
                          "marked": marked, "builds": builds}
    ours = {pid: p for pid, p in seen.items() if p["marked"] or any(seen[a]["marked"] for a in ancestors(pid, seen))}
    found = {}
    for pid, p in ours.items():
        try:
            with open("%s/%d/cgroup" % (PROC, pid)) as f:
                if re.search(r"/docker-|:docker:", f.read()):
                    continue  # counted with its container
        except OSError:
            continue
        found[pid] = dict(p, memory=0)
        try:
            with open("%s/%d/smaps_rollup" % (PROC, pid)) as f:  # its share of memory that several processes use
                found[pid]["memory"] = sum(int(line.split()[1]) for line in f if line.startswith("Pss_Anon:")) >> 10
        except OSError:
            pass
    return found, any(p["builds"] for p in ours.values()), any(p["builds"] for pid, p in seen.items() if pid not in ours)


def ancestors(pid, processes):
    """The parent, its parent and so on, as far as they are among these processes."""
    passed = {pid}
    while pid in processes and processes[pid]["parent"] in processes and processes[pid]["parent"] not in passed:
        pid = processes[pid]["parent"]
        passed.add(pid)
        yield pid


def group_seconds(group):
    """Processor time a container has used, or None when it is gone."""
    try:
        with open(group + "cpu.stat") as f:
            return int(f.readline().split()[1]) / 1e6
    except OSError:
        return None


def group_memory(group):
    """MB a container uses, without file contents that the system can drop at once."""
    try:
        with open(group + "memory.current") as f:
            total = int(f.read())
        with open(group + "memory.stat") as f:
            dropable = next(int(line.split()[1]) for line in f if line.startswith("inactive_file "))
        return max(0, total - dropable) >> 20
    except OSError:
        return 0


def load_wrapper():
    """The docker wrapper's knowledge of docker's options. It lies next to this file."""
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("cib_docker_wrapper", HERE + "/docker")
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def skip_forwarders(words):
    """Drop a leading "timeout 60" and the like: these pass a signal on to the command they run."""
    names = ("timeout", "sudo", "env", "nice")
    while words and os.path.basename(words[0]) in names:
        words = words[1:]
        while words and os.path.basename(words[0]) not in names and re.fullmatch(
                r"-.*|[\d.]+[smhd]?|[A-Z][A-Z0-9]*|\w+=.*", words[0]):  # options, times, signals, settings
            words = words[1:]
    return words


def creates_containers(words):
    """Is this command line a docker client that may be creating containers?"""
    wrapper = load_wrapper()
    words = skip_forwarders(words)
    at = next((n for n, w in enumerate(words[:3]) if os.path.basename(w) in ("docker", "docker-compose")), None)
    # Before the name there may only be an interpreter: python3 -IS docker, sh docker.
    if at is None or (at and not re.match(r"(python|sh|bash|dash)", os.path.basename(words[0]))) or "-c" in words[:at]:
        return False
    compose = os.path.basename(words[at]) == "docker-compose"
    rest = words[at + 1:]
    rest = rest[wrapper.skip_options(rest, 0, wrapper.GLOBAL_WITH_VALUE):] if not compose else rest
    if rest[:1] == ["compose"]:
        compose, rest = True, rest[1:]
    if compose:
        rest = rest[wrapper.skip_options(rest, 0, wrapper.COMPOSE_WITH_VALUE | {"-p", "--project-name"}):]
        return rest[:1] in (["run"], ["create"], ["up"])
    if rest[:1] == ["container"]:
        rest = rest[1:]
    return rest[:1] in (["run"], ["create"])


def builds_images(words):
    """Is this command line a docker client that may be building images?"""
    words = skip_forwarders(words)
    name = os.path.basename(words[0]) if words else ""
    if name not in ("docker", "docker-buildx", "docker-compose"):
        return False
    wrapper = load_wrapper()  # not before: this is asked about every process of the host
    rest = words[1:]
    if name == "docker":
        rest = rest[wrapper.skip_options(rest, 0, wrapper.GLOBAL_WITH_VALUE):]
    if name == "docker-compose" or rest[:1] == ["compose"]:
        rest = rest[1:] if rest[:1] == ["compose"] else rest
        rest = rest[wrapper.skip_options(rest, 0, wrapper.COMPOSE_WITH_VALUE | {"-p", "--project-name"}):]
        return rest[:1] in (["build"], ["up"], ["run"], ["create"])
    return rest[:1] in (["build"], ["buildx"], ["builder"], ["bake"]) or rest[:2] in (
        ["image", "build"], ["system", "dial-stdio"])  # the last one serves a client on another computer


def attempt_number(attempt):
    """A number that marks the attempt's processes. 62 bits, so never "unlimited"."""
    return str(int(hashlib.sha256(attempt.encode()).hexdigest(), 16) >> 194)


class Cleaner:
    """Stops what one attempt left behind, and nothing else.

    A process belongs to the attempt if it carries the attempt's ID in its
    environment, descends from its supervisor, or has the attempt's number as
    its file lock limit. The number survives a cleared environment and a dead
    supervisor. A Docker object belongs to it
    if it has the attempt's label or one of its Compose projects.
    """

    def __init__(self, attempt, supervisor=None):
        self.attempt = attempt
        self.supervisor = supervisor
        self.project = "cib-" + attempt
        self.number = attempt_number(attempt)
        self.docker_ok = shutil.which("docker", path="/usr/local/bin:/usr/bin:/bin:/snap/bin")

    def processes(self):
        parents, own = {}, set()
        mark = ("CIB_ATTEMPT=" + self.attempt).encode()
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                with open("/proc/%d/stat" % pid) as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                if fields[0] in "ZX":
                    continue
                parents[pid] = int(fields[1])
            except (OSError, IndexError):
                continue
            try:
                with open("/proc/%d/limits" % pid) as f:
                    if any(line.split()[3:5] == [self.number] * 2 for line in f if line.startswith("Max file locks")):
                        own.add(pid)
                with open("/proc/%d/environ" % pid, "rb") as f:  # some processes hide this one
                    if mark in f.read().split(b"\0"):
                        own.add(pid)
            except OSError:
                continue
        if self.supervisor:
            for pid in parents:
                p, seen = pid, set()
                while p in parents and p not in seen:
                    seen.add(p)
                    p = parents[p]
                    if p == self.supervisor:
                        own.add(pid)
                        break
        own.discard(os.getpid())
        return own

    @staticmethod
    def creates(pid):
        """Is this a docker command that may be creating containers?

        Killing it would not stop the creation, and the container would appear
        later. It is left alone instead: it ends once its container is removed.
        """
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                return creates_containers(f.read().decode(errors="replace").rstrip("\0").split("\0"))
        except OSError:
            return False

    def stop(self, grace):
        """End processes and containers together. Returns (containers removed, clean)."""
        start, termed, removed, quiet_since, forced = time.time(), set(), set(), None, False
        while True:
            now = time.time()
            age, left, found, trouble = now - start, self.processes(), [], False
            for pid in left:
                if self.creates(pid):
                    if age <= CREATE_WAIT:
                        continue
                    forced = True
                late = age > grace
                if late or pid not in termed:
                    termed.add(pid)
                    try:
                        os.kill(pid, signal.SIGKILL if late else signal.SIGTERM)
                    except OSError:
                        pass
            self.reap()
            if self.docker_ok:
                try:
                    found = self.objects("ps", "-a", "--no-trunc")
                except (OSError, subprocess.TimeoutExpired) as e:
                    print("cleanup: %s" % e, file=sys.stderr)
                    trouble = True
                for item in found:
                    try:
                        self.docker("rm", "-f", "-v", item)
                        removed.add(item)
                    except (OSError, subprocess.TimeoutExpired) as e:
                        print("cleanup: %s" % e, file=sys.stderr)  # often already going away; look again
            if left or found or trouble:
                quiet_since = None
            elif quiet_since is None:
                quiet_since = now
            elif now - quiet_since >= (LATE_WATCH if forced else 0.5):
                return removed, True  # should a container still come later, sweep removes it
            if age > max(CREATE_WAIT, grace) + LATE_WATCH + 15:
                return removed, False
            time.sleep(0.5 if quiet_since else 0.1)

    def reap(self):
        if self.supervisor == os.getpid():
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                pass

    def docker(self, *args):
        return " ".join(self.docker_lines(*args)).split()

    def docker_lines(self, *args):
        p = subprocess.run([self.docker_ok, *args], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"})
        if p.returncode:
            raise OSError(p.stderr.strip())
        return p.stdout.splitlines()

    def objects(self, *listing):
        name = "{{.Name}}" if listing[0] == "volume" else "{{.ID}}"
        found = set(self.docker(*listing, "--format", name, "--filter", "label=cib.attempt=" + self.attempt))
        # An image that Compose built also hands on the project label. Only
        # containers that Compose made itself have a number.
        made = COMPOSE_MADE if listing[0] == "ps" else "label=com.docker.compose.project"
        is_project_of = load_wrapper().is_project_of
        for line in self.docker_lines(*listing, "--format", name + ' {{.Label "com.docker.compose.project"}}', "--filter", made):
            item, _, project = line.partition(" ")
            if is_project_of(self.attempt, project):
                found.add(item)
        return sorted(found)

    def remove(self, listing, remove):
        """Remove until two looks in a row find nothing: a late create may still land."""
        removed, quiet = [], 0
        for _ in range(20):
            found = self.objects(*listing)
            if not found:
                quiet += 1
                if quiet == 2:
                    return removed, True
                time.sleep(0.5)
                continue
            quiet = 0
            for item in found:
                try:
                    self.docker(*remove, item)
                    removed.append(item)
                except OSError:
                    pass  # already going away; the next look decides
            time.sleep(0.2)
        return removed, False

    def run(self, grace=10):
        leftovers = []
        running = self.processes()
        if running:
            leftovers.append("%d process(es)" % len(running))
        containers, clean = self.stop(grace)
        if containers:
            leftovers.append("%d container(s)" % len(containers))
        if not self.docker_ok:
            return leftovers, clean
        try:
            for what, listing, remove in (
                    ("network(s)", ("network", "ls", "--no-trunc"), ("network", "rm")),
                    ("volume(s)", ("volume", "ls"), ("volume", "rm"))):
                removed, ok = self.remove(listing, remove)
                clean = clean and ok
                if removed:
                    leftovers.append("%d %s" % (len(set(removed)), what))
            # Images Compose built for this job only. Cached layers stay.
            for tag in self.docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}",
                                   "--filter", "reference=" + self.project + "-*"):
                self.docker("image", "rm", tag)
        except (OSError, subprocess.TimeoutExpired) as e:
            print("cleanup: %s" % e, file=sys.stderr)
            clean = False
        return leftovers, clean


class Supervisor:
    """Runs one job to its end, cleans up after it and records the result."""

    def __init__(self, agent, spec, base, src):
        self.agent, self.spec, self.base, self.src = agent, spec, base, src
        self.dir = agent.job(spec["attempt"])

    def set_up(self, command, follow, stop_reason):
        """What the job needs from elsewhere, such as images. A download may break, so it gets more than one try."""
        for n in range(1, SETUP_TRIES + 1):
            code, reason = follow(command)
            if code == 0 or reason or n == SETUP_TRIES:
                return code, reason
            if not Cleaner(self.spec["attempt"], supervisor=os.getpid()).run()[1]:
                return code, "unclean"  # what is left could disturb the next try
            with open(self.dir + "/log", "a") as log:
                log.write("cib: setup failed with exit code %d; trying again\n" % code)
            end = time.time() + SETUP_PAUSE
            while time.time() < end and not stop_reason():
                time.sleep(0.2)
            if stop_reason():
                return code, stop_reason()

    @staticmethod
    def reap_orphans(job):
        """Collect dead orphans, as init would. The job itself is left to its Popen."""
        while True:
            try:
                dead = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                return
            if dead is None or dead.si_pid == job:
                return
            os.waitpid(dead.si_pid, 0)

    def run(self):
        # Orphaned descendants come back to this process, so cleanup can see them.
        ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
        spec, attempt = self.spec, self.spec["attempt"]
        started = clock = time.time()
        env = {
            "PATH": HERE + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": os.path.expanduser("~"), "USER": os.environ.get("USER", ""),
            "LOGNAME": os.environ.get("USER", ""), "LANG": "C.UTF-8", "SHELL": "/bin/bash",
            "CIB": "1", "CIB_ATTEMPT": attempt, "CIB_TREE": spec["tree"],
            "CIB_CPUS": str(spec["cpus"]), "CIB_MEMORY_MB": str(spec["memory_mb"]),
            "COMPOSE_PROJECT_NAME": "cib-" + attempt,
        }

        def child():
            os.umask(0o022)
            os.nice(10)
            try:
                resource.setrlimit(RLIMIT_LOCKS, (int(attempt_number(attempt)),) * 2)
            except (ValueError, OSError):
                pass  # a lower limit was inherited; the other two marks remain

        def stop_reason():
            if os.path.exists(self.dir + "/cancel"):
                return "cancelled"
            if time.time() - clock > spec["timeout"]:
                return "timeout"
            if os.path.getsize(self.dir + "/log") > MAX_LOG:
                return "log-limit"

        def follow(command):
            """Run one command to its end, or until there is a reason to stop. Returns (exit code, reason)."""
            # Python closes the lock in the child, so a stray process cannot hold it.
            with open(self.dir + "/log", "ab") as log:
                proc = subprocess.Popen(["/bin/bash", "-c", command], cwd=self.src, env=env,
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                        start_new_session=True, preexec_fn=child)
            while proc.poll() is None:
                self.reap_orphans(proc.pid)
                reason = stop_reason()
                if reason:
                    return None, reason
                time.sleep(0.2)
            return proc.returncode, None

        code, reason = self.set_up(spec["setup"], follow, stop_reason) if spec["setup"] else (0, None)
        ready = code == 0 and not reason
        if ready:
            clock = time.time()  # a slow download takes no time from the job
            code, reason = follow(spec["command"])
        leftovers, clean = [], False
        for _ in range(CLEANUPS):
            found, clean = Cleaner(attempt, supervisor=os.getpid()).run()
            leftovers += found
            if clean:
                break
        if not ready and reason != "cancelled":
            # The job itself never started, so this says nothing about the code.
            state, reason = "infra", "setup " + {"timeout": "ran past the time limit", "log-limit": "wrote too much output",
                                                      "unclean": "failed and left something that could not be removed"}.get(
                reason, "failed %d times, the last time with exit code %s" % (SETUP_TRIES, code))
        elif reason is None:
            state = "passed" if code == 0 else "failed"
        else:
            state = reason if reason != "log-limit" else "failed"
        result = {"state": state, "exit_code": code, "started": started, "finished": time.time(),
                  "tree": spec["tree"], "head": spec["head"], "clean": clean,
                  "leftovers": leftovers if reason is None else []}
        if reason:
            result["reason"] = reason
        write_atomic(self.dir + "/result.json", result)
        if clean:  # otherwise the workspace stays held, so nothing runs beside the remains
            self.agent.release(self.base, attempt)


def main():
    os.umask(0o077)
    try:
        request = json.load(sys.stdin)
        agent = Agent(request["root"])
        reply = {"ok": getattr(agent, "op_" + check(NAME, request["op"], "operation"))(request)}
    except Refused as e:
        reply = {"error": e.code, "message": str(e)}
    except Exception as e:
        reply = {"error": "internal", "message": "%s: %s" % (type(e).__name__, e)}
    print(json.dumps(reply))


if __name__ == "__main__":
    main()
