"""Compare the models: each gets the same exercises, one request for each, and the answers are checked here.

A comparison is stored as a project of its own kind, so quotas, privacy rules, waiting, pausing and
restarts work as in any other. It keeps its own copy of every exercise with its hidden tests, so an
update of this program in the middle of it cannot mix two revisions of them. Its code lives in a throwaway repository and never touches the person's.
"""

import hashlib
import json
from contextlib import contextmanager
from dataclasses import asdict
from statistics import median
from tempfile import TemporaryDirectory

from . import sandbox
from .changes import ChangeError, apply_changes, parse_answer
from .context import Context
from .exercises import EXERCISES, HIDDEN_TEST, Exercise
from .providers import Request, policy_rejection
from .repository import Repository
from .review import ReviewError, parse_review, review_rules
from .store import event, transaction

POLICY = "benchmark"
CHECK = ["python3", "-m", "unittest"]
PROTECTED_RULE = "Tests that existed before may not be changed."
LIMITS = sandbox.Limits(seconds=30)


def start(app):
    """Store a new comparison of every route that may answer now. Return its project."""
    now = app.router.clock()
    kinds = {route.key: [kind for kind in ("code", "review") if policy_rejection(route, Request("", "open", kind), now) is None]
             for route in app.router.routes}
    routes = [key for key, able in kinds.items() if able]
    if not routes:
        raise ValueError("No AI service is ready to be compared")
    with transaction(app.db):
        # An older one that is not finished would go on spending quota.
        app.db.execute("UPDATE projects SET paused=1 WHERE policy=?", (POLICY,))
        pid = app.db.execute("INSERT INTO projects(goal,base,policy,privacy) VALUES('Compare the AI models',?,?,'open')",
                             (app.repo.head("HEAD"), POLICY)).lastrowid
        # Exercise by exercise, so that the services take turns.
        app.db.executemany(
            "INSERT INTO tasks(project,objective,acceptance,kind) VALUES(?,?,?,'exercise')",
            [(pid, exercise.task, json.dumps({"exercise": asdict(exercise), "route": route}))
             for exercise in EXERCISES.values() for route in routes if exercise.kind in kinds[route]])
        event(app.db, pid, "COMPARISON_STARTED", routes=routes)
    return pid


@contextmanager
def scratch(*versions):
    """Yield a throwaway repository and a commit for each {path: text}, each on top of the one before."""
    with TemporaryDirectory(prefix="relaymind-") as folder:
        Repository.init(folder)
        repo = Repository(folder)
        commits = [repo.git("commit-tree", repo.git("mktree", data=b""), "-m", "Empty")]
        for files in versions:
            commits.append(_commit(repo, commits[-1], {path: text.encode() for path, text in files.items()}))
        yield repo, *commits[1:]


def _commit(repo, base, contents):
    return repo.commit(base, {"id": 0, "objective": "Exercise"}, contents)[0]


def run_exercise(app, task, project):
    wanted = json.loads(task["acceptance"])
    if isinstance(wanted["exercise"], str):  # Only the name: from before the exercises were kept.
        raise ValueError("This comparison was started with an older version, and its exercises may have changed since. "
                         "Compare again")
    exercise = Exercise(**wanted["exercise"])
    barred = {route.key for route in app.router.routes} - {wanted["route"]}
    with scratch(exercise.files, *([exercise.change] if exercise.verdict else [])) as (repo, *commits):
        # Find out before spending a request whether the sandbox works here at all.
        shown = sandbox.run(repo, commits[-1], CHECK if exercise.verdict else ["true"], limits=LIMITS)
        rules, names = [PROTECTED_RULE], ""
        if exercise.verdict:
            names = "\n" + "\n".join(exercise.change)
            rules = review_rules(rules, shown.output, repo.diff(*commits, sorted(exercise.change)))
        files = repo.files(commits[-1])
        context = Context(repo, files, goal=exercise.title.partition(":")[0], task=exercise.task + names,
                          check=" ".join(CHECK), rules=rules)

        def request_for(route):
            room = route.context_bytes - len(exercise.task.encode()) - 2
            return Request(exercise.task, "open", exercise.kind, context.text(room))

        answer = app.dispatch(task, request_for, set(), barred)
        if not answer:
            return
        route, attempt, output = answer
        judge = _judge_review if exercise.verdict else _judge_change
        solved, result = judge(exercise, repo, commits[-1], files, output)
    with transaction(app.db):
        app._keep_check(attempt, output, {**dict.fromkeys(("revision", "exit_code", "seconds", "manifest_hash")),
                                          "output": b"", **result})
        app.transition(task, "ACCEPTED", attempt_status="SOLVED" if solved else "UNSOLVED", reason=result["status"],
                       provider=route.key, attempt=attempt)


def _judge_change(exercise, repo, base, files, output):
    try:
        contents = apply_changes(parse_answer(output), files, lambda path: next(repo.read(files, [path]))[1],
                                 protected=files)
    except ChangeError as error:
        return False, {"status": str(error)}
    # The hidden tests win over a file of the same name.
    contents[HIDDEN_TEST] = exercise.hidden.encode()
    outcome = sandbox.run(repo, _commit(repo, base, contents), CHECK, limits=LIMITS)
    return outcome.status == "passed", {"status": outcome.status, "exit_code": outcome.exit_code,
                                        "seconds": outcome.seconds, "output": outcome.output}


def _judge_review(exercise, repo, base, files, output):
    try:
        verdict = parse_review(output)["verdict"]
    except ReviewError as error:
        return False, {"status": str(error)}
    if verdict == exercise.verdict:
        return True, {"status": "right_verdict"}
    return False, {"status": "missed_fault" if verdict == "approve" else "false_alarm"}


def latest(app):
    """The newest comparison with a row for each route, or None."""
    project = app.db.execute("SELECT * FROM projects WHERE policy=? ORDER BY id DESC LIMIT 1", (POLICY,)).fetchone()
    if not project:
        return None
    routes, pinned = {}, {}
    # A route can fail several times before it answers. The last attempt is the one that counts.
    for row in app.db.execute(
            """SELECT tasks.*, attempts.status, checks.status AS result,
                      (SELECT settled_at - reserved_at FROM quota_charges WHERE attempt=attempts.id AND dimension='requests') AS seconds,
                      -- Without an answer, the ledger holds the estimate and not what was used.
                      (SELECT used FROM quota_charges WHERE attempt=attempts.id AND dimension='tokens' AND length(body)>0) AS tokens
               FROM tasks LEFT JOIN attempts ON attempts.task=tasks.id AND attempts.fence=tasks.fence
               LEFT JOIN checks ON checks.attempt=attempts.id
               LEFT JOIN provider_drafts ON provider_drafts.attempt=attempts.id WHERE project=? ORDER BY tasks.id""", (project["id"],)):
        wanted = json.loads(row["acceptance"])
        kept, done = wanted["exercise"], row["state"] == "ACCEPTED"
        if isinstance(kept, str):
            exercise = EXERCISES.get(kept)
        else:
            exercise = Exercise(**kept)
            pinned[exercise.name] = kept
        if exercise:
            routes.setdefault(wanted["route"], []).append({
                "title": exercise.title, "kind": exercise.kind, "state": row["state"], "retry_at": row["retry_at"],
                "solved": row["status"] == "SOLVED" if done else None, "result": row["result"] if done else None,
                "seconds": row["seconds"] if done else None, "tokens": row["tokens"] if done else None})
    started = app.db.execute("SELECT CAST(strftime('%s', min(created)) AS INTEGER) FROM events WHERE project=?", (project["id"],)).fetchone()[0]
    return {"id": project["id"], "paused": project["paused"], "started": started, "revision": _revision(pinned) if pinned else None, "routes": [
        {"route": route, "exercises": rows, "code": _score(rows, "code"), "review": _score(rows, "review"),
         "seconds": _middle(rows, "seconds"), "tokens": _middle(rows, "tokens")} for route, rows in routes.items()]}


def _revision(exercises):
    """Names one state of the exercises and their tests. Results are only comparable if it is the same."""
    return hashlib.sha256(json.dumps(exercises, sort_keys=True).encode()).hexdigest()[:8]


def _score(rows, kind):
    rows = [row for row in rows if row["kind"] == kind]
    return {"solved": sum(row["solved"] is True for row in rows), "done": sum(row["solved"] is not None for row in rows),
            "all": len(rows)}


def _middle(rows, name):
    values = [row[name] for row in rows if row[name] is not None]
    return median(values) if values else None


def record(app):
    """What each route did in the real projects of this repository: changes that passed their check, and accepted ones."""
    rows = app.db.execute(
        """SELECT provider, count(*) AS changes, sum(attempts.status NOT IN ('INVALID_CHANGE', 'CHECK_FAILED')) AS passed,
                  sum(attempts.status='COMMITTED') AS accepted
           FROM attempts JOIN checks ON checks.attempt=attempts.id JOIN tasks ON tasks.id=attempts.task
           WHERE tasks.kind IN ('work', 'removed') GROUP BY attempts.provider""")
    return {row["provider"]: {name: row[name] for name in ("changes", "passed", "accepted")} for row in rows}
