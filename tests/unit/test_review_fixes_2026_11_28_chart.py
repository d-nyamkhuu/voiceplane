"""Chart, CRD, Dockerfile, CI/release, script, and doc regression tests (2026-11-28 review)."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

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
from voiceplane_common.crd import CanarySpec, ScalingSpec

EXT_DB = "gateway.databaseUrl=postgresql+asyncpg://vp:" + "x" * 32 + "@db.example:5432/vp"
S3 = ("gateway.recordingStorage.backend=s3", "gateway.recordingStorage.s3.bucket=rec")
PG = (
    "postgresql.enabled=true",
    f"postgresql.auth.password={strong_secret()}",
    f"postgresql.auth.postgresPassword={strong_secret()}",
    *S3,
)
CLIENT_BASE = (
    "platform.clientSideRender=true",
    *API_CIDR,
    "gateway.existingSecret=voiceplane-app",
    *INFRA_SECRETS,
)


def _render_notes(
    tmp_path: Path, *sets: str, base: tuple[str, ...] = (*GUARD_OFF, *API_CIDR)
) -> str:
    # helm template omits NOTES.txt by design; wrap its exact template body in a temporary
    # ConfigMap so Helm renders NOTES.txt with all chart helpers and values.
    chart_copy = tmp_path / "voiceplane"
    if not chart_copy.exists():
        shutil.copytree(CHART_DIR, chart_copy)
        notes_tpl = (chart_copy / "templates" / "NOTES.txt").read_text(encoding="utf-8")
        (chart_copy / "templates" / "_notes_test.tpl").write_text(
            '{{- define "_voiceplane.testNotes" -}}\n' + notes_tpl + "\n{{- end -}}\n",
            encoding="utf-8",
        )
        (chart_copy / "templates" / "zz-notes-check.yaml").write_text(
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: notes-check\n"
            "data:\n"
            '  notes: {{ include "_voiceplane.testNotes" . | toJson }}\n',
            encoding="utf-8",
        )
    cmd = [
        "helm",
        "template",
        "voiceplane",
        str(chart_copy),
        "--namespace",
        "voiceplane-system",
        "--show-only",
        "templates/zz-notes-check.yaml",
    ]
    for s in (*base, *sets):
        cmd += ["--set", s]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return yaml.safe_load(res.stdout)["data"]["notes"]


# ----------------------------------------------------------------------- CI-2 & M-26 (Dockerfiles)


def test_dockerfiles_pin_all_base_images_by_digest_and_upgrade_dashboard_alpine() -> None:
    digest_re = re.compile(r"^\S+:\S+@sha256:[0-9a-f]{64}$")

    for rel in ("deploy/docker/python.Dockerfile", "dashboard/Dockerfile"):
        lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
        stages: set[str] = set()
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.upper().startswith("FROM "):
                parts = line.split()
                image_ref = parts[1]
                if "AS" in [p.upper() for p in parts[2:]]:
                    as_idx = [p.upper() for p in parts].index("AS")
                    stages.add(parts[as_idx + 1])
                if image_ref not in stages:
                    assert digest_re.match(image_ref), f"{rel}: unpinned FROM {image_ref!r}"
            elif line.upper().startswith("COPY ") and "--from=" in line:
                m = re.search(r"--from=(\S+)", line)
                assert m is not None
                src = m.group(1)
                if src not in stages:
                    assert digest_re.match(src), f"{rel}: unpinned COPY --from={src!r}"

    dash = (ROOT / "dashboard/Dockerfile").read_text(encoding="utf-8")
    assert "COPY dashboard/public ./public" in dash
    runtime = dash.split("FROM nginx/nginx-unprivileged:", 1)[1]
    assert "USER root" in runtime
    assert "apk upgrade --no-cache" in runtime
    # Final USER must drop back to the numeric unprivileged UID 101 (for runAsNonRoot: true).
    user_lines = [ln.strip() for ln in runtime.splitlines() if ln.strip().startswith("USER ")]
    assert user_lines == ["USER root", "USER 101"]


# --------------------------------------------------------------------------------------------- H-3


@requires_helm
def test_migrations_job_uses_hook_secret_for_chart_managed_external_db() -> None:
    url_v1 = "postgresql+asyncpg://vp:" + "a" * 32 + "@db1.example:5432/vp"
    url_v2 = "postgresql+asyncpg://vp:" + "b" * 32 + "@db2.example:5432/vp"

    docs_v1 = render(f"gateway.databaseUrl={url_v1}", *S3, args=("--is-upgrade",))
    sec_v1 = find(docs_v1, "Secret", "voiceplane-migrations-db")
    ann = sec_v1["metadata"]["annotations"]
    assert ann["helm.sh/hook"] == "pre-upgrade"
    assert ann["helm.sh/hook-weight"] == "-10"
    assert ann["helm.sh/hook-delete-policy"] == "before-hook-creation,hook-succeeded,hook-failed"
    assert base64.b64decode(sec_v1["data"]["databaseUrl"]).decode() == url_v1

    job_c = find(docs_v1, "Job", "voiceplane-gateway-migrations")["spec"]["template"]["spec"][
        "containers"
    ][0]
    assert env(job_c)["VOICEPLANE_DATABASE_URL"]["valueFrom"]["secretKeyRef"] == {
        "name": "voiceplane-migrations-db",
        "key": "databaseUrl",
    }

    docs_v2 = render(f"gateway.databaseUrl={url_v2}", *S3, args=("--is-upgrade",))
    sec_v2 = find(docs_v2, "Secret", "voiceplane-migrations-db")
    assert base64.b64decode(sec_v2["data"]["databaseUrl"]).decode() == url_v2


@requires_helm
def test_migrations_job_uses_hook_secret_for_bundled_postgres_including_superuser() -> None:
    user_pw = strong_secret()
    admin_pw = strong_secret()

    docs = render(
        "postgresql.enabled=true",
        f"postgresql.auth.password={user_pw}",
        f"postgresql.auth.postgresPassword={admin_pw}",
        *S3,
        args=("--is-upgrade",),
    )
    sec = find(docs, "Secret", "voiceplane-migrations-db")
    assert base64.b64decode(sec["data"]["password"]).decode() == user_pw
    job_c = find(docs, "Job", "voiceplane-gateway-migrations")["spec"]["template"]["spec"][
        "containers"
    ][0]
    assert env(job_c)["VOICEPLANE_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "voiceplane-migrations-db",
        "key": "password",
    }

    # username=postgres uses postgres-password (postgresPassword)
    docs_su = render(
        "postgresql.enabled=true",
        "postgresql.auth.username=postgres",
        "postgresql.auth.database=voiceplane",
        f"postgresql.auth.postgresPassword={admin_pw}",
        *S3,
        args=("--is-upgrade",),
    )
    sec_su = find(docs_su, "Secret", "voiceplane-migrations-db")
    assert base64.b64decode(sec_su["data"]["postgres-password"]).decode() == admin_pw
    job_su = find(docs_su, "Job", "voiceplane-gateway-migrations")["spec"]["template"]["spec"][
        "containers"
    ][0]
    assert env(job_su)["VOICEPLANE_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "voiceplane-migrations-db",
        "key": "postgres-password",
    }


@requires_helm
def test_migrations_job_reads_external_db_secrets_directly_without_hook_secret() -> None:
    # gateway.databaseFromSecret=true reads gateway.existingSecret directly
    docs_ext = render(
        "gateway.existingSecret=corp-app-secret",
        "gateway.databaseFromSecret=true",
        *S3,
        args=("--is-upgrade",),
    )
    assert not [
        d
        for d in docs_ext
        if d["kind"] == "Secret" and d["metadata"]["name"] == "voiceplane-migrations-db"
    ]
    c_ext = find(docs_ext, "Job", "voiceplane-gateway-migrations")["spec"]["template"]["spec"][
        "containers"
    ][0]
    assert env(c_ext)["VOICEPLANE_DATABASE_URL"]["valueFrom"]["secretKeyRef"] == {
        "name": "corp-app-secret",
        "key": "databaseUrl",
    }

    # postgresql.auth.existingSecret reads that external Secret directly
    docs_pg = render(
        "postgresql.enabled=true",
        "postgresql.auth.existingSecret=corp-pg-secret",
        *S3,
        args=("--is-upgrade",),
    )
    assert not [
        d
        for d in docs_pg
        if d["kind"] == "Secret" and d["metadata"]["name"] == "voiceplane-migrations-db"
    ]
    c_pg = find(docs_pg, "Job", "voiceplane-gateway-migrations")["spec"]["template"]["spec"][
        "containers"
    ][0]
    assert env(c_pg)["VOICEPLANE_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "corp-pg-secret",
        "key": "password",
    }


@requires_helm
def test_migrations_hook_secret_name_fits_dns_label_for_max_release_name() -> None:
    release = "r" * 53
    hook = f"livekit-server.livekit.webhook.urls[0]=http://{release}-gateway:8000/internal/livekit/webhook"
    docs = render(hook, EXT_DB, *S3, release=release, args=("--is-upgrade",))
    hook_secs = [
        d
        for d in docs
        if d["kind"] == "Secret"
        and (d["metadata"].get("annotations") or {}).get("helm.sh/hook") == "pre-upgrade"
    ]
    assert len(hook_secs) == 1
    sec_name = hook_secs[0]["metadata"]["name"]
    assert len(sec_name) <= 63
    jobs = [d for d in docs if d["kind"] == "Job"]
    assert len(jobs) == 1
    c = jobs[0]["spec"]["template"]["spec"]["containers"][0]
    assert env(c)["VOICEPLANE_DATABASE_URL"]["valueFrom"]["secretKeyRef"]["name"] == sec_name


# -------------------------------------------------------------------------------------------- H-12


@requires_helm
def test_valkey_sentinel_gets_credentials_digest_and_rolls_on_rotation() -> None:
    key = "voiceplane.io/credentials-digest"
    sentinel_pw = strong_secret()
    ha = (
        "valkey.replica.enabled=true",
        "valkey.sentinel.enabled=true",
        "valkey.haproxy.enabled=true",
        "valkey.persistence.keepOnUninstall=null",
        f"valkey.sentinel.password={sentinel_pw}",
        "valkey.sentinel.podAnnotations.team=voice",
    )
    pw1, pw2 = strong_secret(), strong_secret()
    lk = strong_secret()

    base = (*GUARD_OFF, *API_CIDR)
    docs1 = render(*ha, f"redis.password={pw1}", f"livekit.apiSecret={lk}", base=base)
    docs2 = render(*ha, f"redis.password={pw2}", f"livekit.apiSecret={lk}", base=base)

    cm1 = find(docs1, "ConfigMap", "voiceplane-server-credentials")["data"]["valkey"]
    cm2 = find(docs2, "ConfigMap", "voiceplane-server-credentials")["data"]["valkey"]
    assert cm1 != cm2

    for kind, name in (
        ("StatefulSet", "voiceplane-valkey-sentinel"),
        ("Deployment", "voiceplane-valkey-haproxy"),
    ):
        ann1 = find(docs1, kind, name)["spec"]["template"]["metadata"]["annotations"]
        ann2 = find(docs2, kind, name)["spec"]["template"]["metadata"]["annotations"]
        assert ann1[key] == cm1, (kind, name)
        assert ann2[key] == cm2, (kind, name)
        assert ann1[key] != ann2[key]

    sent_ann = find(docs1, "StatefulSet", "voiceplane-valkey-sentinel")["spec"]["template"][
        "metadata"
    ]["annotations"]
    assert sent_ann["team"] == "voice"


# -------------------------------------------------------------------------------------------- H-13


@requires_helm
def test_global_image_pull_secrets_propagate_to_postgres_livekit_and_egress() -> None:
    redis_pw = strong_secret()
    lk_secret = strong_secret()
    media = (
        "egress.enabled=true",
        f"egress.egress.api_secret={lk_secret}",
        "egress.egress.redis.address=voiceplane-valkey:6379",
        f"egress.egress.redis.password={redis_pw}",
        "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
        f"livekit-server.livekit.redis.password={redis_pw}",
        f"redis.password={redis_pw}",
        f"livekit.apiSecret={lk_secret}",
    )

    # Documented string-list format (used by Valkey and Voiceplane)
    docs = render(
        *PG,
        *media,
        "global.imagePullSecrets[0]=regcred",
        "postgresql.image.pullSecrets[0]=regcred",
        "postgresql.image.pullSecrets[1]=pg-extra",
        base=(*GUARD_OFF, *API_CIDR),
    )
    pg_sts = find(docs, "StatefulSet", "voiceplane-postgresql")
    assert pg_sts["spec"]["template"]["spec"]["imagePullSecrets"] == [
        {"name": "regcred"},
        {"name": "pg-extra"},
    ]
    lk_sa = find(docs, "ServiceAccount", "voiceplane-livekit-server")
    assert lk_sa["imagePullSecrets"] == [{"name": "regcred"}]
    eg_sa = find(docs, "ServiceAccount", "voiceplane-egress")
    assert eg_sa["imagePullSecrets"] == [{"name": "regcred"}]
    op_env = env(container(docs, "voiceplane-operator"))
    assert op_env["VOICEPLANE_DEFAULT_IMAGE_PULL_SECRETS"]["value"] == "regcred"

    # Dict-item format (`{name: regcred}`) is also handled cleanly on postgresql, SAs, and operator
    docs_dict = render(
        *PG,
        "valkey.enabled=false",
        "redis.externalUrl=redis://redis.example:6379/0",
        "egress.enabled=true",
        f"egress.egress.api_secret={lk_secret}",
        "egress.egress.redis.address=redis.example:6379",
        f"egress.egress.redis.password={redis_pw}",
        "livekit-server.livekit.redis.address=redis.example:6379",
        f"livekit-server.livekit.redis.password={redis_pw}",
        f"redis.password={redis_pw}",
        f"livekit.apiSecret={lk_secret}",
        "global.imagePullSecrets[0].name=regcred",
        base=(*GUARD_OFF, *API_CIDR),
    )
    assert find(docs_dict, "StatefulSet", "voiceplane-postgresql")["spec"]["template"]["spec"][
        "imagePullSecrets"
    ] == [{"name": "regcred"}]
    assert find(docs_dict, "ServiceAccount", "voiceplane-livekit-server")["imagePullSecrets"] == [
        {"name": "regcred"}
    ]
    assert find(docs_dict, "ServiceAccount", "voiceplane-egress")["imagePullSecrets"] == [
        {"name": "regcred"}
    ]
    assert (
        env(container(docs_dict, "voiceplane-operator"))["VOICEPLANE_DEFAULT_IMAGE_PULL_SECRETS"][
            "value"
        ]
        == "regcred"
    )


# --------------------------------------------------------------------------- H-14, H-15, M-26, L-22


def test_release_workflow_gates_pypi_and_validates_semver_without_build_metadata(
    tmp_path: Path,
) -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    jobs = wf["jobs"]

    # H-14: pypi-build depends on meta and checks pyproject versions; pypi-publish depends on helm.
    assert "meta" in jobs["pypi-build"]["needs"]
    verify_steps = [
        s
        for s in jobs["pypi-build"]["steps"]
        if "packages/common/pyproject.toml" in s.get("run", "")
    ]
    assert len(verify_steps) == 1
    assert "packages/runner/pyproject.toml" in verify_steps[0]["run"]
    assert "packages/cli/pyproject.toml" in verify_steps[0]["run"]
    assert "helm" in jobs["pypi-publish"]["needs"]

    # M-26: SemVer regex forbids +build and fails fast on invalid manual version or invalid tag.
    meta_run = jobs["meta"]["steps"][0]["run"]
    assert r"\+" not in meta_run

    def run_meta(
        *,
        input_version: str = "",
        ref_name: str = "main",
        ref_type: str = "branch",
        event: str = "workflow_dispatch",
    ) -> subprocess.CompletedProcess[str]:
        out = tmp_path / "gh_out"
        out.write_text("", encoding="utf-8")
        return subprocess.run(
            ["bash", "-e", "-c", meta_run],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "INPUT_VERSION": input_version,
                "REF_NAME": ref_name,
                "REF_TYPE": ref_type,
                "EVENT_NAME": event,
                "GITHUB_SHA": "abcdef1234567890",
                "GITHUB_OUTPUT": str(out),
            },
        )

    ok_tag = run_meta(ref_name="v0.2.0-rc.1", ref_type="tag", event="push")
    assert ok_tag.returncode == 0, ok_tag.stderr
    assert "version=0.2.0-rc.1" in (tmp_path / "gh_out").read_text()

    bad_build = run_meta(input_version="1.2.3+build.4", event="workflow_dispatch")
    assert bad_build.returncode != 0

    bad_manual = run_meta(input_version="not-a-version", event="workflow_dispatch")
    assert bad_manual.returncode != 0

    bad_tag = run_meta(ref_name="v1.2.3+build.1", ref_type="tag", event="push")
    assert bad_tag.returncode != 0

    empty_dispatch = run_meta(
        input_version="", ref_name="main", ref_type="branch", event="workflow_dispatch"
    )
    assert empty_dispatch.returncode == 0
    assert "version=0.1.0-abcdef1" in (tmp_path / "gh_out").read_text()


def test_publish_image_tags_only_after_trivy_and_ci_scans_example_agent() -> None:
    action = yaml.safe_load(
        (ROOT / ".github/actions/publish-image/action.yml").read_text(encoding="utf-8")
    )
    steps = action["runs"]["steps"]

    build_idx = next(i for i, s in enumerate(steps) if s.get("id") == "build")
    build_with = steps[build_idx]["with"]
    assert "tags" not in build_with
    assert build_with.get("push") is not True
    assert "push-by-digest=true" in build_with["outputs"]

    trivy_indices = [
        i for i, s in enumerate(steps) if "aquasecurity/trivy-action" in s.get("uses", "")
    ]
    assert len(trivy_indices) == 2  # amd64 + arm64
    tag_idx = next(i for i, s in enumerate(steps) if s.get("id") == "tag")
    sign_idx = next(i for i, s in enumerate(steps) if "cosign sign" in s.get("run", ""))
    attest_idx = next(
        i for i, s in enumerate(steps) if "actions/attest-build-provenance" in s.get("uses", "")
    )
    assert build_idx < min(trivy_indices) < max(trivy_indices) < tag_idx < sign_idx < attest_idx
    assert "docker buildx imagetools create" in steps[tag_idx]["run"]
    assert "steps.tag.outputs.digest" in steps[sign_idx]["env"]["REF"]
    assert "steps.tag.outputs.digest" in steps[attest_idx]["with"]["subject-digest"]

    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    docker_matrix = ci["jobs"]["docker"]["strategy"]["matrix"]["include"]
    matrix_names = {entry["name"] for entry in docker_matrix}
    assert {
        "gateway",
        "operator",
        "runner-base",
        "dashboard",
        "example-livekit-agent",
    } <= matrix_names

    # L-22: nightly schedule triggers kind-e2e
    on_block = ci.get("on") or ci.get(True)
    assert "schedule" in on_block
    assert "schedule" in str(ci["jobs"]["kind-e2e"]["if"])

    # Syntax-check all bash run blocks in publish-image/action.yml
    if shutil.which("bash"):
        for s in steps:
            if "run" in s:
                res = subprocess.run(["bash", "-n"], input=s["run"], text=True, capture_output=True)
                assert res.returncode == 0, f"{s.get('name')}: {res.stderr}"


# -------------------------------------------------------------------------------------------- H-16


@requires_helm
def test_docs_deployment_values_prod_passes_production_guard_and_allows_httproute(
    tmp_path: Path,
) -> None:
    doc = (ROOT / "docs/deployment.md").read_text(encoding="utf-8")

    # Secret table includes proxySharedSecret
    table_section = doc.split("### 1. Create the Application Secret", 1)[1].split(
        "### 2. Configure `values-prod.yaml`", 1
    )[0]
    assert "`proxySharedSecret`" in table_section

    # Extract the exact values-prod.yaml block and render with productionGuard=true
    after_heading = doc.split("### 2. Configure `values-prod.yaml`", 1)[1]
    m = re.search(r"```yaml\n(.*?)\n```", after_heading, re.DOTALL)
    assert m is not None
    values_file = tmp_path / "values-prod.yaml"
    values_file.write_text(m.group(1), encoding="utf-8")

    cmd = [
        "helm",
        "template",
        "voiceplane",
        str(CHART_DIR),
        "--namespace",
        "voiceplane-system",
        "-f",
        str(values_file),
        "--set",
        "platform.clientSideRender=true",
        "--set",
        f"redis.password={strong_secret()}",
        "--set",
        f"livekit.apiSecret={strong_secret()}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]

    gw_ingress = find(docs, "NetworkPolicy", "voiceplane-gateway-ingress")
    peers = gw_ingress["spec"]["ingress"][0]["from"]
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gateway-system"}}
    } in peers


# --------------------------------------------------------------------------------------------- M-1


@requires_helm
def test_single_replica_postgres_gateway_gets_prestop_drain_hook() -> None:
    for db_sets in (
        (*PG, "gateway.replicas=1"),
        (EXT_DB, *S3, "gateway.replicas=1"),
    ):
        docs = render(*db_sets)
        dep = find(docs, "Deployment", "voiceplane-gateway")
        assert dep["spec"]["replicas"] == 1
        assert dep["spec"]["strategy"]["type"] == "RollingUpdate"
        assert dep["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
        c = container(docs, "voiceplane-gateway")
        assert c["lifecycle"]["preStop"]["exec"]["command"] == [
            "sh",
            "-c",
            "python -m voiceplane_gateway.drain || sleep 5",
        ]

    # SQLite single replica still omits lifecycle preStop.
    assert "lifecycle" not in container(render(), "voiceplane-gateway")


# -------------------------------------------------------------------------------------------- M-21


@requires_helm
def test_network_policies_respect_custom_metrics_ports() -> None:
    docs = render("gateway.metricsPort=9191", "operator.metricsPort=9292")
    gw_np = find(docs, "NetworkPolicy", "voiceplane-gateway-ingress")
    gw_ports = [p["port"] for rule in gw_np["spec"]["ingress"] for p in rule["ports"]]
    assert 9191 in gw_ports and 9090 not in gw_ports

    op_np = find(docs, "NetworkPolicy", "voiceplane-operator-ingress")
    op_ports = [p["port"] for rule in op_np["spec"]["ingress"] for p in rule["ports"]]
    assert op_ports == [9292]


# -------------------------------------------------------------------------------------------- M-22


@requires_helm
def test_gateway_secret_checksum_tracks_postgres_superuser_and_recording_secrets() -> None:
    def gw_checksum(*sets: str) -> str:
        docs = render(*sets, base=(*GUARD_OFF, *CLIENT_BASE))
        return find(docs, "Deployment", "voiceplane-gateway")["spec"]["template"]["metadata"][
            "annotations"
        ]["checksum/secrets"]

    # username=postgres -> changing postgresPassword rolls gateway
    pw1, pw2 = strong_secret(), strong_secret()
    c1 = gw_checksum(
        "postgresql.enabled=true",
        "postgresql.auth.username=postgres",
        "postgresql.auth.database=voiceplane",
        f"postgresql.auth.postgresPassword={pw1}",
        *S3,
    )
    c2 = gw_checksum(
        "postgresql.enabled=true",
        "postgresql.auth.username=postgres",
        "postgresql.auth.database=voiceplane",
        f"postgresql.auth.postgresPassword={pw2}",
        *S3,
    )
    assert c1 != c2

    # S3 recording storage existingSecret included in checksum/secrets
    s3_a = gw_checksum(*S3, "gateway.recordingStorage.s3.existingSecret=s3-creds-a")
    s3_b = gw_checksum(*S3, "gateway.recordingStorage.s3.existingSecret=s3-creds-b")
    assert s3_a != s3_b

    # GCS recording storage existingSecret & credentialsKey included in checksum/secrets
    gcs_base = ("gateway.recordingStorage.backend=gcs", "gateway.recordingStorage.gcs.bucket=rec")
    gcs_a = gw_checksum(*gcs_base, "gateway.recordingStorage.gcs.existingSecret=gcs-creds-a")
    gcs_b = gw_checksum(*gcs_base, "gateway.recordingStorage.gcs.existingSecret=gcs-creds-b")
    gcs_k = gw_checksum(
        *gcs_base,
        "gateway.recordingStorage.gcs.existingSecret=gcs-creds-a",
        "gateway.recordingStorage.gcs.credentialsKey=sa.json",
    )
    assert gcs_a != gcs_b
    assert gcs_a != gcs_k


# -------------------------------------------------------------------------------------------- M-23


@requires_helm
def test_notes_host_network_warnings_are_reachable_when_network_policy_disabled(
    tmp_path: Path,
) -> None:
    redis_pw = strong_secret()
    sip_host = (
        "networkPolicy.enabled=false",
        "sip.enabled=true",
        "sip.podHostNetwork=true",
        f"redis.password={redis_pw}",
        "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
        f"livekit-server.livekit.redis.password={redis_pw}",
    )

    notes_on = _render_notes(tmp_path, *sip_host)
    assert "networkPolicy is off, but the gateway still isolates agents" in notes_on

    notes_off = _render_notes(
        tmp_path, *sip_host, "networkPolicy.hostNetworkDiscovery.enabled=false"
    )
    assert "agents (isolated by the gateway) cannot reach them" in notes_off


# -------------------------------------------------------------------------------------------- M-24


@requires_helm
def test_valkey_haproxy_custom_port_is_permitted_in_network_policies() -> None:
    redis_pw = strong_secret()
    docs = render(
        "valkey.replica.enabled=true",
        "valkey.sentinel.enabled=true",
        "valkey.haproxy.enabled=true",
        "valkey.persistence.keepOnUninstall=null",
        f"valkey.sentinel.password={strong_secret()}",
        "valkey.service.port=6379",
        "valkey.haproxy.service.port=6380",
        "sip.enabled=true",
        "sip.podHostNetwork=true",
        "networkPolicy.hostNetworkCidrs[0]=10.99.0.1/32",
        f"redis.password={redis_pw}",
        "livekit-server.livekit.redis.address=voiceplane-valkey-haproxy:6380",
        f"livekit-server.livekit.redis.password={redis_pw}",
        base=(*GUARD_OFF, *API_CIDR),
    )

    # Gateway & operator egress policies allow HAProxy port 6380 (and backend port 6379)
    for np_name in ("voiceplane-gateway-egress", "voiceplane-operator-egress"):
        np = find(docs, "NetworkPolicy", np_name)
        valkey_rules = [
            r
            for r in np["spec"]["egress"]
            if any("valkey-haproxy" in str(peer.get("podSelector", {})) for peer in r.get("to", []))
        ]
        assert valkey_rules, np_name
        ports = {p["port"] for r in valkey_rules for p in r["ports"]}
        assert {6379, 6380} <= ports, (np_name, ports)

    # Valkey hostNetworkCidrs ingress allows 6380 and 6379
    vk_np = find(docs, "NetworkPolicy", "voiceplane-valkey")
    host_rules = [
        r
        for r in vk_np["spec"]["ingress"]
        if any(peer.get("ipBlock", {}).get("cidr") == "10.99.0.1/32" for peer in r.get("from", []))
    ]
    assert host_rules
    assert {p["port"] for p in host_rules[0]["ports"]} == {6379, 6380}

    # Operator host-network skeleton for Valkey also allows 6380 and 6379
    op_env = env(container(docs, "voiceplane-operator"))
    skeletons = json.loads(op_env["VOICEPLANE_HOST_NETWORK_POLICIES_JSON"]["value"])
    vk_skel = next(p for p in skeletons["release"] if p["name"].endswith("host-network-valkey"))
    assert {p["port"] for p in vk_skel["ingress"][0]["ports"]} == {6379, 6380}


# -------------------------------------------------------------------------------------------- M-25


@requires_helm
def test_same_namespace_network_policy_selectors_scope_to_release_instance() -> None:
    release = "alpha"
    hook = f"livekit-server.livekit.webhook.urls[0]=http://{release}-gateway:8000/internal/livekit/webhook"
    docs = render(hook, release=release)

    gw_in = find(docs, "NetworkPolicy", f"{release}-gateway-ingress")
    same_ns_peers = [
        peer["podSelector"]
        for peer in gw_in["spec"]["ingress"][0]["from"]
        if "podSelector" in peer
        and "matchExpressions" in peer["podSelector"]
        and "namespaceSelector" not in peer
    ]
    assert same_ns_peers
    assert same_ns_peers[0]["matchLabels"] == {"app.kubernetes.io/instance": release}

    lk_np = find(docs, "NetworkPolicy", f"{release}-livekit")
    sip_coturn_peers = [
        peer["podSelector"]
        for rule in lk_np["spec"]["egress"]
        for peer in rule.get("to", [])
        if "matchExpressions" in peer.get("podSelector", {})
    ]
    assert sip_coturn_peers
    assert sip_coturn_peers[0]["matchLabels"] == {"app.kubernetes.io/instance": release}


# -------------------------------------------------------------------------------------------- M-27


def test_kind_enterprise_parameterizes_image_tag_and_docs_endpointslice_jsonpath() -> None:
    deps_text = (ROOT / "deploy/kind/enterprise/test-deps.yaml").read_text(encoding="utf-8")
    assert "voiceplane/gateway:dev" not in deps_text
    assert deps_text.count("image: voiceplane/gateway:${IMAGE_TAG}") == 2
    docs = [d for d in yaml.safe_load_all(deps_text) if d]
    assert docs

    script = (ROOT / "deploy/kind/scripts/kind-e2e-enterprise.sh").read_text(encoding="utf-8")
    assert 'sed "s|\\${IMAGE_TAG}|${IMAGE_TAG}|g"' in script
    assert "/tmp/vp-pf-" not in script
    assert "mktemp -d" in script
    assert "helm rollback voiceplane" in script
    assert (
        'CLUSTER_NAME="${CLUSTER_NAME}" bash "${ROOT_DIR}/deploy/kind/scripts/kind-e2e-ui.sh"'
        in script
    )
    if shutil.which("bash"):
        res = subprocess.run(
            ["bash", "-n", str(ROOT / "deploy/kind/scripts/kind-e2e-enterprise.sh")],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr

    deploy_doc = (ROOT / "docs/deployment.md").read_text(encoding="utf-8")
    assert ".items[*].endpoints[*]" not in deploy_doc
    assert (
        "kubectl get endpointslice -n default kubernetes -o jsonpath='{.endpoints[*].addresses[*]}'"
        in deploy_doc
    )
    assert "kubectl get svc -n default kubernetes" in deploy_doc


# -------------------------------------------------------------------------------------------- L-11


def test_voiceagent_crd_enforces_max_agents_default_and_canary_revision_pattern() -> None:
    crd = yaml.safe_load((CHART_DIR / "crds/voiceagent-crd.yaml").read_text(encoding="utf-8"))
    spec_props = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"][
        "properties"
    ]

    scaling = spec_props["scaling"]
    expected_max_default = ScalingSpec.model_fields["maxAgents"].default
    assert scaling["properties"]["maxAgents"]["default"] == expected_max_default
    rules = [v["rule"] for v in scaling["x-kubernetes-validations"]]
    assert any("has(self.maxAgents)" in r and "10 >= self.minAgents" in r for r in rules)

    canary_rev = spec_props["canary"]["properties"]["revision"]
    expected_pattern = next(
        m.pattern for m in CanarySpec.model_fields["revision"].metadata if hasattr(m, "pattern")
    )
    assert canary_rev["pattern"] == expected_pattern


# -------------------------------------------------------------------------------------------- L-15


@requires_helm
def test_mirror_registry_validates_valkey_haproxy_and_metrics_exporter() -> None:
    mirror = "registry.internal.corp/mirror"
    base_mirror = (
        f"platform.mirrorRegistry={mirror}",
        f"valkey.image.registry={mirror}",
        f"livekit-server.image.repository={mirror}/livekit/livekit-server",
    )
    ha = (
        "valkey.replica.enabled=true",
        "valkey.sentinel.enabled=true",
        "valkey.haproxy.enabled=true",
        "valkey.persistence.keepOnUninstall=null",
        f"valkey.sentinel.password={strong_secret()}",
    )

    render_error(*base_mirror, *ha, message="valkey.haproxy.image.registry")
    render(*base_mirror, *ha, f"valkey.haproxy.image.registry={mirror}")

    render_error(
        *base_mirror,
        "valkey.metrics.enabled=true",
        message="valkey.metrics.exporter.image.registry",
    )
    render(
        *base_mirror,
        "valkey.metrics.enabled=true",
        f"valkey.metrics.exporter.image.registry={mirror}",
    )


# -------------------------------------------------------------------------- L-16, L-17, L-18, L-20


def test_dockerignore_makefile_and_doc_drifts_fixed() -> None:
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for entry in ("recordings/", "charts/", "docs/", "dashboard/e2e/"):
        assert entry in dockerignore
    assert not (ROOT / "dashboard/.dockerignore").exists()

    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "cd dashboard && npm ci --ignore-scripts && npm run build" in makefile
    assert "CLUSTER_NAME=$(CLUSTER_NAME) bash deploy/kind/scripts/kind-e2e-ui.sh" in makefile

    deploy_doc = (ROOT / "docs/deployment.md").read_text(encoding="utf-8")
    assert "livekitSip.enabled" not in deploy_doc
    assert "The chart cannot checksum a Secret it does not render" not in deploy_doc
    assert "helm template --is-upgrade" in deploy_doc

    chart_readme = (CHART_DIR / "README.md").read_text(encoding="utf-8")
    assert "always get this PDB from the gateway" not in chart_readme
    assert "follow the same `pdb.activeAgents.enabled` setting" in chart_readme

    gen_script = (ROOT / "scripts/gen_values_schema.py").read_text(encoding="utf-8")
    assert "test_chart_schema.py" not in gen_script
    assert "test_chart_subcharts.py" in gen_script

    prior_report = (ROOT / "docs/review-findings-2026-11-27.md").read_text(encoding="utf-8")
    assert "uncommitted working tree on `operator-node-address-discovery`" not in prior_report
    assert "| OPS-4 | Medium | Done |" in prior_report
    assert "| OPS-4 | Medium | Fixed |" not in prior_report
