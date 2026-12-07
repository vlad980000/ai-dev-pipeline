"""A durable command queue over the existing fixture runner."""

import fcntl
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, RLock, Thread
from uuid import uuid4

from .agents import Role
from .cycle import RoleConfig
from .live_cycle import run, setup
from .llm_ledger import LLMLedger
from .models import Settings, State, TERMINAL
from .orchestrator import Orchestrator
from .policy import InvalidTransition
from .scenarios import SCENARIOS
from .store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, scenario TEXT NOT NULL, model TEXT NOT NULL, create_key TEXT UNIQUE,
    settings TEXT NOT NULL, activity TEXT NOT NULL DEFAULT 'idle',
    cancel_requested INTEGER NOT NULL DEFAULT 0, error TEXT
);
"""
ROLES = {
    State.PLANNING: "architect", State.DEVELOPING: "developer",
    State.TESTING: "qa", State.REVIEWING: "reviewer",
}


class Control:
    def __init__(self, root: Path, model: str, runner=run):
        self.root = root.resolve()
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.model = model
        self.runner = runner
        self.roles = {role: RoleConfig() for role in Role}
        self.lock = RLock()
        self.stop = Event()
        self.wake = Event()
        with closing(self.connect()) as db:
            db.execute(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.root / "control.sqlite3", isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def serve(self):
        with (self.root / "worker.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with closing(self.connect()) as db:
                db.execute("UPDATE jobs SET activity='interrupted' WHERE activity='running'")
                pending = [row[0] for row in db.execute(
                    "SELECT id FROM jobs WHERE activity='interrupted' AND cancel_requested=1")]
            for job in pending:
                self.cancel(job)
            self.stop.clear()
            worker = Thread(target=self._worker, name="pipeline-worker")
            worker.start()
            try:
                yield
            finally:
                self.stop.set()
                self.wake.set()
                worker.join()

    def row(self, job):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if row is None:
            raise KeyError(job)
        return row

    def change(self, job, activity, error=None):
        with closing(self.connect()) as db:
            db.execute("UPDATE jobs SET activity=?, error=? WHERE id=?", (activity, error, job))

    def folder(self, job):
        return self.root / str(job)

    def task_store(self, job):
        return Store(self.folder(job) / "task.sqlite3")

    def get(self, job):
        row = self.row(job)
        task = self.task_store(job).get(job)
        data = task.model_dump(mode="json", exclude={"repository"})
        agent = ROLES.get(task.state) if row["activity"] == "running" else None
        if task.cycle == 1 and task.state == State.DEVELOPING and SCENARIOS[row["scenario"]].baseline_first:
            agent = None
        return dict(data, scenario=row["scenario"], model=row["model"],
                    activity=row["activity"], cancel_requested=bool(row["cancel_requested"]),
                    agent=agent, worker_error=row["error"])

    def list(self):
        with closing(self.connect()) as db:
            ids = [row[0] for row in db.execute("SELECT id FROM jobs ORDER BY rowid DESC")]
        return [self.get(job) for job in ids]

    def create(self, scenario, settings: Settings, key):
        with self.lock:
            with closing(self.connect()) as db:
                if key:
                    previous = db.execute("SELECT * FROM jobs WHERE create_key=?", (key,)).fetchone()
                    if previous:
                        if previous["scenario"] != scenario or Settings.model_validate_json(previous["settings"]) != settings:
                            raise InvalidTransition("Idempotency key already used with different parameters")
                        return self.get(previous["id"])
                initial_id = uuid4().hex
                folder = self.folder(initial_id)
                spec = SCENARIOS[scenario]
                workspace = setup(folder, scenario, spec, self.model, self.roles)
                store = self.task_store(initial_id)
                task = Orchestrator(store, None).create(
                    spec.requirements, workspace, settings, live_cycle=True, task_id=initial_id)
                (folder / "task-id").write_text(task.id + "\n")
                db.execute("INSERT INTO jobs(id, scenario, model, create_key, settings) VALUES (?, ?, ?, ?, ?)",
                           (task.id, scenario, self.model, key, settings.model_dump_json()))
            return self.get(task.id)

    def enqueue(self, job, *, resume=False):
        with self.lock:
            task = self.get(job)
            state = State(task["state"])
            if task["activity"] in {"queued", "running"} or state in TERMINAL or state == State.AWAITING_APPROVAL:
                return task
            if not resume and state != State.CREATED:
                raise InvalidTransition("Use resume for a previously started task")
            if task["cancel_requested"]:
                return self.cancel(job)
            self.change(job, "queued")
            self.wake.set()
            return self.get(job)

    def cancel(self, job):
        with self.lock:
            task = self.get(job)
            if task["state"] in TERMINAL:
                self.clear_cancel(job)
                return self.get(job)
            if task["activity"] == "running":
                with closing(self.connect()) as db:
                    db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job,))
            else:
                Orchestrator(self.task_store(job), None).cancel(job)
                self.change(job, "idle")
                self.clear_cancel(job)
            return self.get(job)

    def clear_cancel(self, job):
        with closing(self.connect()) as db:
            db.execute("UPDATE jobs SET cancel_requested=0 WHERE id=?", (job,))

    def approve(self, job, approval):
        with self.lock:
            current = self.get(job)
            if current["activity"] in {"queued", "running"} or current["cancel_requested"]:
                raise InvalidTransition("Wait for the executor to stop")
            Orchestrator(self.task_store(job), None).approve(job, approval)
            return self.get(job)

    def _worker(self):
        while not self.stop.is_set():
            with self.lock, closing(self.connect()) as db:
                row = db.execute("SELECT * FROM jobs WHERE activity='queued' ORDER BY rowid LIMIT 1").fetchone()
                if row:
                    self.change(row["id"], "running")
            if not row:
                self.wake.wait(0.5)
                self.wake.clear()
                continue
            self._execute(row)

    def _execute(self, row):
        job = row["id"]
        settings = Settings.model_validate_json(row["settings"])
        error = None
        try:
            self.runner(self.folder(job), row["scenario"], row["model"], self.roles,
                        settings.token_budget, settings.timeout_seconds,
                        cancel_requested=lambda: bool(self.row(job)["cancel_requested"]),
                        stop_requested=self.stop.is_set)
        except Exception:
            # Child details may include paths or payloads. Stage history is separately persisted.
            error = "worker_interrupted"
        with self.lock:
            task = self.task_store(job).get(job)
            if self.row(job)["cancel_requested"] and task.state not in TERMINAL:
                Orchestrator(self.task_store(job), None).cancel(job)
                task = self.task_store(job).get(job)
            interrupted = task.state not in TERMINAL and task.state != State.AWAITING_APPROVAL
            self.change(job, "interrupted" if interrupted else "idle", error)
            self.clear_cancel(job)

    def metrics(self, job):
        self.row(job)
        store = self.task_store(job)
        metrics = LLMLedger(store).metrics(job)
        events = store.events(job)
        end = datetime.now(timezone.utc) if self.row(job)["activity"] == "running" else (
            events[-1].timestamp if events else None
        )
        metrics["elapsed_seconds"] = (end - events[0].timestamp).total_seconds() if end and events else None
        task = store.get(job)
        metrics.update(status=task.state, iteration=task.cycle)
        role_totals = {}
        for role in Role:
            matching = [attempt for attempt in metrics["attempts"] if attempt["role"] == role]
            role_totals[role] = dict(
                charged=sum(attempt["charged"] for attempt in matching), requests=len(matching),
                unknown_usage=sum(attempt["total_tokens"] is None for attempt in matching),
            )
        return dict(metrics, by_role=role_totals)
