# Передача проекта

Текущий презентационный интерфейс и запуск описаны в [DEMO_RUNBOOK](DEMO_RUNBOOK.md). Ниже сохранены низкоуровневые команды для диагностики и воспроизведения отдельных этапов.

Установка и команды показа находятся в [README](README.md). Для разбора переходов используйте напечатанный CLI журнал или `Store.events(task_id)`. Код переходов сосредоточен в `pipeline/orchestrator.py`, таблица допустимых маршрутов — в `pipeline/policy.py`, снимки — в `pipeline/git_snapshot.py`.

## Живой Architect

Установите обновлённые зависимости. Узнайте точный ID в `GET http://127.0.0.1:8001/v1/models` с действующим локальным Bearer-ключом, если он включён. Передайте ключ процессу через `OMLX_API_KEY`. Три встроенных задачи запускаются последовательно.

```sh
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pipeline.live_demo --model Qwen4-35B-A3B-oQ4e-mtp
```

Команда печатает JSONL с результатом каждой задачи. Для одной задачи добавьте `slug`, `inventory` или `cache`. План сохраняется в SQLite, разработка и приёмка не запускаются. Подтверждённый прогон находится в `evidence/omlx-planning.jsonl`. Статус и трактовка метрик описаны в [STATUS](STATUS.md).

## Сценарный конвейер

Для показа используйте отдельное окно терминала для подтверждения. Сохраните четыре значения из вывода демо и проверьте `greeting.txt` в каталоге `repo` рядом с БД. При аварии используйте `resume` и ту же БД.

## Сквозной живой цикл

Требуется доступный локальный Docker Desktop через `/var/run/docker.sock` и ранее загруженный `python:3.10-slim`. Тег разрешается в локальный image ID. Перед запуском настройте `OMLX_API_KEY` в окружении.

```sh
runs=$(mktemp -d)
.venv/bin/python -m pipeline.live_cycle "$runs/A" --scenario A --model Qwen4-35B-A3B-oQ4e-mtp
.venv/bin/python -m pipeline.live_cycle "$runs/B" --scenario B --model Qwen4-35B-A3B-oQ4e-mtp
.venv/bin/python -m pipeline.live_cycle "$runs/C" --scenario C --model Qwen4-35B-A3B-oQ4e-mtp
```

Возобновление использует тот же каталог, например `.venv/bin/python -m pipeline.live_cycle "$runs/B"`. Автоматическое возобновление терминального BLOCKED/FAILED не предусмотрено. После диагностики можно создать новую задачу в новом каталоге. При необходимости перед первым запуском укажите `--budget` и `--timeout` для всей задачи или `--role-config` для JSON-объекта с ключами `architect`, `developer`, `qa`, `reviewer`. Каждая роль принимает `budget`, `max_tokens`, `thinking`, `timeout`.

Для ручной приёмки проверьте `candidate.diff`, отчёты тестов и ревью. Подставьте из `summary.json` ID задачи, SHA и digest из `task.development.snapshot`.

```sh
.venv/bin/python -m pipeline approve "$runs/A/task.sqlite3" "$TASK" --actor "$USER" --sha "$SHA" --digest "$DIGEST"
```

Живой запуск пишет `requirements.txt`, `plan.json`, `candidate.diff`, `tools.jsonl`, результаты каждой стадии и `summary.json`. Итоговый JSON содержит переходы, время, число циклов, использование токенов по ролям и состояние.
