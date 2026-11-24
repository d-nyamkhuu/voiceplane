SHELL := /bin/bash
PYTHON ?= $(shell which python3.12 || which python3)
VENV := .venv
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
CLUSTER_NAME ?= pipecat-k8s
IMAGE_TAG ?= dev

.PHONY: venv install test test-unit test-integration lint dashboard-build helm-lint docker-build kind-up kind-e2e kind-down clean

venv:
	$(PYTHON) -m venv $(VENV)
	$(PIP) install --upgrade pip

install: venv
	$(PIP) install -e packages/common -e packages/runner -e packages/operator -e packages/gateway -e packages/cli
	$(PIP) install pytest pytest-asyncio httpx "fakeredis[lua]" ruff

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
	docker build -t pipecat-k8s/runner-base:$(IMAGE_TAG) -f packages/runner/Dockerfile.base .
	docker build -t pipecat-k8s/operator:$(IMAGE_TAG) -f packages/operator/Dockerfile .
	docker build -t pipecat-k8s/gateway:$(IMAGE_TAG) -f packages/gateway/Dockerfile .
	docker build -t pipecat-k8s/dashboard:$(IMAGE_TAG) -f dashboard/Dockerfile .
	docker build -t pipecat-k8s/example-livekit-agent:$(IMAGE_TAG) -f examples/livekit-agent/Dockerfile .

kind-up:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) bash deploy/kind/scripts/kind-up.sh

kind-e2e:
	CLUSTER_NAME=$(CLUSTER_NAME) bash deploy/kind/scripts/kind-e2e.sh

kind-down:
	kind delete cluster --name $(CLUSTER_NAME)

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache dashboard/dist
