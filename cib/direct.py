"""cib direct: one job on one named builder, past the queue. For testing a builder itself."""
import os
import subprocess

from . import config
from .builder import FINISHED, Builder, BuilderError, ConnectionLost, new_attempt, retry
from .snapshot import Snapshot, SnapshotError

EXIT = {"PASS": 0, "FAIL": 1, "INFRA": 3, "CANCELLED": 4, "STILL RUNNING": 5}


def finish(word, detail=""):
    if detail:
        print(detail)
    print("RESULT: " + word, flush=True)
    return EXIT[word]


def report(builder, attempt, state):
    where = "%s on %s" % (attempt, builder.name)
    s = state["state"]
    if s == "running":
        return finish("STILL RUNNING", "wait again: cib direct wait --host %s %s" % (builder.name, attempt))
    if s not in FINISHED:
        return finish("INFRA", "%s is %s; its outcome is not known" % (where, s))
    tail = log_tail(builder, attempt)
    if tail:
        print(tail)
    print("job %s, exit code %s, tree %s, log %s/jobs/%s/log" % (
        where, state["exit_code"], state.get("tree"),
        os.path.join("~", builder.root), attempt))
    if state["leftovers"]:
        print("the job left these behind, now removed: " + ", ".join(state["leftovers"]))
    if not state["clean"]:
        return finish("INFRA", "cleanup did not finish on %s" % builder.name)
    if s == "timeout":
        return finish("FAIL", "the job ran past its time limit")
    if s == "infra":
        return finish("INFRA", state["reason"])
    return finish({"passed": "PASS", "failed": "FAIL", "cancelled": "CANCELLED"}[s])


def log_tail(builder, attempt, lines=40):
    offset, data = 0, b""
    while True:
        piece = retry(lambda: builder.log(attempt, offset))
        if not piece:
            return b"\n".join(data.splitlines()[-lines:]).decode(errors="replace")
        offset += len(piece)
        data = (data + piece)[-200000:]


def connect(name):
    host = config.load_hosts(config.hosts_folder()).get(name)
    return Builder(host["ssh"], host["root"], name) if host else Builder(name)


def run(a):
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode:
        raise SnapshotError("not inside a git repository")
    root = top.stdout.strip()
    project, spec, allow = config.load(root, a.job, a.commit)
    builder, attempt = connect(a.host), new_attempt()
    with Snapshot(root, commit=a.commit, allow=allow) as snap:
        for w in snap.warnings:
            print("note: " + w)
        who = builder.who(attempt, project, snap, a.job)
        try:
            retry(lambda: builder.prepare(attempt, project, snap, a.fresh, a.job))
            retry(lambda: builder.launch(who, snap, spec["command"], spec["cpus"], spec["memory_mb"],
                                         spec["timeout_minutes"] * 60, spec["setup"]))
        except BaseException:
            try:
                builder.abandon(who)
            except (BuilderError, ConnectionLost):
                print("could not reach %s to clean up; later: cib direct cancel --host %s %s" % (a.host, a.host, attempt))
            raise
        print("QUEUED, NOT A RESULT: job %s\n  checkout %s\n  commit %s\n  files %s" % (
            attempt, snap.root, snap.head, snap.tree), flush=True)
    return wait(builder, attempt, a.max)


def wait(builder, attempt, minutes):
    try:
        state = builder.wait(attempt, minutes * 60)
    except KeyboardInterrupt:
        state = {"state": "running"}  # only the waiting stopped, not the job
    return report(builder, attempt, state)


def add_commands(p):
    sub = p.add_subparsers(dest="direct", required=True)
    r = sub.add_parser("run", help="test this checkout on one builder")
    r.add_argument("job", nargs="?", default="ci")
    r.add_argument("--commit", help="test this commit instead of the current files")
    r.add_argument("--fresh", action="store_true", help="also delete old build output first")
    for name in ("wait", "cancel", "status"):
        sub.add_parser(name).add_argument("attempt")
    for name, s in sub.choices.items():
        s.add_argument("--host", required=True, help='a builder, an SSH alias, or "local"')
        if name in ("run", "wait"):
            s.add_argument("--max", type=minutes, default=9, help="minutes to wait (default 9)")


def minutes(text):
    return float(text[:-1] if text.endswith("m") else text)


def main(a):
    if a.direct == "run":
        return run(a)
    builder = connect(a.host)
    if a.direct == "wait":
        return wait(builder, a.attempt, a.max)
    state = retry(lambda: getattr(builder, a.direct)(a.attempt))
    print(state["state"] if a.direct == "status" else "cancel requested; job is " + state["state"])
    return 0
