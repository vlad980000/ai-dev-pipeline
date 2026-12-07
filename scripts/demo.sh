#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
project="$PWD"
export PIPELINE_ROOT="${PIPELINE_ROOT:-$project/.demo}"
export PIPELINE_PORT="${PIPELINE_PORT:-8765}"
export PIPELINE_MODEL="${PIPELINE_MODEL:-Qwen4-35B-A3B-oQ4e-mtp}"
export PIPELINE_URL="http://127.0.0.1:$PIPELINE_PORT"
python="$project/.venv/bin/python"
pidfile="$PIPELINE_ROOT/api.pid"
relay="ai-pipeline-n8n-relay"
umask 077

ensure_keys() {
  "$python" - <<'PY'
import os
from pathlib import Path
from secrets import token_urlsafe
root = Path(os.environ["PIPELINE_ROOT"])
root.mkdir(exist_ok=True, parents=True, mode=0o700)
for name in ("operator.token", "automation.token"):
    try:
        with (root / name).open("x") as stream:
            stream.write(token_urlsafe(32) + "\n")
    except FileExistsError:
        pass
PY
}

omlx_key() {
  if [[ -z "${OMLX_API_KEY:-}" ]]; then
    OMLX_API_KEY="$("$python" - <<'PY'
import json
from pathlib import Path
settings = Path.home() / ".omlx/settings.json"
if settings.exists():
    print(json.loads(settings.read_text()).get("auth", {}).get("api_key") or "")
PY
)"
    export OMLX_API_KEY
  fi
}

owned_pid() {
  [[ -f "$pidfile" ]] || return 1
  read -r api_pid < "$pidfile"
  [[ "$api_pid" =~ ^[0-9]+$ ]] || return 1
  ps -p "$api_pid" -o command= | grep -Fq -- "$python -m pipeline.api"
}

check() {
  omlx_key
  "$python" - <<'PY'
import os
import httpx
from pipeline.llm import OMLX_ENDPOINT
from pipeline.sandbox import DockerTests, Case
suite = DockerTests()
report = suite.run({"solution.py": "def probe(): return True\n"}, "solution", "probe",
                   (Case("docker", [], True),), time_left=lambda: 10)
if not report[0]["passed"]:
    raise SystemExit("Docker: проверка песочницы не прошла")
print("Docker: песочница доступна")
key = os.getenv("OMLX_API_KEY")
with httpx.Client(trust_env=False, follow_redirects=False, timeout=5) as client:
    response = client.get(OMLX_ENDPOINT + "/models", headers={"Authorization": "Bearer " + key} if key else {})
    if not response.is_success:
        raise SystemExit("oMLX: HTTP " + str(response.status_code))
    model = os.environ["PIPELINE_MODEL"]
    if model not in {item["id"] for item in response.json()["data"]}:
        raise SystemExit("oMLX: настроенная модель отсутствует")
    print("oMLX: " + model)
PY
}

case "${1:-status}" in
  start)
    ensure_keys
    if owned_pid; then printf '%s\n' "$PIPELINE_URL"; exit 0; fi
    if curl --noproxy '*' -fsS --max-time 2 "$PIPELINE_URL/health" >/dev/null 2>&1; then
      printf '%s\n' "Порт уже обслуживает другой процесс. Сначала остановите его или задайте PIPELINE_PORT." >&2
      exit 1
    fi
    check
    "$python" - <<'PYTHON'
import os
import subprocess
import sys
from pathlib import Path

root = Path(os.environ["PIPELINE_ROOT"])
with (root / "api.log").open("ab") as log:
    api = subprocess.Popen([sys.executable, "-m", "pipeline.api"], stdin=subprocess.DEVNULL,
                           stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
(root / "api.pid").write_text(f"{api.pid}\n")
PYTHON
    for attempt in {1..30}; do
      if curl --noproxy '*' -fsS --max-time 1 "$PIPELINE_URL/health" >/dev/null 2>&1; then
        printf '%s\n' "$PIPELINE_URL"; exit 0
      fi
      sleep 0.2
    done
    printf '%s\n' "API не запустился. Смотрите .demo/api.log." >&2
    exit 1
    ;;
  stop)
    if ! owned_pid; then printf '%s\n' "Управляемый API остановлен."; exit 0; fi
    kill -TERM "$api_pid"
    for attempt in {1..25}; do
      if ! owned_pid; then rm -f "$pidfile"; printf '%s\n' "API остановлен."; exit 0; fi
      sleep 0.2
    done
    printf '%s\n' "Остановка запрошена. Worker завершает текущий этап."
    ;;
  check) check ;;
  status)
    curl --noproxy '*' -fsS --max-time 3 "$PIPELINE_URL/health"
    printf '\n'
    curl --noproxy '*' -fsS --max-time 6 "$PIPELINE_URL/models"
    printf '\n'
    ;;
  demo)
    "$python" - <<'PY'
import os
from pathlib import Path
from uuid import uuid4
import httpx
root = Path(os.environ["PIPELINE_ROOT"])
url = os.environ["PIPELINE_URL"]
headers = {"Authorization": "Bearer " + (root / "operator.token").read_text().strip()}
with httpx.Client(base_url=url, trust_env=False, headers=headers) as client:
    response = client.post("/tasks", json={"scenario": "C"}, headers={"Idempotency-Key": uuid4().hex})
    response.raise_for_status()
    task = response.json()["id"]
    client.post(f"/tasks/{task}/start").raise_for_status()
    print(url + "/?task=" + task)
PY
    ;;
  replay) printf '%s\n' "$PIPELINE_URL/?replay=C-api-3" ;;
  n8n-link)
    if docker inspect "$relay" >/dev/null 2>&1; then
      printf '%s\n' "Relay уже существует. Проверьте его состояние через docker inspect."
      exit 0
    fi
    uplink="${PIPELINE_N8N_UPLINK:-support-presentation-n8n_support_uplink}"
    isolated="${PIPELINE_N8N_ISOLATED:-support-presentation-n8n_isolated}"
    docker run -d --name "$relay" --pull=never --network "$uplink" --read-only --user 65532:65532 \
      --cap-drop ALL --security-opt no-new-privileges --env PIPELINE_PORT \
      --label project=ai-dev-pipeline python:3.10-slim python -IB -c "$(cat scripts/n8n-relay.py)" >/dev/null
    docker network connect --alias ai-pipeline-control "$isolated" "$relay"
    ;;
  *) printf '%s\n' "Использование: scripts/demo.sh {start|stop|status|check|demo|replay|n8n-link}"; exit 2 ;;
esac
