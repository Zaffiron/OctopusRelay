"""A local page that shows projects and AI services, and can pause and run projects.

It listens on this computer only. Every request for data needs the key from the address that serve()
prints, so neither other websites nor other users of the computer can read or start anything.
"""

import hmac
import json
import re
import secrets
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .controller import controller
from .providers import CLASSIFICATIONS, Request, policy_rejection
from .runner import run_project

EVENTS_SHOWN = 100
WEB = Path(__file__).with_name("web")
PAGES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def project_status(app, pid):
    """Everything known about a project, as the command line prints it."""
    tasks = [dict(row) for row in app.db.execute(
        """SELECT id,kind,objective,state,fence,retry_at,revision,evidence FROM tasks
           LEFT JOIN checkpoints ON tasks.id=checkpoints.task WHERE project=? ORDER BY id""", (pid,))]
    for task in tasks:
        task["needs"] = [row[0] for row in app.db.execute(
            "SELECT needs FROM dependencies WHERE task=? ORDER BY needs", (task["id"],))]
        if task["state"] == "NEEDS_REVIEW":
            task["rejected"] = app.rejected(task["id"])
    accepted = app.db.execute(
        "SELECT version,supervisor,proposal FROM plans WHERE project=? ORDER BY version DESC", (pid,)).fetchone()
    supervised = {"plan": {**accepted, "proposal": json.loads(accepted["proposal"])}} if accepted else {}
    stored = app.project(pid)
    return {**stored, **supervised, "coding": json.loads(stored["coding"]) if stored["coding"] else None,
            "tasks": tasks}


def project_view(app, pid):
    """The status with what a page needs on top: who works on each task, and the latest events."""
    status = project_status(app, pid)
    for task in status["tasks"]:
        latest = app.db.execute("SELECT provider FROM attempts WHERE task=? ORDER BY id DESC LIMIT 1",
                                (task["id"],)).fetchone()
        task["worker"] = latest["provider"] if latest else None
        task["change_checked"] = app.db.execute(
            "SELECT 1 FROM attempts WHERE task=? AND status='CHECKED'", (task["id"],)).fetchone() is not None
        # Only code projects store their evidence as JSON.
        task["evidence"] = json.loads(task["evidence"]) if status["coding"] and task["evidence"] else None
    events = app.db.execute("SELECT * FROM events WHERE project=? ORDER BY seq DESC LIMIT ?", (pid, EVENTS_SHOWN))
    status["events"] = [{**row, "payload": json.loads(row["payload"])} for row in events]
    return status


def project_list(app):
    rows = app.db.execute(
        """SELECT projects.id, goal, paused, count(tasks.id) AS tasks,
                  coalesce(sum(tasks.state='COMMITTED'), 0) AS done, coalesce(sum(tasks.state='NEEDS_REVIEW'), 0) AS stuck
           FROM projects LEFT JOIN tasks ON tasks.project=projects.id AND (kind='work' OR tasks.state='NEEDS_REVIEW')
           GROUP BY projects.id ORDER BY projects.id DESC""")
    return [dict(row) for row in rows]


def provider_list(app):
    """The configured routes, with the reasons that the router itself would give."""
    now = app.router.clock()
    result = []
    for route in app.router.routes:
        state = app.db.execute("SELECT * FROM provider_state WHERE route=?", (route.key,)).fetchone()
        # The same rules that decide for a real request, asked with an empty one.
        refusals = {name: policy_rejection(route, Request("", name), now) for name in CLASSIFICATIONS[:-1]}
        cooldown = state["cooldown_until"] if state else None
        result.append({
            "key": route.key, "provider": route.provider, "account": route.account, "model": route.model,
            "priority": route.priority, "context_bytes": route.context_bytes, "enabled": route.enabled,
            "accepts": [name for name, reason in refusals.items() if reason is None],
            "refusal": refusals["public"],
            "privacy": {name: getattr(route.review, name) for name in (
                "reference", "no_sale", "no_training", "retention_days", "region")} if route.review else None,
            # JSON has no infinity. The simulated routes never expire.
            "review_ends": min((end for end in (route.free_until, route.review.valid_until if route.review else 0)
                                if end != float("inf")), default=None),
            "disabled_reason": state["disabled_reason"] if state else None,
            "cooldown_until": cooldown if cooldown and cooldown > now else None,
            "failures": state["transient_failures"] if state else 0,
            "answering": app.db.execute("SELECT 1 FROM quota_charges WHERE route=? AND settled_at IS NULL",
                                        (route.key,)).fetchone() is not None,
            "quotas": app.router.usage(route),
        })
    return result


class Runs:
    """The projects that this dashboard is running, each in a thread that ends with the process."""

    def __init__(self, directory, load_routes, parallel):
        self.directory, self.load_routes, self.parallel = directory, load_routes, parallel
        self.lock = threading.Lock()
        self.again = {}  # Project: whether it was started once more while its thread was still busy.
        self.errors = {}

    def start(self, pid):
        with controller(self.directory, lease=False) as app:
            project = app.project(pid)
            if project["policy"] == "zero-cost" and not self.load_routes():
                raise ValueError("No AI services are configured. Start the dashboard with --provider-config")
            with self.lock:
                if project["paused"]:
                    app.pause(pid, False)
                self.errors.pop(pid, None)
                busy = pid in self.again
                self.again[pid] = busy
                if not busy:
                    threading.Thread(target=self._work, args=(pid,), daemon=True).start()

    def _work(self, pid):
        while True:
            error = None
            try:
                run_project(self.directory, pid, self.load_routes(), wait_for_quota=True, parallel=self.parallel)
            except subprocess.CalledProcessError as failure:
                error = failure.stderr.decode(errors="replace").strip() or "A Git command failed"
            except Exception as failure:
                error = str(failure) or type(failure).__name__
            with self.lock:
                if self.again[pid] and not error:
                    self.again[pid] = False
                    continue
                del self.again[pid]
                if error:
                    self.errors[pid] = error
                return

    def state(self, pid):
        with self.lock:
            return {"running": pid in self.again, "error": self.errors.get(pid)}


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, directory, load_routes, *, port=0, parallel=2):
        super().__init__(("127.0.0.1", port), Handler)
        self.directory, self.load_routes = directory, load_routes
        self.runs = Runs(directory, load_routes, parallel)
        self.key = secrets.token_urlsafe(24)

    @property
    def address(self):
        # Browsers never send the part after the "#" to a server, so the key does not end up in logs.
        return f"http://127.0.0.1:{self.server_port}/#{self.key}"

    def view(self, routes=()):
        return controller(self.directory, routes=routes, lease=False)

    def answer(self, method, path):
        """Return the data for a request, or None if there is no such address."""
        project = re.fullmatch(r"/api/projects/([0-9]{1,15})(?:/(run|pause))?", path)
        pid, action = (int(project[1]), project[2]) if project else (None, None)
        if method == "POST":
            if action == "run":
                self.runs.start(pid)
            elif action == "pause":
                with self.view() as app:
                    if not app.project(pid)["paused"]:
                        app.pause(pid, True)
            else:
                return None
            return {}
        if path == "/api/projects":
            with self.view() as app:
                return {"repository": Path(self.directory).resolve().name,
                        "projects": [{**row, **self.runs.state(row["id"])} for row in project_list(app)]}
        if path == "/api/providers":
            with self.view(self.load_routes()) as app:
                return {"now": app.router.clock(), "providers": provider_list(app)}
        if project and not action:
            with self.view() as app:
                # Read everything from one moment, although tasks may be running.
                app.db.execute("BEGIN")
                status = project_view(app, pid)
                app.db.execute("COMMIT")
                run = self.runs.state(pid)
                return {**status, **run, "working": run["running"] or app.leased(), "now": app.router.clock()}
        return None


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version, sys_version = "RelayMind", ""

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method):
        port = self.server.server_port
        # A website can point its own name at this computer. Its requests still carry that name.
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self._send(403, {"error": "This page only answers to its own address"})
        path = urlsplit(self.path).path
        if method == "GET" and path in PAGES:
            name, kind = PAGES[path]
            return self._reply(200, kind, (WEB / name).read_bytes())
        given = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(given, b"Bearer " + self.server.key.encode()):
            return self._send(401, {"error": "Open the full address that the dashboard printed when it started"})
        try:
            found = self.server.answer(method, path)
        except subprocess.CalledProcessError as error:
            return self._send(500, {"error": error.stderr.decode(errors="replace").strip() or "A Git command failed"})
        except ValueError as error:
            return self._send(400, {"error": str(error)})
        except Exception as error:
            return self._send(500, {"error": str(error) or type(error).__name__})
        self._send(200 if found is not None else 404, found if found is not None else {"error": "Not found"})

    def _send(self, status, data):
        self._reply(status, "application/json", json.dumps(data, allow_nan=False).encode())

    def _reply(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:
            pass  # The page was closed or reloaded meanwhile.

    def log_message(self, *args):
        pass


def serve(directory, load_routes, *, port, parallel):
    with controller(directory, lease=False):
        pass  # Report a wrong folder before the page opens.
    with Dashboard(directory, load_routes, port=port, parallel=parallel) as server:
        print(f"Open {server.address}\nKeep the address to yourself. Press Ctrl-C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Stopped. Unfinished tasks continue with the next run.", file=sys.stderr)
