import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pipeline.demo import DemoHarness
from pipeline.git_snapshot import git
from pipeline.models import Approval, ReviewResult, Settings, Snapshot, State, TestResult
from pipeline.orchestrator import Orchestrator
from pipeline.policy import InvalidTransition
from pipeline.store import Busy, Conflict, Store


class Scripted(DemoHarness):
    def __init__(self):
        self.calls = []
        self.test_defects = []
        self.review_defects = []
        self.review_snapshot = None

    def develop(self, context):
        self.calls.append("develop")
        return super().develop(context)

    def test(self, context):
        self.calls.append("test")
        defects = self.test_defects.pop(0) if self.test_defects else frozenset()
        return TestResult(snapshot=context.snapshot, checks=("script",), defects=defects)

    def review(self, context):
        self.calls.append("review")
        snapshot = self.review_snapshot or context.snapshot
        self.review_snapshot = None
        defects = self.review_defects.pop(0) if self.review_defects else frozenset()
        return ReviewResult(snapshot=snapshot, findings=(), defects=defects)


@pytest.fixture
def scenario(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        "commit", "--allow-empty", "-m", "baseline")
    store = Store(tmp_path / "tasks.sqlite3")
    script = Scripted()
    engine = Orchestrator(store, script)
    task = engine.create("Create greeting", repo)
    return engine, script, task


def test_full_cycle(scenario):
    engine, _, initial = scenario
    task = engine.run(initial.id)
    snapshot = task.development.snapshot
    assert task.tests.snapshot == task.review.snapshot == snapshot
    approval = Approval(actor="user", snapshot=snapshot)
    completed = engine.approve(task.id, approval)
    assert completed.state == State.COMPLETED
    assert engine.approve(task.id, approval) == completed
    assert [event.target for event in engine.store.events(task.id)] == [
        State.PLANNING, State.DEVELOPING, State.TESTING, State.REVIEWING,
        State.QUALITY_GATE, State.AWAITING_APPROVAL, State.COMPLETED,
    ]


def test_failed_tests_return_to_developer(scenario):
    engine, script, initial = scenario
    script.test_defects = [frozenset({"test-defect"})]
    task = engine.run(initial.id)
    assert task.state == State.AWAITING_APPROVAL
    assert task.cycle == 2
    assert script.calls == ["develop", "test", "develop", "test", "review"]
    assert any((e.source, e.target) == (State.TESTING, State.DEVELOPING)
               for e in engine.store.events(task.id))


def test_review_rejection_repeats_test_and_review(scenario):
    engine, script, initial = scenario
    script.review_defects = [frozenset({"review-defect"})]
    task = engine.run(initial.id)
    assert task.state == State.AWAITING_APPROVAL
    assert task.cycle == 2
    assert script.calls == ["develop", "test", "review"] * 2
    assert any((e.source, e.target) == (State.REVIEWING, State.DEVELOPING)
               for e in engine.store.events(task.id))


def test_cycle_limit(scenario):
    engine, script, initial = scenario
    script.test_defects = [frozenset({str(i)}) for i in range(6)]
    task = engine.run(initial.id)
    assert (task.state, task.cycle) == (State.FAILED, 5)
    assert script.calls.count("develop") == 5


def test_repeated_defect(scenario):
    engine, script, initial = scenario
    script.test_defects = [frozenset({"same"})]
    script.review_defects = [frozenset({"same"})]
    task = engine.run(initial.id)
    assert (task.state, task.cycle) == (State.BLOCKED, 2)
    assert task.tests is task.review is None


def test_invalid_transition(scenario):
    engine, _, task = scenario
    with pytest.raises(InvalidTransition):
        engine._move(task, State.REVIEWING, "skip")
    assert engine.store.get(task.id) == task
    assert engine.store.events(task.id) == []


def test_stale_review(scenario):
    engine, script, initial = scenario
    script.review_snapshot = Snapshot(sha="0" * 40, digest="1" * 64)
    task = engine.run(initial.id)
    assert task.cycle == 2
    assert task.review.snapshot == task.development.snapshot
    assert script.calls == ["develop", "test", "review"] * 2


def test_code_changed_after_test(scenario, monkeypatch):
    engine, script, initial = scenario
    step = engine._step

    def change_after_qa(task):
        result = step(task)
        if result.state == State.REVIEWING and result.cycle == 1:
            (Path(task.repository) / "greeting.txt").write_text("changed\n")
        return result

    monkeypatch.setattr(engine, "_step", change_after_qa)
    task = engine.run(initial.id)
    assert (task.state, task.cycle) == (State.AWAITING_APPROVAL, 2)
    assert script.calls == ["develop", "test", "develop", "test", "review"]


def test_code_changed_while_awaiting_approval(scenario):
    engine, _, initial = scenario
    task = engine.run(initial.id)
    approval = Approval(actor="user", snapshot=task.development.snapshot)
    (Path(task.repository) / "greeting.txt").write_text("changed\n")
    task = engine.approve(task.id, approval)
    assert task.state == State.DEVELOPING
    assert task.tests is task.review is task.approval is None


def test_recover_after_process_exit(scenario):
    engine, _, task = scenario
    program = """
import os, sys
from pathlib import Path
from pipeline.demo import DemoHarness
from pipeline.orchestrator import Orchestrator
from pipeline.store import Store
class Interrupted(DemoHarness):
    def test(self, context):
        os._exit(38)
Orchestrator(Store(Path(sys.argv[1])), Interrupted()).run(sys.argv[2])
"""
    process = subprocess.run([sys.executable, "-c", program, str(engine.store.path), task.id])
    assert process.returncode == 38
    assert engine.store.get(task.id).state == State.TESTING
    assert engine.run(task.id).state == State.AWAITING_APPROVAL
    assert [e.revision for e in engine.store.events(task.id)] == list(range(1, 7))


def test_duplicate_delivery(scenario):
    engine, _, previous = scenario
    first = engine._move(previous, State.PLANNING, "start")
    engine._step(first)
    assert engine._move(previous, State.PLANNING, "start") == first
    with pytest.raises(Conflict):
        engine._move(previous, State.PLANNING, "different")
    assert len(engine.store.events(previous.id)) == 2


def test_concurrent_process(scenario):
    engine, _, task = scenario
    program = """
import sys
from pathlib import Path
from pipeline.demo import DemoHarness
from pipeline.orchestrator import Orchestrator
from pipeline.store import Busy, Store
try:
    Orchestrator(Store(Path(sys.argv[1])), DemoHarness()).run(sys.argv[2])
except Busy:
    sys.exit(39)
"""
    with engine.store.claim(task.id):
        process = subprocess.run([sys.executable, "-c", program, str(engine.store.path), task.id])
        assert process.returncode == 39
        assert engine.store.events(task.id) == []
    assert engine.run(task.id).state == State.AWAITING_APPROVAL


def test_cannot_complete_without_approval(scenario):
    engine, _, initial = scenario
    task = engine.run(initial.id)
    with pytest.raises(InvalidTransition):
        engine._move(task, State.COMPLETED, "skip approval")
    assert engine.run(task.id) == task


def test_atomic_rollback(scenario):
    engine, _, task = scenario
    with sqlite3.connect(engine.store.path) as db:
        db.execute("""CREATE TRIGGER reject_event BEFORE INSERT ON events
                      BEGIN SELECT RAISE(ABORT, 'test injection'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        engine.run(task.id)
    assert engine.store.get(task.id) == task
    assert engine.store.events(task.id) == []


def test_deadline_includes_downtime(scenario):
    engine, _, initial = scenario
    now = datetime.now(timezone.utc)
    engine.clock = lambda: now
    task = engine.create("Test deadline", Path(initial.repository), Settings(timeout_seconds=1))
    engine.clock = lambda: now + timedelta(seconds=1)
    assert engine.run(task.id).state == State.FAILED


def test_gate_rejects_missing_evidence(scenario, monkeypatch):
    engine, _, initial = scenario
    original = engine._move

    def drop_review_once(task, target, reason, **updates):
        if target == State.QUALITY_GATE and task.cycle == 1:
            updates["review"] = None
        return original(task, target, reason, **updates)

    monkeypatch.setattr(engine, "_move", drop_review_once)
    task = engine.run(initial.id)
    assert (task.state, task.cycle) == (State.AWAITING_APPROVAL, 2)
    assert "Quality gate failed" in [event.reason for event in engine.store.events(task.id)]
