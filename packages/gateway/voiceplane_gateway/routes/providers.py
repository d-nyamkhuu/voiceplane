"""Guided LLM, Realtime, STT, TTS, Avatar & Transport provider configuration + model discovery."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from voiceplane_common.crd import EnvVarSpec, VoiceAgentSpec, compute_revision
from voiceplane_common.models import (
    ProviderConfigField,
    ProviderConfigureRequest,
    ProviderDiscoveredModel,
    ProviderDiscoverModelsRequest,
    ProviderDiscoverModelsResponse,
    ProviderPresetResponse,
    ProviderSecretField,
)

from voiceplane_gateway.agent_spec_guard import enforce_agent_spec_write
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.deps import (
    Ctx,
    TenantScope,
    explicit_concrete_namespace,
    resolved_namespace_or_all,
)
from voiceplane_gateway.k8s_client import compute_secret_digest, roll_agents_using_secret
from voiceplane_gateway.provider_registry import load_provider_catalog
from voiceplane_gateway.routes.audit import record_audit
from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url

router = APIRouter(prefix="/v1", tags=["providers"])

# Default static view of the catalog (for imports/tests); request handlers use _get_catalog(ctx)
# so runtime VOICEPLANE_EXTRA_PROVIDERS_JSON / _FILE extensions apply live.
PROVIDER_CATALOG: list[dict[str, Any]] = load_provider_catalog()
_PROVIDER_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in PROVIDER_CATALOG}


def _get_catalog(ctx: GatewayContext) -> list[dict[str, Any]]:
    return load_provider_catalog(
        extra_json=ctx.settings.extra_providers_json,
        extra_file=ctx.settings.extra_providers_file,
    )


def _origin_of(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _resolve_discovery_protocol(provider_id: str, preset: dict[str, Any] | None = None) -> str:
    if preset and preset.get("discoveryProtocol"):
        return str(preset["discoveryProtocol"])
    known = _PROVIDER_BY_ID.get(provider_id)
    if known and known.get("discoveryProtocol"):
        return str(known["discoveryProtocol"])
    if provider_id in ("custom-llm", "ollama"):
        return "ollama"
    if provider_id in ("openai", "groq", "custom-stt", "custom-tts"):
        return "openai"
    if provider_id in ("gemini", "anthropic", "deepgram", "cartesia", "elevenlabs"):
        return provider_id
    return "none"


async def discover_upstream_models(
    provider_id: str,
    base_url: str,
    api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_internal_hosts: list[str] | None = None,
    discovery_protocol: str | None = None,
) -> ProviderDiscoverModelsResponse:
    """Query a provider or on-prem endpoint server-side to discover available models/voices."""
    base = base_url.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return ProviderDiscoverModelsResponse(
            providerId=provider_id,
            endpoint=base,
            ok=False,
            error="Base URL must start with http:// or https://",
        )

    if transport is None:
        try:
            await validate_outbound_url(base, allow_internal_hosts=allow_internal_hosts)
        except SSRFBlockedError as exc:
            return ProviderDiscoverModelsResponse(
                providerId=provider_id,
                endpoint=base,
                ok=False,
                error=str(exc),
            )

    protocol = discovery_protocol or _resolve_discovery_protocol(provider_id)
    started = time.perf_counter()
    endpoint = base
    models: list[ProviderDiscoveredModel] = []

    try:
        client_cm = (
            httpx.AsyncClient(timeout=10.0, transport=transport, follow_redirects=False)
            if transport is not None
            else safe_async_client(allow_internal_hosts, timeout=10.0)
        )
        async with client_cm as client:
            if protocol in ("openai", "ollama"):
                endpoint = f"{base}/models"
                headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
                resp = await client.get(endpoint, headers=headers)
                if resp.status_code == 200:
                    body = resp.json()
                    items = body.get("data") if isinstance(body, dict) else body
                    if isinstance(items, list):
                        for item in items:
                            if isinstance(item, dict) and item.get("id"):
                                models.append(
                                    ProviderDiscoveredModel(
                                        id=str(item["id"]),
                                        label=str(item.get("name") or item["id"]),
                                    )
                                )
                            elif isinstance(item, str):
                                models.append(ProviderDiscoveredModel(id=item, label=item))
                elif protocol == "ollama":
                    # Ollama native fallback: GET <origin>/api/tags
                    ollama_url = f"{_origin_of(base)}/api/tags"
                    o_resp = await client.get(ollama_url, headers=headers)
                    if o_resp.status_code == 200:
                        endpoint = ollama_url
                        for item in o_resp.json().get("models", []):
                            name = item.get("name") or item.get("model")
                            if name:
                                models.append(
                                    ProviderDiscoveredModel(id=str(name), label=str(name))
                                )
                    else:
                        resp.raise_for_status()
                else:
                    resp.raise_for_status()

            elif protocol == "gemini":
                if not api_key:
                    raise ValueError("Gemini API key is required to query models")
                endpoint = f"{base}/v1beta/models"
                resp = await client.get(endpoint, headers={"x-goog-api-key": api_key})
                resp.raise_for_status()
                for item in resp.json().get("models", []):
                    methods = item.get("supportedGenerationMethods") or []
                    if methods and not any(
                        m in methods for m in ("generateContent", "bidiGenerateContent")
                    ):
                        continue
                    raw_name = str(item.get("name", ""))
                    model_id = raw_name.removeprefix("models/")
                    if model_id:
                        models.append(
                            ProviderDiscoveredModel(
                                id=model_id,
                                label=str(item.get("displayName") or model_id),
                            )
                        )

            elif protocol == "anthropic":
                if not api_key:
                    raise ValueError("Anthropic API key is required to query models")
                endpoint = f"{base}/v1/models"
                resp = await client.get(
                    endpoint,
                    headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                )
                resp.raise_for_status()
                for item in resp.json().get("data", []):
                    if item.get("id"):
                        models.append(
                            ProviderDiscoveredModel(
                                id=str(item["id"]),
                                label=str(item.get("display_name") or item["id"]),
                            )
                        )

            elif protocol == "deepgram":
                if not api_key:
                    raise ValueError("Deepgram API key is required to query models")
                endpoint = f"{base}/v1/models"
                resp = await client.get(endpoint, headers={"Authorization": f"Token {api_key}"})
                resp.raise_for_status()
                payload = resp.json()
                seen: set[str] = set()
                buckets = ("tts",) if provider_id == "deepgram-tts" else ("stt", "tts")
                for bucket in buckets:
                    for item in payload.get(bucket, []) or []:
                        mid = str(item.get("canonical_name") or item.get("name") or "")
                        if mid and mid not in seen:
                            seen.add(mid)
                            models.append(
                                ProviderDiscoveredModel(
                                    id=mid,
                                    label=f"{mid} ({bucket.upper()})",
                                )
                            )

            elif protocol == "cartesia":
                if not api_key:
                    raise ValueError("Cartesia API key is required to query voices")
                endpoint = f"{base}/voices"
                resp = await client.get(
                    endpoint,
                    headers={"X-API-Key": api_key, "Cartesia-Version": "2024-06-10"},
                )
                resp.raise_for_status()
                payload = resp.json()
                items = payload.get("data", payload) if isinstance(payload, dict) else payload
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and item.get("id"):
                            models.append(
                                ProviderDiscoveredModel(
                                    id=str(item["id"]),
                                    label=f"{item.get('name', item['id'])} ({item['id'][:8]})",
                                )
                            )

            elif protocol == "elevenlabs":
                if not api_key:
                    raise ValueError("ElevenLabs API key is required to query voices")
                endpoint = f"{base}/v1/voices"
                resp = await client.get(endpoint, headers={"xi-api-key": api_key})
                resp.raise_for_status()
                for item in resp.json().get("voices", []):
                    vid = item.get("voice_id")
                    if vid:
                        models.append(
                            ProviderDiscoveredModel(
                                id=str(vid),
                                label=f"{item.get('name', vid)} ({str(vid)[:8]})",
                            )
                        )
            else:
                return ProviderDiscoverModelsResponse(
                    providerId=provider_id,
                    endpoint=endpoint,
                    ok=False,
                    error=f"Dynamic model discovery is not supported for '{provider_id}'",
                )

    except httpx.HTTPStatusError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return ProviderDiscoverModelsResponse(
            providerId=provider_id,
            endpoint=endpoint,
            ok=False,
            latencyMs=elapsed,
            error=f"Upstream HTTP {exc.response.status_code}: {exc.response.text[:200]}",
        )
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return ProviderDiscoverModelsResponse(
            providerId=provider_id,
            endpoint=endpoint,
            ok=False,
            latencyMs=elapsed,
            error=str(exc),
        )

    elapsed = int((time.perf_counter() - started) * 1000)
    models.sort(key=lambda m: m.id)
    return ProviderDiscoverModelsResponse(
        providerId=provider_id,
        endpoint=endpoint,
        ok=True,
        latencyMs=elapsed,
        models=models[:200],
    )


@router.get("/providers", response_model=list[ProviderPresetResponse])
async def list_providers(
    ctx: Ctx,
    scope: TenantScope = Depends(resolved_namespace_or_all("operator", "list providers")),
) -> list[ProviderPresetResponse]:
    """Return Pipecat AI provider presets annotated with namespace K8s Secret status."""
    target_ns = scope.namespace

    configured_keys: set[str] = set()
    if ctx.k8s.connected:
        for secret in await ctx.k8s.list_secrets(namespace=target_ns):
            configured_keys.update(secret.keys)

    presets: list[ProviderPresetResponse] = []
    for raw in _get_catalog(ctx):
        secret_fields = [
            ProviderSecretField(
                envVar=f["envVar"],
                label=f["label"],
                placeholder=f.get("placeholder", ""),
                required=f.get("required", True),
                configured=f["envVar"] in configured_keys,
            )
            for f in raw.get("secretFields", [])
        ]
        config_fields = [ProviderConfigField(**cf) for cf in raw.get("configFields", [])]
        required_secrets = [sf for sf in secret_fields if sf.required]
        base_url_var = raw.get("baseUrlEnvVar")
        if required_secrets:
            is_configured = all(sf.configured for sf in required_secrets)
        else:
            is_configured = bool(
                (base_url_var and base_url_var in configured_keys)
                or any(sf.configured for sf in secret_fields)
                or any(cf.envVar in configured_keys for cf in config_fields)
            )

        presets.append(
            ProviderPresetResponse(
                id=raw["id"],
                name=raw["name"],
                category=raw["category"],
                description=raw.get("description", ""),
                docsUrl=raw.get(
                    "docsUrl", "https://docs.pipecat.ai/server/services/supported-services"
                ),
                defaultBaseUrl=raw.get("defaultBaseUrl"),
                baseUrlEnvVar=base_url_var,
                supportsModelDiscovery=bool(raw.get("supportsModelDiscovery", False)),
                secretFields=secret_fields,
                configFields=config_fields,
                configured=is_configured,
                namespace=target_ns,
            )
        )
    return presets


@router.post("/providers/{provider_id}/models", response_model=ProviderDiscoverModelsResponse)
async def discover_provider_models(
    provider_id: str,
    req: ProviderDiscoverModelsRequest,
    ctx: Ctx,
    scope: TenantScope = Depends(
        explicit_concrete_namespace("operator", "discover provider models")
    ),
) -> ProviderDiscoverModelsResponse:
    """Dynamically fetch live models/voices from a cloud or on-prem provider endpoint."""
    target_ns = scope.namespace

    by_id = {p["id"]: p for p in _get_catalog(ctx)}
    preset = by_id.get(provider_id)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Unknown provider '{provider_id}'")

    default_url = str(preset.get("defaultBaseUrl") or "").strip()
    saved_url = ""
    if preset.get("baseUrlEnvVar") and ctx.k8s.connected:
        raw_saved = await ctx.k8s.get_secret_value(
            key=preset["baseUrlEnvVar"], namespace=target_ns, secret_name=req.secretSetName
        )
        if raw_saved:
            saved_url = raw_saved.strip()

    explicit_base_url = (req.baseUrl or "").strip()
    explicit_api_key = (req.apiKey or "").strip() or None

    # Never transmit a stored Kubernetes Secret to an arbitrary caller-supplied baseUrl
    if explicit_base_url and not explicit_api_key:
        trusted_origins = {_origin_of(u) for u in (default_url, saved_url) if u}
        if _origin_of(explicit_base_url) not in trusted_origins:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Cannot send stored cluster secrets to an unconfigured custom baseUrl; "
                    "provide an explicit apiKey or save the custom endpoint first"
                ),
            )

    api_key = explicit_api_key
    if not api_key and preset.get("secretFields") and ctx.k8s.connected:
        primary_env = preset["secretFields"][0]["envVar"]
        api_key = await ctx.k8s.get_secret_value(
            key=primary_env, namespace=target_ns, secret_name=req.secretSetName
        )

    base_url = explicit_base_url or saved_url or default_url

    return await discover_upstream_models(
        provider_id=provider_id,
        base_url=base_url,
        api_key=api_key,
        allow_internal_hosts=ctx.settings.parsed_allowed_internal_hosts(),
        discovery_protocol=_resolve_discovery_protocol(provider_id, preset),
    )


@router.post("/providers/configure")
async def configure_provider(
    req: ProviderConfigureRequest,
    request: Request,
    ctx: Ctx,
    scope: TenantScope = Depends(
        explicit_concrete_namespace("operator", "save provider credentials")
    ),
) -> dict[str, Any]:
    """Save LLM/STT/TTS/On-Prem tokens & endpoints to namespace K8s Secret & optional Agent."""
    target_ns = scope.namespace

    cleaned_secrets = {k.strip(): v.strip() for k, v in req.secrets.items() if k.strip() and v}
    cleaned_env = {k.strip(): v.strip() for k, v in req.agentEnv.items() if k.strip() and v}

    merged_secret_data = {**cleaned_env, **cleaned_secrets}
    # Check the target agent before any write, so a typo doesn't leave a half-applied change.
    agent = None
    if req.attachToAgent:
        agent = await ctx.k8s.get_agent(req.attachToAgent, namespace=target_ns)
        if agent is None:
            raise HTTPException(status_code=404, detail=f"Agent '{req.attachToAgent}' not found")
    secret_summary = None
    if merged_secret_data:
        try:
            secret_summary = await ctx.k8s.upsert_secret_set(
                name=req.secretSetName, data=merged_secret_data, namespace=target_ns
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    attached_agent = None
    if agent is not None:
        spec = agent.spec.model_copy(deep=True)
        existing_secrets = (
            await ctx.k8s.list_secrets(namespace=target_ns, include_external=True)
            if ctx.k8s.connected
            else []
        )
        secret_exists = bool(merged_secret_data) or any(
            s.name == req.secretSetName for s in existing_secrets
        )
        if req.secretSetName not in spec.secretRefs and secret_exists:
            spec.secretRefs.append(req.secretSetName)

        if ctx.k8s.connected and req.secretSetName in spec.secretRefs:
            sec_data = await ctx.k8s.get_secret_data(
                req.secretSetName, namespace=target_ns, allow_external=True
            )
            if sec_data is not None:
                spec.secretDigests[req.secretSetName] = compute_secret_digest(sec_data)

        if cleaned_env:
            env_map = {e.name: e.value for e in spec.env}
            env_map.update(cleaned_env)
            spec.env = [EnvVarSpec(name=k, value=v) for k, v in sorted(env_map.items())]

        await enforce_agent_spec_write(ctx, scope.principal, agent.name, target_ns, spec)
        attach_ref = req.secretSetName
        attach_digest = spec.secretDigests.get(attach_ref)
        attach_refs = attach_ref in spec.secretRefs
        attach_env = dict(cleaned_env)

        def _attach(latest: VoiceAgentSpec) -> VoiceAgentSpec:
            # Re-applied to the latest stored spec, so concurrent edits to other fields survive.
            refs = list(latest.secretRefs)
            if attach_refs and attach_ref not in refs:
                refs.append(attach_ref)
            digests = dict(latest.secretDigests)
            if attach_digest is not None:
                digests[attach_ref] = attach_digest
            env = latest.env
            if attach_env:
                env_map = {e.name: e.value for e in latest.env}
                env_map.update(attach_env)
                env = [EnvVarSpec(name=k, value=v) for k, v in sorted(env_map.items())]
            return latest.model_copy(
                update={"secretRefs": refs, "secretDigests": digests, "env": env}
            )

        attached_agent = await ctx.k8s.upsert_agent(
            name=agent.name, namespace=target_ns, mutate=_attach
        )
        spec = attached_agent.spec
        bot_code: str | None = None
        if spec.codeConfigMap:
            found_code = await ctx.k8s.get_agent_code(agent.name, namespace=target_ns)
            if found_code is not None:
                bot_code = found_code[1]
        await ctx.sessions.record_agent_revision(
            namespace=target_ns,
            agent_name=agent.name,
            revision=compute_revision(spec),
            spec_dict=spec.model_dump(mode="json", exclude_none=True),
            bot_code=bot_code,
            created_by=scope.principal.email,
            note=f"Configured provider secret '{req.secretSetName}'",
        )

    if merged_secret_data:
        await roll_agents_using_secret(
            ctx, target_ns, req.secretSetName, created_by=scope.principal.email
        )

    await record_audit(
        ctx,
        request,
        scope.principal,
        action="provider.configure",
        resource_type="secret",
        resource_id=req.secretSetName,
        details={
            "namespace": target_ns,
            "secretKeys": sorted(cleaned_secrets.keys()),
            "attachedAgent": req.attachToAgent,
            "envKeys": sorted(cleaned_env.keys()),
        },
    )
    return {
        "namespace": target_ns,
        "secretSet": secret_summary.model_dump() if secret_summary else None,
        "attachedAgent": attached_agent.name if attached_agent else None,
        "newRevision": attached_agent.revision if attached_agent else None,
    }
