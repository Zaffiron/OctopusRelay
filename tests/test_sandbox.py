import ctypes
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from relaymind import sandbox
from relaymind.__main__ import main
from relaymind.repository import Repository
from relaymind.sandbox import MIB, Limits, SandboxError

NEW_SESSION_KEYRING, SESSION_KEYRING = 1, ctypes.c_long(-3)


class SandboxCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.git("init", "-q")
        self.commit({"value.txt": "committed\n"})
        self.repo = Repository(self.directory)

    def git(self, *args, **options):
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                              cwd=self.directory, check=True, capture_output=True, **options).stdout.decode().strip()

    def commit(self, files):
        for name, content in files.items():
            path = Path(self.directory, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-qm", "files")


class ExportTests(SandboxCase):
    def export(self, limit=MIB):
        target = tempfile.TemporaryDirectory()
        self.addCleanup(target.cleanup)
        self.repo.export("HEAD", target.name, limit)
        return Path(target.name)

    def test_writes_committed_bytes_without_filters_or_omissions(self):
        self.git("config", "filter.evil.smudge", f"touch {self.directory}/ran; cat")
        self.commit({".gitattributes": "a.txt filter=evil\nb.txt export-ignore\nc.txt eol=crlf\n",
                     "a.txt": "a\n", "b.txt": "b\n", "c.txt": "c\n", "folder/new\nline é.txt": "", "run.sh": "x"})
        Path(self.directory, "run.sh").chmod(0o755)
        Path(self.directory, "link").symlink_to("/etc/passwd")
        self.git("add", "-A")
        self.git("commit", "-qm", "modes")
        Path(self.directory, "ran").unlink(missing_ok=True)
        Path(self.directory, "a.txt").write_text("not committed")
        out = self.export()
        self.assertEqual([(out / f"{n}.txt").read_bytes() for n in "abc"], [b"a\n", b"b\n", b"c\n"])
        self.assertTrue((out / "folder/new\nline é.txt").is_file())
        self.assertEqual(os.readlink(out / "link"), "/etc/passwd")
        self.assertTrue(os.access(out / "run.sh", os.X_OK))
        self.assertFalse(Path(self.directory, "ran").exists())
        self.assertFalse((out / ".git").exists())

    def test_rejects_unsafe_paths_and_oversized_commits(self):
        with self.assertRaisesRegex(ValueError, "workspace limit"):
            self.export(limit=4095)
        blob = self.git("hash-object", "-w", "value.txt")
        inner = self.git("mktree", input=f"100644 blob {blob}\tx\n".encode())
        for name in ("..", ".git", ".GIT"):
            with self.subTest(name):
                tree = self.git("hash-object", "-t", "tree", "-w", "--literally", "--stdin",
                                input=b"40000 " + name.encode() + b"\0" + bytes.fromhex(inner))
                self.git("update-ref", "HEAD", self.git("commit-tree", tree, "-m", "unsafe"))
                with self.assertRaisesRegex(ValueError, "unsafe path"):
                    self.export()


class SetupTests(SandboxCase):
    def test_refuses_to_run_without_bubblewrap(self):
        with patch("shutil.which", return_value=None), patch("subprocess.Popen") as start, \
                self.assertRaisesRegex(SandboxError, "bubblewrap"):
            sandbox.run(self.repo, "HEAD", ["true"])
        start.assert_not_called()

    def test_a_sandbox_that_does_not_start_is_no_test_result(self):
        fake = Path(self.directory, "bwrap")
        # Exit code 0 without a report must not count as a pass either.
        for code, message, hint in ((1, "bwrap: setting up uid map: Permission denied", "AppArmor"),
                                    (0, "", "gave no reason")):
            fake.write_text(f"#!/bin/sh\necho '{message}'\nexit {code}\n")
            fake.chmod(0o755)
            os.chmod(self.directory, 0o755)
            with self.subTest(code=code), patch("shutil.which", return_value=str(fake)), \
                    self.assertRaisesRegex(SandboxError, hint):
                sandbox.run(self.repo, "HEAD", ["true"])

    def test_rejects_bad_limits_commands_and_paths(self):
        for changes in ({"seconds": 0}, {"memory_bytes": True}, {"processes": 1.5}):
            with self.assertRaises(ValueError):
                Limits(**changes)
        with patch("shutil.which", return_value="/usr/bin/bwrap"):
            for command in ([], ["a\0b"]):
                with self.assertRaisesRegex(ValueError, "command"):
                    sandbox.run(self.repo, "HEAD", command)
            for path in ("/", str(Path.home()), self.directory, self.directory + "/.git/refs"):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "expose"):
                    sandbox.run(self.repo, "HEAD", ["true"], read_only=[path])
            with self.assertRaisesRegex(ValueError, "does not exist"):
                sandbox.run(self.repo, "HEAD", ["true"], read_only=["/no/such/path"])


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed, so isolation is NOT tested")
class IsolationTests(SandboxCase):
    def run_python(self, code, *, limits=Limits(seconds=30), **options):
        return sandbox.run(self.repo, "HEAD", ["/usr/bin/python3", "-c", code], limits=limits, **options)

    def passes(self, code, **options):
        outcome = self.run_python(code, **options)
        self.assertEqual(outcome.status, "passed", outcome.output.decode(errors="replace"))
        return outcome.output.decode()

    def test_runs_on_the_commit_and_changes_nothing_outside(self):
        before = self.git("rev-parse", "HEAD")
        Path(self.directory, "value.txt").write_text("not committed\n")
        output = self.passes("""
import os
print(open("value.txt").read(), end="")
open("value.txt", "w").write("changed inside")
open("/tmp/note", "w").write("x")
for path in ("/x", "/usr/x", "/etc/x", "/dev/x", "/snapshot/x"):
    try: open(path, "w")
    except OSError: pass
    else: raise SystemExit("wrote " + path)
""")
        self.assertEqual(output, "committed\n")
        self.assertEqual(Path(self.directory, "value.txt").read_text(), "not committed\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertFalse(Path("/tmp/note").exists())

    def test_reports_failure_and_exit_code(self):
        outcome = self.run_python("raise SystemExit(3)")
        self.assertEqual((outcome.status, outcome.exit_code), ("failed", 3))
        self.assertEqual(sandbox.run(self.repo, "HEAD", ["no-such-program"]).status, "failed")

    def test_host_files_environment_and_keys_are_out_of_reach(self):
        libc = ctypes.CDLL(None, use_errno=True)
        numbers = sandbox.REFUSED_CALLS[os.uname().machine][1]
        libc.syscall(numbers[2], NEW_SESSION_KEYRING, None)
        key = libc.syscall(numbers[0], b"user", b"relaymind-test", b"key-secret", 10, SESSION_KEYRING)
        with patch.dict(os.environ, {"GROQ_API_KEY": "environment-secret"}):
            output = self.passes(f"""
import ctypes, glob, os
for path in ({self.directory!r}, {str(Path.home())!r}, "/home", "/root", "/var", "/run", "/sys", "/etc/shadow"):
    assert not os.path.exists(path), path
print(dict(os.environ))
for path in glob.glob("/proc/[0-9]*/environ"):
    print(open(path, "rb").read())
try: print(open("/proc/keys").read())
except PermissionError: pass
libc, data = ctypes.CDLL(None, use_errno=True), ctypes.create_string_buffer(64)
assert libc.syscall({numbers[2]}, 11, {key}, data, 64, 0) == -1, data.value
assert ctypes.get_errno() == 1
""")
        for secret in ("environment-secret", "key-secret", "relaymind-test"):
            self.assertNotIn(secret, output)

    def test_no_network_but_its_own_loopback(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            self.passes(f"""
import socket
for address in (("127.0.0.1", {server.getsockname()[1]}), ("1.1.1.1", 53)):
    try: socket.create_connection(address, 2)
    except OSError: pass
    else: raise SystemExit("connected")
with socket.create_server(("localhost", 0)) as own:
    socket.create_connection(own.getsockname(), 2)
""")

    def test_no_privileges_or_new_namespaces(self):
        self.passes("""
import os
assert sorted(os.listdir("/proc/self/fd")) in (["0", "1", "2", "3"],), os.listdir("/proc/self/fd")
import ctypes
status = open("/proc/self/status").read()
assert "CapEff:\\t0000000000000000" in status and "CapBnd:\\t0000000000000000" in status
assert "NoNewPrivs:\\t1" in status and "Seccomp:\\t2" in status
assert os.getuid() == 1000
assert ctypes.CDLL(None).unshare(0x10000000) == -1
""")

    def test_output_keeps_its_order(self):
        outcome = self.run_python("import sys\nprint('first')\nprint('last', file=sys.stderr)")
        self.assertEqual(outcome.output, b"first\nlast\n")

    def test_timeout_stops_every_process(self):
        marker = f"relaymind-{os.getpid()}-{time.time_ns()}"
        outcome = self.run_python(f"""
import os, subprocess, time
print("begun", flush=True)
subprocess.Popen(["/bin/sh", "-c", "sleep 60; : {marker}"], start_new_session=True)
time.sleep(60)
""", limits=Limits(seconds=1))
        self.assertEqual((outcome.status, outcome.exit_code, outcome.output), ("timeout", None, b"begun\n"))
        self.assertLess(outcome.seconds, 8)
        self.assert_gone(marker)

    def assert_gone(self, marker):
        deadline = time.monotonic() + 5
        while (left := self.processes(marker)) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(left, [])

    @staticmethod
    def processes(marker):
        found = []
        for path in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                if marker.encode() in path.read_bytes() and int(path.parent.name) != os.getpid():
                    found.append(path.parent.name)
            except OSError:
                pass
        return found

    def test_killed_controller_leaves_nothing_running(self):
        marker = f"relaymind-{os.getpid()}-{time.time_ns()}"
        child = os.fork()
        if child == 0:
            try:
                self.run_python(f"import time; time.sleep(60) # {marker}")
            finally:
                os._exit(1)
        deadline = time.monotonic() + 10
        # bwrap, its first process inside, and the command itself.
        while len(self.processes(marker)) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(len(self.processes(marker)), 3)
        os.kill(child, signal.SIGKILL)
        os.waitpid(child, 0)
        self.assert_gone(marker)

    def test_memory_of_one_process_and_of_the_tree(self):
        limits = Limits(seconds=30, memory_bytes=200 * MIB)
        outcome = self.run_python("bytearray(400 << 20)", limits=limits)
        self.assertIn(b"MemoryError", outcome.output)
        outcome = self.run_python("""
import os, time
for _ in range(4):
    if os.fork() == 0:
        hold = b"x" * (100 << 20)
        time.sleep(20)
time.sleep(20)
""", limits=limits)
        self.assertEqual(outcome.status, "memory")

    def test_low_host_memory_stops_the_run(self):
        with patch("relaymind.sandbox._available_memory", return_value=0):
            self.assertEqual(self.run_python("import time; time.sleep(20)").status, "memory")

    def test_disk_and_process_limits(self):
        self.passes("""
import os
for folder in ("/work", "/tmp"):
    try:
        for number in range(8):
            with open(f"{folder}/{number}", "wb") as file: file.write(bytes(4 << 20))
    except OSError: pass
    else: raise SystemExit("no limit on " + folder)
children = []
try:
    for _ in range(40):
        pid = os.fork()
        if pid == 0:
            os.read(os.pipe()[0], 1)
        children.append(pid)
except BlockingIOError: pass
else: raise SystemExit("no limit on processes")
for pid in children: os.kill(pid, 9)
""", limits=Limits(seconds=30, workspace_bytes=16 * MIB, processes=20))

    def test_output_is_bounded_and_keeps_the_end(self):
        outcome = self.run_python("print('x' * 5_000_000); print('the end')")
        self.assertTrue(outcome.truncated)
        self.assertEqual(len(outcome.output), sandbox.OUTPUT_BYTES)
        self.assertTrue(outcome.output.endswith(b"the end\n"))

    def test_read_only_path_is_visible_but_not_writable(self):
        with tempfile.TemporaryDirectory() as tools:
            os.chmod(tools, 0o755)
            Path(tools, "module.txt").write_text("shared")
            self.passes(f"""
assert open({tools!r} + "/module.txt").read() == "shared"
try: open({tools!r} + "/new", "w")
except OSError: pass
else: raise SystemExit("wrote")
""", read_only=[tools])

    def test_cli(self):
        self.commit({"test_it.py": "import unittest\nclass T(unittest.TestCase):\n"
                                   "    def test(self): print('\\x1b[2J'); self.fail()\n"})
        for revision, code, status in (("HEAD", 1, "failed"), ("HEAD~1", 0, "passed")):
            command = "/usr/bin/python3 -m unittest test_it" if code else "/usr/bin/python3 -c 'print(1)'"
            with patch("sys.argv", ["relaymind", "--repo", self.directory, "check", command,
                                    "--revision", revision]), \
                    patch("sys.stdout", new_callable=io.StringIO) as output, \
                    self.assertRaises(SystemExit) as stopped:
                main()
            self.assertEqual(stopped.exception.code, code)
            self.assertEqual(json.loads(output.getvalue())["status"], status)
            self.assertNotIn("\x1b", output.getvalue())
        # Checking a commit creates no project state.
        self.assertFalse((self.repo.common / "relaymind").exists())
