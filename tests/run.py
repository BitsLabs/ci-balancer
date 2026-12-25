#!/usr/bin/python3 -B
"""Runs every test in its own process, a few at a time. Exits 0 only if each one passed or was skipped.

CIB_TEST_JOBS=4               tests at once
CIB_TEST_HOST=<ssh alias>     the builder to use (default: local, which skips SSH tests)
CIB_TEST_IMAGE=<image>        an image on that builder with a shell and sleep (without it, Docker tests are skipped)
Arguments, if any, select tests by the start of their name.
"""
import concurrent.futures
import os
import re
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


LIST = """
import sys, unittest
def names(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            names(item)
        else:
            print(item.id())  # a file that cannot be loaded shows up as a test that fails
names(unittest.defaultTestLoader.discover(".", "test_*.py"))
"""


def run_one(folder, name, limit):
    """Returns (outcome, seconds, output). Anything unclear counts as failed."""
    start = time.time()
    code = ("import signal,sys,unittest\n"
            "def stop(*_): raise TimeoutError('test took too long')\n"  # an error, so that cleanup still runs
            "signal.signal(signal.SIGTERM, stop)\n"
            "unittest.main(module=None, argv=['test', sys.argv[1]])")
    p = subprocess.Popen([sys.executable, "-B", "-c", code, name], cwd=folder, text=True, errors="replace",
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    late = False
    try:
        out = p.communicate(timeout=limit)[0]
    except subprocess.TimeoutExpired:
        late = True
        p.send_signal(signal.SIGTERM)
        try:
            out = p.communicate(timeout=min(limit, 120))[0]
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            out = p.communicate()[0]
    last = (out.strip().split("\n") or [""])[-1]
    passed = p.returncode == 0 and not late and re.search(r"^Ran 1 test in ", out, re.M)
    outcome = "ok" if passed and last == "OK" else "SKIPPED" if passed and last == "OK (skipped=1)" else "FAILED"
    return outcome, time.time() - start, out


def run_all(folder=HERE, jobs=4, limit=900, select=()):
    listing = subprocess.run([sys.executable, "-B", "-c", LIST], cwd=folder, capture_output=True, text=True, check=True)
    tests = [n for n in listing.stdout.split()
             if not select or n.split(".", 1)[-1].startswith(tuple(select))]
    counts = {"ok": 0, "SKIPPED": 0, "FAILED": 0}
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        waiting = {pool.submit(run_one, folder, n, limit): n for n in tests}
        for done in concurrent.futures.as_completed(waiting):
            outcome, seconds, out = done.result()
            counts[outcome] += 1
            print("%s %s (%ds)" % (outcome, waiting[done], seconds), flush=True)
            if outcome == "FAILED":
                print(out, flush=True)
    print("%d tests: %d ok, %d FAILED, %d skipped and so NOT RUN" % (
        len(tests), counts["ok"], counts["FAILED"], counts["SKIPPED"]))
    return bool(tests) and counts["ok"] + counts["SKIPPED"] == len(tests)


if __name__ == "__main__":
    sys.exit(0 if run_all(jobs=int(os.environ.get("CIB_TEST_JOBS", 4)), select=sys.argv[1:]) else 1)
