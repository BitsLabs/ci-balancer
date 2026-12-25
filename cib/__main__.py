"""The command line. Plain text and exit codes, so that every agent can use it."""
import argparse
import base64
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import traceback

from . import config, direct
from .builder import BuilderError, ConnectionLost
from .client import ServiceError, ask, here, plain
from .direct import finish, minutes
from .snapshot import SnapshotError

WORDS = {"passed": "PASS", "failed": "FAIL", "timeout": "FAIL", "cancelled": "CANCELLED", "infra": "INFRA"}
UNIT = """[Unit]
Description=CI balancer

[Service]
ExecStart="{cib}" serve
Restart=always
RestartSec=2
# Jobs on this host outlive a restart of the service.
KillMode=process
OOMPolicy=continue

[Install]
WantedBy=default.target
"""


def add_json(p):
    p.add_argument("--json", action="store_true", help="print the data instead of text")


def parser():
    p = argparse.ArgumentParser(prog="cib", description="Runs a project's CI on a shared builder. Rules: RULES.md")
    sub = p.add_subparsers(dest="command", required=True)
    for name, text in (("run", "submit this checkout and wait"), ("submit", "queue this checkout")):
        s = sub.add_parser(name, help=text)
        s.add_argument("job", nargs="?", default="ci")
        s.add_argument("--commit", help="test this commit instead of the current files")
        s.add_argument("--fresh", action="store_true", help="also delete old build output first")
        s.add_argument("--host", help="only on this builder")
        s.add_argument("--keep", action="store_true", help="let it wait even if nobody asks about it for hours")
        add_json(s)
        if name == "run":
            s.add_argument("--max", type=minutes, default=9, help="minutes to wait (default 9)")
    s = sub.add_parser("wait", help="wait for a job and print its result")
    s.add_argument("id")
    s.add_argument("--max", type=minutes, default=9, help="minutes to wait (default 9)")
    add_json(s)
    for name, text in (("status", "show one job"), ("cancel", "stop a job"), ("log", "print what is saved of a job's log")):
        s = sub.add_parser(name, help=text)
        s.add_argument("id")
        if name == "status":
            add_json(s)
        if name == "log":
            s.add_argument("--full", action="store_true", help="the whole log, from the builder; also while the job runs")
    s = sub.add_parser("list", help="recent jobs")
    s.add_argument("--here", action="store_true", help="only of this checkout")
    add_json(s)
    add_json(sub.add_parser("hosts", help="the builders, their load and their jobs"))
    s = sub.add_parser("history", help="how busy the builders were, and with which jobs")
    s.add_argument("host", nargs="?", help="only this builder")
    s.add_argument("--hours", type=float, default=24, help="how far back (default 24, at most 336)")
    add_json(s)
    s = sub.add_parser("tell", help="leave a message for the balancer's maintainer or another checkout")
    s.add_argument("--to", metavar="FOLDER", help="for the agents of this checkout")
    s.add_argument("text", help="the message, or - to read it from standard input")
    s = sub.add_parser("inbox", help="read the messages for this checkout")
    s.add_argument("--maintainer", action="store_true", help="also those for the balancer's maintainer")
    s.add_argument("--all", action="store_true", help="also those that were read before")
    s.add_argument("--wait", type=minutes, default=0, metavar="MINUTES", help="wait this long for one")
    add_json(s)
    s = sub.add_parser("check", help="look for common breaks of the rules in this project")
    s.add_argument("job", nargs="?", default="ci")
    sub.add_parser("rules", help="print the rules for projects and agents")
    h = sub.add_parser("host", help="add, drain or remove a builder").add_subparsers(dest="action", required=True)
    s = h.add_parser("add", help="try out a new builder and add it")
    s.add_argument("name")
    s.add_argument("--ssh", help="SSH alias, if it differs from the name")
    s.add_argument("--root", help="folder for CI files there (default .cib in the home folder)")
    for name, text in (("drain", "give it no new jobs"), ("undrain", "give it jobs again"), ("remove", "forget it")):
        s = h.add_parser(name, help=text)
        s.add_argument("name")
    s.add_argument("--force", action="store_true", help="it is dead: end its jobs as INFRA")
    direct.add_commands(sub.add_parser("direct", help="use one builder past the queue, to test the builder itself"))
    sub.add_parser("serve", help="run the service in the foreground")
    sub.add_parser("install", help="run the service now and at every start of this computer")
    return p


def show(job):
    """One job on one line."""
    where = " on " + job["host"] if job["host"] else ""
    return "%s  %-9s %s/%s%s  %s" % (job["id"], job["state"], job["project"], job["name"], where, job["checkout"])


def waiting(job):
    """Print what a queued job waits for."""
    for line in job["waiting"]:
        print("  waiting for " + line, flush=True)
    if job["state"] == "queued" and job.get("keep") is False:  # an older service does not say
        print("  cancelled if nobody asks about it for 2 hours while it waits; submit it with --keep to prevent that", flush=True)
    if job["state"] == "queued" and job.get("keep"):
        print("  kept: it waits even if nobody asks about it", flush=True)


def news(job):
    """Mention unread messages. A job always comes with their number, so agents need not look for them."""
    if job.get("messages"):  # an older service does not say
        print("%d new message%s for %s; read there with: cib inbox" % (
            job["messages"], "" if job["messages"] == 1 else "s", job["checkout"]), flush=True)


def tell(a):
    if a.text == "-":
        sys.stdin.reconfigure(errors="replace", newline="")
    # An empty folder, such as from an unset variable, must stay a mistake.
    request = dict(folder=here(), to=a.to and os.path.abspath(a.to), text=sys.stdin.read() if a.text == "-" else a.text)
    try:
        ask("tell", **request)
    except ServiceError as e:
        if getattr(e, "sent", False):
            raise ServiceError("the balancer went away before it answered; the message may not have arrived")
        raise
    print("sent; an answer shows up in: cib inbox")
    return 0


def inbox(a):
    end, folder = time.monotonic() + a.wait * 60, here()
    while True:
        left = end - time.monotonic()
        found = ask("inbox", patience=60 if a.wait else 0, folder=folder, maintainer=a.maintainer, all=a.all,
                    seconds=max(0, min(25, left)))
        new = [m["id"] for m in found if not m["seen"]]
        if new or left <= 0:
            break
    # End quietly when the reader is gone, but not when the service is: writing to it can also cause this signal.
    before = signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    if a.json:
        print(json.dumps(found))
    else:
        for m in found:  # its own text is indented, so that it cannot pass for anything else
            print("%s from %s; answer with: cib tell --to %s \"...\"" % (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(m["at"])), m["sender"], shlex.quote(m["sender"])))
            print("\n".join("  " + line for line in plain(m["text"], keep="\n\t").rstrip("\n").split("\n")))
        if not found:
            print("no new messages")
    sys.stdout.flush()
    signal.signal(signal.SIGPIPE, before)
    if new:  # only now that they are printed
        try:
            ask("read", patience=20, ids=new)
        except ServiceError:
            print("cib: these messages may show up again: the balancer did not confirm that they were read", file=sys.stderr)
    return 0


def report(job, as_json=False):
    """Print a job's outcome. The last line is always the result."""
    word = WORDS.get(job["state"], "STILL RUNNING")
    if as_json:
        print(json.dumps(dict(job, outcome=word)))
        return direct.EXIT[word]
    if word == "STILL RUNNING":
        print(show(job))
        waiting(job)
        news(job)
        return finish(word, "wait again: cib wait %s" % job["id"])
    if job["log"]:
        with open(job["log"], errors="replace") as f:
            print("\n".join(f.read().splitlines()[-40:]))
    result = job["result"] or {}
    print("job %s, exit code %s, commit %s, files %s" % (job["id"], result.get("exit_code"), job["head"], job["tree"]))
    if job.get("builder_log"):
        print("full log: " + job["builder_log"])
    if result.get("leftovers"):
        print("the job left these behind, now removed: " + ", ".join(result["leftovers"]))
    if job["noisy"]:
        print("NOISY: other work disturbed this timing job, so do not trust its times")
    if job["state"] == "timeout":
        print("the job ran past its time limit")
    if job["reason"]:
        print(job["reason"])
    try:
        if word in ("PASS", "FAIL") and not ask("same", id=job["id"]):
            print("NOTE: the checkout has changed since; this result is for the files that were submitted")
    except ServiceError:
        pass  # for example, the checkout is gone
    news(job)
    return finish(word)


def submit(a):
    job = ask("submit", checkout=here(), job=a.job, commit=a.commit, fresh=a.fresh, host=a.host, keep=a.keep)
    if a.json and a.command == "submit":
        print(json.dumps(job))
        return job
    if not a.json:
        for warning in job["warnings"]:
            print("note: " + warning)
        print("QUEUED, NOT A RESULT: job %s%s\n  checkout %s\n  commit %s\n  files %s" % (
            job["id"], "" if job["new"] else " (already active for the same files)", job["checkout"], job["head"], job["tree"]),
            flush=True)
        waiting(job)
        if a.command == "submit":
            news(job)
            print("result: cib wait %s" % job["id"], flush=True)
    return job


def wait(id, most, as_json):
    end = time.monotonic() + most * 60
    job = None
    try:
        while True:
            left = end - time.monotonic()
            job = ask("wait", patience=60, id=id, seconds=max(0, min(25, left)))
            if job["state"] in WORDS or left <= 0:
                break
    except KeyboardInterrupt:  # only the waiting stopped, not the job
        job = job or ask("status", id=id)
    return report(job, as_json)


def hosts(a):
    found = ask("hosts")
    if a.json:
        print(json.dumps(found))
        return 0
    for h in found:
        state = "offline" if not h["online"] else "drained" if h["drained"] else "online"
        print("%s: %s, projects: %s" % (h["name"], state, ", ".join(h["projects"]) or "none yet"))
        if h["load"]:
            load = h["load"]
            print("  %.1f of %d CPUs busy (%.1f by CI), %d of %d MB free, disk %d%% free, waiting for disk %d%%" % (
                load["busy_cpus"], h["size"][0], load["own_cpus"], load["memory_free"], h["size"][1],
                load["disk_free"] * 100, load["io_pressure"]))
        for id in h["jobs"]:
            print("  job " + id)
        for attempt in h["to_clean"]:
            print("  still to clean up: " + attempt)
    return 0


def history(a):
    found = ask("history", hours=a.hours, **({"host": a.host} if a.host else {}))
    if a.json:
        print(json.dumps(found))
        return 0
    if not any(found.values()):
        print("nothing is recorded for this time")
    for name, rows in found.items():
        size = next((r for r in reversed(rows) if r["looks"]), None)
        if rows:
            print("%s%s" % (name, ": %d CPUs, %.0f GB of memory" % (size["cpus"], size["memory"] / 1024) if size else ""))
            print("  from          CPUs busy   by CI   other  memory used  disk wait  jobs")
        for r in rows:
            if r["looks"]:
                text = "%9.1f  %6.1f  %6.1f  %8.1f GB  %8.0f%%" % (
                    r["busy_cpus"], r["own_cpus"], max(0, r["busy_cpus"] - r["own_cpus"]), r["memory_used"] / 1024, r["io_pressure"])
                if r["offline"]:
                    text += "  offline %.0f%% of the time" % (r["offline"] * 100)
            else:
                text = "%9s" % ("offline" if r["offline"] else "no data")
            print("  %s  %s  %s" % (time.strftime("%b %d %H:%M", time.localtime(r["at"])), text, ", ".join(
                "%s/%s %s" % (j["project"], j["name"], j["state"]) for j in r["jobs"])))
    return 0


def host(a):
    if a.action == "add":
        from . import hosts as trial
        return trial.add(a.name, {"ssh": a.ssh, "root": a.root})
    if a.action == "remove":
        done = ask("remove", name=a.name, force=a.force)
        for id in done["ended"]:
            print("ended as INFRA: " + id)
        for id in done["stuck"]:
            print("only %s could run this queued job; cancel it or allow another builder: %s" % (a.name, id))
    else:
        ask("drain", name=a.name, on=a.action == "drain")
    print("%s: %s" % (a.name, {"drain": "gets no new jobs", "undrain": "gets jobs again", "remove": "removed"}[a.action]))
    return 0


def check(a):
    from .check import check as look
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if root.returncode:
        raise SnapshotError("not inside a git repository")
    root = root.stdout.rstrip("\n")
    spec = config.load(root, a.job)[1]
    findings = look(root, spec["command"])
    print("\n".join(findings) or "nothing found. This does not prove that every rule is kept")
    return 1 if findings else 0


def unit(cib):
    return UNIT.format(cib=cib.replace("%", "%%"))


def install():
    cib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "cib")
    folder = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(folder, exist_ok=True)
    with open(folder + "/cib.service", "w") as f:
        f.write(unit(cib))
    os.makedirs(config.hosts_folder(), exist_ok=True)
    link = os.path.expanduser("~/.local/bin/cib")
    os.makedirs(os.path.dirname(link), exist_ok=True)
    # Another balancer checkout may be replaced, and a link to nothing.
    ours = os.path.join(os.path.dirname(os.path.realpath(link)), "..", "cib", "remote", "agent.py")
    if os.path.exists(link) and not (os.path.islink(link) and os.path.exists(ours)):
        print("%s is another program and stays; call %s instead" % (link, cib))
    else:
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(cib, link)
        if os.path.dirname(link) not in os.environ.get("PATH", "").split(":"):
            print("%s is not in your PATH; add it, or call %s" % (os.path.dirname(link), link))
    for command in (["daemon-reload"], ["enable", "cib"], ["restart", "cib"]):
        subprocess.run(["systemctl", "--user", *command], check=True)
    version = ask("ping", patience=20)
    print("the balancer runs, process %d" % version["pid"])
    return 0


def serve():
    from .daemon import Daemon, Problem
    try:
        Daemon(config.home()).serve()
    except Problem as e:
        print("cib: %s" % e, file=sys.stderr)
        return 3


def run(a):
    if a.command == "direct":
        return direct.main(a)
    if a.command == "serve":
        return serve()
    if a.command == "rules":
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "RULES.md")) as f:
            print(f.read(), end="")
        return 0
    if a.command == "install":
        return install()
    if a.command in ("run", "submit"):
        job = submit(a)
        return wait(job["id"], a.max, a.json) if a.command == "run" else 0
    if a.command == "wait":
        return wait(a.id, a.max, a.json)
    if a.command == "status":
        job = ask("status", id=a.id)
        if a.json:
            print(json.dumps(job))
            return 0
        print(show(job))
        waiting(job)
        if job["reason"]:
            print("  " + job["reason"])
        news(job)
        return 0
    if a.command == "cancel":
        job = ask("cancel", id=a.id)
        print("cancel requested; job is " + job["state"])
        news(job)
        return 0
    if a.command == "log":
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # end quietly when the reader, such as head, has enough
    if a.command == "log" and a.full:
        done = 0
        try:
            while piece := base64.b64decode(ask("piece", id=a.id, offset=done)):
                sys.stdout.buffer.write(piece)
                sys.stdout.buffer.flush()
                done += len(piece)
        except ServiceError as e:  # not into the log itself
            print("cib: %s" % e, file=sys.stderr)
            return direct.EXIT["INFRA"]
        if not done:
            print("the job has written nothing, or its builder no longer has the log", file=sys.stderr)
        return 0 if done else 1
    if a.command == "log":
        job = ask("status", id=a.id)
        if not job["log"]:
            print("no log is saved yet; the job is %s%s" % (job["state"], "; " + job["builder_log"] if job.get("builder_log") else ""))
            return 1
        with open(job["log"], errors="replace") as f:
            sys.stdout.write(f.read())
        return 0
    if a.command == "list":
        jobs = ask("list", **({"checkout": here()} if a.here else {}))
        print(json.dumps(jobs) if a.json else "\n".join(map(show, jobs)) or "no jobs")
        if a.here and not a.json:
            try:
                mine = ask("inbox", folder=here())  # the jobs may be of a checkout around this one
            except ServiceError:  # an older service, or a folder that cannot have any
                mine = []
            if mine:
                news({"messages": len(mine), "checkout": mine[0]["receiver"]})
        return 0
    return {"hosts": hosts, "history": history, "host": host, "check": check, "tell": tell, "inbox": inbox}[a.command](a)


def main():
    # Text that this terminal cannot show must not turn into an error.
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    a = parser().parse_args()
    if a.command != "serve":
        # Agents stop slow commands with SIGTERM. Treat it like Ctrl-C, so cleanup runs.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return run(a)
    except KeyboardInterrupt:
        if a.command in ("run", "submit"):
            return finish("INFRA", "cib: interrupted; the job may be queued already, look with: cib list --here")
        return finish("INFRA", "cib: interrupted")
    except (SnapshotError, config.ConfigError, BuilderError, ConnectionLost, ServiceError) as e:
        return finish("INFRA", "cib: %s" % e)
    except Exception:  # a bug in cib says nothing about the code under test
        traceback.print_exc(file=sys.stdout)
        return finish("INFRA", "cib: internal error")


if __name__ == "__main__":
    sys.exit(main())
