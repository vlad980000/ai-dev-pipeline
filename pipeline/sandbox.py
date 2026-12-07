"""Docker-only execution with a host-side oracle and no host mounts."""

import json
import os
import selectors
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from .agents import LLMError

IMAGE = "python:3.10-slim"
MAX_OUTPUT = 4096
DOCKER_SOCKET = "unix:///var/run/docker.sock"
# Inputs and source files arrive over stdin. Expected answers stay in the host process.
BOOTSTRAP = """
import importlib, json, os, sys
from pathlib import Path
request = json.load(sys.stdin)
os.chdir('/tmp')
for name, text in request['sources'].items():
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
sys.path.insert(0, '/tmp')
module = importlib.import_module(request['module'])
value = getattr(module, request['function'])(*request['arguments'])
print(json.dumps(value, allow_nan=False, sort_keys=True))
"""


@dataclass(frozen=True)
class Case:
    id: str
    arguments: list
    expected: object


class DockerTests:
    def __init__(self, *, timeout: float = 10):
        self.timeout = timeout
        binary = shutil.which("docker")
        if binary is None:
            raise LLMError("sandbox_unavailable")
        self.base_command = [binary, "--host", DOCKER_SOCKET]
        self.env = {"PATH": os.defpath, "DOCKER_CONFIG": "/dev/null"}
        try:
            self.image = subprocess.check_output(
                [*self.base_command, "image", "inspect", "--format", "{{.Id}}", IMAGE],
                env=self.env, stderr=subprocess.DEVNULL, timeout=5, text=True,
            ).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise LLMError("sandbox_unavailable") from exc
        if not self.image.startswith("sha256:"):
            raise LLMError("sandbox_unavailable")

    def run(self, sources, module, function, cases, *, time_left):
        reports = []
        for case in cases:
            timeout = min(self.timeout, time_left())
            if timeout <= 0:
                raise LLMError("timeout")
            status, actual = self._invoke({
                "sources": sources, "module": module, "function": function, "arguments": case.arguments,
            }, timeout)
            if status == "executed":
                # Comparing serialized values keeps JSON booleans distinct from numbers.
                passed = json.dumps(actual, sort_keys=True) == json.dumps(case.expected, sort_keys=True)
                status = "passed" if passed else "mismatch"
            # Do not log arbitrary stdout. It may contain generated secrets or injected prompts.
            reports.append({"id": case.id, "status": status, "passed": status == "passed"})
        return reports

    def _invoke(self, payload, timeout):
        name = "ai-dev-test-" + uuid4().hex
        command = [
            *self.base_command, "run", "--rm", "--pull=never", "--name", name, "-i",
            "--network", "none", "--read-only", "--user", "65532:65532",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--cpus", "0.5", "--memory", "128m", "--memory-swap", "128m", "--pids-limit", "32",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=8m,mode=1777",
            self.image, "python", "-IB", "-c", BOOTSTRAP,
        ]
        deadline = monotonic() + timeout
        child = None
        try:
            with tempfile.TemporaryFile() as stdin:
                stdin.write(json.dumps(payload).encode())
                stdin.seek(0)
                with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, env=self.env) as child:
                    try:
                        data = self._read_output(child.stdout, deadline)
                        code = child.wait(timeout=max(0.001, deadline - monotonic()))
                    finally:
                        if child.poll() is None:
                            child.kill()
            if code == 125:
                raise LLMError("sandbox_unavailable")
            if code != 0:
                return "execution_error", None
            try:
                value = json.loads(data)
                json.dumps(value, allow_nan=False)
                return "executed", value
            except (ValueError, RecursionError):
                return "invalid_test_output", None
        except (TimeoutError, subprocess.TimeoutExpired):
            return "timeout", None
        except OverflowError:
            return "output_limit", None
        except OSError as exc:
            raise LLMError("sandbox_unavailable") from exc
        finally:
            if child is not None and child.returncode != 0:
                try:
                    removed = subprocess.run(
                        [*self.base_command, "rm", "-f", name], env=self.env, capture_output=True, timeout=4,
                    )
                    if removed.returncode and b"No such container" not in removed.stderr:
                        raise LLMError("sandbox_cleanup_failed")
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise LLMError("sandbox_cleanup_failed") from exc

    @staticmethod
    def _read_output(stream, deadline):
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(stream, selectors.EVENT_READ)
            while True:
                left = deadline - monotonic()
                if left <= 0 or not selector.select(left):
                    raise TimeoutError
                chunk = os.read(stream.fileno(), MAX_OUTPUT + 1)
                if not chunk:
                    return bytes(data)
                data.extend(chunk)
                if len(data) > MAX_OUTPUT:
                    raise OverflowError
