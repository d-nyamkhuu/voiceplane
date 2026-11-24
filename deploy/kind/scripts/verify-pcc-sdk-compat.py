#!/usr/bin/env python3
"""Verify official `pipecatcloud` Python SDK compatibility against a live pipecat-kubernetes cluster.

Run with:
    PIPECAT_API_HOST=http://localhost:8000 python deploy/kind/scripts/verify-pcc-sdk-compat.py
(Requires `pip install pipecatcloud` in the active Python environment.)
"""

from __future__ import annotations

import asyncio
import os

from pipecatcloud._utils.deploy_utils import DeployConfigParams, ScalingParams
from pipecatcloud.api import _API
from pipecatcloud.exception import AgentStartError
from pipecatcloud.session import Session, SessionParams


async def main() -> None:
    os.environ.setdefault("PIPECAT_API_HOST", "http://localhost:8000")
    api = _API(token="dev-token", is_cli=False)

    # 1. whoami
    who, err = await api.whoami()
    assert not err and who["user"]["id"] == "self-hosted-admin", (who, err)
    print("PASS [1/16] api.whoami()")

    # 2. organizations
    orgs, err = await api.organizations()
    assert not err and orgs[0]["name"] == "default", (orgs, err)
    cur, err = await api.organizations_current()
    assert not err and cur["name"] == "default", (cur, err)
    org = cur["name"]
    print("PASS [2/16] api.organizations() & organizations_current()")

    # 3. regions
    regions, err = await api.regions(org)
    assert not err and regions[0]["code"] == "local-k8s", (regions, err)
    print("PASS [3/16] api.regions()")

    # 4. agent_profiles_list
    profs, err = await api.agent_profiles_list(org)
    assert not err and len(profs["profiles"]) >= 3, (profs, err)
    print("PASS [4/16] api.agent_profiles_list()")

    # 5. secrets_upsert_fields (bulk write)
    res, err = await api.secrets_upsert_fields(
        fields={"OPENAI_API_KEY": "sk-test", "DEEPGRAM_API_KEY": "dg-test"},
        set_name="sdk-audit-secrets",
        org=org,
    )
    assert not err and res["status"] == "ready", (res, err)
    print("PASS [5/16] api.secrets_upsert_fields()")

    # 6. secrets_list & secrets_get (capability header)
    sets, err = await api.secrets_list(org)
    assert not err and any(s["name"] == "sdk-audit-secrets" for s in sets), (sets, err)
    sget, err = await api.secrets_get(org, "sdk-audit-secrets")
    assert not err and api.secrets_bulk_write is True and len(sget["secrets"]) == 2, (sget, err)
    print("PASS [6/16] api.secrets_list() & secrets_get() (secrets-bulk-write verified)")

    # 7. secrets_reference
    sref, err = await api.secrets_reference("sdk-audit-secrets", "local-k8s", org)
    assert not err and sref["name"] == "sdk-audit-secrets", (sref, err)
    print("PASS [7/16] api.secrets_reference()")

    # 8. secrets_delete (single key)
    sdel, err = await api.secrets_delete("sdk-audit-secrets", "DEEPGRAM_API_KEY", org)
    assert not err and sdel["secretKey"] == "DEEPGRAM_API_KEY", (sdel, err)
    print("PASS [8/16] api.secrets_delete() (single key)")

    # 9. deploy via DeployConfigParams
    cfg = DeployConfigParams(
        agent_name="sdk-audit-agent",
        image="pipecat-k8s/example-livekit-agent:dev",
        secret_set="sdk-audit-secrets",
        agent_profile="agent-1x",
        scaling=ScalingParams(min_agents=1, max_agents=3),
    )
    dep, err = await api.deploy(cfg, org=org)
    assert not err and dep["service"]["name"] == "sdk-audit-agent", (dep, err)
    print("PASS [9/16] api.deploy(DeployConfigParams)")

    # 10. agents list & agent get
    all_agents, err = await api.agents(org)
    assert not err and any(a["name"] == "sdk-audit-agent" for a in all_agents), (all_agents, err)
    one, err = await api.agent("sdk-audit-agent", org)
    assert not err and one["name"] == "sdk-audit-agent", (one, err)
    print("PASS [10/16] api.agents() & api.agent()")

    # Wait briefly for warm pod to become ready
    for _ in range(30):
        one, _ = await api.agent("sdk-audit-agent", org)
        if one and one.get("counts", {}).get("warm", 0) >= 1:
            break
        await asyncio.sleep(1)

    # 11. Session.start() using official public Session SDK
    sess = Session(
        agent_name="sdk-audit-agent",
        api_key="pk_dev_test",
        params=SessionParams(use_daily=False, data={"sdk": "official"}),
    )
    started = await sess.start()
    sid = started["sessionId"]
    pod_name = started["podName"]
    assert sid and started["livekitToken"], started
    print(f"PASS [11/16] Session.start() -> sessionId={sid[:12]} pod={pod_name}")

    # 12. agent_sessions & agent_session
    sess_list, err = await api.agent_sessions("sdk-audit-agent", org)
    assert not err and any(s["sessionId"] == sid for s in sess_list["sessions"]), (sess_list, err)
    sess_one, err = await api.agent_session("sdk-audit-agent", sid, org)
    assert not err and sess_one["sessionId"] == sid, (sess_one, err)
    print("PASS [12/16] api.agent_sessions() & api.agent_session()")

    # 13. agent_logs
    logs, err = await api.agent_logs("sdk-audit-agent", org, limit=20)
    assert not err and isinstance(logs["logs"], list) and len(logs["logs"]) > 0, (logs, err)
    print(f"PASS [13/16] api.agent_logs() ({len(logs['logs'])} lines)")

    # 14. agent_session_terminate
    term, err = await api.agent_session_terminate("sdk-audit-agent", sid, org)
    assert not err and term["terminated"] is True, (term, err)
    print("PASS [14/16] api.agent_session_terminate()")

    # 15. Error handling -> AgentStartError with PCC-404
    try:
        await Session(agent_name="does-not-exist", api_key="pk_dev_test").start()
        raise AssertionError("Expected AgentStartError")
    except AgentStartError as exc:
        assert "PCC-404" in str(exc) or "not found" in str(exc).lower(), str(exc)
        print(f"PASS [15/16] AgentStartError format verified: {exc}")

    # 16. Cleanup agent_delete & secrets_delete_set
    _, err = await api.agent_delete("sdk-audit-agent", org)
    assert not err, err
    _, err = await api.secrets_delete_set("sdk-audit-secrets", org)
    assert not err, err
    print("PASS [16/16] api.agent_delete() & api.secrets_delete_set()")
    print("\nALL 16 OFFICIAL pipecatcloud SDK API CHECKS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
