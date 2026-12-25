"""Freeze a checkout as git objects, without adding or changing anything in its repository.

(Git may refresh the time of an object the repository already has. That is harmless.)

The snapshot is two trees: the files as they are now (committed, changed and new,
never ignored ones) and the index, so a job sees the same `git status`.
New objects go to a temporary folder that only this process uses.
"""
import fnmatch
import json
import os
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit, urlunsplit

SECRET_NAMES = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
                "id_rsa*", "id_ed25519*", "id_ecdsa*", ".netrc", ".npmrc.local", "credentials",
                "credentials.json", "*token")
HARMLESS_NAMES = ("*.example", "*.sample", "*.template", "*.pub")


FROZEN = ("root", "head", "branch", "tree", "index_tree", "refs", "symrefs", "remotes")


class SnapshotError(Exception):
    pass


class Snapshot:
    """Use as a context manager. The temporary objects vanish at the end."""

    def __init__(self, path, commit=None, allow=(), scratch=None, check=True):
        self.scratch = scratch  # where the temporary objects go
        self.check = check  # without, it may only be compared, never sent
        self.path, self.commit, self.allow = path, commit, tuple(allow)
        self.warnings = []

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="cib-snapshot-", dir=self.scratch)
        try:
            self._take()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args, index=None, stdin=None, ok=(0,)):
        env = dict(self.env)
        if index:
            env["GIT_INDEX_FILE"] = index
        p = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.safecrlf=false", "-c", "core.splitIndex=false",
                            "-c", "advice.addEmbeddedRepo=false", *args],
                           cwd=getattr(self, "root", self.path), env=env, input=stdin,
                           capture_output=True, text=True, errors="surrogateescape")
        if p.returncode not in ok:
            raise SnapshotError("git %s: %s" % (args[0], p.stderr.strip()[-800:]))
        return p.stdout.rstrip("\n") if p.returncode == 0 else None

    def _take(self):
        # A git hook that calls us must not redirect us to another repository.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
        self.root = self.git("rev-parse", "--show-toplevel")
        real = os.path.join(self.root, self.git("rev-parse", "--git-path", "objects"))
        os.mkdir(self.tmp + "/objects")
        self.objects = os.path.realpath(real)
        self.env.update(GIT_OBJECT_DIRECTORY=self.tmp + "/objects",
                        GIT_ALTERNATE_OBJECT_DIRECTORIES=os.path.realpath(real))
        for _ in range(5):
            before = self._read()
            if before == self._read():
                break
        else:
            raise SnapshotError("files keep changing in %s; submit again when edits have stopped" % self.root)
        self.head, self.branch, self.tree, self.index_tree, self.refs, self.symrefs = before
        if self.check:
            self._check_contents()
        self.remotes = self._remotes()

    def _read(self):
        head = self.git("rev-parse", "-q", "--verify", "HEAD^{commit}", ok=(0, 1, 128))
        if not head:
            raise SnapshotError("%s has no commit yet" % self.root)
        branch = self.git("symbolic-ref", "-q", "HEAD", ok=(0, 1))
        refs, symrefs = {}, {}
        listing = self.git("for-each-ref", "--format=%(refname) %(objectname) %(symref)",
                           "refs/heads", "refs/remotes", "refs/tags")
        for line in listing.splitlines():
            name, sha, target = (line.split(" ") + [""])[:3]
            if target:
                symrefs[name] = target
            else:
                refs[name] = sha
        if self.commit:
            head = self.git("rev-parse", "-q", "--verify", self.commit + "^{commit}", ok=(0, 1, 128))
            if not head:
                raise SnapshotError("no such commit: %s" % self.commit)
            tree = self.git("rev-parse", head + "^{tree}")
            return head, None, tree, tree, refs, symrefs
        index = self.tmp + "/index"
        source = os.path.join(self.root, self.git("rev-parse", "--git-path", "index"))
        if os.path.exists(source):
            shutil.copy2(source, index)  # its time matters to git, so keep it
        else:
            self.git("read-tree", "--empty", index=index)
        if self.git("ls-files", "-u", index=index):
            raise SnapshotError("unresolved merge conflicts in %s" % self.root)
        index_tree = self.git("write-tree", index=index)
        # Files marked assume-unchanged (shown in lower case) would hide edits.
        marked = [e[2:] for e in self.git("ls-files", "-v", "-z", index=index).split("\0") if e[:1].islower()]
        if marked:
            self.git("update-index", "--no-assume-unchanged", "-z", "--stdin", index=index, stdin="\0".join(marked) + "\0")
        self.git("add", "-A", index=index)
        self._drop_nested_repositories(index, index_tree)
        return head, branch, self.git("write-tree", index=index), index_tree, refs, symrefs

    def _links(self, tree):
        out = self.git("ls-tree", "-r", "-z", tree)
        return {e.split("\t", 1)[1] for e in out.split("\0") if e.startswith("160000 ")}

    def _drop_nested_repositories(self, index, index_tree):
        out = self.git("ls-files", "-s", "-z", index=index)
        links = {e.split("\t", 1)[1] for e in out.split("\0") if e.startswith("160000 ")}
        for path in sorted(links - self._links(index_tree)):
            self.git("update-index", "--force-remove", "--", path, index=index)
            warning = "skipped %s: a separate git repository inside this one" % path
            if warning not in self.warnings:
                self.warnings.append(warning)

    def _check_contents(self):
        if self._links(self.tree):
            raise SnapshotError("submodules are not supported yet: " + ", ".join(sorted(self._links(self.tree))))
        self._refuse_filters()
        added = set()
        for tree in (self.tree, self.index_tree):  # a staged file may be gone from the folder
            out = self.git("diff-tree", "-r", "-z", "--no-renames", "--diff-filter=A", "--name-only",
                           self.head + "^{tree}", tree)
            added.update(p for p in out.split("\0") if p)
        self.new_files = sorted(added)
        suspicious = [p for p in self.new_files if self._looks_secret(p)]
        if suspicious:
            raise SnapshotError("these new files look like secrets, so nothing was sent: %s. Ignore them in "
                                "git, or list them under [snapshot] allow in cib.toml" % ", ".join(suspicious))

    def _refuse_filters(self):
        """Git LFS and similar: the builder would get placeholders instead of the files."""
        names = self.git("ls-tree", "-r", "-z", "--name-only", self.tree)
        if not names:
            return
        out = self.git("check-attr", "--source", self.tree, "-z", "--stdin", "filter", stdin=names).split("\0")
        filtered = [out[i] for i in range(0, len(out) - 2, 3) if out[i + 2] not in ("unspecified", "unset")]
        if filtered:
            raise SnapshotError("Git LFS and other content filters are not supported: " + ", ".join(filtered[:5]))

    def _looks_secret(self, path):
        name = os.path.basename(path).lower()
        if path in self.allow or any(fnmatch.fnmatch(name, p) for p in HARMLESS_NAMES):
            return False
        return any(fnmatch.fnmatch(name, p) for p in SECRET_NAMES)

    def _remotes(self):
        """Remote names and addresses, for scripts that read them. Never credentials."""
        out = self.git("config", "--get-regexp", r"^remote\..*\.url$", ok=(0, 1)) or ""
        remotes = {}
        for line in out.splitlines():
            key, _, url = line.partition(" ")
            name = key[len("remote."):-len(".url")]
            if "://" in url:
                try:
                    parts = urlsplit(url)
                except ValueError:
                    raise SnapshotError("remote %s has an invalid address" % name)
                url = urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
            elif ":" not in url.split("/")[0]:
                url = "local-path-removed"
            remotes.setdefault(name, url)
        return remotes

    def pushes(self, attempt):
        return pushes(self, attempt, self.git("rev-parse", "--is-shallow-repository") == "true")

    @property
    def cwd(self):
        return self.root

    def save(self, folder):
        """Keep this snapshot after the end, so that a job can wait in the queue. See Frozen."""
        repo = os.path.join(folder, "repo")
        os.makedirs(folder, mode=0o700)
        env = {k: v for k, v in self.env.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "init", "-q", "--bare", "--template=", repo], env=env, check=True, capture_output=True)
        shutil.copytree(self.tmp + "/objects", repo + "/objects", dirs_exist_ok=True)
        os.makedirs(repo + "/objects/info", exist_ok=True)
        # Commits that no server has may vanish from the checkout, for example by
        # an amend and a clean-up, so keep a copy. The rest is read from there.
        served = {sha for name, sha in self.refs.items() if name.startswith("refs/remotes/")}
        wanted = {*self.refs.values(), self.head, self.tree, self.index_tree} - served
        self.git("pack-objects", "-q", "--revs", repo + "/objects/pack/pack",
                 stdin="".join([sha + "\n" for sha in sorted(wanted)] + ["^%s\n" % sha for sha in sorted(served)]))
        with open(repo + "/objects/info/alternates", "w", errors="surrogateescape") as f:
            f.write(self.objects + "\n")
        shallow = os.path.join(self.root, self.git("rev-parse", "--git-path", "shallow"))
        if os.path.exists(shallow):
            shutil.copy(shallow, repo + "/shallow")
        with open(os.path.join(folder, "snapshot.json"), "w") as f:
            json.dump({k: getattr(self, k) for k in FROZEN}, f)


class Frozen:
    """A saved snapshot. Edits to the checkout no longer change it.

    Commits that a remote had at the time are still read from the repository. A
    linked worktree may go, but the repository must stay until the job starts.
    """

    def __init__(self, folder):
        with open(os.path.join(folder, "snapshot.json")) as f:
            for key, value in json.load(f).items():
                setattr(self, key, value)
        self.cwd, repo = folder, os.path.join(folder, "repo")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_DIR=repo, LC_ALL="C")
        self.shallow = os.path.exists(repo + "/shallow")

    def pushes(self, attempt):
        return pushes(self, attempt, self.shallow)


def pushes(snapshot, attempt, shallow):
    """What to send: a list of inputs, one for each run of `git send-pack --stdin`.

    Everything lands under refs/cib. The builder writes the real refs itself.
    """
    shas = sorted({*snapshot.refs.values(), snapshot.head, snapshot.tree, snapshot.index_tree})
    lines = ["+%s:refs/cib/%s/%d" % (sha, attempt, n) for n, sha in enumerate(shas)]
    # When history is cut off, git's receiving side breaks if one push has several refs.
    return [line + "\n" for line in lines] if shallow else ["\n".join(lines) + "\n"]
