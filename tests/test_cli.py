"""bin/cib as agents call it: a real process and a real socket, with made-up builders behind it."""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(TESTS), TESTS]
from cib import config, hosts  # noqa: E402
from cib.builder import Builder, BuilderError  # noqa: E402
from cib.check import check  # noqa: E402
from test_daemon import Case  # noqa: E402
from test_runner import git, write  # noqa: E402

CIB = os.path.join(os.path.dirname(TESTS), "bin", "cib")


class Shell(Case):
    def setUp(self):
        super().setUp()
        self.host("x")
        self.env = {**os.environ, "CIB_HOME": self.dir + "/home", "CIB_HOSTS": self.dir + "/hosts"}
        self.r = self.repo()

    def start(self):
        self.daemon()
        server = self.d.listen()
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.stop = lambda: (server.shutdown(), server.server_close())
        self.addCleanup(lambda: self.stop and self.stop())
        self.turn()

    def popen(self, *args, cwd=None):
        return subprocess.Popen([CIB, *args], cwd=cwd or self.r, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)

    def cib(self, *args, cwd=None):
        """Returns (exit code, whole output)."""
        p = self.popen(*args, cwd=cwd)
        out = p.communicate(timeout=100)[0]
        return p.returncode, out

    def last(self, out):
        return out.strip().split("\n")[-1]

    def submit(self):
        code, out = self.cib("submit")
        self.assertEqual(code, 0, out)
        return re.search(r"job (\S+)", out).group(1)


class Using(Shell):
    def test_a_waiting_job_says_that_someone_must_ask(self):
        self.start()
        self.world.hosts["x"]["load"]["busy_cpus"] = 15
        self.turn()
        id = self.submit()
        for args in (("submit",), ("run", "--max", "0"), ("status", id)):
            self.assertIn("cancelled if nobody asks about it for 2 hours", self.cib(*args)[1])
        code, out = self.cib("submit", "--keep")
        self.assertEqual((code, "kept" in out), (0, True), out)
        self.assertEqual([j["keep"] for j in self.ask("list")], [True])
        id = self.ask("list")[0]["id"]
        for args in (("submit",), ("status", id), ("wait", "--max", "0", id)):
            out = self.cib(*args)[1]
            self.assertEqual(("kept" in out, "nobody asks about it for 2 hours" in out), (True, False), out)
        self.cib("cancel", self.ask("list")[0]["id"])
        self.assertEqual(self.last(self.cib("run", "--keep", "--max", "0")[1]), "RESULT: STILL RUNNING")
        self.assertEqual([j["keep"] for j in self.ask("list")], [True, True])
        self.world.hosts["x"]["load"]["busy_cpus"] = 0
        self.turn()
        id = self.ask("list")[1]["id"]
        out = self.cib("status", id)[1]
        self.assertEqual(("running" in out, "kept" in out), (True, False), out)  # it waits no more

    def test_status_gives_the_reason(self):
        self.start()
        id = self.submit()
        self.d.store.move(id, "queued", "infra", self.time, reason="the builder burned down")
        self.assertIn("the builder burned down", self.cib("status", id)[1])

    def test_service_of_the_version_before(self):
        """The repository is updated first, the service only by `cib install`."""
        self.start()
        real = self.d.describe
        self.d.describe = lambda job: {k: v for k, v in real(job).items() if k != "keep"}
        for args, code in ((("submit",), 0), (("run", "--max", "0"), 5)):
            got, out = self.cib(*args)
            self.assertEqual((got, "error" in out, "nobody asks" in out, "kept" in out), (code, False, False, False), out)  # it knows neither

    def test_whole_log(self):
        """The service saves only the end of a log; the builder has all of it."""
        self.start()
        id = self.submit()
        self.assertIn("has not started", self.cib("log", "--full", id)[1])
        self.turn()
        log = b"".join(b"%07d \xc3\xa4\xff\n" % n for n in range(40000))
        self.world.hosts["x"]["log"] = log[:70000]
        full = lambda: subprocess.run([CIB, "log", "--full", id], cwd=self.r, env=self.env, capture_output=True, timeout=100)
        self.assertEqual((full().returncode, full().stdout), (0, log[:70000]))  # while it runs
        self.world.hosts["x"]["log"] = log
        self.world.end("x", id + "-1")
        self.turn()
        p = full()
        self.assertEqual((p.returncode, p.stdout == log, p.stderr), (0, True, b""))
        for full_log in ([], ["--full"]):  # a reader that stops early, such as head, is no error
            p = subprocess.run(["/bin/bash", "-c", '"$@" 2>"$0" | head -c 8', self.dir + "/err", CIB, "log", *full_log, id],
                               cwd=self.r, env=self.env, capture_output=True, timeout=100)
            with open(self.dir + "/err") as f:
                self.assertEqual((len(p.stdout), f.read()), (8, ""))
        self.world.hosts["x"]["log"] = b""  # deleted after some days
        self.assertEqual((full().returncode, b"no longer has" in full().stderr), (1, True))
        self.world.hosts["x"]["up"] = False
        p = full()
        self.assertEqual((p.returncode, b"cannot be read" in p.stderr), (3, True), p.stderr)
        os.unlink(self.dir + "/hosts/x.toml")
        self.turn()
        p = full()
        self.assertEqual((p.returncode, b"cannot be read" in p.stderr), (3, True), p.stderr)
        self.assertEqual(self.cib("log", id)[0], 0)  # the saved end is still there

    def test_every_outcome(self):
        self.start()
        for n, (state, code, word) in enumerate((("passed", 0, "PASS"), ("failed", 1, "FAIL"), ("timeout", 1, "FAIL"), ("infra", 3, "INFRA"),
                                                 ("cancelled", 3, "INFRA"))):
            write(self.r, "n.txt", str(n))
            id = self.submit()
            code_, out = self.cib("wait", "--max", "0", id)
            self.assertEqual((code_, self.last(out)), (5, "RESULT: STILL RUNNING"))
            self.assertIn("cib wait " + id, out)
            self.turn()
            self.world.end("x", id + "-1", state, tree="t")
            self.turn()
            code_, out = self.cib("wait", id)
            self.assertEqual((code_, self.last(out)), (code, "RESULT: " + word), out)
            self.assertIn("log of %s-1" % id, out)
            self.assertNotIn("changed since", out)
        write(self.r, "n.txt", "later")
        self.assertIn("changed since", self.cib("wait", id.replace(id, self.ask("list")[0]["id"]))[1])

    def test_cancel(self):
        self.start()
        id = self.submit()
        self.assertEqual(self.cib("cancel", id)[0], 0)
        code, out = self.cib("wait", id)
        self.assertEqual((code, self.last(out)), (4, "RESULT: CANCELLED"))

    def test_run_waits_for_the_result(self):
        self.start()
        p = self.popen("run", "--max", "2m")
        self.assertIn("QUEUED, NOT A RESULT", p.stdout.readline())
        id = self.ask("list")[0]["id"]
        self.turn()
        self.world.end("x", id + "-1")
        self.turn()
        out = p.communicate(timeout=60)[0]
        self.assertEqual((p.returncode, self.last(out)), (0, "RESULT: PASS"), out)

    def test_interrupted_waiting_leaves_the_job(self):
        self.start()
        p = self.popen("run")
        for _ in range(5):
            p.stdout.readline()  # it has printed the job and waits now
        time.sleep(1)
        p.send_signal(signal.SIGTERM)
        out = p.communicate(timeout=60)[0]
        self.assertEqual((p.returncode, self.last(out)), (5, "RESULT: STILL RUNNING"), out)
        self.assertEqual(self.ask("list")[0]["state"], "queued")

    def test_waiting_survives_a_restart_of_the_service(self):
        self.start()
        id = self.submit()
        self.turn()
        self.stop()
        self.d.only.close()
        self.d.store.close()
        os.unlink(self.dir + "/home/socket")
        with socket.socket(socket.AF_UNIX) as dying:  # accepts a request, then goes away without an answer
            dying.bind(self.dir + "/home/socket")
            dying.listen()
            p = self.popen("wait", id)
            dying.accept()[0].close()
        os.unlink(self.dir + "/home/socket")
        time.sleep(1)  # nobody listens for a while
        self.world.end("x", id + "-1")
        self.start()
        out = p.communicate(timeout=60)[0]
        self.assertEqual((p.returncode, self.last(out)), (0, "RESULT: PASS"), out)

    def test_interrupted_submit_says_where_to_look(self):
        with socket.socket(socket.AF_UNIX) as slow:
            os.mkdir(self.dir + "/home")
            slow.bind(self.dir + "/home/socket")
            slow.listen()
            p = self.popen("submit")
            c = slow.accept()[0]
            p.send_signal(signal.SIGTERM)
            out = p.communicate(timeout=60)[0]
            c.close()
        self.assertEqual((p.returncode, self.last(out)), (3, "RESULT: INFRA"))
        self.assertIn("cib list --here", out)

    def test_json(self):
        self.start()
        job = json.loads(self.cib("submit", "--json")[1])
        self.assertEqual((job["state"], job["new"], job["project"]), ("queued", True, "p"))
        code, out = self.cib("wait", "--json", "--max", "0", job["id"])
        self.assertEqual((code, json.loads(out)["outcome"]), (5, "STILL RUNNING"))
        for args in (("status", "--json", job["id"]), ("list", "--json"), ("hosts", "--json")):
            code, out = self.cib(*args)
            self.assertEqual(code, 0)
            json.loads(out)

    def test_options_reach_the_service(self):
        self.host("y")
        self.start()
        old = git(self.r, "rev-parse", "HEAD")
        git(self.r, "commit", "-q", "--allow-empty", "-m", "second")
        job = json.loads(self.cib("submit", "--json", "--commit", old, "--fresh", "--host", "y")[1])
        self.assertEqual((job["head"], job["fresh"], job["hosts"]), (old, True, ["y"]))

    def test_same_job_from_two_agents(self):
        self.start()
        id = self.submit()
        self.assertIn("job %s (already active" % id, self.cib("submit")[1])

    def test_text_views(self):
        self.start()
        self.assertIn("no jobs", self.cib("list")[1])
        id = self.submit()
        self.turn()
        self.assertRegex(self.cib("list", "--here")[1], id + r"  running +p/ci on x")
        self.assertRegex(self.cib("status", id)[1], "running")
        out = self.cib("hosts")[1]
        for part in ("x: online, projects: p, q, r", "of 16 CPUs busy", "job " + id):
            self.assertIn(part, out)
        self.assertEqual(self.cib("log", id)[0], 1)
        self.world.end("x", id + "-1")
        self.turn()
        self.assertEqual(self.cib("log", id), (0, "log of %s-1\n" % id))
        self.assertIn("waiting for x: offline", self.offline_status())

    def test_history(self):
        self.world.hosts["x"]["load"].update(busy_cpus=6, own_cpus=2, memory_free=22 * 1024, io_pressure=7)
        self.start()
        id = self.submit()
        self.turn()
        code, out = self.cib("history", "x", "--hours", "2")
        self.assertEqual((code, out.count("\n")), (0, 3), out)
        self.assertRegex(out, r"^x: 16 CPUs, 32 GB of memory\n")
        self.assertRegex(out, r"\d\d:\d\d +6\.0 +2\.0 +4\.0 +10\.0 GB +7%  p/ci running\n$")
        self.assertEqual(json.loads(self.cib("history", "--json")[1])["x"][0]["jobs"][0]["id"], id)
        code, out = self.cib("history", "nope")
        self.assertEqual((code, self.last(out)), (3, "RESULT: INFRA"))
        self.world.hosts["x"]["up"] = False
        self.time += 3600
        self.poll()
        self.assertRegex(self.cib("history", "x")[1], r"offline +p/ci running\n$")
        self.d.store.forget(1e12)
        self.assertEqual(self.cib("history"), (0, "nothing is recorded for this time\n"))

    def offline_status(self):
        self.world.hosts["x"]["up"] = False
        self.poll(times=3)
        write(self.r, "n.txt", "x")
        return self.cib("status", self.submit())[1]

    def test_noise_leftovers_and_reason_are_shown(self):
        self.start()
        id = self.submit()
        self.turn()
        self.d.store.noisy(id)
        self.world.end("x", id + "-1", "failed", reason="log-limit")
        self.world.hosts["x"]["jobs"][id + "-1"]["leftovers"] = ["2 container(s)"]
        self.turn()
        out = self.cib("wait", id)[1]
        for part in ("NOISY", "2 container(s)", "log-limit", "exit code 1"):
            self.assertIn(part, out)

    def test_host_commands(self):
        self.start()
        self.cib("host", "drain", "x")
        self.assertIn("x: drained", self.cib("hosts")[1])
        self.cib("host", "undrain", "x")
        self.assertIn("x: online", self.cib("hosts")[1])
        id = self.submit()
        self.turn()
        code, out = self.cib("host", "remove", "x")
        self.assertEqual((code, self.last(out)), (3, "RESULT: INFRA"))
        self.assertIn("--force", out)
        self.host("y")
        self.d.reload()
        self.ask("drain", name="y")
        write(self.r, "n.txt", "x")
        waiting = json.loads(self.cib("submit", "--json", "--host", "x")[1])["id"]
        out = self.cib("host", "remove", "--force", "x")[1]
        self.assertIn("ended as INFRA: " + id, out)
        self.assertRegex(out, "only x could run .*" + waiting)
        self.assertEqual(self.cib("wait", id)[0], 3)


class NoService(Shell):
    def test_messages(self):
        code, out = self.cib("submit")
        self.assertEqual((code, self.last(out)), (3, "RESULT: INFRA"))
        self.assertIn("systemctl --user start cib", out)
        self.start()
        code, out = self.cib("submit", cwd=self.dir)
        self.assertEqual((code, self.last(out)), (3, "RESULT: INFRA"))
        self.assertIn("not inside a git repository", out)
        for args in ((), ("nonsense",), ("wait",), ("host",)):
            self.assertEqual(self.cib(*args)[0], 2, args)

    @unittest.skipIf(os.geteuid() == 0, "root may open every socket")
    def test_sandbox_is_not_a_ci_failure(self):
        self.start()
        os.chmod(self.dir + "/home/socket", 0)
        code, out = self.cib("submit")
        self.assertEqual((code, self.last(out)), (3, "RESULT: INFRA"))
        self.assertIn("sandbox", out)

    def test_service_finds_the_host_files(self):
        """Started as systemd does it, without a folder given."""
        os.makedirs(self.dir + "/user/.config/cib")
        os.rename(self.dir + "/hosts", self.dir + "/user/.config/cib/hosts")
        self.env = {k: v for k, v in self.env.items() if k != "CIB_HOSTS"} | {"HOME": self.dir + "/user"}
        service = self.popen("serve")
        try:
            end = time.time() + 60
            while time.time() < end:
                code, out = self.cib("hosts")
                if code == 0 and re.search(r"(?m)^x\b", out):
                    return
                time.sleep(0.5)
            self.fail(out)
        finally:
            service.terminate()
            service.communicate(timeout=60)

    def test_two_services(self):
        self.start()
        code, out = self.cib("serve")
        self.assertEqual(code, 3)
        self.assertIn("already running", out)


class Check(Shell):
    def test_findings(self):
        write(self.r, "Makefile", "ci:\n\t./ci.sh\n")
        write(self.r, "AGENTS.md", "Run `cib run`.\n")
        good = {"compose.yml": 'services:\n  a:\n    image: x@sha256:1\n    ports: ["80"]\n  b:\n    image: ${IMAGE}\n',
                "Dockerfile": "FROM x:1@sha256:1\nFROM scratch\nFROM base\n",
                "ci.sh": 'docker run --rm --name "$n" -p 80 x\n# docker run --name fixed x\ndocker compose up\n'
                         'docker compose -p "$COMPOSE_PROJECT_NAME" up\ndocker compose -p "${COMPOSE_PROJECT_NAME}-dev" ps\n'
                         'docker compose --project-name=cib-$CIB_ATTEMPT-dev ps\n'}
        for name, text in good.items():
            write(self.r, name, text)
        self.assertEqual(check(self.r, "make ci"), [])
        self.assertEqual(self.cib("check")[0], 0)
        for name, text in (("compose.yml", "    container_name: db\n"), ("compose.yml", '      - "8080:80"\n'),
                           ("compose.yml", "      - 127.0.0.1:8080:80\n"), ("compose.yml", "name: fixed\n"),
                           ("compose.yml", "    image: postgres:16\n"), ("Dockerfile", "FROM node:26\n"),
                           ("ci.sh", "docker compose -f a.yml -p fixed up\n"),
                           ("ci.sh", "docker compose -p cib-x up\n"), ("ci.sh", 'docker compose -p "x-$COMPOSE_PROJECT_NAME" up\n'), ("ci.sh", "docker run --name fixed x\n"),
                           ("ci.sh", "docker run -d -p 80:80 x\n"), ("ci.sh", "/usr/bin/docker ps\n")):
            write(self.r, name, good[name] + text)
            found = check(self.r, "make ci")
            self.assertEqual(len(found), 1, (text, found))
            self.assertTrue(found[0].startswith("%s:%d: " % (name, good[name].count("\n") + 1)), found)
            write(self.r, name, good[name])
        write(self.r, "AGENTS.md", "Run make ci.\n")
        self.assertEqual([f.split(":")[0] for f in check(self.r, "make ci")], ["AGENTS.md"])
        os.unlink(self.r + "/Makefile")
        os.unlink(self.r + "/AGENTS.md")
        self.assertEqual([f.split(":")[0] for f in check(self.r, "make ci")], ["Makefile", "AGENTS.md"])
        self.assertEqual(self.cib("check")[0], 1)


    def test_compose_project_names(self):
        """The same names pass that the docker wrapper accepts in a job."""
        write(self.r, "AGENTS.md", "Run `cib run`.\n")
        for name, good in (("$COMPOSE_PROJECT_NAME", 1), ('"$COMPOSE_PROJECT_NAME-dev"', 1), ("$$COMPOSE_PROJECT_NAME-dev", 1),
                           ('"$${COMPOSE_PROJECT_NAME}-dev"', 1), ("$(COMPOSE_PROJECT_NAME)-dev", 1), ("cib-$(CIB_ATTEMPT)-dev", 1),
                           ("cib-$CIB_ATTEMPT", 1), ("${COMPOSE_PROJECT_NAME:-core}-dev", 1), ("${COMPOSE_PROJECT_NAME:?}", 1),
                           ('"${COMPOSE_PROJECT_NAME:?not set}-dev"', 1), ("${COMPOSE_PROJECT_NAME?}-dev", 1), ("${COMPOSE_PROJECT_NAME}_dev", 0),
                           ("$COMPOSE_PROJECT_NAME_dev", 0), ("$CIB_ATTEMPT", 0), ("cib-$COMPOSE_PROJECT_NAME", 0), ("cib-x", 0),
                           ("x-$COMPOSE_PROJECT_NAME", 0), ('"fixed"', 0)):
            for option in ("-p ", "-p", "--project-name ", "--project-name="):
                write(self.r, "ci.sh", "docker compose %s%s up\n" % (option, name))
                self.assertEqual(len(check(self.r, "x")), 1 - good, option + name)

    def test_rules_can_be_read_everywhere(self):
        """Other projects name this command instead of a path on one computer."""
        with open(os.path.join(os.path.dirname(TESTS), "RULES.md")) as f:
            self.assertEqual(self.cib("rules"), (0, f.read()))

    def test_guard_in_the_rules_works_as_written(self):
        with open(os.path.join(os.path.dirname(TESTS), "RULES.md")) as f:
            guard = re.search(r"```make\n(.*?)```", f.read(), re.S)[1]
        write(self.r, "Makefile", re.sub("(?m)^   ", "", guard) + "ci:\n\t@echo it ran\n")
        env = {k: v for k, v in os.environ.items() if k not in ("CIB", "CIB_DIRECT")}
        for extra, code, said in (({}, 2, "cib run"), ({"CIB": "1"}, 0, "it ran"), ({"CIB_DIRECT": "1"}, 0, "it ran")):
            p = subprocess.run(["make", "ci"], cwd=self.r, env={**env, **extra}, capture_output=True, text=True)
            self.assertEqual((p.returncode, said in p.stdout, "it ran" in p.stdout), (code, True, code == 0), p.stdout + p.stderr)


class AddHost(Shell):
    TOOLS = "#!/bin/sh\ncase \"$1\" in version) echo 29;; compose) echo 5;; buildx) echo 1;; esac\n"

    def add(self, name="new", **settings):
        said = []
        settings = dict({"ssh": "local", "root": self.dir + "/cib"}, **settings)
        code = hosts.add(name, settings, said.append, self.dir + "/hosts")
        return code, "\n".join(said)

    def test_good_builder(self):
        write(self.dir, "bin/docker", self.TOOLS, 0o755)
        with unittest.mock.patch.dict(os.environ, PATH=self.dir + "/bin:" + os.environ["PATH"]):
            code, said = self.add()
            self.assertEqual(code, 0, said)
            self.assertIn("%d CPUs" % os.cpu_count(), said)
            self.assertEqual(self.add()[0], 2)  # it is known now
        host = config.load_hosts(self.dir + "/hosts")["new"]
        self.assertEqual((host["ssh"], host["root"], host["projects"]), ("local", self.dir + "/cib", []))

    def test_owner_who_signs_commits(self):
        write(self.dir, "gitconfig", "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n")
        with unittest.mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=self.dir + "/gitconfig"), \
                unittest.mock.patch.object(hosts, "missing", lambda *_: []):
            code, said = self.add()
        self.assertEqual(code, 0, said)

    def test_first_builder_of_all(self):
        said = []
        with unittest.mock.patch.object(hosts, "missing", lambda *_: ["make"]):
            hosts.add("one", {"ssh": "local", "root": self.dir + "/cib"}, said.append, self.dir + "/new/hosts")
        with unittest.mock.patch.object(hosts, "missing", lambda *_: []), unittest.mock.patch.object(hosts, "try_jobs"):
            self.assertEqual(hosts.add("one", {"ssh": "local", "root": self.dir + "/cib"}, said.append, self.dir + "/new/hosts"), 0, said)
        self.assertEqual(list(config.load_hosts(self.dir + "/new/hosts")), ["one"])

    def test_missing_tools_and_failed_trials(self):
        write(self.dir, "bin/docker", "#!/bin/sh\nexit 1\n", 0o755)
        with unittest.mock.patch.dict(os.environ, PATH=self.dir + "/bin:" + os.environ["PATH"]):
            code, said = self.add()
            self.assertEqual(code, 1)
            self.assertIn("docker, Docker Compose, buildx", said)
            write(self.dir, "bin/docker", self.TOOLS, 0o755)
            for change in ({"state": "timeout"}, {"clean": False}):
                states = [dict({"state": s, "clean": True}, **change) for s in ("passed", "failed", "cancelled")]
                with unittest.mock.patch.object(Builder, "wait", lambda *_: states.pop(0)):
                    code, said = self.add()
                self.assertEqual(code, 1, said)
                self.assertIn("a trial job ended as", said)
            with unittest.mock.patch.object(Builder, "prepare", side_effect=BuilderError("internal", "disk full")):
                self.assertIn("disk full", self.add()[1])
        self.assertNotIn("new", config.load_hosts(self.dir + "/hosts"))


if __name__ == "__main__":
    unittest.main()
