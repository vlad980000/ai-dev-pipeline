# AI Dev Pipeline

Локальный конвейер разработки с программным оркестратором. MVP‑01 демонстрирует жизненный цикл задачи, возврат на доработку, сохранение состояния и ручную приёмку. Дедлайн MVP — 8 декабря 2026 года.

## Презентационный запуск

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
scripts/demo.sh start
scripts/demo.sh demo
scripts/demo.sh replay
~~~

[Консоль](http://127.0.0.1:8765/) · [Порядок запуска](DEMO_RUNBOOK.md) · [Выступление на 15 минут](PRESENTATION.md) · [Дорожная карта](PRODUCTION_ROADMAP.md)

## Детерминированный CLI

Требуются Python 3.11+, Git и локальная файловая система macOS или Linux.

```sh
cd ~/Projects/ai-dev-pipeline
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
.venv/bin/python -m pipeline demo
```

Демо создаёт временный Git-репозиторий и SQLite-базу рядом с ним. Адаптеры этой команды детерминированы и выполняются локально. CLI выводит журнал, путь к БД, ID задачи, SHA и отпечаток рабочего дерева. Последнее состояние без отдельной команды — `AWAITING_APPROVAL`.

Для завершения подставьте напечатанные значения вместо переменных. Выполняйте команду после проверки кандидата.

```sh
.venv/bin/python -m pipeline approve "$DB" "$TASK" --actor "$USER" --sha "$SHA" --digest "$DIGEST"
```

Для продолжения прерванного демо с той же базой используйте `.venv/bin/python -m pipeline resume "$DB" "$TASK"`. Сохраните путь к временному каталогу до конца показа.

[Требования](REQUIREMENTS.md) · [Архитектура](ARCHITECTURE.md) · [Этапы](TASKS.md) · [Статус](STATUS.md) · [Передача](HANDOFF.md) · [Решения](DECISIONS.md)

Для живого прогона только Architect через oMLX см. [инструкции](HANDOFF.md#живой-architect).

Сквозной прогон с Qwen и Docker запускается отдельно. См. [инструкции живого цикла](HANDOFF.md#сквозной-живой-цикл).
