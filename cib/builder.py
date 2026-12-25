"""Talks to one builder: over SSH, or directly when the host is "local"."""
import base64
import hashlib
import json
import os
import random
import re
import shlex
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10",
       "-o", "ServerAliveCountMax=3", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
       "-o", "ClearAllForwardings=yes"]
FINISHED = ("passed", "failed", "cancelled", "timeout", "infra")


class ConnectionLost(Exception):
    """The builder could not be reached, or the reply was lost. The action may have happened."""


class PushFailed(ConnectionLost):
    """Sending the snapshot failed: the connection was lost, or the builder's repository is damaged."""


class BuilderError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def new_attempt():
    return time.strftime("%Y%m%dt%H%M%S-") + "%08x" % random.SystemRandom().getrandbits(32)


def workspace_key(project, checkout, job="ci"):
    """One workspace for each job of a checkout, so that these can run side by side and never share build output."""
    where = "%s:%s\0%s" % (os.uname().nodename, os.path.realpath(checkout), job)
    safe = re.sub(r"[^a-z0-9-]", "-", project.lower()).strip("-")[:40] or "project"
    return "%s-%s" % (safe, hashlib.sha256(where.encode()).hexdigest()[:12])


class Builder:
    def __init__(self, host, root=".cib", name=None):
        self.host, self.root, self.agent = host, root, None
        self.name = name or host  # what people call it
        self.push_limit = 1800  # seconds

    # ---- transport

    def shell(self, command, data=b"", timeout=120):
        argv = ["/bin/sh", "-c", command] if self.host == "local" else [*SSH, self.host, command]
        cwd = os.path.expanduser("~")
        try:
            p = subprocess.run(argv, input=data, capture_output=True, timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired:
            raise ConnectionLost("%s did not answer within %ds" % (self.host, timeout))
        if p.returncode == 255 and self.host != "local":
            raise ConnectionLost("%s: %s" % (self.host, p.stderr.decode(errors="replace").strip()[-400:]))
        return p

    def deploy(self):
        """Install the agent and return its path. Its folder is named by content, so versions never mix."""
        files = {}
        for name in ("agent.py", "docker"):
            with open(os.path.join(HERE, "remote", name), "rb") as f:
                files[name] = f.read()
        digest = hashlib.sha256(b"\0".join(files[n] for n in sorted(files))).hexdigest()[:16]
        folder = "%s/agent/%s" % (self.root, digest)
        q = shlex.quote(folder)
        if self.shell("test -e %s/complete" % q).returncode:
            script = "umask 077; mkdir -p %s && cd %s" % (q, q)
            for name, content in files.items():
                script += " && echo %s | base64 -d > %s.$$ && chmod 700 %s.$$ && mv %s.$$ %s" % (
                    base64.b64encode(content).decode(), name, name, name, name)
            # Sent on stdin: it is too long for a command line.
            p = self.shell("sh -s", (script + " && touch complete\n").encode())
            if p.returncode:
                raise BuilderError("deploy", p.stderr.decode(errors="replace")[-400:])
        self.agent = folder + "/agent.py"
        return folder + "/agent.py"

    def call(self, op, reply_within=120, **request):
        agent = self.agent or self.deploy()  # looked at once: another thread may reset it at any time
        request.update(op=op, root=self.root)
        p = self.shell("exec python3 -I %s" % shlex.quote(agent), json.dumps(request).encode(), reply_within)
        try:
            reply = json.loads(p.stdout)
        except ValueError:
            self.agent = None  # its folder may be gone; the next call installs it again
            raise ConnectionLost("%s gave no usable reply: %s" % (
                self.host, p.stderr.decode(errors="replace").strip()[-400:]))
        if "error" in reply:
            raise BuilderError(reply["error"], reply["message"])
        return reply["ok"]

    def push(self, attempt, snapshot, path):
        env = dict(snapshot.env, GIT_SSH_COMMAND=" ".join(SSH))
        target = path if self.host == "local" else "%s:%s" % (self.host, path)
        # send-pack does not run the checkout's own pre-push hook.
        for lines in snapshot.pushes(attempt):
            try:
                p = subprocess.run(["git", "send-pack", "--stdin", target], cwd=snapshot.cwd, env=env, text=True,
                                   input=lines, capture_output=True, timeout=self.push_limit)
            except subprocess.TimeoutExpired:
                raise PushFailed("sending the snapshot to %s took too long" % self.host)
            if p.returncode:
                raise PushFailed("sending the snapshot to %s failed: %s" % (self.host, p.stderr.strip()[-600:]))

    # ---- one job

    @staticmethod
    def who(attempt, project, snapshot, job="ci"):
        return dict(attempt=attempt, project=project, workspace=workspace_key(project, snapshot.root, job))

    def prepare(self, attempt, project, snapshot, fresh=False, job="ci"):
        who = self.who(attempt, project, snapshot, job)
        pushes, repair = 0, False
        while True:
            try:
                path = self.call("prepare", reply_within=400, remotes=snapshot.remotes, repair=repair, **who)["path"]
                self.push(attempt, snapshot, path)
                self.checkout(who, snapshot, fresh)
                return who
            except PushFailed:
                # An earlier job may have damaged the repository, or the connection was lost.
                # Repairing sends everything again and drops build output, so try once without.
                pushes += 1
                if repair:
                    raise
                repair = pushes > 1
            except BuilderError as e:
                if repair or e.code != "workspace":
                    raise
                repair = True

    def checkout(self, who, snapshot, fresh=False):
        return self.call("checkout", reply_within=1800, tree=snapshot.tree, index_tree=snapshot.index_tree,
                         head=snapshot.head, branch=snapshot.branch, refs=snapshot.refs,
                         symrefs=snapshot.symrefs, fresh=fresh, **who)

    def launch(self, who, snapshot, command, cpus, memory_mb, timeout, setup=""):
        """Repeating this with the same attempt never starts a second run."""
        return self.call("launch", tree=snapshot.tree, head=snapshot.head, command=command,
                         cpus=cpus, memory_mb=memory_mb, timeout=timeout, setup=setup, **who)

    def status(self, attempt):
        return self.call("status", attempt=attempt)

    def cancel(self, attempt):
        return self.call("cancel", reply_within=400, attempt=attempt)  # it may have to clean up first

    def log(self, attempt, offset=0):
        return base64.b64decode(self.call("log", attempt=attempt, offset=offset)["data"])

    def abandon(self, who):
        """Make sure a job never starts, or stops, and free its workspace."""
        self.cancel(who["attempt"])
        try:
            self.call("release", **who)
        except BuilderError:
            pass  # it did start; it frees the workspace itself once it has stopped

    def wait(self, attempt, limit, poll=1.0):
        """The job's state once it ends, or its latest state when the limit passes."""
        end = time.time() + limit
        while True:
            try:
                state = self.status(attempt)
                if state["state"] != "running" or time.time() >= end:
                    return state
            except ConnectionLost:
                if time.time() >= end:
                    raise
            time.sleep(poll)


def retry(action, attempts=5, pause=float(os.environ.get("CIB_RETRY_PAUSE", 2))):
    """For actions that are safe to repeat after a lost connection."""
    for n in range(attempts):
        try:
            return action()
        except ConnectionLost:
            if n == attempts - 1:
                raise
            time.sleep(pause * (n + 1))
