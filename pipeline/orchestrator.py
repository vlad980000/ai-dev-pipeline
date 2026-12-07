from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .agents import AgentHarness, DevelopmentContext, InspectionContext, LLMError, PlanningContext
from .git_snapshot import SnapshotError, inspect
from .models import (
    Approval, Defect, Development, Plan, ReviewResult, Settings, State, Task, TERMINAL, TestResult,
)
from .policy import InvalidTransition
from .store import Store


def utcnow():
    return datetime.now(timezone.utc)


class Orchestrator:
    def __init__(self, store: Store, harness: AgentHarness, clock=utcnow):
        self.store = store
        self.harness = harness
        self.clock = clock

    def create(self, request: str, repository: Path, settings: Settings | None = None,
               *, architect_only: bool = False, live_cycle: bool = False, task_id: str | None = None) -> Task:
        settings = settings or Settings()
        repository = repository.resolve()
        if repository == self.store.path.parent or repository in self.store.path.parents:
            raise ValueError("Store the database outside the task repository")
        task = Task(id=task_id or uuid4().hex, request=request, repository=str(repository),
                    deadline=self.clock() + timedelta(seconds=settings.timeout_seconds),
                    settings=settings, architect_only=architect_only, live_cycle=live_cycle)
        self.store.create(task)
        return task

    def _move(self, task: Task, target: State, reason: str, **updates) -> Task:
        if target != State.FAILED and self.clock() >= task.deadline:
            target, reason, updates = State.FAILED, "Task deadline exceeded", {}
        data = task.model_dump()
        data.update(updates, state=target, revision=task.revision + 1)
        next_task = Task.model_validate(data)
        self.store._transition(task, next_task, f"revision-{next_task.revision}", reason)
        return next_task

    def _repair(self, task: Task, defects: frozenset[Defect | str], reason: str) -> Task:
        details = tuple(sorted((item for item in defects if isinstance(item, Defect)),
                               key=lambda item: (item.id, item.location, item.description,
                                                 item.severity, item.required_fix)))
        defects = frozenset(item.id if isinstance(item, Defect) else item for item in defects)
        history = (*task.defect_history, defects)
        updates = dict(development=None, tests=None, review=None, approval=None,
                       feedback=tuple(sorted(defects)), defect_details=details, defect_history=history)
        if task.cycle >= task.settings.max_cycles:
            return self._move(task, State.FAILED, f"Development cycle limit: {reason}", **updates)
        if any(defects & previous for previous in task.defect_history):
            return self._move(task, State.BLOCKED, f"Recurring defect: {reason}", **updates)
        return self._move(task, State.DEVELOPING, reason, cycle=task.cycle + 1, **updates)

    def _step(self, task: Task) -> Task:
        if self.clock() >= task.deadline:
            return self._move(task, State.FAILED, "Task deadline exceeded")
        if task.state == State.CREATED:
            return self._move(task, State.PLANNING, "Planning started")
        if task.state == State.PLANNING:
            context = PlanningContext(task.request, task.id, task.deadline, Path(task.repository))
            plan = Plan.model_validate(self.harness.plan(context))
            return self._move(task, State.DEVELOPING, "Plan recorded", plan=plan, cycle=1)

        repository = Path(task.repository)
        assert task.plan is not None
        if task.state == State.DEVELOPING:
            output = Development.model_validate(self.harness.develop(
                DevelopmentContext(task.plan, repository, task.cycle, task.feedback, task.defect_details)))
            if output.snapshot != inspect(repository):
                return self._move(task, State.BLOCKED, "Developer snapshot does not match Git")
            return self._move(task, State.TESTING, "Development recorded", development=output)

        assert task.development is not None
        expected = task.development.snapshot
        if inspect(repository) != expected:
            return self._repair(task, frozenset({"workspace-changed"}), "Git snapshot changed")

        context = InspectionContext(task.plan, repository, expected)
        if task.state == State.TESTING:
            result = TestResult.model_validate(self.harness.test(context))
            if inspect(repository) != expected or result.snapshot != expected:
                return self._repair(task, frozenset({"stale-tests"}), "Test snapshot mismatch")
            if not result.passed:
                return self._repair(task, result.defects, "Tests failed")
            return self._move(task, State.REVIEWING, "Tests passed", tests=result)
        if task.state == State.REVIEWING:
            result = ReviewResult.model_validate(self.harness.review(context))
            if inspect(repository) != expected or result.snapshot != expected:
                return self._repair(task, frozenset({"stale-review"}), "Review snapshot mismatch")
            if not result.passed:
                return self._repair(task, result.defects, "Review rejected")
            return self._move(task, State.QUALITY_GATE, "Review passed", review=result)
        if task.state == State.QUALITY_GATE:
            if any(item is None or not item.passed or item.snapshot != expected
                   for item in (task.tests, task.review)):
                return self._repair(task, frozenset({"invalid-evidence"}), "Quality gate failed")
            return self._move(task, State.AWAITING_APPROVAL, "Quality gate passed")
        raise InvalidTransition(f"Cannot step task in {task.state}")

    def run(self, task_id: str, *, cancel_requested=lambda: False, stop_requested=lambda: False) -> Task:
        with self.store.claim(task_id):
            task = self.store.get(task_id)
            if task.state not in TERMINAL and task.state != State.AWAITING_APPROVAL:
                if task.live_cycle != getattr(self.harness, "live_cycle", False):
                    raise InvalidTransition("Task mode does not match the harness")
            if task.state in {State.CREATED, State.PLANNING}:
                if task.architect_only != getattr(self.harness, "live_architect", False):
                    raise InvalidTransition("Task mode does not match the harness")
            while task.state not in TERMINAL and task.state != State.AWAITING_APPROVAL:
                if cancel_requested():
                    return self._move(task, State.CANCELLED, "User cancelled task")
                if stop_requested():
                    return task
                if task.architect_only and task.state == State.DEVELOPING:
                    return task
                try:
                    task = self._step(task)
                except SnapshotError as exc:
                    task = self._snapshot_blocked(task, exc)
                except LLMError as exc:
                    target = State.FAILED if exc.code == "timeout" else State.BLOCKED
                    task = self._move(task, target, f"LLM gateway: {exc.code}")
            if task.state == State.AWAITING_APPROVAL:
                if cancel_requested():
                    return self._move(task, State.CANCELLED, "User cancelled task")
                if self.clock() >= task.deadline:
                    return self._move(task, State.FAILED, "Task deadline exceeded")
                assert task.development is not None
                try:
                    current = inspect(Path(task.repository))
                except SnapshotError as exc:
                    return self._snapshot_blocked(task, exc)
                if current != task.development.snapshot:
                    return self._repair(task, frozenset({"workspace-changed"}), "Git changed before approval")
            return task

    def _snapshot_blocked(self, task: Task, exc: SnapshotError) -> Task:
        return self._move(task, State.BLOCKED, str(exc),
                          development=None, tests=None, review=None, approval=None)

    def approve(self, task_id: str, approval: Approval) -> Task:
        with self.store.claim(task_id):
            task = self.store.get(task_id)
            if task.state == State.COMPLETED and task.approval == approval:
                return task
            if task.state != State.AWAITING_APPROVAL or task.development is None:
                raise InvalidTransition("Task is not awaiting approval")
            if self.clock() >= task.deadline:
                return self._move(task, State.FAILED, "Task deadline exceeded")
            if approval.snapshot != task.development.snapshot:
                raise InvalidTransition("Approval must name the candidate snapshot")
            try:
                current = inspect(Path(task.repository))
            except SnapshotError as exc:
                return self._snapshot_blocked(task, exc)
            if current != approval.snapshot:
                return self._repair(task, frozenset({"workspace-changed"}), "Git changed before approval")
            return self._move(task, State.COMPLETED, "User approved candidate", approval=approval)

    def cancel(self, task_id: str) -> Task:
        with self.store.claim(task_id):
            return self._move(self.store.get(task_id), State.CANCELLED, "User cancelled task")
