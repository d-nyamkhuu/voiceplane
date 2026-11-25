#!/usr/bin/env python3
"""Sync `providers_catalog.json` with newly added services in the installed `pipecat-ai` package.

Installed `pipecat.services.*` modules are AST-scanned (no optional third-party SDK is imported)
to find LLM/STT/TTS/Realtime/Video/Memory services missing from the curated catalog. The gateway
only reads the JSON; run this after upgrading `pipecat-ai`.

Usage:
  python scripts/sync_pipecat_providers.py          # Dry-run: print newly discovered providers
  python scripts/sync_pipecat_providers.py --write  # Merge newly discovered providers into JSON
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CATALOG_FILE = ROOT / "packages" / "gateway" / "voiceplane_gateway" / "providers_catalog.json"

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
                py_files = sorted(dpath.glob("*.py"))
                sample_py = py_files[0] if py_files else init_py
                candidates.append((cat, sample_py))

        seen_cats: set[str] = set()
        for category, sample_file in candidates:
            if category in seen_cats or (mod_name, category) in covered_pairs:
                continue
            seen_cats.add(category)

            pid = f"{mod_name}-{category}"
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



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write newly discovered Pipecat services into providers_catalog.json",
    )
    args = parser.parse_args()

    existing = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    discovered = introspect_pipecat_services(existing)
    print(f"Curated catalog entries: {len(existing)}")
    print(f"Newly discovered from installed pipecat.services: {len(discovered)}")
    for item in discovered:
        print(f"  + [{item['category']:8s}] {item['id']:24s} ({item['name']})")

    if args.write and discovered:
        merged = [*existing, *discovered]
        payload = json.dumps(merged, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".providers_catalog-", suffix=".json", dir=CATALOG_FILE.parent
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_path, CATALOG_FILE)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        print(f"Updated {CATALOG_FILE} ({len(merged)} total providers).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
