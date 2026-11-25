"""Declarative, runtime-extensible Pipecat AI provider registry.

Two layers merge without code changes:
1. Curated declarative catalog (`providers_catalog.json`) with rich defaults & discovery protocols.
   Services newly added to `pipecat-ai` are merged into it by `scripts/sync_pipecat_providers.py`
   (the gateway does not depend on `pipecat-ai`, so it never introspects at runtime).
2. Runtime admin overrides via `VOICEPLANE_EXTRA_PROVIDERS_JSON` or
   `VOICEPLANE_EXTRA_PROVIDERS_FILE` (e.g. mounted from Helm `gateway.extraProviders` ConfigMap).
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger("voiceplane_gateway.provider_registry")

CATALOG_FILE = Path(__file__).resolve().parent / "providers_catalog.json"


@lru_cache(maxsize=1)
def _load_base_catalog() -> list[dict[str, Any]]:
    raw = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return []
    return raw


@lru_cache(maxsize=16)
def _load_extra_file_cached(resolved_path: str, mtime_ns: int) -> tuple[dict[str, Any], ...]:
    _ = mtime_ns
    loaded = json.loads(Path(resolved_path).read_text(encoding="utf-8"))
    if not isinstance(loaded, list):
        return ()
    return tuple(item for item in loaded if isinstance(item, dict))


def _parse_extra_providers(extra_json: str = "", extra_file: str = "") -> list[dict[str, Any]]:
    extras: list[dict[str, Any]] = []
    if extra_file:
        path = Path(extra_file)
        if path.is_file():
            try:
                st = path.stat()
                extras.extend(_load_extra_file_cached(str(path.resolve()), st.st_mtime_ns))
            except Exception as exc:
                logger.warning(
                    "Failed to parse VOICEPLANE_EXTRA_PROVIDERS_FILE '%s': %s", extra_file, exc
                )
    if extra_json:
        try:
            loaded = json.loads(extra_json)
            if isinstance(loaded, list):
                extras.extend(item for item in loaded if isinstance(item, dict))
        except Exception as exc:
            logger.warning("Failed to parse VOICEPLANE_EXTRA_PROVIDERS_JSON: %s", exc)
    return extras


def load_provider_catalog(*, extra_json: str = "", extra_file: str = "") -> list[dict[str, Any]]:
    """Return merged catalog: curated JSON + runtime extras."""
    catalog: list[dict[str, Any]] = [dict(item) for item in _load_base_catalog()]
    by_id: dict[str, int] = {str(item["id"]): idx for idx, item in enumerate(catalog)}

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
