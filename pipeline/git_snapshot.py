import hashlib
import os
import stat
import subprocess
from pathlib import Path

from .models import Snapshot


class SnapshotError(RuntimeError):
    pass


def git(repository: Path, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "-C", str(repository), *args], check=True, capture_output=True, timeout=10,
        ).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        raise SnapshotError(f"Git inspection failed: {args[0]}") from exc


def inspect(repository: Path) -> Snapshot:
    def scan() -> Snapshot:
        sha = git(repository, "rev-parse", "--verify", "HEAD").decode().strip()
        index = git(repository, "ls-files", "--stage", "-z")
        paths = git(repository, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
        digest = hashlib.sha256()

        def feed(value: bytes) -> None:
            digest.update(len(value).to_bytes(8, "big"))
            digest.update(value)

        feed(index)
        for entry in index.split(b"\x00"):
            if entry.startswith(b"160000 "):
                raise SnapshotError("Submodules are outside the snapshot contract")
        for raw in sorted(set(paths.split(b"\x00")) - {b""}):
            path = repository / os.fsdecode(raw)
            feed(raw)
            if any(parent.is_symlink() for parent in path.parents if parent != repository):
                raise SnapshotError("Symlink in a tracked file's parent path")
            try:
                mode = path.lstat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                feed(b"missing")
                continue
            if stat.S_ISLNK(mode):
                feed(b"symlink")
                feed(os.fsencode(os.readlink(path)))
            elif stat.S_ISREG(mode):
                feed(b"executable" if mode & 0o111 else b"file")
                with path.open("rb") as stream:
                    feed(hashlib.file_digest(stream, "sha256").digest())
            else:
                raise SnapshotError(f"Unsupported file type: {os.fsdecode(raw)}")
        return Snapshot(sha=sha, digest=digest.hexdigest())

    try:
        root = Path(os.fsdecode(git(repository, "rev-parse", "--show-toplevel").removesuffix(b"\n")))
        if root.resolve() != repository.resolve():
            raise SnapshotError("Snapshot requires the Git worktree root")
        first = scan()
        if first != scan():
            raise SnapshotError("Repository changed while taking a snapshot")
        return first
    except OSError as exc:
        raise SnapshotError("Unable to read repository files") from exc
