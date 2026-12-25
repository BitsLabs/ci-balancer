"""cib host add: tries out a new builder before it gets work. It installs nothing there."""
import os
import subprocess
import tempfile
import time

from . import config
from .builder import Builder, BuilderError, ConnectionLost, new_attempt
from .snapshot import Snapshot

NEEDED = (("docker", "docker version --format '{{.Server.Version}}'"), ("Docker Compose", "docker compose version --short"),
          ("buildx", "docker buildx version"), ("make", "make --version"), ("git", "git --version"),
          ("bash", "bash --version"), ("tar", "tar --version"),
          ("Python 3.8 or newer", "python3 -c 'import sys; print(sys.version.split()[0]); sys.exit(sys.version_info < (3, 8))'"),
          ("cgroup v2", "test -e /sys/fs/cgroup/cgroup.controllers && echo yes"),
          ("pressure data", "head -1 /proc/pressure/io"))


def missing(b, say=print):
    """Names of what the builder lacks."""
    lacks = []
    for name, command in NEEDED:
        p = b.shell(command, timeout=60)
        answer = (p.stdout.decode(errors="replace").strip().split("\n") or [""])[0]
        say("  %s: %s" % (name, answer if p.returncode == 0 else "MISSING"))
        if p.returncode:
            lacks.append(name)
    return lacks


def try_jobs(b, wait=120):
    """Run one job, cancel another and look at both over new connections. Raises BuilderError."""
    def expect(attempt, wanted):
        state = b.wait(attempt, wait, 0.5)
        if state["state"] != wanted or not state.get("clean"):
            raise BuilderError("trial", "a trial job ended as %s instead of %s" % (state["state"], wanted))
    with tempfile.TemporaryDirectory() as repo:
        for command in (["init", "-q"], ["-c", "user.name=cib", "-c", "user.email=cib@localhost", "-c", "commit.gpgsign=false",
                                         "commit", "-q", "--allow-empty", "-m", "trial"]):
            subprocess.run(["git", *command], cwd=repo, check=True)
        with Snapshot(repo) as snap:
            for command, wanted in (("echo hello", "passed"), ("exit 3", "failed"), ("sleep 300", "cancelled")):
                attempt = new_attempt()
                who = b.prepare(attempt, "cib-trial", snap)
                b.launch(who, snap, command, 1, 64, 600)
                if wanted == "cancelled":
                    time.sleep(1)
                    b.cancel(attempt)
                expect(attempt, wanted)


def add(name, settings, say=print, folder=None):
    """Check a builder and write its file. Returns an exit code."""
    folder = folder or config.hosts_folder()
    path = os.path.join(folder, name + ".toml")
    if os.path.exists(path):
        say("%s is already known; edit %s to change it" % (name, path))
        return 2
    text = "".join('%s = "%s"\n' % kv for kv in settings.items() if kv[1]) + "projects = []\n"
    with tempfile.TemporaryDirectory() as d:  # let the usual checks look at it first
        with open(os.path.join(d, name + ".toml"), "w") as f:
            f.write(text)
        host = config.load_hosts(d)[name]
    b = Builder(host["ssh"], host["root"], name)
    try:
        lacks = missing(b, say)
        if lacks:
            say("not added. Install these on %s first: %s" % (name, ", ".join(lacks)))
            return 1
        try_jobs(b)
        load = b.call("load")
    except (ConnectionLost, BuilderError) as e:
        say("not added: %s" % e)
        return 1
    say("  trial jobs: ran, failed and were cancelled as they should")
    say("  %d CPUs, %d MB, %d%% of the disk free" % (load["cpus"], load["memory"], load["disk_free"] * 100))
    os.makedirs(folder, exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    say("added. Allow projects one by one in %s" % path)
    return 0
