"""Durable accounting for every attempted inference, independent of task transitions."""

from contextlib import closing
from sqlite3 import Row
from datetime import datetime, timezone

from pydantic import Field, model_validator

from .models import Record, Task
from .store import Store


class Usage(Record):
    prompt_tokens: int = Field(strict=True, ge=0)
    completion_tokens: int = Field(strict=True, ge=0)
    total_tokens: int = Field(strict=True, ge=0)

    @model_validator(mode="after")
    def check_total(self):
        if self.total_tokens != self.prompt_tokens + self.completion_tokens:
            raise ValueError("Inconsistent token totals")
        return self


SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_attempts (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    request_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    model TEXT NOT NULL,
    role TEXT,
    started_at TEXT NOT NULL,
    reserved INTEGER NOT NULL,
    charged INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    latency_seconds REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    UNIQUE (task_id, request_id, attempt)
);
"""


class LLMLedger:
    def __init__(self, store: Store):
        self.store = store
        with closing(store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCHEMA)
            columns = {row[1] for row in db.execute("PRAGMA table_info(llm_attempts)")}
            if "role" not in columns:
                db.execute("ALTER TABLE llm_attempts ADD COLUMN role TEXT")
            db.commit()

    @staticmethod
    def _charged(db, task_id: str) -> int:
        return db.execute(
            "SELECT COALESCE(SUM(charged), 0) FROM llm_attempts WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]

    def remaining(self, task_id: str) -> int:
        with closing(self.store._connect()) as db:
            return max(0, self.store.get(task_id).settings.token_budget - self._charged(db, task_id))

    def reserve(self, task_id: str, request_id: str, attempt: int, model: str,
                minimum: int, *, role: str | None = None,
                role_budget: int | None = None) -> tuple[int, int] | None:
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            budget = Task.model_validate_json(row[0]).settings.token_budget
            remaining = budget - self._charged(db, task_id)
            if role is not None and role_budget is not None:
                spent = db.execute(
                    "SELECT COALESCE(SUM(charged), 0) FROM llm_attempts WHERE task_id = ? AND role = ?",
                    (task_id, role),
                ).fetchone()[0]
                remaining = min(remaining, role_budget - spent)
            if remaining < minimum:
                return None
            # Hold the entire balance so unknown usage and interrupted requests fail closed.
            cursor = db.execute(
                """INSERT INTO llm_attempts
                   (task_id, request_id, attempt, model, role, started_at, reserved, charged, outcome)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved')""",
                (task_id, request_id, attempt, model, role, datetime.now(timezone.utc).isoformat(),
                 remaining, remaining),
            )
            db.commit()
            return cursor.lastrowid, remaining

    def finish(self, attempt_id: int, outcome: str, latency: float,
               usage: Usage | None) -> None:
        with closing(self.store._connect()) as db:
            counts = ((usage.prompt_tokens, usage.completion_tokens, usage.total_tokens)
                      if usage is not None else (None, None, None))
            db.execute(
                """UPDATE llm_attempts SET outcome = ?, latency_seconds = ?,
                   prompt_tokens = ?, completion_tokens = ?, total_tokens = ?,
                   charged = COALESCE(?, reserved) WHERE id = ? AND outcome = 'reserved'""",
                (outcome, latency, *counts, counts[2], attempt_id),
            )

    def metrics(self, task_id: str) -> dict:
        with closing(self.store._connect()) as db:
            db.row_factory = Row
            attempts = [dict(row) for row in db.execute(
                """SELECT request_id, attempt, model, role, started_at, outcome, latency_seconds,
                   reserved, charged, prompt_tokens, completion_tokens, total_tokens
                   FROM llm_attempts WHERE task_id = ? ORDER BY id""", (task_id,),
            )]
        for row in attempts:
            latency = row["latency_seconds"]
            tokens = row["completion_tokens"]
            row["completion_tokens_per_second_e2e"] = tokens / latency if tokens is not None and latency else None
        return {
            "requests_reserved": len(attempts),
            "requests_finished": sum(row["outcome"] != "reserved" for row in attempts),
            "retries": sum(row["attempt"] > 1 for row in attempts),
            "validation_errors": sum(row["outcome"] in {"invalid_json", "invalid_schema"} for row in attempts),
            "remaining_tokens": self.remaining(task_id),
            "attempts": attempts,
        }
