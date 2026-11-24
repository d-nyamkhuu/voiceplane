"""Guided LLM, STT, TTS, On-Prem & Transport provider configuration + live model discovery."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Request
from pipecat_k8s_common.crd import EnvVarSpec
from pipecat_k8s_common.models import (
    ProviderConfigField,
    ProviderConfigureRequest,
    ProviderDiscoveredModel,
    ProviderDiscoverModelsRequest,
    ProviderDiscoverModelsResponse,
    ProviderPresetResponse,
    ProviderSecretField,
)

from pipecat_k8s_gateway.auth_service import (
    authenticate_private,
    enforce_namespace_access,
    enforce_workload_namespace,
)
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.routes.audit import record_audit
from pipecat_k8s_gateway.ssrf import SSRFBlockedError, validate_outbound_url

router = APIRouter(prefix="/v1", tags=["providers"])

PROVIDER_CATALOG: list[dict[str, Any]] = [
    # ---------- LLM ----------
    {
        "id": "openai",
        "name": "OpenAI",
        "category": "llm",
        "description": "OpenAI API or any compatible proxy/gateway (Azure, LiteLLM, vLLM).",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/openai",
        "defaultBaseUrl": "https://api.openai.com/v1",
        "baseUrlEnvVar": "OPENAI_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {"envVar": "OPENAI_API_KEY", "label": "OpenAI API Key", "placeholder": "sk-..."}
        ],
        "configFields": [
            {
                "envVar": "OPENAI_BASE_URL",
                "label": "Custom Base URL (optional — for proxy/on-prem)",
                "default": "",
                "placeholder": "https://api.openai.com/v1",
                "kind": "url",
            },
            {
                "envVar": "OPENAI_MODEL",
                "label": "Model ID",
                "default": "",
                "placeholder": "Click 'Fetch Models' or type any model ID",
                "kind": "model",
            },
        ],
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "category": "llm",
        "description": "Gemini Flash/Pro text and Gemini Live multimodal voice models.",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/gemini",
        "defaultBaseUrl": "https://generativelanguage.googleapis.com",
        "baseUrlEnvVar": "GEMINI_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {"envVar": "GEMINI_API_KEY", "label": "Gemini API Key", "placeholder": "AIza..."}
        ],
        "configFields": [
            {
                "envVar": "GEMINI_BASE_URL",
                "label": "Custom Base URL (optional)",
                "default": "",
                "placeholder": "https://generativelanguage.googleapis.com",
                "kind": "url",
            },
            {
                "envVar": "GEMINI_MODEL",
                "label": "Model ID",
                "default": "",
                "placeholder": "Click 'Fetch Models' or type a Gemini model ID",
                "kind": "model",
            },
        ],
    },
    {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "category": "llm",
        "description": "Claude low-latency conversational models (or VPC proxy endpoint).",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/anthropic",
        "defaultBaseUrl": "https://api.anthropic.com",
        "baseUrlEnvVar": "ANTHROPIC_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {
                "envVar": "ANTHROPIC_API_KEY",
                "label": "Anthropic API Key",
                "placeholder": "sk-ant-...",
            }
        ],
        "configFields": [
            {
                "envVar": "ANTHROPIC_BASE_URL",
                "label": "Custom Base URL (optional)",
                "default": "",
                "placeholder": "https://api.anthropic.com",
                "kind": "url",
            },
            {
                "envVar": "ANTHROPIC_MODEL",
                "label": "Model ID",
                "default": "",
                "placeholder": "Click 'Fetch Models' or type a Claude model ID",
                "kind": "model",
            },
        ],
    },
    {
        "id": "groq",
        "name": "Groq",
        "category": "llm",
        "description": "Ultra-fast LPU inference for open-weight LLMs and Whisper.",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/groq",
        "defaultBaseUrl": "https://api.groq.com/openai/v1",
        "baseUrlEnvVar": "GROQ_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {"envVar": "GROQ_API_KEY", "label": "Groq API Key", "placeholder": "gsk_..."}
        ],
        "configFields": [
            {
                "envVar": "GROQ_BASE_URL",
                "label": "Custom Base URL (optional)",
                "default": "",
                "placeholder": "https://api.groq.com/openai/v1",
                "kind": "url",
            },
            {
                "envVar": "GROQ_MODEL",
                "label": "Model ID",
                "default": "",
                "placeholder": "Click 'Fetch Models' or type a model ID",
                "kind": "model",
            },
        ],
    },
    {
        "id": "custom-llm",
        "name": "On-Prem / Custom LLM",
        "category": "llm",
        "description": (
            "Self-hosted OpenAI-compatible LLM (vLLM, Ollama, SGLang, LiteLLM, TGI) "
            "inside your cluster or VPC."
        ),
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/openai",
        "defaultBaseUrl": "http://vllm.ai-models.svc.cluster.local:8000/v1",
        "baseUrlEnvVar": "OPENAI_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {
                "envVar": "OPENAI_API_KEY",
                "label": "API Key / Bearer Token (optional for on-prem)",
                "placeholder": "Leave blank if unauthenticated on-prem",
                "required": False,
            }
        ],
        "configFields": [
            {
                "envVar": "OPENAI_BASE_URL",
                "label": "On-Prem Endpoint URL",
                "default": "http://vllm.ai-models.svc.cluster.local:8000/v1",
                "placeholder": "http://ollama.ai-models.svc.cluster.local:11434/v1",
                "kind": "url",
            },
            {
                "envVar": "OPENAI_MODEL",
                "label": "Deployed Model Name",
                "default": "",
                "placeholder": "Click 'Fetch Models' to query /v1/models or /api/tags",
                "kind": "model",
            },
        ],
    },
    # ---------- STT ----------
    {
        "id": "deepgram",
        "name": "Deepgram",
        "category": "stt",
        "description": "Real-time streaming STT & Aura TTS (Cloud or Self-Hosted On-Prem).",
        "docsUrl": "https://docs.pipecat.ai/server/services/stt/deepgram",
        "defaultBaseUrl": "https://api.deepgram.com",
        "baseUrlEnvVar": "DEEPGRAM_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {"envVar": "DEEPGRAM_API_KEY", "label": "Deepgram API Key", "placeholder": "dg_..."}
        ],
        "configFields": [
            {
                "envVar": "DEEPGRAM_URL",
                "label": "Custom / On-Prem Deepgram URL (optional)",
                "default": "",
                "placeholder": "https://api.deepgram.com or http://deepgram.svc.cluster.local:8080",
                "kind": "url",
            },
            {
                "envVar": "DEEPGRAM_MODEL",
                "label": "STT Model",
                "default": "",
                "placeholder": "Click 'Fetch Models' or type e.g. nova-3",
                "kind": "model",
            },
        ],
    },
    {
        "id": "assemblyai",
        "name": "AssemblyAI",
        "category": "stt",
        "description": "Universal Streaming speech-to-text with turn detection.",
        "docsUrl": "https://docs.pipecat.ai/server/services/stt/assemblyai",
        "defaultBaseUrl": "https://api.assemblyai.com",
        "baseUrlEnvVar": "ASSEMBLYAI_BASE_URL",
        "supportsModelDiscovery": False,
        "secretFields": [
            {"envVar": "ASSEMBLYAI_API_KEY", "label": "AssemblyAI API Key", "placeholder": "..."}
        ],
        "configFields": [
            {
                "envVar": "ASSEMBLYAI_BASE_URL",
                "label": "Custom Endpoint URL (optional)",
                "default": "",
                "placeholder": "https://api.assemblyai.com",
                "kind": "url",
            }
        ],
    },
    {
        "id": "gladia",
        "name": "Gladia",
        "category": "stt",
        "description": "Multilingual low-latency streaming transcription.",
        "docsUrl": "https://docs.pipecat.ai/server/services/stt/gladia",
        "defaultBaseUrl": "https://api.gladia.io",
        "baseUrlEnvVar": "GLADIA_BASE_URL",
        "supportsModelDiscovery": False,
        "secretFields": [
            {"envVar": "GLADIA_API_KEY", "label": "Gladia API Key", "placeholder": "..."}
        ],
        "configFields": [
            {
                "envVar": "GLADIA_BASE_URL",
                "label": "Custom Endpoint URL (optional)",
                "default": "",
                "placeholder": "https://api.gladia.io",
                "kind": "url",
            }
        ],
    },
    {
        "id": "custom-stt",
        "name": "On-Prem / Custom STT",
        "category": "stt",
        "description": (
            "Self-hosted Whisper / Faster-Whisper / Speaches / Riva / OpenAI-compatible STT."
        ),
        "docsUrl": "https://docs.pipecat.ai/server/services/stt/whisper",
        "defaultBaseUrl": "http://whisper.ai-models.svc.cluster.local:8000/v1",
        "baseUrlEnvVar": "STT_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {
                "envVar": "STT_API_KEY",
                "label": "API Key (optional for on-prem)",
                "placeholder": "Optional bearer token",
                "required": False,
            }
        ],
        "configFields": [
            {
                "envVar": "STT_BASE_URL",
                "label": "On-Prem STT Endpoint URL",
                "default": "http://whisper.ai-models.svc.cluster.local:8000/v1",
                "placeholder": "http://speaches.ai-models.svc.cluster.local:8000/v1",
                "kind": "url",
            },
            {
                "envVar": "STT_MODEL",
                "label": "STT Model ID",
                "default": "",
                "placeholder": "Click 'Fetch Models' or type e.g. Systran/faster-whisper-large-v3",
                "kind": "model",
            },
        ],
    },
    # ---------- TTS ----------
    {
        "id": "cartesia",
        "name": "Cartesia Sonic",
        "category": "tts",
        "description": "Sub-100ms streaming neural text-to-speech (live voice discovery).",
        "docsUrl": "https://docs.pipecat.ai/server/services/tts/cartesia",
        "defaultBaseUrl": "https://api.cartesia.ai",
        "baseUrlEnvVar": "CARTESIA_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {"envVar": "CARTESIA_API_KEY", "label": "Cartesia API Key", "placeholder": "sk_car_..."}
        ],
        "configFields": [
            {
                "envVar": "CARTESIA_BASE_URL",
                "label": "Custom Base URL (optional)",
                "default": "",
                "placeholder": "https://api.cartesia.ai",
                "kind": "url",
            },
            {
                "envVar": "CARTESIA_VOICE_ID",
                "label": "Voice ID",
                "default": "",
                "placeholder": "Click 'Fetch Voices' or paste Voice UUID",
                "kind": "model",
            },
        ],
    },
    {
        "id": "elevenlabs",
        "name": "ElevenLabs",
        "category": "tts",
        "description": "Expressive streaming voice synthesis with live voice discovery.",
        "docsUrl": "https://docs.pipecat.ai/server/services/tts/elevenlabs",
        "defaultBaseUrl": "https://api.elevenlabs.io",
        "baseUrlEnvVar": "ELEVENLABS_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {
                "envVar": "ELEVENLABS_API_KEY",
                "label": "ElevenLabs API Key",
                "placeholder": "sk_...",
            }
        ],
        "configFields": [
            {
                "envVar": "ELEVENLABS_BASE_URL",
                "label": "Custom Base URL (optional)",
                "default": "",
                "placeholder": "https://api.elevenlabs.io",
                "kind": "url",
            },
            {
                "envVar": "ELEVENLABS_VOICE_ID",
                "label": "Voice ID",
                "default": "",
                "placeholder": "Click 'Fetch Voices' or paste Voice ID",
                "kind": "model",
            },
        ],
    },
    {
        "id": "custom-tts",
        "name": "On-Prem / Custom TTS",
        "category": "tts",
        "description": "Self-hosted Kokoro, Piper, XTTS, Orpheus, or OpenAI-compatible TTS.",
        "docsUrl": "https://docs.pipecat.ai/server/services/tts/openai",
        "defaultBaseUrl": "http://kokoro-tts.ai-models.svc.cluster.local:8880/v1",
        "baseUrlEnvVar": "TTS_BASE_URL",
        "supportsModelDiscovery": True,
        "secretFields": [
            {
                "envVar": "TTS_API_KEY",
                "label": "API Key (optional for on-prem)",
                "placeholder": "Optional bearer token",
                "required": False,
            }
        ],
        "configFields": [
            {
                "envVar": "TTS_BASE_URL",
                "label": "On-Prem TTS Endpoint URL",
                "default": "http://kokoro-tts.ai-models.svc.cluster.local:8880/v1",
                "placeholder": "http://kokoro-tts.ai-models.svc.cluster.local:8880/v1",
                "kind": "url",
            },
            {
                "envVar": "TTS_VOICE_ID",
                "label": "Voice / Model ID",
                "default": "",
                "placeholder": "Click 'Fetch Models' or type e.g. af_heart",
                "kind": "model",
            },
        ],
    },
    # ---------- Transport & Audio ----------
    {
        "id": "daily",
        "name": "Daily WebRTC",
        "category": "transport",
        "description": "Managed WebRTC rooms and PSTN/SIP dial-in.",
        "docsUrl": "https://docs.pipecat.ai/server/services/transport/daily",
        "secretFields": [
            {"envVar": "DAILY_API_KEY", "label": "Daily API Key", "placeholder": "..."}
        ],
        "configFields": [],
    },
    {
        "id": "twilio",
        "name": "Twilio Telephony",
        "category": "transport",
        "description": "PSTN Media Streams and outbound call control.",
        "docsUrl": "https://docs.pipecat.ai/guides/telephony/twilio-websockets",
        "secretFields": [
            {
                "envVar": "TWILIO_ACCOUNT_SID",
                "label": "Account SID",
                "placeholder": "AC...",
                "required": True,
            },
            {
                "envVar": "TWILIO_AUTH_TOKEN",
                "label": "Auth Token",
                "placeholder": "...",
                "required": True,
            },
        ],
        "configFields": [],
    },
    {
        "id": "krisp",
        "name": "Krisp VIVA",
        "category": "transport",
        "description": "Enterprise background noise cancellation and voice isolation.",
        "docsUrl": "https://docs.pipecat.ai/server/utilities/audio/krisp-viva-filter",
        "secretFields": [
            {
                "envVar": "KRISP_VIVA_MODEL_PATH",
                "label": "Krisp Model Path / License Key",
                "placeholder": "/models/krisp.kef",
            }
        ],
        "configFields": [],
    },
]

_PROVIDER_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in PROVIDER_CATALOG}


def _origin_of(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def discover_upstream_models(
    provider_id: str,
    base_url: str,
    api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_internal_hosts: list[str] | None = None,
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

    started = time.perf_counter()
    endpoint = base
    models: list[ProviderDiscoveredModel] = []

    try:
        async with httpx.AsyncClient(
            timeout=10.0, transport=transport, follow_redirects=False
        ) as client:
            if provider_id in ("openai", "groq", "custom-llm", "custom-stt", "custom-tts"):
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
                elif provider_id == "custom-llm":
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

            elif provider_id == "gemini":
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

            elif provider_id == "anthropic":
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

            elif provider_id == "deepgram":
                if not api_key:
                    raise ValueError("Deepgram API key is required to query models")
                endpoint = f"{base}/v1/models"
                resp = await client.get(
                    endpoint, headers={"Authorization": f"Token {api_key}"}
                )
                resp.raise_for_status()
                payload = resp.json()
                seen: set[str] = set()
                for bucket in ("stt", "tts"):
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

            elif provider_id == "cartesia":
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

            elif provider_id == "elevenlabs":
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
                    error=f"Dynamic discovery is not supported for '{provider_id}'",
                )

    except httpx.HTTPStatusError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return ProviderDiscoverModelsResponse(
            providerId=provider_id,
            endpoint=endpoint,
            ok=False,
            latencyMs=elapsed,
            models=[],
            error=f"Upstream returned HTTP {exc.response.status_code}",
        )
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        msg = str(exc)
        if api_key and api_key in msg:
            msg = msg.replace(api_key, "[REDACTED]")
        return ProviderDiscoverModelsResponse(
            providerId=provider_id,
            endpoint=endpoint,
            ok=False,
            latencyMs=elapsed,
            models=[],
            error=msg,
        )

    models.sort(key=lambda m: m.id)
    elapsed = int((time.perf_counter() - started) * 1000)
    return ProviderDiscoverModelsResponse(
        providerId=provider_id,
        endpoint=endpoint,
        ok=True,
        latencyMs=elapsed,
        models=models,
    )


@router.get("/providers", response_model=list[ProviderPresetResponse])
async def list_providers(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[ProviderPresetResponse]:
    """Return LLM/STT/TTS/On-Prem presets annotated with namespace K8s Secret status."""
    ctx: GatewayContext = request.app.state.ctx
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)

    configured_keys: set[str] = set()
    if ctx.k8s.connected:
        for secret in await ctx.k8s.list_secrets(namespace=target_ns):
            configured_keys.update(secret.keys)

    presets: list[ProviderPresetResponse] = []
    for raw in PROVIDER_CATALOG:
        secret_fields = [
            ProviderSecretField(
                envVar=f["envVar"],
                label=f["label"],
                placeholder=f.get("placeholder", ""),
                required=f.get("required", True),
                configured=f["envVar"] in configured_keys,
            )
            for f in raw["secretFields"]
        ]
        config_fields = [ProviderConfigField(**cf) for cf in raw.get("configFields", [])]
        required_secrets = [sf for sf in secret_fields if sf.required]
        base_url_var = raw.get("baseUrlEnvVar")
        if required_secrets:
            is_configured = all(sf.configured for sf in required_secrets)
        else:
            is_configured = bool(base_url_var and base_url_var in configured_keys)

        presets.append(
            ProviderPresetResponse(
                id=raw["id"],
                name=raw["name"],
                category=raw["category"],
                description=raw["description"],
                docsUrl=raw["docsUrl"],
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
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> ProviderDiscoverModelsResponse:
    """Dynamically fetch live models/voices from a cloud or on-prem provider endpoint."""
    ctx: GatewayContext = request.app.state.ctx
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    if target_ns != "*":
        enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)

    preset = _PROVIDER_BY_ID.get(provider_id)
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
    )


@router.post("/providers/configure")
async def configure_provider(
    req: ProviderConfigureRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Save LLM/STT/TTS/On-Prem tokens & endpoints to namespace K8s Secret & optional Agent."""
    ctx: GatewayContext = request.app.state.ctx
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    if target_ns == "*":
        raise HTTPException(
            status_code=400,
            detail="Select a specific organization/namespace to save provider credentials",
        )
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)

    cleaned_secrets = {k.strip(): v.strip() for k, v in req.secrets.items() if k.strip() and v}
    cleaned_env = {k.strip(): v.strip() for k, v in req.agentEnv.items() if k.strip() and v}

    # Persist both secrets and non-empty config overrides (e.g. BASE_URL, MODEL) in the
    # namespace-scoped Secret so any pod referencing it via secretRefs inherits them cleanly.
    merged_secret_data = {**cleaned_env, **cleaned_secrets}
    secret_summary = None
    if merged_secret_data:
        secret_summary = await ctx.k8s.upsert_secret_set(
            name=req.secretSetName, data=merged_secret_data, namespace=target_ns
        )

    attached_agent = None
    if req.attachToAgent:
        agent = await ctx.k8s.get_agent(req.attachToAgent, namespace=target_ns)
        if agent is None:
            raise HTTPException(status_code=404, detail=f"Agent '{req.attachToAgent}' not found")
        spec = agent.spec
        if req.secretSetName not in spec.secretRefs and merged_secret_data:
            spec.secretRefs.append(req.secretSetName)

        if cleaned_env:
            env_map = {e.name: e.value for e in spec.env}
            env_map.update(cleaned_env)
            spec.env = [EnvVarSpec(name=k, value=v) for k, v in sorted(env_map.items())]

        attached_agent = await ctx.k8s.upsert_agent(
            name=agent.name, spec=spec, namespace=target_ns
        )

    await record_audit(
        ctx,
        request,
        principal,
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
