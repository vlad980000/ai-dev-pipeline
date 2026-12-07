"""Run or resume an isolated live fixture; approve manually via the main CLI."""

import argparse
import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

from .agents import LLMError, Role
from .cycle import LiveCycle, RoleConfig, save_json
from .git_snapshot import SnapshotError, git
from .llm_ledger import LLMLedger
from .models import Settings, State
from .orchestrator import Orchestrator
from .sandbox import DockerTests
from .scenarios import SCENARIOS
from .store import Store
from .tools import Workspace


def setup(folder: Path, name: str, scenario, model: str, roles):
    folder.mkdir(mode=0o700, parents=True)
    target = folder / "target"
    target.mkdir()
    (target / "README.md").write_text(scenario.readme)
    if scenario.baseline is not None:
        (target / "solution.py").write_text(scenario.baseline)
    git(target, "init", "--template=")
    git(target, "add", ".")
    git(target, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-m", "Fixture baseline")
    workspace = folder / "candidate"
    git(target, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(workspace), "HEAD")
    (folder / "requirements.txt").write_text(scenario.requirements + "\n")
    save_json(folder / "run.json", {"scenario": name, "model": model,
                                    "roles": {role: config.model_dump() for role, config in roles.items()}})
    return workspace


def run(folder, name, model, roles, budget, timeout, *, cancel_requested=lambda: False,
        stop_requested=lambda: False):
    started = monotonic()
    scenario = SCENARIOS[name]
    existing = folder.exists()
    workspace = folder / "candidate" if existing else setup(folder, name, scenario, model, roles)
    store = Store(folder / "task.sqlite3")
    ledger = LLMLedger(store)
    task_file = folder / "task-id"
    engine = Orchestrator(store, None)
    if task_file.exists():
        task = store.get(task_file.read_text().strip())
    else:
        task = engine.create(scenario.requirements, workspace, Settings(token_budget=budget, timeout_seconds=timeout),
                             live_cycle=True)
        task_file.write_text(task.id + "\n")
    try:
        try:
            sandbox = DockerTests()
        except LLMError as error:
            with store.claim(task.id):
                task = store.get(task.id)
                if task.state not in {State.COMPLETED, State.BLOCKED, State.FAILED, State.CANCELLED}:
                    task = engine._move(task, State.BLOCKED, f"Sandbox: {error.code}")
            return task
        engine.harness = LiveCycle(store, ledger, task.id, scenario, workspace, folder, sandbox,
                                   model=model, api_key=os.getenv("OMLX_API_KEY"), roles=roles)
        return engine.run(task.id, cancel_requested=cancel_requested, stop_requested=stop_requested)
    finally:
        task = store.get(task.id)
        metrics = ledger.metrics(task.id)
        by_role = {}
        for role in Role:
            matching = [row for row in metrics["attempts"] if row["role"] == role]
            by_role[role] = {
                "charged": sum(row["charged"] for row in matching), "requests": len(matching),
                "reported_tokens": sum(row["total_tokens"] for row in matching if row["total_tokens"] is not None),
                "unknown_usage": sum(row["total_tokens"] is None for row in matching),
            }
        try:
            (folder / "candidate.diff").write_text(candidate_diff(workspace, scenario))
        except (LLMError, SnapshotError):
            save_json(folder / "diff-error.json", {"reason": "candidate_diff_unavailable"})
        events = store.events(task.id)
        save_json(folder / "summary.json", {
            "task": task.model_dump(mode="json"), "iterations": task.cycle,
            "elapsed_seconds_this_run": monotonic() - started, "usage_by_role": by_role, "metrics": metrics,
            "elapsed_seconds_since_first_transition": (
                (datetime.now(timezone.utc) - events[0].timestamp).total_seconds() if events else None
            ),
            "events": [event.model_dump(mode="json") for event in events],
        })
        print(f"{name} {task.state} {task.id} {folder}", flush=True)


def candidate_diff(workspace, scenario):
    return Workspace(workspace, {"README.md": scenario.readme, "solution.py": scenario.baseline},
                     frozenset({"solution.py"})).diff()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--scenario", choices=tuple(SCENARIOS))
    parser.add_argument("--model")
    parser.add_argument("--role-config", type=Path)
    parser.add_argument("--budget", type=int, default=40000)
    parser.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args()
    folder = args.folder.resolve()
    folder.parent.mkdir(parents=True, exist_ok=True)
    with folder.with_suffix(".pipeline-lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "Run folder is already in use\n")
        if folder.exists():
            metadata = json.loads((folder / "run.json").read_text())
            name, model = metadata["scenario"], metadata["model"]
            raw = metadata["roles"]
        else:
            if not args.scenario or not args.model:
                parser.error("--scenario and --model are required for new runs")
            name, model = args.scenario, args.model
            raw = json.loads(args.role_config.read_text()) if args.role_config else {}
        roles = {role: RoleConfig.model_validate(raw.get(role, {})) for role in Role}
        task = run(folder, name, model, roles, args.budget, args.timeout)
    return 0 if task.state in {State.AWAITING_APPROVAL, State.COMPLETED} else 1


if __name__ == "__main__":
    raise SystemExit(main())
