.PHONY: sync migrate seed test lint format-check typecheck check run-api run-voice unhide-venv bare-import-check

unhide-venv:
	@if [ "$$(uname -s)" = "Darwin" ] && [ -d .venv ]; then \
		chflags -R nohidden .venv 2>/dev/null || true; \
	fi

sync:
	uv sync
	@$(MAKE) unhide-venv

bare-import-check: unhide-venv
	uv run --no-sync python -c "import medicall_voice, medicall_api; print('BARE_IMPORTS_OK')"

migrate:
	uv run alembic -c services/api/alembic.ini upgrade head

seed:
	uv run python -m medicall_api.db.seed

test:
	uv run pytest -v

lint:
	uv run ruff check services/api services/voice-worker tests

format-check:
	uv run ruff format --check services/api services/voice-worker tests

typecheck:
	uv run mypy services/api/src services/voice-worker/src

check: lint format-check typecheck test

run-api:
	uv run uvicorn medicall_api.main:app --host 127.0.0.1 --port 8000 --reload

run-voice:
	uv run uvicorn medicall_voice.main:app --host 127.0.0.1 --port 8001 --reload
