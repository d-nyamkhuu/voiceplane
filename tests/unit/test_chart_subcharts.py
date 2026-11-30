"""Helm chart tests for the subchart wiring (valkey, postgresql, livekit-server, egress).

The official livekit-server / egress charts take their config as literals (no templating), so
this chart validates every literal that has to match a value of its own and fails the render with
the exact value to set. These tests cover that cross-checking, the Secrets this chart renders for
the subcharts, naming, checksums and the helm test hook.
"""

from __future__ import annotations

import yaml
from helm_render import (
    API_CIDR,
    CHART_DIR,
    GUARD_OFF,
    container,
    env,
    find,
    render,
    render_error,
    requires_helm,
    secret_data,
    strong_secret,
)

pytestmark = requires_helm

REDIS_PW = strong_secret()
LK_SECRET = strong_secret()
BASE = (
    "platform.clientSideRender=true",
    *API_CIDR,
    "gateway.existingSecret=voiceplane-app",
    f"livekit.apiSecret={LK_SECRET}",
    f"redis.password={REDIS_PW}",
)
POSTGRES = (
    "postgresql.enabled=true",
    f"postgresql.auth.password={strong_secret()}",
    f"postgresql.auth.postgresPassword={strong_secret()}",
    # Several replicas on Postgres keep recordings off a per-pod filesystem.
    "gateway.recordingStorage.backend=s3",
    "gateway.recordingStorage.s3.bucket=rec",
)


def media(release: str = "voiceplane") -> tuple[str, ...]:
    """SIP + egress on, with the literal Redis / API-secret blocks those charts need."""
    return (
        "sip.enabled=true",
        "egress.enabled=true",
        f"egress.egress.api_secret={LK_SECRET}",
        f"egress.egress.redis.address={release}-valkey:6379",
        f"egress.egress.redis.password={REDIS_PW}",
        f"livekit-server.livekit.redis.address={release}-valkey:6379",
        f"livekit-server.livekit.redis.password={REDIS_PW}",
    )


# ---------------------------------------------------------------- postgresql


def test_bundled_postgres_uses_the_official_image_and_keeps_the_password_out_of_the_url() -> None:
    docs = render(*POSTGRES, "gateway.replicas=2", base=BASE)
    sts = find(docs, "StatefulSet", "voiceplane-postgresql")
    pg = sts["spec"]["template"]["spec"]["containers"][0]
    assert pg["image"].startswith("docker.io/library/postgres:")
    pg_env = env(pg)
    assert pg_env["POSTGRES_PASSWORD_FILE"]["value"].endswith("/postgres-password")
    assert "POSTGRES_PASSWORD" not in pg_env  # files only, never env values
    assert pg_env["PGDATA"]["value"].startswith("/var/lib/postgresql/data/")
    assert sts["spec"]["template"]["spec"]["securityContext"]["runAsNonRoot"] is True

    gw = env(container(docs, "voiceplane-gateway"))
    url = gw["VOICEPLANE_DATABASE_URL"]["value"]
    assert url == (
        "postgresql+asyncpg://voiceplane@voiceplane-postgresql.voiceplane-system.svc.cluster.local"
        ":5432/voiceplane"
    )
    assert gw["VOICEPLANE_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "voiceplane-postgresql",
        "key": "password",
    }
    assert set(secret_data(docs, "voiceplane-postgresql")) == {"password", "postgres-password"}
    # No SQLite PVC once the gateway runs on Postgres.
    assert not [d for d in docs if d["metadata"]["name"] == "voiceplane-gateway-data"]


def test_postgres_accepts_only_the_gateway() -> None:
    spec = find(render(*POSTGRES, base=BASE), "NetworkPolicy", "voiceplane-postgresql")["spec"]
    assert spec["podSelector"]["matchLabels"]["app.kubernetes.io/name"] == "postgresql"
    assert spec["ingress"] == [{
        "from": [{"podSelector": {"matchLabels": {
            "app.kubernetes.io/instance": "voiceplane", "app.kubernetes.io/component": "gateway",
        }}}],
        "ports": [{"protocol": "TCP", "port": 5432}],
    }]  # fmt: skip
    assert spec["policyTypes"] == ["Ingress", "Egress"] and "egress" not in spec


def test_postgres_cannot_be_combined_with_another_database() -> None:
    render_error(*POSTGRES, "gateway.databaseUrl=postgresql+asyncpg://db/x", base=BASE,
                 message="postgresql.enabled")  # fmt: skip


# ---------------------------------------------------------------- livekit-server / egress


def test_livekit_server_gets_its_keys_from_a_chart_rendered_key_file() -> None:
    docs = render(base=BASE)
    assert yaml.safe_load(secret_data(docs, "voiceplane-livekit-keys")["keys.yaml"]) == {
        "voiceplane": LK_SECRET
    }
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_LIVEKIT_INTERNAL_URL"]["value"] == (
        "ws://voiceplane-livekit-server.voiceplane-system.svc.cluster.local:80"
    )
    sa = find(docs, "ServiceAccount", "voiceplane-livekit-server")
    assert sa["automountServiceAccountToken"] is False


def test_livekit_exposure_service_is_opt_in_and_pins_node_ports() -> None:
    docs = render(
        "livekit.service.type=NodePort", "livekit.service.wsNodePort=30780",
        "livekit.service.rtcTcpNodePort=30781", "livekit.service.rtcUdpNodePort=30782",
        base=BASE,
    )  # fmt: skip
    svc = find(docs, "Service", "voiceplane-livekit")["spec"]
    assert svc["type"] == "NodePort" and svc["externalTrafficPolicy"] == "Local"
    assert svc["selector"] == {
        "app.kubernetes.io/instance": "voiceplane",
        "app.kubernetes.io/name": "livekit-server",
    }
    assert {(p["name"], p["port"], p["protocol"], p["nodePort"]) for p in svc["ports"]} == {
        ("ws", 7880, "TCP", 30780),
        ("rtc-tcp", 7881, "TCP", 30781),
        ("rtc-udp", 7882, "UDP", 30782),
    }


def test_subchart_literals_are_cross_checked_against_this_release() -> None:
    # Another release name: every release-dependent literal must be set, with the exact value.
    render_error(base=BASE, release="acme",
                 message='set livekit-server.livekit.webhook.urls to '
                         '["http://acme-gateway:8000/internal/livekit/webhook"]')  # fmt: skip
    acme_hook = (
        "livekit-server.livekit.webhook.urls[0]=http://acme-gateway:8000/internal/livekit/webhook"
    )
    render(acme_hook, base=BASE, release="acme")
    render_error(acme_hook, *media("acme"), base=BASE, release="acme",
                 message='egress.egress.ws_url must point at this release\'s LiveKit: set it to '
                         '"ws://acme-livekit-server:80"')  # fmt: skip
    render(acme_hook, *media("acme"), "egress.egress.ws_url=ws://acme-livekit-server:80",
           base=BASE, release="acme")  # fmt: skip

    # Literals that must agree with this chart's credentials.
    render_error(*media(), "egress.egress.api_secret=" + strong_secret(), base=BASE,
                 message="egress.egress.api_secret")  # fmt: skip
    render_error(*media(), "egress.egress.redis.password=" + strong_secret(), base=BASE,
                 message="must equal redis.password")  # fmt: skip
    render_error(*media(), "egress.egress.api_key=other", base=BASE, message="api_key")
    render_error("sip.enabled=true", base=BASE,
                 message='set it to "voiceplane-valkey:6379"')  # fmt: skip
    render(*media(), base=BASE)


def test_livekit_server_disabled_needs_an_external_url() -> None:
    no_lk = ("livekit-server.enabled=false",)
    # Mode C: the API key of the external LiveKit cannot come from the (disabled) server literals.
    render_error(*no_lk, "livekit.internalUrl=ws://lk.example:7880", base=BASE,
                 message="set livekit.apiKey (or livekit.existingSecret)")  # fmt: skip
    docs = render(*no_lk, "livekit.internalUrl=ws://lk.example:7880", "livekit.apiKey=APIext",
                  base=BASE)  # fmt: skip
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_LIVEKIT_INTERNAL_URL"]["value"] == "ws://lk.example:7880"
    assert not [d for d in docs if d["metadata"]["name"].startswith("voiceplane-livekit-server")]


# ---------------------------------------------------------------- naming, labels, checksums


def test_long_release_names_keep_every_name_and_label_a_valid_dns_label() -> None:
    release = "a" * 53  # Helm's limit for release names
    hook = f"livekit-server.livekit.webhook.urls[0]=http://{release}-gateway:8000/internal/livekit/webhook"
    docs = render(hook, base=BASE, release=release)
    # Names that become DNS labels (Services, Pods and the workloads naming them) are limited to
    # 63 characters; other objects (RBAC, policies) may use up to 253.
    dns_label = {"Service", "Pod", "Deployment", "StatefulSet", "DaemonSet"}
    for d in docs:
        meta = d["metadata"]
        if (
            not (meta.get("labels") or {})
            .get("helm.sh/chart", "voiceplane-")
            .startswith("voiceplane-")
        ):
            continue  # subchart objects follow their own chart's naming
        limit = 63 if d["kind"] in dns_label else 253
        assert len(meta["name"]) <= limit, meta["name"]
        for k, v in (meta.get("labels") or {}).items():
            assert len(str(v)) <= 63, (meta["name"], k, v)


def test_full_name_override_renames_chart_resources() -> None:
    docs = render("fullnameOverride=vp",
                  "livekit-server.livekit.webhook.urls[0]=http://vp-gateway:8000/internal/livekit/webhook",
                  base=BASE)  # fmt: skip
    names = {(d["kind"], d["metadata"]["name"]) for d in docs}
    assert ("Deployment", "vp-gateway") in names and ("Deployment", "vp-operator") in names
    # Subcharts are named by their own fullnameOverride, not this chart's.
    assert ("Deployment", "voiceplane-valkey") in names
    labels = find(docs, "Deployment", "vp-gateway")["metadata"]["labels"]
    assert labels["app.kubernetes.io/name"] == "voiceplane"
    renamed = find(render("nameOverride=vplane", base=BASE), "Deployment", "voiceplane-gateway")
    assert renamed["metadata"]["labels"]["app.kubernetes.io/name"] == "vplane"


def test_secret_checksums_roll_the_pods_that_read_them() -> None:
    def checksums(*sets: str) -> dict[str, str]:
        docs = render(*sets, base=BASE)
        return {
            name: find(docs, "Deployment", name)["spec"]["template"]["metadata"]["annotations"][
                "checksum/secrets"
            ]
            for name in ("voiceplane-gateway", "voiceplane-operator")
        }

    before = checksums()
    assert before == checksums()  # stable for the same inputs
    after = checksums(f"redis.password={strong_secret()}")
    # Only the gateway reads Redis; the operator keeps no pool state there (and is not rolled).
    assert before["voiceplane-gateway"] != after["voiceplane-gateway"], (before, after)
    assert before["voiceplane-operator"] == after["voiceplane-operator"], (before, after)


# ---------------------------------------------------------------- helm test


def test_helm_test_hook_is_restricted_and_has_its_own_policy() -> None:
    docs = render(base=BASE, show_only=["templates/tests/test-connection.yaml"])
    pod = find(docs, "Pod", "voiceplane-helm-test")
    assert pod["metadata"]["annotations"]["helm.sh/hook"] == "test"
    spec = pod["spec"]
    assert spec["restartPolicy"] == "Never"
    assert spec["automountServiceAccountToken"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True
    c_sc = spec["containers"][0]["securityContext"]
    assert c_sc["allowPrivilegeEscalation"] is False and c_sc["capabilities"]["drop"] == ["ALL"]
    np = find(docs, "NetworkPolicy", "voiceplane-helm-test")
    assert np["metadata"]["annotations"]["helm.sh/hook"] == "test"
    # The Valkey chart's own auth test runs restricted and inside the Valkey policy.
    full = render(base=BASE)
    vt = find(full, "Pod", "voiceplane-valkey-test-auth-existing")
    assert vt["spec"]["securityContext"]["runAsNonRoot"] is True
    # The gateway admits the test pod despite the namespace default-deny.
    ingress = find(render(base=BASE), "NetworkPolicy", "voiceplane-gateway-ingress")["spec"]
    assert "helm-test" in yaml.safe_dump(ingress)


def test_dependencies_are_vendored_with_a_lock_file() -> None:
    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    lock = yaml.safe_load((CHART_DIR / "Chart.lock").read_text(encoding="utf-8"))
    deps = {d["name"]: d for d in chart["dependencies"]}
    assert set(deps) == {"valkey", "postgresql", "livekit-server", "egress"}
    for name, dep in deps.items():
        assert dep["condition"] == f"{name}.enabled", name
    for d in lock["dependencies"]:
        if d["repository"]:
            assert (CHART_DIR / "charts" / f"{d['name']}-{d['version']}.tgz").is_file(), d
    assert (CHART_DIR / "charts" / "postgresql" / "Chart.yaml").is_file()


# ---------------------------------------------------------------- values.schema.json


def test_values_schema_is_generated_from_values_yaml() -> None:
    import subprocess
    import sys

    script = CHART_DIR.parents[1] / "scripts" / "gen_values_schema.py"
    res = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_helm_values_docs_are_generated_from_values_yaml() -> None:
    import subprocess
    import sys

    script = CHART_DIR.parents[1] / "scripts" / "gen_values_docs.py"
    res = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_values_schema_rejects_typos_and_unknown_enums() -> None:
    render_error("gatway.replicas=2", message="Additional property gatway is not allowed")
    render_error("gateway.service.type=Nodeport", message="gateway.service.type must be one of")
    render_error("gateway.auth.mode=open", message="gateway.auth.mode must be one of")
    # Removed keys still reach templates/validate.yaml, which says where they moved.
    render_error("livekitEgress.enabled=true", message="livekitEgress was replaced")
    render("gateway.resources.limits.cpu=2", "operator.image.tag=1", base=BASE)


# ---------------------------------------------------------------- gateway environment


def test_gateway_plain_env_lives_in_a_configmap_and_rolls_the_pods() -> None:
    docs = render(base=BASE)
    cm = find(docs, "ConfigMap", "voiceplane-gateway-env")["data"]
    assert cm["VOICEPLANE_AUTH_MODE"] == "enforced"
    raw = find(docs, "Deployment", "voiceplane-gateway")["spec"]["template"]
    c = raw["spec"]["containers"][0]
    assert c["envFrom"] == [{"configMapRef": {"name": "voiceplane-gateway-env"}}]
    # Only Secret references (and $(VAR) expansions) stay inline.
    assert all("valueFrom" in e or "$(" in e.get("value", "") for e in c["env"]), c["env"]
    assert "VOICEPLANE_JWT_SECRET" not in cm and LK_SECRET not in yaml.safe_dump(cm)
    before = raw["metadata"]["annotations"]["checksum/config"]
    changed = render("gateway.auth.cookieSecure=false", base=BASE)
    after = find(changed, "Deployment", "voiceplane-gateway")["spec"]["template"]["metadata"]
    assert after["annotations"]["checksum/config"] != before
    # gateway.extraEnv stays in env, which takes precedence over envFrom.
    docs = render("gateway.extraEnv[0].name=VOICEPLANE_AUTH_MODE",
                  "gateway.extraEnv[0].value=optional-override", base=BASE)  # fmt: skip
    inline = find(docs, "Deployment", "voiceplane-gateway")["spec"]["template"]["spec"]
    assert {"name": "VOICEPLANE_AUTH_MODE", "value": "optional-override"} in (
        inline["containers"][0]["env"]
    )


def test_secret_checksums_cover_only_the_keys_a_component_reads() -> None:
    from helm_render import GUARD_OFF

    def checksum(docs: list[dict], name: str) -> str:
        meta = find(docs, "Deployment", name)["spec"]["template"]["metadata"]
        return meta["annotations"]["checksum/secrets"]

    # Offline renders generate fresh secrets: pin every chart-managed one.
    pinned = {k: strong_secret() for k in (
        "gateway.auth.jwtSecret", "gateway.sessionTokenSecret", "gateway.internalAuthSecret",
        "gateway.proxySharedSecret", "redis.password", "livekit.apiSecret",
    )}  # fmt: skip
    base = (*GUARD_OFF, *API_CIDR, *(f"{k}={v}" for k, v in pinned.items()))
    a = render("gateway.auth.adminPassword=" + strong_secret(), base=base)
    b = render("gateway.auth.adminPassword=" + strong_secret(), base=base)
    # The admin password is the gateway's alone: the operator does not roll.
    assert checksum(a, "voiceplane-gateway") != checksum(b, "voiceplane-gateway")
    assert checksum(a, "voiceplane-operator") == checksum(b, "voiceplane-operator")


def test_gateway_rolls_on_an_explicit_database_password_only() -> None:
    def checksum(*sets: str) -> str:
        # Guard off: a client-side render with generated PostgreSQL passwords is refused,
        # but the checksum rules are the same with cluster access.
        docs = render(*POSTGRES[3:], "postgresql.enabled=true", *sets, base=(*GUARD_OFF, *BASE))
        meta = find(docs, "Deployment", "voiceplane-gateway")["spec"]["template"]["metadata"]
        return meta["annotations"]["checksum/secrets"]

    # Generated (no value): stable from the first install on, so upgrades do not roll it.
    assert checksum() == checksum()
    one, two = strong_secret(), strong_secret()
    first = checksum(f"postgresql.auth.password={one}")
    assert first == checksum(f"postgresql.auth.password={one}")
    assert first != checksum(f"postgresql.auth.password={two}")
