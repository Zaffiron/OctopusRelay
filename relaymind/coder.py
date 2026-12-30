"""The local AI of the coder in AI-Companion-Z: find it, describe it as an AI service, and start its server.

Relay uses only the model. The coder's own agent works in the files directly, and here every change has to pass
the check and a review first.
"""

import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from .repository import inside_windows, on_windows_drive

NAME = "AI-Companion-Z"
START_SCRIPT = "scripts/run-qwen4-ud-iq2_xs.bat"
# Room in the model's window for the instructions, the form of the answer, and the short thinking that the server allows.
RESERVED_TOKENS = 4096


def find(folders=()):
    """Return the coder's folder if AI-Companion-Z is beside Octopus Relay or one of the project folders."""
    places = [Path(__file__).resolve().parents[2], *(Path(folder).parent for folder in folders)]
    return next((place / NAME / "coder" for place in places if (place / NAME / "coder/config/pi/models.json").is_file()), None)


def describe(folder):
    """What Relay has to know about the model, from the coder's own settings. None if they are not as expected."""
    try:
        provider = json.loads((folder / "config/pi/models.json").read_text(encoding="utf-8-sig"))["providers"]["polystrata"]
        model, address = provider["models"][0], urlsplit(provider["baseUrl"])
        # One token covers at least one byte, so this many bytes always fit.
        room = model["contextWindow"] - model["maxTokens"] - RESERVED_TOKENS
        if address.hostname != "127.0.0.1" or not address.port or room <= 0:
            return None
        return {"name": model.get("name") or model["id"], "model": model["id"], "port": address.port,
                "context_bytes": room, "token_limits": {"prompt": room, "completion": model["maxTokens"]}}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None


def can_start(folder):
    return inside_windows() and on_windows_drive(folder) and (folder / START_SCRIPT).is_file()


def start(folder):
    """Open the coder's own start file in a window of its own. The model answers when it is loaded."""
    try:
        places = [subprocess.run(["wslpath", "-w", str(path)], capture_output=True, check=True, timeout=60)
                  .stdout.decode().strip().replace("'", "''") for path in (folder / START_SCRIPT, folder)]
        subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                        "$ErrorActionPreference = 'Stop'; Start-Process -FilePath '{}' -WorkingDirectory '{}'".format(*places)],
                       stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"The window of the model server did not open. Start {START_SCRIPT} in {folder} yourself") from None
