import fcntl
import json
import shlex
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath

from . import sandbox
from .changes import MAX_REJECTED_CHANGES, ChangeError, apply_changes, parse_answer
from .context import Context, looks_secret, without_secrets
from .providers import CLASSIFICATIONS, CREDENTIAL_MARKER, ProviderError, Request
from .repository import Repository
from .review import MAX_INVALID_REVIEWS, ReviewError, as_feedback, model_name, parse_review
from .routing import Router
from .store import connect, event, transaction
from .supervisor import MAX_REJECTED_PROPOSALS, ProposalError, parse_proposal


# Enough of a check's output to show with its commit. The checks table keeps all that came back.
EVIDENCE_CHARACTERS = 2000
CODE_PLAN_RULES = (
    "The tasks are changes to the Git repository described below. Every task must leave the check "
    "command passing, so put new code and its tests in the same task. The controller runs the check "
    "itself: do not plan tasks that only run, review or commit something.",
)


# Ways in which a worker's answer was wrong. Together they count towards one limit.
WRONG_CHANGE = ("INVALID_CHANGE", "CHECK_FAILED", "REVIEW_REJECTED")


@dataclass(frozen=True)
class Coding:
    """How the operator lets workers change the code. Stored with the project."""

    check: list  # The command that decides, as a list of words.
    read_only: list = field(default_factory=list)  # More host paths that the check may read.
    allowed: list = field(default_factory=list)  # Folders or files that may change. Empty means all.
    edit_tests: bool = False  # Whether tests and test settings from before the project may change.
    review: bool = False  # Whether a different model must approve a change that passed the check.

    def rules(self):
        rules = []
        if not self.edit_tests:
            rules.append("Tests and test settings that existed before this project may not be changed. "
                         "Put new tests in new files.")
        if self.allowed:
            rules.append("Only these paths may be changed: " + ", ".join(self.allowed))
        return rules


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

    def plan(self, goal, steps, *, policy="offline", privacy="private", supervise=False, coding=None):
        """Store a project. With supervise, the first run asks an AI supervisor for its tasks.

        With coding, workers change files, and a task is accepted when the check command passes.
        """
        if policy not in ("offline", "zero-cost") or privacy not in CLASSIFICATIONS:
            raise ValueError("Unknown routing policy or privacy classification")
        if supervise and (steps or policy != "zero-cost"):
            raise ValueError("A supervisor plans zero-cost projects that have no steps of their own")
        objectives = steps or [goal]
        if not goal.strip() or not all(s.strip() and len(s.encode()) <= 4096 for s in objectives):
            raise ValueError("Provide nonempty objectives up to 4096 bytes")
        if coding:
            self._validate_coding(policy, coding, [goal, *objectives])
        base = self.repo.head("HEAD")
        ref = "refs/relaymind/" + uuid.uuid4().hex
        with transaction(self.db):
            project = self.db.execute(
                "INSERT INTO projects(goal,base,ref,policy,privacy,coding) VALUES(?,?,?,?,?,?)",
                (goal, base, ref, policy, privacy, json.dumps(asdict(coding)) if coding else None),
            ).lastrowid
            if supervise:
                self.db.execute(
                    "INSERT INTO tasks(project,objective,acceptance,kind) VALUES(?,?,'','plan')",
                    (project, goal),
                )
                event(self.db, project, "PLAN_REQUESTED", version=1)
            else:
                self._accept_plan(project, [(o, "" if coding else o + "\n") for o in objectives], "operator")
        return project

    def _validate_coding(self, policy, coding, texts):
        if policy != "zero-cost":
            raise ValueError("Only zero-cost projects have workers that can change code")
        if not coding.check:
            raise ValueError("Provide the command that checks the code")
        for path in coding.allowed:
            if not path or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
                raise ValueError("Permitted paths are relative to the repository root")
        if any(CREDENTIAL_MARKER.search(text) for text in (*texts, shlex.join(coding.check))):
            raise ValueError("The goal, a step or the check command looks like it contains a secret")
        for path in coding.read_only:
            sandbox.shared_path(path, self.repo)

    def _accept_plan(self, project, tasks, supervisor):
        """tasks holds (objective, acceptance) pairs. Text tasks are accepted on their exact bytes."""
        parent = None
        for objective, acceptance in tasks:
            parent = self.db.execute(
                "INSERT INTO tasks(project,objective,acceptance,dependency) VALUES(?,?,?,?)",
                (project, objective, acceptance, parent),
            ).lastrowid
        event(self.db, project, "PLAN_ACCEPTED", supervisor=supervisor, version=1, tasks=len(tasks))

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

    def dispatch(self, task, request_for, excluded, barred=()):
        """Return (route, attempt, output) from the first route that answers, or None once parked."""
        while True:
            with transaction(self.db):
                admission, deadline = self.router.select(task, request_for, excluded, barred)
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
                result = route.adapter.invoke(route.model, admission.request)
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
        request = Request(task["objective"], privacy)
        answer = self.dispatch(task, lambda route: request, set())
        if answer:
            self.prepare(task, base, answer[2])

    def _keep_draft(self, attempt, output):
        self.db.execute("INSERT INTO provider_drafts VALUES(?,?)", (attempt, output[:65536]))

    def _count(self, task, statuses):
        marks = ",".join("?" * len(statuses))
        return self.db.execute(f"SELECT count(*) FROM attempts WHERE task=? AND status IN ({marks})",
                               (task["id"], *statuses)).fetchone()[0]

    def _reject(self, task, route, attempt, *, status, reason, limit, statuses=None):
        """Queue the task again after a wrong answer, or stop it for review at the limit."""
        rejected = 1 + self._count(task, statuses or (status,))
        self.transition(task, "QUEUED" if rejected < limit else "NEEDS_REVIEW", attempt_status=status,
                        reason=reason, provider=route.key, attempt=attempt)

    def _coding_context(self, task, revision, project, coding, *, hint="", rules=()):
        files = self.repo.files(revision)
        done = [row[0] for row in self.db.execute(
            "SELECT objective FROM tasks WHERE project=? AND kind='work' AND state='COMMITTED' ORDER BY id",
            (project["id"],))]
        context = Context(self.repo, files, goal=project["goal"], task=task["objective"] + hint,
                          acceptance=task["acceptance"], check=shlex.join(coding.check), done=done, rules=rules)
        if context.withheld:
            with transaction(self.db):
                event(self.db, project["id"], "FILES_WITHHELD", task=task["id"], reason="looks_like_a_secret",
                      count=len(context.withheld), paths=context.withheld[:20])
        return files, context

    def _code_request(self, task, project, kind, context):
        def request_for(route):
            room = route.context_bytes - len(task["objective"].encode()) - 2
            return Request(task["objective"], project["privacy"], kind, context.text(room))
        return request_for

    def _require_reviewer(self, coding):
        models = {model_name(route.model) for route in self.router.routes if route.enabled}
        if coding.review and len(models) < 2:
            raise ValueError("Reviews need a second model. Configure a route with a different model, "
                             "or plan the project with --no-review")

    def execute_code(self, task, base, project, coding):
        """Ask for a change, check it in the sandbox and, if the project wants it, have it reviewed.

        A change that waits for its review is an attempt with status CHECKED, so it survives a restart.
        """
        self._require_reviewer(coding)
        # Find out before spending a request whether the sandbox works here at all.
        sandbox.run(self.repo, base, ["true"], read_only=coding.read_only)
        excluded = set()
        while task["state"] in ("QUEUED", "RETRY_WAIT", "BLOCKED"):
            candidate = self.db.execute(
                """SELECT attempts.id, attempts.provider, checks.* FROM attempts
                   JOIN checks ON checks.attempt=attempts.id
                   WHERE attempts.task=? AND attempts.status='CHECKED' ORDER BY attempts.id DESC LIMIT 1""",
                (task["id"],)).fetchone()
            step = self._review_change if candidate else self._write_change
            if not step(task, base, project, coding, excluded, candidate):
                return

    def _write_change(self, task, base, project, coding, excluded, _candidate):
        files, context = self._coding_context(task, base, project, coding, rules=coding.rules())
        self._add_feedback(task, context)
        answer = self.dispatch(task, self._code_request(task, project, "code", context), excluded)
        if not answer:
            return False
        route, attempt, output = answer
        # Workers may correct tests that they added themselves, but not the operator's.
        protected = () if coding.edit_tests else self.repo.files(project["base"])
        outcome = revision = digest = None
        try:
            contents = apply_changes(
                parse_answer(output), files, lambda path: next(self.repo.read(files, [path]))[1],
                allowed=coding.allowed, protected=protected)
            revision, digest = self.repo.commit(base, task, contents)
            outcome = sandbox.run(self.repo, revision, coding.check, read_only=coding.read_only)
            result = (outcome.status, outcome.exit_code, outcome.seconds, outcome.output)
        except sandbox.SandboxError:
            raise  # Not the worker's fault. The next run asks again.
        except ChangeError as error:
            result = (str(error), None, None, (error.detail or str(error)).encode())
        with transaction(self.db):
            self.db.execute(
                """INSERT INTO checks(attempt,revision,status,exit_code,seconds,output,manifest_hash)
                   VALUES(?,?,?,?,?,?,?)""", (attempt, revision, *result, digest))
            self._keep_draft(attempt, output)
            if not outcome or outcome.status != "passed":
                self._reject(task, route, attempt, status="CHECK_FAILED" if outcome else "INVALID_CHANGE",
                             reason=result[0], limit=MAX_REJECTED_CHANGES, statuses=WRONG_CHANGE)
            elif coding.review:
                self.transition(task, "QUEUED", attempt_status="CHECKED", reason="waiting_for_review",
                                provider=route.key, attempt=attempt, revision=revision)
            else:
                self._accept_change(task, base, coding, attempt)
        return True

    def _add_feedback(self, task, context):
        """Show the next worker the last wrong answer, also after a restart."""
        last = self.db.execute(
            """SELECT checks.status, checks.output, provider_drafts.body, reviews.review FROM attempts
               JOIN checks ON checks.attempt=attempts.id JOIN provider_drafts ON provider_drafts.attempt=attempts.id
               LEFT JOIN reviews ON reviews.candidate=attempts.id
               WHERE attempts.task=? AND attempts.status IN ('INVALID_CHANGE','CHECK_FAILED','REVIEW_REJECTED')
               ORDER BY attempts.id DESC LIMIT 1""", (task["id"],)).fetchone()
        if not last:
            return
        problem = as_feedback(json.loads(last["review"])) if last["review"] else \
            f"Result: {last['status']}. Details, or the end of the check's output:\n" \
            + last["output"].decode(errors="replace")
        context.reject(problem, last["body"].decode(errors="replace"))

    def rejected(self, tid):
        """What happened to each wrong change of a task, for the person who has to step in."""
        rows = self.db.execute(
            """SELECT attempts.status, provider, checks.status AS result, checks.revision, review FROM attempts
               JOIN checks ON checks.attempt=attempts.id LEFT JOIN reviews ON reviews.candidate=attempts.id
               WHERE task=? AND attempts.status!='COMMITTED' ORDER BY attempts.id""", (tid,))
        return [{**row, "review": json.loads(row["review"]) if row["review"] else None} for row in rows]

    def _review_change(self, task, base, project, coding, excluded, candidate):
        before, after = self.repo.files(base), self.repo.files(candidate["revision"])
        changed = [path for path in after if after[path] != before.get(path)]
        # The diff also quotes what a file held before, so both versions must be fit to send.
        secret = {path for files in (before, after)
                  for path, body in self.repo.read(files, [path for path in changed if path in files])
                  if looks_secret(path, body.decode(errors="replace"))}
        diff = self.repo.diff(base, candidate["revision"], [path for path in changed if path not in secret])
        if secret:
            diff += f"\n[{len(secret)} changed files are not shown, because they look like they hold secrets]"
        _, context = self._coding_context(
            task, candidate["revision"], project, coding, hint="\n" + "\n".join(changed),
            rules=[*coding.rules(), "The files below already contain the change.",
                   "The check passed. Its output ends with:\n" + without_secrets(
                       candidate["output"].decode(errors="replace")[-500:]),
                   "=== The change to review ===\n" + without_secrets(diff) + "\n=== End of the change ==="])
        # A model tends to miss its own mistakes, also when another provider runs it.
        author = model_name(candidate["provider"].split("/", 2)[2])
        barred = {route.key for route in self.router.routes if model_name(route.model) == author}
        answer = self.dispatch(task, self._code_request(task, project, "review", context), excluded, barred)
        if not answer:
            return False
        route, attempt, output = answer
        try:
            review = parse_review(output)
        except ReviewError as error:
            with transaction(self.db):
                self._keep_draft(attempt, output)
                self._reject(task, route, attempt, status="INVALID_REVIEW", reason=str(error),
                             limit=MAX_INVALID_REVIEWS)
            return True
        with transaction(self.db):
            self.db.execute("INSERT INTO reviews VALUES(?,?,?)", (attempt, candidate["id"], json.dumps(review)))
            if review["verdict"] == "approve":
                self._accept_change(task, base, coding, candidate["id"], reviewer=route.key, review=review)
                return True
            rejected = 1 + self._count(task, WRONG_CHANGE)
            self.db.execute("UPDATE attempts SET status='REVIEW_REJECTED' WHERE id=?", (candidate["id"],))
            self.transition(task, "QUEUED" if rejected < MAX_REJECTED_CHANGES else "NEEDS_REVIEW",
                            attempt_status="REVIEWED", reason="review_rejected", provider=route.key,
                            attempt=attempt, revision=candidate["revision"])
        return True

    def _accept_change(self, task, base, coding, author, *, reviewer=None, review=None):
        check = self.db.execute(
            "SELECT checks.*, provider FROM checks JOIN attempts ON attempts.id=attempt WHERE attempt=?",
            (author,)).fetchone()
        evidence = {"check": shlex.join(coding.check), "seconds": check["seconds"],
                    "output": check["output"].decode(errors="replace")[-EVIDENCE_CHARACTERS:],
                    "author": check["provider"], "reviewer": reviewer}
        if review:
            evidence["review"] = review["summary"]
        self.db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?)",
                        (task["id"], base, check["revision"], check["manifest_hash"], json.dumps(evidence)))
        self.transition(task, "PREPARED", revision=check["revision"],
                        attempt_status="REVIEWED" if reviewer else None)

    def supervise(self, task, project, coding):
        context = None
        if coding:
            self._require_reviewer(coding)
            context = Context(self.repo, self.repo.files(project["base"]), goal=project["goal"],
                              task=project["goal"], check=shlex.join(coding.check), rules=[*CODE_PLAN_RULES, *coding.rules()])

        def request_for(route):
            room = route.context_bytes - len(task["objective"].encode()) - 2
            return Request(task["objective"], project["privacy"], "plan", context.text(room) if context else "")

        excluded = set()
        while answer := self.dispatch(task, request_for, excluded):
            route, attempt, output = answer
            try:
                proposal = parse_proposal(output, version=1)
            except ProposalError as error:
                excluded.add(route.key)
                with transaction(self.db):
                    self._keep_draft(attempt, output)
                    self._reject(task, route, attempt, limit=MAX_REJECTED_PROPOSALS,
                                 status="INVALID_PROPOSAL", reason=str(error))
                if task["state"] == "NEEDS_REVIEW":
                    return
                continue
            # The plan, its tasks and their events are accepted together or not at all.
            with transaction(self.db):
                self.db.execute("INSERT INTO plans VALUES(?,?,?,?,?)",
                                (task["project"], 1, task["id"], route.key, json.dumps(proposal)))
                self.transition(task, "ACCEPTED", provider=route.key, attempt=attempt)
                self._accept_plan(task["project"], [
                    (t["objective"], t["acceptance"] if coding else t["objective"] + "\n")
                    for t in proposal["tasks"]], route.key)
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
        author = self.db.execute("SELECT max(attempt) FROM checks WHERE revision=?", (cp["revision"],)).fetchone()[0]
        with transaction(self.db):
            # After a review, the task's latest attempt is the reviewer's. The commit is the author's.
            self.transition(task, "COMMITTED", update_attempt=author is None, revision=cp["revision"])
            self.db.execute("UPDATE attempts SET status='COMMITTED' WHERE id=?", (author,))

    def requeue_interrupted(self, task):
        if task["state"] in ("LEASED", "RUNNING", "VALIDATING"):
            with transaction(self.db):
                self.transition(task, "QUEUED", reason="interrupted", attempt_status="INTERRUPTED")

    def run(self, pid, *, single_step=False):
        project = self.project(pid)
        coding = Coding(**json.loads(project["coding"])) if project["coding"] else None
        planning = self.db.execute(
            "SELECT * FROM tasks WHERE project=? AND kind='plan' AND state!='ACCEPTED'", (pid,)
        ).fetchone()
        if planning:
            task = dict(planning)
            self.requeue_interrupted(task)
            if project["paused"] or task["state"] == "NEEDS_REVIEW":
                return
            self.supervise(task, project, coding)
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
                if coding:
                    self.execute_code(task, base, project, coding)
                elif project["policy"] == "zero-cost":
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
