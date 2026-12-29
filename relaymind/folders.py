"""Find, check and create the folders of projects, for people who do not use a command line."""

import os
import subprocess
from pathlib import Path
from platform import release

from .repository import Repository

FOLDERS_SHOWN = 500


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
            reason = "This folder is not a Git repository. Choose one that is, or create a new project folder"
        raise ValueError(reason) from None
    try:
        Repository(top).head("HEAD")
    except subprocess.CalledProcessError:
        raise ValueError("This Git repository has no commit yet. Save your files in a first commit") from None
    return top


def browse(text=""):
    """List the folders inside a folder. Hidden ones are left out."""
    path = Path(text).expanduser() if text else Path.home()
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
    places = [{"name": "Home", "path": str(Path.home())}]
    if Path("/mnt/c/Users").is_dir():  # Inside Windows, where the person's own files are.
        places.append({"name": "Windows files", "path": "/mnt/c/Users"})
    return {"path": str(path), "parent": str(path.parent) if path.parent != path else None,
            "project": (path / ".git").exists(), "folders": found[:FOLDERS_SHOWN], "places": places,
            "slow": "microsoft" in release().lower() and str(path).startswith("/mnt/")}
