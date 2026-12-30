"""Find, check and create the folders of projects, for people who do not use a command line."""

import os
import shutil
import subprocess
from pathlib import Path

from .repository import Repository, inside_windows, on_windows_drive

FOLDERS_SHOWN = 500
DIALOG_SECONDS = 1800
WINDOWS_USERS = Path("/mnt/c/Users")
NOT_PEOPLE = {"all users", "default", "default user", "public"}


def open_folder(text, *, create=False):
    """Return the top folder of the Git repository at a path. With create, make a new empty one first."""
    if not isinstance(text, str) or not text.strip() or "\0" in text:
        raise ValueError("Enter a folder")
    path = Path(text.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("Enter the full path of the folder")
    if create:
        if path.exists() and (not path.is_dir() or any(path.iterdir())):
            raise ValueError("This folder already exists and is not empty")
        path.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", path], check=True, capture_output=True, env=Repository._environment())
        Repository(path).git("commit", "--allow-empty", "-q", "-m", "Start")
    if not path.is_dir():
        raise ValueError("This folder does not exist")
    try:
        top = Path(Repository(path).git("rev-parse", "--show-toplevel"))
    except subprocess.CalledProcessError as error:
        reason = error.stderr.decode(errors="replace").strip()
        if "not a git repository" in reason:
            if not create and not any(path.iterdir()):  # For example one just made in the folder window of Windows.
                return open_folder(text, create=True)
            reason = "This folder is not a Git repository. Choose one that is, or create a new project folder"
        raise ValueError(reason) from None
    try:
        Repository(top).head("HEAD")
    except subprocess.CalledProcessError:
        raise ValueError("This Git repository has no commit yet. Save your files in a first commit") from None
    return top


def has_folder_window():
    return inside_windows() and shutil.which("powershell.exe") is not None


def choose_in_window():
    """Show the folder window of Windows and wait. Return the chosen folder, or None if the person closed it."""
    def run(*command):
        return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, check=True,
                              timeout=DIALOG_SECONDS).stdout.decode(errors="replace").strip("\r\n")

    try:
        script = run("wslpath", "-w", str(Path(__file__).with_name("choose_folder.ps1")))
        chosen = run("powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", script)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("The folder window of Windows did not open. Use the list instead") from None
    if not chosen:
        return None
    try:
        return run("wslpath", "-u", chosen)
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"Octopus Relay cannot reach this folder: {chosen}. Choose one on a drive of this computer") from None


def _windows_home():
    """The person's own folder in Windows, or the one that holds everybody's if it is not clear which."""
    try:
        people = [path for path in WINDOWS_USERS.iterdir() if path.is_dir() and path.name.lower() not in NOT_PEOPLE]
    except OSError:
        return None
    return people[0] if len(people) == 1 else WINDOWS_USERS


def _as_shown(path):
    """Write a folder of a Windows drive as Windows does."""
    text = str(path)
    return f"{text[5].upper()}:\\" + text[7:].replace("/", "\\") if on_windows_drive(path) else text


def browse(text=""):
    """List the folders inside a folder. Hidden ones are left out."""
    windows = _windows_home() if inside_windows() else None
    path = Path(text).expanduser() if text else windows or Path.home()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("This folder does not exist")
    path = path.resolve()
    found = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if not entry.name.startswith(".") and entry.is_dir():
                        found.append({"name": entry.name, "path": str(path / entry.name),
                                      "project": (path / entry.name / ".git").exists()})
                except OSError:
                    continue  # Not readable for this person.
    except PermissionError:
        raise ValueError("You may not open this folder") from None
    found.sort(key=lambda folder: (not folder["project"], folder["name"].lower()))
    places = [{"name": "Windows files", "path": str(windows)}, {"name": "Linux files", "path": str(Path.home())}] if windows \
        else [{"name": "Home", "path": str(Path.home())}]
    return {"path": str(path), "shown": _as_shown(path), "parent": str(path.parent) if path.parent != path else None,
            "project": (path / ".git").exists(), "folders": found[:FOLDERS_SHOWN], "places": places}
