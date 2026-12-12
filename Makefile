.PHONY: install test sync clean

install:
	uv tool install --force --no-cache .

test:
	uv run pytest

sync:
	uv sync --extra dev

clean:
	rm -rf .venv/ .venv-dev/ __pycache__/ .pytest_cache/ .ruff_cache/
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
