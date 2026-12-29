import hashlib
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


class Repository:
    """Build snapshots without checking out files or running repository code."""

    def __init__(self, directory):
        self.directory = directory
        self.common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))

    def git(self, *args, data=None, index=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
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
