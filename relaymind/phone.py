"""Open the page on a phone, over the person's own private network with Tailscale.

The dashboard itself still listens on this computer only. Tailscale passes on what comes from devices of the
person's own Tailscale network. Being in that network is not enough: a device must also be approved with a code
that only the page on this computer shows, and gets a key of its own that can be taken back.
"""

import hashlib
import hmac
import json
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .repository import inside_windows

PORT = 8765  # The port of the address that the phone opens. It stays the same when the dashboard has another.
CODE_SECONDS = 600
CODE_TRIES = 5
DEVICES = 20
WINDOWS_PROGRAM = Path("/mnt/c/Program Files/Tailscale/tailscale.exe")
MAC_PROGRAM = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")


def program():
    """The Tailscale of this computer. On Windows that is the one in Windows, not one inside WSL."""
    if inside_windows():
        return shutil.which("tailscale.exe") or (str(WINDOWS_PROGRAM) if WINDOWS_PROGRAM.exists() else None)
    return shutil.which("tailscale") or (str(MAC_PROGRAM) if MAC_PROGRAM.exists() else None)


def _tailscale(*arguments):
    found = program()
    if not found:
        raise ValueError("Tailscale is not installed on this computer")
    try:
        result = subprocess.run([found, *arguments], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Tailscale did not answer. Open it and look whether it is connected") from None
    if result.returncode:
        reason = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise ValueError(f"Tailscale refused: {reason[:500] or f'code {result.returncode}'}")
    return result.stdout.decode(errors="replace")


def _read(*arguments):
    try:
        found = json.loads(_tailscale(*arguments) or "null") or {}
    except ValueError as error:
        if isinstance(error, json.JSONDecodeError):
            raise ValueError("Tailscale gave an answer that Octopus Relay does not understand") from None
        raise
    return found if isinstance(found, dict) else {}


def _own_name(status=None):
    status = status or _read("status", "--json", "--peers=false")
    name = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
    if status.get("BackendState") != "Running" or not name:
        raise ValueError("Tailscale is not connected. Open it on this computer and sign in")
    return name


def _full_name():
    status = _read("status", "--json", "--peers=false")
    name = _own_name(status)
    if not (status.get("CurrentTailnet") or {}).get("MagicDNSEnabled"):
        raise ValueError("Turn on MagicDNS in the DNS settings of Tailscale, so that your phone finds this computer")
    return name


def _target(port):
    return f"http://localhost:{port}"


def _rule(name, ports):
    """Ask Tailscale who uses the port now: "ours" for a rule to one of these dashboard ports, "other" or "free".

    The person or another program can change the rules at any time, so what was saved proves nothing by itself.
    """
    served, port = _read("serve", "status", "--json"), str(PORT)
    if any(port in (part.get("TCP") or {}) for part in (served.get("Foreground") or {}).values()):
        return "other"
    kind = (served.get("TCP") or {}).get(port)
    if kind is None:
        return "free"
    rules = ((served.get("Web") or {}).get(f"{name}:{port}") or {}).get("Handlers") or {}
    # Compared as a whole: a rule with any other setting was changed by someone.
    return "ours" if kind == {"HTTP": True} and rules.get("/") in [{"Proxy": _target(port)} for port in ports] else "other"


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


class Phone:
    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        self.name = None  # The full name of this computer in the Tailscale network, while the phone may connect.
        self.code, self.code_ends, self.code_tries = None, 0, 0
        self.devices = settings.read("devices.json", {})

    def state(self):
        return {"installed": program() is not None, "on": self.name is not None,
                # Browsers may warn about a full name without a certificate, although Tailscale encrypts it.
                "addresses": [f"http://{host}" for host in self.hosts()],
                "devices": [{"id": number, "name": device["name"], "added": device["added"]}
                            for number, device in self.devices.items()]}

    def hosts(self):
        name = self.name
        return [f"{name.split('.')[0]}:{PORT}", f"{name}:{PORT}"] if name else []

    def _record(self):
        """What was wanted last, and the dashboard ports that a rule of this app may point to."""
        saved = self.settings.read("phone.json", {})
        # The first version wrote a single "port", which counts only while it was on.
        ports = saved.get("ports", [saved["port"]] if saved.get("on") and "port" in saved else [])
        return {"on": saved.get("on") is True, "ports": ports}

    def turn_on(self, port):
        """Let Tailscale pass requests on to the dashboard at this port."""
        with self.lock:
            name, before = _full_name(), self._record()
            if _rule(name, before["ports"]) == "other":
                raise ValueError(f"Tailscale already uses port {PORT} for something else. Look at: tailscale serve status")
            # Written first: if this ends halfway, the next start still knows either rule as its own.
            self.settings.write("phone.json", {**before, "ports": [*before["ports"], port]})
            problem = None
            try:
                _tailscale("serve", "--bg", "--yes", f"--http={PORT}", "--set-path=/", _target(port))
            except ValueError as error:
                problem = error
            try:
                active = _rule(name, [port]) == "ours"
            except ValueError as error:
                raise problem or error from None  # Nobody knows whether the rule is there, so both stay noted.
            if not active:
                self.settings.write("phone.json", before)
                raise problem or ValueError("Tailscale did not keep the rule for your phone. Try again")
            self.settings.write("phone.json", {"on": True, "ports": [port]})
            self.name = name

    def turn_off(self):
        """Close the way in. The approved devices stay, for the next time, and so does every rule of someone else."""
        with self.lock:
            self.name = self.code = None
            before = self._record()
            self.settings.write("phone.json", {**before, "on": False})  # A restart must not open it again.
            if not before["ports"]:
                return
            name = _own_name()
            if _rule(name, before["ports"]) == "ours":
                problem = None
                try:
                    # Without the path, Tailscale would remove everything on this port.
                    _tailscale("serve", "--yes", f"--http={PORT}", "--set-path=/", "off")
                except ValueError as error:
                    problem = error
                if _rule(name, before["ports"]) == "ours":
                    raise problem or ValueError("Tailscale did not remove the rule for your phone. Try again")
            self.settings.write("phone.json", {"on": False, "ports": []})

    def wanted(self):
        return self.settings.read("phone.json", {}).get("on") is True

    def new_code(self):
        with self.lock:
            if not self.name:
                raise ValueError("Turn on the use from your phone first")
            self.code = f"{secrets.randbelow(10 ** 8):08}"
            self.code_ends, self.code_tries = time.monotonic() + CODE_SECONDS, CODE_TRIES
            return {"code": self.code, "minutes": CODE_SECONDS // 60}

    def approve(self, code, name):
        """Swap the code, once, for a key that only this device has."""
        with self.lock:
            if not self.code or time.monotonic() > self.code_ends:
                raise ValueError("No code is waiting. Ask for a new one on your computer")
            digits = "".join(str(code).split())
            if not hmac.compare_digest(digits.encode(), self.code.encode()):
                self.code_tries -= 1
                if not self.code_tries:
                    self.code = None
                raise ValueError("This code is wrong")
            name = " ".join(str(name or "").split())[:40] or "Phone"
            if len(self.devices) >= DEVICES:
                raise ValueError("Too many devices are approved. Remove one on your computer first")
            self.code = None
            key = secrets.token_urlsafe(32)
            # Only a hash is kept, so the file lets nobody in.
            self._keep({**self.devices, secrets.token_hex(4): {"name": name, "key": _hash(key), "added": int(time.time())}})
            return {"key": key}

    def remove(self, number):
        with self.lock:
            if number not in self.devices:
                raise ValueError("This device is not approved any more")
            self._keep({key: device for key, device in self.devices.items() if key != number})

    def _keep(self, devices):
        self.settings.write("devices.json", devices)
        self.devices = devices

    def knows(self, key):
        given = _hash(key)
        return any([hmac.compare_digest(given, device["key"]) for device in self.devices.values()])
