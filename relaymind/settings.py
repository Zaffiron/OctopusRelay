"""What the app remembers for one person: project folders, reviewed AI services and API keys.

Everything stays in a folder that only its owner can open. Keys are in a file of their own and are
never given out again, not even to the page.
"""

import json
import os
import secrets
import time
from pathlib import Path

from .cloud_config import key_names, read_entries, routes_from
from .routing import Router

ENTRY_FIELDS = {"provider", "account", "model", "endpoint", "port", "browser", "priority", "pricing", "privacy", "context_bytes",
                "token_limits", "quotas", "plan_format", "enabled", "only_reviews"}


def default_directory():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "octopus-relay"


def write_private(path, data):
    """Replace a file in one step, readable by its owner only."""
    draft = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
        os.replace(draft, path)
    except BaseException:
        draft.unlink(missing_ok=True)
        raise


class Settings:
    def __init__(self, directory=None, services=None):
        """services is another file for the routes, such as one written by hand."""
        self.directory = Path(directory or default_directory())
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.services = Path(services or self.directory / "services.json")

    def read(self, name, default):
        path = self.directory / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

    def write(self, name, data):
        write_private(self.directory / name, data)

    def folders(self):
        return [Path(path) for path in self.read("folders.json", [])]

    def remember_folders(self, folders):
        self.write("folders.json", [str(path) for path in folders])

    def key(self, name):
        return self.read("keys.json", {}).get(name) or os.environ.get(name)

    def entries(self):
        return read_entries(self.services) if self.services.exists() else []

    def routes(self):
        return routes_from(self.entries(), self.key)

    @staticmethod
    def entry_key(entry):
        return f"{entry.get('provider')}/{entry.get('account')}/{entry.get('model')}"

    def save_service(self, entry, *, key=None, replaces=None):
        """Add a reviewed route, or put it in the place of another. Nothing is saved unless all of it is valid."""
        if not isinstance(entry, dict) or set(entry) - ENTRY_FIELDS:
            raise ValueError("Unknown setting for an AI service")
        entries = self.entries()
        places = [index for index, old in enumerate(entries) if self.entry_key(old) == replaces]
        if replaces is not None and not places:
            raise ValueError("This AI service is not in the configuration any more")
        if places:
            entries[places[0]] = entry
        else:
            entries.append(entry)
        names = key_names(entry.get("provider"))
        name = names[0] if names else None
        if key and (not isinstance(key, str) or not key.isascii() or not key.isprintable() or " " in key):
            raise ValueError("An API key has no spaces or special characters")
        routes = routes_from(entries, self.key)
        Router(None, routes)  # Checks what the routes have to be together.
        if names and not key and not any(self.key(candidate) for candidate in names):
            raise ValueError("Enter the API key of this service")
        if name and key:
            self.write("keys.json", {**self.read("keys.json", {}), name: key})
        write_private(self.services, entries)

    def remove_service(self, key):
        entries = self.entries()
        kept = [entry for entry in entries if self.entry_key(entry) != key]
        if len(kept) == len(entries):
            raise ValueError("This AI service is not in the configuration any more")
        write_private(self.services, kept)

    def running(self):
        """Where a dashboard was last started: {"port": ..., "key": ...}. It may have ended since."""
        return self.read("running.json", None)

    def started(self, port, key):
        self.write("running.json", {"port": port, "key": key, "since": int(time.time())})
