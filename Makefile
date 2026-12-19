.PHONY: check lint fmt type test test-unit test-integration test-e2e live docs docs-check verify image up down smoke k8s-up k8s-forward k8s-down k8s-smoke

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

# Local Kubernetes lifecycle (Phase 2 of docs/design/cloud-native-phase2.md).
# All kubectl/helm calls pin --context/--kube-context explicitly to kind-$(K8S_CLUSTER).
K8S_CLUSTER ?= hare
K8S_CONTEXT = kind-$(K8S_CLUSTER)
K8S_NAMESPACE ?= hare
K8S_RELEASE ?= hare-core
K8S_PORT ?= 7437
K8S_CHART := deploy/charts/hare-core
K8S_KIND_CONFIG := deploy/kind/cluster.yaml

k8s-up:
	@set -eu; \
	if ! kind get clusters | grep -qx '$(K8S_CLUSTER)'; then \
		kind create cluster --name $(K8S_CLUSTER) --config $(K8S_KIND_CONFIG); \
	fi; \
	docker build -t hare-core:local .; \
	tag="local-$$(docker image inspect --format '{{.Id}}' hare-core:local | sed 's/^sha256://' | cut -c1-12)"; \
	docker tag hare-core:local "hare-core:$$tag"; \
	kind load docker-image "hare-core:$$tag" --name $(K8S_CLUSTER); \
	kubectl --context $(K8S_CONTEXT) create namespace $(K8S_NAMESPACE) --dry-run=client -o yaml \
		| kubectl --context $(K8S_CONTEXT) apply -f -; \
	kubectl --context $(K8S_CONTEXT) label namespace $(K8S_NAMESPACE) \
		pod-security.kubernetes.io/enforce=restricted --overwrite; \
	helm --kube-context $(K8S_CONTEXT) upgrade --install $(K8S_RELEASE) $(K8S_CHART) \
		--namespace $(K8S_NAMESPACE) --set-string image.tag="$$tag" --wait --timeout 3m $(HELM_ARGS)

k8s-forward:
	kubectl --context $(K8S_CONTEXT) -n $(K8S_NAMESPACE) port-forward pod/$(K8S_RELEASE)-0 $(K8S_PORT):7437

k8s-down:
	@set -eu; \
	if ! kind get clusters | grep -qx '$(K8S_CLUSTER)'; then \
		echo "kind cluster '$(K8S_CLUSTER)' does not exist."; \
		exit 0; \
	fi; \
	echo "WARNING: This deletes kind cluster '$(K8S_CLUSTER)' and all PVCs (sessions, tasks, memory, workspace)."; \
	printf "Continue? [y/N] "; \
	read -r ans; \
	case "$$ans" in \
		y|Y|yes|YES) kind delete cluster --name $(K8S_CLUSTER) ;; \
		*) echo "Aborted." ;; \
	esac

k8s-smoke:
	bash scripts/smoke-k8s.sh
