SHELL := /bin/bash
UV ?= uv
PYTHON ?= 3.12
VENV := .venv
PYTEST := $(VENV)/bin/pytest
CLUSTER_NAME ?= pipecat-k8s
IMAGE_TAG ?= dev

.PHONY: install test test-unit test-integration lint dashboard-build helm-lint docker-build kind-up kind-e2e kind-down clean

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
	$(VENV)/bin/ruff check packages tests

dashboard-build:
	cd dashboard && npm install && npm run build

helm-lint:
	helm lint charts/pipecat-kubernetes

docker-build:
	for target in runner-base operator gateway; do \
		docker build --target $$target -t pipecat-k8s/$$target:$(IMAGE_TAG) -f deploy/docker/python.Dockerfile . || exit 1; \
	done
	docker build -t pipecat-k8s/dashboard:$(IMAGE_TAG) -f dashboard/Dockerfile .
	docker build --build-arg RUNNER_BASE=pipecat-k8s/runner-base:$(IMAGE_TAG) -t pipecat-k8s/example-livekit-agent:$(IMAGE_TAG) -f examples/livekit-agent/Dockerfile .

kind-up:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) bash deploy/kind/scripts/kind-up.sh

kind-e2e:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) bash deploy/kind/scripts/kind-e2e.sh

kind-down:
	kind delete cluster --name $(CLUSTER_NAME)

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache dashboard/dist
