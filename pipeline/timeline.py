"""A read-only per-revision projection for the n8n presentation."""

import json
from pathlib import Path

from .models import State, TERMINAL

STAGES = {
    State.PLANNING: "architect", State.DEVELOPING: "developer", State.TESTING: "qa",
    State.REVIEWING: "reviewer", State.QUALITY_GATE: "quality_gate",
}


def view(control, job: str, after: int, origin: str):
    task = control.get(job)
    # Fetch the event history after reading current state so a concurrently committed
    # transition can never be hidden by a stale terminal/activity observation.
    store = control.task_store(job)
    history = store.events(job)
    event = next((entry for entry in history if entry.revision > after), None)
    if event is None:
        stopped = (task["state"] in TERMINAL or task["state"] == State.AWAITING_APPROVAL
                   or task["activity"] == "interrupted")
        return {"source": "python", "stage": "stopped" if stopped else "pending", "cursor": after,
                "task_id": job, "status": task["state"], "activity": task["activity"]}
    stage = "approval" if event.target in {State.AWAITING_APPROVAL, State.COMPLETED} else STAGES.get(
        event.source, "stopped" if event.target in TERMINAL else "transition")
    # Keep both the Quality Gate and the operator handoff visible for the same transition.
    if event.source == State.QUALITY_GATE:
        stage = "quality_gate"
    receipt = Path(control.folder(job)) / f"stage-{event.revision}.json"
    payload = json.loads(receipt.read_bytes()) if receipt.is_file() else None
    if stage == "developer" and payload and payload.get("baseline_fixture"):
        payload["mode"] = "prepared baseline; no Developer inference"
    if stage in {"quality_gate", "approval"}:
        committed = store.at_revision(job, event.revision)
        payload = {
            "iteration": committed.cycle,
            "candidate": committed.development.snapshot.model_dump() if committed.development else None,
            "mandatory_tests_passed": committed.tests.passed if committed.tests else None,
            "review_passed": committed.review.passed if committed.review else None,
            "approval_recorded": committed.approval is not None,
        }
    return {
        "source": "python", "stage": stage, "cursor": event.revision, "event_id": f"{job}:{event.revision}",
        "task_id": job, "status": event.target, "transition": event.model_dump(mode="json"),
        "terminal": event.target in TERMINAL,
        "passed": event.target in {State.REVIEWING, State.QUALITY_GATE, State.AWAITING_APPROVAL},
        "repair_requested": event.target == State.DEVELOPING and event.source in {
            State.TESTING, State.REVIEWING, State.QUALITY_GATE},
        "evidence": payload,
        "console_url": f"{origin}/?task={job}",
    }
