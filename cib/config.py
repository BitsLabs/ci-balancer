"""Reads a project's cib.toml and the settings of the builders."""
import math
import os
import re
import subprocess
import tomllib



class ConfigError(Exception):
    pass


def load(root, job, commit=None):
    """The job's settings, from the files or from the commit that will be tested."""
    path = "cib.toml"
    if commit:
        p = subprocess.run(["git", "show", commit + ":cib.toml"], cwd=root, capture_output=True)
        text = p.stdout if p.returncode == 0 else None
    else:
        try:
            with open(os.path.join(root, path), "rb") as f:
                text = f.read()
        except FileNotFoundError:
            text = None
    if text is None:
        raise ConfigError("%s has no cib.toml%s; see RULES.md" % (root, " in " + commit if commit else ""))
    try:
        data = tomllib.loads(text.decode())
    except ValueError as e:
        raise ConfigError("%s: %s" % (path, e))
    jobs, snapshot = data.get("jobs", {}), data.get("snapshot", {})
    if not isinstance(jobs, dict) or not isinstance(jobs.get(job, {}), dict) or not isinstance(snapshot, dict):
        raise ConfigError("%s: jobs, each job and snapshot must be tables" % path)
    if job not in jobs:
        raise ConfigError("no job %r in %s; it has: %s" % (job, path, ", ".join(jobs) or "none"))
    spec = {"command": "make ci", "cpus": 2, "memory_mb": 4096, "timeout_minutes": 60, "platform": "linux",
            "hosts": None, "quiet": False, "setup": ""}
    unknown = set(jobs[job]) - set(spec)
    if unknown:
        raise ConfigError("unknown settings in job %r: %s" % (job, ", ".join(sorted(unknown))))
    spec.update(jobs[job])
    for key in ("cpus", "memory_mb", "timeout_minutes"):
        if isinstance(spec[key], bool) or not isinstance(spec[key], (int, float)) \
                or not math.isfinite(spec[key]) or spec[key] <= 0:
            raise ConfigError("%s in job %r must be a positive number" % (key, job))
    if not isinstance(spec["command"], str) or not spec["command"].strip():
        raise ConfigError("command in job %r must be text" % job)
    if not isinstance(spec["setup"], str):
        raise ConfigError("setup in job %r must be text" % job)
    hosts = spec["hosts"]
    if hosts is not None and (not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) for h in hosts)):
        raise ConfigError("hosts in job %r must be a list of builder names" % job)
    if not isinstance(spec["quiet"], bool):
        raise ConfigError("quiet in job %r must be true or false" % job)
    allow = snapshot.get("allow", [])
    if not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
        raise ConfigError("allow in %s must be a list of file names" % path)
    if spec["platform"] != "linux":
        raise ConfigError("platform %r is not supported yet" % spec["platform"])
    if not isinstance(data.get("project"), str):
        raise ConfigError('%s needs a line such as project = "myproject"' % path)
    return data["project"], spec, allow


def load_hosts(folder):
    """The settings in <folder>/<name>.toml, by host name."""
    hosts = {}
    for file in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
        name, ending = os.path.splitext(file)
        if ending == ".toml":
            hosts[name] = load_host(os.path.join(folder, file), name)
    return hosts


def load_host(path, name):
    host = {"ssh": name, "root": ".cib", "spare_cpus": 1, "spare_memory_mb": 4096, "spare_disk_percent": 15,
            "projects": [], "jobs_per_project": 1}
    try:
        with open(path, "rb") as f:
            given = tomllib.load(f)
    except ValueError as e:
        raise ConfigError("%s: %s" % (path, e))
    if set(given) - set(host):
        raise ConfigError("unknown settings in %s: %s" % (path, ", ".join(sorted(set(given) - set(host)))))
    host.update(given)
    if not isinstance(host["ssh"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]*", host["ssh"]):
        raise ConfigError('ssh in %s must be an SSH alias, or "local"' % path)
    root = host["root"]
    if not isinstance(root, str) or not re.fullmatch(r"/?[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*", root) or ".." in root.split("/"):
        raise ConfigError("root in %s must be a plain folder path" % path)
    for key, most in (("spare_cpus", 4096), ("spare_memory_mb", 1 << 30), ("spare_disk_percent", 100)):
        value = host[key]
        if key in given and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= most):
            raise ConfigError("%s in %s must be a number from 0 to %d" % (key, path, most))
    if type(host["jobs_per_project"]) is not int or host["jobs_per_project"] < 1:
        raise ConfigError("jobs_per_project in %s must be a whole number from 1" % path)
    if not isinstance(host["projects"], list) or not all(isinstance(p, str) for p in host["projects"]):
        raise ConfigError("projects in %s must be a list of project names" % path)
    return host


def hosts_folder():
    """Where the builders are described, one file each."""
    return os.environ.get("CIB_HOSTS") or os.path.expanduser("~/.config/cib/hosts")


def home():
    """Where the service keeps its queue and socket. It is small, and must never move by accident."""
    return os.environ.get("CIB_HOME") or os.path.expanduser("~/.local/state/cib")
