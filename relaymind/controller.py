import fcntl
import json
import shlex
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath

from . import benchmark, sandbox
from .changes import MAX_REJECTED_CHANGES, STUCK_AFTER, ChangeError, apply_changes, parse_answer
from .context import Context, looks_secret
from .manual import CHAT, PERSON, answer_in, chat_route, prompt
from .parallel import Traffic, run_all
from .providers import CLASSIFICATIONS, CREDENTIAL_MARKER, ProviderError, Request
from .repository import Repository
from .review import MAX_INVALID_REVIEWS, ReviewError, as_feedback, model_name, parse_review, review_rules
from .routing import Router
from .store import connect, event, is_current, transaction
from .supervisor import MAX_REJECTED_PROPOSALS, ProposalError, needs, parse_proposal


# Enough of a check's output to show with its commit. The checks table keeps all that came back.
EVIDENCE_CHARACTERS = 2000
OTHER_TASK_CHARACTERS = 120
MAX_HINT_BYTES = 2000
CODE_PLAN_RULES = (
    "The tasks are changes to the Git repository described below. Every task must leave the check "
    "command passing, so put new code and its tests in the same task. The controller runs the check "
    "itself: do not plan tasks that only run, review or commit something.",
)


HINT = "The person in charge says this about the task: "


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
    stuck: str = "switch"  # After STUCK_AFTER wrong changes: "switch" to another model, or "ask" the person.

    @property
    def tries(self):
        return STUCK_AFTER if self.stuck == "ask" else MAX_REJECTED_CHANGES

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
def controller(directory, *, routes=(), clock=None, jitter=None, lease=True):
    """Open the state of a repository. Only running a project needs the lease."""
    repo = Repository(directory)
    state = repo.common / "relaymind"
    state.mkdir(mode=0o700, exist_ok=True)
    # The local lease lasts for the process lifetime. SIGKILL releases it.
    with (state / "lock").open("a") as lock:
        if lease or not is_current(state / "state.db"):  # Creating or upgrading the database needs it too.
            fcntl.flock(lock, fcntl.LOCK_EX)
        db = connect(state / "state.db")
        try:
            options = {key: value for key, value in {"clock": clock, "jitter": jitter}.items()
                       if value is not None}
            yield Controller(repo, db, Router(db, routes, **options))
        finally:
            db.close()


class StaleTask(ValueError):
    """Someone else changed the task since it was read."""


class Controller:
    def __init__(self, repo, db, router=None):
        self.repo = repo
        self.db = db
        self.router = router or Router(db, ())
        self.traffic = Traffic()

    def _worker(self, project, coding):
        """Return work(task) for a thread of its own. SQLite connections stay in the thread that opened them."""
        path = self.db.execute("PRAGMA database_list").fetchone()["file"]

        def work(task):
            db = connect(path)
            try:
                worker = Controller(self.repo, db, self.router.clone(db))
                worker.traffic = self.traffic
                worker.run_task(task, project, coding)
            finally:
                db.close()
        return work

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
                # The operator's steps run in the order given. Each needs the one before it.
                self._accept_plan(project, [(o, "" if coding else o + "\n", [number] if number else [])
                                            for number, o in enumerate(objectives)], "operator")
        return project

    def _validate_coding(self, policy, coding, texts):
        if policy != "zero-cost":
            raise ValueError("Only zero-cost projects have workers that can change code")
        if coding.stuck not in ("switch", "ask"):
            raise ValueError("Unknown choice for tasks that are stuck")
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
        """tasks holds (objective, acceptance, numbers of the tasks it needs, counting from 1).

        Text tasks are accepted on their exact bytes.
        """
        ids = []
        for objective, acceptance, waits_for in tasks:
            ids.append(self.db.execute("INSERT INTO tasks(project,objective,acceptance) VALUES(?,?,?)",
                                       (project, objective, acceptance)).lastrowid)
            self.db.executemany("INSERT INTO dependencies VALUES(?,?)",
                                [(ids[-1], ids[number - 1]) for number in waits_for])
        event(self.db, project, "PLAN_ACCEPTED", supervisor=supervisor, version=1, tasks=len(tasks))

    def project(self, pid):
        row = self.db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not row:
            raise ValueError("Unknown project")
        return row

    def retry_at(self, pid):
        return self.db.execute("SELECT min(retry_at) FROM tasks WHERE project=? AND state='RETRY_WAIT'",
                               (pid,)).fetchone()[0]

    def leased(self):
        """Whether a process, or another thread of this one, is working in this repository right now."""
        with (self.repo.common / "relaymind" / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def pause(self, pid, paused):
        """Works without the lease. A running project then sends no further request, and keeps finished work."""
        self.project(pid)
        with transaction(self.db):
            self.db.execute("UPDATE projects SET paused=? WHERE id=?", (paused, pid))
            event(self.db, pid, "PAUSED" if paused else "RESUMED")

    def changes(self, pid):
        """The accepted work of a project as one change, for a person to read."""
        project = self.project(pid)
        return self._difference(project["base"], self._project_head(project))

    def _difference(self, base, revision):
        before, after = self.repo.files(base), self.repo.files(revision)
        return self.repo.diff(base, revision, [path for path in after if after[path] != before.get(path)])

    def merged(self, pid):
        """Whether the current branch already holds everything that was accepted."""
        return self.repo.contains("HEAD", self.repo.head(self.project(pid)["ref"]))

    def merge(self, pid):
        """Bring the accepted work into the person's current branch and files, or change nothing."""
        head = self._project_head(self.project(pid))
        if self.repo.git("status", "--porcelain", "--untracked-files=no"):
            raise ValueError("The folder has changes that are not committed yet. Commit or undo them first")
        try:
            self.repo.git("merge", "--no-edit", "-q", head)
        except subprocess.CalledProcessError as error:
            reason = (error.stderr or error.stdout).decode(errors="replace").strip()
            try:
                self.repo.git("merge", "--abort")
            except subprocess.CalledProcessError:
                pass  # Git refused before it started, so there is nothing to undo.
            else:
                reason = "Your own files changed in the same places meanwhile"
            raise ValueError(f"The result does not fit into your files. Nothing was changed. {reason}") from None

    def retry(self, tid, hint=""):
        """Give a task that stopped with NEEDS_REVIEW new tries, with a hint for the models if there is one."""
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not task:
            raise ValueError("Unknown task")
        if task["state"] != "NEEDS_REVIEW":
            raise ValueError("Only a task that stopped after wrong answers can be tried again")
        hint = hint.strip()
        if len(hint.encode()) > MAX_HINT_BYTES:
            raise ValueError(f"The hint is longer than {MAX_HINT_BYTES} bytes")
        if CREDENTIAL_MARKER.search(hint):
            raise ValueError("The hint looks like it contains a secret")
        if hint and not self.project(task["project"])["coding"]:
            raise ValueError("Only projects that change code can use a hint")
        with transaction(self.db):
            self.db.execute(
                """UPDATE tasks SET hint=?, tries_after=(SELECT coalesce(max(id), 0) FROM attempts WHERE task=tasks.id)
                   WHERE id=?""", (hint, tid))
            self.transition(dict(task), "QUEUED", update_attempt=False, reason="tried_again")
        return task["project"]

    def transition(self, task, state, *, attempt_status=None, update_attempt=True, **details):
        key = (task["id"], task["fence"])
        updated = self.db.execute(
            "UPDATE tasks SET state=?, retry_at=? WHERE id=? AND fence=? AND state=?",
            (state, details.get("retry_at"), *key, task["state"]),
        )
        if not updated.rowcount:
            raise StaleTask("Stale task or fence")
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
            raise StaleTask("Stale task or fence")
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

    def dispatch(self, task, request_for, excluded, barred=(), last=()):
        """Return (route, attempt, output) from the first route that answers, or None once parked or paused."""
        while True:
            seen = self.traffic.seen()
            with transaction(self.db):
                if self.project(task["project"])["paused"]:
                    return
                admission, deadline, busy = self.router.select(task, request_for, excluded, barred, last)
                if admission is None and not busy:
                    state = "RETRY_WAIT" if deadline is not None else "BLOCKED"
                    self.transition(task, state, update_attempt=False, retry_at=deadline,
                                    reason="no_eligible_route")
                    return
                if admission:
                    if task["state"] != "QUEUED":
                        self.transition(task, "QUEUED", update_attempt=False)
                    route = admission.route
                    attempt = self._claim(task, route.key)
                    self.router.reserve(attempt, admission)
                    self.transition(task, "RUNNING", provider=route.key, attempt=attempt)
            if not admission:
                self.traffic.wait(seen)
                continue
            try:
                output = self._invoke(task, route, attempt, admission.request)
            finally:
                self.traffic.announce()
            if output is not None:
                return route, attempt, output
            excluded.add(route.key)

    def _invoke(self, task, route, attempt, request):
        """Return the answer, or None if the provider failed. Then the route is free for other tasks."""
        try:
            result = route.adapter.invoke(route.model, request)
        except (ProviderError, ConnectionError, TimeoutError) as error:
            failure = error if isinstance(error, ProviderError) else ProviderError()
            with transaction(self.db):
                reason = self.router.failure(attempt, route, failure)
                self.transition(task, "QUEUED", attempt_status=reason.upper(), reason=reason,
                                provider=route.key, attempt=attempt)
            return None
        with transaction(self.db):
            self.router.settle(attempt, result.usage)
            self.router.success(route)
            self.transition(task, "VALIDATING", attempt=attempt)
        return result.output

    def execute_routed(self, task, base, privacy):
        request = Request(task["objective"], privacy)
        answer = self.dispatch(task, lambda route: request, set())
        if answer:
            self.prepare(task, base, answer[2])

    def _keep_draft(self, attempt, output):
        self.db.execute("INSERT INTO provider_drafts VALUES(?,?)", (attempt, output[:65536]))

    def _count(self, task, statuses):
        marks = ",".join("?" * len(statuses))
        return self.db.execute(
            f"""SELECT count(*) FROM attempts WHERE task=? AND status IN ({marks})
                AND id>(SELECT tries_after FROM tasks WHERE id=attempts.task) AND provider NOT LIKE ?""",
            (task["id"], *statuses, CHAT + "%")).fetchone()[0]

    def _failed_models(self, task):
        """The models behind the wrong changes of a task that is stuck. Another one should have the next try."""
        if self._count(task, WRONG_CHANGE) < STUCK_AFTER:
            return set()
        marks = ",".join("?" * len(WRONG_CHANGE))
        return {model_name(row[0].split("/", 2)[2]) for row in self.db.execute(
            f"""SELECT provider FROM attempts WHERE task=? AND status IN ({marks}) AND provider NOT LIKE ?
                AND id>(SELECT tries_after FROM tasks WHERE id=attempts.task)""",
            (task["id"], *WRONG_CHANGE, CHAT + "%"))}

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
        others = [row[0] for row in self.db.execute(
            "SELECT objective FROM tasks WHERE project=? AND kind='work' AND state!='COMMITTED' AND id!=? ORDER BY id",
            (project["id"], task["id"]))]
        if task["hint"]:
            rules = [*rules, HINT + task["hint"]]
        if others:
            rules = [*rules, "Work that belongs to other tasks and is not part of this one:\n" + "\n".join(
                f"- {objective[:OTHER_TASK_CHARACTERS]}" for objective in others)]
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
        # Without any, the task waits as blocked, and a person can still do it with a chat of their own.
        if coding.review and len(models) == 1:
            raise ValueError("Reviews need a second model. Configure a route with a different model, "
                             "or plan the project with --no-review")

    def _project_head(self, project):
        """The newest accepted commit. Anything else on the project's ref was put there by someone else."""
        committed = [row[0] for row in self.db.execute(
            """SELECT revision FROM checkpoints JOIN tasks ON tasks.id=task
               WHERE project=? AND state='COMMITTED'""", (project["id"],))]
        head = self.repo.head(project["ref"])
        history = set(self.repo.git("rev-list", head).splitlines())
        if not history.issuperset(committed):
            raise ValueError("Accepted checkpoint missing from project history")
        if head != project["base"] and not self.db.execute(
                "SELECT 1 FROM checkpoints JOIN tasks ON tasks.id=task WHERE project=? AND revision=?",
                (project["id"], head)).fetchone():
            raise ValueError("Project ref diverged from last accepted checkpoint")
        return head

    def execute_code(self, task, project, coding):
        """Ask for a change, check it in the sandbox, have it reviewed if the project wants it, and merge it.

        A change on its way from the check to the merge is an attempt with status CHECKED. Every step
        starts from the database, so a restart continues where the last run ended.
        """
        # Find out before spending a request whether the sandbox works here at all.
        sandbox.run(self.repo, project["base"], ["true"], read_only=coding.read_only)
        excluded = set()
        while task["state"] in ("QUEUED", "RETRY_WAIT", "BLOCKED"):
            candidate = self._candidate(task)
            try:
                if not candidate:
                    self._require_reviewer(coding)
                    proceed = self._write_change(task, project, coding, excluded)
                elif coding.review and not candidate["review"]:
                    proceed = self._review_change(task, project, coding, excluded, candidate)
                else:
                    proceed = self._merge_change(task, project, coding, candidate)
            except StaleTask:
                if not self._taken_by_person(task):
                    raise
                return
            if not proceed:
                return

    def _taken_by_person(self, task):
        """Whether a person took the task over, or approved its change, while it waited for a route."""
        return self.db.execute(
            """SELECT state='MANUAL' OR EXISTS(SELECT 1 FROM attempts WHERE task=tasks.id AND fence=tasks.fence
                                               AND fence>? AND provider LIKE 'manual/%')
               FROM tasks WHERE id=?""", (task["fence"], task["id"])).fetchone()[0]

    def _candidate(self, task):
        """The change of a task that passed its check and is not merged yet, with its review if there is one."""
        return self.db.execute(
            """SELECT attempts.id, attempts.provider, checks.*, reviews.review, reviewer.provider AS reviewer
               FROM attempts JOIN checks ON checks.attempt=attempts.id
               LEFT JOIN reviews ON reviews.candidate=attempts.id
               LEFT JOIN attempts AS reviewer ON reviewer.id=reviews.attempt
               WHERE attempts.task=? AND attempts.status='CHECKED' ORDER BY attempts.id DESC LIMIT 1""",
            (task["id"],)).fetchone()

    def _merge_change(self, task, project, coding, candidate):
        """Accept a change that is based on the newest accepted commit. Otherwise bring it up to date first."""
        base = self.repo.head(candidate["revision"] + "^")
        with self.traffic.merging:
            head = self._project_head(project)
            if head == base:
                self._accept_change(task, base, coding, candidate)
                self.reconcile(task, project["ref"])
                return True
        # Another task was accepted meanwhile. Its work and this change have never been checked together.
        contents, conflicts = self.repo.rebase(base, candidate["revision"], head)
        if conflicts:
            self._conflict(task, candidate, "conflict", (
                "Another task changed the same part of these files at the same time: " + ", ".join(conflicts)
                + ". The files shown now contain its work. Do this task again on top of it.").encode())
            return True
        revision, digest = self.repo.commit(head, task, contents)
        outcome = sandbox.run(self.repo, revision, coding.check, read_only=coding.read_only)
        if outcome.status != "passed":
            self._conflict(task, candidate, outcome.status, (
                b"The change passed by itself, but not together with the work of another task that was accepted "
                b"meanwhile. The files shown now contain that work.\n" + outcome.output))
            return True
        with transaction(self.db):
            self.db.execute(
                "UPDATE checks SET revision=?, exit_code=?, seconds=?, output=?, manifest_hash=? WHERE attempt=?",
                (revision, outcome.exit_code, outcome.seconds, outcome.output, digest, candidate["id"]))
            event(self.db, task["project"], "REBASED", task=task["id"], attempt=candidate["id"],
                  replaced=candidate["revision"], revision=revision)
        return True

    def _conflict(self, task, candidate, status, output):
        """Drop a change that does not fit with accepted work. The next worker starts from that work.

        This is nobody's wrong answer, so it has no limit of its own: each time, another task was completed.
        """
        with transaction(self.db):
            self.db.execute("UPDATE checks SET status=?, output=? WHERE attempt=?",
                            (status, output, candidate["id"]))
            self.db.execute("UPDATE attempts SET status='CONFLICT' WHERE id=?", (candidate["id"],))
            event(self.db, task["project"], "CONFLICT", task=task["id"], attempt=candidate["id"], reason=status)

    def _write_change(self, task, project, coding, excluded):
        base = self._project_head(project)
        files, context = self._coding_context(task, base, project, coding, rules=coding.rules())
        self._add_feedback(task, context)
        failed = self._failed_models(task)
        last = {route.key for route in self.router.routes if model_name(route.model) in failed}
        answer = self.dispatch(task, self._code_request(task, project, "code", context), excluded, last=last)
        if not answer:
            return False
        route, attempt, output = answer
        if failed and route.key not in last:
            with transaction(self.db):
                event(self.db, task["project"], "TAKEN_OVER", task=task["id"], provider=route.key, attempt=attempt)
        status, result = self._check_answer(task, project, coding, base, files, output)
        with transaction(self.db):
            self._keep_check(attempt, output, result)
            if status != "CHECKED":
                self._reject(task, route, attempt, status=status, reason=result["status"],
                             limit=coding.tries, statuses=WRONG_CHANGE)
            else:
                self.transition(task, "QUEUED", attempt_status=status, reason="check_passed",
                                provider=route.key, attempt=attempt, revision=result["revision"])
        return True

    def _check_answer(self, task, project, coding, base, files, output):
        """Build a commit from an answer and run the check on it. Return the attempt's status and its check."""
        # Workers may correct tests that they added themselves, but not the operator's.
        protected = () if coding.edit_tests else self.repo.files(project["base"])
        result = dict.fromkeys(("revision", "status", "exit_code", "seconds", "output", "manifest_hash"))
        try:
            contents = apply_changes(
                parse_answer(output), files, lambda path: next(self.repo.read(files, [path]))[1],
                allowed=coding.allowed, protected=protected)
            result["revision"], result["manifest_hash"] = self.repo.commit(base, task, contents)
            outcome = sandbox.run(self.repo, result["revision"], coding.check, read_only=coding.read_only)
        except sandbox.SandboxError:
            raise  # Not the worker's fault. The next run asks again.
        except ChangeError as error:
            return "INVALID_CHANGE", {**result, "status": str(error), "output": (error.detail or str(error)).encode()}
        result.update(status=outcome.status, exit_code=outcome.exit_code, seconds=outcome.seconds, output=outcome.output)
        return "CHECKED" if outcome.status == "passed" else "CHECK_FAILED", result

    def _keep_check(self, attempt, output, result):
        self.db.execute(
            """INSERT INTO checks(attempt,revision,status,exit_code,seconds,output,manifest_hash)
               VALUES(:attempt,:revision,:status,:exit_code,:seconds,:output,:manifest_hash)""",
            {"attempt": attempt, **result})
        self._keep_draft(attempt, output)

    def _coding_task(self, tid):
        task = self.db.execute("SELECT * FROM tasks WHERE id=? AND kind='work'", (tid,)).fetchone()
        if not task:
            raise ValueError("Unknown task")
        project = self.project(task["project"])
        if not project["coding"]:
            raise ValueError("This works only in projects that change code")
        return dict(task), project, Coding(**json.loads(project["coding"]))

    def hand_over(self, tid):
        """Reserve a task for a person, and return the prompt for an AI chat of their choice.

        No route works on the task until take_answer() or give_back(). Asking again keeps the starting point.
        """
        task, project, coding = self._coding_task(tid)
        if task["state"] == "MANUAL":
            base = self.db.execute("SELECT base FROM handoffs WHERE task=?", (tid,)).fetchone()[0]
        else:
            if task["state"] not in ("QUEUED", "RETRY_WAIT", "BLOCKED", "NEEDS_REVIEW"):
                raise ValueError("An AI service is working on this task, or it is done")
            if self.db.execute("""SELECT 1 FROM dependencies JOIN tasks ON tasks.id=needs
                                  WHERE task=? AND state!='COMMITTED'""", (tid,)).fetchone():
                raise ValueError("This task has to wait for others")
            if self._candidate(task):
                raise ValueError("This task already has a change that passed its check")
            base = self._project_head(project) if self.repo.git("for-each-ref", project["ref"]) else project["base"]
            with transaction(self.db):
                self.db.execute("INSERT OR REPLACE INTO handoffs VALUES(?,?)", (tid, base))
                self.transition(task, "MANUAL", update_attempt=False)
        _, context = self._coding_context(task, base, project, coding, rules=coding.rules())
        self._add_feedback(task, context)
        return prompt(task["objective"], context)

    def give_back(self, tid):
        task, *_ = self._coding_task(tid)
        if task["state"] != "MANUAL":
            raise ValueError("This task is not with you")
        with transaction(self.db):
            self.transition(task, "QUEUED", update_attempt=False, reason="given_back")

    def take_answer(self, tid, model, text):
        """Check what a chat answered. Return None if the change passed, or else what is wrong with it.

        The state changes only at the end and in one step, so this needs no lease, and a crash loses nothing
        but the check. A wrong answer leaves the task with the person and does not count towards the limit.
        """
        route = chat_route(model)
        task, project, coding = self._coding_task(tid)
        if task["state"] != "MANUAL":
            raise ValueError("This task is not with you")
        base = self.db.execute("SELECT base FROM handoffs WHERE task=?", (tid,)).fetchone()[0]
        output = answer_in(text)
        status, result = self._check_answer(task, project, coding, base, self.repo.files(base), output)
        with transaction(self.db):
            self.transition(task, "QUEUED", update_attempt=False)
            attempt = self._claim(task, route)
            self._keep_check(attempt, output, result)
            passed = status == "CHECKED"
            self.transition(task, "QUEUED" if passed else "MANUAL", attempt_status=status, provider=route, attempt=attempt,
                            reason="check_passed" if passed else result["status"], revision=result["revision"])
        return None if passed else result["output"].decode(errors="replace")

    def waiting_change(self, tid):
        """The change of a task that waits for a review: its revision and its text."""
        task, _, coding = self._coding_task(tid)
        candidate = self._candidate(task)
        if not candidate or candidate["review"] or not coding.review:
            raise ValueError("No change of this task is waiting for a review")
        revision = candidate["revision"]
        return revision, self._difference(self.repo.head(revision + "^"), revision)

    def approve(self, tid, revision):
        """Let a person's approval stand for the review. revision is the change that they have read."""
        task, *_ = self._coding_task(tid)
        if task["state"] not in ("QUEUED", "RETRY_WAIT", "BLOCKED", "NEEDS_REVIEW"):
            raise ValueError("An AI service is reviewing this change right now")
        with transaction(self.db):
            if self.waiting_change(tid)[0] != revision:
                raise ValueError("The change is a different one now. Read it again")
            candidate = self._candidate(task)
            if task["state"] != "QUEUED":
                self.transition(task, "QUEUED", update_attempt=False)
            attempt = self._claim(task, PERSON)
            self.db.execute("INSERT INTO reviews VALUES(?,?,?)", (attempt, candidate["id"], json.dumps(
                {"verdict": "approve", "problems": [], "summary": "Approved by the person in charge"})))
            self.transition(task, "QUEUED", attempt_status="REVIEWED", reason="review_approved", provider=PERSON,
                            attempt=attempt, revision=revision)

    def _add_feedback(self, task, context):
        """Show the next worker the last wrong answers, newest first, also after a restart."""
        rows = self.db.execute(
            """SELECT checks.status, checks.output, provider_drafts.body, reviews.review FROM attempts
               JOIN checks ON checks.attempt=attempts.id JOIN provider_drafts ON provider_drafts.attempt=attempts.id
               LEFT JOIN reviews ON reviews.candidate=attempts.id
               WHERE attempts.task=? AND attempts.status IN ('INVALID_CHANGE','CHECK_FAILED','REVIEW_REJECTED','CONFLICT')
               ORDER BY attempts.id DESC LIMIT ?""", (task["id"], STUCK_AFTER)).fetchall()
        for row in rows:
            problem = as_feedback(json.loads(row["review"])) if row["status"] == "passed" else \
                f"Result: {row['status']}. Details, or the end of the check's output:\n" \
                + row["output"].decode(errors="replace")
            context.reject(problem, row["body"].decode(errors="replace"))

    def rejected(self, tid):
        """What happened to each wrong change of a task, for the person who has to step in."""
        rows = self.db.execute(
            """SELECT attempts.status, provider, checks.status AS result, checks.revision, review FROM attempts
               JOIN checks ON checks.attempt=attempts.id LEFT JOIN reviews ON reviews.candidate=attempts.id
               WHERE task=? AND attempts.status!='COMMITTED' ORDER BY attempts.id""", (tid,))
        return [{**row, "review": json.loads(row["review"]) if row["review"] else None} for row in rows]

    def _review_change(self, task, project, coding, excluded, candidate):
        base = self.repo.head(candidate["revision"] + "^")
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
            rules=review_rules(coding.rules(), candidate["output"], diff))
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
                self.transition(task, "QUEUED", attempt_status="REVIEWED", reason="review_approved",
                                provider=route.key, attempt=attempt, revision=candidate["revision"])
                return True
            rejected = 1 + self._count(task, WRONG_CHANGE)
            self.db.execute("UPDATE attempts SET status='REVIEW_REJECTED' WHERE id=?", (candidate["id"],))
            self.transition(task, "QUEUED" if rejected < coding.tries else "NEEDS_REVIEW",
                            attempt_status="REVIEWED", reason="review_rejected", provider=route.key,
                            attempt=attempt, revision=candidate["revision"])
        return True

    def _accept_change(self, task, base, coding, candidate):
        evidence = {"check": shlex.join(coding.check), "seconds": candidate["seconds"],
                    "output": candidate["output"].decode(errors="replace")[-EVIDENCE_CHARACTERS:],
                    "author": candidate["provider"], "reviewer": candidate["reviewer"]}
        if candidate["review"]:
            evidence["review"] = json.loads(candidate["review"])["summary"]
        with transaction(self.db):
            self.db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?)",
                            (task["id"], base, candidate["revision"], candidate["manifest_hash"],
                             json.dumps(evidence)))
            self.transition(task, "PREPARED", update_attempt=False, revision=candidate["revision"])

    def supervise(self, task, project, coding):
        context = None
        if coding:
            self._require_reviewer(coding)
            context = Context(self.repo, self.repo.files(project["base"]), goal=project["goal"],
                              task=project["goal"], check=shlex.join(coding.check), rules=[
                                  *CODE_PLAN_RULES, *coding.rules(), *([HINT + task["hint"]] if task["hint"] else [])])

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
                    (t["objective"], t["acceptance"] if coding else t["objective"] + "\n", waits_for)
                    for t, waits_for in zip(proposal["tasks"], needs(proposal))], route.key)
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

    def run_task(self, task, project, coding):
        if task["kind"] == "exercise":
            benchmark.run_exercise(self, task, project)
            return
        if coding:
            self.execute_code(task, project, coding)
            return
        base = self._project_head(project)
        if project["policy"] == "zero-cost":
            self.execute_routed(task, base, project["privacy"])
        else:
            self.execute(task, base)
        if task["state"] == "PREPARED":
            self.reconcile(task, project["ref"])

    def run(self, pid, *, single_step=False, parallel=1):
        """Work on every task whose dependencies are done, up to parallel tasks at a time.

        With single_step, start nothing more once a task is accepted. Return True if work is left then.
        """
        with transaction(self.db):
            self.router.recover()
        project = self.project(pid)
        if project["policy"] == benchmark.POLICY:
            return self._compare(project, single_step, parallel)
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
        started = []
        self.traffic = Traffic()

        def tasks():
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM tasks WHERE project=? AND kind='work' ORDER BY id", (pid,))]

        for task in tasks():
            self.requeue_interrupted(task)
            if task["state"] == "PREPARED":
                self.reconcile(task, ref)
        if not self.repo.git("for-each-ref", ref) and not self.db.execute(
                "SELECT 1 FROM checkpoints JOIN tasks ON tasks.id=task WHERE project=?", (pid,)).fetchone():
            self.repo.advance(ref, "0" * len(project["base"]), project["base"])
        self._project_head(project)
        if project["paused"]:
            return

        def next_tasks(room):
            if self.project(pid)["paused"] or single_step and any(
                    task["state"] == "COMMITTED" for task in started):
                return []
            current = tasks()
            open_ = {task["id"] for task in current if task["state"] != "COMMITTED"}
            waiting = {row["task"] for row in self.db.execute("SELECT * FROM dependencies")
                       if row["needs"] in open_}
            ready = [task for task in current
                     if task["state"] in ("QUEUED", "RETRY_WAIT", "BLOCKED") and task["id"] not in waiting
                     and task["id"] not in {earlier["id"] for earlier in started}][:room]
            started.extend(ready)
            return ready

        if parallel == 1 or not coding:  # Text projects have no check to repeat after a merge.
            while ready := next_tasks(1):
                self.run_task(ready[0], project, coding)
        else:
            run_all(next_tasks, self._worker(project, coding), limit=parallel, stop=self.traffic.stop)
        self._project_head(project)
        return single_step and any(task["state"] == "COMMITTED" for task in started) and any(
            task["state"] != "COMMITTED" for task in tasks())

    def _compare(self, project, single_step, parallel):
        """Work through the exercises of a comparison. With single_step, start nothing more once one is done."""
        self.traffic = Traffic()
        started = []

        def tasks():
            return [dict(row) for row in self.db.execute("SELECT * FROM tasks WHERE project=? ORDER BY id", (project["id"],))]

        for task in tasks():
            self.requeue_interrupted(task)

        def next_tasks(room):
            if self.project(project["id"])["paused"] or single_step and any(
                    task["state"] == "ACCEPTED" for task in started):
                return []
            seen = {task["id"] for task in started}
            ready = [task for task in tasks() if task["state"] != "ACCEPTED" and task["id"] not in seen][:room]
            started.extend(ready)
            return ready

        run_all(next_tasks, self._worker(project, None), limit=parallel, stop=self.traffic.stop)
        return single_step and any(task["state"] == "ACCEPTED" for task in started) and any(
            task["state"] != "ACCEPTED" for task in tasks())
