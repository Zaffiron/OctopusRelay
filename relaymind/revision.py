"""Change the plan of a project that is under way: by hand, task by task, or with a new plan by an AI.

Accepted work is never touched, and neither is a task that somebody is working on. A run that holds a task
which changes here finds out by the task's fence, drops it, and reads it again.
"""

from .context import without_secrets
from .goal import settle
from .providers import CREDENTIAL_MARKER
from .store import event, transaction

EDITABLE = ("QUEUED", "RETRY_WAIT", "BLOCKED", "NEEDS_REVIEW")
DONE = ("PREPARED", "COMMITTED")
MAX_TASK_BYTES = 4096
MAX_WISH_BYTES = 2000
MAX_OPEN_TASKS = 40
SHOWN_CHARACTERS = 300

REMAINING_RULE = """\
This goal had an earlier plan, and part of it is done. The files described here already contain the finished work.
Plan only what is still missing. Your plan replaces all open tasks of the earlier one, so write out again what is
still needed of them. Number your own tasks from 1, and do not list finished ones."""


def _text(value, name, limit, *, required=False):
    value = str(value or "").strip()
    if required and not value:
        raise ValueError(f"Say {name}")
    if len(value.encode()) > limit:
        raise ValueError(f"This is longer than {limit} bytes: {name}")
    if CREDENTIAL_MARKER.search(value):
        raise ValueError(f"This looks like it contains a secret: {name}")
    return value


def pending(db, pid):
    """The request for a plan that is not answered yet, or None."""
    return db.execute("SELECT * FROM tasks WHERE project=? AND kind='plan' AND state!='ACCEPTED'", (pid,)).fetchone()


def _project(app, pid):
    project = app.project(pid)
    if not project["coding"]:
        raise ValueError("This works only in projects that change code")
    if pending(app.db, pid):
        raise ValueError("A plan is being made. Wait for it, or keep the old plan first")
    return project


def _work(app, pid):
    return {row["id"]: row for row in app.db.execute("SELECT * FROM tasks WHERE project=? AND kind='work'", (pid,))}


def _editable(task):
    if task is None:
        raise ValueError("Unknown task")
    if task["state"] == "MANUAL":
        raise ValueError("You are doing one of these tasks in your own chat. Give it back first")
    if task["state"] in DONE:
        raise ValueError("The work of this task is already accepted. Add a new task instead")
    if task["state"] not in EDITABLE:
        raise ValueError("An AI service is working on this task right now. Pause the project or wait, then try again")
    return task


def _needs(app, pid):
    found = {}
    for row in app.db.execute("SELECT dependencies.* FROM dependencies JOIN tasks ON id=task WHERE project=? AND kind='work'", (pid,)):
        found.setdefault(row["task"], set()).add(row["needs"])
    return found


def _set_needs(app, tid, needs):
    app.db.execute("DELETE FROM dependencies WHERE task=?", (tid,))
    app.db.executemany("INSERT INTO dependencies VALUES(?,?)", [(tid, other) for other in sorted(needs)])


def _check_order(needs):
    """Refuse tasks that wait for each other, because none of them could ever start."""
    left = dict(needs)
    while left:
        free = [tid for tid, others in left.items() if not others & left.keys()]
        if not free:
            raise ValueError("These tasks would wait for each other, so none of them could start")
        for tid in free:
            del left[tid]


def _known(values, work):
    values = values or []
    if not isinstance(values, (list, tuple)) or not all(type(value) is int and value in work for value in values):
        raise ValueError("Unknown task")
    return set(values)


def _renew(app, tid):
    """Make every run that holds this task let go of it."""
    app.db.execute("UPDATE tasks SET fence=fence+1 WHERE id=?", (tid,))


def _drop_changes(app, tid):
    app.db.execute("UPDATE attempts SET status='DROPPED' WHERE task=? AND status='CHECKED'", (tid,))


def add_task(app, pid, objective, acceptance="", needs=(), before=()):
    """Add a task that starts after the tasks in needs. Those in before then wait for it. Return its id."""
    objective = _text(objective, "what should be done", MAX_TASK_BYTES, required=True)
    acceptance = _text(acceptance, "when it is done", MAX_TASK_BYTES)
    with transaction(app.db):
        _project(app, pid)
        work = _work(app, pid)
        if sum(task["state"] not in DONE for task in work.values()) >= MAX_OPEN_TASKS:
            raise ValueError(f"A project can have {MAX_OPEN_TASKS} open tasks. Finish or remove some first")
        needs, before = _known(needs, work), _known(before, work)
        tid = app.db.execute("INSERT INTO tasks(project,objective,acceptance) VALUES(?,?,?)",
                             (pid, objective, acceptance)).lastrowid
        order = _needs(app, pid)
        order[tid] = needs
        for other in before:
            _editable(work[other])
            order.setdefault(other, set()).add(tid)
        _check_order(order)
        settle(app.db, pid)
        for changed in (tid, *before):
            _set_needs(app, changed, order[changed])
        for other in before:
            _renew(app, other)
        event(app.db, pid, "TASK_ADDED", task=tid, objective=objective, acceptance=acceptance)
    return tid


def change_task(app, tid, objective=None, acceptance=None, needs=None):
    """Change an open task. What is None stays the same.

    With a new text it gets new tries, and a change that was made for the old text is dropped.
    """
    with transaction(app.db):
        task = _find(app, tid)
        pid = task["project"]
        _project(app, pid)
        _editable(task)
        objective = task["objective"] if objective is None else \
            _text(objective, "what should be done", MAX_TASK_BYTES, required=True)
        acceptance = task["acceptance"] if acceptance is None else _text(acceptance, "when it is done", MAX_TASK_BYTES)
        order = _needs(app, pid)
        needs = order.get(tid, set()) if needs is None else _known(needs, _work(app, pid))
        new_text = (objective, acceptance.strip()) != (task["objective"], task["acceptance"].strip())
        if not new_text and needs == order.get(tid, set()):
            return pid
        order[tid] = needs
        _check_order(order)
        _set_needs(app, tid, needs)
        _renew(app, tid)
        if new_text:
            _drop_changes(app, tid)
            app.db.execute(
                """UPDATE tasks SET objective=?, acceptance=?, hint='', auto_tries=0, state='QUEUED', retry_at=NULL,
                          tries_after=(SELECT coalesce(max(id), 0) FROM attempts WHERE task=tasks.id) WHERE id=?""",
                (objective, acceptance, tid))
        # Both texts, because the final comparison has to know what the person replaced, and the task keeps only the new one.
        event(app.db, pid, "TASK_CHANGED", task=tid, before=task["objective"], objective=objective,
              before_acceptance=task["acceptance"], acceptance=acceptance)
    return pid


def _find(app, tid):
    task = app.db.execute("SELECT * FROM tasks WHERE id=? AND kind='work'", (tid,)).fetchone()
    if not task:
        raise ValueError("Unknown task")
    return task


def _remove(app, tid):
    # Of another kind, so that nothing counts, shows or starts it any more. Its attempts stay on record.
    _renew(app, tid)
    _drop_changes(app, tid)
    app.db.execute("UPDATE tasks SET kind='removed', state='REMOVED', retry_at=NULL WHERE id=?", (tid,))


def remove_task(app, tid):
    """Take an open task out of the plan. Tasks that waited for it then wait for what it waited for."""
    with transaction(app.db):
        task = _find(app, tid)
        pid = task["project"]
        _project(app, pid)
        _editable(task)
        order, work = _needs(app, pid), _work(app, pid)
        if len(work) == 1:
            raise ValueError("This is the only task. Change it instead")
        own = order.pop(tid, set())
        for other, others in order.items():
            if tid in others:
                _set_needs(app, other, others - {tid} | own)
        _set_needs(app, tid, ())
        _remove(app, tid)
        event(app.db, pid, "TASK_REMOVED", task=tid, objective=task["objective"])
    return pid


def request_plan(app, pid, wish):
    """Ask for a new plan for everything that is not done. Until it is there, no other task starts."""
    wish = _text(wish, "what should be different", MAX_WISH_BYTES, required=True)
    with transaction(app.db):
        project = _project(app, pid)
        work = _work(app, pid)
        for task in work.values():
            if task["state"] == "MANUAL":
                _editable(task)
        settle(app.db, pid)
        # These would otherwise still wake up a run that waits for their quota.
        app.db.execute("UPDATE tasks SET state='QUEUED', retry_at=NULL, fence=fence+1 WHERE project=? AND kind='work' "
                       "AND state IN ('RETRY_WAIT', 'BLOCKED')", (pid,))
        tid = app.db.execute("INSERT INTO tasks(project,objective,acceptance,kind) VALUES(?,?,?,'plan')",
                             (pid, project["goal"], wish)).lastrowid
        event(app.db, pid, "PLAN_REQUESTED", version=next_version(app.db, pid), wish=wish)
    return tid


def keep_plan(app, pid):
    """Give up on a new plan that is not there yet, and go on with the old one.

    Without one, take the finished result as it is, although a check found something missing or is still open.
    """
    with transaction(app.db):
        task = pending(app.db, pid)
        if not task and settle(app.db, pid):
            event(app.db, pid, "GOAL_SETTLED")
            return
        if not task or not _work(app, pid):
            raise ValueError("No new plan is being made")
        if task["state"] not in EDITABLE:
            raise ValueError("An AI service is planning right now. Wait for its answer")
        _remove(app, task["id"])
        event(app.db, pid, "PLAN_KEPT")


def next_version(db, pid):
    return 1 + db.execute("SELECT count(*) FROM events WHERE project=? AND type='PLAN_ACCEPTED'", (pid,)).fetchone()[0]


def replace_open_tasks(app, pid):
    """Take all open tasks out, to make room for a new plan. Call this in the transaction that adds its tasks."""
    replaced = [tid for tid, task in _work(app, pid).items() if task["state"] not in DONE]
    for tid in replaced:
        _set_needs(app, tid, ())
        _remove(app, tid)
    return len(replaced)


def remaining(app, task):
    """What a planner has to know about the earlier plan, if there is one: what is done, what is open, and the wish."""
    done, open_ = [], []
    for tid, other in sorted(_work(app, task["project"]).items()):
        line = f"- {other['objective'][:SHOWN_CHARACTERS]}"
        if other["state"] in DONE:
            done.append(line)
            continue
        wrong = app.rejected(tid)
        if wrong:
            review = wrong[-1]["review"]
            said = review["summary"] if review and review["verdict"] == "reject" else (
                wrong[-1]["result"] or wrong[-1]["status"])
            line += f"\n  {len(wrong)} wrong answers so far. The last problem: {said[:SHOWN_CHARACTERS]}"
        open_.append(line)
    if not done and not open_:
        return []
    return [without_secrets("\n".join([
        REMAINING_RULE, "Finished:", *(done or ["- nothing"]), "Open tasks of the earlier plan:", *(open_ or ["- none"]),
        "This is wanted from the new plan: " + task["acceptance"]]))]
