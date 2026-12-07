import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from pipeline.agents import LLMError
from pipeline.architect import LiveArchitectHarness
from pipeline.demo import DemoHarness
from pipeline.llm import OMLX_ENDPOINT, OpenAICompatibleProvider
from pipeline.llm_ledger import LLMLedger
from pipeline.models import Defect, Plan, Settings, State, TestResult
from pipeline.orchestrator import Orchestrator
from pipeline.store import Store

VALID = {"steps": ["Implement helper"], "acceptance": ["Run unit tests"]}
USAGE = {"prompt_tokens": 63, "completion_tokens": 20, "total_tokens": 83}


@pytest.fixture
def local(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("Fixture description")
    store = Store(tmp_path / "tasks.db")
    engine = Orchestrator(store, DemoHarness())
    task = engine.create("Create greeting", repo)
    return store, task, LLMLedger(store)


def response(content=None, *, usage=USAGE):
    return httpx.Response(200, json={
        "choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": json.dumps(VALID) if content is None else content,
        }}],
        "usage": usage,
    })


@pytest.fixture
def install_transport(monkeypatch):
    # Exercise the actual transport configuration while replacing network I/O.
    original = httpx.AsyncClient
    calls = []

    def install(*replies):
        pending = iter(replies)

        async def handler(request):
            calls.append(request)
            reply = next(pending)
            return await reply(request) if callable(reply) else reply

        def client(**kwargs):
            assert kwargs["trust_env"] is kwargs["follow_redirects"] is False
            return original(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr("pipeline.llm.httpx.AsyncClient", client)
        return calls

    return install


def generate(provider, task):
    return provider.generate(task_id=task.id, deadline=task.deadline, schema=Plan,
                             prompt="Return a JSON object", context="Write a plan", max_tokens=128)


def test_valid_json_and_metrics(local, install_transport, monkeypatch):
    _, task, ledger = local
    monkeypatch.setenv("HTTP_PROXY", "http://example.invalid:9999")
    calls = install_transport(response())
    provider = OpenAICompatibleProvider(ledger, model="fixture-Qwen", api_key="fixture-secret")
    assert generate(provider, task) == Plan.model_validate(VALID)
    assert str(calls[0].url) == OMLX_ENDPOINT + "/chat/completions"
    assert calls[0].headers["authorization"] == "Bearer fixture-secret"
    sent = json.loads(calls[0].content)
    assert sent["model"] == "fixture-Qwen"
    assert sent["response_format"] == {"type": "json_object"}
    assert [message["role"] for message in sent["messages"]] == ["system", "user"]
    report = ledger.metrics(task.id)
    assert report["requests_finished"] == 1
    row = report["attempts"][0]
    assert all(row[field] == value for field, value in USAGE.items())
    assert row["completion_tokens_per_second_e2e"] > 0
    assert row["model"] == "fixture-Qwen"


@pytest.mark.parametrize(("invalid", "error"), [
    ("not json", "invalid_json"),
    ('{"steps":[" "],"acceptance":["check"]}', "invalid_schema"),
    ('{"steps":[7],"acceptance":["check"]}', "invalid_schema"),
])
def test_bad_content_is_charged(local, install_transport, invalid, error):
    _, task, ledger = local
    install_transport(response(invalid))
    with pytest.raises(LLMError, match=error):
        generate(OpenAICompatibleProvider(ledger, model="qwen", retries=0), task)
    assert ledger.remaining(task.id) == task.settings.token_budget - USAGE["total_tokens"]
    assert ledger.metrics(task.id)["validation_errors"] == 1


@pytest.mark.parametrize("endpoint", ["https://example.com/v1", "http://localhost:8001/v1",
                                     "http://127.0.0.1:8002/v1", OMLX_ENDPOINT + "/"])
def test_endpoint_must_be_registered(local, endpoint):
    with pytest.raises(ValueError, match="not registered"):
        OpenAICompatibleProvider(local[2], model="qwen", endpoint=endpoint)


def test_redirect_is_never_followed(local, install_transport):
    _, task, ledger = local
    calls = install_transport(httpx.Response(307, headers={"location": "https://example.com"}))
    with pytest.raises(LLMError, match="redirect"):
        generate(OpenAICompatibleProvider(ledger, model="qwen"), task)
    assert len(calls) == 1
    assert ledger.remaining(task.id) == 0


def test_timeout_and_unknown_charge(local, install_transport):
    _, task, ledger = local

    async def stalled(request):
        await asyncio.sleep(10)

    install_transport(stalled)
    with pytest.raises(LLMError, match="timeout"):
        generate(OpenAICompatibleProvider(ledger, model="qwen", timeout=0.03), task)
    row, = ledger.metrics(task.id)["attempts"]
    assert row["total_tokens"] is None
    assert row["charged"] == task.settings.token_budget
    assert row["latency_seconds"] < 2


def test_unavailable_model_blocks_task(local, install_transport):
    store, previous, ledger = local
    install_transport(httpx.Response(404))
    engine = Orchestrator(store, LiveArchitectHarness(OpenAICompatibleProvider(ledger, model="missing")))
    task = engine.create(previous.request, Path(previous.repository), architect_only=True)
    result = engine.run(task.id)
    assert result.state == State.BLOCKED
    assert result.plan is result.approval is None
    assert store.events(task.id)[-1].reason == "LLM gateway: model_unavailable"


def test_exhausted_budget_prevents_submission(local, install_transport):
    store, previous, ledger = local
    calls = install_transport()
    engine = Orchestrator(store, LiveArchitectHarness(OpenAICompatibleProvider(ledger, model="qwen")))
    task = engine.create("Small budget", Path(previous.repository),
                         Settings(token_budget=100), architect_only=True)
    assert engine.run(task.id).state == State.BLOCKED
    assert not calls
    assert store.events(task.id)[-1].reason == "LLM gateway: budget_exhausted"


def test_provider_overrun_fails_closed(local, install_transport):
    _, task, ledger = local
    install_transport(response(usage={"prompt_tokens": 9000, "completion_tokens": 20, "total_tokens": 9020}))
    with pytest.raises(LLMError, match="budget_overrun"):
        generate(OpenAICompatibleProvider(ledger, model="qwen"), task)
    assert ledger.remaining(task.id) == 0
    assert ledger.metrics(task.id)["attempts"][0]["total_tokens"] == 9020


def test_budget_restored_and_unknown_usage_consumes_reservation(local, install_transport):
    store, task, ledger = local
    install_transport(response(), response(usage=None))
    generate(OpenAICompatibleProvider(ledger, model="qwen"), task)
    restored = LLMLedger(Store(store.path))
    assert restored.remaining(task.id) == task.settings.token_budget - USAGE["total_tokens"]
    generate(OpenAICompatibleProvider(restored, model="qwen"), task)
    report = restored.metrics(task.id)
    assert report["remaining_tokens"] == 0
    assert report["attempts"][1]["outcome"] == "ok_usage_unknown"
    assert report["attempts"][1]["total_tokens"] is None


def test_unfinished_reservation_is_not_refunded_after_reopen(local, install_transport):
    store, task, ledger = local
    calls = install_transport()
    assert ledger.reserve(task.id, "interrupted", 1, "qwen", 100)
    restored = LLMLedger(Store(store.path))
    with pytest.raises(LLMError, match="budget_exhausted"):
        generate(OpenAICompatibleProvider(restored, model="qwen"), task)
    assert not calls
    assert restored.metrics(task.id)["requests_finished"] == 0


def test_retry_and_repeated_call_are_charged(local, install_transport):
    _, task, ledger = local
    calls = install_transport(response("broken"), response(), response())
    provider = OpenAICompatibleProvider(ledger, model="qwen")
    generate(provider, task)
    generate(provider, task)
    report = ledger.metrics(task.id)
    assert len(calls) == report["requests_finished"] == 3
    assert report["remaining_tokens"] == task.settings.token_budget - 3 * USAGE["total_tokens"]
    assert report["validation_errors"] == report["retries"] == 1
    first, retry, repeat = report["attempts"]
    assert first["request_id"] == retry["request_id"] != repeat["request_id"]


def test_deadline_before_request(local, install_transport):
    _, task, ledger = local
    calls = install_transport()
    task = task.model_copy(update={"deadline": datetime.now(timezone.utc) - timedelta(seconds=1)})
    with pytest.raises(LLMError, match="timeout"):
        generate(OpenAICompatibleProvider(ledger, model="qwen"), task)
    assert not calls


def test_live_architect_limits_context_and_stops_before_developer(local, install_transport):
    store, previous, ledger = local
    repo = Path(previous.repository)
    (repo / "README.md").write_text("a" * 2048 + "TRUNCATED_MARKER")
    (repo / ".env").write_text("NEVER_SEND_ME")
    (repo / "unrelated.py").write_text("UNRELATED")
    calls = install_transport(response())
    engine = Orchestrator(store, LiveArchitectHarness(OpenAICompatibleProvider(ledger, model="qwen")))
    task = engine.create("Plan a rewrite", repo, architect_only=True)
    result = engine.run(task.id)
    assert result.state == State.DEVELOPING and result.plan is not None
    assert engine.run(task.id) == result
    assert not (repo / "greeting.txt").exists()
    user = json.loads(json.loads(calls[0].content)["messages"][1]["content"])
    assert user["requirements"] == "Plan a rewrite"
    assert user["repository_readme"] == "a" * 2048
    assert user["readme_truncated"] is True


def test_structured_defects_persist_and_keep_stable_ids(local):
    store, task, _ = local
    defect = Defect(id="incorrect-greeting", severity="high", description="Wrong bytes",
                    location="greeting.txt:1", required_fix="Write the expected greeting")
    assert TestResult(snapshot={"sha": "0"*40, "digest": "1"*64}, checks=("greeting",),
                      defects={defect, "legacy-code"}).defect_ids == {"incorrect-greeting", "legacy-code"}
    engine = Orchestrator(store, DemoHarness())
    task = engine._step(engine._step(task))
    # Exercise both formats after a test-stage failure.
    task = engine._move(task, State.TESTING, "Test candidate")
    task = engine._repair(task, frozenset({defect, "legacy-code"}), "Tests failed")
    assert task.feedback == ("incorrect-greeting", "legacy-code")
    assert Store(store.path).get(task.id).defect_details == (defect,)


def test_provider_timeout_fails_task_without_plan(local, install_transport):
    store, previous, ledger = local
    install_transport(httpx.Response(504))
    engine = Orchestrator(store, LiveArchitectHarness(OpenAICompatibleProvider(ledger, model="qwen")))
    task = engine.create(previous.request, Path(previous.repository), architect_only=True)
    result = engine.run(task.id)
    assert result.state == State.FAILED
    assert result.plan is result.approval is None
    assert store.events(task.id)[-1].reason == "LLM gateway: timeout"


def test_demo_cannot_substitute_for_live_architect(local):
    from pipeline.policy import InvalidTransition

    store, previous, _ = local
    engine = Orchestrator(store, DemoHarness())
    task = engine.create(previous.request, Path(previous.repository), architect_only=True)
    with pytest.raises(InvalidTransition, match="mode"):
        engine.run(task.id)
    assert store.get(task.id).state == State.CREATED
    assert not store.events(task.id)
