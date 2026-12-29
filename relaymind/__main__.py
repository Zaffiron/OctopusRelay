import argparse
import json
import sqlite3
import subprocess

from .cloud_config import load_cloud_routes
from .controller import controller
from .providers import CLASSIFICATIONS
from .simulation import simulated_routes


def main():
    parser = argparse.ArgumentParser(description="RelayMind local controller")
    parser.add_argument("--repo", default=".")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("goal")
    plan.add_argument("--step", action="append", default=[])
    plan.add_argument("--routing", choices=("offline", "zero-cost"), default="offline")
    plan.add_argument("--privacy", choices=CLASSIFICATIONS, default="private")
    for name in ("run", "pause", "resume", "status", "events"):
        command = commands.add_parser(name)
        command.add_argument("project", type=int)
        if name in ("run", "resume"):
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--simulate-providers", action="store_true",
                              help="enable two local provider simulators for zero-cost projects")
            mode.add_argument("--provider-config", metavar="PATH",
                              help="load reviewed cloud routes from a local JSON file")
    commands.add_parser("list")
    args = parser.parse_args()
    try:
        if args.command in ("run", "resume"):
            # Release the process lease between batches so pause can take effect.
            resume = args.command == "resume"
            if args.provider_config:
                routes = load_cloud_routes(args.provider_config)
            else:
                routes = simulated_routes() if args.simulate_providers else ()
            while True:
                with controller(args.repo, routes=routes) as app:
                    if resume:
                        app.pause(args.project, False)
                        resume = False
                    if not app.run(args.project, single_step=True):
                        break
        with controller(args.repo) as app:
            if args.command == "list":
                rows = app.db.execute("SELECT * FROM projects ORDER BY id")
                print(json.dumps([dict(row) for row in rows], indent=2))
                return
            if args.command == "plan":
                pid = app.plan(args.goal, args.step, policy=args.routing, privacy=args.privacy)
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
                """SELECT id,objective,dependency,state,fence,retry_at,revision,evidence FROM tasks
                   LEFT JOIN checkpoints ON tasks.id=checkpoints.task WHERE project=? ORDER BY id""",
                (pid,),
            )
            result = [dict(row) for row in tasks]
            print(json.dumps({**app.project(pid), "tasks": result}, indent=2))
            if args.command in ("run", "resume") and any(t["state"] == "NEEDS_REVIEW" for t in result):
                raise SystemExit(1)
    except subprocess.CalledProcessError as error:
        parser.error(error.stderr.decode(errors="replace").strip() or "Git operation failed")
    except (ValueError, sqlite3.Error, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
