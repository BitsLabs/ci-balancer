"""Decides which queued job starts next, and on which host. Pure logic, no side effects."""
from typing import NamedTuple, Optional

QUIET_WAIT = 1800   # seconds a timing job waits for a quiet host before it runs anyway
SMALL_LOAD = 0.5    # CPUs that outside work may use without being counted; some is always there
MAX_IO = 40         # percent of time in which something waited for the disk


class Load(NamedTuple):
    """What a host measured. "own" is the part used by the balancer's jobs. Memory is in MB."""
    busy_cpus: float
    own_cpus: float
    memory_free: float
    own_memory: float
    disk_free: float    # 0 to 1
    io_pressure: float  # percent


class Host(NamedTuple):
    name: str
    cpus: int
    memory: int
    projects: frozenset
    online: bool
    load: Optional[Load]
    spare_cpus: float = 1
    spare_memory: int = 4096
    spare_disk: float = 0.15
    drained: bool = False
    jobs_per_project: int = 1  # how many jobs of one project may run at once


class Job(NamedTuple):
    id: object
    project: str
    cpus: float
    memory: int
    submitted: float
    hosts: Optional[tuple] = None  # None: any host that allows the project
    quiet: bool = False            # it measures time, so nothing else should run beside it
    workspace: Optional[tuple] = None  # which checkout and job; two jobs never use one workspace at once


def limits(host):
    """The most that all jobs together may ever use."""
    return host.cpus - host.spare_cpus, host.memory - host.spare_memory


def room(host, running):
    """CPUs and memory for one more job, after spare room, running jobs and outside work."""
    cpus, memory = limits(host)
    load = host.load
    outside_memory = max(0, host.memory - load.memory_free - load.own_memory)
    return (cpus - outside(host) - max(sum(j.cpus for j in running), load.own_cpus),
            memory - outside_memory - max(sum(j.memory for j in running), load.own_memory))


def allowed(job, host):
    return job.project in host.projects and (job.hosts is None or host.name in job.hosts)


def big_enough(job, host):
    cpus, memory = limits(host)
    return job.cpus <= cpus and job.memory <= memory


def never_fits(job, hosts):
    """True when no host could run this job, even with nothing else on it."""
    return not any(allowed(job, h) and big_enough(job, h) for h in hosts)


def usable(host):
    return (host.online and not host.drained and host.load is not None and host.load.disk_free >= host.spare_disk
            and host.load.io_pressure <= MAX_IO)


def outside(host):
    """CPUs used by work that is not ours."""
    cpus = host.load.busy_cpus - host.load.own_cpus
    return cpus if cpus > SMALL_LOAD else 0


def is_quiet(host, on):
    return not on and outside(host) <= max(1, host.cpus * 0.1)


def wants_quiet(job, now):
    return job.quiet and now - job.submitted < QUIET_WAIT


def own_project(job, host, on):
    """Which job of its own project this one has to wait for, or None."""
    others = [j for j in on if j.project == job.project]
    if any(j.workspace == job.workspace for j in others if job.workspace):
        return "the same job of this checkout is running"
    if len(others) >= host.jobs_per_project:
        return ("another job of %s is running" if len(others) == 1 else "%d jobs of %%s are running" % len(others)) % job.project


def obstacle(job, host, on, free, now):
    """Why this job cannot start on this usable host now, or None."""
    if any(j.quiet for j in on):
        return "kept quiet for another job"
    if own_project(job, host, on):
        return own_project(job, host, on)
    if job.cpus > free[0] or job.memory > free[1]:
        return "%.1f CPUs and %d MB free, needs %g and %d" % (max(0, free[0]), max(0, free[1]), job.cpus, job.memory)
    if wants_quiet(job, now) and not is_quiet(host, on):
        return "waiting for it to become quiet"


def worth_holding(job, host, on, now):
    """Would the job start here if the balancer gave this host nothing else for a while?"""
    if own_project(job, host, on):
        return False  # it waits for its own project, not for room
    cpus, memory = limits(host)
    outside_memory = max(0, host.memory - host.load.memory_free - host.load.own_memory)
    return (job.cpus <= cpus - outside(host) and job.memory <= memory - outside_memory
            and (not wants_quiet(job, now) or is_quiet(host, [])))


def explain(job, hosts, running, now):
    """One line for each host that may run the job: what the job waits for there."""
    lines = []
    for host in hosts:
        if not allowed(job, host):
            continue
        load, on = host.load, [j for j, name in running if name == host.name]
        if not host.online:
            why = "offline"
        elif host.drained:
            why = "drained"
        elif load is None:
            why = "load unknown"
        elif not big_enough(job, host):
            why = "too small"
        elif load.disk_free < host.spare_disk:
            why = "only %d%% of the disk is free" % (load.disk_free * 100)
        elif load.io_pressure > MAX_IO:
            why = "disk overloaded"
        else:
            why = obstacle(job, host, on, room(host, on), now) or "next in line, or behind earlier jobs"
        lines.append("%s: %s" % (host.name, why))
    return lines


def choose(queued, hosts, running, now):
    """The next (job, host) to start, or None.

    running: (job, host name) pairs.
    """
    on = {h.name: [j for j, name in running if name == h.name] for h in hosts}
    free = {h.name: room(h, on[h.name]) for h in hosts if usable(h)}
    held = set()
    for job in sorted(queued, key=lambda j: j.submitted):  # first come, first served
        possible = [h for h in hosts if h.name in free and h.name not in held and allowed(job, h) and big_enough(job, h)]
        emptiest_first = sorted(possible, key=lambda h: free[h.name], reverse=True)
        for host in emptiest_first:
            if obstacle(job, host, on[host.name], free[host.name], now) is None:
                return job, host
        # Later jobs must not take the room it waits for. For a timing job one host is enough: it keeps that empty.
        useful = [h.name for h in emptiest_first if worth_holding(job, h, on[h.name], now)]
        if useful and wants_quiet(job, now):
            held.add(useful[0])
        else:
            held.update(useful)
    return None
