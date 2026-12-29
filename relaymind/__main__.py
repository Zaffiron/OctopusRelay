import argparse
import json
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

from . import sandbox
from .cloud_config import load_cloud_routes
from .controller import Coding, controller
from .providers import CLASSIFICATIONS
from .repository import Repository
from .simulation import simulated_routes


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


def check(args):
    """Run the operator's command on a commit in the sandbox. Touches no project state."""
    repo = Repository(args.repo)
    revision = repo.head(args.revision)
    limits = sandbox.Limits(seconds=args.timeout, memory_bytes=args.memory * sandbox.MIB)
    outcome = sandbox.run(repo, revision, shlex.split(args.shell_words), limits=limits,
                          read_only=args.read_only)
    # JSON escapes control characters, so untrusted output cannot drive the terminal.
    print(json.dumps({"revision": revision, **vars(outcome),
                      "output": outcome.output.decode(errors="replace")}, indent=2))
    raise SystemExit(0 if outcome.status == "passed" else 1)


def main():
    parser = argparse.ArgumentParser(description="RelayMind local controller")
    parser.add_argument("--repo", default=".")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("goal")
    plan.add_argument("--step", action="append", default=[],
                      help="set the tasks yourself; without steps, an AI supervisor plans a zero-cost project")
    plan.add_argument("--routing", choices=("offline", "zero-cost"), default="offline")
    plan.add_argument("--privacy", choices=CLASSIFICATIONS, default="private")
    plan.add_argument("--check", metavar="COMMAND",
                      help="let workers change files, and accept a change when this command passes in the sandbox")
    plan.add_argument("--allow", action="append", default=[], metavar="PATH",
                      help="with --check, only this folder or file may change")
    plan.add_argument("--edit-tests", action="store_true",
                      help="with --check, existing tests and test settings may change too")
    plan.add_argument("--no-review", action="store_true",
                      help="with --check, accept changes without the approval of a second model")
    plan.add_argument("--read-only", action="append", default=[], metavar="PATH",
                      help="with --check, also show this path to the command")
    for name in ("run", "pause", "resume", "status", "events"):
        command = commands.add_parser(name)
        command.add_argument("project", type=int)
        if name in ("run", "resume"):
            command.add_argument("--wait-for-quota", action="store_true",
                                 help="stay in the foreground and retry at known quota resets")
            command.add_argument("--parallel", type=int, choices=range(1, 9), default=2, metavar="N",
                                 help="work on up to N independent tasks at a time, 1 to 8 (default 2)")
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--simulate-providers", action="store_true",
                              help="enable two local provider simulators for zero-cost projects")
            mode.add_argument("--provider-config", metavar="PATH",
                              help="load reviewed cloud routes from a local JSON file")
    commands.add_parser("list")
    checking = commands.add_parser("check", help="run a command on a copy of a commit, in a sandbox")
    checking.add_argument("shell_words", metavar="command",
                          help="one quoted argument, such as 'python3 -m unittest'. No shell reads it")
    checking.add_argument("--revision", default="HEAD")
    checking.add_argument("--timeout", type=int, default=sandbox.Limits.seconds, metavar="SECONDS")
    checking.add_argument("--memory", type=int, default=sandbox.Limits.memory_bytes // sandbox.MIB,
                          metavar="MIB")
    checking.add_argument("--read-only", action="append", default=[], metavar="PATH",
                          help="also show this path to the command, for example a virtual environment")
    args = parser.parse_args()
    try:
        if args.command == "check":
            check(args)
        if args.command in ("run", "resume"):
            if args.provider_config:
                routes = load_cloud_routes(args.provider_config)
            else:
                routes = simulated_routes() if args.simulate_providers else ()
            run_project(args.repo, args.project, routes, resume=args.command == "resume",
                        wait_for_quota=args.wait_for_quota, parallel=args.parallel)
        with controller(args.repo) as app:
            if args.command == "list":
                rows = app.db.execute("SELECT * FROM projects ORDER BY id")
                print(json.dumps([dict(row) for row in rows], indent=2))
                return
            if args.command == "plan":
                if args.check is None and (args.allow or args.edit_tests or args.no_review or args.read_only):
                    raise ValueError("--allow, --edit-tests, --no-review and --read-only need --check")
                coding = None if args.check is None else Coding(
                    shlex.split(args.check), [str(Path(path).absolute()) for path in args.read_only],
                    [str(PurePosixPath(path)) for path in args.allow], args.edit_tests,
                    not args.no_review)
                pid = app.plan(args.goal, args.step, policy=args.routing, privacy=args.privacy, coding=coding,
                               supervise=args.routing == "zero-cost" and not args.step)
            else:
                pid = args.project
                app.project(pid)
            if args.command == "events":
                for row in app.db.execute("SELECT * FROM events WHERE project=? ORDER BY seq", (pid,)):
                    print(json.dumps({**row, "payload": json.loads(row["payload"])}))
                return
            if args.command == "pause":
                app.pause(pid, True)
            tasks = app.db.execute(
                """SELECT id,kind,objective,state,fence,retry_at,revision,evidence FROM tasks
                   LEFT JOIN checkpoints ON tasks.id=checkpoints.task WHERE project=? ORDER BY id""",
                (pid,),
            )
            result = [dict(row) for row in tasks]
            for task in result:
                task["needs"] = [row[0] for row in app.db.execute(
                    "SELECT needs FROM dependencies WHERE task=? ORDER BY needs", (task["id"],))]
                if task["state"] == "NEEDS_REVIEW":
                    task["rejected"] = app.rejected(task["id"])
            accepted = app.db.execute(
                "SELECT version,supervisor,proposal FROM plans WHERE project=? ORDER BY version DESC", (pid,)
            ).fetchone()
            supervised = {"plan": {**accepted, "proposal": json.loads(accepted["proposal"])}} if accepted else {}
            stored = app.project(pid)
            coding = json.loads(stored["coding"]) if stored["coding"] else None
            print(json.dumps({**stored, **supervised, "coding": coding, "tasks": result}, indent=2))
            if args.command in ("run", "resume") and args.wait_for_quota and any(
                task["state"] == "BLOCKED" for task in result
            ):
                print("No eligible route with a known retry time. See project events for route decisions.",
                      file=sys.stderr)
            if args.command in ("run", "resume") and any(t["state"] == "NEEDS_REVIEW" for t in result):
                raise SystemExit(1)
    except KeyboardInterrupt:
        print("Run interrupted. Use run to continue from persisted state.", file=sys.stderr)
        raise SystemExit(130) from None
    except subprocess.CalledProcessError as error:
        parser.error(error.stderr.decode(errors="replace").strip() or "Git operation failed")
    except (ValueError, sqlite3.Error, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
