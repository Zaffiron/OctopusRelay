"""Run several tasks of one project at the same time, in threads of the process that holds the lease."""

import threading
from queue import SimpleQueue


class Traffic:
    """What the workers of one controller share: the turn to merge, and news that a route is free again."""

    def __init__(self):
        self.merging = threading.Lock()
        self._changed = threading.Condition()
        self._count = 0
        self._stopped = False

    def seen(self):
        """Read this before looking for a free route, so that wait() cannot miss one freed meanwhile."""
        with self._changed:
            return self._count

    def announce(self):
        with self._changed:
            self._count += 1
            self._changed.notify_all()

    def wait(self, seen):
        with self._changed:
            self._changed.wait_for(lambda: self._stopped or self._count != seen)
            if self._stopped:
                raise RuntimeError("The run was stopped")

    def stop(self):
        with self._changed:
            self._stopped = True
            self._changed.notify_all()


def run_all(next_tasks, work, *, limit, stop):
    """Call work(task) for each task that next_tasks() offers, at most limit at a time.

    next_tasks(room) is asked again whenever a task ends. After an error nothing new starts. Tasks that
    are running may finish, except that stop() ends their waits, because what they wait for may be what
    failed. Then the first error is raised. An interrupt does not wait: the threads are daemons, and
    fenced state makes it safe to end the process under them.
    """
    ended, running, failure = SimpleQueue(), 0, None

    def run(task):
        error = None
        try:
            work(task)
        except BaseException as caught:
            error = caught
        ended.put(error)

    try:
        while True:
            for task in [] if failure else next_tasks(limit - running):
                threading.Thread(target=run, args=(task,), daemon=True).start()
                running += 1
            if not running:
                break
            error = ended.get()
            running -= 1
            if error and not failure:
                failure = error
                stop()
    except BaseException:
        stop()
        raise
    if failure:
        raise failure
