import hashlib
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile


class Repository:
    """Build snapshots without checking out files or running repository code."""

    def __init__(self, directory):
        self.directory = directory
        self.common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))

    @staticmethod
    def _environment():
        return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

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

    def export(self, revision, directory, limit):
        """Write the files of a commit to an empty directory, byte for byte as committed.

        git checkout and git archive let .gitattributes in the commit run configured filters
        or leave files out, so neither is used. Submodules become empty folders.
        """
        listing = subprocess.run(
            ["git", "ls-tree", "-r", "-z", "-l", "--full-tree", self.head(revision)],
            cwd=self.directory, env=self._environment(), capture_output=True, check=True,
        ).stdout
        files, total = [], 0
        for entry in filter(None, listing.split(b"\0")):
            details, _, name = entry.partition(b"\t")
            mode, kind, blob, size = details.split()
            if any(part.lower() in (b"", b".", b"..", b".git") for part in name.split(b"/")):
                raise ValueError("The commit contains an unsafe path")
            path = Path(directory, os.fsdecode(name))
            if kind == b"commit":
                path.mkdir(parents=True)
                continue
            files.append((path, mode, blob))
            total += -(-int(size) // 4096) * 4096  # Small files still fill whole blocks.
        if total > limit:
            raise ValueError("The commit does not fit in the workspace limit")
        # Links go last, so no file can be written through one.
        files.sort(key=lambda file: file[1] == b"120000")
        with TemporaryFile() as wanted:
            wanted.write(b"".join(blob + b"\n" for _, _, blob in files))
            wanted.seek(0)
            with subprocess.Popen(["git", "cat-file", "--batch"], cwd=self.directory, stdin=wanted,
                                  stdout=subprocess.PIPE, env=self._environment()) as reader:
                for path, mode, blob in files:
                    found, _, size = reader.stdout.readline().split()
                    if found != blob:
                        raise ValueError("Git returned an unexpected object")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if mode == b"120000":
                        os.symlink(reader.stdout.read(int(size)), os.fsencode(path))
                    else:
                        with path.open("xb") as file:
                            self._copy(reader.stdout, file, int(size))
                        path.chmod(0o755 if mode == b"100755" else 0o644)
                    reader.stdout.read(1)

    @staticmethod
    def _copy(source, target, size):
        while size:
            chunk = source.read(min(size, 1 << 20))
            if not chunk:
                raise ValueError("Git returned a shortened object")
            target.write(chunk)
            size -= len(chunk)
