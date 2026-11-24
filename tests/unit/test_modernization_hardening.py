"""Tests for /readyz, Alembic migrations, Pod Security Standards, PDB guard, and CRD CEL rules."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest
import yaml
from pipecat_k8s_common.crd import PipecatAgentSpec
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import Base, SessionStore
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_operator.pod_builder import build_agent_pod_manifest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART_DIR = REPO_ROOT / "charts" / "pipecat-kubernetes"


class _DummyK8s:
    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_gateway_readyz_reports_healthy_and_degraded(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'readyz.db'}")
    settings = GatewaySettings(
        auth_mode="optional",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings,
        redis_client=redis,
        k8s_client=_DummyK8s(),  # type: ignore[arg-type]
        session_store=store,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ok = await client.get("/readyz")
            assert ok.status_code == 200
            assert ok.json() == {
                "status": "ready",
                "checks": {"redis": "ok", "database": "ok"},
            }

            # Simulate Redis outage -> 503 not_ready
            app.state.ctx.redis.ping = AsyncMock(side_effect=ConnectionError("redis down"))
            degraded = await client.get("/readyz")
            assert degraded.status_code == 503
            body = degraded.json()
            assert body["status"] == "not_ready"
            assert body["checks"]["redis"].startswith("error:")
            assert body["checks"]["database"] == "ok"

    await redis.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_alembic_fresh_and_legacy_db_adoption(tmp_path: Path) -> None:
    # 1. Fresh DB gets migrated and stamped at head
    fresh_url = f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}"
    store = SessionStore(fresh_url)
    await store.init_db()
    async with store.engine.connect() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        assert {
            "sessions",
            "users",
            "api_keys",
            "audit_logs",
            "projects",
            "webhooks",
            "agent_revisions",
            "org_quotas",
            "scim_tokens",
            "session_events",
            "alembic_version",
        } <= tables
        rev = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert rev == "0004_api_key_owner"
    await store.close()

    # 2. Pre-Alembic DB created via Base.metadata.create_all is stamped cleanly without errors
    legacy_url = f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}"
    raw_engine = create_async_engine(legacy_url, future=True)
    async with raw_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await raw_engine.dispose()

    legacy_store = SessionStore(legacy_url)
    await legacy_store.init_db()
    async with legacy_store.engine.connect() as conn:
        rev = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert rev == "0004_api_key_owner"
    await legacy_store.close()


def test_agent_pod_builder_sets_run_as_non_root() -> None:
    pod = build_agent_pod_manifest(
        agent_name="voice-bot",
        namespace="pipecat-agents",
        revision="abc12345",
        spec=PipecatAgentSpec(image="repo/bot:v1"),
    )
    assert pod["spec"]["securityContext"]["runAsNonRoot"] is True
    assert pod["spec"]["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    container_sc = pod["spec"]["containers"][0]["securityContext"]
    assert container_sc["allowPrivilegeEscalation"] is False
    assert container_sc["capabilities"]["drop"] == ["ALL"]


def test_crd_includes_cel_scaling_validation() -> None:
    crd = yaml.safe_load((CHART_DIR / "crds" / "pipecatagent-crd.yaml").read_text())
    spec_props = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"][
        "properties"
    ]
    validations = spec_props["scaling"]["x-kubernetes-validations"]
    assert any("self.maxAgents >= self.minAgents" in v["rule"] for v in validations)
    assert spec_props["runnerPort"]["maximum"] == 65535


# helm template has no cluster access: productionGuard requires an explicit client-side render
# with every otherwise-generated secret supplied (E3; see tests/unit/test_chart_guards.py).
_CLIENT_SIDE_RENDER = [
    "--set", "global.clientSideRender=true",
    "--set", "networkPolicy.apiServerCidrs[0]=172.18.0.2/32",
    "--set", "gateway.existingSecret=pipecat-app",
    "--set", f"gateway.proxySharedSecret={'a' * 48}",
    "--set", f"livekit.apiKey=API{'b' * 16}",
    "--set", f"livekit.apiSecret={'c' * 48}",
    "--set", f"redis.password={'d' * 48}",
    "--set", f"coturn.sharedSecret={'e' * 48}",
]


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm binary not available")
def test_helm_restricted_pod_security_pdb_and_egress_shm() -> None:
    res = subprocess.run(
        [
            "helm",
            "template",
            "sec",
            str(CHART_DIR),
            "--set",
            "coturn.enabled=true",
            "--set",
            "livekitSip.enabled=true",
            "--set",
            "livekitEgress.enabled=true",
            *_CLIENT_SIDE_RENDER,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]

    deployments = [d for d in docs if d.get("kind") == "Deployment"]
    assert len(deployments) >= 7
    for dep in deployments:
        name = dep["metadata"]["name"]
        pod_spec = dep["spec"]["template"]["spec"]
        pod_sc = pod_spec.get("securityContext", {})
        assert pod_sc.get("runAsNonRoot") is True, f"{name} missing pod runAsNonRoot"
        assert pod_sc.get("seccompProfile", {}).get("type") == "RuntimeDefault", (
            f"{name} missing seccompProfile"
        )
        for c in pod_spec["containers"]:
            c_sc = c.get("securityContext", {})
            assert c_sc.get("allowPrivilegeEscalation") is False, (
                f"{name}/{c['name']} allowPrivilegeEscalation"
            )
            assert c_sc.get("capabilities", {}).get("drop") == ["ALL"], (
                f"{name}/{c['name']} drop ALL"
            )

    # Gateway readiness probe hits /readyz and dashboard disables automountServiceAccountToken
    gw = next(d for d in deployments if d["metadata"]["name"] == "sec-gateway")
    assert (
        gw["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["httpGet"]["path"]
        == "/readyz"
    )
    dash = next(d for d in deployments if d["metadata"]["name"] == "sec-dashboard")
    assert dash["spec"]["template"]["spec"]["automountServiceAccountToken"] is False

    # LiveKit Egress mounts /dev/shm emptyDir Memory
    egress = next(d for d in deployments if d["metadata"]["name"] == "sec-livekit-egress")
    shm_vol = next(v for v in egress["spec"]["template"]["spec"]["volumes"] if v["name"] == "dshm")
    assert shm_vol["emptyDir"]["medium"] == "Memory"

    # PDB: default gateway.replicas=1 omits gateway PDB; replicas=2 renders it
    pdbs_single = [d for d in docs if d.get("kind") == "PodDisruptionBudget"]
    assert [p["metadata"]["name"] for p in pdbs_single] == ["sec-active-agents"]
    assert pdbs_single[0]["spec"]["unhealthyPodEvictionPolicy"] == "AlwaysAllow"

    res_ha = subprocess.run(
        [
            "helm",
            "template",
            "ha",
            str(CHART_DIR),
            "--set",
            "gateway.replicas=2",
            # H11: SQLite on a RWO volume forces one replica; HA needs an external DB
            "--set",
            "gateway.databaseUrl=postgresql+asyncpg://pipecat:pw@db:5432/pipecat",
            *_CLIENT_SIDE_RENDER,
            "--show-only",
            "templates/pdb.yaml",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    pdbs_ha = [d for d in yaml.safe_load_all(res_ha.stdout) if d]
    assert {p["metadata"]["name"] for p in pdbs_ha} == {"ha-gateway", "ha-active-agents"}
