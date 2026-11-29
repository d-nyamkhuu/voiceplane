SHELL := /bin/bash
UV ?= uv
PYTHON ?= 3.12
VENV := .venv
PYTEST := $(VENV)/bin/pytest
CLUSTER_NAME ?= voiceplane
IMAGE_TAG ?= dev

.PHONY: install test test-unit test-integration lint dashboard-build helm-deps-check helm-lint docker-build kind-up kind-e2e kind-e2e-enterprise kind-e2e-ui kind-down gke-e2e gke-e2e-down eks-e2e eks-e2e-down clean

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
	$(VENV)/bin/ruff format --check packages tests examples scripts

dashboard-build:
	cd dashboard && npm ci --ignore-scripts && npm run build

# Offline (helm lint / template) profiles: a declared client-side render with every secret given.
HELM_CHART := charts/voiceplane
HELM_REDIS_PW := redispass0123456789abcdefghijklmnop
HELM_LK_SECRET := lksecret0123456789abcdefghijklmnop
HELM_BASE := --set platform.clientSideRender=true \
	--set gateway.existingSecret=ci-secret \
	--set "networkPolicy.apiServerCidrs[0]=10.0.0.1/32" \
	--set livekit.apiSecret=$(HELM_LK_SECRET) \
	--set redis.password=$(HELM_REDIS_PW)
# Every optional component: Postgres, SIP, egress (GCS), coturn TLS, HTTPRoutes, monitoring.
HELM_FULL := $(HELM_BASE) \
	--set "networkPolicy.dns.nodeLocalCidrs[0]=169.254.20.10/32" \
	--set postgresql.enabled=true \
	--set postgresql.auth.password=pgpass0123456789abcdefghijklmnop \
	--set postgresql.auth.postgresPassword=pgadmin0123456789abcdefghijklmnop \
	--set gateway.replicas=2 \
	--set gateway.recordingStorage.backend=gcs \
	--set gateway.recordingStorage.gcs.bucket=voiceplane-recordings \
	--set coturn.enabled=true \
	--set coturn.sharedSecret=turnsecret0123456789abcdefghijklmnop \
	--set coturn.tls.enabled=true \
	--set coturn.tls.secretName=coturn-tls \
	--set sip.enabled=true \
	--set egress.enabled=true \
	--set egress.egress.api_secret=$(HELM_LK_SECRET) \
	--set egress.egress.redis.password=$(HELM_REDIS_PW) \
	--set egress.egress.storage.gcp.bucket=voiceplane-recordings \
	--set livekit-server.livekit.redis.address=voiceplane-valkey:6379 \
	--set livekit-server.livekit.redis.password=$(HELM_REDIS_PW) \
	--set livekit-server.replicaCount=2 \
	--set gateway.httpRoute.enabled=true \
	--set "gateway.httpRoute.parentRefs[0].name=main-gateway" \
	--set livekit.httpRoute.enabled=true \
	--set "livekit.httpRoute.parentRefs[0].name=main-gateway" \
	--set observability.serviceMonitor.enabled=true \
	--set observability.prometheusRule.enabled=true
# Mode C: no bundled LiveKit server; the gateway talks to an external one.
HELM_MODE_C := $(HELM_BASE) \
	--set livekit-server.enabled=false \
	--set livekit.apiKey=APIexternal \
	--set livekit.clientUrl=wss://livekit.example.com \
	--set livekit.internalUrl=wss://livekit.example.com

# The vendored dependencies (charts/*.tgz, charts/postgresql) must match Chart.lock.
helm-deps-check:
	helm dependency list $(HELM_CHART) | awk 'NR > 1 && NF && $$NF != "ok" && $$NF != "unpacked" { print "dependency out of date:", $$0; bad = 1 } END { exit bad }'

# helm lint renders as release "test-release" and only logs `fail` (as [INFO] Fail: lines, e.g.
# the release-name literal checks); the helm template renders below enforce every guard.
helm-lint: helm-deps-check
	helm lint $(HELM_CHART) $(HELM_BASE)
	helm lint $(HELM_CHART) $(HELM_FULL)
	helm lint $(HELM_CHART) $(HELM_MODE_C)
	helm template voiceplane $(HELM_CHART) -n voiceplane-system $(HELM_BASE) > /dev/null
	helm template voiceplane $(HELM_CHART) -n voiceplane-system $(HELM_FULL) > /dev/null
	helm template voiceplane $(HELM_CHART) -n voiceplane-system $(HELM_MODE_C) > /dev/null
	helm template voiceplane $(HELM_CHART) -n voiceplane-system $(HELM_BASE) -f deploy/kind/values-kind.yaml > /dev/null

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
	CLUSTER_NAME=$(CLUSTER_NAME) bash deploy/kind/scripts/kind-e2e-ui.sh

kind-down:
	kind delete cluster --name $(CLUSTER_NAME)

# Manual local cloud E2E runs (build & push images, create 3-node cluster + GCS/S3 bucket,
# run enterprise + keyless storage + Playwright UI + upgrade/rollback suites, then tear down).
# Pass KEEP_CLUSTER=1 to inspect after a run; tear down later with make gke-e2e-down / eks-e2e-down.
gke-e2e:
	bash deploy/cloud/gke-e2e.sh

gke-e2e-down:
	TEARDOWN_ONLY=1 bash deploy/cloud/gke-e2e.sh

eks-e2e:
	bash deploy/cloud/eks-e2e.sh

eks-e2e-down:
	TEARDOWN_ONLY=1 bash deploy/cloud/eks-e2e.sh

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache dashboard/dist
