import fcntl
import json
import re
import shlex
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath

from . import benchmark, failures, goal, sandbox
from .changes import MAX_REJECTED_CHANGES, STUCK_AFTER, ChangeError, apply_changes, on_top_of, parse_answer
from .context import Context, looks_secret, without_secrets
from .manual import CHAT, PERSON, answer_in, chat_route, prompt
from .parallel import Traffic, run_all
from .providers import CLASSIFICATIONS, CREDENTIAL_MARKER, ProviderError, Request
from .repository import Repository
from .revision import next_version, pending, remaining, replace_open_tasks
from .review import MAX_INVALID_REVIEWS, ReviewError, as_feedback, model_name, parse_review, review_rules
from .routing import Router
from .store import StaleTask, connect, event, is_current, transaction
from .supervisor import (MAX_INVALID_DECISIONS, MAX_PROPOSALS, MAX_REJECTED_PROPOSALS, ProposalError, as_material, as_one_task,
                         needs, parse_proposal)


# Enough of a check's output to show with its commit. The checks table keeps all that came back.
EVIDENCE_CHARACTERS = 2000
# A short, secret-filtered end of a failed answer's check output for the task page.
FAILURE_OUTPUT_CHARACTERS = 1200
OTHER_TASK_CHARACTERS = 120
MAX_HINT_BYTES = 2000
# Automatic repair attempts given to a task that stops after wrong answers, each with Relay's hint.
AUTO_RETRIES = 1
CODE_PLAN_RULES = (
    "The tasks are changes to the Git repository described below. Every task must leave the check "
    "command passing, so put new code and its tests in the same task. The controller runs the check "
    "itself: do not plan tasks that only run, review or commit something.",
    "Plan working versions, not layers. The first task builds the smallest version that the user can start and use from "
    "beginning to end, with everything the goal cannot do without. Each later task adds something that the user notices, "
    "and it still works from beginning to end. A small goal needs one to three tasks. Do not plan tasks that only make "
    "a package, data classes, helpers or a part that nothing uses yet. If the goal is something to start, name the "
    "file that starts it in the first task, and write each \"acceptance\" as what happens when the user starts it and "
    "what they enter. Unless the goal says otherwise, a program in a terminal reads whole typed lines and not single keys "
    "such as arrows: the result is tried out by typing.",
)


REPAIR_RULE = ("The repository below already holds the last answer to this task, which was turned down. Repair it: find the cause "
               "and fix that with as few and as small edits as you can. Leave alone what works. If a test shows that the "
               "result does not do what the goal needs, then change the result and not the test. To take a new file out "
               "again, replace all of it with nothing.")
CHECK_RESULTS = {
    "timeout": "The check did not end in time. Look for a loop that never ends, such as a fight that nobody can win or lose "
               "or a test that enters the same thing for ever, and give each loop in a test a limit. ",
    "memory": "The check used too much memory. ",
}
NO_TESTS = re.compile(rb"NO TESTS RAN|Ran 0 tests|no tests ran")
ADD_A_TEST = ("The check found no test, and that is all that is wrong so far. Add a new file for it, such as test_result.py in the main "
              "folder, with tests that start the result, enter something and look at what comes out. ")
HINT = "The person in charge says this about the task: "


# Ways in which a worker's answer was wrong. Together they count towards one limit.
WRONG_CHANGE = ("INVALID_CHANGE", "CHECK_FAILED", "REVIEW_REJECTED")
# Attempts that were turned down and should be explained when a task stops.
REJECTED_ATTEMPTS = ("INVALID_CHANGE", "CHECK_FAILED", "REVIEW_REJECTED", "INVALID_REVIEW", "CONFLICT",
                     "INVALID_PROPOSAL", "INVALID_DECISION", "INVALID_CHECK")


@dataclass(frozen=True)
class Coding:
    """How the operator lets workers change the code. Stored with the project."""

    check: list  # The command that decides, as a list of words.
    read_only: list = field(default_factory=list)  # More host paths that the check may read.
    allowed: list = field(default_factory=list)  # Folders or files that may change. Empty means all.
    edit_tests: bool = False  # Whether tests and test settings from before the project may change.
    review: bool = False  # Whether a different model must approve a change that passed the check.
    stuck: str = "switch"  # After STUCK_AFTER wrong changes: "switch" to another model, or "ask" the person.
    consensus: bool = False  # Whether several models propose a plan before one decides.

    @property
    def tries(self):
        return STUCK_AFTER if self.stuck == "ask" else MAX_REJECTED_CHANGES

    def rules(self):
        rules = []
        if "unittest" in self.check:
            # The three models that were tried all missed this, and "NO TESTS RAN" does not tell them why.
            rules.append("unittest finds only files named test*.py that are in the main folder, or in folders that contain "
                         "an __init__.py. It reports a failure if it finds no test.")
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
    state = repo.state()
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

    def _accept_plan(self, project, tasks, supervisor, replaced=0):
        """tasks holds (objective, acceptance, numbers of the tasks it needs, counting from 1).

        Text tasks are accepted on their exact bytes.
        """
        ids = []
        for objective, acceptance, waits_for in tasks:
            ids.append(self.db.execute("INSERT INTO tasks(project,objective,acceptance) VALUES(?,?,?)",
                                       (project, objective, acceptance)).lastrowid)
            self.db.executemany("INSERT INTO dependencies VALUES(?,?)",
                                [(ids[-1], ids[number - 1]) for number in waits_for])
        event(self.db, project, "PLAN_ACCEPTED", supervisor=supervisor, version=next_version(self.db, project),
              tasks=len(tasks), replaced=replaced)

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
        with (self.repo.state() / "lock").open("a") as lock:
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
        """Bring the accepted work into the person's current branch and files, or change nothing.

        Unrelated uncommitted changes stay in place: git itself refuses only when the
        merge would overwrite a changed file or conflict with it. If an unstaged local
        change overlaps a file that the result replaces, keep its bytes in a
        ``.local-backup`` sidecar and retry once, so the app stays usable from a phone.
        """
        head = self._project_head(self.project(pid))
        line_ends = self.repo.line_ends()
        try:
            merged = self.repo.combine(self.repo.head("HEAD"), head)
            if merged:
                try:
                    self.repo.git(*line_ends, "merge", "--ff-only", "--no-overwrite-ignore", "-q", merged)
                    return {}
                except subprocess.CalledProcessError:
                    backups = self._backup_local_overlaps(merged, line_ends)
                    if not backups:
                        raise
                    try:
                        self.repo.git(*line_ends, "merge", "--ff-only", "--no-overwrite-ignore", "-q", merged)
                    except subprocess.CalledProcessError:
                        self._restore_backups(backups, line_ends)
                        raise
                    return {"backups": [backup.relative_to(Path(self.repo.directory)).as_posix()
                                        for _, backup, _ in backups]}
            reason = "Your own files changed in the same places meanwhile"
        except subprocess.CalledProcessError as error:
            reason = (error.stderr or error.stdout).decode(errors="replace").strip()
        raise ValueError(f"The result does not fit into your files. Nothing was changed. {reason}")

    def _backup_local_overlaps(self, merged, line_ends):
        result_paths = set(self.repo.git(*line_ends, "diff", "--name-only", "HEAD", merged).splitlines())
        local_paths = set(self.repo.git(*line_ends, "diff", "--name-only", "HEAD").splitlines())
        overlaps = sorted(result_paths & local_paths)
        backups = []
        try:
            for relative in overlaps:
                source = Path(self.repo.directory, relative)
                if not source.exists():
                    continue
                backup = source.with_name(source.name + ".local-backup")
                number = 2
                while backup.exists():
                    backup = source.with_name(f"{source.name}.local-backup.{number}")
                    number += 1
                original = source.read_bytes()
                backup.write_bytes(original)
                self.repo.git(*line_ends, "restore", "--worktree", "--", relative)
                backups.append((relative, backup, original))
        except Exception:
            self._restore_backups(backups, line_ends)
            raise
        return backups

    def _restore_backups(self, backups, line_ends):
        for relative, backup, original in backups:
            try:
                Path(self.repo.directory, relative).write_bytes(original)
                backup.unlink(missing_ok=True)
            except OSError:
                pass

    def retry(self, tid, hint=""):
        """Give a task that stopped with NEEDS_REVIEW new tries, with a hint for the models if there is one."""
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not task:
            raise ValueError("Unknown task")
        if task["state"] != "NEEDS_REVIEW":
            raise ValueError("Only a task that stopped after wrong answers can be tried again")
        hint, given = hint.strip(), hint.strip()
        project = self.project(task["project"])
        if not hint:
            rejected = self.rejected(tid)
            if rejected:
                hint = failures.describe(rejected[-1])["hint"]
        if len(hint.encode()) > MAX_HINT_BYTES:
            raise ValueError(f"The hint is longer than {MAX_HINT_BYTES} bytes")
        if CREDENTIAL_MARKER.search(hint):
            raise ValueError("The hint looks like it contains a secret")
        if given and not project["coding"]:
            raise ValueError("Only projects that change code can use a hint")
        with transaction(self.db):
            self.db.execute(
                """UPDATE tasks SET hint=?, auto_tries=0,
                          tries_after=(SELECT coalesce(max(id), 0) FROM attempts WHERE task=tasks.id)
                   WHERE id=?""", (hint, tid))
            self.transition(dict(task), "QUEUED", update_attempt=False, reason="tried_again")
        return task["project"]

    def auto_retry(self, pid):
        """Give stopped tasks one more try with the hint Relay wrote from the failure, up to AUTO_RETRIES."""
        project = self.project(pid)
        if project["paused"]:
            return False
        if project["coding"] and Coding(**json.loads(project["coding"])).stuck == "ask":
            return False  # The person asked to take stopped tasks themselves.
        retried = False
        with transaction(self.db):
            stopped = [dict(row) for row in self.db.execute(
                "SELECT * FROM tasks WHERE project=? AND state='NEEDS_REVIEW' AND auto_tries<?",
                (pid, AUTO_RETRIES))]
            for task in stopped:
                event_row = self.db.execute(
                    "SELECT payload FROM events WHERE type='NEEDS_REVIEW' AND payload LIKE ? ORDER BY seq DESC LIMIT 1",
                    (f'%"task": {task["id"]},%',)).fetchone()
                if event_row:
                    try:
                        if json.loads(event_row[0]).get("reason") == "goal_not_met":
                            continue
                    except (TypeError, ValueError):
                        pass
                rejected = self.rejected(task["id"])
                if not rejected:
                    continue
                hint = failures.describe(rejected[-1])["hint"]
                if not hint or len(hint.encode()) > MAX_HINT_BYTES or CREDENTIAL_MARKER.search(hint):
                    continue
                self.db.execute(
                    """UPDATE tasks SET hint=?, auto_tries=auto_tries+1,
                              tries_after=(SELECT coalesce(max(id), 0) FROM attempts WHERE task=tasks.id)
                       WHERE id=?""", (hint, task["id"]))
                current = dict(self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone())
                self.transition(current, "QUEUED", update_attempt=False, reason="auto_retry")
                retried = True
        return retried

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
            return self._claim(task, "mock", "work")

    def _claim(self, task, provider, kind=None):
        updated = self.db.execute(
            "UPDATE tasks SET fence=fence+1 WHERE id=? AND state='QUEUED' AND fence=?",
            (task["id"], task["fence"]),
        )
        if not updated.rowcount:
            raise StaleTask("Stale task or fence")
        task["fence"] += 1
        attempt = self.db.execute("INSERT INTO attempts(task,fence,provider,kind) VALUES(?,?,?,?)",
                                  (task["id"], task["fence"], provider, kind)).lastrowid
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
                if self.project(task["project"])["paused"] or task["kind"] == "work" and pending(self.db, task["project"]):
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
                    attempt = self._claim(task, route.key, admission.request.kind)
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
                detail = {"detail": failure.reason} if getattr(failure, "reason", None) else {}
                self.transition(task, "QUEUED", attempt_status=reason.upper(), reason=reason,
                                provider=route.key, attempt=attempt, **detail)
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
        return lambda route: Request(task["objective"], project["privacy"], kind, context.text(self._room(task, route)))

    @staticmethod
    def _room(task, route):
        return route.context_bytes - len(task["objective"].encode()) - 2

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

    def _newest(self, project):
        """The newest accepted commit, also before the first run made the project's ref."""
        return self._project_head(project) if self.repo.git("for-each-ref", project["ref"]) else project["base"]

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
        """Whether a person took the task over, approved its change, or changed the task while a run held it.

        Only a change of the task moves the fence without an attempt.
        """
        return self.db.execute(
            """SELECT state='MANUAL' OR EXISTS(SELECT 1 FROM attempts WHERE task=tasks.id AND fence=tasks.fence
                                               AND fence>? AND provider LIKE 'manual/%')
                      OR fence>? AND NOT EXISTS(SELECT 1 FROM attempts WHERE task=tasks.id AND fence=tasks.fence)
               FROM tasks WHERE id=?""", (task["fence"], task["fence"], task["id"])).fetchone()[0]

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
        rules = [*coding.rules(), *goal.as_rule(self.db, project["id"])]
        files, context = self._coding_context(task, base, project, coding, rules=rules)
        self._add_feedback(task, context)
        ask = self._code_request(task, project, "code", context)
        last_try, repairs = self._last_try(task, base, files), set()
        if last_try:
            _, tried = self._coding_context(task, last_try["revision"], project, coding,
                                            hint="\n" + "\n".join(last_try["contents"]), rules=[REPAIR_RULE, *rules])
            self._add_feedback(task, tried, last_try["id"])
            tried.need(last_try["contents"])
            repair = self._code_request(task, project, "code", tried)

        def request_for(route):
            # A model can only repair what it sees. If the last try is too long for it, it starts again.
            if not last_try or not tried.shows(last_try["contents"], self._room(task, route)):
                return ask(route)
            repairs.add(route.key)
            return repair(route)
        failed = self._failed_models(task)
        last = {route.key for route in self.router.routes if model_name(route.model) in failed}
        answer = self.dispatch(task, request_for, excluded, last=last)
        if not answer:
            return False
        route, attempt, output = answer
        if failed and route.key not in last:
            with transaction(self.db):
                event(self.db, task["project"], "TAKEN_OVER", task=task["id"], provider=route.key, attempt=attempt)
        status, result = self._check_answer(task, project, coding, base, files, output,
                                            last_try if route.key in repairs else None)
        with transaction(self.db):
            self._keep_check(attempt, output, result)
            if status != "CHECKED":
                self._reject(task, route, attempt, status=status, reason=result["status"],
                             limit=coding.tries, statuses=WRONG_CHANGE)
            else:
                self.transition(task, "QUEUED", attempt_status=status, reason="check_passed",
                                provider=route.key, attempt=attempt, revision=result["revision"])
        return True

    def _last_try(self, task, base, files):
        """The newest change of this task that was turned down and had a test, if it still fits on base, or None."""
        rows = self.db.execute(
            """SELECT attempts.id, checks.revision, checks.output FROM attempts JOIN checks ON checks.attempt=attempts.id
               WHERE task=? AND attempts.status IN ('CHECK_FAILED','REVIEW_REJECTED') AND checks.revision IS NOT NULL
               ORDER BY attempts.id DESC""", (task["id"],)).fetchall()
        # One without any test must not replace one that got further.
        row = next((row for row in rows if not NO_TESTS.search(row["output"])), rows[0] if rows else None)
        try:
            if not row or self.repo.head(row["revision"] + "^") != base:
                return None
        except subprocess.CalledProcessError:
            return None  # Git removes commits that nothing points to after some weeks.
        tried = self.repo.files(row["revision"])
        changed = [path for path in tried if tried[path] != files.get(path)]
        return {**row, "contents": dict(self.repo.read(tried, changed))}

    def _check_answer(self, task, project, coding, base, files, output, last_try=None):
        """Build a commit from an answer and run the check on it. Return the attempt's status and its check.

        The commit is always one change on base, also if the answer repairs an earlier try.
        """
        # Workers may correct tests that they added themselves, but not the operator's.
        protected = () if coding.edit_tests else self.repo.files(project["base"])
        result = dict.fromkeys(("revision", "status", "exit_code", "seconds", "output", "manifest_hash"))
        try:
            start = self.repo.files(last_try["revision"]) if last_try else files
            contents = apply_changes(
                parse_answer(output), start, lambda path: next(self.repo.read(start, [path]))[1],
                allowed=coding.allowed, protected=protected)
            if last_try:
                paths = [path for path in {**last_try["contents"], **contents} if path in files]
                contents = on_top_of(last_try["contents"], contents, dict(self.repo.read(files, paths)))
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
            if pending(self.db, task["project"]):
                raise ValueError("A new plan is being made. Wait for it, or keep the old plan first")
            if self._candidate(task):
                raise ValueError("This task already has a change that passed its check")
            base = self._newest(project)
            with transaction(self.db):
                self.db.execute("INSERT OR REPLACE INTO handoffs VALUES(?,?)", (tid, base))
                self.transition(task, "MANUAL", update_attempt=False)
        _, context = self._coding_context(task, base, project, coding,
                                          rules=[*coding.rules(), *goal.as_rule(self.db, project["id"])])
        self._add_feedback(task, context)
        notes = ""
        rejected = self.rejected(tid)
        if rejected:
            described = failures.describe(rejected[-1])
            notes = (f"Why the last answer was refused:\n{described['explanation']}\n\n"
                     f"Hint for the repair:\n{described['hint']}")
        return prompt(task["objective"], context, notes)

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
            attempt = self._claim(task, route, "code")
            self._keep_check(attempt, output, result)
            passed = status == "CHECKED"
            self.transition(task, "QUEUED" if passed else "MANUAL", attempt_status=status, provider=route, attempt=attempt,
                            reason="check_passed" if passed else result["status"], revision=result["revision"])
        if passed:
            return None
        output = result["output"].decode(errors="replace")
        described = failures.describe({"status": status, "result": result["status"], "output": output})
        detail = f"Why this answer was refused:\n{described['explanation']}\n\nHint for the repair:\n{described['hint']}"
        if output.strip():
            detail += "\n\nCheck output:\n" + output[-FAILURE_OUTPUT_CHARACTERS:]
        return detail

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
            attempt = self._claim(task, PERSON, "review")
            self.db.execute("INSERT INTO reviews VALUES(?,?,?)", (attempt, candidate["id"], json.dumps(
                {"verdict": "approve", "problems": [], "summary": "Approved by the person in charge"})))
            self.transition(task, "QUEUED", attempt_status="REVIEWED", reason="review_approved", provider=PERSON,
                            attempt=attempt, revision=revision)

    def _add_feedback(self, task, context, shown=None):
        """Show the next worker the last wrong answers, newest first, also after a restart.

        shown is the attempt whose files the worker sees anyway. From there on, only the problems are of use.
        Its own problem comes first, because that is the one to repair.
        """
        rows = self.db.execute(
            """SELECT attempts.id, checks.status, checks.output, provider_drafts.body, reviews.review FROM attempts
               JOIN checks ON checks.attempt=attempts.id JOIN provider_drafts ON provider_drafts.attempt=attempts.id
               LEFT JOIN reviews ON reviews.candidate=attempts.id
               WHERE attempts.task=? AND attempts.status IN ('INVALID_CHANGE','CHECK_FAILED','REVIEW_REJECTED','CONFLICT')
               ORDER BY attempts.id=? DESC, attempts.id DESC LIMIT ?""", (task["id"], shown, STUCK_AFTER)).fetchall()
        for row in rows:
            advice = ADD_A_TEST if NO_TESTS.search(row["output"]) else CHECK_RESULTS.get(row["status"], "")
            problem = as_feedback(json.loads(row["review"])) if row["status"] == "passed" else \
                f"Result: {row['status']}. {advice}Details, or the end of the check's output:\n" \
                + row["output"].decode(errors="replace")
            context.reject(problem, None if shown and row["id"] <= shown else row["body"].decode(errors="replace"))

    def rejected(self, tid):
        """What happened to each turned-down answer of a task, for the person who has to step in."""
        marks = ",".join("?" * len(REJECTED_ATTEMPTS))
        rows = self.db.execute(
            f"""SELECT attempts.id AS attempt, attempts.status, attempts.provider, attempts.fence,
                       checks.status AS result, checks.revision, checks.output, review, provider_drafts.body AS draft
                FROM attempts LEFT JOIN checks ON checks.attempt=attempts.id
                LEFT JOIN reviews ON reviews.candidate=attempts.id
                LEFT JOIN provider_drafts ON provider_drafts.attempt=attempts.id
                WHERE attempts.task=? AND attempts.status IN ({marks}) ORDER BY attempts.id""",
            (tid, *REJECTED_ATTEMPTS))
        found = []
        for row in rows:
            item = {key: row[key] for key in ("status", "provider", "result", "revision")}
            output = row["output"] if row["output"] is not None else row["draft"]
            output = (output or b"").decode(errors="replace")
            item["output"] = without_secrets(output[-FAILURE_OUTPUT_CHARACTERS:])[-FAILURE_OUTPUT_CHARACTERS:]
            item["review"] = json.loads(row["review"]) if row["review"] else None
            if row["status"] in ("INVALID_PROPOSAL", "INVALID_DECISION", "INVALID_REVIEW", "INVALID_CHECK"):
                item["reason"] = self._rejection_reason(tid, row["attempt"])
            found.append(item)
        return found

    def _rejection_reason(self, tid, attempt):
        """The safe parse-error code of a turned-down planning, review or goal answer, from its event."""
        for (payload,) in self.db.execute(
                "SELECT payload FROM events WHERE type IN ('QUEUED','NEEDS_REVIEW') AND payload LIKE ? ORDER BY seq DESC",
                (f'%"task": {tid},%',)):
            try:
                found = json.loads(payload)
            except (TypeError, ValueError):
                continue
            if found.get("attempt") == attempt and found.get("reason"):
                return found["reason"]
        return None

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
            rules=review_rules([*coding.rules(), *goal.recipe(self.db, task["project"])], candidate["output"], diff))
        # A model tends to miss its own mistakes, also when another provider runs it.
        author = model_name(candidate["provider"].split("/", 2)[2])
        barred = {route.key for route in self.router.routes if model_name(route.model) == author}
        # Whose review was unreadable, such as cut off, gets the next try only if no other can take it.
        last = {row[0] for row in self.db.execute(
            "SELECT provider FROM attempts WHERE task=? AND status='INVALID_REVIEW'", (task["id"],))}
        answer = self.dispatch(task, self._code_request(task, project, "review", context), excluded, barred, last)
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
        if coding:
            self._require_reviewer(coding)
        excluded = set()
        if coding and coding.consensus:
            self._consult(task, project, coding, excluded)
            return
        while answer := self.dispatch(task, self._plan_request(task, project, coding), excluded):
            route, attempt, output = answer
            proposal = self._read_proposal(task, route, attempt, output, excluded)
            if proposal:
                self._accept_proposal(task, coding, route.key, proposal, attempt)
            if task["state"] in ("ACCEPTED", "NEEDS_REVIEW"):
                return

    def _plan_request(self, task, project, coding, material=()):
        context = None
        if coding:
            context = Context(self.repo, self.repo.files(self._newest(project)), goal=project["goal"],
                              task=project["goal"], check=shlex.join(coding.check), rules=[
                                  *CODE_PLAN_RULES, *coding.rules(), *([HINT + task["hint"]] if task["hint"] else []),
                                  *goal.as_rule(self.db, project["id"], planner=True), *remaining(self, task), *material])

        def request_for(route):
            objective = task["objective"]
            if task["hint"] and not coding:
                objective += "\n\n" + HINT + task["hint"]
            room = route.context_bytes - len(objective.encode()) - 2
            return Request(objective, project["privacy"], "plan", context.text(room) if context else "")
        return request_for

    def _read_proposal(self, task, route, attempt, output, excluded, *, status="INVALID_PROPOSAL",
                       limit=MAX_REJECTED_PROPOSALS):
        try:
            return parse_proposal(output, version=1)
        except ProposalError as error:
            excluded.add(route.key)
            with transaction(self.db):
                self._keep_draft(attempt, output)
                self._reject(task, route, attempt, limit=limit, status=status, reason=str(error))

    def _accept_proposal(self, task, coding, supervisor, proposal, attempt=None):
        """The plan, its tasks and their events are accepted together or not at all."""
        if coding and next_version(self.db, task["project"]) == 1:
            proposal = as_one_task(proposal, self.project(task["project"])["goal"])
        with transaction(self.db):
            self.db.execute("INSERT INTO plans VALUES(?,?,?,?,?)",
                            (task["project"], next_version(self.db, task["project"]), task["id"], supervisor, json.dumps(proposal)))
            self.transition(task, "ACCEPTED", update_attempt=attempt is not None, provider=supervisor, attempt=attempt)
            replaced = replace_open_tasks(self, task["project"])
            self._accept_plan(task["project"], [
                (t["objective"], t["acceptance"] if coding else t["objective"] + "\n", waits_for)
                for t, waits_for in zip(proposal["tasks"], needs(proposal))], supervisor, replaced)

    def proposals(self, tid):
        """(route, proposal) for each model that proposed a plan since the last new tries, oldest first."""
        return [(row["provider"], json.loads(row["body"])) for row in self.db.execute(
            """SELECT provider, body FROM attempts JOIN provider_drafts ON provider_drafts.attempt=attempts.id
               WHERE task=? AND status='PROPOSED' AND id>(SELECT tries_after FROM tasks WHERE id=attempts.task)
               ORDER BY id""", (tid,))]

    def _consult(self, task, project, coding, excluded):
        """Let different models propose a plan each, and then one of them, or better another one, decide.

        Every proposal is stored when it arrives, so a restart or a wait does not ask for it again. Models that
        are not available are left out: this never needs more than one model, and never waits for long.
        """
        ask = self._plan_request(task, project, coding)
        while task["state"] not in ("ACCEPTED", "NEEDS_REVIEW"):
            proposals = self.proposals(task["id"])
            planners = self._more_planners(task, ask, proposals, excluded)
            if proposals and not planners:
                if not self._decide(task, project, coding, proposals, excluded):
                    return
                continue
            # Without anybody to ask, this parks the task and notes the reasons.
            barred = {route.key for route in self.router.routes} - planners if planners else ()
            answer = self.dispatch(task, ask, excluded, barred)
            if not answer:
                if not planners or self._is_paused(task) or planners == self._more_planners(task, ask, proposals, excluded):
                    return
                continue  # One of them turned out to be away for long. Go on without it.
            route, attempt, output = answer
            # Wrong answers stop the planning only if there is no right one.
            limit = MAX_REJECTED_PROPOSALS + len(self.router.routes) * bool(proposals)
            if self._read_proposal(task, route, attempt, output, excluded, limit=limit):
                with transaction(self.db):
                    self._keep_draft(attempt, output)
                    self.transition(task, "QUEUED", attempt_status="PROPOSED", reason="plan_proposed",
                                    provider=route.key, attempt=attempt)

    def _is_paused(self, task):
        return self.project(task["project"])["paused"]

    def _within_reach(self, request_for, excluded):
        """The routes that can answer now or soon. One that failed in this run counts only while it takes a break."""
        now = self.router.clock()
        resting = {row[0] for row in self.db.execute("SELECT route FROM provider_state WHERE cooldown_until>?", (now,))}
        return [route for route in self.router.routes if (route.key not in excluded or route.key in resting)
                and self.router.reachable(route, request_for(route))]

    def _more_planners(self, task, ask, proposals, excluded):
        """The routes of models that should still propose. From the third on, one is kept back to decide."""
        asked = {model_name(route.split("/", 2)[2]) for route, _ in proposals}
        if proposals:  # A model that answered in a wrong format is not worth another try then.
            asked |= {model_name(row[0].split("/", 2)[2]) for row in self.db.execute(
                "SELECT provider FROM attempts WHERE task=? AND status='INVALID_PROPOSAL'", (task["id"],))}
        open_ = [route for route in self._within_reach(ask, excluded) if model_name(route.model) not in asked]
        if len(proposals) >= MAX_PROPOSALS or len(proposals) > 1 and len({model_name(route.model) for route in open_}) < 2:
            return set()
        return {route.key for route in open_}

    def _decide(self, task, project, coding, proposals, excluded):
        """Have one model write the final plan. Return False if that has to wait.

        A model that proposed nothing is preferred. If there is nobody to decide, the first proposal is the
        plan, which is what the project would have had without asking several.
        """
        decide = self._plan_request(task, project, coding, [without_secrets(as_material([plan for _, plan in proposals]))])
        if len(proposals) < 2 or self._count(task, ("INVALID_DECISION",)) >= MAX_INVALID_DECISIONS \
                or not self._within_reach(decide, excluded):
            self._accept_proposal(task, coding, *proposals[0])
            return True
        authors = {model_name(route.split("/", 2)[2]) for route, _ in proposals}
        last = {route.key for route in self.router.routes if model_name(route.model) in authors}
        answer = self.dispatch(task, decide, excluded, last=last)
        if not answer:
            return not self._is_paused(task) and not self._within_reach(decide, excluded)
        route, attempt, output = answer
        plan = self._read_proposal(task, route, attempt, output, excluded, status="INVALID_DECISION",
                                   limit=MAX_INVALID_DECISIONS + 1)
        if plan:
            self._accept_proposal(task, coding, route.key, plan, attempt)
        return True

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
        if not project["paused"] and goal.due(self, project, coding):
            goal.compare(self, project, coding)
            if not pending(self.db, pid) and not any(task["state"] != "COMMITTED" for task in tasks()):
                return
        if planning := pending(self.db, pid):
            task = dict(planning)
            self.requeue_interrupted(task)
            if project["paused"] or task["state"] == "NEEDS_REVIEW":
                return
            if not goal.understand(self, project, coding):
                return
            try:
                self.supervise(task, project, coding)
            except StaleTask:
                if not self._taken_by_person(task):
                    raise  # Otherwise the person kept the old plan meanwhile.
            if pending(self.db, pid):
                return
            if single_step:
                return True
        if not self.repo.git("for-each-ref", ref) and not self.db.execute(
                "SELECT 1 FROM checkpoints JOIN tasks ON tasks.id=task WHERE project=?", (pid,)).fetchone():
            self.repo.advance(ref, "0" * len(project["base"]), project["base"])
        self._project_head(project)
        if project["paused"]:
            return

        def next_tasks(room):
            if self.project(pid)["paused"] or pending(self.db, pid) or single_step and any(
                    task["state"] == "COMMITTED" for task in started):
                return []
            held = {task["id"]: task["fence"] for task in started}
            current = tasks()
            open_ = {task["id"] for task in current if task["state"] != "COMMITTED"}
            waiting = {row["task"] for row in self.db.execute("SELECT * FROM dependencies")
                       if row["needs"] in open_}
            ready = [task for task in current
                     if task["state"] in ("QUEUED", "RETRY_WAIT", "BLOCKED") and task["id"] not in waiting
                     # A task that a person changed meanwhile may start again.
                     and task["fence"] > held.get(task["id"], -1)][:room]
            started.extend(ready)
            return ready

        if parallel == 1 or not coding:  # Text projects have no check to repeat after a merge.
            while ready := next_tasks(1):
                self.run_task(ready[0], project, coding)
        else:
            run_all(next_tasks, self._worker(project, coding), limit=parallel, stop=self.traffic.stop)
        self._project_head(project)
        if (planning := pending(self.db, pid)) and planning["state"] == "QUEUED" and not self.project(pid)["paused"]:
            return True if single_step else self.run(pid, parallel=parallel)
        project = self.project(pid)
        if not project["paused"] and goal.due(self, project, coding):
            return True if single_step else self.run(pid, parallel=parallel)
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
