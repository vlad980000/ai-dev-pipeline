from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from .models import Development, Plan, ReviewResult, Snapshot, TestResult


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


class LLMProvider(Protocol):
    def generate(self, *, prompt: str, context: str, max_tokens: int) -> str: ...


@dataclass(frozen=True)
class PlanningContext:
    request: str


@dataclass(frozen=True)
class DevelopmentContext:
    plan: Plan
    repository: Path
    cycle: int
    feedback: tuple[str, ...]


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
