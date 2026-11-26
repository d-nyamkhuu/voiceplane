SHELL := /bin/bash
UV ?= uv
PYTHON ?= 3.12
VENV := .venv
PYTEST := $(VENV)/bin/pytest
CLUSTER_NAME ?= voiceplane
IMAGE_TAG ?= dev

.PHONY: install test test-unit test-integration lint dashboard-build helm-lint docker-build kind-up kind-e2e kind-e2e-enterprise kind-e2e-ui kind-down clean

# uv workspace (root pyproject.toml + uv.lock): every package editable, plus the dev group.
install:
	$(UV) sync --locked --python $(PYTHON)

test:
	$(PYTEST) -v

test-unit:
	$(PYTEST) tests/unit -v

test-integration:
	$(PYTEST) tests/integration -v

lint:
	$(VENV)/bin/ruff check packages tests examples scripts

dashboard-build:
	cd dashboard && npm ci && npm run build

helm-lint:
	helm lint charts/voiceplane \
		--set global.clientSideRender=true \
		--set gateway.existingSecret=ci-secret \
		--set "networkPolicy.apiServerCidrs[0]=10.0.0.1/32" \
		--set gateway.proxySharedSecret=ci-proxy-secret-0123456789abcdef \
		--set livekit.apiKey=lkkey123456 \
		--set livekit.apiSecret=lksecret0123456789abcdefghijklmnop \
		--set redis.password=redispass0123456789abcdefghijklmnop

docker-build:
	for target in runner-base operator gateway; do \
		docker build --target $$target -t voiceplane/$$target:$(IMAGE_TAG) -f deploy/docker/python.Dockerfile . || exit 1; \
	done
	docker build -t voiceplane/dashboard:$(IMAGE_TAG) -f dashboard/Dockerfile .
	docker build --build-arg RUNNER_BASE=voiceplane/runner-base:$(IMAGE_TAG) -t voiceplane/example-livekit-agent:$(IMAGE_TAG) -f examples/livekit-agent/Dockerfile .

kind-up:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) bash deploy/kind/scripts/kind-up.sh

kind-e2e:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) bash deploy/kind/scripts/kind-e2e.sh

kind-e2e-enterprise:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) bash deploy/kind/scripts/kind-e2e-enterprise.sh

# Playwright browser suite against the running kind release (run kind-e2e-enterprise first).
kind-e2e-ui:
	bash deploy/kind/scripts/kind-e2e-ui.sh

kind-down:
	kind delete cluster --name $(CLUSTER_NAME)

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache dashboard/dist
