"""Guided LLM, STT, TTS, and Transport service token & model configuration routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pipecat_k8s_common.crd import EnvVarSpec
from pipecat_k8s_common.models import (
    ProviderConfigField,
    ProviderConfigureRequest,
    ProviderPresetResponse,
    ProviderSecretField,
)

from pipecat_k8s_gateway.auth_service import authenticate_private, enforce_namespace_access
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.routes.audit import record_audit

router = APIRouter(prefix="/v1", tags=["providers"])

PROVIDER_CATALOG: list[dict[str, Any]] = [
    # ---------- LLM ----------
    {
        "id": "openai",
        "name": "OpenAI",
        "category": "llm",
        "description": "GPT-4o, GPT-4.1, and OpenAI Realtime API models.",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/openai",
        "secretFields": [
            {"envVar": "OPENAI_API_KEY", "label": "OpenAI API Key", "placeholder": "sk-..."}
        ],
        "configFields": [
            {
                "envVar": "OPENAI_MODEL",
                "label": "Default LLM Model",
                "default": "gpt-4o-mini",
                "options": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1"],
            }
        ],
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "category": "llm",
        "description": "Gemini Flash/Pro text and Gemini Live multimodal voice models.",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/gemini",
        "secretFields": [
            {"envVar": "GEMINI_API_KEY", "label": "Gemini API Key", "placeholder": "AIza..."}
        ],
        "configFields": [
            {
                "envVar": "GEMINI_MODEL",
                "label": "Default Gemini Model",
                "default": "gemini-2.5-flash",
                "options": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
            }
        ],
    },
    {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "category": "llm",
        "description": "Claude Sonnet and Haiku low-latency conversational models.",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/anthropic",
        "secretFields": [
            {
                "envVar": "ANTHROPIC_API_KEY",
                "label": "Anthropic API Key",
                "placeholder": "sk-ant-...",
            }
        ],
        "configFields": [
            {
                "envVar": "ANTHROPIC_MODEL",
                "label": "Default Claude Model",
                "default": "claude-sonnet-4-5",
                "options": ["claude-haiku-4-5", "claude-sonnet-4-5"],
            }
        ],
    },
    {
        "id": "groq",
        "name": "Groq",
        "category": "llm",
        "description": "Ultra-fast LPU inference for Llama and Whisper models.",
        "docsUrl": "https://docs.pipecat.ai/server/services/llm/groq",
        "secretFields": [
            {"envVar": "GROQ_API_KEY", "label": "Groq API Key", "placeholder": "gsk_..."}
        ],
        "configFields": [
            {
                "envVar": "GROQ_MODEL",
                "label": "Groq Model",
                "default": "llama-3.3-70b-versatile",
                "options": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
            }
        ],
    },
    # ---------- STT ----------
    {
        "id": "deepgram",
        "name": "Deepgram",
        "category": "stt",
        "description": "Real-time streaming Nova STT and Aura TTS voices.",
        "docsUrl": "https://docs.pipecat.ai/server/services/stt/deepgram",
        "secretFields": [
            {"envVar": "DEEPGRAM_API_KEY", "label": "Deepgram API Key", "placeholder": "dg_..."}
        ],
        "configFields": [
            {
                "envVar": "DEEPGRAM_MODEL",
                "label": "STT Model",
                "default": "nova-3",
                "options": ["nova-3", "nova-2", "nova-2-phonecall"],
            }
        ],
    },
    {
        "id": "assemblyai",
        "name": "AssemblyAI",
        "category": "stt",
        "description": "Universal Streaming speech-to-text with turn detection.",
        "docsUrl": "https://docs.pipecat.ai/server/services/stt/assemblyai",
        "secretFields": [
            {"envVar": "ASSEMBLYAI_API_KEY", "label": "AssemblyAI API Key", "placeholder": "..."}
        ],
        "configFields": [],
    },
    {
        "id": "gladia",
        "name": "Gladia",
        "category": "stt",
        "description": "Multilingual low-latency streaming transcription.",
        "docsUrl": "https://docs.pipecat.ai/server/services/stt/gladia",
        "secretFields": [
            {"envVar": "GLADIA_API_KEY", "label": "Gladia API Key", "placeholder": "..."}
        ],
        "configFields": [],
    },
    # ---------- TTS ----------
    {
        "id": "cartesia",
        "name": "Cartesia Sonic",
        "category": "tts",
        "description": "Sub-100ms streaming neural text-to-speech.",
        "docsUrl": "https://docs.pipecat.ai/server/services/tts/cartesia",
        "secretFields": [
            {"envVar": "CARTESIA_API_KEY", "label": "Cartesia API Key", "placeholder": "sk_car_..."}
        ],
        "configFields": [
            {
                "envVar": "CARTESIA_VOICE_ID",
                "label": "Voice ID",
                "default": "71a7ad14-091c-4e8e-a314-022ece01c121",
                "options": [],
            }
        ],
    },
    {
        "id": "elevenlabs",
        "name": "ElevenLabs",
        "category": "tts",
        "description": "Expressive Flash/Turbo streaming voice synthesis.",
        "docsUrl": "https://docs.pipecat.ai/server/services/tts/elevenlabs",
        "secretFields": [
            {
                "envVar": "ELEVENLABS_API_KEY",
                "label": "ElevenLabs API Key",
                "placeholder": "sk_...",
            }
        ],
        "configFields": [
            {
                "envVar": "ELEVENLABS_VOICE_ID",
                "label": "Voice ID",
                "default": "21m00Tcm4TlvDq8ikWAM",
                "options": [],
            }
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


@router.get("/providers", response_model=list[ProviderPresetResponse])
async def list_providers(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[ProviderPresetResponse]:
    """Return LLM/STT/TTS/Transport presets annotated with K8s Secret configuration status."""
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
        all_req_set = all(sf.configured for sf in secret_fields if sf.required)
        presets.append(
            ProviderPresetResponse(
                id=raw["id"],
                name=raw["name"],
                category=raw["category"],
                description=raw["description"],
                docsUrl=raw["docsUrl"],
                secretFields=secret_fields,
                configFields=config_fields,
                configured=all_req_set and len(secret_fields) > 0,
            )
        )
    return presets


@router.post("/providers/configure")
async def configure_provider(
    req: ProviderConfigureRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Save LLM/STT/TTS tokens to a cluster-local K8s Secret and optionally bind to an Agent."""
    ctx: GatewayContext = request.app.state.ctx
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)

    cleaned_secrets = {k.strip(): v for k, v in req.secrets.items() if k.strip() and v}
    secret_summary = None
    if cleaned_secrets:
        secret_summary = await ctx.k8s.upsert_secret_set(
            name=req.secretSetName, data=cleaned_secrets, namespace=target_ns
        )

    attached_agent = None
    if req.attachToAgent:
        agent = await ctx.k8s.get_agent(req.attachToAgent, namespace=target_ns)
        if agent is None:
            raise HTTPException(status_code=404, detail=f"Agent '{req.attachToAgent}' not found")
        spec = agent.spec
        if req.secretSetName not in spec.secretRefs and (cleaned_secrets or secret_summary):
            spec.secretRefs.append(req.secretSetName)

        if req.agentEnv:
            env_map = {e.name: e.value for e in spec.env}
            for k, v in req.agentEnv.items():
                if k.strip():
                    env_map[k.strip()] = v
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
            "envKeys": sorted(req.agentEnv.keys()),
        },
    )
    return {
        "secretSet": secret_summary.model_dump() if secret_summary else None,
        "attachedAgent": attached_agent.name if attached_agent else None,
        "newRevision": attached_agent.revision if attached_agent else None,
    }
