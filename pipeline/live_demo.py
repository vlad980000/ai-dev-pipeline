"""Three isolated planning fixtures for a local live check."""

import argparse
import json
import os
from pathlib import Path
from tempfile import mkdtemp

from .architect import LiveArchitectHarness
from .git_snapshot import git
from .llm import OpenAICompatibleProvider
from .llm_ledger import LLMLedger
from .models import Settings, State
from .orchestrator import Orchestrator
from .store import Store

FIXTURES = {
    "slug": (
        "Python 3.11 package textkit. textkit/slug.py will contain the public helper. Tests use pytest.",
        "Plan a slugify(text) helper. Lowercase ASCII, collapse non-alphanumeric runs to one hyphen,"
        " trim edge hyphens, and return empty for punctuation-only input. Include example tests.",
    ),
    "inventory": (
        "Inventory export is a CSV with columns sku,quantity. Existing Python CLI uses argparse.",
        "Plan an offline check-stock CLI command that validates CSV headers, reports negative"
        " quantities by row number. Negative quantities and malformed headers both make input invalid:"
        " exit code MUST be 1 for either case. Only valid CSV with no negatives exits 0."
        " Include a criterion for negative rows with exit code 1.",
    ),
    "cache": (
        "Python service unit tests use an injectable monotonic clock. Cache storage is an in-memory dict.",
        "Plan a small TTL cache with explicit get/set methods. Make expired entries invisible"
        " exactly at the expiry boundary. Include deterministic tests without sleep.",
    ),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Exact ID from local /v1/models")
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--max-tokens", type=int, default=384)
    parser.add_argument("fixtures", nargs="*", metavar="FIXTURE")
    args = parser.parse_args()
    if unknown := set(args.fixtures) - FIXTURES.keys():
        parser.error(f"Unknown fixtures: {', '.join(sorted(unknown))}")
    if not 1 <= args.max_tokens <= 2048 or not 0 < args.timeout <= 600:
        parser.error("Expected --max-tokens 1..2048 and --timeout >0..600")
    base = Path(mkdtemp(prefix="pipeline-live-"))
    store = Store(base / "tasks.sqlite3")
    ledger = LLMLedger(store)
    provider = OpenAICompatibleProvider(ledger, model=args.model, api_key=os.getenv("OMLX_API_KEY"),
                                        timeout=args.timeout)
    engine = Orchestrator(store, LiveArchitectHarness(provider, max_tokens=args.max_tokens))
    ok = True
    for name in dict.fromkeys(args.fixtures or FIXTURES):
        notes, request = FIXTURES[name]
        repo = base / name
        repo.mkdir()
        (repo / "README.md").write_text(notes, encoding="utf-8")
        git(repo, "init")
        git(repo, "add", "README.md")
        git(repo, "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-m", "Fixture")
        task = engine.create(request, repo, Settings(timeout_seconds=240), architect_only=True)
        finished = engine.run(task.id)
        print(json.dumps({
            "fixture": name,
            "requirements": request,
            "state": finished.state,
            "valid": finished.plan is not None,
            "plan": finished.plan.model_dump() if finished.plan else None,
            "metrics": ledger.metrics(task.id),
            "roles": {"architect": "local_llm", "developer": "not_run",
                      "qa": "not_run", "reviewer": "not_run"},
        }, ensure_ascii=False), flush=True)
        ok &= finished.state == State.DEVELOPING and finished.plan is not None
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
