"""Dockerfiles, the release workflow, kind E2E scripts and doc drift."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from helm_render import (
    CHART_DIR,
    ROOT,
    requires_helm,
)

# ------------------------------------------------------------------------------------- Dockerfiles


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


# -------------------------------------------------------------------------------- release workflow


def test_release_workflow_gates_pypi_and_validates_semver_without_build_metadata(
    tmp_path: Path,
) -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    jobs = wf["jobs"]

    # The tag must match every package and chart version, checked in `meta` before any job
    # publishes; every publishing job needs `meta`, and pypi-publish waits for the chart.
    verify_steps = [
        s for s in jobs["meta"]["steps"] if s.get("name", "").startswith("Verify package and")
    ]
    assert len(verify_steps) == 1
    verify_run = verify_steps[0]["run"]
    for name in ("common", "runner", "cli", "gateway", "operator"):
        assert f'"{name}"' in verify_run
    assert "charts/voiceplane/Chart.yaml" in verify_run
    assert "appVersion" in verify_run
    for job in ("images", "pypi-build", "helm"):
        assert "meta" in jobs[job]["needs"]
    assert "helm" in jobs["pypi-publish"]["needs"]

    def run_verify(version: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-e", "-c", verify_run],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env={**os.environ, "RELEASE_VERSION": version},
        )

    chart_version = yaml.safe_load((ROOT / "charts/voiceplane/Chart.yaml").read_text())["version"]
    assert run_verify(chart_version).returncode == 0
    assert run_verify("99.0.0").returncode != 0

    # The SemVer regex forbids +build and fails fast on invalid manual version or invalid tag.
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
    assert "version=0.0.0-abcdef1" in (tmp_path / "gh_out").read_text()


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

    # kind-e2e runs only when release.yml calls CI with run-kind-e2e: true (never on a schedule,
    # push or pull request).
    on_block = ci.get("on") or ci.get(True)
    assert "schedule" not in on_block
    assert "run-kind-e2e" in on_block["workflow_call"]["inputs"]
    assert "inputs.run-kind-e2e" in str(ci["jobs"]["kind-e2e"]["if"])
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    assert release["jobs"]["ci"]["with"]["run-kind-e2e"] is True

    # Syntax-check all bash run blocks in publish-image/action.yml
    if shutil.which("bash"):
        for s in steps:
            if "run" in s:
                res = subprocess.run(["bash", "-n"], input=s["run"], text=True, capture_output=True)
                assert res.returncode == 0, f"{s.get('name')}: {res.stderr}"


# -------------------------------------------------------------- kind enterprise image tag and docs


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

    deploy_doc = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted((ROOT / "docs/deploy").glob("*.md"))
    )
    assert ".items[*].endpoints[*]" not in deploy_doc
    assert (
        "kubectl get endpointslice -n default kubernetes -o jsonpath='{.endpoints[*].addresses[*]}'"
        in deploy_doc
    )
    assert "kubectl get svc -n default kubernetes" in deploy_doc


# ---------------------------------------------------------- dockerignore, Makefile and doc drift


def test_dockerignore_makefile_and_doc_drifts_fixed() -> None:
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for entry in ("recordings/", "charts/", "docs/", "dashboard/e2e/"):
        assert entry in dockerignore
    assert not (ROOT / "dashboard/.dockerignore").exists()

    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "cd dashboard && npm ci --ignore-scripts && npm run build" in makefile
    assert "CLUSTER_NAME=$(CLUSTER_NAME) bash deploy/kind/scripts/kind-e2e-ui.sh" in makefile

    deploy_doc = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted((ROOT / "docs/deploy").glob("*.md"))
    )
    assert "livekitSip.enabled" not in deploy_doc
    assert "The chart cannot checksum a Secret it does not render" not in deploy_doc
    assert "helm template --is-upgrade" in deploy_doc

    chart_readme = (CHART_DIR / "README.md").read_text(encoding="utf-8")
    assert "always get this PDB from the gateway" not in chart_readme
    assert "follow the same `pdb.activeAgents.enabled` setting" in chart_readme

    gen_script = (ROOT / "scripts/gen_values_schema.py").read_text(encoding="utf-8")
    assert "test_chart_schema.py" not in gen_script
    assert "test_chart_subcharts.py" in gen_script


# ---------------------------------------------------------------- API server CIDRs in kind scripts


@requires_helm
def test_kind_scripts_pin_the_api_server_cidrs() -> None:
    lib = (ROOT / "deploy" / "kind" / "scripts" / "lib.sh").read_text(encoding="utf-8")
    assert "networkPolicy.apiServerCidrs" in lib
    for script in ("kind-up.sh", "kind-e2e-enterprise.sh"):
        text = (ROOT / "deploy" / "kind" / "scripts" / script).read_text(encoding="utf-8")
        assert "api_server_cidr_args" in text and '"${API_SERVER_ARGS[@]}"' in text, script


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
