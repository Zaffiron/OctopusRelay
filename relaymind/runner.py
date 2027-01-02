"""Run a project batch by batch, for the command line and the dashboard."""

import sys
import time

from .controller import controller


def run_project(directory, pid, routes, *, resume=False, wait_for_quota=False, parallel=1,
                clock=time.time, sleep=time.sleep):
    """Run one batch at a time and release the repository lease before waiting."""
    waiting_until = None
    while True:
        with controller(directory, routes=routes) as app:
            if resume:
                app.pause(pid, False)
                resume = False

            if waiting_until is not None:
                if app.project(pid)["paused"]:
                    return
                retry_at = app.retry_at(pid)
            else:
                retry_at = None
            now = clock()
            if retry_at is None or retry_at <= now:
                if app.run(pid, single_step=True, parallel=parallel):
                    waiting_until = None
                    continue
                if app.auto_retry(pid):
                    waiting_until = None
                    continue
                if not wait_for_quota or app.project(pid)["paused"]:
                    return
                retry_at = app.retry_at(pid)
                if retry_at is None:
                    return
                now = clock()

        if retry_at != waiting_until:
            print(f"Waiting for quota. Next retry at Unix time {retry_at:.3f}.",
                  file=sys.stderr, flush=True)
        waiting_until = retry_at
        # Poll for a pause or an updated deadline without holding the lease.
        sleep(max(0, min(1, retry_at - now)))
