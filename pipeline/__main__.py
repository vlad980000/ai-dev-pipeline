import argparse
from pathlib import Path
from tempfile import mkdtemp

from .demo import DemoHarness
from .git_snapshot import SnapshotError, git
from .models import Approval, Snapshot, State
from .orchestrator import Orchestrator
from .store import Busy, Store


def main():
    parser = argparse.ArgumentParser(description="MVP-01 deterministic demo (no LLM)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo")
    resume = commands.add_parser("resume")
    resume.add_argument("database", type=Path)
    resume.add_argument("task")
    approve = commands.add_parser("approve")
    approve.add_argument("database", type=Path)
    approve.add_argument("task")
    approve.add_argument("--actor", required=True)
    approve.add_argument("--sha", required=True)
    approve.add_argument("--digest", required=True)
    args = parser.parse_args()
    try:
        if args.command == "demo":
            folder = Path(mkdtemp(prefix="ai-dev-pipeline-"))
            repository = folder / "repo"
            repository.mkdir()
            git(repository, "init")
            git(repository, "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                "commit", "--allow-empty", "-m", "Demo baseline")
            database = folder / "demo.sqlite3"
            store = Store(database)
            orchestrator = Orchestrator(store, DemoHarness())
            task = orchestrator.create("Write a greeting file", repository)
            task = orchestrator.run(task.id)
        else:
            database = args.database
            orchestrator = Orchestrator(Store(database), DemoHarness())
            if args.command == "approve":
                approval = Approval(actor=args.actor, snapshot=Snapshot(sha=args.sha, digest=args.digest))
                task = orchestrator.approve(args.task, approval)
            else:
                task = orchestrator.run(args.task)
    except (Busy, KeyError, ValueError, SnapshotError) as exc:
        parser.exit(1, f"{exc}\n")

    print(f"Database: {database}\nTask: {task.id}")
    for event in orchestrator.store.events(task.id):
        print(f"{event.revision}. {event.source} → {event.target} ({event.reason})")
    if task.state == State.AWAITING_APPROVAL and task.development:
        snapshot = task.development.snapshot
        print(f"Candidate SHA: {snapshot.sha}\nWorking tree digest: {snapshot.digest}")
    return 0 if task.state in {State.AWAITING_APPROVAL, State.COMPLETED} else 1


if __name__ == "__main__":
    raise SystemExit(main())
