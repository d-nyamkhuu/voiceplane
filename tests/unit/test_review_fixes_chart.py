"""Chart regression tests for the 2026-11-27 review fixes (docs/review-findings-2026-11-27.md).

OPS-1..OPS-7, OPS-10, RES-2, RES-4, RES-5 and GW-4 (chart side), plus the kind E2E image preload.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from helm_render import (
    API_CIDR,
    CHART_DIR,
    GUARD_OFF,
    INFRA_SECRETS,
    ROOT,
    container,
    env,
    find,
    render,
    render_error,
    requires_helm,
    strong_secret,
)

EXT_DB = "gateway.databaseUrl=postgresql+asyncpg://vp:" + "x" * 32 + "@db.example:5432/vp"
S3 = ("gateway.recordingStorage.backend=s3", "gateway.recordingStorage.s3.bucket=rec")
PG = (
    "postgresql.enabled=true",
    f"postgresql.auth.password={strong_secret()}",
    f"postgresql.auth.postgresPassword={strong_secret()}",
    *S3,
)
HA_EXT = (EXT_DB, "gateway.replicas=3", *S3)


def _pod(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return find(docs, kind, name)["spec"]["template"]


# ------------------------------------------------------------------------------------- OPS-1


@requires_helm
def test_gateway_drains_calls_on_rollout() -> None:
    docs = render(*HA_EXT)
    dep = find(docs, "Deployment", "voiceplane-gateway")
    assert dep["spec"]["replicas"] == 3
    assert dep["spec"]["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": 0},
    }
    pod = dep["spec"]["template"]["spec"]
    assert pod["terminationGracePeriodSeconds"] == 600
    c = container(docs, "voiceplane-gateway")
    assert c["lifecycle"]["preStop"]["exec"]["command"] == [
        "sh",
        "-c",
        "python -m voiceplane_gateway.drain || sleep 5",
    ]
    assert env(c)["VOICEPLANE_SHUTDOWN_DRAIN_SECONDS"]["value"] == "585"


@requires_helm
@pytest.mark.parametrize(("grace", "drain"), [("3600", "3585"), ("30", "15"), ("10", "5")])
def test_drain_budget_follows_the_grace_period(grace: str, drain: str) -> None:
    docs = render(*HA_EXT, f"gateway.terminationGracePeriodSeconds={grace}")
    assert _pod(docs, "Deployment", "voiceplane-gateway")["spec"][
        "terminationGracePeriodSeconds"
    ] == int(grace)
    assert (
        env(container(docs, "voiceplane-gateway"))["VOICEPLANE_SHUTDOWN_DRAIN_SECONDS"]["value"]
        == drain
    )


@requires_helm
def test_single_sqlite_gateway_keeps_recreate_and_no_drain_hook() -> None:
    docs = render()
    dep = find(docs, "Deployment", "voiceplane-gateway")
    assert dep["spec"]["strategy"] == {"type": "Recreate"}
    assert "lifecycle" not in container(docs, "voiceplane-gateway")
    render_error(
        "gateway.deploymentStrategy.type=RollingUpdate", message="must be type Recreate with SQLite"
    )


# ------------------------------------------------------------------------- RES-2 / GW-4 probes


@requires_helm
def test_gateway_probe_timings_are_values() -> None:
    c = container(render(), "voiceplane-gateway")
    assert c["readinessProbe"] == {
        "httpGet": {"path": "/readyz", "port": "http"},
        "initialDelaySeconds": 2,
        "periodSeconds": 5,
        "timeoutSeconds": 5,
        "failureThreshold": 3,
    }
    assert c["startupProbe"]["periodSeconds"] * c["startupProbe"]["failureThreshold"] == 180
    c = container(
        render(
            "gateway.readinessProbe.failureThreshold=6",
            "gateway.readinessProbe.timeoutSeconds=10",
            "gateway.startupProbe.failureThreshold=300",
        ),
        "voiceplane-gateway",
    )
    assert c["readinessProbe"]["failureThreshold"] == 6
    assert c["readinessProbe"]["timeoutSeconds"] == 10
    assert c["startupProbe"]["failureThreshold"] == 300
    assert c["startupProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}


# ------------------------------------------------------------------------------------- RES-5


@requires_helm
def test_pool_sizes_reach_the_gateway() -> None:
    e = env(container(render(), "voiceplane-gateway"))
    assert e["VOICEPLANE_DB_POOL_SIZE"]["value"] == "5"
    assert e["VOICEPLANE_DB_MAX_OVERFLOW"]["value"] == "10"
    assert e["VOICEPLANE_REDIS_MAX_CONNECTIONS"]["value"] == "200"
    e = env(
        container(
            render(
                "gateway.dbPool.size=8",
                "gateway.dbPool.maxOverflow=4",
                "gateway.redisMaxConnections=500",
            ),
            "voiceplane-gateway",
        )
    )
    assert (e["VOICEPLANE_DB_POOL_SIZE"]["value"], e["VOICEPLANE_DB_MAX_OVERFLOW"]["value"]) == (
        "8",
        "4",
    )
    assert e["VOICEPLANE_REDIS_MAX_CONNECTIONS"]["value"] == "500"


@requires_helm
def test_bundled_postgres_max_connections_can_be_raised() -> None:
    conf = "postgresql.primary.extendedConfiguration=max_connections = 300"
    docs = render(*PG, "gateway.replicas=7", conf)
    cm = find(docs, "ConfigMap", "voiceplane-postgresql-configuration")
    assert "max_connections = 300" in cm["data"]["postgresql.conf"]


# ------------------------------------------------------------------------------------- RES-4


@requires_helm
@pytest.mark.parametrize(
    ("limit", "maxmemory"),
    [
        (None, 805306368),  # default 1Gi
        ("2Gi", 1610612736),
        ("1536Mi", 1207959552),
        ("2G", 1500000000),
    ],
)
def test_valkey_maxmemory_is_75_percent_of_the_limit(limit: str | None, maxmemory: int) -> None:
    sets = (f"valkey.resources.limits.memory={limit}",) if limit else ()
    docs = render(*sets)
    conf = find(docs, "ConfigMap", "voiceplane-valkey-config")["data"]["valkey.conf"]
    lines = conf.splitlines()
    assert "appendonly yes" in lines
    assert f"maxmemory {maxmemory}" in lines
    assert "maxmemory-policy noeviction" in lines
    dep = find(docs, "Deployment", "voiceplane-valkey")
    res = dep["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert res["limits"]["memory"] == (limit or "1Gi")
    if not limit:
        assert res["requests"]["memory"] == "1Gi"


# -------------------------------------------------------------------------------------- GW-4


@requires_helm
def test_migrations_job_runs_only_on_upgrade_with_postgres() -> None:
    upgrade = ("--is-upgrade",)
    docs = render(*HA_EXT, args=upgrade)
    job = find(docs, "Job", "voiceplane-gateway-migrations")
    meta = job["metadata"]["annotations"]
    assert meta["helm.sh/hook"] == "pre-upgrade"
    assert "before-hook-creation" in meta["helm.sh/hook-delete-policy"]
    assert job["spec"]["activeDeadlineSeconds"] == 600
    pod = job["spec"]["template"]
    # Never selected by the gateway Service / PDB / policies.
    assert pod["metadata"]["labels"]["app.kubernetes.io/component"] == "gateway-migrations"
    c = pod["spec"]["containers"][0]
    assert c["command"] == ["python", "-m", "voiceplane_gateway.migrations_runner"]
    assert env(c)["VOICEPLANE_DATABASE_URL"]["valueFrom"]["secretKeyRef"] == {
        "name": "voiceplane-migrations-db",
        "key": "databaseUrl",
    }
    hook_secret = find(docs, "Secret", "voiceplane-migrations-db")
    assert hook_secret["metadata"]["annotations"]["helm.sh/hook"] == "pre-upgrade"
    assert int(hook_secret["metadata"]["annotations"]["helm.sh/hook-weight"]) < 0
    assert "hook-failed" in hook_secret["metadata"]["annotations"]["helm.sh/hook-delete-policy"]
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert "envFrom" not in c  # the gateway-env ConfigMap is still the old one at hook time
    gw_sel = find(docs, "Service", "voiceplane-gateway")["spec"]["selector"]
    assert not gw_sel.items() <= pod["metadata"]["labels"].items()
    # Its NetworkPolicy is a hook too (it must exist before the Job, the release's own come later).
    np = find(docs, "NetworkPolicy", "voiceplane-gateway-migrations")
    assert np["metadata"]["annotations"]["helm.sh/hook"] == "pre-upgrade"
    assert int(np["metadata"]["annotations"]["helm.sh/hook-weight"]) < 0

    names = {(d["kind"], d["metadata"]["name"]) for d in render(*HA_EXT)}
    assert ("Job", "voiceplane-gateway-migrations") not in names  # fresh install / GitOps
    assert not [d for d in render(args=upgrade) if d["kind"] == "Job"]  # SQLite
    off = render(*HA_EXT, "gateway.migrationsJob.enabled=false", args=upgrade)
    assert not [d for d in off if d["kind"] == "Job"]
    custom = render(*HA_EXT, "gateway.migrationsJob.activeDeadlineSeconds=1800", args=upgrade)
    assert (
        find(custom, "Job", "voiceplane-gateway-migrations")["spec"]["activeDeadlineSeconds"]
        == 1800
    )


@requires_helm
def test_migrations_job_reaches_the_bundled_postgres() -> None:
    docs = render(*PG, "gateway.replicas=2", args=("--is-upgrade",))
    c = find(docs, "Job", "voiceplane-gateway-migrations")["spec"]["template"]["spec"][
        "containers"
    ][0]
    e = env(c)
    assert e["VOICEPLANE_DATABASE_URL"]["value"].startswith(
        "postgresql+asyncpg://voiceplane@voiceplane-postgresql."
    )
    assert e["VOICEPLANE_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "voiceplane-migrations-db",
        "key": "password",
    }
    hook_secret = find(docs, "Secret", "voiceplane-migrations-db")
    assert hook_secret["metadata"]["annotations"]["helm.sh/hook"] == "pre-upgrade"
    db_np = find(docs, "NetworkPolicy", "voiceplane-gateway-migrations-db")
    assert db_np["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/name"] == "postgresql"
    peer = db_np["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"]
    assert peer["app.kubernetes.io/component"] == "gateway-migrations"


# -------------------------------------------------------------------------------------- OPS-2

CLIENT_BASE = (
    "platform.clientSideRender=true",
    *API_CIDR,
    "gateway.existingSecret=voiceplane-app",
    *INFRA_SECRETS,
)


@requires_helm
def test_client_side_render_refuses_generated_postgres_passwords() -> None:
    render_error(
        "postgresql.enabled=true",
        *S3,
        base=CLIENT_BASE,
        message="postgresql.auth.postgresPassword and postgresql.auth.password",
    )
    render_error(
        "postgresql.enabled=true",
        f"postgresql.auth.password={strong_secret()}",
        *S3,
        base=CLIENT_BASE,
        message="postgresql.auth.postgresPassword",
    )
    render(*PG, base=CLIENT_BASE)
    render(
        "postgresql.enabled=true", "postgresql.auth.existingSecret=pg-creds", *S3, base=CLIENT_BASE
    )
    # Superuser only: one password.
    render(
        "postgresql.enabled=true",
        "postgresql.auth.username=",
        "postgresql.auth.database=",
        f"postgresql.auth.postgresPassword={strong_secret()}",
        *S3,
        base=CLIENT_BASE,
    )
    # The guard-off escape hatch still renders (two renders then differ, as documented).
    render("postgresql.enabled=true", *S3, base=(*GUARD_OFF, *API_CIDR))


# -------------------------------------------------------------------------------------- OPS-3


@requires_helm
def test_long_release_names_point_clients_at_rendered_valkey_services() -> None:
    release = "r" * 48
    hook = f"livekit-server.livekit.webhook.urls[0]=http://{release}-gateway:8000/internal/livekit/webhook"
    ha = (
        "valkey.replica.enabled=true",
        "valkey.sentinel.enabled=true",
        "valkey.haproxy.enabled=true",
        "valkey.persistence.keepOnUninstall=null",
        f"valkey.sentinel.password={strong_secret()}",
    )
    for sets in ((), ha):
        docs = render(hook, *sets, release=release)
        services = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Service"}
        url = env(container(docs, f"{release}-gateway"))["VOICEPLANE_REDIS_URL"]["value"]
        host = url.split("://", 1)[1].split(".", 1)[0]
        assert host in services, (host, sorted(services))
        # The NetworkPolicy podSelector for Redis matches every pod behind that Service.
        np = find(docs, "NetworkPolicy", f"{release}-valkey")
        sel = np["spec"]["podSelector"]
        names = set(sel["matchExpressions"][0]["values"])
        pods = [
            d["spec"]["template"]["metadata"]["labels"]
            for d in docs
            if d["kind"] in ("Deployment", "StatefulSet")
            and d["spec"]["template"]["metadata"]["labels"]
            .get("app.kubernetes.io/name", "")
            .startswith("valkey")
        ]
        assert pods
        for labels in pods:
            assert labels["app.kubernetes.io/name"] in names, (labels, names)
            assert labels["app.kubernetes.io/instance"] == release
        svc_sel = services[host]["spec"]["selector"]
        assert any(svc_sel.items() <= p.items() for p in pods), svc_sel


@requires_helm
def test_livekit_and_postgres_clients_point_at_rendered_services() -> None:
    release = "p" * 48
    hook = f"livekit-server.livekit.webhook.urls[0]=http://{release}-gateway:8000/internal/livekit/webhook"
    docs = render(hook, *PG, release=release)
    services = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Service"}
    pods = [
        d["spec"]["template"]["metadata"]["labels"]
        for d in docs
        if d["kind"] in ("Deployment", "StatefulSet")
    ]
    e = env(container(docs, f"{release}-gateway"))
    for var in ("VOICEPLANE_LIVEKIT_INTERNAL_URL", "VOICEPLANE_DATABASE_URL"):
        host = e[var]["value"].split("://", 1)[1].split("@")[-1].split(".")[0].split(":")[0]
        assert host in services, (var, host, sorted(services))
        sel = services[host]["spec"]["selector"]
        assert any(sel.items() <= p.items() for p in pods), (var, sel)
    # The NetworkPolicy peers for both match the rendered pods too.
    for name in (f"{release}-postgresql",):
        sel = find(docs, "NetworkPolicy", name)["spec"]["podSelector"]["matchLabels"]
        assert any(sel.items() <= p.items() for p in pods), (name, sel)


@requires_helm
def test_subchart_names_are_pinned() -> None:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    for sub, name in (
        ("valkey", "valkey"),
        ("livekit-server", "livekit-server"),
        ("egress", "egress"),
        ("postgresql", "postgresql"),
    ):
        assert values[sub]["nameOverride"] == name
        assert not values[sub].get("fullnameOverride")  # would rename StatefulSets / PVCs


# -------------------------------------------------------------------------------------- OPS-4


@requires_helm
def test_server_credential_digests_change_only_with_the_credential() -> None:
    def digests(*sets: str) -> dict[str, str]:
        docs = render(*sets, base=(*GUARD_OFF, *API_CIDR))
        return find(docs, "ConfigMap", "voiceplane-server-credentials")["data"]

    pw, secret = strong_secret(), strong_secret()
    a = digests(f"redis.password={pw}", f"livekit.apiSecret={secret}")
    assert set(a) == {"valkey", "livekit-server"}
    assert a == digests(f"redis.password={pw}", f"livekit.apiSecret={secret}")
    b = digests(f"redis.password={strong_secret()}", f"livekit.apiSecret={secret}")
    assert b["valkey"] != a["valkey"] and b["livekit-server"] == a["livekit-server"]
    c = digests(f"redis.password={pw}", f"livekit.apiSecret={strong_secret()}")
    assert c["livekit-server"] != a["livekit-server"] and c["valkey"] == a["valkey"]
    # No secret material, only truncated digests.
    assert pw not in str(a) and secret not in str(a)


@requires_helm
def test_rotated_server_credentials_roll_valkey_and_livekit_server() -> None:
    """Valkey and livekit-server pods carry the credential digest, so a rotation restarts them.

    Also pins the Helm render order server-credential-annotations.yaml depends on: if Helm stops
    rendering deeper templates first, the annotation disappears and this fails.
    """
    key = "voiceplane.io/credentials-digest"

    def pods(*sets: str) -> dict[str, dict[str, Any]]:
        docs = render(*sets, base=(*GUARD_OFF, *API_CIDR))
        return {
            name: find(docs, "Deployment", name)["spec"]["template"]
            for name in ("voiceplane-valkey", "voiceplane-livekit-server")
        }

    pw, secret = strong_secret(), strong_secret()
    a = pods(f"redis.password={pw}", f"livekit.apiSecret={secret}")
    digests = render(
        f"redis.password={pw}", f"livekit.apiSecret={secret}", base=(*GUARD_OFF, *API_CIDR)
    )
    stored = find(digests, "ConfigMap", "voiceplane-server-credentials")["data"]
    assert a["voiceplane-valkey"]["metadata"]["annotations"][key] == stored["valkey"]
    lk = a["voiceplane-livekit-server"]["metadata"]["annotations"]
    assert lk[key] == stored["livekit-server"]
    # The chart's own podAnnotations for livekit-server are kept.
    assert lk["sidecar.istio.io/inject"] == "false"
    # Same credentials: identical pod templates (no needless restart).
    assert pods(f"redis.password={pw}", f"livekit.apiSecret={secret}") == a
    # Only the server whose credential changed rolls. livekit-server's config holds no Redis
    # password here (no SIP / egress), so a Redis rotation leaves it alone.
    b = pods(f"redis.password={strong_secret()}", f"livekit.apiSecret={secret}")
    assert b["voiceplane-valkey"] != a["voiceplane-valkey"]
    assert b["voiceplane-livekit-server"] == a["voiceplane-livekit-server"]
    c = pods(f"redis.password={pw}", f"livekit.apiSecret={strong_secret()}")
    assert c["voiceplane-livekit-server"] != a["voiceplane-livekit-server"]
    assert c["voiceplane-valkey"] == a["voiceplane-valkey"]
    # User annotations on Valkey survive next to the digest.
    d = pods(
        f"redis.password={pw}", f"livekit.apiSecret={secret}", "valkey.podAnnotations.team=voice"
    )
    ann = d["voiceplane-valkey"]["metadata"]["annotations"]
    assert ann["team"] == "voice" and ann[key] == stored["valkey"]


# -------------------------------------------------------------------------------------- OPS-5

_SIP_REDIS = strong_secret()
SIP = (
    "sip.enabled=true",
    f"redis.password={_SIP_REDIS}",
    "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
    f"livekit-server.livekit.redis.password={_SIP_REDIS}",
)
COTURN = ("coturn.enabled=true", f"coturn.sharedSecret={strong_secret()}")
WORKLOADS = (
    "voiceplane-gateway",
    "voiceplane-operator",
    "voiceplane-dashboard",
    "voiceplane-livekit-sip",
    "voiceplane-coturn",
)


def _workloads(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        d["metadata"]["name"]: d
        for d in docs
        if d["kind"] in ("Deployment", "DaemonSet") and d["metadata"]["name"] in WORKLOADS
    }


@requires_helm
def test_pod_templates_carry_no_chart_version(tmp_path: Path) -> None:
    sets = (*SIP, *COTURN)
    docs = render(*sets)
    wl = _workloads(docs)
    assert set(wl) == set(WORKLOADS)
    for name, d in wl.items():
        labels = d["spec"]["template"]["metadata"]["labels"]
        assert "helm.sh/chart" not in labels and "app.kubernetes.io/version" not in labels, name
        # Selectors are unchanged (immutable on Deployments) and still match the pods.
        sel = d["spec"]["selector"]["matchLabels"]
        assert sel == {
            "app.kubernetes.io/instance": "voiceplane",
            "app.kubernetes.io/component": sel["app.kubernetes.io/component"],
        }
        assert sel.items() <= labels.items(), name
        # Object metadata keeps the standard labels.
        assert "helm.sh/chart" in d["metadata"]["labels"]

    # A chart (and app) version bump leaves every pod template unchanged: no restart, no
    # dropped SIP / coturn calls.
    bumped = tmp_path / "voiceplane"
    shutil.copytree(CHART_DIR, bumped)
    chart = yaml.safe_load((bumped / "Chart.yaml").read_text(encoding="utf-8"))
    chart["version"] = "9.9.9"
    chart["appVersion"] = "9.9.9"
    (bumped / "Chart.yaml").write_text(yaml.safe_dump(chart), encoding="utf-8")
    # Every credential pinned (generated ones would differ between renders); image tags pinned
    # because an empty tag follows appVersion.
    pinned = (
        *GUARD_OFF,
        *API_CIDR,
        "gateway.existingSecret=voiceplane-app",
        *INFRA_SECRETS,
        *sets,
        "operator.image.tag=1.0.0",
        "gateway.image.tag=1.0.0",
        "dashboard.image.tag=1.0.0",
        "gateway.runnerImage.tag=1.0.0",
    )
    cmd = ["helm", "template", "voiceplane", str(bumped), "--namespace", "voiceplane-system"]
    for s in pinned:
        cmd += ["--set", s]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    after = _workloads([d for d in yaml.safe_load_all(res.stdout) if d])
    before = _workloads(render(base=pinned))
    for name in WORKLOADS:
        assert after[name]["spec"]["template"] == before[name]["spec"]["template"], name


# -------------------------------------------------------------------------------------- OPS-6


@requires_helm
def test_guard_requires_pinned_api_server_cidrs() -> None:
    base = (
        "platform.clientSideRender=true",
        "gateway.existingSecret=voiceplane-app",
        *INFRA_SECRETS,
    )
    err = render_error(base=base, message="set networkPolicy.apiServerCidrs")
    assert "control-plane IP change" in err
    render(base=(*base, *API_CIDR))
    # Not needed without NetworkPolicies, nor with the guard off.
    render("networkPolicy.enabled=false", base=base)
    render(base=GUARD_OFF)


@requires_helm
def test_kind_scripts_pin_the_api_server_cidrs() -> None:
    lib = (ROOT / "deploy" / "kind" / "scripts" / "lib.sh").read_text(encoding="utf-8")
    assert "networkPolicy.apiServerCidrs" in lib
    for script in ("kind-up.sh", "kind-e2e-enterprise.sh"):
        text = (ROOT / "deploy" / "kind" / "scripts" / script).read_text(encoding="utf-8")
        assert "api_server_cidr_args" in text and '"${API_SERVER_ARGS[@]}"' in text, script


# -------------------------------------------------------------------------------------- OPS-7


@requires_helm
def test_gateway_pdb_hpa_and_zone_spread() -> None:
    docs = render(*HA_EXT)
    pdb = find(docs, "PodDisruptionBudget", "voiceplane-gateway")["spec"]
    assert pdb["maxUnavailable"] == "10%" and "minAvailable" not in pdb
    spread = _pod(docs, "Deployment", "voiceplane-gateway")["spec"]["topologySpreadConstraints"]
    assert {c["topologyKey"] for c in spread} == {
        "kubernetes.io/hostname",
        "topology.kubernetes.io/zone",
    }
    assert {c["whenUnsatisfiable"] for c in spread} == {"ScheduleAnyway"}
    assert not [d for d in docs if d["kind"] == "HorizontalPodAutoscaler"]

    legacy = find(
        render(*HA_EXT, "pdb.gatewayMinAvailable=1"), "PodDisruptionBudget", "voiceplane-gateway"
    )["spec"]
    assert legacy["minAvailable"] == 1 and "maxUnavailable" not in legacy
    render_error(
        *HA_EXT,
        "pdb.gatewayMinAvailable=1",
        "pdb.gatewayMaxUnavailable=1",
        message="cannot both be set",
    )

    docs = render(
        EXT_DB, *S3, "gateway.autoscaling.enabled=true", "gateway.autoscaling.maxReplicas=20"
    )
    hpa = find(docs, "HorizontalPodAutoscaler", "voiceplane-gateway")["spec"]
    assert hpa["scaleTargetRef"]["name"] == "voiceplane-gateway"
    assert (hpa["minReplicas"], hpa["maxReplicas"]) == (2, 20)
    assert hpa["metrics"][0]["resource"]["target"]["averageUtilization"] == 70
    dep = find(docs, "Deployment", "voiceplane-gateway")
    assert "replicas" not in dep["spec"]  # owned by the HPA
    assert find(docs, "PodDisruptionBudget", "voiceplane-gateway")
    assert "lifecycle" in container(docs, "voiceplane-gateway")
    render_error("gateway.autoscaling.enabled=true", message="gateway.autoscaling.enabled requires")


# ------------------------------------------------------------------------------------- OPS-10


@requires_helm
def test_cold_start_latency_alert() -> None:
    docs = render("observability.prometheusRule.enabled=true")
    rules = find(docs, "PrometheusRule", "voiceplane-alerts")["spec"]["groups"][0]["rules"]
    alert = next(r for r in rules if r["alert"] == "VoiceplaneSlowColdStart")
    assert 'voiceplane_gateway_pod_claim_seconds_bucket{claim_type="cold"}' in alert["expr"]


# ------------------------------------------------------------------- kind E2E image preloading


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_public_image_preload_is_best_effort(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    # docker: images are present; kind load fails like ctr --all-platforms on Docker 29.
    _stub(bin_dir / "docker", f'echo "docker $*" >> {log}\nexit 0\n')
    _stub(
        bin_dir / "kind",
        f'echo "kind $*" >> {log}\necho "ctr: content digest sha256:abc: not found" >&2\nexit 1\n',
    )
    lib = ROOT / "deploy" / "kind" / "scripts" / "lib.sh"
    script = (
        f'set -euo pipefail\nsource "{lib}"\n'
        "preload_public_image postgres:17.12-alpine vp\necho done\n"
    )
    res = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("done")
    assert "WARNING" in res.stderr and "postgres:17.12-alpine" in res.stderr
    assert "kind load docker-image postgres:17.12-alpine --name vp" in log.read_text()

    # A failing pull also only warns.
    _stub(bin_dir / "docker", "exit 1\n")
    res = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert res.returncode == 0 and "could not pull" in res.stderr


def test_enterprise_script_loads_own_images_strictly_and_public_ones_best_effort() -> None:
    text = (ROOT / "deploy" / "kind" / "scripts" / "kind-e2e-enterprise.sh").read_text()
    # voiceplane/* images: a plain (set -e) kind load.
    assert (
        'kind load docker-image "voiceplane/${img}:${IMAGE_TAG}" --name "${CLUSTER_NAME}"' in text
    )
    loop = text.split("ENTERPRISE_IMAGES=(", 1)[1]
    assert 'preload_public_image "${img}" "${CLUSTER_NAME}"' in loop
    assert 'kind load docker-image "${img}"' not in loop
