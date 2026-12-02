.PHONY: check lint fmt type test

# Run everything CI would run. Stops at the first failure.
check: lint type test

lint:
	uv run ruff check .
	uv run ruff format --check .

# Auto-fix lint issues and reformat.
fmt:
	uv run ruff check --fix .
	uv run ruff format .

type:
	uv run mypy

test:
	uv run pytest
