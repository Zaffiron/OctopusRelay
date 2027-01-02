"""A local page to create, run and follow projects and to manage AI services.

It listens on this computer only. Every request for data needs the key from the address that serve()
gives out, so neither other websites nor other users of the computer can read or start anything.
Requests that Tailscale passes on from a phone need the key of an approved device instead. See phone.py.
"""

import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from functools import partial
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request as HttpRequest, build_opener

from . import account_checks, benchmark, coder, failures, goal, local_server, outcomes
from .controller import Coding, controller
from .folders import browse, choose_in_window, has_folder_window, open_folder
from .phone import Phone
from .provider_registry import public_metadata
from .providers import CLASSIFICATIONS, Request, policy_rejection
from .repository import Repository, inside_windows
from .revision import add_task, change_task, keep_plan, remove_task, request_plan
from .runner import run_project

EVENTS_SHOWN = 100
UPDATE_FIRST_SECONDS = 10
UPDATE_EVERY_SECONDS = 60
STOP_SECONDS = 15
WINDOW_SEEN_SECONDS = 10  # The page asks every two seconds, so a recent answer means a window is open.
PROBE_SECONDS = 10  # How long an answer about a model server counts. The page asks every two seconds.
LOADING_SECONDS = 180  # A model needs this long at most until its server answers.
WAKE_POLL_SECONDS = 2
PHONE_WAITS = (5, 15, 40)
# What a phone may not do: end the app, let others in, or open windows on the computer.
HERE_ONLY = re.compile(r"/api/(stop|code|enter|folders/choose|phone(/.*)?)")
CHANGES_SHOWN = 400_000
MAX_BODY_BYTES = 1_048_576  # Pasted answers can be long.
WEB = Path(__file__).with_name("web")
PAGES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}
RELOAD_ENV = "OCTOPUS_RELAY_RELOAD"


def project_status(app, pid):
    """Everything known about a project, as the command line prints it."""
    tasks = [dict(row) for row in app.db.execute(
        """SELECT id,kind,objective,acceptance,state,fence,retry_at,revision,evidence FROM tasks
           LEFT JOIN checkpoints ON tasks.id=checkpoints.task WHERE project=? ORDER BY id""", (pid,))]
    for task in tasks:
        task["needs"] = [row[0] for row in app.db.execute(
            "SELECT needs FROM dependencies WHERE task=? ORDER BY needs", (task["id"],))]
        if task["state"] == "NEEDS_REVIEW":
            task["rejected"] = app.rejected(task["id"])
            for item in task["rejected"]:
                item.update(failures.describe(item))
    accepted = {row["task"]: {"version": row["version"], "supervisor": row["supervisor"], "proposal": json.loads(row["proposal"])}
                for row in app.db.execute("SELECT * FROM plans WHERE project=?", (pid,))}
    # The newest first. One without a supervisor is not decided yet.
    plans = [{**accepted.get(task["id"], {}), "wish": task["acceptance"],
              "proposals": [{"route": route, "proposal": proposal} for route, proposal in app.proposals(task["id"])]}
             for task in reversed(tasks) if task["kind"] == "plan"]
    supervised = {"plans": plans} if plans else {}
    if removed := [{"id": task["id"], "objective": task["objective"]} for task in tasks if task["kind"] == "removed"]:
        supervised["removed"] = removed
    if found := goal.expected(app.db, pid):
        supervised["expected"] = found
    if found := goal.latest(app.db, pid):
        supervised["goal_check"] = found
    tasks = [task for task in tasks if task["kind"] != "removed"]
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
        checked = app.db.execute(
            """SELECT review FROM attempts LEFT JOIN reviews ON candidate=attempts.id
               WHERE attempts.task=? AND status='CHECKED'""", (task["id"],)).fetchone()
        task["change_checked"] = checked is not None
        task["review_waiting"] = bool(checked and not checked["review"] and status["coding"]["review"])
        # Only code projects store their evidence as JSON.
        task["evidence"] = json.loads(task["evidence"]) if status["coding"] and task["evidence"] else None
    status["merged"] = any(task["state"] == "COMMITTED" for task in status["tasks"]) and app.merged(pid)
    # Without this, the project looks finished until the check begins.
    status["goal_open"] = bool(status["coding"]) and (goal.due(app, app.project(pid), Coding(**status["coding"])) or any(
        task["kind"] == "goal" and task["state"] != "ACCEPTED" for task in status["tasks"]))
    events = app.db.execute("SELECT * FROM events WHERE project=? ORDER BY seq DESC LIMIT ?", (pid, EVENTS_SHOWN))
    status["events"] = [{**row, "payload": json.loads(row["payload"])} for row in events]
    return status


def project_list(app):
    rows = app.db.execute(
        """SELECT projects.id, goal, paused, count(tasks.id) AS tasks,
                  coalesce(sum(tasks.state='COMMITTED'), 0) AS done, coalesce(sum(tasks.state IN ('NEEDS_REVIEW', 'MANUAL')), 0) AS stuck
           FROM projects LEFT JOIN tasks ON tasks.project=projects.id AND (kind='work' OR tasks.state='NEEDS_REVIEW' OR kind='goal' AND tasks.state!='ACCEPTED')
           WHERE policy!=? GROUP BY projects.id ORDER BY projects.id DESC""", (benchmark.POLICY,))
    return [dict(row) for row in rows]


def provider_list(app):
    """The configured routes, with the reasons that the router itself would give."""
    now = app.router.clock()
    result = []
    for route in app.router.routes:
        state = app.db.execute("SELECT * FROM provider_state WHERE route=?", (route.key,)).fetchone()
        # The same rules that decide for a real request, asked with an empty review, because every service may do those.
        refusals = {name: policy_rejection(route, Request("", name, "review"), now) for name in CLASSIFICATIONS[:-1]}
        cooldown = state["cooldown_until"] if state else None
        result.append({
            "key": route.key, "provider": route.provider, "account": route.account, "model": route.model,
            "priority": route.priority, "context_bytes": route.context_bytes, "enabled": route.enabled,
            "only_reviews": route.only_reviews,
            "accepts": [name for name, reason in refusals.items() if reason is None],
            "refusal": refusals["open"],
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
            # A change that passed its check can be merged without any service.
            checked = app.db.execute("""SELECT 1 FROM attempts JOIN tasks ON tasks.id=task
                                        WHERE project=? AND status='CHECKED'""", (pid,)).fetchone()
            if project["policy"] != "offline" and not checked and not self.load_routes():
                raise ValueError("No AI services are set up yet. Add one under AI services")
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

    def busy(self):
        with self.lock:
            return list(self.again)

    def state(self, pid):
        with self.lock:
            return {"running": pid in self.again, "error": self.errors.get(pid)}


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, folders, load_routes, *, settings=None, port=0, parallel=2, key=None):
        """Without settings, the folders and AI services are fixed."""
        super().__init__(("127.0.0.1", port), Handler)
        self.folders, self.settings, self.parallel = list(folders), settings, parallel
        self.load_routes = partial(self._waking, load_routes) if settings else load_routes
        self.phone = Phone(settings) if settings else None
        self.starting = threading.Lock()
        self.coder_failed = False
        self.changing, self.choosing, self.probing = threading.Lock(), threading.Lock(), threading.Lock()
        self.probes = {}  # Port of a model server: (whether it answered, when it was asked).
        self.coder_started = None
        self.runs = {}
        self.key = key or secrets.token_urlsafe(24)
        self.instance = secrets.token_hex(8)
        self.seen = 0.0
        self.codes = set()
        self.stopping = False

    @property
    def address(self):
        # Browsers never send the part after the "#" to a server, so the key does not end up in logs.
        return f"http://127.0.0.1:{self.server_port}/#{self.key}"

    def new_code(self):
        """A code that the page swaps for the key, once.

        A browser is started with the address as an argument, which other users of the computer can read.
        """
        code = secrets.token_urlsafe(24)
        self.codes.add(code)
        return code

    def enter(self, code):
        with self.changing:
            if not isinstance(code, str) or code not in self.codes:
                raise ValueError("This address was already used. Open Octopus Relay again")
            self.codes.remove(code)
        return {"key": self.key}

    def folder(self, number):
        if number >= len(self.folders):
            raise ValueError("Unknown folder")
        return self.folders[number]

    def stop(self):
        """End after this answer. Return the runs under way and whether a browser window is open."""
        with self.changing:
            running = [(number, pid) for number, runs in self.runs.items() for pid in runs.busy()]
        found = []
        for number, pid in running:
            with self.view(number) as app:
                if not app.project(pid)["paused"]:
                    found.append([str(self.folder(number)), pid])
        self.stopping = True
        return {"runs": found, "window": time.monotonic() - self.seen < WINDOW_SEEN_SECONDS}

    def go_on(self, runs):
        """Start what ran before a restart."""
        numbers = {str(folder): number for number, folder in enumerate(self.folders)}
        for folder, pid in runs:
            try:
                self.runs_in(numbers[folder]).start(pid)
            except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
                print(f"Project {pid} in {folder} did not start again: {error}", flush=True)

    def coder(self):
        """The local AI of AI-Companion-Z as the page offers it, or None."""
        folder = coder.find(self.folders)
        found = folder and coder.describe(folder)
        return found and {**found, "can_start": coder.can_start(folder)}

    def model_server(self, port, found):
        """Whether the server of a local model runs, and whether the page may start it."""
        with self.probing:
            answered, asked = self.probes.get(port, (False, None))
            if asked is None or time.monotonic() - asked > PROBE_SECONDS:
                answered = local_server.answers(port)
                self.probes[port] = answered, time.monotonic()
        ours = bool(found and found["port"] == port)
        loading = ours and self.coder_started is not None and time.monotonic() - self.coder_started < LOADING_SECONDS
        return {"state": "running" if answered else "starting" if loading else "stopped",
                "can_start": ours and found["can_start"], **({"failed": True} if ours and self.coder_failed and not answered else {})}

    def _start_model(self, found):
        """Start the coder's model unless its server runs or is starting. Return what it was before."""
        with self.starting:  # A second one would load the model into the memory of the graphics card twice.
            self.probes.pop(found["port"], None)
            state = self.model_server(found["port"], found)["state"]
            if state == "stopped":
                coder.start(coder.find(self.folders))
                self.coder_started = time.monotonic()
            return state

    def start_coder(self):
        found = self.coder()
        if not found or not found["can_start"]:
            raise ValueError("Octopus Relay cannot start this model. Start its server yourself")
        if self._start_model(found) != "stopped":
            raise ValueError("The model server is already running or starting")
        self.coder_failed = False
        return {}

    def _waking(self, load_routes):
        routes = load_routes()
        for route in routes:
            if route.provider == "local":
                route.adapter.wake = self.wake_model
        return routes

    def wake_model(self, port):
        """Before a request to a local model: start its server if this app can, and wait until it answers."""
        if local_server.answers(port):
            self.coder_failed = False
            return
        found = self.coder()
        # After a start that did not work, windows must not open again and again. The button tries once more.
        if self.coder_failed or not found or found["port"] != port or not found["can_start"]:
            return
        try:
            if self._start_model(found) == "running":
                return
        except ValueError as error:
            print(error, flush=True)
            self.coder_failed = True
            return
        while time.monotonic() - self.coder_started < LOADING_SECONDS:
            if local_server.answers(port):
                self.probes.pop(port, None)
                return
            time.sleep(WAKE_POLL_SECONDS)
        print("The local model did not start. Look at its window.", flush=True)
        self.coder_failed = True

    def view(self, number, routes=()):
        return controller(self.folder(number), routes=routes, lease=False)

    def folder_outcomes(self, number, app):
        """Pool the kept attempt history of every configured folder for the track record."""
        summaries = [outcomes.summary(app)]
        for index, folder in enumerate(self.folders):
            if index == number:
                continue
            try:
                with self.view(index) as other:
                    summaries.append(outcomes.summary(other))
            except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError):
                continue  # A folder moved away or cannot be read now; the others still count.
        return outcomes.combine(summaries)

    def runs_in(self, number):
        with self.changing:
            if number not in self.runs:
                self.runs[number] = Runs(self.folder(number), self.load_routes, self.parallel)
            return self.runs[number]

    def answer(self, method, path, query, body):
        """Return the data for a request, or None if there is no such address."""
        inside = re.fullmatch(r"/api/folders/([0-9]{1,6})/(.+)", path)
        if inside:
            return self._in_folder(method, int(inside[1]), inside[2], body)
        if (method, path) == ("GET", "/api/state"):
            return {"folders": [{"name": folder.name, "path": str(folder)} for folder in self.folders],
                    "editable": self.settings is not None, "sandbox": shutil.which("bwrap") is not None,
                    "system": sys.platform, "folder_window": has_folder_window(),
                    "provider_metadata": public_metadata(), "instance": self.instance,
                    "coder": self.coder() if self.settings else None}
        if (method, path) == ("GET", "/api/instance"):
            return {"instance": self.instance}
        if (method, path) == ("POST", "/api/code"):
            return {"code": self.new_code()}
        if not self.settings:
            return None
        if (method, path) == ("POST", "/api/stop"):
            return self.stop()
        if (method, path) == ("GET", "/api/phone"):
            return self.phone.state()
        if method == "POST" and path.startswith("/api/phone/"):
            return self._change_phone(path.removeprefix("/api/phone/"), body)
        if (method, path) == ("GET", "/api/browse"):
            return browse(query.get("path", [""])[0])
        if (method, path) == ("POST", "/api/folders/choose") and has_folder_window():
            if not self.choosing.acquire(blocking=False):
                raise ValueError("The folder window is already open. Look behind your other windows")
            try:
                return {"path": choose_in_window()}
            finally:
                self.choosing.release()
        with self.changing:
            if (method, path) == ("POST", "/api/folders"):
                folder = open_folder(body.get("path"), create=body.get("create") is True)
                if folder not in self.folders:
                    self.settings.remember_folders([*self.folders, folder])
                    self.folders.append(folder)
                return {"folder": self.folders.index(folder)}
            if (method, path) == ("POST", "/api/services"):
                self.settings.save_service(body.get("entry"), key=body.get("key"), replaces=body.get("replaces"))
                return {}
            if (method, path) == ("POST", "/api/services/start"):
                return self.start_coder()
            if (method, path) == ("POST", "/api/services/remove"):
                self.settings.remove_service(body.get("service"))
                return {}
        return None

    def _change_phone(self, action, body):
        if action == "code":
            return self.phone.new_code()
        if action == "on":
            self.phone.turn_on(self.server_port)
        elif action == "off":
            self.phone.turn_off()
        elif action == "remove":
            self.phone.remove(body.get("device"))
        else:
            return None
        return self.phone.state()

    def change_priority(self, body):
        """Apply one suggested priority change after checking that the shown starting value is still current."""
        if not self.settings:
            raise ValueError("AI services are fixed in this view")
        service, current, proposed = body.get("service"), body.get("from"), body.get("to")
        if not isinstance(service, str) or type(current) is not int or type(proposed) is not int:
            raise ValueError("Enter the priority change that the suggestion showed")
        with self.changing:
            entry = next((item for item in self.settings.entries()
                          if self.settings.entry_key(item) == service), None)
            if entry is None:
                raise ValueError("This AI service is not in the configuration any more")
            if entry.get("priority", 0) != current:
                raise ValueError("The priority changed meanwhile. Read the suggestions again")
            self.settings.save_service({**entry, "priority": proposed}, replaces=service)
        return {}

    def _in_folder(self, method, number, path, body):
        if path == "providers/priority" and method == "POST":
            self.folder(number)
            return self.change_priority(body)
        if path == "projects":
            with self.view(number) as app:
                if method == "POST":
                    return {"project": create_project(app, body)}
                runs = self.runs_in(number)
                return {"projects": [{**row, **runs.state(row["id"])} for row in project_list(app)]}
        if path == "providers" and method == "GET":
            entries = {self.settings.entry_key(entry): entry for entry in self.settings.entries()} if self.settings else {}
            routes, found = self.load_routes(), self.coder() if self.settings else None
            servers = {key: self.model_server(entry["port"], found) for key, entry in entries.items()
                       if entry.get("provider") == "local" and entry.get("enabled", True)}
            with self.view(number, routes) as app:
                comparison = benchmark.latest(app)
                if comparison:
                    comparison.update(self.runs_in(number).state(comparison["id"]))
                providers = [{**route, "entry": entries.get(route["key"]), "server": servers.get(route["key"])}
                             for route in provider_list(app)]
                history = self.folder_outcomes(number, app)
                history["suggestions"] = outcomes.suggestions(history, {route["key"]: route["priority"] for route in providers})
                return {"now": app.router.clock(), "comparison": comparison, "record": benchmark.record(app),
                        "outcomes": history, "account_checks": account_checks.payload(), "providers": providers}
        if path == "comparison" and method == "POST":
            with self.view(number, self.load_routes()) as app:
                pid = benchmark.start(app)
            self.runs_in(number).start(pid)
            return {}
        if path == "providers/unpark" and method == "POST":
            with self.view(number) as app:
                app.router.unpark(body.get("service"))
            return {}
        found = re.fullmatch(r"(projects|tasks)/([0-9]{1,15})(?:/([a-z]+))?", path)
        if not found:
            return None
        kind, pid, action = found[1], int(found[2]), found[3]
        if method == "POST" and kind == "tasks":
            return self._change_task(number, pid, action, body)
        if (method, kind, action) == ("GET", "tasks", "change"):
            with self.view(number) as app:
                revision, changes = app.waiting_change(pid)
            return {"revision": revision, "changes": changes[:CHANGES_SHOWN], "cut": len(changes) > CHANGES_SHOWN}
        if (method, kind, action) == ("POST", "projects", "run"):
            self.runs_in(number).start(pid)
        elif (method, kind, action) == ("POST", "projects", "pause"):
            with self.view(number) as app:
                if not app.project(pid)["paused"]:
                    app.pause(pid, True)
        elif (method, kind, action) == ("POST", "projects", "merge"):
            with self.view(number) as app:
                return app.merge(pid) or {}
        elif (method, kind) == ("POST", "projects") and action in ("add", "replan", "keep"):
            with self.view(number) as app:
                if action == "add":
                    add_task(app, pid, body.get("objective"), body.get("acceptance"), body.get("needs"), body.get("before"))
                elif action == "replan":
                    request_plan(app, pid, body.get("wish"))
                else:
                    keep_plan(app, pid)
                paused = app.project(pid)["paused"]
            self._go_on(number, pid, paused, wanted=action == "replan")
        elif (method, kind, action) == ("GET", "projects", "changes"):
            with self.view(number) as app:
                changes = app.changes(pid)
            return {"changes": changes[:CHANGES_SHOWN], "cut": len(changes) > CHANGES_SHOWN}
        elif (method, kind, action) == ("GET", "projects", None):
            with self.view(number) as app:
                # Read everything from one moment, although tasks may be running.
                app.db.execute("BEGIN")
                status = project_view(app, pid)
                app.db.execute("COMMIT")
                run = self.runs_in(number).state(pid)
                return {**status, **run, "working": run["running"] or app.leased(), "now": app.router.clock()}
        else:
            return None
        return {}

    def _go_on(self, number, pid, paused, *, wanted=False):
        """After a change of the plan, let a run that is under way look again. wanted starts one if there is none."""
        runs = self.runs_in(number)
        if not paused and (wanted or runs.state(pid)["running"]):
            runs.start(pid)

    def _change_task(self, number, tid, action, body):
        if action in ("edit", "remove"):
            with self.view(number) as app:
                pid = remove_task(app, tid) if action == "remove" else change_task(
                    app, tid, body.get("objective"), body.get("acceptance"), body.get("needs"))
                paused = app.project(pid)["paused"]
            self._go_on(number, pid, paused)
            return {}
        with self.view(number) as app:
            if action == "retry":
                app.retry(tid, str(body.get("hint") or ""))
            elif action == "handover":
                return {"prompt": app.hand_over(tid)}
            elif action == "answer":
                problem = app.take_answer(tid, body.get("model"), str(body.get("answer") or ""))
                if problem is not None:
                    return {"problem": problem}
            elif action == "giveback":
                app.give_back(tid)
            elif action == "approve":
                app.approve(tid, body.get("revision"))
            else:
                return None
            project = app.project(app.db.execute("SELECT project FROM tasks WHERE id=?", (tid,)).fetchone()[0])
        # Go on with the project, unless the person paused it. A retry is the wish to go on.
        if action == "retry" or not project["paused"]:
            try:
                self.runs_in(number).start(project["id"])
            except ValueError:
                if action == "retry":
                    raise
        return {}


def create_project(app, form):
    """Plan a project that changes code, from the answers in the form of the page."""
    def lines(name):
        return [line.strip() for line in str(form.get(name) or "").splitlines() if line.strip()]

    steps = lines("steps")
    coding = Coding(shlex.split(str(form.get("check") or "")), [], lines("allowed"),
                    form.get("edit_tests") is True, form.get("review") is not False,
                    form.get("stuck") or "switch", form.get("consensus") is True and not steps)
    return app.plan(str(form.get("goal") or "").strip(), steps, policy="zero-cost", privacy=form.get("privacy"),
                    supervise=not steps, coding=coding)


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version, sys_version = "RelayMind", ""

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _body(self):
        length = self.headers.get("Content-Length", "0")
        if not length.isascii() or not length.isdecimal() or int(length) > MAX_BODY_BYTES:
            raise ValueError("The request is too large")
        body = json.loads(self.rfile.read(int(length)) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("Expected an object")
        return body

    def _handle(self, method):
        port = self.server.server_port
        # A website can point its own name at this computer. Its requests still carry that name.
        host, phone = (self.headers.get("Host") or "").lower(), self.server.phone
        away = phone is not None and host in phone.hosts()
        # Tailscale's Funnel would open the page to the whole internet.
        if not away and host not in (f"127.0.0.1:{port}", f"localhost:{port}") or self.headers.get("Tailscale-Funnel-Request"):
            return self._send(403, {"error": "This page only answers to its own address"})
        url = urlsplit(self.path)
        if method == "GET" and url.path in PAGES:
            name, kind = PAGES[url.path]
            return self._reply(200, kind, (WEB / name).read_bytes())
        given = self.headers.get("Authorization", "")
        # The key of the computer does not work from away, and the key of a phone not here.
        allowed = phone.knows(given.removeprefix("Bearer ")) if away else hmac.compare_digest(
            given.encode(), b"Bearer " + self.server.key.encode())
        entering = (method, url.path) == ("POST", "/api/approve" if away else "/api/enter")
        if not allowed and not entering:
            return self._send(401, {"error": "This device is not approved" if away else
                                    "This address is from an earlier start. Open Octopus Relay again"})
        if away and HERE_ONLY.fullmatch(url.path):
            return self._send(403, {"error": "This only works on the computer itself"})
        try:
            body = self._body() if method == "POST" else {}
            if entering:
                found = phone.approve(body.get("code"), body.get("name")) if away else self.server.enter(body.get("code"))
            else:
                if not away and method == "GET" and url.path in ("/api/state", "/api/instance"):
                    self.server.seen = time.monotonic()
                found = self.server.answer(method, url.path, parse_qs(url.query), body)
                if away and url.path == "/api/state":
                    found = {**found, "away": True, "folder_window": False}
        except subprocess.CalledProcessError as error:
            return self._send(500, {"error": error.stderr.decode(errors="replace").strip() or "A Git command failed"})
        except ValueError as error:
            return self._send(400, {"error": str(error)})
        except Exception as error:
            return self._send(500, {"error": str(error) or type(error).__name__})
        self._send(200 if found is not None else 404, found if found is not None else {"error": "Not found"})
        if self.server.stopping:
            self.wfile.flush()
            threading.Thread(target=self.server.shutdown, daemon=True).start()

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


def source_stamp(root=None):
    """Modified time and size of the Python sources, so a running app can reload after an update."""
    root = Path(__file__).parent if root is None else Path(root)
    return {str(path): (stat.st_mtime_ns, stat.st_size)
            for path in root.rglob("*.py") if "__pycache__" not in path.parts
            for stat in (path.stat(),)}


def update_from_github(root=None, *, remote="origin", branch="main"):
    """Fast-forward a clean main checkout when GitHub main has moved. Return whether files changed."""
    root = Path(__file__).resolve().parents[1] if root is None else Path(root)
    try:
        # WSL's git does not read the Windows core.autocrlf setting. Without the
        # checkout's line-end options every CRLF file would look modified and the
        # update would be skipped.
        line_ends = Repository(root).line_ends()
        def git(*args, timeout=30):
            return subprocess.run(["git", "-C", str(root), *line_ends, *args], capture_output=True, text=True,
                                  timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        branch_now = git("symbolic-ref", "--quiet", "--short", "HEAD")
        if branch_now.returncode or branch_now.stdout.strip() != branch:
            return False
        if git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            # A CRLF checkout can look dirty under Linux git; ignore CR-at-EOL-only changes.
            if git("diff", "--quiet", "HEAD", "--ignore-cr-at-eol", "--").returncode:
                return False
        if git("fetch", "--quiet", remote, branch).returncode:
            return False
        target = git("rev-parse", "--verify", "FETCH_HEAD").stdout.strip()
        if not target or git("rev-parse", "HEAD").stdout.strip() == target:
            return False
        if git("merge-base", "--is-ancestor", "HEAD", target).returncode:
            return False
        return git("merge", "--ff-only", "--quiet", target).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def auto_update_loop(server):
    """Check GitHub main now and then periodically; the source watcher reloads after a fast-forward."""
    time.sleep(UPDATE_FIRST_SECONDS)
    while not server.stopping:
        try:
            if update_from_github():
                print("Updated from GitHub main. Reloading...", flush=True)
        except Exception:
            pass
        time.sleep(UPDATE_EVERY_SECONDS)


def serve(server, message, *, reloading=None):
    with server:
        print(message, flush=True)
        try:
            server.serve_forever()
            if not (reloading and reloading()):
                print("Octopus Relay was started again in another window. This one is done.")
        except KeyboardInterrupt:
            print("Stopped. Unfinished tasks continue with the next run.", file=sys.stderr)


def show_page(port, code):
    """Open the page in the person's browser. Return whether that seems to have worked."""
    if inside_windows():  # The browser is on the Windows side.
        address = f"http://localhost:{port}/#once={code}"
        try:
            return subprocess.run(["powershell.exe", "-NoProfile", "-Command", f"Start-Process '{address}'"],
                                  capture_output=True, timeout=60).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    return webbrowser.open(f"http://127.0.0.1:{port}/#once={code}")


def ask_running(settings, path):
    """Send a request to the dashboard that was started last. Return its answer, or None if there is none."""
    running = settings.running()
    if not running:
        return None
    try:
        request = HttpRequest(f"http://127.0.0.1:{running['port']}/api/{path}", data=b"{}",
                              headers={"Authorization": f"Bearer {running['key']}"})
        with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
            return json.loads(response.read(MAX_BODY_BYTES))
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        return None


def stop_running(settings, *, patience=STOP_SECONDS, details=False):
    """Stop a dashboard that is already open. Return its runs as [folder, project], to go on with them."""
    if not ask_running(settings, "code"):
        return ([], {}) if details else []
    print("Octopus Relay is already running. Restarting it...", flush=True)
    stopped = ask_running(settings, "stop")
    deadline = time.monotonic() + (patience if stopped else 0)  # Earlier versions cannot be stopped from here.
    told = False
    while ask_running(settings, "code"):
        if not told and time.monotonic() >= deadline:
            print("Please close its window. This one goes on by itself then.", flush=True)
            told = True
        time.sleep(.2)
    runs = stopped["runs"] if stopped else []
    return (runs, stopped or {}) if details else runs


def reopen_phone(server):
    """After a restart, let the phone in again. Tailscale may still be starting, as after a start of the computer."""
    for wait in (*PHONE_WAITS, None):
        if not server.phone.wanted():  # Turned off meanwhile.
            return
        try:
            server.phone.turn_on(server.server_port)
            print(f"Your phone can open {server.phone.state()['addresses'][0]}", flush=True)
            return
        except ValueError as error:
            if wait is None:
                print(f"PROBLEM: Your phone cannot connect. {error}", flush=True)
                return
            time.sleep(wait)


def reload_process(state):
    """Replace this process with a fresh Python interpreter so updated sources are loaded."""
    os.environ[RELOAD_ENV] = json.dumps(state)
    os.execv(sys.executable, [sys.executable, "-m", "relaymind", *sys.argv[1:]])


def open_app(settings, *, port, parallel, show=show_page, restart=reload_process):
    """What a double-click does: start the dashboard and open it. One that is already running is replaced.
    When Python source files change, the process replaces itself, resumes running projects and keeps the
    browser key and port, so the already-open page reloads in place instead of opening another window."""
    saved = os.environ.pop(RELOAD_ENV, None)
    listen_port, app_key = port, None
    if saved:
        try:
            old = json.loads(saved)
            runs, listen_port, app_key = old.get("runs", []), int(old["port"]), old["key"]
            first_start = not old.get("window", False)
        except (ValueError, TypeError, KeyError):
            first_start, runs = True, stop_running(settings)
    else:
        previous = settings.running() or {}
        runs, stopped = stop_running(settings, details=True)
        reuse = bool(stopped.get("window") and previous.get("key") and previous.get("port"))
        first_start = not reuse
        if reuse:
            app_key, listen_port = previous["key"], int(previous["port"])
    folders = [folder for folder in settings.folders() if folder.is_dir()]
    options = {"settings": settings, "parallel": parallel, "key": app_key}
    try:
        server = Dashboard(folders, settings.routes, port=listen_port, **options)
    except OSError:  # Another program uses this port.
        server = Dashboard(folders, settings.routes, port=0, **options)
    settings.started(server.server_port, server.key)
    server.go_on(runs)
    if server.phone.wanted():
        threading.Thread(target=reopen_phone, args=(server,), daemon=True).start()

    def show_and_tell(code, server=server):
        # One text in one piece, because the other thread prints too.
        print("The page is open. If you do not see it, open the address above.\n" if show(server.server_port, code)
              else "PROBLEM: The browser did not open by itself. Open the address above.\n", end="", flush=True)

    if first_start:
        threading.Thread(target=show_and_tell, args=(server.new_code(),), daemon=True).start()
    reloaded = []

    def watch():
        seen = source_stamp()
        while not server.stopping:
            time.sleep(1)
            try:
                now = source_stamp()
            except OSError:
                continue
            if now != seen:
                print("Source files changed. Restarting Octopus Relay...", flush=True)
                try:
                    stopped = server.stop()
                    reloaded.append(stopped if isinstance(stopped, dict) else {})
                except Exception:
                    reloaded.append({})
                server.shutdown()
                return

    threading.Thread(target=watch, daemon=True).start()
    if "unittest" not in sys.modules:
        threading.Thread(target=auto_update_loop, args=(server,), daemon=True).start()
    serve(server, f"Octopus Relay is running at {server.address}\n"
                  "Keep this window open while you use it. Close it to stop.\nOpening the page in your browser...",
          reloading=lambda: bool(reloaded))
    if not reloaded:
        return
    stopped = reloaded[0]
    return restart({"runs": stopped.get("runs", []), "port": server.server_port, "key": server.key,
                    "window": bool(stopped.get("window"))})
