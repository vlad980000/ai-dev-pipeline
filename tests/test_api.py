from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from pipeline.api import create_app
from pipeline.control import Control
from pipeline.demo import DemoHarness
from pipeline.models import Settings
from pipeline.orchestrator import Orchestrator
from pipeline.store import Store

OPERATOR = {"Authorization": "Bearer " + "operator-fixture" * 3}
AUTOMATION = {"Authorization": "Bearer " + "automation-fixture" * 3}


class Harness(DemoHarness):
    live_cycle = True


def run_fixture(folder, *args, **callbacks):
    store = Store(folder / "task.sqlite3")
    return Orchestrator(store, Harness()).run(folder.name, **callbacks)


def client_for(control):
    return TestClient(create_app(control, "operator-fixture" * 3, automation_token="automation-fixture" * 3),
                      base_url="http://127.0.0.1:8765")


@pytest.fixture
def control(tmp_path):
    return Control(tmp_path / "demo", "fixture", runner=run_fixture)


def create(client, headers=OPERATOR, **params):
    response = client.post("/tasks", headers=headers, json={"scenario": "C", **params})
    assert response.status_code == 201
    return response.json()["id"]


def wait_for(client, job, condition):
    limit = monotonic() + 8
    while monotonic() < limit:
        current = client.get(f"/tasks/{job}").json()
        if condition(current):
            return current
        sleep(0.03)
    pytest.fail(f"Task did not reach expected state: {current['state']} / {current['activity']}")


def test_api_health_authorization_host_and_origin(control):
    with client_for(control) as client:
        assert client.get("/health").json()["worker"] == "sequential"
        assert client.get("/health", headers={"Host": "invalid.example"}).status_code == 400
        assert client.post("/tasks", json={}).status_code == 401
        assert client.post("/tasks", headers=OPERATOR | {"Origin": "http://invalid.example"},
                           json={}).status_code == 403
        job = create(client)
        for command in ("start", "resume", "cancel", "approve"):
            assert client.post(f"/tasks/{job}/{command}").status_code == 401
        assert client.post(f"/tasks/{job}/approve", headers=AUTOMATION, json={
            "actor": "fixture",
            "snapshot": {"sha": "0"*40, "digest": "1"*64},
        }).status_code == 403
        assert client.post("/tasks", headers=OPERATOR, json={"repository": "/Users"}).status_code == 422
        assert client.get("/tasks/not-a-task/artifacts").status_code == 404


def test_idempotent_creation_and_conflicting_reuse(control):
    with client_for(control) as client:
        headers = OPERATOR | {"Idempotency-Key": "repeated-delivery"}
        with ThreadPoolExecutor(max_workers=4) as executor:
            jobs = list(executor.map(lambda value: create(client, headers), range(4)))
        assert len(set(jobs)) == 1
        assert len(client.get("/tasks").json()) == 1
        assert client.post("/tasks", headers=headers, json={"scenario": "A"}).status_code == 409


def test_sequential_worker_start_deduplication_and_cooperative_cancel(control):
    started = Event()
    release = Event()
    calls = []

    def delayed(folder, *args, **callbacks):
        calls.append(folder.name)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        return run_fixture(folder, *args, **callbacks)

    control.runner = delayed
    with client_for(control) as client:
        try:
            first, second = create(client), create(client)
            with ThreadPoolExecutor(max_workers=4) as threads:
                replies = list(threads.map(lambda _: client.post(f"/tasks/{first}/start", headers=OPERATOR),
                                           range(4)))
            assert all(reply.status_code == 202 for reply in replies)
            assert started.wait(5)
            assert client.post(f"/tasks/{second}/start", headers=AUTOMATION).status_code == 202
            assert client.get(f"/tasks/{second}").json()["activity"] == "queued"
            response = client.post(f"/tasks/{first}/cancel", headers=OPERATOR)
            assert response.json()["cancel_requested"] is True
            assert response.json()["state"] != "CANCELLED"
            release.set()
            assert wait_for(client, first, lambda task: task["activity"] == "idle")["state"] == "CANCELLED"
            assert wait_for(client, second, lambda task: task["activity"] == "idle")["state"] == "AWAITING_APPROVAL"
            assert calls == [first, second]
            client.post(f"/tasks/{second}/start", headers=OPERATOR)
            assert calls == [first, second]
        finally:
            release.set()


def test_recovery_and_stale_approval(control):
    job = control.create("C", Settings(), "recovery")["id"]
    control.change(job, "running")
    with client_for(control) as client:
        assert client.get(f"/tasks/{job}").json()["activity"] == "interrupted"
        assert client.post(f"/tasks/{job}/resume", headers=OPERATOR).status_code == 202
        task = wait_for(client, job, lambda item: item["state"] == "AWAITING_APPROVAL" and item["activity"] == "idle")
        events = client.get(f"/tasks/{job}/events?after=3").json()
        assert [event["revision"] for event in events] == [4, 5, 6]
        assert "by_role" in client.get(f"/tasks/{job}/metrics").json()
        candidate = control.folder(job) / "candidate" / "solution.py"
        with candidate.open("a") as sink:
            sink.write("\n# external mutation after quality gate\n")
        approval = {"actor": "fixture operator", "snapshot": task["development"]["snapshot"]}
        response = client.post(f"/tasks/{job}/approve", headers=OPERATOR, json=approval)
        assert response.json()["state"] == "DEVELOPING"
        assert response.json()["approval"] is None
        assert client.post(f"/tasks/{job}/approve", headers=OPERATOR, json=approval).status_code == 409


def test_cancel_requested_before_restart_is_reconciled(control):
    job = control.create("C", Settings(), None)["id"]
    control.change(job, "running")
    with closing(control.connect()) as db:
        db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job,))
    with client_for(control) as client:
        response = client.get(f"/tasks/{job}").json()
        assert response["state"] == "CANCELLED"
        assert not response["cancel_requested"]


def test_replay_and_artifact_allowlist(control, tmp_path):
    with client_for(control) as client:
        job = create(client)
        folder = control.folder(job)
        hidden = tmp_path / "ignored.txt"
        hidden.write_text("test data")
        (folder / "tools.jsonl").symlink_to(hidden)
        (folder / "other.json").write_text('{"ignored": true}')
        response = client.get(f"/tasks/{job}/artifacts").json()
        assert "requirements.txt" in response
        assert "other.json" not in response and "tools.jsonl" not in response
        assert client.get("/replays/C").json()["mode"] == "replay"
        assert client.get("/replays/invalid").status_code == 404


def test_operator_approval_and_repeated_delivery(control):
    with client_for(control) as client:
        job = create(client)
        client.post(f"/tasks/{job}/start", headers=AUTOMATION).raise_for_status()
        task = wait_for(client, job, lambda item: item["state"] == "AWAITING_APPROVAL" and item["activity"] == "idle")
        value = {"actor": "fixture operator", "snapshot": task["development"]["snapshot"]}
        for _ in range(2):
            assert client.post(f"/tasks/{job}/approve", headers=OPERATOR, json=value).json()["state"] == "COMPLETED"
        events = client.get(f"/tasks/{job}/events").json()
        assert sum(event["target"] == "COMPLETED" for event in events) == 1


def test_timeline_cursor_reads_each_revision_and_gate_snapshot(control):
    with client_for(control) as client:
        job = create(client)
        route = f"/tasks/{job}/timeline"
        assert client.get(route).json()["stage"] == "pending"
        assert client.get(route, params={"after": -1}).status_code == 422
        client.post(f"/tasks/{job}/start", headers=OPERATOR).raise_for_status()
        task = wait_for(client, job, lambda item: item["state"] == "AWAITING_APPROVAL")
        cursor = 0
        stages = []
        while cursor < task["revision"]:
            response = client.get(route, params={"after": cursor}).json()
            assert response == client.get(route, params={"after": cursor}).json()
            assert response["cursor"] == cursor + 1
            assert response["event_id"] == f"{job}:{cursor + 1}"
            stages.append(response["stage"])
            cursor = response["cursor"]
        assert stages == ["transition", "architect", "developer", "qa", "reviewer", "quality_gate"]
        assert response["evidence"]["candidate"] == task["development"]["snapshot"]
        assert not response["evidence"]["approval_recorded"]
        assert client.get(route, params={"after": cursor}).json()["stage"] == "stopped"
