import fcntl
import json
import uuid
from contextlib import contextmanager

from .providers import CLASSIFICATIONS, ProviderError, Request
from .repository import Repository
from .routing import Router
from .store import connect, event, transaction
from .supervisor import MAX_REJECTED_PROPOSALS, ProposalError, parse_proposal


def mock_worker(task):
    return (task["objective"] + "\n").encode()


@contextmanager
def controller(directory, *, routes=(), clock=None, jitter=None):
    repo = Repository(directory)
    state = repo.common / "relaymind"
    state.mkdir(mode=0o700, exist_ok=True)
    # The local lease lasts for the process lifetime. SIGKILL releases it.
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db = connect(state / "state.db")
        try:
            options = {key: value for key, value in {"clock": clock, "jitter": jitter}.items()
                       if value is not None}
            yield Controller(repo, db, Router(db, routes, **options))
        finally:
            db.close()


class Controller:
    def __init__(self, repo, db, router=None):
        self.repo = repo
        self.db = db
        self.router = router or Router(db, ())

    def plan(self, goal, steps, *, policy="offline", privacy="private", supervise=False):
        """Store a project. With supervise, the first run asks an AI supervisor for its tasks."""
        if policy not in ("offline", "zero-cost") or privacy not in CLASSIFICATIONS:
            raise ValueError("Unknown routing policy or privacy classification")
        if supervise and (steps or policy != "zero-cost"):
            raise ValueError("A supervisor plans zero-cost projects that have no steps of their own")
        objectives = steps or [goal]
        if not goal.strip() or not all(s.strip() and len(s.encode()) <= 4096 for s in objectives):
            raise ValueError("Provide nonempty objectives up to 4096 bytes")
        base = self.repo.head("HEAD")
        ref = "refs/relaymind/" + uuid.uuid4().hex
        with transaction(self.db):
            project = self.db.execute(
                "INSERT INTO projects(goal,base,ref,policy,privacy) VALUES(?,?,?,?,?)",
                (goal, base, ref, policy, privacy),
            ).lastrowid
            if supervise:
                self.db.execute(
                    "INSERT INTO tasks(project,objective,acceptance,kind) VALUES(?,?,'','plan')",
                    (project, goal),
                )
                event(self.db, project, "PLAN_REQUESTED", version=1)
            else:
                self._accept_plan(project, objectives, "operator")
        return project

    def _accept_plan(self, project, objectives, supervisor):
        parent = None
        for objective in objectives:
            parent = self.db.execute(
                "INSERT INTO tasks(project,objective,acceptance,dependency) VALUES(?,?,?,?)",
                (project, objective, objective + "\n", parent),
            ).lastrowid
        event(self.db, project, "PLAN_ACCEPTED", supervisor=supervisor, version=1, tasks=len(objectives))

    def project(self, pid):
        row = self.db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not row:
            raise ValueError("Unknown project")
        return row

    def retry_at(self, pid):
        row = self.db.execute(
            "SELECT retry_at FROM tasks WHERE project=? AND state='RETRY_WAIT' ORDER BY id LIMIT 1",
            (pid,),
        ).fetchone()
        return row["retry_at"] if row else None

    def pause(self, pid, paused):
        self.project(pid)
        with transaction(self.db):
            self.db.execute("UPDATE projects SET paused=? WHERE id=?", (paused, pid))
            event(self.db, pid, "PAUSED" if paused else "RESUMED")

    def transition(self, task, state, *, attempt_status=None, update_attempt=True, **details):
        key = (task["id"], task["fence"])
        updated = self.db.execute(
            "UPDATE tasks SET state=?, retry_at=? WHERE id=? AND fence=? AND state=?",
            (state, details.get("retry_at"), *key, task["state"]),
        )
        if not updated.rowcount:
            raise ValueError("Stale task or fence")
        if update_attempt:
            self.db.execute("UPDATE attempts SET status=? WHERE task=? AND fence=?",
                            (attempt_status or state, *key))
        event(self.db, task["project"], state, task=key[0], fence=key[1], **details)
        task["state"] = state

    def claim(self, task):
        with transaction(self.db):
            return self._claim(task, "mock")

    def _claim(self, task, provider):
        updated = self.db.execute(
            "UPDATE tasks SET fence=fence+1 WHERE id=? AND state='QUEUED' AND fence=?",
            (task["id"], task["fence"]),
        )
        if not updated.rowcount:
            raise ValueError("Stale task or fence")
        task["fence"] += 1
        attempt = self.db.execute("INSERT INTO attempts(task,fence,provider) VALUES(?,?,?)",
                                  (task["id"], task["fence"], provider)).lastrowid
        self.transition(task, "LEASED")
        return attempt

    def execute(self, task, base):
        self.claim(task)
        with transaction(self.db):
            self.transition(task, "RUNNING", provider="mock")
        output = mock_worker(task)
        with transaction(self.db):
            self.transition(task, "VALIDATING")
        self.prepare(task, base, output)

    def dispatch(self, task, request, excluded):
        """Return (route, attempt, output) from the first route that answers, or None once parked."""
        while True:
            with transaction(self.db):
                admission, deadline = self.router.select(task, request, excluded)
                if admission is None:
                    state = "RETRY_WAIT" if deadline is not None else "BLOCKED"
                    self.transition(task, state, update_attempt=False, retry_at=deadline,
                                    reason="no_eligible_route")
                    return
                if task["state"] != "QUEUED":
                    self.transition(task, "QUEUED", update_attempt=False)
                route = admission.route
                attempt = self._claim(task, route.key)
                self.router.reserve(attempt, admission)
                self.transition(task, "RUNNING", provider=route.key, attempt=attempt)
            try:
                result = route.adapter.invoke(route.model, request)
            except ProviderError as error:
                failure = error
            except (ConnectionError, TimeoutError):
                failure = ProviderError()
            else:
                with transaction(self.db):
                    self.router.settle(attempt, result.usage)
                    self.router.success(route)
                    self.transition(task, "VALIDATING", attempt=attempt)
                return route, attempt, result.output
            excluded.add(route.key)
            with transaction(self.db):
                reason = self.router.failure(attempt, route, failure)
                self.transition(task, "QUEUED", attempt_status=reason.upper(), reason=reason,
                                provider=route.key, attempt=attempt)

    def execute_routed(self, task, base, privacy):
        answer = self.dispatch(task, Request(task["objective"], privacy), set())
        if answer:
            self.prepare(task, base, answer[2])

    def supervise(self, task, privacy):
        request = Request(task["objective"], privacy, "plan")
        excluded = set()
        while answer := self.dispatch(task, request, excluded):
            route, attempt, output = answer
            try:
                proposal = parse_proposal(output, version=1)
            except ProposalError as error:
                excluded.add(route.key)
                with transaction(self.db):
                    self.db.execute("INSERT INTO provider_drafts VALUES(?,?)", (attempt, output[:65536]))
                    rejected = 1 + self.db.execute(
                        "SELECT count(*) FROM attempts WHERE task=? AND status='INVALID_PROPOSAL'",
                        (task["id"],),
                    ).fetchone()[0]
                    state = "QUEUED" if rejected < MAX_REJECTED_PROPOSALS else "NEEDS_REVIEW"
                    self.transition(task, state, attempt_status="INVALID_PROPOSAL", reason=str(error),
                                    provider=route.key, attempt=attempt)
                if state == "NEEDS_REVIEW":
                    return
                continue
            # The plan, its tasks and their events are accepted together or not at all.
            with transaction(self.db):
                self.db.execute("INSERT INTO plans VALUES(?,?,?,?,?)",
                                (task["project"], 1, task["id"], route.key, json.dumps(proposal)))
                self.transition(task, "ACCEPTED", provider=route.key, attempt=attempt)
                self._accept_plan(task["project"], [t["objective"] for t in proposal["tasks"]], route.key)
            return

    def prepare(self, task, base, output):
        try:
            revision, digest = self.repo.prepare(base, task, output)
        except ValueError as error:
            with transaction(self.db):
                self.transition(task, "NEEDS_REVIEW", reason=str(error))
            return
        with transaction(self.db):
            self.db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?)",
                            (task["id"], base, revision, digest, "exact bytes and single path passed"))
            self.transition(task, "PREPARED", revision=revision)

    def reconcile(self, task, ref):
        cp = self.db.execute("SELECT * FROM checkpoints WHERE task=?", (task["id"],)).fetchone()
        if self.repo.head(ref) == cp["base"]:
            self.repo.advance(ref, cp["base"], cp["revision"])
        if not self.repo.contains(ref, cp["revision"]):
            raise ValueError("Checkpoint conflict. Inspect the project ref before retrying")
        with transaction(self.db):
            self.transition(task, "COMMITTED", revision=cp["revision"])

    def requeue_interrupted(self, task):
        if task["state"] in ("LEASED", "RUNNING", "VALIDATING"):
            with transaction(self.db):
                self.transition(task, "QUEUED", reason="interrupted", attempt_status="INTERRUPTED")

    def run(self, pid, *, single_step=False):
        project = self.project(pid)
        planning = self.db.execute(
            "SELECT * FROM tasks WHERE project=? AND kind='plan' AND state!='ACCEPTED'", (pid,)
        ).fetchone()
        if planning:
            task = dict(planning)
            self.requeue_interrupted(task)
            if project["paused"] or task["state"] == "NEEDS_REVIEW":
                return
            self.supervise(task, project["privacy"])
            if task["state"] != "ACCEPTED":
                return
            if single_step:
                return True
        ref = project["ref"]
        base = project["base"]
        tasks = self.db.execute("SELECT * FROM tasks WHERE project=? AND kind='work' ORDER BY id",
                                (pid,)).fetchall()
        if tasks[0]["state"] == "QUEUED" and not self.repo.git("for-each-ref", ref):
            self.repo.advance(ref, "0" * len(base), base)
        for position, row in enumerate(tasks):
            task = dict(row)
            pending = task["state"] != "COMMITTED"
            self.requeue_interrupted(task)
            if task["state"] in ("QUEUED", "RETRY_WAIT", "BLOCKED"):
                if project["paused"]:
                    return
                if self.repo.head(ref) != base:
                    raise ValueError("Project ref diverged from last accepted checkpoint")
                if project["policy"] == "zero-cost":
                    self.execute_routed(task, base, project["privacy"])
                else:
                    self.execute(task, base)
            if task["state"] == "PREPARED":
                self.reconcile(task, ref)
            if task["state"] != "COMMITTED":
                return
            base = self.db.execute("SELECT revision FROM checkpoints WHERE task=?",
                                   (task["id"],)).fetchone()[0]
            if single_step and pending and position + 1 < len(tasks):
                return True
        if not self.repo.contains(ref, base):
            raise ValueError("Accepted checkpoint missing from project history")
