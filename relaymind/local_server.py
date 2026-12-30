"""Reach a model server on this computer, also from the Linux inside Windows.

WSL usually has a network of its own, so 127.0.0.1 there is not the 127.0.0.1 of Windows. Opening the server to
the network would let other computers use it. So curl, which is part of Windows, makes the request on that side.
"""

import io
import shutil
import socket
import subprocess
from http.client import HTTPException, parse_headers
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.response import addinfourl

from .repository import inside_windows

CURL = "curl.exe"
CONNECT_SECONDS = 2
PROBE_SECONDS = 3


def _listens_here(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=CONNECT_SECONDS).close()
        return True
    except OSError:
        return False


def _needs_windows(port):
    """Decided before anything is sent, so that no request is ever sent twice."""
    return inside_windows() and shutil.which(CURL) is not None and not _listens_here(port)


def _curl(url, timeout, *options, data=None):
    # -q first: no settings file of the person. The proxy is left out, because it could be another computer.
    command = [CURL, "-q", "--silent", "--show-error", "--include", "--noproxy", "127.0.0.1",
               "--connect-timeout", str(CONNECT_SECONDS), "--max-time", str(timeout), *options, url]
    try:
        result = subprocess.run(command, input=data or b"", capture_output=True, timeout=timeout + 10)
    except subprocess.TimeoutExpired:
        raise TimeoutError("The model server did not answer in time") from None
    if result.returncode:
        raise URLError(result.stderr.decode(errors="replace").strip() or f"curl ended with code {result.returncode}")
    return result.stdout


def _through_windows(request, timeout):
    # The text goes through a pipe: the command line of a program is short, and visible to others.
    reader = io.BytesIO(_curl(request.full_url, timeout, "--header", "Content-Type: application/json",
                              "--header", "Expect:", "--data-binary", "@-", data=request.data))
    try:
        status = int(reader.readline().split()[1])
        headers = parse_headers(reader)
    except (IndexError, ValueError, HTTPException):
        raise URLError("The model server gave no HTTP answer") from None
    if not 200 <= status < 300:
        raise HTTPError(request.full_url, status, "", headers, reader)
    return addinfourl(reader, headers, request.full_url, status)


class LocalOpener:
    """Sends requests like the given urllib opener, or through Windows if the server is on that side."""

    def __init__(self, direct):
        self._direct = direct

    def open(self, request, timeout):
        if _needs_windows(urlsplit(request.full_url).port):
            return _through_windows(request, timeout)
        return self._direct.open(request, timeout=timeout)


def answers(port):
    """Whether a server listens on this port of the computer."""
    if _listens_here(port):
        return True
    if not (inside_windows() and shutil.which(CURL)):
        return False
    try:
        _curl(f"http://127.0.0.1:{port}/v1/models", PROBE_SECONDS)
        return True
    except OSError:
        return False
