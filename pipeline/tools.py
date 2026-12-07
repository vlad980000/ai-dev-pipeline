"""Capability dispatch scoped to explicit public files and one task workspace."""

import hashlib
import json
import os
import stat
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Annotated
from uuid import uuid4

from pydantic import Field, ValidationError

from .agents import LLMError, Role
from .git_snapshot import git
from .models import Record

FILE_LIMIT = 4096
RESULT_LIMIT = 6000
READ = {"list_files", "read_file", "search_code", "git_diff", "git_status"}
PERMISSIONS = {
    Role.ARCHITECT: READ | {"create_artifact"},
    Role.DEVELOPER: READ | {"apply_patch", "create_artifact"},
    Role.QA: READ | {"run_tests", "create_artifact"},
    Role.REVIEWER: READ,
}


class Empty(Record):
    pass


class PathArgs(Record):
    path: str = Field(min_length=1, max_length=160)


class Search(Record):
    query: str = Field(min_length=1, max_length=100)


class Patch(PathArgs):
    before_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None
    content: str = Field(max_length=FILE_LIMIT)


class Artifact(Record):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,40}$")
    text: str = Field(max_length=2000)


class Call(Record):
    tool: str = Field(max_length=40)
    args: dict


ARGUMENTS = {
    "list_files": Empty, "read_file": PathArgs, "search_code": Search,
    "apply_patch": Patch, "git_diff": Empty, "git_status": Empty,
    "run_tests": Empty, "create_artifact": Artifact,
}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def safe_path(raw: str) -> PurePosixPath:
    segments = raw.split("/")
    if (len(raw) > 160 or len(segments) > 8 or "\\" in raw or
            any(not part or part.startswith(".") or any(not (c.isascii() and (c.isalnum() or c in "_-.")) for c in part)
                for part in segments)):
        raise LLMError("invalid_path")
    return PurePosixPath(raw)


class Workspace:
    def __init__(self, root: Path, public: dict[str, str | None], writable: frozenset[str]):
        self.root = root
        self.public = public
        self.writable = writable
        for path in public:
            safe_path(path)
        if not writable <= public.keys():
            raise ValueError("Writable files must be public")
        forbidden = {"test", "tests", "acceptance", "secrets", "credentials"}
        for path in writable:
            parts = safe_path(path).parts
            if (not path.endswith(".py") or any(part.lower() in forbidden for part in parts)
                    or parts[-1].lower().startswith(("test_", "conftest", "secret", "credential"))):
                raise ValueError("Writable file is outside the source policy")

    @contextmanager
    def _parent(self, raw: str):
        path = safe_path(raw)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self.root, flags)
        try:
            for part in path.parts[:-1]:
                new = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = new
            yield fd, path.name
        finally:
            os.close(fd)

    def read(self, raw: str) -> str | None:
        safe_path(raw)
        if raw not in self.public:
            raise LLMError("path_not_allowed")
        try:
            with self._parent(raw) as (parent, name):
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                except FileNotFoundError:
                    return None
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise LLMError("unsafe_file")
                    data = stream.read(FILE_LIMIT + 1)
            if len(data) > FILE_LIMIT:
                raise LLMError("file_too_large")
            return data.decode()
        except (OSError, UnicodeError) as exc:
            raise LLMError("unsafe_file") from exc

    def patch(self, patch: Patch):
        if patch.path not in self.writable:
            raise LLMError("write_forbidden")
        current = self.read(patch.path)
        data = patch.content.encode()
        if len(data) > FILE_LIMIT or "\x00" in patch.content:
            raise LLMError("invalid_patch_content")
        if current == patch.content:
            return {"changed": False}
        if (digest(current) if current is not None else None) != patch.before_sha256:
            raise LLMError("patch_conflict")
        with self._parent(patch.path) as (parent, name):
            temporary = ".pipeline-" + uuid4().hex
            try:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=parent)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass
        return {"changed": True}

    def sources(self) -> dict[str, str]:
        result = {}
        for path in sorted(self.writable):
            if (content := self.read(path)) is not None:
                result[path] = content
        return result

    def _checked_paths(self):
        for path in self.public:
            self.read(path)
        return sorted(self.public)

    def status(self):
        return git(self.root, "status", "--porcelain=v1", "--untracked-files=all", "--",
                   *self._checked_paths()).decode(errors="replace")

    def diff(self):
        paths = self._checked_paths()
        tracked = git(self.root, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--",
                      *paths).decode(errors="replace")
        output = [tracked]
        for path in paths:
            if self.public[path] is not None or self.read(path) is None:
                continue
            result = subprocess.run(
                ["git", "-C", str(self.root), "diff", "--no-ext-diff", "--no-textconv",
                 "--no-index", "--", "/dev/null", path],
                capture_output=True, timeout=10,
            )
            if result.returncode not in {0, 1}:
                raise LLMError("diff_unavailable")
            output.append(result.stdout.decode(errors="replace"))
        return "".join(output)


class Tools:
    def __init__(self, workspace: Workspace, evidence: Path, runner):
        self.workspace = workspace
        self.evidence = evidence
        self.runner = runner

    def execute(self, role: Role, call: Call):
        outcome = "ok"
        try:
            if call.tool not in PERMISSIONS[role]:
                raise LLMError("tool_forbidden")
            try:
                args = ARGUMENTS[call.tool].model_validate(call.args, strict=True)
            except ValidationError as exc:
                raise LLMError("tool_arguments_invalid") from exc
            result = self._invoke(role, call.tool, args)
            encoded = json.dumps(result, ensure_ascii=False)
            if len(encoded.encode()) > RESULT_LIMIT:
                return {"truncated": True, "excerpt": encoded.encode()[:RESULT_LIMIT].decode(errors="ignore")}
            return result
        except LLMError as exc:
            outcome = exc.code
            raise
        finally:
            entry = {"role": role, "tool": call.tool if call.tool in ARGUMENTS else "unknown", "outcome": outcome,
                     "timestamp": datetime.now(timezone.utc).isoformat()}
            if isinstance(call.args.get("path"), str) and call.args["path"] in self.workspace.public:
                entry["path"] = call.args["path"]
            with (self.evidence / "tools.jsonl").open("a") as log:
                log.write(json.dumps(entry) + "\n")

    def _invoke(self, role, name, args):
        if name == "list_files":
            return sorted(self.workspace.public)
        if name == "read_file":
            content = self.workspace.read(args.path)
            return {"content": content, "sha256": digest(content) if content is not None else None}
        if name == "search_code":
            matches = []
            for path in sorted(self.workspace.public):
                for number, line in enumerate((self.workspace.read(path) or "").splitlines(), 1):
                    if args.query in line:
                        matches.append({"path": path, "line": number, "text": line[:200]})
                        if len(matches) == 12:
                            return matches
            return matches
        if name == "apply_patch":
            return self.workspace.patch(args)
        if name == "git_status":
            return self.workspace.status()
        if name == "git_diff":
            return self.workspace.diff()
        if name == "run_tests":
            return self.runner()
        if len(args.text.encode()) > 2000:
            raise LLMError("artifact_too_large")
        with (self.evidence / f"note-{role}-{args.name}-{uuid4().hex}.txt").open("x") as artifact:
            artifact.write(args.text)
        return {"saved": True}
