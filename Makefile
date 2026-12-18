.PHONY: check lint fmt type test test-unit test-integration test-e2e live docs docs-check verify image up down smoke

# Run quick local checks. Stops at the first failure.
check: lint type test

lint:
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .

# Auto-fix lint issues and reformat.
fmt:
	uv run ruff check --fix .
	uv run ruff format .

type:
	uv run --frozen mypy

test:
	uv run --frozen pytest

test-unit:
	uv run --frozen pytest tests/unit

test-integration:
	uv run --frozen pytest tests/integration

# Only e2e starts real hare-core / hare processes: signals, exit codes, entry points.
test-e2e:
	uv run --frozen pytest tests/e2e

# Only the tests marked live_api: they call a real LLM (NVIDIA NIM), so they need
# NVIDIA_API_KEY (environment or .env) and the network, and cost tokens. Never part of
# check or verify, where they are skipped.
live:
	uv run pytest -m live_api -v

# Regenerate docs/WIRE_PROTOCOL.md after changing anything in src/hare_code/protocol.
docs:
	uv run python scripts/gen_protocol_doc.py

docs-check:
	uv run --frozen python scripts/gen_protocol_doc.py --check

# Acceptance gate for every stage.
# --locked verifies pyproject.toml and uv.lock are in sync before installing;
# each check target then runs with --frozen to reuse the synced venv without rewriting uv.lock.
verify:
	uv sync --locked
	$(MAKE) lint
	$(MAKE) type
	$(MAKE) test-unit
	$(MAKE) test-integration
	$(MAKE) test-e2e
	$(MAKE) docs-check

# Container lifecycle (Phase 1 of docs/design/cloud-native.md).
# `down` intentionally preserves the `hare-data` volume (sessions, tasks, memory).
image:
	docker compose build

up:
	docker compose up -d --build --wait --wait-timeout 30

down:
	docker compose down

smoke:
	bash scripts/smoke.sh
