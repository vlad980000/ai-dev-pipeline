from dataclasses import dataclass
from enum import StrEnum
from datetime import datetime
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel

from .models import Defect, Development, Plan, ReviewResult, Snapshot, TestResult


class Role(StrEnum):
    ARCHITECT = "architect"
    DEVELOPER = "developer"
    QA = "qa"
    REVIEWER = "reviewer"


@dataclass(frozen=True)
class RolePolicy:
    prompt: str
    permissions: tuple[str, ...]


ROLE_POLICIES = {
    Role.ARCHITECT: RolePolicy("Define implementation steps and acceptance criteria.", ()),
    Role.DEVELOPER: RolePolicy("Implement the plan and resolve the supplied defects.", ("workspace.write",)),
    Role.QA: RolePolicy("Run the acceptance checks and report stable defect IDs.", ("tests.run",)),
    Role.REVIEWER: RolePolicy("Independently audit the implementation against the plan.", ("workspace.read",)),
}


Schema = TypeVar("Schema", bound=BaseModel)


class LLMError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.detail = detail


class LLMProvider(Protocol):
    def generate(self, *, task_id: str, deadline: datetime, prompt: str, context: str,
                 schema: type[Schema], max_tokens: int) -> Schema: ...


@dataclass(frozen=True)
class PlanningContext:
    request: str
    task_id: str
    deadline: datetime
    repository: Path


@dataclass(frozen=True)
class DevelopmentContext:
    plan: Plan
    repository: Path
    cycle: int
    feedback: tuple[str, ...]
    defect_details: tuple[Defect, ...] = ()


@dataclass(frozen=True)
class InspectionContext:
    plan: Plan
    repository: Path
    snapshot: Snapshot


class AgentHarness(Protocol):
    def plan(self, context: PlanningContext) -> Plan: ...
    def develop(self, context: DevelopmentContext) -> Development: ...
    def test(self, context: InspectionContext) -> TestResult: ...
    def review(self, context: InspectionContext) -> ReviewResult: ...
