"""A scripted fixture, independent of any LLM service."""
from .git_snapshot import inspect
from .models import Development, Plan, ReviewResult, TestResult


class DemoHarness:
    def plan(self, context):
        return Plan(steps=("Create greeting.txt",), acceptance=("File contains hello",))

    def develop(self, context):
        (context.repository / "greeting.txt").write_text("hello\n", encoding="utf-8")
        return Development(summary="Wrote greeting.txt", snapshot=inspect(context.repository))

    def test(self, context):
        correct = (context.repository / "greeting.txt").read_bytes() == b"hello\n"
        return TestResult(snapshot=context.snapshot, checks=("greeting contents",),
                          defects=frozenset() if correct else frozenset({"incorrect-greeting"}))

    def review(self, context):
        expected = (context.repository / "greeting.txt").is_file()
        return ReviewResult(snapshot=context.snapshot, findings=("Deliverable is present",) if expected else (),
                            defects=frozenset() if expected else frozenset({"missing-deliverable"}))
