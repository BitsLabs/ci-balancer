"""The service: takes jobs over a private socket, picks a builder, follows each job to its end.

One thread per builder looks after it (poll), one hands out queued jobs
(schedule), and each start has its own (launch). The store decides who wins
when two of them want to change the same job.
"""
import base64
import fcntl
import json
import math
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import traceback

from . import config
from .builder import FINISHED, Builder, BuilderError, ConnectionLost, new_attempt, retry
from .client import plain
from .schedule import Host, Job, Load, choose, explain, is_quiet, never_fits
from .snapshot import Frozen, Snapshot, SnapshotError
from .store import ENDED, Store, WrongState

VERSION = 1
OFFLINE_AFTER = 3      # failed looks in a row
LOST_AFTER = 1800      # seconds until a job on an unreachable builder ends as INFRA
UNCLEAN_AFTER = 300    # seconds to keep trying to clean up after a job
STALE = 90             # seconds after which a measured load says nothing any more
MAX_TRIES = 3          # starts of a job that never began to run
KEEP_DAYS = 14
LONGEST = 10000  # characters in a message
MAINTAINER = ""  # as the receiver of a message
UNWANTED = 7200        # seconds without a question about a waiting job until it is cancelled
ASLEEP = 60            # seconds between two rounds after which nobody could have asked meanwhile
SLOT = 300             # seconds of measured load that are kept as one average


class Problem(Exception):
    """Shown to the caller as it is."""


def log(text):
    print(text, file=sys.stderr, flush=True)


class Builders:
    """What the service knows about one builder."""

    def __init__(self, name, settings, builder):
        self.name, self.settings, self.builder = name, settings, builder
        self.online, self.failures = False, 0
        self.load, self.measured, self.size, self.expired = None, 0, None, 0
        self.missing = False  # its file is gone, but not its jobs

    def view(self, now, drained):
        cpus, memory = self.size or (1 << 20, 1 << 40)  # not seen yet: a job might fit
        s = self.settings
        load = self.load if now - self.measured < STALE else None
        return Host(self.name, cpus, memory, frozenset(() if self.missing else s["projects"]), self.online, load,
                    s["spare_cpus"], s["spare_memory_mb"], s["spare_disk_percent"] / 100, drained or self.missing, s["jobs_per_project"])


class Daemon:
    def __init__(self, home, hosts_folder=None, connect=Builder, now=time.time, spawn=None):
        os.makedirs(home, mode=0o700, exist_ok=True)
        self.home, self.hosts_folder, self.connect, self.now = home, hosts_folder or config.hosts_folder(), connect, now
        self.spawn = spawn or (lambda f, *a: threading.Thread(target=f, args=a, daemon=True).start())
        self.only = open(home + "/lock", "w")
        try:
            fcntl.flock(self.only, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Problem("the balancer is already running")
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.asked, self.round = {}, 0  # when somebody last asked about each waiting job; the latest round
        self.store = Store(home + "/queue.db")
        self.hosts, self.starting = {}, set()  # starting: attempts with a thread at work
        shutil.rmtree(home + "/tmp", ignore_errors=True)
        for name in ("tmp", "snapshots", "logs"):
            os.makedirs(os.path.join(home, name), mode=0o700, exist_ok=True)
        needed = {j["id"] for j in self.store.queued() + self.store.holding()}
        for id in set(os.listdir(home + "/snapshots")) - needed:
            shutil.rmtree(self.snapshot(id), ignore_errors=True)
        self.reload()

    def snapshot(self, id):
        return os.path.join(self.home, "snapshots", id)

    def log_path(self, id):
        return os.path.join(self.home, "logs", id + ".log")

    # ---- builders

    def reload(self):
        """Follow the files in the hosts folder.

        They are part of a git repository, so a file may change or vanish at any
        time. That never ends a job: only op_remove does.
        """
        with self.lock:  # also while reading, or a removal could be undone
            known = self.store.known()
            try:
                found = config.load_hosts(self.hosts_folder)
            except config.ConfigError as e:
                log("hosts not reloaded: %s" % e)
                # Go on with the saved settings, but a builder whose file is gone gets no new jobs.
                found = {n: s for n, s in known.items() if os.path.exists("%s/%s.toml" % (self.hosts_folder, n))}
            busy = {j["host"] for j in self.store.holding()} | {n for n in known if self.store.to_clean(n)}
            for name in {*known, *found, *self.hosts}:
                old, new = known.get(name), found.get(name)
                if not new:
                    if name not in busy:
                        self.hosts.pop(name, None)
                        self.store.unknow(name)
                        continue
                    new = old
                elif old and name in busy:
                    # Its jobs are still at the old place. The new one counts once they are gone.
                    new = dict(new, ssh=old["ssh"], root=old["root"])
                if new != old:
                    self.store.know(name, new)
                host = self.hosts.get(name)
                if not host or (host.settings["ssh"], host.settings["root"]) != (new["ssh"], new["root"]):
                    host = self.hosts[name] = Builders(name, new, self.connect(new["ssh"], new["root"], name))
                host.settings, host.missing = new, name not in found

    def poll(self, host):
        """Look after one builder: its load, its jobs and what must be cleaned up."""
        b = host.builder
        try:
            try:
                load, problem = b.call("load", reply_within=100), None
            except BuilderError as e:
                load, problem = None, e
            for attempt in self.remains(host):
                try:
                    state = b.cancel(attempt)
                    if state["state"] in FINISHED and state["clean"]:
                        self.locked(self.store.cleaned, host.name, attempt)
                except BuilderError as e:
                    log("%s: cannot clean up %s yet: %s" % (host.name, attempt, e))
            for job in self.on(host):
                self.attend(host, job)
        except ConnectionLost as e:
            return self.unreachable(host, e)
        with self.changed:
            if problem:
                log("%s: %s" % (host.name, problem))
            if not host.online:
                log("%s is online" % host.name)
            host.failures, host.online = 0, True
            if load:
                host.size = load.pop("cpus"), load.pop("memory")
                if self.current(host):
                    self.store.looked(host.name, self.now() // SLOT * SLOT, host.size[0], load["busy_cpus"], load["own_cpus"],
                                      host.size[1], host.size[1] - load["memory_free"], load["io_pressure"])
            # Remains of old jobs use room that nobody counts, so they go first.
            host.load = Load(**load) if load and not self.store.to_clean(host.name) else None
            host.measured = self.now()
            victim = self.relieve(host)
            self.changed.notify_all()
        try:
            if victim:
                b.cancel(victim["attempt"])
            if self.now() - host.expired > 86400:
                b.call("expire", days=KEEP_DAYS, reply_within=600)
                host.expired = self.now()
        except (ConnectionLost, BuilderError) as e:
            log("%s: %s" % (host.name, e))

    def locked(self, action, *args):
        with self.lock:
            return action(*args)

    def current(self, host):
        """False when the builder was removed or has moved. Then its old address says nothing about its jobs."""
        return self.hosts.get(host.name) is host

    def on(self, host):
        with self.lock:
            return [j for j in self.store.holding() if j["host"] == host.name and j["attempt"] not in self.starting
                    and self.current(host)]

    def remains(self, host):
        with self.lock:
            return self.store.to_clean(host.name) if self.current(host) else []

    def relieve(self, host):
        """When memory runs low in spite of all limits, stop the newest job. Never someone else's work."""
        jobs = self.on(host)
        if host.load is None:
            return None
        outside = max(0, host.load.busy_cpus - host.load.own_cpus)
        for job in jobs:
            if job["quiet"] and job["state"] == "running" and outside > max(1, host.size[0] * 0.1):
                self.store.noisy(job["id"])
        if host.load.memory_free >= host.settings["spare_memory_mb"] / 2 or not jobs or any(j["cancel"] for j in jobs):
            return None
        self.store.stop(jobs[-1]["id"], "stopped by the balancer: %s was running out of memory" % host.name)
        return jobs[-1]

    def unreachable(self, host, error):
        with self.changed:
            host.failures += 1
            if self.current(host):
                self.store.missed(host.name, self.now() // SLOT * SLOT)
            if host.failures < OFFLINE_AFTER:
                return
            if host.online or host.failures == OFFLINE_AFTER:
                log("%s is offline: %s" % (host.name, error))
            host.online, host.load = False, None
            for job in self.on(host):
                if job["state"] != "lost":
                    self.store.move(job["id"], job["state"], "lost", self.now(), attempt=job["attempt"],
                                    reason="%s does not answer" % host.name)
                elif self.now() - job["lost_since"] > LOST_AFTER:
                    self.give_up(job, "%s did not come back" % host.name)
            self.changed.notify_all()

    def give_up(self, job, reason):
        """End a job whose builder is out of reach. If that ever returns, the remains are removed first."""
        self.store.must_clean(job["host"], job["attempt"])
        self.end(job, "infra", None, reason)

    # ---- one job

    def attend(self, host, job):
        """Bring one started job up to date with what its builder says."""
        b, attempt = host.builder, job["attempt"]
        try:
            state = b.status(attempt)
            if state["state"] == "unknown" and job["state"] == "launching":
                # Forbid the start for good. Only then is it safe to start elsewhere.
                state = b.cancel(attempt)
                if state["state"] == "cancelled" and state["clean"]:
                    return self.again(job, "the start on %s did not complete" % host.name)
                return
            if state["state"] == "unknown":
                return self.finish(host, job, "infra", None, "%s has no record of the job" % host.name)
            if state["state"] == "lost" or (state["state"] == "running" and job["cancel"]) or not state.get("clean", True):
                try:
                    state = b.cancel(attempt)
                    failed = state["state"] == "lost" or not state.get("clean", True)
                except BuilderError as e:
                    log("%s: cannot stop %s: %s" % (host.name, attempt, e))
                    failed = True
                if failed:
                    if self.now() - self.locked(self.store.unclean, job["id"], self.now()) > UNCLEAN_AFTER:
                        self.locked(self.store.must_clean, host.name, attempt)
                        self.finish(host, job, "infra", None, "cleanup did not finish on %s" % host.name)
                    return
        except BuilderError as e:
            return log("%s: %s: %s" % (host.name, attempt, e))
        if state["state"] == "running" and job["state"] != "running":
            with self.changed:
                try:
                    self.store.move(job["id"], job["state"], "running", self.now(), attempt=attempt)
                except WrongState as e:
                    return log(str(e))
                self.changed.notify_all()
        if state["state"] not in FINISHED or not state["clean"]:
            return
        if state["state"] != "cancelled":
            return self.finish(host, job, state["state"], state, state.get("reason"))
        if state.get("was_lost"):
            self.finish(host, job, "infra", state, "the job's supervisor died, for example in a restart of %s" % host.name)
            return
        now = self.locked(self.store.get, job["id"])  # a cancel may have come in meanwhile
        if now["cancel"] and not now["stopped"]:
            self.finish(host, job, "cancelled", state, None)
        else:
            self.finish(host, job, "infra", state, now["stopped"] or "the job was stopped on %s" % host.name)

    def finish(self, host, job, new, result, reason):
        self.save_log(host, job)
        with self.lock:
            self.end(job, new, result, reason)

    def end(self, job, new, result, reason):
        try:
            self.store.move(job["id"], job["state"], new, self.now(), result=result, reason=reason, attempt=job["attempt"])
        except WrongState as e:
            return log(str(e))
        shutil.rmtree(self.snapshot(job["id"]), ignore_errors=True)
        log("%s %s%s" % (job["id"], new, ": " + reason if reason else ""))
        self.changed.notify_all()

    def save_log(self, host, job):
        """Keep the end of the log here, in case the builder goes away."""
        data, offset = b"", 0
        try:
            while True:
                piece = host.builder.log(job["attempt"], offset)
                if not piece:
                    break
                offset += len(piece)
                data = (data + piece)[-200000:]
        except (ConnectionLost, BuilderError) as e:
            data += ("\n[the rest of the log could not be read: %s]\n" % e).encode()
        with open(self.log_path(job["id"]), "wb") as f:
            f.write(data)

    def again(self, job, reason):
        """The job certainly never ran: queue it again, unless that is pointless."""
        with self.changed:
            seen, job = job, self.store.get(job["id"])
            if (job["attempt"], job["state"]) != (seen["attempt"], seen["state"]):
                return  # someone else was faster, and it may have started again
            if job["cancel"]:
                self.end(job, "infra" if job["stopped"] else "cancelled", None, job["stopped"])
            elif job["tries"] >= MAX_TRIES:
                self.end(job, "infra", None, "could not start it in %d tries; last: %s" % (MAX_TRIES, reason))
            else:
                self.store.move(job["id"], job["state"], "queued", self.now(), reason=reason)
                self.changed.notify_all()

    def view(self):
        """What the scheduler needs to know."""
        now, drained = self.now(), self.store.drained()
        hosts = [h.view(now, h.name in drained) for h in self.hosts.values()]
        running = [(as_job(j), j["host"]) for j in self.store.holding()]
        return hosts, running, now

    def schedule(self):
        """Start every queued job that has room now."""
        self.reload()
        self.drop_unwanted()
        while True:
            with self.changed:
                hosts, running, now = self.view()
                choice = choose([as_job(j) for j in self.store.queued()], hosts, running, now)
                if not choice:
                    return
                job, where = choice
                started = self.store.move(job.id, "queued", "launching", now, host=where.name)
                if job.quiet and not is_quiet(where, [j for j, name in running if name == where.name]):
                    self.store.noisy(job.id)
                self.starting.add(started["attempt"])
                self.changed.notify_all()
                host = self.hosts[where.name]
            self.spawn(self.launch, host, started)

    def drop_unwanted(self):
        """Cancel waiting jobs that nobody has asked about for long: whoever sent them has probably quit."""
        with self.changed:
            now = self.now()
            if not 0 <= now - self.round <= ASLEEP:
                self.asked = {}  # the balancer or its computer was down, so begin again
            self.round = now
            queued = self.store.queued()
            self.asked = {j["id"]: self.asked.get(j["id"], now) for j in queued}
            for job in queued:
                if now - self.asked[job["id"]] >= UNWANTED and not job["keep"]:
                    self.store.move(job["id"], "queued", "cancelled", now, reason="nobody asked about it for %d hours while it "
                                    "waited; submit it again if it is still needed" % (UNWANTED / 3600))
                    shutil.rmtree(self.snapshot(job["id"]), ignore_errors=True)
                    self.changed.notify_all()

    def launch(self, host, job):
        try:
            self.start(host, job)
        except Exception:
            log(traceback.format_exc())  # poll finds out what became of it
        finally:
            with self.changed:
                self.starting.discard(job["attempt"])
                self.changed.notify_all()

    def start(self, host, job):
        b, attempt = host.builder, job["attempt"]
        try:
            snap = Frozen(self.snapshot(job["id"]))
        except (OSError, ValueError) as e:
            with self.lock:
                return self.end(job, "infra", None, "the saved snapshot is unreadable: %s" % e)
        who = b.who(attempt, job["project"], snap, job["name"])
        try:
            retry(lambda: b.prepare(attempt, job["project"], snap, job["fresh"], job["name"]), attempts=2)
            now = self.locked(self.store.get, job["id"])
            if now["cancel"] or (now["state"], now["attempt"]) != ("launching", attempt):
                raise BuilderError("cancelled", "no longer wanted")  # cancelled, or the builder was removed
        except (ConnectionLost, BuilderError) as e:
            with self.lock:
                host.load = None  # look at this builder again before giving it more
            try:
                b.abandon(who)
            except (ConnectionLost, BuilderError):
                self.locked(self.store.must_clean, host.name, attempt)
            return self.again(job, "%s: %s" % (host.name, e))
        try:
            retry(lambda: b.launch(who, snap, job["command"], job["cpus"], job["memory_mb"], job["timeout"], job["setup"]))
        except (ConnectionLost, BuilderError) as e:
            return log("%s: start of %s is uncertain: %s" % (host.name, attempt, e))  # poll finds out
        try:
            with self.changed:
                self.store.move(job["id"], "launching", "running", self.now(), attempt=attempt)
                self.changed.notify_all()
        except WrongState:  # the builder was removed meanwhile, so nobody else will stop it
            b.cancel(attempt)

    def tidy(self):
        with self.lock:
            for id in self.store.forget(self.now() - KEEP_DAYS * 86400):
                if os.path.exists(self.log_path(id)):
                    os.unlink(self.log_path(id))

    # ---- requests. Each returns something JSON can hold.

    def op_ping(self, r):
        return {"version": VERSION, "pid": os.getpid()}

    def op_submit(self, r):
        cwd, name, commit = r["checkout"], r.get("job") or "ci", r.get("commit")
        root = checkout(cwd)
        if not root:
            raise Problem("not inside a git repository")
        check_name(root, kinds=("Cc", "Cs"))  # invisible ones, such as in emoji, do no harm here
        project, spec, allow = config.load(root, name, commit)
        wanted = [r["host"]] if r.get("host") else spec["hosts"]
        for host in wanted or ():
            if host not in self.hosts:
                raise Problem("no builder is called %r; there are: %s" % (host, ", ".join(sorted(self.hosts)) or "none"))
        id = new_attempt()
        job = Job(id, project, spec["cpus"], spec["memory_mb"], self.now(), wanted and tuple(wanted))
        with self.lock:
            hosts = self.view()[0]
        if not any(project in h.projects for h in hosts):
            raise Problem("no builder accepts project %r yet; see RULES.md, Adding a project" % project)
        if never_fits(job, hosts):
            raise Problem("no builder that may run this job is big enough for %g CPUs and %d MB" % (job.cpus, job.memory))
        try:
            with Snapshot(root, commit=commit, allow=allow, scratch=self.home + "/tmp") as snap:
                snap.save(self.snapshot(id))
                with self.changed:
                    known, new = self.store.add(
                        id, now=self.now(), project=project, checkout=snap.root, name=name, tree=snap.tree, head=snap.head,
                        command=spec["command"], setup=spec["setup"], cpus=spec["cpus"], memory_mb=spec["memory_mb"],
                        timeout=spec["timeout_minutes"] * 60, hosts=wanted, fresh=bool(r.get("fresh")), quiet=spec["quiet"],
                        keep=bool(r.get("keep")))
                    self.asked[known] = self.now()
                    self.changed.notify_all()
        except BaseException:
            shutil.rmtree(self.snapshot(id), ignore_errors=True)
            raise
        if not new:
            shutil.rmtree(self.snapshot(id), ignore_errors=True)
        return dict(self.describe(self.locked(self.store.get, known)), new=new, warnings=snap.warnings)

    def describe(self, job):
        job = dict(job, log=self.log_path(job["id"]) if os.path.exists(self.log_path(job["id"])) else None, waiting=[])
        with self.lock:
            job["messages"] = len(self.store.messages([job["checkout"]]))
            if job["host"] in self.hosts:
                h = self.hosts[job["host"]]
                job["builder_log"] = "%s:%s/jobs/%s/log" % (h.name, os.path.join("~", h.settings["root"]), job["attempt"])
            if job["state"] == "queued":
                hosts, running, now = self.view()
                job["waiting"] = explain(as_job(job), hosts, running, now)
        return job

    def find(self, r):
        with self.lock:
            job = self.store.get(r["id"])
            if not job:
                raise Problem("no such job: %s" % r["id"])
            self.asked[job["id"]] = self.now()
        return job

    def op_status(self, r):
        return self.describe(self.find(r))

    def op_piece(self, r):
        """A piece of the whole log, straight from the builder."""
        job = self.find(r)
        if not job["attempt"] or not job["host"]:
            raise Problem("the job has not started, so there is no log")
        with self.lock:
            host = self.hosts.get(job["host"])
        if not host:
            raise Problem("the whole log cannot be read: builder %s was removed. What is saved: cib log %s" % (job["host"], job["id"]))
        try:
            return base64.b64encode(host.builder.log(job["attempt"], int(r["offset"]))).decode()
        except (ConnectionLost, BuilderError) as e:
            raise Problem("the whole log cannot be read: %s. What is saved: cib log %s" % (e, job["id"]))

    def op_wait(self, r):
        """Answer when the job ends, or after some seconds. Callers ask again."""
        end = time.monotonic() + min(float(r.get("seconds", 25)), 60)
        with self.changed:
            while True:
                job = self.find(r)
                left = end - time.monotonic()
                if job["state"] in ENDED or left <= 0:
                    return self.describe(job)
                self.changed.wait(left)

    def op_cancel(self, r):
        with self.changed:
            self.find(r)
            job = self.store.cancel(r["id"], self.now())
            if job["state"] == "cancelled":
                shutil.rmtree(self.snapshot(job["id"]), ignore_errors=True)
            self.changed.notify_all()
        return self.describe(job)

    def op_list(self, r):
        jobs = self.locked(self.store.all)
        if r.get("checkout"):
            here = os.path.realpath(r["checkout"])
            jobs = [j for j in jobs if here == j["checkout"] or here.startswith(j["checkout"] + "/")]
            with self.lock:
                self.asked.update((j["id"], self.now()) for j in jobs)
        return [self.describe(j) for j in jobs[-int(r.get("limit", 20)):]]

    def op_same(self, r):
        """Does the checkout still hold the files that the job tested?"""
        job = self.find(r)
        with Snapshot(job["checkout"], scratch=self.home + "/tmp", check=False) as snap:
            return snap.tree == job["tree"]

    def op_tell(self, r):
        """Leave a message for the agents of a checkout, or for the balancer's maintainer."""
        text = r["text"].encode(errors="replace").decode()
        if not text.strip():
            raise Problem("the message is empty")
        if len(text) > LONGEST:
            raise Problem("a message can have at most %d characters; name a file instead" % LONGEST)
        sender, receiver = place(r["folder"]), place(r["to"]) if r.get("to") is not None else MAINTAINER
        with self.changed:
            self.store.tell(self.now(), sender, receiver, text)
            self.changed.notify_all()
        return {}

    def op_inbox(self, r):
        """Messages for a folder. They stay new until op_read. With seconds, wait that long for one."""
        receivers = [place(r["folder"])] + ([MAINTAINER] if r.get("maintainer") else [])
        end = time.monotonic() + min(float(r.get("seconds", 0)), 60)
        with self.changed:
            while True:
                found = self.store.messages(receivers, bool(r.get("all")))
                left = end - time.monotonic()
                if left <= 0 or not all(m["seen"] for m in found):
                    return found
                self.changed.wait(left)

    def op_read(self, r):
        self.locked(self.store.seen, r["ids"])
        return {}

    def op_hosts(self, r):
        with self.lock:
            hosts, running, now = self.view()
            return [{"name": h.name, "online": self.hosts[h.name].online, "drained": h.drained,
                     "projects": sorted(h.projects), "size": self.hosts[h.name].size,
                     "load": h.load and h.load._asdict(), "root": self.hosts[h.name].settings["root"],
                     "to_clean": self.store.to_clean(h.name),
                     "jobs": [j.id for j, name in running if name == h.name]} for h in hosts]

    def op_history(self, r):
        """Average load by builder in at most 25 periods, and the jobs that ran in each."""
        hours, now = float(r.get("hours", 24)), self.now()
        if not 0 < hours <= KEEP_DAYS * 24:
            raise Problem("hours must be more than 0 and at most %d" % (KEEP_DAYS * 24))
        length = max(1, math.ceil(hours * 3600 / 24 / SLOT)) * SLOT
        since = (now - hours * 3600) // length * length
        with self.lock:
            looks, jobs = self.store.history(since), self.store.all()
            names = {row["host"] for row in looks} | set(self.hosts)
        if r.get("host") and r["host"] not in names:
            raise Problem("no builder is called %r" % r["host"])
        found = {}
        for name in sorted([r["host"]] if r.get("host") else names):
            mine = [row for row in looks if row["host"] == name]
            found[name] = [self.period(at, length, [row for row in mine if at <= row["at"] < at + length],
                                       [j for j in jobs if j["host"] == name and j["started"]
                                        and j["started"] < at + length and (j["finished"] or now) >= at])
                           for at in range(int(mine[0]["at"] // length * length), int(now) + 1, length)] if mine else []
        return found

    @staticmethod
    def period(at, length, rows, jobs):
        measured = [row for row in rows if row["looks"]]
        looks = sum(row["looks"] for row in rows)

        def average(key):
            """Each slot counts the same: there are more looks while a job runs than on an idle builder."""
            return round(sum(row[key] / row["looks"] for row in measured) / len(measured), 2) if measured else None
        offline = sum(row["missed"] / (row["looks"] + row["missed"]) for row in rows) / len(rows) if rows else None
        return {"at": at, "seconds": length, "looks": looks, "offline": offline,
                "cpus": measured[-1]["cpus"] if looks else None, "busy_cpus": average("busy"), "own_cpus": average("own"),
                "memory": measured[-1]["memory"] if looks else None, "memory_used": average("used"),
                "io_pressure": average("waiting"),
                "jobs": [{k: j[k] for k in ("id", "project", "name", "state")} for j in jobs]}

    def known_host(self, r):
        if r["name"] not in self.hosts:
            raise Problem("no builder is called %r" % r["name"])
        return r["name"]

    def op_drain(self, r):
        with self.changed:
            self.store.drain(self.known_host(r), bool(r.get("on", True)))
            self.changed.notify_all()
        return {}

    def op_remove(self, r):
        """Forget a builder. With force, also one that is dead and still has jobs."""
        with self.changed:
            name = self.known_host(r)
            jobs = [j for j in self.store.holding() if j["host"] == name]
            if jobs and not r.get("force"):
                raise Problem("%s still has jobs: %s. Wait for them, cancel them, or use --force if it is dead"
                              % (name, ", ".join(j["id"] for j in jobs)))
            path = os.path.join(self.hosts_folder, name + ".toml")
            if os.path.exists(path):
                os.unlink(path)
            for job in jobs:
                self.give_up(job, "builder %s was removed" % name)
            self.store.drain(name, False)
            self.store.unknow(name)
            del self.hosts[name]
            hosts = self.view()[0]
            stuck = [j["id"] for j in self.store.queued() if never_fits(as_job(j), hosts)]
            self.changed.notify_all()
        return {"ended": [j["id"] for j in jobs], "stuck": stuck}

    def answer(self, request):
        try:
            if request.get("v") != VERSION:
                raise Problem("this balancer speaks version %d" % VERSION)
            op = getattr(self, "op_" + str(request.get("op")), None)
            if not op:
                raise Problem("unknown operation %r" % request.get("op"))
            return {"ok": op(request)}
        except (Problem, SnapshotError, config.ConfigError) as e:
            return {"error": str(e)}
        except Exception as e:
            log(traceback.format_exc())
            return {"error": "internal error in the balancer: %s: %s" % (type(e).__name__, e)}

    # ---- running for real

    def watch(self, host):
        while self.current(host):
            try:
                self.poll(host)
            except Exception:
                log(traceback.format_exc())
            time.sleep(3 if self.on(host) else 10)

    def work(self):
        watched = set()
        while True:
            try:
                self.schedule()
                with self.lock:
                    fresh = [h for h in self.hosts.values() if h not in watched]
                    watched = set(self.hosts.values())
                for host in fresh:
                    threading.Thread(target=self.watch, args=(host,), daemon=True).start()
                self.tidy()
            except Exception:
                log(traceback.format_exc())
            with self.changed:
                self.changed.wait(2)

    def listen(self):
        """Open the socket. Nobody but this user may connect."""
        path = self.home + "/socket"
        if os.path.exists(path):
            os.unlink(path)  # left by an earlier run: the lock says that nobody uses it

        class Handler(socketserver.StreamRequestHandler):
            def handle(handler):
                try:
                    reply = self.answer(json.loads(handler.rfile.readline()))
                except ValueError:
                    reply = {"error": "a request is one line of JSON"}
                try:
                    handler.wfile.write(json.dumps(reply).encode() + b"\n")
                except OSError:
                    pass  # the caller left

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads, request_queue_size = True, 64
        old = os.umask(0o177)
        server = Server(path, Handler)
        os.umask(old)
        return server

    def serve(self):
        server = self.listen()
        threading.Thread(target=self.work, daemon=True).start()
        log("ready")
        server.serve_forever()


def checkout(folder):
    """The top folder of the checkout that this folder is in, or None."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=folder, env=env, capture_output=True)
    return None if top.returncode else os.fsdecode(top.stdout[:-1])  # the name itself may end in a newline


def place(folder):
    """Where messages for this folder go: its checkout, or the folder itself outside of one."""
    if not os.path.isdir(folder):
        raise Problem("there is no folder %r" % folder)
    try:
        path = checkout(folder) or os.path.realpath(folder)
    except OSError as e:
        raise Problem("cannot use the folder %r: %s" % (folder, e.strerror))
    check_name(path)
    return path


def check_name(path, **kinds):
    """Refuse what cannot be printed as it is, or given back to a command."""
    if plain(path, **kinds) != path:
        raise Problem("this does not work for a folder with such characters in its name: %r" % path)


def as_job(j):
    return Job(j["id"], j["project"], j["cpus"], j["memory_mb"], j["submitted"], j["hosts"] and tuple(j["hosts"]), j["quiet"],
               (j["checkout"], j["name"]))
