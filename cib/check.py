"""cib check: finds common breaks of RULES.md in a project. It cannot find all."""
import os
import re
import subprocess

# What the docker wrapper accepts, as it is written in a script or a Makefile, also with a default value.
OWN_PROJECT = r"[\"']?(\$+[{(]?COMPOSE_PROJECT_NAME|cib-\$+[{(]?CIB_ATTEMPT)(:?[-?][^})]*)?[})]?([-\"'\s]|$)"
CHECKS = (
    ("compose", r"^\s*container_name:", "a fixed container name clashes with other jobs (rule 5)"),
    ("compose", r"^\s*-\s*[\"']?(\d[\d.]*:)?\d+:\d+", "a fixed host port clashes with other jobs (rule 5)"),
    ("compose", r"^name:\s*\S", "a fixed Compose project name clashes with other jobs (rule 5)"),
    ("compose", r"^\s*image:\s*(?!.*(@sha256:|\$))\S", "image is not pinned by digest (rule 6)"),
    ("docker", r"^FROM\s+(?!.*(@sha256:|\$)|scratch\b)\S+[:/]\S", "base image is not pinned by digest (rule 6)"),
    ("script", r"docker[ -]compose\b[^|;&]*\s(-p|--project-name)[ =]?+(?!" + OWN_PROJECT + r")\S",
     "a fixed Compose project name is refused (rule 5)"),
    ("script", r"docker (run|create)\b[^|;&]*\s--name[ =](?!\S*\$)\S", "a fixed container name clashes with other jobs (rule 5)"),
    ("script", r"docker (run|create)\b[^|;&]*\s(-p|--publish)[ =]?(\d[\d.]*:)?\d+:\d+", "a fixed host port clashes with other jobs (rule 5)"),
    ("script", r"/usr/(local/)?bin/docker\b", "docker must be called by name, not by path (rule 2)"),
)


def kind(path):
    name = os.path.basename(path).lower()
    if re.search(r"compose.*\.ya?ml$", name):
        return "compose"
    if name.startswith("dockerfile") or name.endswith(".dockerfile"):
        return "docker"
    if name in ("makefile", "gnumakefile") or name.endswith((".mk", ".sh", ".bash")):
        return "script"


def check(root, command):
    """A list of findings, each one line."""
    out = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=root, capture_output=True, text=True,
                         errors="surrogateescape", check=True).stdout
    findings, files = [], sorted({p for p in out.split("\0") if p})
    for path in files:
        what = kind(path)
        if not what or not os.path.isfile(os.path.join(root, path)):
            continue
        with open(os.path.join(root, path), errors="replace") as f:
            for number, line in enumerate(f, 1):
                if line.lstrip().startswith("#"):
                    continue
                findings += ["%s:%d: %s" % (path, number, text) for where, pattern, text in CHECKS
                             if where == what and re.search(pattern, line)]
    if command == "make ci" and not any(p in ("Makefile", "makefile", "GNUmakefile") for p in files):
        findings.append("Makefile: missing, but the job runs make ci (rule 1)")
    agents = os.path.join(root, "AGENTS.md")
    if not os.path.exists(agents) or "cib " not in open(agents, errors="replace").read():
        findings.append("AGENTS.md: does not tell agents to use cib; see RULES.md, Adding a project")
    return findings
