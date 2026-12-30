import hashlib
import os
import re
import sqlite3
import subprocess
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from platform import release
from tempfile import TemporaryDirectory, TemporaryFile

# More than Git's 3. A reviewer that could not see an import just above the change called it missing.
DIFF_CONTEXT_LINES = 10

_naming = threading.Lock()


def inside_windows():
    """Whether this Linux is WSL, the one inside Windows."""
    return "microsoft" in release().lower()


def on_windows_drive(path):
    return inside_windows() and re.match(r"/mnt/[a-z](/|$)", str(path)) is not None


@dataclass(frozen=True)
class File:
    mode: str
    blob: str
    size: int


class Repository:
    """Build snapshots without checking out files or running repository code."""

    def __init__(self, directory):
        self.directory = directory
        self.common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))

    def state(self):
        """Return the folder that keeps progress: inside Git's own, or in the Linux home for a Windows drive.

        Several connections to one SQLite database need shared memory and locks that Linux does not promise there.
        """
        inside = self.common / "relaymind"
        inside.mkdir(mode=0o700, exist_ok=True)
        if not on_windows_drive(self.common):
            return inside
        name = inside / "id"
        with _naming:
            if not name.exists():
                # A folder that is deleted and cloned again must not find the progress of the old one.
                new = inside / f"id.{uuid.uuid4().hex}"
                new.write_text(uuid.uuid4().hex)
                new.replace(name)
            digest = hashlib.sha256(f"{name.read_text()} {self.common}".encode()).hexdigest()[:32]
            state = Path.home() / ".local/share/octopus-relay" / digest
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
            if (inside / "state.db").exists() and not (state / "state.db").exists():
                self._copy_database(inside / "state.db", state / "state.db")
        return state

    @staticmethod
    def _copy_database(old, new):
        """Take over what an earlier version kept on the Windows drive."""
        part = new.with_suffix(".part")
        part.unlink(missing_ok=True)
        source, target = sqlite3.connect(old, timeout=60), sqlite3.connect(part)
        try:
            source.backup(target)
        finally:
            source.close()
            target.close()
        part.replace(new)

    def line_ends(self):
        """Return the Git options for the person's files.

        Git for Windows usually writes them with Windows line ends, and says so in settings that Linux does not see.
        Without them every file looks changed.
        """
        if not on_windows_drive(self.directory) or self.git("config", "--default", "unset", "--get", "core.autocrlf") != "unset":
            return []
        found = (line.split("\t")[0].split() for line in self.git("ls-files", "--eol").splitlines())
        windows = any(words[:2] == ["i/lf", "w/crlf"] and not any("eol=" in word for word in words) for words in found)
        return ["-c", "core.autocrlf=true"] if windows else []

    @staticmethod
    def _environment():
        return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    @classmethod
    def init(cls, directory):
        """Make an empty repository, without the hooks and settings of a personal template."""
        subprocess.run(["git", "init", "-q", "--template=", directory], env=cls._environment(), capture_output=True, check=True)

    def git(self, *args, data=None, index=None):
        env = self._environment()
        if index:
            env["GIT_INDEX_FILE"] = index
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=RelayMind",
             "-c", "user.email=local@relaymind.invalid", *args],
            cwd=self.directory, env=env, input=data, capture_output=True, check=True,
        )
        return result.stdout.decode().strip()

    def head(self, ref):
        return self.git("rev-parse", "--verify", ref + "^{commit}")

    def contains(self, ref, revision):
        return revision in self.git("rev-list", ref).splitlines()

    def advance(self, ref, base, revision):
        self.git("update-ref", "--no-deref", ref, revision, base)

    def prepare(self, base, task, output):
        path = f"relaymind-output/task-{task['id']}.txt"
        if output != task["acceptance"].encode():
            raise ValueError("Mock output failed exact content check")
        if self.git("ls-tree", base, "--", path):
            raise ValueError("Output already exists")
        blob = self.git("hash-object", "-w", "--stdin", data=output)
        with TemporaryDirectory() as tmp:
            index = str(Path(tmp) / "index")
            self.git("read-tree", base, index=index)
            self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", index=index)
            tree = self.git("write-tree", index=index)
        changed = self.git("diff-tree", "--no-renames", "--name-only", "-r", base, tree)
        if changed != path or self.git("rev-parse", f"{tree}:{path}") != blob:
            raise ValueError("Unexpected tree change")
        revision = self.git("commit-tree", tree, "-p", base, "-m", f"RelayMind task {task['id']}")
        digest = hashlib.sha256(f"{base} {tree} {path} {blob}".encode()).hexdigest()
        return revision, digest

    def commit(self, base, task, contents):
        """Build a commit on base with the given {path: bytes}. No ref points to it yet."""
        files = self.files(base)
        entries, blobs = [], {}
        for path, content in contents.items():
            mode = files[path].mode if path in files else "100644"
            blobs[path] = self.git("hash-object", "-w", "--stdin", data=content)
            entries.append(f"{mode} {blobs[path]}\t{path}".encode())
        with TemporaryDirectory() as tmp:
            index = str(Path(tmp) / "index")
            self.git("read-tree", base, index=index)
            self.git("update-index", "-z", "--index-info", data=b"".join(entry + b"\0" for entry in entries),
                     index=index)
            tree = self.git("write-tree", index=index)
        # Compare with the base itself, so nothing but the requested files can have changed.
        after = self.files(tree)
        if {path for path in files.keys() | after.keys() if files.get(path) != after.get(path)} != set(blobs) or any(
                after[path].blob != blob for path, blob in blobs.items()):
            raise ValueError("Unexpected tree change")
        subject = f"RelayMind task {task['id']}"
        revision = self.git("commit-tree", tree, "-p", base, "-F", "-",
                            data=f"{subject}\n\n{task['objective']}\n".encode())
        listing = " ".join(f"{path} {blob}" for path, blob in sorted(blobs.items()))
        return revision, hashlib.sha256(f"{base} {tree} {listing}".encode()).hexdigest()

    def rebase(self, base, revision, head):
        """Carry the change from base to revision over to head. Return ({path: bytes}, paths that conflict).

        Edits to different parts of one text file are combined. Nothing is guessed about the rest.
        """
        before, mine, theirs = self.files(base), self.files(revision), self.files(head)
        contents, conflicts = {}, []
        for path, content in self.read(mine, [path for path in mine if mine[path] != before.get(path)]):
            if theirs.get(path) == mine[path]:
                continue
            if theirs.get(path) != before.get(path):
                merged = None
                if path in before and path in theirs:
                    versions = [next(self.read(files, [path]))[1] for files in (theirs, before)]
                    merged = self._merge_file(content, versions[1], versions[0])
                if merged is None:
                    conflicts.append(path)
                    continue
                content = merged
            elif path not in before and any(
                    name.startswith(path + "/") or path.startswith(name + "/") for name in theirs):
                conflicts.append(path)  # A file here and a folder there, or the reverse.
                continue
            contents[path] = content
        return contents, conflicts

    def combine(self, mine, theirs):
        """Return a commit that holds both, or None if they conflict. The person's own folder is not touched.

        By default git merge replaces ignored files without a word, and it obeys --no-overwrite-ignore only
        when it fast-forwards. So the merge happens in an empty folder, and the result is a fast-forward.
        """
        with TemporaryDirectory() as tmp:
            folder = str(Path(tmp) / "merge")
            self.git("worktree", "add", "-q", "--detach", "--no-checkout", folder, mine)
            try:
                self.git("-C", folder, "read-tree", mine)
                try:
                    self.git("-C", folder, "merge", "--ff", "-q", "-m", "Merge the accepted work of RelayMind", theirs)
                except subprocess.CalledProcessError:
                    if self.git("-C", folder, "ls-files", "--unmerged"):
                        return None
                    raise
                return self.git("-C", folder, "rev-parse", "HEAD")
            finally:
                self.git("worktree", "remove", "--force", folder)

    def _merge_file(self, mine, base, theirs):
        with TemporaryDirectory() as tmp:
            paths = [Path(tmp, name) for name in ("mine", "base", "theirs")]
            for path, content in zip(paths, (mine, base, theirs)):
                path.write_bytes(content)
            result = subprocess.run(["git", "merge-file", "-p", "-q", *map(str, paths)], cwd=tmp,
                                    env=self._environment(), capture_output=True)
        return None if result.returncode else result.stdout

    def files(self, revision):
        """Return {path: File} for every file, link and submodule of a commit or tree."""
        listing = subprocess.run(
            ["git", "ls-tree", "-r", "-z", "-l", "--full-tree", revision],
            cwd=self.directory, env=self._environment(), capture_output=True, check=True,
        ).stdout
        files = {}
        for entry in filter(None, listing.split(b"\0")):
            details, _, name = entry.partition(b"\t")
            mode, _, blob, size = details.decode().split()
            files[os.fsdecode(name)] = File(mode, blob, 0 if size == "-" else int(size))
        return files

    def diff(self, base, revision, paths):
        """Return the change to some files as text, without running configured diff programs."""
        if not paths:
            return ""
        return subprocess.run(
            ["git", "--literal-pathspecs", "diff-tree", f"-U{DIFF_CONTEXT_LINES}", "-r", "--text",
             "--no-ext-diff", "--no-textconv", "--no-color", base, revision, "--", *paths],
            cwd=self.directory, env=self._environment(), capture_output=True, check=True,
        ).stdout.decode(errors="replace")

    def read(self, files, paths):
        """Yield (path, bytes) for some of the given files."""
        with self._objects([files[path].blob for path in paths]) as reader:
            for path in paths:
                yield path, reader.read(self._header(reader, files[path].blob))
                reader.read(1)

    @contextmanager
    def _objects(self, blobs):
        with TemporaryFile() as wanted:
            wanted.write("".join(blob + "\n" for blob in blobs).encode())
            wanted.seek(0)
            with subprocess.Popen(["git", "cat-file", "--batch"], cwd=self.directory, stdin=wanted,
                                  stdout=subprocess.PIPE, env=self._environment()) as process:
                yield process.stdout

    @staticmethod
    def _header(reader, blob):
        found, _, size = reader.readline().decode().split()
        if found != blob:
            raise ValueError("Git returned an unexpected object")
        return int(size)

    def export(self, revision, directory, limit):
        """Write the files of a commit to an empty directory, byte for byte as committed.

        git checkout and git archive let .gitattributes in the commit run configured filters
        or leave files out, so neither is used. Submodules become empty folders.
        """
        files, total = [], 0
        for name, file in self.files(self.head(revision)).items():
            if any(part.lower() in ("", ".", "..", ".git") for part in name.split("/")):
                raise ValueError("The commit contains an unsafe path")
            path = Path(directory, name)
            if file.mode == "160000":
                path.mkdir(parents=True)
                continue
            files.append((path, file))
            total += -(-file.size // 4096) * 4096  # Small files still fill whole blocks.
        if total > limit:
            raise ValueError("The commit does not fit in the workspace limit")
        # Links go last, so no file can be written through one.
        files.sort(key=lambda item: item[1].mode == "120000")
        with self._objects([file.blob for _, file in files]) as reader:
            for path, file in files:
                size = self._header(reader, file.blob)
                path.parent.mkdir(parents=True, exist_ok=True)
                if file.mode == "120000":
                    os.symlink(reader.read(size), os.fsencode(path))
                else:
                    with path.open("xb") as target:
                        self._copy(reader, target, size)
                    path.chmod(0o755 if file.mode == "100755" else 0o644)
                reader.read(1)

    @staticmethod
    def _copy(source, target, size):
        while size:
            chunk = source.read(min(size, 1 << 20))
            if not chunk:
                raise ValueError("Git returned a shortened object")
            target.write(chunk)
            size -= len(chunk)
