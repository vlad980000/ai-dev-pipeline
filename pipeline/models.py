from typing import Annotated
from datetime import datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class State(StrEnum):
    CREATED = "CREATED"
    PLANNING = "PLANNING"
    DEVELOPING = "DEVELOPING"
    TESTING = "TESTING"
    REVIEWING = "REVIEWING"
    QUALITY_GATE = "QUALITY_GATE"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL = frozenset({State.COMPLETED, State.BLOCKED, State.FAILED, State.CANCELLED})


class Snapshot(Record):
    sha: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


PlanItem = Annotated[str, Field(pattern=r"\S")]


class Plan(Record):
    steps: tuple[PlanItem, ...] = Field(min_length=1)
    acceptance: tuple[PlanItem, ...] = Field(min_length=1)


class Development(Record):
    summary: str
    snapshot: Snapshot


class Severity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Defect(Record):
    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")
    severity: Severity
    description: str = Field(pattern=r"\S")
    location: str = Field(pattern=r"\S")
    required_fix: str = Field(pattern=r"\S")


class Assessment(Record):
    snapshot: Snapshot
    defects: frozenset[Defect | str] = frozenset()

    @property
    def defect_ids(self) -> frozenset[str]:
        return frozenset(item.id if isinstance(item, Defect) else item for item in self.defects)

    @property
    def passed(self) -> bool:
        return not self.defects


class TestResult(Assessment):
    __test__ = False
    checks: tuple[str, ...] = Field(min_length=1)


class ReviewResult(Assessment):
    findings: tuple[str, ...]


class Approval(Record):
    actor: str = Field(min_length=1, pattern=r"\S")
    snapshot: Snapshot


class Settings(Record):
    timeout_seconds: int = Field(default=600, gt=0)
    token_budget: int = Field(default=8192, gt=0)
    max_cycles: int = Field(default=5, ge=1, le=5)


class Task(Record):
    id: str
    request: str = Field(min_length=1)
    repository: str
    deadline: AwareDatetime
    settings: Settings
    state: State = State.CREATED
    revision: int = 0
    cycle: int = 0
    plan: Plan | None = None
    development: Development | None = None
    tests: TestResult | None = None
    review: ReviewResult | None = None
    approval: Approval | None = None
    feedback: tuple[str, ...] = ()
    defect_details: tuple[Defect, ...] = ()
    architect_only: bool = False
    live_cycle: bool = False
    defect_history: tuple[frozenset[str], ...] = ()


class Event(Record):
    task_id: str
    delivery_id: str
    revision: int
    source: State
    target: State
    timestamp: datetime
    reason: str
