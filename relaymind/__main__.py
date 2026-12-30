import argparse
import json
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path, PurePosixPath

from . import revision, sandbox
from .cloud_config import load_cloud_routes
from .dashboard import Dashboard, open_app, project_status, serve
from .controller import Coding, controller
from .providers import CLASSIFICATIONS
from .repository import Repository
from .runner import run_project
from .settings import Settings
from .simulation import simulated_routes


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
    plan.add_argument("--privacy", choices=CLASSIFICATIONS, default="private",
                      help="who may see the goal and files; open is public, also for services that may sell what they get")
    plan.add_argument("--check", metavar="COMMAND",
                      help="let workers change files, and accept a change when this command passes in the sandbox")
    plan.add_argument("--allow", action="append", default=[], metavar="PATH",
                      help="with --check, only this folder or file may change")
    plan.add_argument("--edit-tests", action="store_true",
                      help="with --check, existing tests and test settings may change too")
    plan.add_argument("--no-review", action="store_true",
                      help="with --check, accept changes without the approval of a second model")
    plan.add_argument("--consensus", action="store_true",
                      help="with --check, let several models propose a plan and one decide")
    plan.add_argument("--when-stuck", choices=("switch", "ask"), default="switch",
                      help="with --check, after two wrong changes let another model take over (switch, the default) "
                           "or stop for you (ask)")
    plan.add_argument("--read-only", action="append", default=[], metavar="PATH",
                      help="with --check, also show this path to the command")
    for name in ("run", "pause", "resume", "status", "events", "dashboard", "app"):
        command = commands.add_parser(name)
        if name in ("dashboard", "app"):
            command.add_argument("--port", type=int, default=8765, help="0 picks a free port (default 8765)")
        else:
            command.add_argument("project", type=int)
        if name in ("run", "resume"):
            command.add_argument("--wait-for-quota", action="store_true",
                                 help="stay in the foreground and retry at known quota resets")
        if name in ("run", "resume", "dashboard", "app"):
            command.add_argument("--parallel", type=int, choices=range(1, 9), default=2, metavar="N",
                                 help="work on up to N independent tasks at a time, 1 to 8 (default 2)")
        if name in ("run", "resume", "dashboard"):
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--simulate-providers", action="store_true",
                              help="enable two local provider simulators for zero-cost projects")
            mode.add_argument("--provider-config", metavar="PATH",
                              help="load reviewed cloud routes from a local JSON file")
    commands.add_parser("list")
    retry = commands.add_parser("retry", help="give a task that stopped with NEEDS_REVIEW new tries")
    retry.add_argument("task", type=int, help="the id of the task, as status shows it")
    retry.add_argument("--hint", default="", help="tell the AI models what to do differently")
    add = commands.add_parser("add", help="add a task to a project that changes code")
    add.add_argument("project", type=int)
    change = commands.add_parser("change", help="change a task that is not done. What you leave out stays the same")
    change.add_argument("task", type=int, help="the id of the task, as status shows it")
    for command in (add, change):
        command.add_argument("objective", nargs=None if command is add else "?")
        command.add_argument("--done-when", metavar="TEXT", help="how to tell that the task is done")
        command.add_argument("--after", type=int, nargs="*", metavar="TASK", help="ids of the tasks that it waits for")
    add.add_argument("--before", type=int, nargs="*", metavar="TASK", help="ids of the tasks that then wait for it")
    remove = commands.add_parser("remove", help="take a task that is not done out of the plan")
    remove.add_argument("task", type=int)
    replan = commands.add_parser("replan", help="have an AI make a new plan for all that is not done, with the next run")
    replan.add_argument("project", type=int)
    replan.add_argument("wish", help="what the new plan should do differently")
    keep = commands.add_parser("keep-plan", help="give up on a new plan that is not there yet, or take the finished result as it is")
    keep.add_argument("project", type=int)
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
        if args.command == "dashboard":
            settings = None if args.simulate_providers else Settings(services=args.provider_config)
            load_routes = settings.routes if settings else simulated_routes
            load_routes()  # Report a mistake now. Later changes are read as they come.
            with controller(args.repo, lease=False):
                pass  # The same for a wrong folder.
            server = Dashboard([Path(args.repo).resolve()], load_routes, settings=settings, port=args.port,
                               parallel=args.parallel)
            serve(server, f"Open {server.address}\nKeep the address to yourself. Press Ctrl-C to stop.")
            return
        if args.command == "app":
            open_app(Settings(), port=args.port, parallel=args.parallel)
            return
        # All of this works while another process runs the project.
        with controller(args.repo, lease=False) as app:
            if args.command == "list":
                rows = app.db.execute("SELECT * FROM projects ORDER BY id")
                print(json.dumps([dict(row) for row in rows], indent=2))
                return
            if args.command == "plan":
                if args.check is None and (args.allow or args.edit_tests or args.no_review or args.read_only
                                           or args.when_stuck != "switch" or args.consensus):
                    raise ValueError("--allow, --edit-tests, --no-review, --when-stuck, --consensus and --read-only need --check")
                if args.consensus and args.step:
                    raise ValueError("--consensus is about splitting the goal into tasks. Leave out --step")
                coding = None if args.check is None else Coding(
                    shlex.split(args.check), [str(Path(path).absolute()) for path in args.read_only],
                    [str(PurePosixPath(path)) for path in args.allow], args.edit_tests,
                    not args.no_review, args.when_stuck, args.consensus)
                pid = app.plan(args.goal, args.step, policy=args.routing, privacy=args.privacy, coding=coding,
                               supervise=args.routing == "zero-cost" and not args.step)
            elif args.command == "retry":
                pid = app.retry(args.task, args.hint)
            elif args.command == "change":
                pid = revision.change_task(app, args.task, args.objective, args.done_when, args.after)
            elif args.command == "remove":
                pid = revision.remove_task(app, args.task)
            else:
                pid = args.project
                app.project(pid)
            if args.command == "add":
                revision.add_task(app, pid, args.objective, args.done_when, args.after, args.before)
            if args.command == "replan":
                revision.request_plan(app, pid, args.wish)
            if args.command == "keep-plan":
                revision.keep_plan(app, pid)
            if args.command == "events":
                for row in app.db.execute("SELECT * FROM events WHERE project=? ORDER BY seq", (pid,)):
                    print(json.dumps({**row, "payload": json.loads(row["payload"])}))
                return
            if args.command == "pause":
                app.pause(pid, True)
            status = project_status(app, pid)
            print(json.dumps(status, indent=2))
            result = status["tasks"]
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
