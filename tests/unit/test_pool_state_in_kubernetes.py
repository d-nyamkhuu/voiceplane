"""Warm-pool state lives in pod labels (docs/design/pool-state-in-kubernetes.md).

Covers the pieces that replaced the Redis pool: the Gateway's pod watch cache, conditional
claim/release patches, the maxAgents cap from occupancy, cold-start waiting and its demand
endpoint, the cache-miss session lookup, and the Operator's demand poller.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace
from typing import Any

import pytest
from helm_render import render, requires_helm
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.auth import (
    pool_demand_key,
    sign_internal_request,
    verify_internal_request,
)
from voiceplane_common.constants import PodState
from voiceplane_common.crd import ScalingSpec, VoiceAgentSpec, compute_revision
from voiceplane_common.podstate import is_test_failure, transition_ops
from voiceplane_gateway.k8s_client import PodPatchRejected
from voiceplane_gateway.metrics import POD_CLAIM_CONFLICTS
from voiceplane_gateway.pod_cache import PodCache
from voiceplane_gateway.pool_manager import (
    ColdStartTimeoutError,
    PoolManager,
    PoolNotReadyError,
    PoolSaturatedError,
)
from voiceplane_operator.demand_poller import DEMAND_PATH, GatewayDemandPoller

NS, AGENT = "voiceplane-agents", "bot"


def _spec(**scaling: Any) -> VoiceAgentSpec:
    return VoiceAgentSpec(image="img:1", scaling=ScalingSpec(**scaling))


def _conflicts(reason: str) -> float:
    return POD_CLAIM_CONFLICTS.labels(reason=reason)._value.get()


# ------------------------------------------------------------------ podstate


def test_transition_ops_test_first_then_write() -> None:
    ops = transition_ops(
        PodState.WARM,
        PodState.ACTIVE,
        expect_revision="r1",
        set_labels={"voiceplane.io/session-id": "s1"},
        set_annotations={"a/b": "1"},
    )
    assert [o["op"] for o in ops] == ["test", "test", "replace", "add", "add"]
    assert ops[0] == {
        "op": "test",
        "path": "/metadata/labels/voiceplane.io~1state",
        "value": "warm",
    }
    assert ops[-1]["path"] == "/metadata/annotations/a~1b"


def test_only_a_failed_test_counts_as_a_lost_race() -> None:
    assert is_test_failure(422, "testing value /metadata/labels/x failed: test failed")
    assert is_test_failure(422, "test operation does not apply: is missing path: /x")
    assert not is_test_failure(422, "add operation does not apply: doc is missing path: /x")
    assert not is_test_failure(409, "test failed")


# ----------------------------------------------------------------- pod cache


class ExpiringSource:
    """Pod source whose first watch fails with 410 after a pod vanished without an event."""

    def __init__(self, k8s: Any) -> None:
        self.k8s = k8s
        self.lists = 0
        self.watches = 0

    async def list_managed_pods(self) -> tuple[list[dict[str, Any]], str]:
        self.lists += 1
        return await self.k8s.list_managed_pods()

    async def watch_managed_pods(self, rv: str):  # type: ignore[no-untyped-def]
        self.watches += 1
        if self.watches == 1:
            self.k8s.raw_pods.pop((NS, "vanish"))  # deleted while the watch was down
            raise ApiException(status=410, reason="Gone")
        async for event in self.k8s.watch_managed_pods(rv):
            yield event


async def test_cache_relists_after_410_and_drops_pods_deleted_in_the_gap(k8s) -> None:
    k8s.add_pod(NS, "keep", agent=AGENT, revision="r1")
    k8s.add_pod(NS, "vanish", agent=AGENT, revision="r1")
    source = ExpiringSource(k8s)
    cache = PodCache(source, relist_backoff_seconds=0.01)
    task = asyncio.create_task(cache.run())
    try:
        for _ in range(100):
            if source.lists >= 2:
                break
            await asyncio.sleep(0.01)
        await k8s.settle()
        assert source.lists >= 2, "a 410 forces a fresh LIST"
        assert cache.get(NS, "vanish") is None and cache.get(NS, "keep") is not None
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_cache_follows_watch_events_and_never_regresses_on_older_versions(
    k8s, make_pool
) -> None:
    pool = await make_pool()
    k8s.add_pod(NS, "p1", agent=AGENT, revision="r1")
    await k8s.settle()
    owner = f"uid-{NS}-{AGENT}"
    assert [p.name for p in pool.cache.warm_candidates(NS, AGENT, "r1", owner_uid=owner)] == ["p1"]
    current = k8s.raw_pods[(NS, "p1")]
    stale = {**current, "metadata": {**current["metadata"], "resourceVersion": "1"}}
    stale["metadata"]["labels"] = {
        **current["metadata"]["labels"],
        "voiceplane.io/state": "pending",
    }
    pool.cache.observe(stale)
    assert pool.cache.get(NS, "p1").state == "warm"
    k8s.delete_pod(NS, "p1")
    await k8s.settle()
    assert pool.cache.get(NS, "p1") is None


async def test_claim_waits_for_the_first_list_and_then_refuses_with_503(k8s) -> None:
    pool = PoolManager(k8s, PodCache(k8s), cache_sync_timeout_seconds=0.01)
    with pytest.raises(PoolNotReadyError):
        await pool.claim_pod(NS, AGENT, _spec(), "s1")


# --------------------------------------------------------------------- claim


async def test_a_claimed_pod_that_is_being_deleted_is_given_up(k8s, make_pool) -> None:
    rev = compute_revision(_spec())
    k8s.add_pod(NS, "draining-node", agent=AGENT, revision=rev)
    pool = await make_pool()
    # A node drain marks the pod deleting; the label still says WARM, so `test` passes.
    k8s.raw_pods[(NS, "draining-node")]["metadata"]["deletionTimestamp"] = "2026-11-29T00:00:00Z"
    before = _conflicts("terminating")
    assert await pool._claim_one(pool.cache.get(NS, "draining-node"), "s1") is None
    assert _conflicts("terminating") == before + 1
    labels = k8s.pod_labels(NS, "draining-node")
    assert labels["voiceplane.io/state"] == "terminated"
    assert "voiceplane.io/session-id" not in labels


async def test_an_invalid_patch_is_counted_and_never_passes_as_a_lost_race(
    k8s, make_pool, caplog: pytest.LogCaptureFixture
) -> None:
    rev = compute_revision(_spec())
    k8s.add_pod(NS, "p1", agent=AGENT, revision=rev)
    pool = await make_pool()

    async def broken(*_a: Any, **_kw: Any) -> None:
        raise PodPatchRejected("add operation does not apply: doc is missing path")

    k8s.json_patch_pod = broken
    before_invalid, before_race = _conflicts("invalid_patch"), _conflicts("lost_race")
    assert await pool._claim_one(pool.cache.get(NS, "p1"), "s1") is None
    assert _conflicts("invalid_patch") == before_invalid + 1
    assert _conflicts("lost_race") == before_race
    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_max_agents_counts_active_and_draining_pods_that_have_not_exited(
    k8s, make_pool
) -> None:
    spec = _spec(maxAgents=2)
    rev = compute_revision(spec)
    k8s.add_pod(NS, "a1", agent=AGENT, revision=rev, state=PodState.ACTIVE, session_id="x1")
    k8s.add_pod(NS, "d1", agent=AGENT, revision="old", state=PodState.DRAINING, session_id="x2")
    k8s.add_pod(NS, "gone", agent=AGENT, revision=rev, state=PodState.ACTIVE, phase="Succeeded")
    k8s.add_pod(NS, "w1", agent=AGENT, revision=rev)
    pool = await make_pool()
    assert pool.cache.occupied(NS, AGENT) == 2
    with pytest.raises(PoolSaturatedError):
        await pool.claim_pod(NS, AGENT, spec, "s-new")
    assert k8s.pod_labels(NS, "w1")["voiceplane.io/state"] == "warm"
    # A deleting ACTIVE pod may still carry a call: it keeps its slot until it exits.
    k8s.update_pod(NS, "a1", lambda raw: raw["metadata"].update(deletionTimestamp="now"))
    await k8s.settle()
    assert pool.cache.occupied(NS, AGENT) == 2


async def test_cold_start_counts_demand_and_claims_the_pod_once_it_turns_warm(
    k8s, make_pool
) -> None:
    spec = _spec(minAgents=0, coldStartTimeoutSeconds=5)
    rev = compute_revision(spec)
    await k8s.upsert_agent(AGENT, spec)
    pool = await make_pool()
    claim = asyncio.create_task(pool.claim_pod(NS, AGENT, spec, "s-cold"))
    for _ in range(50):
        if pool.demand_snapshot():
            break
        await asyncio.sleep(0.01)
    assert pool.demand_snapshot() == [
        {"namespace": NS, "agent": AGENT, "revision": rev, "waiters": 1}
    ]
    # The operator creates and promotes a pod; the waiter sees it through its own watch.
    k8s.add_pod(NS, "cold-1", agent=AGENT, revision=rev, state=PodState.PENDING, ready=False)
    await k8s.settle()
    assert not claim.done()
    k8s.update_pod(
        NS,
        "cold-1",
        lambda raw: (
            raw["metadata"]["labels"].update({"voiceplane.io/state": "warm"}),
            raw["status"]["conditions"][0].update(status="True"),
        ),
    )
    claimed = await asyncio.wait_for(claim, 2.0)
    assert claimed.pod_name == "cold-1" and claimed.claim_type == "cold"
    assert pool.demand_snapshot() == []


async def test_cold_start_timeout_clears_its_demand(k8s, make_pool) -> None:
    spec = _spec(minAgents=0)
    await k8s.upsert_agent(AGENT, spec)
    object.__setattr__(spec.scaling, "coldStartTimeoutSeconds", 1)  # below the API minimum
    pool = await make_pool()
    t0 = time.monotonic()
    with pytest.raises(ColdStartTimeoutError):
        await pool.claim_pod(NS, AGENT, spec, "s-late")
    assert time.monotonic() - t0 < 3
    assert pool.demand_snapshot() == []


# -------------------------------------------------------- lookups and release


async def test_session_lookup_falls_back_to_the_pod_named_in_the_session(k8s, make_pool) -> None:
    rev = compute_revision(_spec())
    await k8s.upsert_agent(AGENT, _spec())
    k8s.add_pod(NS, "p1", agent=AGENT, revision=rev, pod_ip="10.0.0.7")
    replica_a = await make_pool()
    # Replica B's cache was synced before the claim and has not seen its watch event yet.
    stale_cache = PodCache(k8s)
    stale_cache._replace_all((await k8s.list_managed_pods())[0])
    stale_cache._synced.set()

    async def lookup(session_id: str) -> tuple[str, str] | None:
        return (NS, "p1") if session_id == "s1" else None

    replica_b = PoolManager(k8s, stale_cache, session_pod_lookup=lookup)
    await replica_a.claim_pod(NS, AGENT, _spec(), "s1")
    found = await replica_b.get_session_pod("s1")
    assert found is not None and found.pod_ip == "10.0.0.7"
    assert await replica_b.get_session_pod("unknown") is None


async def test_release_follows_a_drain_that_happened_after_the_cache_saw_it(k8s, make_pool) -> None:
    rev = compute_revision(_spec())
    k8s.add_pod(NS, "p1", agent=AGENT, revision=rev, state=PodState.ACTIVE, session_id="s1")
    pool = await make_pool()
    # The operator marks it DRAINING; this replica's cache still says ACTIVE.
    raw = k8s.raw_pods[(NS, "p1")]
    raw["metadata"]["labels"]["voiceplane.io/state"] = "draining"
    assert await pool.release_pod("s1", NS, AGENT, "p1", rev) is True
    assert k8s.pod_labels(NS, "p1")["voiceplane.io/state"] == "terminated"


# ------------------------------------------------------------ demand endpoint


async def test_demand_endpoint_requires_the_operator_signature(
    gateway_app, asgi_client, k8s
) -> None:
    secret = "demand-internal-secret-32-chars-min!"
    app = gateway_app(internal_auth_secret=secret)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        assert (await client.get(DEMAND_PATH)).status_code == 401
        wrong = sign_internal_request("x" * 32, b"", method="GET", path=DEMAND_PATH)
        assert (await client.get(DEMAND_PATH, headers=wrong)).status_code == 401
        app.state.ctx.pool._add_demand((NS, AGENT, "r1"), 2)
        good = sign_internal_request(pool_demand_key(secret), b"", method="GET", path=DEMAND_PATH)
        resp = await client.get(DEMAND_PATH, headers=good)
        assert resp.status_code == 200
        assert resp.json() == {
            "demand": [{"namespace": NS, "agent": AGENT, "revision": "r1", "waiters": 2}]
        }


# ------------------------------------------------------------------- poller


def _gateway_pod(name: str, ip: str, *, ready: bool = True) -> Any:
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, deletion_timestamp=None),
        status=SimpleNamespace(
            phase="Running",
            pod_ip=ip,
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
        ),
    )


async def test_poller_sums_gateways_signs_requests_and_forgets_silent_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "poll-internal-secret-32-chars-min-ok!"
    pods = [_gateway_pod("gw-1", "10.0.0.1"), _gateway_pod("gw-2", "10.0.0.2"),
            _gateway_pod("gw-3", "10.0.0.3", ready=False)]  # fmt: skip

    async def list_pods(**_kw: Any) -> Any:
        return SimpleNamespace(items=pods)

    answers = {
        "10.0.0.1": [{"namespace": NS, "agent": AGENT, "revision": "r1", "waiters": 2}],
        "10.0.0.2": [
            {"namespace": NS, "agent": AGENT, "revision": "r1", "waiters": 1},
            {"namespace": NS, "agent": AGENT, "revision": "c1", "waiters": 3},
        ],
    }
    seen: list[str] = []

    class Resp:
        def __init__(self, ip: str) -> None:
            self.ip = ip

        async def __aenter__(self) -> Resp:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def raise_for_status(self) -> None:
            if self.ip not in answers:
                raise RuntimeError("down")

        async def json(self) -> dict[str, Any]:
            return {"demand": answers[self.ip]}

    class Session:
        def get(self, url: str, headers: dict[str, str]) -> Resp:
            assert verify_internal_request(
                secret=pool_demand_key(secret),
                body=b"",
                timestamp_header=headers["X-Voiceplane-Timestamp"],
                signature_header=headers["X-Voiceplane-Signature"],
                method="GET",
                path=DEMAND_PATH,
                nonce_header=headers["X-Voiceplane-Nonce"],
                version_header=headers["X-Voiceplane-Sig-Version"],
            )
            ip = url.split("//")[1].split(":")[0]
            seen.append(ip)
            return Resp(ip)

    changed: list[tuple[str, str]] = []
    poller = GatewayDemandPoller(
        SimpleNamespace(list_namespaced_pod=list_pods),
        namespace="voiceplane-system",
        label_selector="app.kubernetes.io/component=gateway",
        port=8000,
        internal_auth_secret=secret,
        interval_seconds=0.01,
        on_change=lambda ns, ag: changed.append((ns, ag)),
    )
    await poller.poll_once(Session())  # type: ignore[arg-type]
    assert sorted(seen) == ["10.0.0.1", "10.0.0.2"], "unready gateways are not polled"
    assert poller.demands(NS, AGENT, "r1", "c1") == (6, 3, 3)
    assert changed == [(NS, AGENT)]

    # gw-2 stops answering: its last answer is kept briefly, then forgotten.
    del answers["10.0.0.2"]
    await poller.poll_once(Session())  # type: ignore[arg-type]
    assert poller.demands(NS, AGENT, "r1", "c1") == (6, 3, 3)
    stale_ts, demand = poller._by_gateway["gw-2"]
    poller._by_gateway["gw-2"] = (stale_ts - 60, demand)
    await poller.poll_once(Session())  # type: ignore[arg-type]
    assert poller.demands(NS, AGENT, "r1", "c1") == (2, 2, 0)
    assert changed[-1] == (NS, AGENT)


# ------------------------------------------------- real client, raw responses


class _RawResponse:
    def __init__(self, status: int, body: bytes, reason: str = "") -> None:
        self.status, self._body, self.reason = status, body, reason
        self.released = False

    async def read(self) -> bytes:
        return self._body

    def release(self) -> None:
        self.released = True


def _client(core: Any) -> Any:
    from voiceplane_gateway.k8s_client import K8sControlPlane

    cp = K8sControlPlane.__new__(K8sControlPlane)
    cp.default_namespace = NS
    cp._core, cp._custom, cp.connected = core, SimpleNamespace(), True
    return cp


async def test_raw_responses_raise_on_error_statuses_instead_of_parsing_them() -> None:
    import json

    pod = {"metadata": {"name": "p1", "namespace": NS}}
    generic_422 = json.dumps(
        {
            "kind": "Status",
            "code": 422,
            "message": "the server rejected our request due to an error in our request",
            "details": {"causes": [{"message": "testing value /x failed: test failed"}]},
        }
    ).encode()
    responses: list[_RawResponse] = []

    async def respond(*_a: Any, **_kw: Any) -> _RawResponse:
        return responses.pop(0)

    core = SimpleNamespace(
        patch_namespaced_pod=respond,
        read_namespaced_pod=respond,
        list_namespaced_pod=respond,
    )
    cp = _client(core)

    responses[:] = [_RawResponse(200, json.dumps(pod).encode())]
    assert await cp.json_patch_pod("p1", NS, []) == pod
    responses[:] = [_RawResponse(404, b'{"code":404}')]
    assert await cp.json_patch_pod("p1", NS, []) is None
    responses[:] = [_RawResponse(422, generic_422)]
    with pytest.raises(PodPatchRejected) as rejected:
        await cp.json_patch_pod("p1", NS, [])
    assert "test failed" in str(rejected.value), "the causes' text is kept"
    responses[:] = [_RawResponse(403, b'{"code":403,"message":"forbidden"}', "Forbidden")]
    with pytest.raises(ApiException) as forbidden:
        await cp.read_pod_raw("p1", NS)
    assert forbidden.value.status == 403
    # A forbidden LIST must fail the cache sync, not look like an empty pool.
    responses[:] = [_RawResponse(403, b'{"code":403,"message":"forbidden"}', "Forbidden")]
    with pytest.raises(ApiException):
        await cp.list_namespace_pods(NS)
    page = {"metadata": {"resourceVersion": "42"}, "items": [pod]}
    responses[:] = [_RawResponse(200, json.dumps(page).encode())]
    assert await cp.list_namespace_pods(NS) == ([pod], "42")


async def test_a_pod_lost_mid_call_is_reported_once_and_released_pods_are_not(
    k8s, make_pool
) -> None:
    """The watch reports a deleted or exited pod that still carries a call, nothing else."""
    pool = await make_pool()
    lost: list[tuple[str, str]] = []
    pool.cache.on_call_pod_lost = lambda pod, reason: lost.append((pod.name, reason))
    k8s.add_pod(NS, "crashed", agent=AGENT, revision="r1", state=PodState.ACTIVE, session_id="s1")
    k8s.add_pod(NS, "exited", agent=AGENT, revision="r1", state=PodState.DRAINING, session_id="s2")
    k8s.add_pod(NS, "released", agent=AGENT, revision="r1", state=PodState.TERMINATED)
    k8s.add_pod(NS, "warm", agent=AGENT, revision="r1")
    await k8s.settle()
    assert lost == []

    k8s.delete_pod(NS, "crashed")  # kubectl delete --force, node power-off
    k8s.update_pod(NS, "exited", lambda raw: raw["status"].update({"phase": "Failed"}))
    k8s.delete_pod(NS, "released")
    k8s.delete_pod(NS, "warm")
    await k8s.settle()
    assert lost == [("crashed", "deleted"), ("exited", "failed")]

    k8s.delete_pod(NS, "exited")  # already reported when it failed
    await k8s.settle()
    assert lost == [("crashed", "deleted"), ("exited", "failed")]


async def test_a_lost_pod_ends_only_the_active_session_it_was_serving(monkeypatch) -> None:
    from voiceplane_gateway import session_lifecycle
    from voiceplane_gateway.pod_cache import CachedPod

    finished: list[tuple[str, str | None]] = []

    async def fake_finish(_ctx: Any, session: Any, *, status: str, exit_reason: str | None, **_kw):
        finished.append((session.sessionId, exit_reason))
        assert status == "error"
        return session

    monkeypatch.setattr(session_lifecycle, "finish_session", fake_finish)
    records = {
        "s-live": SimpleNamespace(sessionId="s-live", status="active", podName="p1", namespace=NS),
        "s-done": SimpleNamespace(
            sessionId="s-done", status="completed", podName="p1", namespace=NS
        ),
        "s-moved": SimpleNamespace(
            sessionId="s-moved", status="active", podName="other", namespace=NS
        ),
    }

    async def get_session(sid: str) -> Any:
        return records.get(sid)

    ctx = SimpleNamespace(sessions=SimpleNamespace(get_session=get_session))

    def pod(session_id: str) -> CachedPod:
        return CachedPod.from_raw(
            {
                "metadata": {
                    "name": "p1",
                    "namespace": NS,
                    "labels": {
                        "voiceplane.io/state": "active",
                        "voiceplane.io/session-id": session_id,
                    },
                },
                "status": {"phase": "Running"},
            }
        )

    lost = session_lifecycle.finish_session_of_lost_pod
    assert await lost(ctx, pod("s-live"), "deleted") is True  # type: ignore[arg-type]
    assert await lost(ctx, pod("s-done"), "deleted") is False  # type: ignore[arg-type]
    assert await lost(ctx, pod("s-moved"), "deleted") is False  # type: ignore[arg-type]
    assert await lost(ctx, pod("s-unknown"), "deleted") is False  # type: ignore[arg-type]
    assert finished == [("s-live", "pod_deleted")]


async def test_the_active_calls_pdb_is_created_once_and_left_alone_when_it_matches() -> None:
    """The chart and the gateway write one same-named PDB in the agents namespace.

    Two PDBs over the same pod make the eviction API refuse every eviction of it, so the
    gateway must not add a second one, nor rewrite Helm's when the spec already matches.
    """
    from kubernetes_asyncio.client import ApiClient, V1PodDisruptionBudget
    from voiceplane_common.constants import AGENT_ACTIVE_PDB_NAME
    from voiceplane_gateway.k8s_client import K8sControlPlane

    api = ApiClient()
    stored: dict[str, Any] = {}
    calls: list[str] = []

    async def read(name: str, namespace: str) -> Any:
        if name not in stored:
            raise ApiException(status=404)
        return api._ApiClient__deserialize(stored[name], V1PodDisruptionBudget)

    async def create(namespace: str, body: dict[str, Any]) -> None:
        calls.append("create")
        stored[body["metadata"]["name"]] = {
            **body,
            "metadata": {**body["metadata"], "resourceVersion": "1"},
        }

    async def replace(name: str, namespace: str, body: dict[str, Any]) -> None:
        calls.append("replace")
        stored[name] = body

    cp = K8sControlPlane.__new__(K8sControlPlane)
    cp.connected, cp._api_client = True, api
    cp._policy = SimpleNamespace(
        read_namespaced_pod_disruption_budget=read,
        create_namespaced_pod_disruption_budget=create,
        replace_namespaced_pod_disruption_budget=replace,
    )
    await cp.ensure_active_calls_pdb(NS)
    await cp.ensure_active_calls_pdb(NS)
    assert calls == ["create"], "a matching PDB (e.g. Helm's) is not rewritten"
    assert list(stored) == [AGENT_ACTIVE_PDB_NAME]

    stored[AGENT_ACTIVE_PDB_NAME]["spec"] = {
        **stored[AGENT_ACTIVE_PDB_NAME]["spec"],
        "maxUnavailable": 1,
    }
    await cp.ensure_active_calls_pdb(NS)
    assert calls == ["create", "replace"], "a drifted spec is corrected"
    assert stored[AGENT_ACTIVE_PDB_NAME]["spec"]["maxUnavailable"] == 0
    await api.close()


@requires_helm
def test_chart_and_gateway_name_the_agents_namespace_pdb_the_same() -> None:
    from voiceplane_common.constants import AGENT_ACTIVE_PDB_NAME

    docs = render(show_only=["templates/pdb.yaml"])
    names = {d["metadata"]["name"] for d in docs if d["metadata"].get("namespace") == NS}
    assert names == {AGENT_ACTIVE_PDB_NAME}
