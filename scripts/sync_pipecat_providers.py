#!/usr/bin/env python3
"""Sync `providers_catalog.json` with newly added services in the installed `pipecat-ai` package.

Usage:
  python scripts/sync_pipecat_providers.py          # Dry-run: print newly discovered providers
  python scripts/sync_pipecat_providers.py --write  # Merge newly discovered providers into JSON
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "common"))
sys.path.insert(0, str(ROOT / "packages" / "gateway"))

from pipecat_k8s_gateway.provider_registry import (  # noqa: E402
    CATALOG_FILE,
    introspect_pipecat_services,
)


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
        CATALOG_FILE.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        print(f"Updated {CATALOG_FILE} ({len(merged)} total providers).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
