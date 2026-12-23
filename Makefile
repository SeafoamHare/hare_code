.PHONY: check lint fmt type test test-unit test-integration test-e2e live docs docs-check verify image up down smoke k8s-up k8s-token k8s-ca k8s-forward k8s-down k8s-smoke deploy-check infra-check cloud-up cloud-down cloud-kubeconfig cloud-token cloud-llm-key cloud-allow-ip cloud-argocd cloud-smoke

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

# Container lifecycle (docs/design/cloud-native.md).
# `down` intentionally preserves the `hare-data` volume (sessions, tasks, memory).
image:
	docker compose build

up:
	docker compose up -d --build --wait --wait-timeout 30

down:
	docker compose down

smoke:
	bash scripts/smoke.sh

# Local Kubernetes lifecycle (docs/design/cloud-native-phase2.md, cloud-native-phase3.md).
# All kubectl/helm calls pin --context/--kube-context explicitly to kind-$(K8S_CLUSTER).
K8S_CLUSTER ?= hare
K8S_CONTEXT = kind-$(K8S_CLUSTER)
K8S_NAMESPACE ?= hare
K8S_RELEASE ?= hare-core
K8S_PORT ?= 7437
K8S_CHART := deploy/charts/hare-core
K8S_KIND_CONFIG := deploy/kind/cluster.yaml
K8S_AUTH_SECRET ?= hare-auth
K8S_CA_FILE ?= hare-ca.crt
K8S_TOKEN_ENV = CONTEXT=$(K8S_CONTEXT) NAMESPACE=$(K8S_NAMESPACE) RELEASE=$(K8S_RELEASE) \
	SECRET=$(K8S_AUTH_SECRET) TOKEN_NAME="$(TOKEN_NAME)"
# Whose token k8s-token and cloud-token make (docs/adr/0014-sessions-have-an-owner.md).
TOKEN_NAME ?= default

# Order matters: the Gateway before the route that attaches to it, and the token Secret
# before the Pod that mounts it (a new one is printed once when it is missing).

k8s-up:
	@set -eu; \
	if ! kind get clusters | grep -qx '$(K8S_CLUSTER)'; then \
		kind create cluster --name $(K8S_CLUSTER) --config $(K8S_KIND_CONFIG); \
	fi; \
	CONTEXT=$(K8S_CONTEXT) bash scripts/k8s-gateway.sh; \
	kubectl --context $(K8S_CONTEXT) create namespace $(K8S_NAMESPACE) --dry-run=client -o yaml \
		| kubectl --context $(K8S_CONTEXT) apply -f -; \
	kubectl --context $(K8S_CONTEXT) label namespace $(K8S_NAMESPACE) \
		pod-security.kubernetes.io/enforce=restricted hare-code/gateway-routes=allowed --overwrite; \
	if ! kubectl --context $(K8S_CONTEXT) -n $(K8S_NAMESPACE) get secret $(K8S_AUTH_SECRET) >/dev/null 2>&1; then \
		$(K8S_TOKEN_ENV) bash scripts/k8s-token.sh; \
	fi; \
	docker build -t hare-core:local .; \
	tag="local-$$(docker image inspect --format '{{.Id}}' hare-core:local | sed 's/^sha256://' | cut -c1-12)"; \
	docker tag hare-core:local "hare-core:$$tag"; \
	kind load docker-image "hare-core:$$tag" --name $(K8S_CLUSTER); \
	helm --kube-context $(K8S_CONTEXT) upgrade --install $(K8S_RELEASE) $(K8S_CHART) \
		--namespace $(K8S_NAMESPACE) --set-string image.tag="$$tag" --wait --timeout 3m $(HELM_ARGS)

# A new token replaces TOKEN_NAME's old one; it is printed once (or written to TOKEN_OUT).
k8s-token:
	@$(K8S_TOKEN_ENV) bash scripts/k8s-token.sh

# The CA that signed the Gateway's certificate, for `hare --ca-file`. Public, not a secret.
k8s-ca:
	@kubectl --context $(K8S_CONTEXT) -n cert-manager get secret hare-ca -o jsonpath='{.data.ca\.crt}' \
		| base64 -d >$(K8S_CA_FILE)
	@echo "Wrote $(K8S_CA_FILE)"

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

# Static checks of deploy/: the chart with the values of kind and of AKS, and the platform
# versions, which are written once for each.
deploy-check:
	helm lint --strict $(K8S_CHART)
	helm lint --strict $(K8S_CHART) --set sandbox.enabled=true
	helm lint --strict $(K8S_CHART) --values deploy/envs/aks/hare-core.yaml
	helm lint --strict $(K8S_CHART) --values deploy/envs/aks/hare-core.yaml --set sandbox.enabled=true
	bash scripts/check-platform-versions.sh

# Azure lifecycle (docs/design/cloud-native-phase4.md). Terraform runs with your own
# `az login`, never in CI, and asks before it changes anything.
CLOUD_CONTEXT ?= hare-aks
# Where cloud-up and cloud-token write a new token, over the old one. `make cloud-smoke`
# reads it from there. Another person's goes to a file of its own (~/.hare/token-amy), so it
# does not replace yours. Empty (`TOKEN_OUT= make cloud-token`) prints it instead. The k8s-*
# targets do not use this default.
TOKEN_OUT ?= $(HOME)/.hare/token$(if $(filter-out default,$(TOKEN_NAME)),-$(TOKEN_NAME))

# Static checks only: no Azure credentials, no backend. CI also runs `trivy config`.
infra-check:
	terraform fmt -check -recursive infra
	@set -eu; for dir in infra/bootstrap infra/aks; do \
		echo "== $$dir"; \
		terraform -chdir=$$dir init -backend=false -input=false -lockfile=readonly >/dev/null; \
		terraform -chdir=$$dir validate; \
	done

# Costs money until `make cloud-down`. A new Key Vault means a new token, in TOKEN_OUT.
cloud-up:
	@TOKEN_NAME="$(TOKEN_NAME)" TOKEN_OUT="$(TOKEN_OUT)" bash scripts/cloud-up.sh

cloud-down:
	@bash scripts/cloud-down.sh

# Adds the context $(CLOUD_CONTEXT) to ~/.kube/config and makes it the current one.
cloud-kubeconfig:
	@CONTEXT=$(CLOUD_CONTEXT) bash scripts/cloud-kubeconfig.sh

# A new token replaces TOKEN_NAME's old one, in the cluster and in TOKEN_OUT.
cloud-token:
	@CONTEXT=$(CLOUD_CONTEXT) TOKEN_NAME="$(TOKEN_NAME)" TOKEN_OUT="$(TOKEN_OUT)" \
		bash scripts/cloud-token.sh

# Upload NVIDIA_API_KEY from .env.
cloud-llm-key:
	@CONTEXT=$(CLOUD_CONTEXT) bash scripts/cloud-llm-key.sh

# Let the addresses in infra/bootstrap/allowed-ips, and no others, reach hare-core.
cloud-allow-ip:
	@CONTEXT=$(CLOUD_CONTEXT) bash scripts/cloud-allow-ip.sh

# Checks the live hare-core over its public domain, and restarts it once. Not for CI.
cloud-smoke:
	@CONTEXT=$(CLOUD_CONTEXT) bash scripts/smoke-cloud.sh

# Argo CD is not exposed; this is the way to its UI, https://localhost:8080, user admin.
# The first password is in the Secret argocd-initial-admin-secret: change it, then delete
# the Secret.
cloud-argocd:
	kubectl --context $(CLOUD_CONTEXT) -n argocd port-forward svc/argocd-server 8080:443
