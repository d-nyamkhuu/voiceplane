"""Declarative, auto-introspected, and runtime-extensible Pipecat AI provider registry.

Three layers merge cleanly without requiring code changes to support new providers:
1. Curated declarative catalog (`providers_catalog.json`) with rich defaults & discovery protocols.
2. Automatic AST introspection of installed `pipecat.services.*` modules (discovers any newly added
   Pipecat LLM/STT/TTS/Realtime/Video/Memory service without importing optional third-party SDKs).
3. Runtime admin overrides via `PIPECAT_EXTRA_PROVIDERS_JSON` or `PIPECAT_EXTRA_PROVIDERS_FILE`
   (e.g. mounted from Helm `gateway.extraProviders` ConfigMap).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger("pipecat_k8s_gateway.provider_registry")

CATALOG_FILE = Path(__file__).resolve().parent / "providers_catalog.json"

_FILE_TO_CATEGORY: dict[str, str] = {
    "llm.py": "llm",
    "stt.py": "stt",
    "tts.py": "tts",
    "video.py": "avatar",
    "memory.py": "avatar",
    "vision.py": "avatar",
}

_DIR_TO_CATEGORY: dict[str, str] = {
    "realtime": "realtime",
    "gemini_live": "realtime",
    "nova_sonic": "realtime",
    "voice_live": "realtime",
}

_SKIP_MODULES: frozenset[str] = frozenset({"openclaw", "keenable"})


def _human_title(slug: str) -> str:
    special = {
        "aws": "AWS",
        "xai": "xAI",
        "xtts": "Coqui XTTS",
        "funasr": "FunASR",
        "zoom_ai": "Zoom AI",
        "pocket_tts": "Pocket TTS",
        "resembleai": "Resemble AI",
        "asyncai": "AsyncAI",
    }
    if slug in special:
        return special[slug]
    return " ".join(part.capitalize() for part in slug.replace("-", "_").split("_"))


def _extract_init_params_from_file(py_file: Path) -> set[str]:
    """Safely parse a Pipecat service module via AST to discover __init__ parameter names."""
    params: set[str] = set()
    try:
        tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return params
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and "Service" in node.name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                    for arg in (*item.args.args, *item.args.kwonlyargs):
                        if arg.arg not in {"self", "kwargs", "args"}:
                            params.add(arg.arg)
    return params


def introspect_pipecat_services(
    existing_catalog: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """AST-scan installed `pipecat.services` to auto-discover providers missing from the catalog."""
    try:
        spec = importlib.util.find_spec("pipecat.services")
    except ModuleNotFoundError:
        return []
    if spec is None or not spec.submodule_search_locations:
        return []

    svc_root = Path(list(spec.submodule_search_locations)[0])
    if not svc_root.is_dir():
        return []

    covered_pairs: set[tuple[str, str]] = set()
    existing_ids: set[str] = set()
    for item in existing_catalog or []:
        existing_ids.add(str(item.get("id", "")))
        mod = str(item.get("pipecatModule") or "").strip().lower()
        cat = str(item.get("category") or "").strip().lower()
        if mod and cat:
            covered_pairs.add((mod, cat))

    discovered: list[dict[str, Any]] = []
    for pkg_dir in sorted(svc_root.iterdir()):
        if not pkg_dir.is_dir() or pkg_dir.name.startswith("_") or pkg_dir.name in _SKIP_MODULES:
            continue
        mod_name = pkg_dir.name
        env_prefix = mod_name.upper().replace("-", "_")
        display_base = _human_title(mod_name)

        candidates: list[tuple[str, Path]] = []
        for fname, cat in _FILE_TO_CATEGORY.items():
            fpath = pkg_dir / fname
            if fpath.is_file():
                candidates.append((cat, fpath))
        for dname, cat in _DIR_TO_CATEGORY.items():
            dpath = pkg_dir / dname
            if dpath.is_dir():
                init_py = dpath / "__init__.py"
                sample_py = next(dpath.glob("*.py"), init_py)
                candidates.append((cat, sample_py))

        seen_cats: set[str] = set()
        for category, sample_file in candidates:
            if category in seen_cats or (mod_name, category) in covered_pairs:
                continue
            seen_cats.add(category)

            pid = (
                f"{mod_name}-{category}"
                if f"{mod_name}" in existing_ids
                else f"{mod_name}-{category}"
            )
            if pid in existing_ids:
                continue
            existing_ids.add(pid)

            params = _extract_init_params_from_file(sample_file) if sample_file.is_file() else set()
            needs_api_key = ("api_key" in params) or not params
            secret_fields = (
                [
                    {
                        "envVar": f"{env_prefix}_API_KEY",
                        "label": f"{display_base} API Key",
                        "placeholder": "...",
                        "required": True,
                    }
                ]
                if needs_api_key
                else []
            )
            config_fields: list[dict[str, Any]] = []
            base_url_var: str | None = None
            if "base_url" in params or "url" in params:
                base_url_var = f"{env_prefix}_BASE_URL"
                config_fields.append(
                    {
                        "envVar": base_url_var,
                        "label": "API Base URL",
                        "default": "",
                        "placeholder": "https://...",
                        "kind": "url",
                    }
                )
            if "model" in params:
                config_fields.append(
                    {
                        "envVar": f"{env_prefix}_{category.upper()}_MODEL",
                        "label": "Model",
                        "default": "",
                        "placeholder": "model name",
                        "kind": "model",
                    }
                )
            if "voice_id" in params or "voice" in params:
                config_fields.append(
                    {
                        "envVar": f"{env_prefix}_VOICE_ID",
                        "label": "Voice ID",
                        "default": "",
                        "placeholder": "voice ID",
                        "kind": "text",
                    }
                )
            if "language" in params:
                config_fields.append(
                    {
                        "envVar": f"{env_prefix}_LANGUAGE",
                        "label": "Language",
                        "default": "en",
                        "placeholder": "en",
                        "kind": "text",
                    }
                )
            if "region" in params:
                config_fields.append(
                    {
                        "envVar": f"{env_prefix}_REGION",
                        "label": "Region",
                        "default": "",
                        "placeholder": "us-east-1",
                        "kind": "text",
                    }
                )

            cat_label = category.upper() if category in {"llm", "stt", "tts"} else category.title()
            full_name = (
                display_base
                if display_base.lower().endswith(cat_label.lower())
                else f"{display_base} {cat_label}"
            )
            discovered.append(
                {
                    "id": pid,
                    "name": full_name,
                    "category": category,
                    "pipecatModule": mod_name,
                    "autoDiscovered": True,
                    "description": (
                        f"Auto-discovered Pipecat `{mod_name}` {cat_label} service "
                        f"(`pipecat.services.{mod_name}`)."
                    ),
                    "docsUrl": f"https://docs.pipecat.ai/server/services/{category}/{mod_name}",
                    "defaultBaseUrl": None,
                    "baseUrlEnvVar": base_url_var,
                    "supportsModelDiscovery": False,
                    "discoveryProtocol": "none",
                    "secretFields": secret_fields,
                    "configFields": config_fields,
                }
            )
    return discovered


@lru_cache(maxsize=1)
def _load_base_catalog() -> list[dict[str, Any]]:
    raw = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return []
    return raw


def _parse_extra_providers(extra_json: str = "", extra_file: str = "") -> list[dict[str, Any]]:
    extras: list[dict[str, Any]] = []
    if extra_file:
        path = Path(extra_file)
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    extras.extend(item for item in loaded if isinstance(item, dict))
            except Exception as exc:
                logger.warning(
                    "Failed to parse PIPECAT_EXTRA_PROVIDERS_FILE '%s': %s", extra_file, exc
                )
    if extra_json:
        try:
            loaded = json.loads(extra_json)
            if isinstance(loaded, list):
                extras.extend(item for item in loaded if isinstance(item, dict))
        except Exception as exc:
            logger.warning("Failed to parse PIPECAT_EXTRA_PROVIDERS_JSON: %s", exc)
    return extras


def load_provider_catalog(
    *,
    extra_json: str = "",
    extra_file: str = "",
    include_introspected: bool = True,
) -> list[dict[str, Any]]:
    """Return merged catalog: curated JSON + auto-discovered Pipecat services + runtime extras."""
    catalog: list[dict[str, Any]] = [dict(item) for item in _load_base_catalog()]
    by_id: dict[str, int] = {str(item["id"]): idx for idx, item in enumerate(catalog)}

    if include_introspected:
        for item in introspect_pipecat_services(catalog):
            pid = str(item["id"])
            if pid not in by_id:
                by_id[pid] = len(catalog)
                catalog.append(item)

    for extra in _parse_extra_providers(extra_json=extra_json, extra_file=extra_file):
        pid = str(extra.get("id") or "").strip()
        if not pid or not extra.get("name") or not extra.get("category"):
            continue
        merged_entry = {
            "description": "",
            "docsUrl": "https://docs.pipecat.ai/server/services/supported-services",
            "defaultBaseUrl": None,
            "baseUrlEnvVar": None,
            "supportsModelDiscovery": False,
            "discoveryProtocol": "openai" if extra.get("supportsModelDiscovery") else "none",
            "secretFields": [],
            "configFields": [],
            **extra,
            "customExtension": True,
        }
        if pid in by_id:
            catalog[by_id[pid]] = {**catalog[by_id[pid]], **merged_entry}
        else:
            by_id[pid] = len(catalog)
            catalog.append(merged_entry)

    return catalog
