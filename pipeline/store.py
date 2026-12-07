import fcntl
import hashlib
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .models import Event, State, Task
from .policy import InvalidTransition, validate_transition

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    revision INTEGER NOT NULL,
    delivery_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (task_id, revision),
    UNIQUE (task_id, delivery_id)
);
"""


class Busy(RuntimeError):
    pass


class Conflict(RuntimeError):
    pass


class Store:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.locks = self.path.with_name(self.path.name + ".locks")
        self.locks.mkdir(exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)

    def _connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def claim(self, task_id: str):
        filename = hashlib.sha256(task_id.encode()).hexdigest()
        with (self.locks / filename).open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Busy(f"Task already claimed: {task_id}") from exc
            yield

    def create(self, task: Task) -> None:
        with closing(self._connect()) as db:
            db.execute("INSERT INTO tasks VALUES (?, ?, ?)",
                       (task.id, task.revision, task.model_dump_json()))

    def get(self, task_id: str) -> Task:
        with closing(self._connect()) as db:
            row = db.execute("SELECT body FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return Task.model_validate_json(row[0])

    def events(self, task_id: str) -> list[Event]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT body FROM events WHERE task_id = ? ORDER BY revision",
                              (task_id,)).fetchall()
        return [Event.model_validate_json(body) for (body,) in rows]

    def at_revision(self, task_id: str, revision: int) -> Task:
        with closing(self._connect()) as db:
            row = db.execute("SELECT payload FROM events WHERE task_id = ? AND revision = ?",
                             (task_id, revision)).fetchone()
        if row is None:
            raise KeyError((task_id, revision))
        return Task.model_validate_json(row[0])

    def _transition(self, previous: Task, next_task: Task, delivery_id: str, reason: str) -> Event:
        event = Event(task_id=previous.id, delivery_id=delivery_id, revision=next_task.revision,
                      source=previous.state, target=next_task.state,
                      timestamp=datetime.now(timezone.utc), reason=reason)
        payload = next_task.model_dump_json()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT payload, body FROM events WHERE task_id = ? AND delivery_id = ?",
                (previous.id, delivery_id),
            ).fetchone()
            if existing:
                stored_payload, stored_event = existing
                recorded = Event.model_validate_json(stored_event)
                if (Task.model_validate_json(stored_payload) != next_task
                        or recorded.reason != reason or recorded.source != previous.state):
                    raise Conflict("Delivery ID reused with a different transition")
                return recorded
            row = db.execute("SELECT body FROM tasks WHERE id = ?", (previous.id,)).fetchone()
            if row is None or Task.model_validate_json(row[0]) != previous:
                raise Conflict("Task changed since it was read")
            validate_transition(previous.state, next_task.state)
            if next_task.id != previous.id or next_task.revision != previous.revision + 1:
                raise InvalidTransition("Invalid identity or revision")
            if next_task.state == State.COMPLETED:
                approval = next_task.approval
                development = next_task.development
                if approval is None or development is None or approval.snapshot != development.snapshot:
                    raise InvalidTransition("Completion requires approval of the developed snapshot")
            cursor = db.execute(
                "UPDATE tasks SET revision = ?, body = ? WHERE id = ? AND revision = ?",
                (next_task.revision, payload, previous.id, previous.revision),
            )
            if cursor.rowcount != 1:
                raise Conflict("Task changed since it was read")
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                       (event.task_id, event.revision, delivery_id, payload, event.model_dump_json()))
            db.commit()
        return event
