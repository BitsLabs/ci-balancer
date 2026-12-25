"""The saved queue. Every change is on disk before the daemon acts on it."""
import json
import os
import sqlite3

ENDED = ("passed", "failed", "cancelled", "timeout", "infra")
NEXT = {
    "queued": ("launching", "cancelled", "infra"),
    # A launch whose reply got lost may have ended already. It goes back to the
    # queue only when it certainly never started.
    "launching": ("queued", "running", "lost") + ENDED,
    "running": ("lost",) + ENDED,
    "lost": ("running",) + ENDED,  # the host came back, or was removed
}
SAME = ("project", "checkout", "name", "tree", "head", "command", "cpus", "memory_mb", "timeout", "hosts", "fresh", "quiet", "setup")
TABLE = """CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, checkout TEXT NOT NULL, name TEXT NOT NULL, tree TEXT NOT NULL,
    head TEXT NOT NULL, command TEXT NOT NULL, cpus REAL NOT NULL, memory_mb REAL NOT NULL, timeout REAL NOT NULL,
    hosts TEXT NOT NULL, fresh INTEGER NOT NULL, quiet INTEGER NOT NULL, submitted REAL NOT NULL, state TEXT NOT NULL, cancel INTEGER NOT NULL DEFAULT 0,
    host TEXT, attempt TEXT, tries INTEGER NOT NULL DEFAULT 0, started REAL, lost_since REAL,
    unclean_since REAL, finished REAL,
    reason TEXT, stopped TEXT, noisy INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT 'null',
    setup TEXT NOT NULL DEFAULT '', keep INTEGER NOT NULL DEFAULT 0)"""
NOTES = ("CREATE TABLE IF NOT EXISTS drained (host TEXT PRIMARY KEY)",
         # Between agents. Sender and receiver are folders; no receiver means the balancer's maintainer.
         "CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, sender TEXT NOT NULL, "
         "receiver TEXT NOT NULL, text TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0)",
         # Attempts the balancer gave up on. Their remains must go before the host gets new jobs.
         # Builders with their settings, so that their jobs can be followed when a host file vanishes.
         "CREATE TABLE IF NOT EXISTS known (host TEXT PRIMARY KEY, settings TEXT NOT NULL)",
         # What was measured, added up over some minutes: divide by "looks" for the average. "missed" looks got no answer.
         "CREATE TABLE IF NOT EXISTS looks (host TEXT, at REAL, looks INTEGER, missed INTEGER, cpus REAL, busy REAL, own REAL, "
         "memory REAL, used REAL, waiting REAL, PRIMARY KEY (host, at))",
         "CREATE TABLE IF NOT EXISTS unclean (host TEXT, attempt TEXT, PRIMARY KEY (host, attempt))")


class WrongState(Exception):
    """The job is not, or no longer, in the state the caller expected."""


class Store:
    def __init__(self, path):
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous = FULL")
        for table in (TABLE, *NOTES):
            self.db.execute(table)
        there = {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}
        for column in ("setup TEXT NOT NULL DEFAULT ''", "keep INTEGER NOT NULL DEFAULT 0"):
            if column.split()[0] not in there:  # made by an older version
                self.db.execute("ALTER TABLE jobs ADD COLUMN " + column)

    def close(self):
        self.db.close()

    def select(self, rest="", *values):
        jobs = [dict(row) for row in self.db.execute("SELECT * FROM jobs " + rest, values)]
        for job in jobs:
            job.update(hosts=json.loads(job["hosts"]), result=json.loads(job["result"]), cancel=bool(job["cancel"]),
                       fresh=bool(job["fresh"]), quiet=bool(job["quiet"]), noisy=bool(job["noisy"]), keep=bool(job["keep"]))
            for key in ("cpus", "memory_mb", "timeout"):
                if job[key] == int(job[key]):
                    job[key] = int(job[key])  # scripts compare it as text
        return jobs

    def add(self, id, now, keep=False, **job):
        """Queue a job. Returns (id, True), or (id of the same job, False) if that one is still active.

        With keep, it also waits while nobody asks about it.
        """
        job["hosts"] = json.dumps(job["hosts"])
        values = [job[k] for k in SAME]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            same = self.select("WHERE cancel = 0 AND state IN ('queued', 'launching', 'running') AND "
                               + " AND ".join(k + " = ?" for k in SAME), *values)
            if same:
                if keep:
                    self.db.execute("UPDATE jobs SET keep = 1 WHERE id = ?", (same[0]["id"],))
                return same[0]["id"], False
            self.db.execute("INSERT INTO jobs (id, submitted, keep, state, %s) VALUES (?, ?, ?, 'queued'%s)"
                            % (", ".join(SAME), ", ?" * len(SAME)), [id, now, keep, *values])
            return id, True

    def move(self, id, old, new, now, host=None, result=None, reason=None, attempt=None):
        """Change a job's state, but only from the state the caller saw. Returns the job.

        With attempt, also only while that try is the current one.
        """
        if new not in NEXT.get(old, ()):
            raise WrongState("a job cannot go from %s to %s" % (old, new))
        changes, only = {"state": new, "reason": reason}, ""
        if new == "launching":
            if not host:
                raise ValueError("no host given")
            tries = (self.get(id) or {"tries": 0})["tries"] + 1
            changes.update(host=host, started=now, tries=tries, attempt="%s-%d" % (id, tries))
        if new == "queued":
            changes.update(host=None)
            only = " AND cancel = 0"
        if new == "lost":
            changes.update(lost_since=now)
        if new in ENDED:
            changes.update(finished=now, result=json.dumps(result))
        if attempt:
            only += " AND attempt = ?"
        done = self.db.execute("UPDATE jobs SET %s WHERE id = ? AND state = ?%s"
                               % (", ".join(k + " = ?" for k in changes), only), [*changes.values(), id, old, *([attempt] if attempt else [])])
        if not done.rowcount:
            raise WrongState("job %s is not %s" % (id, old))
        return self.get(id)

    def stop(self, id, reason):
        """The balancer itself ends a started job."""
        self.db.execute("UPDATE jobs SET cancel = 1, stopped = ? WHERE id = ? AND cancel = 0 AND "
                        "state IN ('launching', 'running', 'lost')", (reason, id))

    def cancel(self, id, now):
        """End a queued job, or note that a started one must be stopped. Returns the job."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("UPDATE jobs SET state = 'cancelled', finished = ? WHERE id = ? AND state = 'queued'", (now, id))
            self.db.execute("UPDATE jobs SET cancel = 1 WHERE id = ? AND state IN ('launching', 'running', 'lost')", (id,))
        return self.get(id)

    def get(self, id):
        return next(iter(self.select("WHERE id = ?", id)), None)

    def all(self):
        return self.select("ORDER BY submitted, rowid")

    def queued(self):
        return self.select("WHERE state = 'queued' ORDER BY submitted, rowid")

    def holding(self):
        """Jobs that use room on a host. A lost one may still be running there."""
        return self.select("WHERE state IN ('launching', 'running', 'lost') ORDER BY started, rowid")

    def unclean(self, id, now):
        """Cleaning up failed. Returns when it failed for the first time."""
        self.db.execute("UPDATE jobs SET unclean_since = ? WHERE id = ? AND unclean_since IS NULL", (now, id))
        return self.get(id)["unclean_since"]

    def noisy(self, id):
        """Other work disturbed a job that measures time."""
        self.db.execute("UPDATE jobs SET noisy = 1 WHERE id = ?", (id,))

    def forget(self, before):
        """Delete jobs that ended, loads measured and messages sent before this time. Returns the IDs of the jobs."""
        self.db.execute("DELETE FROM messages WHERE at < ?", (before,))
        self.db.execute("DELETE FROM looks WHERE at < ?", (before,))
        old = [j["id"] for j in self.select("WHERE finished < ?", before)]
        for id in old:
            self.db.execute("DELETE FROM jobs WHERE id = ?", (id,))
        return old

    # ---- messages

    def tell(self, at, sender, receiver, text):
        self.db.execute("INSERT INTO messages (at, sender, receiver, text) VALUES (?, ?, ?, ?)", (at, sender, receiver, text))

    def messages(self, receivers, seen=False):
        """Messages for any of these receivers, oldest first; with seen, also those that were read."""
        return [dict(row, seen=bool(row["seen"])) for row in self.db.execute(
            "SELECT * FROM messages WHERE receiver IN (%s) AND seen <= ? ORDER BY id" % ", ".join("?" * len(receivers)),
            (*receivers, seen))]

    def seen(self, ids):
        self.db.executemany("UPDATE messages SET seen = 1 WHERE id = ?", [(id,) for id in ids])

    # ---- hosts

    def looked(self, host, at, cpus, busy, own, memory, used, waiting):
        self.db.execute("INSERT INTO looks VALUES (?, ?, 1, 0, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET looks = looks + 1, "
                        "cpus = excluded.cpus, memory = excluded.memory, busy = busy + excluded.busy, own = own + excluded.own, "
                        "used = used + excluded.used, waiting = waiting + excluded.waiting",
                        (host, at, cpus, busy, own, memory, used, waiting))

    def missed(self, host, at):
        self.db.execute("INSERT INTO looks VALUES (?, ?, 0, 1, 0, 0, 0, 0, 0, 0) ON CONFLICT DO UPDATE SET missed = missed + 1",
                        (host, at))

    def history(self, since):
        return [dict(row) for row in self.db.execute("SELECT * FROM looks WHERE at >= ? ORDER BY host, at", (since,))]

    def drain(self, host, on):
        self.db.execute("INSERT OR IGNORE INTO drained VALUES (?)" if on else "DELETE FROM drained WHERE host = ?", (host,))

    def drained(self):
        return {row[0] for row in self.db.execute("SELECT host FROM drained")}

    def know(self, host, settings):
        self.db.execute("INSERT OR REPLACE INTO known VALUES (?, ?)", (host, json.dumps(settings)))

    def unknow(self, host):
        self.db.execute("DELETE FROM known WHERE host = ?", (host,))

    def known(self):
        found = {name: json.loads(settings) for name, settings in self.db.execute("SELECT host, settings FROM known")}
        for settings in found.values():
            if settings.get("spare_cpus", 1) is None:
                settings["spare_cpus"] = 1  # an older version saved the default like this
            settings.setdefault("jobs_per_project", 1)  # and did not know this one
        return found

    def must_clean(self, host, attempt):
        self.db.execute("INSERT OR IGNORE INTO unclean VALUES (?, ?)", (host, attempt))

    def cleaned(self, host, attempt):
        self.db.execute("DELETE FROM unclean WHERE host = ? AND attempt = ?", (host, attempt))

    def to_clean(self, host):
        return [row[0] for row in self.db.execute("SELECT attempt FROM unclean WHERE host = ? ORDER BY attempt", (host,))]
