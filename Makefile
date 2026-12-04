.PHONY: check lint fmt type test docs verify-s0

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

# Regenerate docs/WIRE_PROTOCOL.md after changing anything in src/hare_code/protocol.
docs:
	uv run python scripts/gen_protocol_doc.py

# S0 acceptance gate. --frozen everywhere: install exactly what uv.lock pins, never rewrite it.
verify-s0:
	uv sync --frozen
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .
	uv run --frozen mypy
	uv run --frozen pytest tests/unit
	uv run --frozen pytest tests/integration
	# Only e2e starts real hare-core / hare processes: signals, exit codes, entry points.
	uv run --frozen pytest tests/e2e
	uv run --frozen python scripts/gen_protocol_doc.py --check
