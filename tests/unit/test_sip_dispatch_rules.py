"""Inbound SIP dispatch-rule matching and room-prefix validation."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from voiceplane_common.models import SipDispatchRuleCreateRequest
from voiceplane_gateway.routes.public import _match_sip_dispatch_rule


def _rule(rule_id: str, prefix: str, agent: str | None, ns: str | None) -> dict:
    meta = {k: v for k, v in {"agentName": agent, "namespace": ns}.items() if v}
    return {
        "sip_dispatch_rule_id": rule_id,
        "rule": {"dispatch_rule_individual": {"room_prefix": prefix}},
        "metadata": json.dumps(meta),
    }


# ---------- SIP dispatch-rule matching ----------


def test_rule_id_match_wins_over_earlier_prefix_match() -> None:
    rules = [_rule("SDR_b", "sip-", "bot-b", "tenant-b"), _rule("SDR_a", "sip-", "bot-a", "acme")]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="SDR_a") == (
        "bot-a",
        "acme",
    )


def test_rule_id_without_match_does_not_fall_back_to_prefix() -> None:
    rules = [_rule("SDR_b", "sip-", "bot-b", "tenant-b")]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="SDR_zz") is None


def test_prefix_cannot_target_another_tenants_gateway_rooms() -> None:
    rules = [_rule("SDR_b", "acme", "bot-b", "tenant-b")]
    assert _match_sip_dispatch_rule(rules, room_name="acme_support", rule_id="") is None


def test_prefix_without_rule_id_is_rejected() -> None:
    # Dial-out and warm-transfer SIP participants lack sip.ruleID and join same-tenant
    # rooms, so even same-namespace prefix fallback without sip.ruleID is refused.
    rules = [_rule("SDR_a", "acme", "bot-a", "acme")]
    assert _match_sip_dispatch_rule(rules, room_name="acme_+1555_x", rule_id="") is None


def test_ambiguous_prefix_across_tenants_is_refused() -> None:
    rules = [_rule("SDR_a", "sip-", "bot-a", "acme"), _rule("SDR_b", "sip-", "bot-b", "tenant-b")]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="") is None


def test_rule_without_namespace_is_ignored() -> None:
    rules = [_rule("SDR_a", "sip-", "bot-a", None)]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="SDR_a") is None


def test_room_prefix_rejects_namespace_separator() -> None:
    assert SipDispatchRuleCreateRequest(name="r").roomPrefix == "sip-"
    with pytest.raises(ValidationError):
        SipDispatchRuleCreateRequest(name="r", roomPrefix="acme_")
