"""Loopback control plane and read-only presentation replay."""

import hmac
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .control import Control
from . import timeline
from .llm import OMLX_ENDPOINT
from .models import Approval, Record, Settings
from .policy import InvalidTransition
from .store import Busy

BASE = Path(__file__).resolve().parents[1]
ASSETS = BASE / "web"
ID = re.compile(r"[0-9a-f]{32}")
ARTIFACT = re.compile(r"(?:requirements\.txt|candidate\.diff|tools\.jsonl|(?:plan|summary|baseline|diff-error|stage-\d+|development-\d+|tests-\d+|review-\d+)\.json)")
REPLAY = re.compile(r"[A-C](?:-[a-z0-9-]+)?")
ARTIFACT_LIMIT = 256 * 1024


class NewTask(Record):
    scenario: Literal["A", "B", "C"] = "C"
    token_budget: int = Field(default=40000, ge=100, le=100000)
    timeout_seconds: int = Field(default=1200, ge=10, le=3600)


def read_artifacts(folder: Path) -> dict:
    entries = {}
    for path in sorted(folder.iterdir()):
        if not ARTIFACT.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                raw = stream.read(ARTIFACT_LIMIT + 1)
        except OSError:
            continue
        if len(raw) > ARTIFACT_LIMIT:
            entries[path.name] = {"omitted": "size_limit"}
            continue
        content = raw.decode(errors="replace")
        try:
            if path.suffix == ".json":
                entries[path.name] = json.loads(content)
            elif path.suffix == ".jsonl":
                entries[path.name] = [json.loads(line) for line in content.splitlines() if line.strip()]
            else:
                entries[path.name] = content
        except ValueError:
            continue  # Another process may still be appending the last line.
    if isinstance(entries.get("summary.json"), dict):
        entries["summary.json"].get("task", {}).pop("repository", None)
    return entries


def create_app(control: Control, operator_token: str, *, automation_token: str = "", om_lx_key: str = "",
               configured_origin: str = "http://127.0.0.1:8765"):
    if len(operator_token) < 24 or (automation_token and (
        len(automation_token) < 24 or hmac.compare_digest(operator_token, automation_token)
    )):
        raise ValueError("Invalid control-plane credential configuration")

    @asynccontextmanager
    async def lifespan(app):
        with control.serve():
            yield

    app = FastAPI(title="AI Dev Pipeline", lifespan=lifespan, docs_url=None, redoc_url=None)
    # host.docker.internal is the fixed Host header used by the local n8n container.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "host.docker.internal"])

    @app.middleware("http")
    async def headers(request: Request, call_next):
        result = await call_next(request)
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["X-Frame-Options"] = "DENY"
        return result

    def authenticate(request: Request, authorization: Annotated[str, Header()] = "") -> str:
        # n8n has no browser Origin. A different browser origin cannot submit mutations.
        if request.headers.get("origin") not in {None, configured_origin}:
            raise HTTPException(403, "Invalid origin")
        scheme, _, value = authorization.partition(" ")
        supplied = value.encode()
        if scheme.lower() == "bearer":
            if hmac.compare_digest(supplied, operator_token.encode()):
                return "operator"
            if automation_token and hmac.compare_digest(supplied, automation_token.encode()):
                return "automation"
        raise HTTPException(401, "Bearer authorization required", headers={"WWW-Authenticate": "Bearer"})

    def operator(identity: Annotated[str, Depends(authenticate)]):
        if identity != "operator":
            raise HTTPException(403, "Operator required")

    def task_id(id: str) -> str:
        if not ID.fullmatch(id):
            raise HTTPException(404, "Task not found")
        control.row(id)
        return id

    @app.exception_handler(KeyError)
    def not_found(request, error):
        return JSONResponse({"detail": "Task not found"}, status_code=404)

    @app.exception_handler(InvalidTransition)
    @app.exception_handler(Busy)
    def conflict(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.get("/", include_in_schema=False)
    def console():
        return FileResponse(ASSETS / "index.html", headers={
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        })

    @app.get("/console.css", include_in_schema=False)
    def css():
        return FileResponse(ASSETS / "console.css", media_type="text/css")

    @app.get("/console.js", include_in_schema=False)
    def js():
        return FileResponse(ASSETS / "console.js", media_type="text/javascript")

    @app.get("/health")
    def health():
        return {"status": "ok", "worker": "sequential", "model": control.model}

    @app.get("/models")
    def models():
        auth = {"Authorization": f"Bearer {om_lx_key}"} if om_lx_key else {}
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=5) as client:
                response = client.get(OMLX_ENDPOINT + "/models", headers=auth)
                response.raise_for_status()
                ids = [row["id"] for row in response.json()["data"]]
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise HTTPException(503, "Local model discovery failed")
        return {"models": ids, "configured": control.model, "model_available": control.model in ids}

    @app.post("/tasks", status_code=201, dependencies=[Depends(authenticate)])
    def create(body: NewTask, idempotency_key: Annotated[str | None, Header(max_length=128)] = None):
        return control.create(body.scenario, Settings(token_budget=body.token_budget, timeout_seconds=body.timeout_seconds),
                              idempotency_key)

    @app.get("/tasks")
    def tasks():
        return control.list()

    @app.get("/tasks/{id}")
    def task(job: Annotated[str, Depends(task_id)]):
        return control.get(job)

    @app.get("/tasks/{id}/events")
    def events(job: Annotated[str, Depends(task_id)], after: int = 0):
        return [event for event in control.task_store(job).events(job) if event.revision > after]

    @app.get("/tasks/{id}/timeline")
    def task_timeline(job: Annotated[str, Depends(task_id)], after: Annotated[int, Query(ge=0)] = 0):
        return timeline.view(control, job, after, configured_origin)

    @app.get("/tasks/{id}/metrics")
    def metrics(job: Annotated[str, Depends(task_id)]):
        return control.metrics(job)

    @app.get("/tasks/{id}/artifacts")
    def artifacts(job: Annotated[str, Depends(task_id)]):
        return read_artifacts(control.folder(job))

    @app.post("/tasks/{id}/start", status_code=202, dependencies=[Depends(authenticate)])
    def start(job: Annotated[str, Depends(task_id)]):
        return control.enqueue(job)

    @app.post("/tasks/{id}/resume", status_code=202, dependencies=[Depends(authenticate)])
    def resume(job: Annotated[str, Depends(task_id)]):
        return control.enqueue(job, resume=True)

    @app.post("/tasks/{id}/approve", dependencies=[Depends(operator)])
    def approve(job: Annotated[str, Depends(task_id)], body: Approval):
        return control.approve(job, body)

    @app.post("/tasks/{id}/cancel", status_code=202, dependencies=[Depends(authenticate)])
    def cancel(job: Annotated[str, Depends(task_id)]):
        return control.cancel(job)

    def replay_folders():
        entries = {}
        for collection in ("live-cycles", "mvp06"):
            root = BASE / "evidence" / collection
            if root.is_dir():
                entries.update({folder.name: folder for folder in root.iterdir()
                                if REPLAY.fullmatch(folder.name) and (folder / "summary.json").is_file()})
        return entries

    @app.get("/replays")
    def replays():
        return sorted(replay_folders())

    @app.get("/replays/{name}")
    def replay(name: str):
        folder = replay_folders().get(name)
        if folder is None:
            raise HTTPException(404, "Replay not found")
        return {"mode": "replay", "artifacts": read_artifacts(folder)}

    return app


def main():
    root = Path(os.environ["PIPELINE_ROOT"])
    port = int(os.getenv("PIPELINE_PORT", "8765"))
    app = create_app(Control(root / "runs", os.environ["PIPELINE_MODEL"]),
                     (root / "operator.token").read_text().strip(),
                     automation_token=(root / "automation.token").read_text().strip(),
                     om_lx_key=os.getenv("OMLX_API_KEY", ""),
                     configured_origin=f"http://127.0.0.1:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
