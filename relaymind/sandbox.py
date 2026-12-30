"""Run one command on a copy of a commit, cut off from the rest of the computer.

The code under test is untrusted. It sees the installed programs in /usr read-only, a
throwaway copy of the commit in /work, and an empty /tmp. It has no network, no home
folder, no keys or environment variables of the controller and no way to change the repository.
Only its exit code and the end of its output come back. The command itself must come
from the operator, never from a model.

Isolation is done by bubblewrap (bwrap 0.8 or newer). Without it nothing runs.

Limits: the kernel is shared, so this does not stop a kernel exploit. Memory use of the
whole process tree is sampled, not capped by the kernel, so a burst can briefly exceed it.
"""

import json
import os
import platform
import select
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

MIB = 1024 * 1024
OUTPUT_BYTES = 65536
SAMPLE_SECONDS = 0.1
# Memory hidden from per-process figures still lowers what the computer has left.
HOST_RESERVE_BYTES = 256 * MIB
KILL_SECONDS = 10
NOBODY = 65534

ETC_FILES = {
    "passwd": "worker:x:1000:1000::/tmp:/bin/sh\n",
    "group": "worker:x:1000:\n",
    "hosts": "127.0.0.1 localhost\n::1 localhost\n",
}
# Enough to start installed programs. The rest of /etc stays hidden.
ETC_SHARED = ("alternatives", "ld.so.cache", "ld.so.conf", "ld.so.conf.d")

# Refused system calls, by machine: the ELF machine number, then add_key, request_key, keyctl,
# perf_event_open, bpf, userfaultfd and the three of io_uring. The first three would read keys
# from the kernel keyring of whoever started the controller. Tests seldom need the others, and
# they have a history of kernel bugs.
REFUSED_CALLS = {
    "x86_64": (62, (248, 249, 250, 298, 321, 323, 425, 426, 427)),
    "aarch64": (183, (217, 218, 219, 241, 280, 282, 425, 426, 427)),
}


class SandboxError(ValueError):
    """The sandbox could not run the command. This says nothing about the code under test."""


@dataclass(frozen=True)
class Limits:
    seconds: int = 300
    memory_bytes: int = 2048 * MIB
    workspace_bytes: int = 512 * MIB  # Applies to /work and to /tmp separately.
    processes: int = 256

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in vars(self).values()):
            raise ValueError("Sandbox limits must be positive whole numbers")


@dataclass(frozen=True)
class Outcome:
    status: str  # "passed", "failed", "timeout" or "memory"
    exit_code: int | None
    seconds: float
    output: bytes  # Untrusted. The last OUTPUT_BYTES of stdout and stderr together.
    truncated: bool


def run(repo, revision, command, *, limits=Limits(), read_only=(), entered=""):
    """Run command, a list of words, on a copy of revision. read_only names extra host paths to show.

    entered is what a person would type. After it, the command finds the end of its input.
    """
    if not command or any(not isinstance(word, str) or "\0" in word for word in command):
        raise ValueError("Provide a command to run")
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SandboxError("The sandbox needs bubblewrap. Install the package named bubblewrap")
    shared = [shared_path(path, repo) for path in read_only]
    with TemporaryDirectory(prefix="relaymind-") as tmp:
        snapshot, etc = Path(tmp, "snapshot"), Path(tmp, "etc")
        snapshot.mkdir()
        etc.mkdir()
        repo.export(revision, snapshot, limits.workspace_bytes)
        for name, text in ETC_FILES.items():
            (etc / name).write_text(text)
        identity = {}
        if os.geteuid() == 0:
            # Real root is exempt from process limits, so it never runs the code.
            identity = {"user": NOBODY, "group": NOBODY, "extra_groups": []}
            for folder, folders, files in os.walk(tmp):
                for name in (".", *folders, *files):
                    os.chown(Path(folder, name), NOBODY, NOBODY, follow_symlinks=False)
        return _supervise(bwrap, [*_isolation(snapshot, etc, shared, limits), "--",
                                  *_limited(command, limits)], limits, identity, entered.encode())


def shared_path(path, repo):
    path = os.path.abspath(path)
    real = Path(path).resolve()
    if not real.exists():
        raise ValueError(f"Read-only path does not exist: {path}")
    history = repo.common.resolve()
    if (Path.home().resolve().is_relative_to(real) or history.is_relative_to(real)
            or real.is_relative_to(history)):
        raise ValueError(f"Read-only path would expose the home folder or the repository: {path}")
    return str(real), path


def _isolation(snapshot, etc, shared, limits):
    size = str(limits.workspace_bytes)
    options = [
        "--unshare-all", "--unshare-user", "--disable-userns", "--uid", "1000", "--gid", "1000",
        "--cap-drop", "ALL", "--die-with-parent", "--new-session", "--hostname", "sandbox",
        "--clearenv", "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin", "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8", "--setenv", "TZ", "UTC",
        # Else what a program prints comes after the test's own report, and pushes it out of the end that a model sees.
        "--setenv", "PYTHONUNBUFFERED", "1",
        "--ro-bind", "/usr", "/usr",
    ]
    for name in ("bin", "sbin", "lib", "lib32", "lib64"):
        path = Path("/", name)
        if path.is_symlink():
            options += ["--symlink", os.readlink(path), str(path)]
        else:
            options += ["--ro-bind-try", str(path), str(path)]
    for name in ETC_FILES:
        options += ["--ro-bind", str(etc / name), f"/etc/{name}"]
    for name in ETC_SHARED:
        options += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    options += [
        "--proc", "/proc", "--ro-bind", "/dev/null", "/proc/keys", "--dev", "/dev", "--size", str(64 * MIB), "--tmpfs", "/dev/shm",
        "--remount-ro", "/dev", "--size", size, "--tmpfs", "/tmp", "--size", size, "--tmpfs", "/work",
        "--ro-bind", str(snapshot), "/snapshot",
    ]
    for source, target in shared:
        options += ["--ro-bind", source, target]
    # Last, because earlier options still create their mount points here.
    return options + ["--remount-ro", "/", "--chdir", "/work"]


def _call_filter():
    """A seccomp program that answers the refused calls with "not permitted"."""
    try:
        machine, refused = REFUSED_CALLS[platform.machine()]
    except KeyError:
        raise SandboxError(f"The sandbox does not support {platform.machine()} processors") from None
    load, equal, at_least, answer = 0x20, 0x15, 0x35, 0x06
    architecture = 0xC0000000 | machine  # 64-bit, little-endian
    count = len(refused)
    program = [
        (load, 0, 0, 4), (equal, 0, count + 3, architecture),
        # Numbers from here on are a second way to make the same calls on x86.
        (load, 0, 0, 0), (at_least, count + 1, 0, 0x40000000),
        *((equal, count - position, 0, call) for position, call in enumerate(refused)),
        (answer, 0, 0, 0x7FFF0000), (answer, 0, 0, 0x00050001),
    ]
    return b"".join(struct.pack("=HBBI", *step) for step in program)


def _limited(command, limits):
    # Set inside, where the process limit counts only the sandbox's own processes. The processor time is more than all
    # cores can spend, so that a busy loop ends with the verdict "timeout" and not as a failure without a reason.
    processor_seconds = (limits.seconds + 1) * (os.cpu_count() or 1)
    return [
        "/usr/bin/prlimit", "--core=0", "--nofile=1024", f"--fsize={limits.workspace_bytes}",
        f"--data={limits.memory_bytes}", f"--cpu={processor_seconds}", f"--nproc={limits.processes}",
        "/usr/bin/nice", "-n", "10",
        "/bin/sh", "-c", 'cp -a /snapshot/. /work/ || exit 125; exec "$@"', "sh", *command,
    ]


def _supervise(bwrap, arguments, limits, identity, entered=b""):
    started = time.monotonic()
    with TemporaryFile() as status, TemporaryFile() as calls, TemporaryFile() as typed:
        typed.write(entered)
        typed.seek(0)
        calls.write(_call_filter())
        calls.seek(0)
        try:
            process = subprocess.Popen(
                [bwrap, "--json-status-fd", str(status.fileno()), "--seccomp", str(calls.fileno()), *arguments],
                stdin=typed if entered else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                pass_fds=(status.fileno(), calls.fileno()), start_new_session=True, cwd="/",
                # The sandbox can read the environment of its first process, so give it none.
                env={}, **identity,
            )
        except OSError as error:
            raise SandboxError(f"The sandbox did not start: {error.strerror}") from None
        try:
            verdict, output, truncated = _watch(process, started, limits)
        finally:
            process.kill()
            process.wait()
            process.stdout.close()
        status.seek(0)
        report = status.read(OUTPUT_BYTES)
    seconds = round(time.monotonic() - started, 3)
    if verdict:
        return Outcome(verdict, None, seconds, output, truncated)
    code = _exit_code(report)
    if code is None:
        raise SandboxError("The sandbox did not start: " + _reason(output))
    return Outcome("failed" if code else "passed", code, seconds, output, truncated)


def _exit_code(report):
    """The command's exit code, or None if bwrap failed by itself. That must not pass for a result."""
    for line in report.splitlines():
        try:
            code = json.loads(line).get("exit-code")
        except (ValueError, AttributeError):
            return None
        if type(code) is int:
            return code
    return None


def _reason(output):
    text = output.decode(errors="replace").strip()[-500:] or "bwrap gave no reason"
    if "uid map" in text or "namespace" in text:
        text += (". This system may block user namespaces. On Ubuntu 24.04 or newer, "
                 "load the AppArmor profile bwrap-userns-restrict from apparmor-profiles")
    return text


def _watch(process, started, limits):
    """Collect output until every process has ended. Return the limit that was hit, if any."""
    stream = process.stdout.fileno()
    verdict, tail, truncated = None, bytearray(), False
    deadline, sample_at = started + limits.seconds, 0
    while True:
        if select.select([stream], [], [], SAMPLE_SECONDS)[0]:
            chunk = os.read(stream, 65536)
            if not chunk:
                return verdict, bytes(tail), truncated
            tail += chunk
            if len(tail) > OUTPUT_BYTES:
                del tail[:-OUTPUT_BYTES]
                truncated = True
        now = time.monotonic()
        if verdict:
            if now > deadline:
                raise SandboxError("The sandbox could not be stopped")
            continue
        if now >= deadline:
            verdict = "timeout"
        elif now >= sample_at:
            sample_at = now + SAMPLE_SECONDS
            if _tree_memory(process.pid) > limits.memory_bytes or _available_memory() < HOST_RESERVE_BYTES:
                verdict = "memory"
        if verdict:
            # bwrap takes every process in the sandbox down with it.
            process.kill()
            deadline = now + KILL_SECONDS


def _tree_memory(root):
    """Resident bytes of root and its descendants. Shared pages count once for each process."""
    children, resident = {}, {}
    for name in os.listdir("/proc"):
        if name.isdecimal():
            try:
                fields = Path("/proc", name, "stat").read_text(errors="replace").rpartition(")")[2].split()
            except OSError:
                continue  # It ended meanwhile.
            children.setdefault(int(fields[1]), []).append(int(name))
            resident[int(name)] = int(fields[21])
    total, pending = 0, [root]
    while pending:
        pid = pending.pop()
        total += resident.get(pid, 0)
        pending += children.get(pid, ())
    return total * os.sysconf("SC_PAGE_SIZE")


def _available_memory():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise SandboxError("Cannot read the available memory")
