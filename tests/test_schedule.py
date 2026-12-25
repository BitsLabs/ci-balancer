"""Which job starts where. No clock, builder or database: everything is passed in."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cib.schedule import HOLD_AFTER, QUIET_WAIT, Host, Job, Load, choose, explain, never_fits, room  # noqa: E402

GB = 1024


def host(name="h", cpus=16, memory=32 * GB, projects=("a", "b", "c", "x", "y"), online=True, load=(), **limits):
    values = dict(busy_cpus=0, own_cpus=0, memory_free=memory, own_memory=0, disk_free=0.5, io_pressure=0)
    values.update(load)
    return Host(name, cpus, memory, frozenset(projects), online, Load(**values), **limits)


def job(id, project="a", cpus=2, memory=GB, submitted=0, hosts=None, quiet=False):
    return Job(id, project, cpus, memory, submitted, hosts, quiet)


def pick(queued, hosts, running=(), last_start=None, now=0):
    chosen = choose(queued, hosts, running, last_start or {}, now)
    return chosen and (chosen[0].id, chosen[1].name)


class Room(unittest.TestCase):
    def test_spare_room_is_never_given_out(self):
        self.assertEqual(room(host(cpus=16), []), (15, 28 * GB))
        self.assertEqual(room(host(cpus=6), []), (5, 28 * GB))  # one core stays free, on a builder of any size
        self.assertEqual(room(host(cpus=16, spare_cpus=8, spare_memory=16 * GB), []), (8, 16 * GB))

    def test_running_jobs_use_their_reservation_even_when_idle(self):
        self.assertEqual(room(host(cpus=10), [job(1, cpus=3, memory=2 * GB)]), (6, 26 * GB))

    def test_outside_work_uses_room_too(self):
        h = host(cpus=10, load={"busy_cpus": 5, "own_cpus": 2, "memory_free": 20 * GB, "own_memory": 4 * GB})
        # outside: 3 cores and 32 - 20 - 4 = 8 GB
        self.assertEqual(room(h, [job(1, cpus=2, memory=4 * GB)]), (4, 16 * GB))

    def test_jobs_above_their_reservation_are_counted_as_measured(self):
        h = host(cpus=10, load={"busy_cpus": 6, "own_cpus": 6, "memory_free": 22 * GB, "own_memory": 10 * GB})
        self.assertEqual(room(h, [job(1, cpus=2, memory=4 * GB)]), (3, 18 * GB))


class Choose(unittest.TestCase):
    def test_job_must_fit(self):
        self.assertEqual(pick([job(1, cpus=8)], [host(cpus=10)]), (1, "h"))
        self.assertEqual(pick([job(1, cpus=9)], [host(cpus=10)]), (1, "h"))
        self.assertIsNone(pick([job(1, cpus=9.5)], [host(cpus=10)]))
        self.assertEqual(pick([job(1, memory=28 * GB)], [host()]), (1, "h"))
        self.assertIsNone(pick([job(1, memory=28 * GB + 1)], [host()]))

    def test_hosts_that_take_no_jobs(self):
        for bad in (dict(online=False), dict(drained=True), dict(projects=("b",)), dict(load={"disk_free": 0.149}),
                    dict(load={"io_pressure": 41}), dict(load={"disk_free": 0.3}, spare_disk=0.31)):
            self.assertIsNone(pick([job(1)], [host(**bad)]), bad)
            self.assertEqual(pick([job(1)], [host("x", **bad), host("y")]), (1, "y"), bad)
        self.assertEqual(pick([job(1)], [host(load={"disk_free": 0.15, "io_pressure": 40})]), (1, "h"))

    def test_unknown_load_means_no(self):
        h = host()._replace(load=None)
        self.assertIsNone(pick([job(1)], [h]))

    def test_job_may_name_its_hosts(self):
        self.assertEqual(pick([job(1, hosts=("y",))], [host("x"), host("y")]), (1, "y"))
        self.assertIsNone(pick([job(1, hosts=("z",))], [host("x"), host("y")]))

    def test_one_job_per_project_and_host(self):
        running = [(job(9, "a"), "x")]
        self.assertIsNone(pick([job(1, "a")], [host("x")], running))
        self.assertEqual(pick([job(1, "a")], [host("x"), host("y")], running), (1, "y"))
        self.assertEqual(pick([job(1, "a"), job(2, "b")], [host("x")], running), (2, "x"))

    def test_the_emptiest_host_is_chosen(self):
        self.assertEqual(pick([job(1)], [host("x", load={"busy_cpus": 6}), host("y"), host("z", cpus=12)]), (1, "y"))

    def test_oldest_first_and_projects_take_turns(self):
        queue = [job(3, "b", submitted=30), job(2, "a", submitted=20), job(1, "a", submitted=10)]
        self.assertEqual(pick(queue, [host()]), (1, "h"))
        self.assertEqual(pick(queue, [host()], last_start={"a": 100}), (3, "h"))
        self.assertEqual(pick(queue, [host()], last_start={"a": 100, "b": 101}), (1, "h"))

    def test_small_job_may_go_first_but_not_forever(self):
        running = [(job(9, "c", cpus=6), "h")]
        queue = [job(1, "a", cpus=8, submitted=0), job(2, "b", cpus=1, submitted=1)]
        self.assertEqual(pick(queue, [host(cpus=10)], running, now=HOLD_AFTER - 1), (2, "h"))
        self.assertIsNone(pick(queue, [host(cpus=10)], running, now=HOLD_AFTER))
        # Only one host is held, and only one on which the job can run at all.
        two = [host("h", cpus=10), host("small", cpus=6)]
        self.assertEqual(pick(queue, two, running, now=HOLD_AFTER), (2, "small"))

    def test_host_is_held_only_if_that_can_help(self):
        late, small = HOLD_AFTER * 9, job(2, "b", cpus=1, submitted=1)
        # Work of others is in the way; keeping our own jobs away changes nothing.
        busy = [host(cpus=16, load={"busy_cpus": 2})]
        self.assertEqual(pick([job(1, "a", cpus=14), small], busy, now=late), (2, "h"))
        self.assertEqual(pick([job(1, "a", memory=28 * GB), small], [host(load={"memory_free": 31 * GB})], now=late), (2, "h"))
        self.assertEqual(pick([job(1, "a", quiet=True), small], [host(load={"busy_cpus": 3})]), (2, "h"))
        # It waits only for a job of its own project.
        own = [(job(9, "a", cpus=1), "h")]
        self.assertEqual(pick([job(1, "a"), small], [host()], own, now=late), (2, "h"))
        self.assertEqual(pick([job(1, "a", quiet=True), small], [host()], own), (2, "h"))

    def test_a_job_that_can_never_run_holds_nothing(self):
        queue = [job(1, "a", cpus=99), job(2, "b", submitted=1)]
        self.assertEqual(pick(queue, [host()], now=HOLD_AFTER * 9), (2, "h"))
        self.assertTrue(never_fits(queue[0], [host()]))
        self.assertFalse(never_fits(queue[1], [host()]))
        self.assertFalse(never_fits(job(1), [host(online=False)]))  # it may come back
        self.assertTrue(never_fits(job(1, "other"), [host()]))
        self.assertTrue(never_fits(job(1), []))

    def test_waiting_for_an_offline_host_does_not_block_others(self):
        queue = [job(1, "a", hosts=("x",)), job(2, "b", submitted=1)]
        self.assertEqual(pick(queue, [host("x", online=False), host("y")], now=HOLD_AFTER * 9), (2, "y"))


class Quiet(unittest.TestCase):
    """Jobs that measure time."""

    def test_needs_a_host_without_other_work(self):
        q = [job(1, quiet=True)]
        self.assertEqual(pick(q, [host()]), (1, "h"))
        self.assertIsNone(pick(q, [host()], [(job(9, "b", cpus=1), "h")]))
        self.assertIsNone(pick(q, [host(load={"busy_cpus": 1.7})]))  # above 10% of 16
        self.assertEqual(pick(q, [host(load={"busy_cpus": 1.5})]), (1, "h"))
        self.assertIsNone(pick([job(1, cpus=1, quiet=True)], [host(cpus=4, load={"busy_cpus": 1.1})]))
        self.assertEqual(pick([job(1, cpus=1, quiet=True)], [host(cpus=4, load={"busy_cpus": 1})]), (1, "h"))

    def test_nothing_starts_beside_it(self):
        self.assertIsNone(pick([job(1, "b")], [host()], [(job(9, "a", quiet=True), "h")]))

    def test_one_host_is_kept_free_for_it(self):
        queue = [job(1, "a", quiet=True), job(2, "b", quiet=True, submitted=1), job(3, "c", submitted=2)]
        busy = [(job(8, "x"), "p"), (job(9, "y"), "q")]
        self.assertEqual(pick(queue, [host("p"), host("q", cpus=12)], busy), (3, "q"))
        self.assertIsNone(pick(queue, [host("p")], busy))

    def test_it_does_not_wait_forever(self):
        q = [job(1, quiet=True)]
        h = [host(load={"busy_cpus": 5})]
        self.assertIsNone(pick(q, h, now=QUIET_WAIT - 1))
        self.assertEqual(pick(q, h, now=QUIET_WAIT), (1, "h"))


class Explain(unittest.TestCase):
    def test_why_a_job_waits(self):
        for h, running, words in (
                (host(online=False), [], "h: offline"),
                (host(drained=True), [], "h: drained"),
                (host()._replace(load=None), [], "h: load unknown"),
                (host(load={"disk_free": 0.1}), [], "h: only 10% of the disk is free"),
                (host(load={"io_pressure": 80}), [], "h: disk overloaded"),
                (host(), [(job(9), "h")], "h: another job of a is running"),
                (host(), [(job(9, "b", quiet=True), "h")], "h: kept quiet for another job"),
                (host(cpus=5, load={"busy_cpus": 3}), [], "h: 1.0 CPUs and 28672 MB free, needs 2 and 1024"),
                (host(cpus=2), [], "h: too small"),
                (host(), [], "h: next in line")):
            self.assertEqual(explain(job(1), [h], running, 0), [words])
        self.assertEqual(explain(job(1, "other"), [host()], [], 0), [])
        self.assertEqual(explain(job(1, quiet=True), [host(load={"busy_cpus": 3})], [], 0), ["h: waiting for it to become quiet"])


if __name__ == "__main__":
    unittest.main()
