"""The saved queue: what it keeps, and which changes of state it allows."""
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cib.store import Store, WrongState  # noqa: E402


class StoreCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = t.name + "/db"
        self.s = self.open()

    def open(self):
        s = Store(self.path)
        self.addCleanup(s.close)
        return s

    def add(self, id="j1", store=None, **changes):
        job = dict(project="p", checkout="/src/p", name="ci", tree="t1", head="h1", command="make ci", cpus=2,
                   memory_mb=512, timeout=60, hosts=None, fresh=False, quiet=False, setup="", now=100)
        job.update(changes)
        return (store or self.s).add(id, **job)

    def states(self, store=None):
        return {j["id"]: j["state"] for j in (store or self.s).all()}


class Saving(StoreCase):
    def test_everything_is_there_after_a_restart(self):
        self.add(hosts=["x", "y"])
        self.add("j2", tree="t2", now=101)
        self.s.move("j1", "queued", "launching", host="x", now=110)
        self.s.move("j1", "launching", "running", now=111)
        before = self.s.all()
        self.s.close()
        again = self.open()
        self.assertEqual(again.all(), before)
        job = again.get("j1")
        self.assertEqual((job["state"], job["host"], job["hosts"], job["submitted"], job["started"], job["cpus"]),
                         ("running", "x", ["x", "y"], 100, 110, 2))

    def test_queue_of_an_older_version(self):
        self.add()
        for column in ("setup", "keep"):
            self.s.db.execute("ALTER TABLE jobs DROP COLUMN " + column)
        self.s.db.execute("DROP TABLE messages")
        self.s.close()
        self.s = self.open()
        self.assertEqual([self.s.get("j1")[k] for k in ("state", "setup", "keep")], ["queued", "", False])
        self.assertEqual(self.add("j2"), ("j1", False))
        self.assertEqual(self.s.messages([""]), [])

    def test_file_is_private(self):
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_unknown_job(self):
        self.assertIsNone(self.s.get("nope"))
        with self.assertRaises(WrongState):
            self.s.move("nope", "queued", "launching", host="x", now=1)

    def test_result_is_kept(self):
        self.add()
        self.s.move("j1", "queued", "launching", host="x", now=1)
        self.s.move("j1", "launching", "running", now=2)
        self.s.move("j1", "running", "failed", now=3, result={"exit_code": 2, "leftovers": ["é"]})
        job = self.open().get("j1")
        self.assertEqual((job["state"], job["finished"], job["result"]), ("failed", 3, {"exit_code": 2, "leftovers": ["é"]}))


class Repeats(StoreCase):
    def test_same_files_while_active_return_the_same_job(self):
        self.assertEqual(self.add(), ("j1", True))
        self.assertEqual(self.add("j2"), ("j1", False))
        self.assertEqual(list(self.states()), ["j1"])

    def test_anything_different_is_a_new_job(self):
        self.add()
        for n, change in enumerate((dict(tree="t2"), dict(head="h2"), dict(name="other"), dict(checkout="/src/q"),
                                    dict(command="make x"), dict(cpus=3), dict(hosts=["x"]), dict(fresh=True), dict(quiet=True),
                                    dict(project="q"), dict(memory_mb=600), dict(setup="make images"), dict(timeout=90))):
            self.assertEqual(self.add("n%d" % n, **change), ("n%d" % n, True), change)

    def test_finished_or_cancelled_jobs_are_not_reused(self):
        self.add()
        self.s.cancel("j1", now=5)
        self.assertEqual(self.add("j2"), ("j2", True))
        self.s.move("j2", "queued", "launching", host="x", now=6)
        self.s.cancel("j2", now=7)  # still stopping, but its result will not be a test result
        self.assertEqual(self.add("j3"), ("j3", True))

    def test_two_at_once_make_one_job(self):
        got, start = [], threading.Barrier(6)

        def submit(n):
            s = Store(self.path)
            start.wait()
            got.append(self.add("j%d" % n, store=s))
            s.close()
        threads = [threading.Thread(target=submit, args=(n,)) for n in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((len({id for id, _ in got}), sum(new for _, new in got), len(self.states())), (1, 1, 1))


class Looks(StoreCase):
    def test_looks_are_added_up_and_forgotten(self):
        self.s.looked("x", 300, cpus=8, busy=2, own=1, memory=100, used=40, waiting=10)
        self.s.looked("x", 300, cpus=8, busy=4, own=0, memory=100, used=60, waiting=30)
        self.s.missed("x", 300)
        self.s.missed("x", 600)
        self.s.looked("y", 600, cpus=4, busy=1, own=1, memory=50, used=5, waiting=0)
        x = {"host": "x", "at": 300, "looks": 2, "missed": 1, "cpus": 8, "busy": 6, "own": 1, "memory": 100, "used": 100, "waiting": 40}
        self.s.close()
        self.s = self.open()
        self.assertEqual(self.s.history(300)[0], x)
        self.assertEqual([(r["host"], r["at"], r["looks"], r["missed"]) for r in self.s.history(301)], [("x", 600, 0, 1), ("y", 600, 1, 0)])
        self.s.forget(600)
        self.assertEqual([r["at"] for r in self.s.history(0)], [600, 600])


class States(StoreCase):
    ALL = ("queued", "launching", "running", "lost", "passed", "failed", "cancelled", "timeout", "infra")
    ALLOWED = {
        "queued": {"launching", "cancelled", "infra"},
        "launching": {"queued", "running", "lost", "passed", "failed", "cancelled", "timeout", "infra"},
        "running": {"lost", "passed", "failed", "cancelled", "timeout", "infra"},
        "lost": {"running", "passed", "failed", "cancelled", "timeout", "infra"}}
    WAY = {"queued": [], "launching": ["launching"], "running": ["launching", "running"], "lost": ["launching", "lost"]}

    def at(self, id, state):
        self.add(id, tree=id)
        old = "queued"
        for new in self.WAY.get(state, ["launching", state]):
            self.s.move(id, old, new, now=1, **({"host": "x"} if new == "launching" else {}))
            old = new

    def test_only_these_changes_are_possible(self):
        for old in self.ALL:
            for new in self.ALL:
                id = old + "-" + new
                self.at(id, old)
                extra = {"host": "x"} if new == "launching" else {}
                if new in self.ALLOWED.get(old, ()):
                    self.s.move(id, old, new, now=2, **extra)
                    self.assertEqual(self.s.get(id)["state"], new)
                else:
                    with self.assertRaises(WrongState, msg=id):
                        self.s.move(id, old, new, now=2, **extra)
                    self.assertEqual(self.s.get(id)["state"], old)

    def test_a_job_that_moved_on_meanwhile_is_left_alone(self):
        self.at("a", "running")
        with self.assertRaises(WrongState):
            self.s.move("a", "launching", "failed", now=3)
        self.assertEqual(self.s.get("a")["state"], "running")

    def test_launching_needs_a_host(self):
        self.add()
        with self.assertRaises(ValueError):
            self.s.move("j1", "queued", "launching", now=1)
        self.assertEqual(self.s.get("j1")["state"], "queued")

    def test_cancel(self):
        for state, after, wanted in (("queued", "cancelled", False), ("launching", "launching", True),
                                     ("running", "running", True), ("lost", "lost", True), ("passed", "passed", False)):
            self.at(state, state)
            self.assertEqual(self.s.cancel(state, now=9)["state"], after)
            job = self.s.get(state)
            self.assertEqual((job["state"], job["cancel"]), (after, wanted), state)
        self.assertIsNone(self.s.cancel("nope", now=9))

    def test_cancelled_job_never_starts(self):
        """The scheduler chose it just before the cancel arrived."""
        self.add()
        self.s.cancel("j1", now=1)
        with self.assertRaises(WrongState):
            self.s.move("j1", "queued", "launching", host="x", now=2)

    def test_what_holds_room_on_a_host(self):
        for state in self.ALL:
            self.at(state, state)
        self.assertEqual({j["id"] for j in self.s.holding()}, {"launching", "running", "lost"})
        self.assertEqual([j["id"] for j in self.s.queued()], ["queued"])


class Tries(StoreCase):
    def test_each_try_has_its_own_attempt(self):
        """A late command for the first try must never touch the second."""
        self.add()
        self.assertEqual(self.s.move("j1", "queued", "launching", host="x", now=1)["attempt"], "j1-1")
        job = self.s.move("j1", "launching", "queued", now=2, reason="x went away")
        self.assertEqual((job["host"], job["reason"], job["tries"]), (None, "x went away", 1))
        job = self.s.move("j1", "queued", "launching", host="y", now=3)
        self.assertEqual((job["attempt"], job["host"], job["tries"]), ("j1-2", "y", 2))

    def test_only_the_current_try_can_change_a_job(self):
        self.add()
        self.s.move("j1", "queued", "launching", host="x", now=1)
        self.s.move("j1", "launching", "queued", now=2, attempt="j1-1")
        self.s.move("j1", "queued", "launching", host="x", now=3)
        with self.assertRaises(WrongState):
            self.s.move("j1", "launching", "queued", now=4, attempt="j1-1")
        self.assertEqual(self.s.get("j1")["state"], "launching")

    def test_cancelled_job_does_not_go_back_to_the_queue(self):
        self.add()
        self.s.move("j1", "queued", "launching", host="x", now=1)
        self.s.cancel("j1", now=2)
        with self.assertRaises(WrongState):
            self.s.move("j1", "launching", "queued", now=3)

    def test_stop_by_the_balancer_keeps_its_reason(self):
        self.add()
        self.s.move("j1", "queued", "launching", host="x", now=1)
        self.s.stop("j1", "memory ran low")
        job = self.s.get("j1")
        self.assertEqual((job["cancel"], job["stopped"]), (True, "memory ran low"))

    def test_stop_leaves_other_jobs_alone(self):
        self.add()  # it waits, so it uses no memory
        self.s.stop("j1", "memory ran low")
        self.assertEqual((self.s.get("j1")["cancel"], self.s.get("j1")["stopped"]), (False, None))
        self.s.move("j1", "queued", "launching", host="x", now=1)
        self.s.cancel("j1", now=2)
        self.s.stop("j1", "memory ran low")  # the user was first
        self.assertEqual((self.s.get("j1")["cancel"], self.s.get("j1")["stopped"]), (True, None))

    def test_holding_is_in_order_of_start(self):
        for id, start in (("j1", 9), ("j2", 5)):
            self.add(id, tree=id)
            self.s.move(id, "queued", "launching", host="x", now=start)
        self.assertEqual([j["id"] for j in self.s.holding()], ["j2", "j1"])

    def test_when_it_was_lost(self):
        self.add()
        self.s.move("j1", "queued", "launching", host="x", now=1)
        self.assertEqual(self.s.move("j1", "launching", "lost", now=7)["lost_since"], 7)


class HostNotes(StoreCase):
    def test_drained_hosts_and_unfinished_cleanups_survive_a_restart(self):
        self.s.drain("x", True)
        self.s.drain("y", True)
        self.s.drain("y", False)
        for host, attempt in (("x", "a1"), ("x", "a1"), ("x", "a2"), ("y", "a3")):
            self.s.must_clean(host, attempt)
        self.s.cleaned("x", "a1")
        again = self.open()
        self.assertEqual((again.drained(), again.to_clean("x"), again.to_clean("y")), ({"x"}, ["a2"], ["a3"]))

    def test_old_jobs_are_forgotten(self):
        for id, when in (("old", 10), ("new", 1000)):
            self.add(id, tree=id, now=1)
            self.s.cancel(id, now=when)
        self.add("waiting", tree="w", now=1)
        self.assertEqual(self.s.forget(before=500), ["old"])
        self.assertEqual(set(self.states()), {"new", "waiting"})


if __name__ == "__main__":
    unittest.main()
