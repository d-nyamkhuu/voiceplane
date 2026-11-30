#!/usr/bin/env python3
"""Generate docs/reference/helm-values.md from charts/voiceplane/values.yaml.

Every key gets a row with its type, default and the comment written above it (or after it on the
same line) in values.yaml, so the comments there are the single source of truth. Each row has an
anchor (#gateway.replicas) that other pages link to, and mentions of other keys in a description
link to their rows. Subchart sections list only the values this chart sets; the upstream chart
documents the rest. Run after changing values.yaml; tests/unit/test_chart_subcharts.py checks the
page stays current.

    python scripts/gen_values_docs.py [--check]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from gen_values_schema import ENUMS, SUB_DESC, SUBCHARTS  # noqa: E402

CHART = ROOT / "charts" / "voiceplane"
TARGET = ROOT / "docs" / "reference" / "helm-values.md"
VALUES_URL = "https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/values.yaml"
UPSTREAM = {
    "valkey": "https://github.com/valkey-io/valkey-helm/blob/main/valkey/values.yaml",
    "postgresql": "https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/charts/postgresql/values.yaml",
    "livekit-server": "https://github.com/livekit/livekit-helm/blob/master/livekit-server/values.yaml",
    "egress": "https://github.com/livekit/livekit-helm/blob/master/egress/values.yaml",
}
# Sections shown in this order, under these headings, with the leading comment as intro.
GROUPS = [
    (
        "Platform",
        ["nameOverride", "fullnameOverride", "global", "platform", "tenantDefaults", "rbac"],
    ),
    ("Agents and operator", ["agents", "operator"]),
    ("Gateway", ["gateway"]),
    ("Dashboard", ["dashboard"]),
    ("Redis / Valkey", ["redis", "valkey"]),
    ("LiveKit", ["livekit", "livekit-server"]),
    ("TURN (coturn)", ["coturn"]),
    ("SIP", ["sip"]),
    ("Recording (Egress)", ["egress"]),
    ("PostgreSQL", ["postgresql"]),
    ("Observability", ["observability"]),
    ("Network policies and disruption budgets", ["networkPolicy", "pdb"]),
]
INLINE_MAX = 60  # longer defaults link to values.yaml instead of being printed
COLLAPSE_MAX = 110  # an uncommented map is shown as one row only if its default fits this
# Wording for standard Kubernetes fields that values.yaml leaves uncommented (by last key).
COMMON = {
    "replicas": "Number of pods.",
    "replicaCount": "Number of pods.",
    "resources": "Container CPU and memory requests and limits.",
    "tolerations": "Pod tolerations.",
    "affinity": "Pod affinity and anti-affinity rules.",
    "nodeSelector": "Node labels the pods must match.",
    "topologySpreadConstraints": "Pod topology spread constraints.",
    "priorityClassName": "PriorityClass for the pods.",
    "podLabels": "Extra labels on the pods.",
    "podAnnotations": "Extra annotations on the pods.",
    "podSecurityContext": "Pod-level securityContext.",
    "securityContext": "Container-level securityContext.",
    "extraVolumes": "Extra volumes added to the pod.",
    "extraVolumeMounts": "Extra volume mounts added to the main container.",
    "livenessProbe": "Liveness probe timings.",
    "readinessProbe": "Readiness probe timings.",
    "metricsPort": "Port that serves Prometheus metrics.",
}
FIRST_PARTY = {"gateway", "operator", "dashboard"}
FIRST_PARTY_IMAGE = {
    "repository": "Image repository. Without a registry host, `platform.imageRegistry` is "
    "prepended.",
    "tag": "Image tag. Empty = the chart appVersion.",
    "digest": "Image digest (`sha256:...`). Replaces the tag when set.",
}
COMMON_PATH = {
    ("image", "repository"): "Image repository.",
    ("image", "tag"): "Image tag.",
    ("image", "digest"): "Optional image digest (`sha256:...`), appended as `tag@digest`.",
    ("image", "pullPolicy"): "Image pull policy.",
    (
        "service",
        "annotations",
    ): "Annotations on the Service (for example cloud load-balancer settings).",
    ("service", "port"): "Service port.",
    ("service", "type"): "Service type.",
    ("service", "tcpAnnotations"): "Annotations on the TCP Service.",
    (
        "service",
        "externalTrafficPolicy",
    ): "Service externalTrafficPolicy (`Local` keeps client IPs).",
    ("httpRoute", "annotations"): "Annotations on the HTTPRoute.",
    ("httpRoute", "parentRefs"): "Gateway API Gateways the HTTPRoute attaches to.",
    ("httpRoute", "hostnames"): "Hostnames the HTTPRoute serves.",
    ("httpRoute", "timeouts"): "HTTPRoute timeouts.",
    ("ingress", "className"): "IngressClass name.",
    ("ingress", "annotations"): "Annotations on the Ingress.",
    ("ingress", "hosts"): "Hosts and paths the Ingress serves.",
    ("ingress", "tls"): "TLS settings of the Ingress.",
}

COMMENTED_KEY_RE = re.compile(
    r"^[a-z][A-Za-z0-9_]*: (\"[^\"]*\"|'[^']*'|-?\d[\w.-]*|true|false|null|\[.*\]|\{.*\})\s*$"
)
KEY_RE = re.compile(
    r"^(?P<ind> *)(?P<key>[A-Za-z0-9_.\-]+|\"[^\"]+\"|'[^']+'):(?:\s+(?P<rest>.*))?$"
)


def split_inline_comment(rest: str) -> tuple[str, str]:
    """Split `value # comment` outside quotes."""
    quote = None
    for i, ch in enumerate(rest):
        if ch in "\"'" and quote is None:
            quote = ch
        elif ch == quote:
            quote = None
        elif ch == "#" and quote is None and (i == 0 or rest[i - 1] == " "):
            return rest[:i].rstrip(), rest[i + 1 :].strip()
    return rest, ""


def scan_comments(lines: list[str]) -> tuple[dict[tuple, list[str]], dict[tuple, int]]:
    """Map each key path to the comment lines above/after it and to its line number."""
    comments: dict[tuple, list[str]] = {}
    line_no: dict[tuple, int] = {}
    stack: list[tuple[int, str]] = []
    pending: list[str] = []
    prev_key: tuple | None = None  # previous key, for an `Example:` block written after it
    block_indent: int | None = None  # inside a `key: |` block scalar
    list_indent: int | None = None  # inside a list value: its items are part of the default
    for n, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if block_indent is not None:
            if not stripped or indent > block_indent:
                continue
            block_indent = None
        if list_indent is not None:
            if (
                not stripped
                or indent > list_indent
                or (indent == list_indent and stripped.startswith("-"))
            ):
                continue
            list_indent = None
        if not stripped:
            pending = []
            continue
        if stripped.startswith("#"):
            text = stripped[1:]
            text = text[1:] if text.startswith(" ") else text
            if COMMENTED_KEY_RE.match(text):  # a commented-out optional key and its description
                pending = []
                continue
            pending.append(text)
            continue
        m = KEY_RE.match(raw)
        if not m:
            pending = []
            continue
        key = m.group("key").strip("\"'")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = tuple(k for _, k in stack) + (key,)
        value, inline = split_inline_comment(m.group("rest") or "")
        if pending and pending[0].startswith("Example") and prev_key and len(prev_key) == len(path):
            comments.setdefault(prev_key, []).extend(pending)
            pending = []
        text = pending + ([inline] if inline else [])
        if text:
            comments[path] = text
        line_no[path] = n
        prev_key = path
        pending = []
        if value in ("|", "|-", ">", ">-", "|+"):
            block_indent = indent
        elif value == "":
            stack.append((indent, key))
            nxt = next(
                (ln for ln in lines[n:] if ln.strip() and not ln.strip().startswith("#")), ""
            )
            if nxt.lstrip().startswith("- "):
                list_indent = len(nxt) - len(nxt.lstrip(" "))
    return comments, line_no


def type_of(v) -> str:
    if v is None:
        return "any"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    return "object"


def default_text(v, path: tuple, line: int | None, limit: int = INLINE_MAX) -> str:
    if isinstance(v, (dict, list)) and v:
        flat = json.dumps(v, separators=(", ", ": "))
        if len(flat) > limit:
            where = f"{VALUES_URL}#L{line}" if line else VALUES_URL
            return f"[see values.yaml]({where})"
        return code(flat)
    if v is None:
        return code("null")
    if isinstance(v, bool):
        return code("true" if v else "false")
    if isinstance(v, str):
        return code(json.dumps(v))
    return code(str(v))


def code(s: str) -> str:
    # Python-Markdown tables do not split cells on a pipe inside a code span.
    tick = "``" if "`" in s else "`"
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{tick}{pad}{s}{pad}{tick}"


def anchor(path: tuple) -> str:
    return ".".join(path)


def describe(text: list[str], known: set[str], here: str) -> str:
    """Join a comment into one table cell: escape Markdown/HTML, code-format keys and commands."""
    parts: list[str] = []
    for line in text:
        if not line.strip():
            continue
        if line.startswith("  ") and parts:  # an indented example or list line in the comment
            item = line.strip()
            if item.startswith("- ") and not re.match(r"- [\w.-]+: ", item):  # a prose list item
                parts.append("<br>• " + inline(item[2:], known, here))
            else:  # an example line (YAML, a command)
                parts.append("<br>" + code(item))
        else:
            parts.append(inline(line.strip(), known, here))
    return " ".join(parts).replace(" <br>", "<br>")


TOKEN_RE = re.compile(
    r"`[^`]+`"  # already code
    r"|https?://[^\s)]+"  # URL
    r"|(?<![\w./-])(?:[A-Za-z][A-Za-z0-9-]*(?:\.[A-Za-z0-9_\-*]+)+)(?![\w/-])"  # dotted key path
    r"|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b"  # ENV_VAR
)


def inline(s: str, known: set[str], here: str) -> str:
    out, last = [], 0
    for m in TOKEN_RE.finditer(s):
        out.append(escape(s[last : m.start()]))
        tok = m.group(0)
        if tok.startswith("`"):
            out.append(tok)
        elif tok.startswith("http"):
            url = tok.rstrip(".,;:")
            out.append(f"<{url}>" + escape(tok[len(url) :]))
        elif tok[0].isupper() and "_" in tok:
            out.append(code(tok))
        else:
            key = tok.rstrip(".")
            trail = tok[len(key) :]
            if key in known and key != here:
                out.append(f"[{code(key)}](#{key})" + trail)
            elif (
                key.split(".")[0] in known or "*" in key or key.endswith((".yaml", ".json", ".py"))
            ):
                out.append(code(key) + trail)
            else:
                out.append(escape(tok))
        last = m.end()
    out.append(escape(s[last:]))
    return "".join(out)


def escape(s: str) -> str:
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = s.replace("|", "\\|").replace("*", "\\*").replace("_", "\\_")
    return s.replace("[", "\\[").replace("]", "\\]")


def rows(values, path: tuple, comments, lines, known, subchart: bool) -> list[str]:
    out: list[str] = []
    for k, v in values.items():
        p = path + (k,)
        key = anchor(p)
        text = comments.get(p, [])
        if not text and not subchart:
            generic = (
                (
                    FIRST_PARTY_IMAGE.get(k)
                    if p[0] in FIRST_PARTY and p[-2:-1] == ("image",)
                    else None
                )
                or COMMON_PATH.get(p[-2:])
                or COMMON.get(k)
            )
            if k == "enabled" and len(p) > 1:
                generic = f"Enable {code(anchor(p[:-1]))}."
            if not generic and len(p) > 1 and p[-2] == "hard":
                generic = f"Quota on {code(k)} in each tenant namespace."
            if generic:
                text = [generic]
        enum = ENUMS.get(p)
        if enum:
            text = text + [f"One of: {', '.join(code(e) for e in enum)}."]
        is_branch = isinstance(v, dict) and v
        # A map whose keys carry no comments of their own reads better as one row.
        own = any(q[: len(p)] == p and len(q) > len(p) for q in comments)
        short = len(json.dumps(v, separators=(", ", ": "))) <= COLLAPSE_MAX
        if is_branch and not own and (short or k in COMMON):
            out.append(
                row(
                    key,
                    "object",
                    default_text(v, p, lines.get(p), COLLAPSE_MAX),
                    describe(text, known, key),
                )
            )
            continue
        if is_branch:
            if text:
                out.append(row(key, "object", "", describe(text, known, key)))
            out.extend(rows(v, p, comments, lines, known, subchart))
        else:
            out.append(
                row(key, type_of(v), default_text(v, p, lines.get(p)), describe(text, known, key))
            )
    return out


def row(key: str, typ: str, default: str, desc: str) -> str:
    # <wbr> lets long keys wrap at their dots; the type sits under the key.
    name = key.replace(".", ".<wbr>")
    return (
        f'| <span id="{key}"></span><code>{name}</code><br><span class="vp-type">{typ}</span> '
        f"| {default} | {desc} |"
    )


TABLE_START = [
    '<div class="vp-values" markdown>',
    "",
    "| Key | Default | Description |",
    "|---|---|---|",
]
TABLE_END = ["", "</div>"]


def known_keys(values, path=()) -> set[str]:
    keys = set()
    for k, v in values.items():
        p = path + (k,)
        keys.add(anchor(p))
        if isinstance(v, dict):
            keys |= known_keys(v, p)
    return keys


def render() -> str:
    text = (CHART / "values.yaml").read_text(encoding="utf-8")
    values = yaml.safe_load(text)
    lines = text.split("\n")
    comments, line_no = scan_comments(lines)
    known = known_keys(values)
    listed = {k for _, ks in GROUPS for k in ks}
    missing = [k for k in values if k not in listed]
    if missing:
        raise SystemExit(f"values.yaml keys without a section in GROUPS: {missing}")

    out = [
        "<!-- Generated by scripts/gen_values_docs.py from charts/voiceplane/values.yaml. "
        "Do not edit. -->",
        "",
        "# Helm values reference",
        "",
        "Every value of the `voiceplane` chart, with its type, default and description, generated "
        f"from the comments in [`values.yaml`]({VALUES_URL}). Link to a row with its key, for "
        "example [`#gateway.replicas`](#gateway.replicas).",
        "",
        "Set values in your own file and pass it with `-f`, or one at a time with `--set`:",
        "",
        "```bash",
        "helm upgrade --install voiceplane oci://ghcr.io/d-nyamkhuu/charts/voiceplane \\",
        "  --namespace voiceplane-system --create-namespace \\",
        "  -f values-prod.yaml --set gateway.replicas=3",
        "```",
        "",
        "The chart validates values against `values.schema.json`, so a misspelled key or an "
        "unknown enum value fails the install instead of being ignored. "
        "[Deploy](../deploy/index.md) explains how the values fit together.",
        "",
        '!!! note "Subcharts"',
        "",
        "    `valkey`, `livekit-server`, `egress` and `postgresql` are passed unchanged to their "
        "own charts. Their sections below list only the values this chart sets; each links to the "
        "upstream `values.yaml` for the rest.",
        "",
    ]
    for title, keys in GROUPS:
        out += [f"## {title}", ""]
        scalars = [k for k in keys if not (isinstance(values[k], dict) and values[k])]
        if scalars:
            out += TABLE_START
            for top in scalars:
                v = values[top]
                out.append(
                    row(
                        top,
                        type_of(v),
                        default_text(v, (top,), line_no.get((top,))),
                        describe(comments.get((top,), []), known, top),
                    )
                )
            out += TABLE_END + [""]
        keys = [k for k in keys if k not in scalars]
        for top in keys:
            v = values[top]
            intro = comments.get((top,), [])
            if len(keys) > 1:
                out += [f"### `{top}`", ""]
            if top in SUBCHARTS:
                out += [
                    f"{SUB_DESC[top].split(' (')[0]}: see the [upstream values]({UPSTREAM[top]}) "
                    "for every option.",
                    "",
                ]
            if intro and isinstance(v, dict) and v:
                out += [describe(intro, known, top), ""]
                comments = {p: c for p, c in comments.items() if p != (top,)}
            out += TABLE_START
            out += rows(v, (top,), comments, line_no, known, top in SUBCHARTS)
            out += TABLE_END + [""]
    page = "\n".join(out).rstrip() + "\n"
    # Point links at the closest key that has a row (maps without their own comment have none).
    ids = set(re.findall(r'<span id="([^"]+)"></span>', page))

    def relink(m: re.Match) -> str:
        key = m.group(2)
        target = key
        while target and target not in ids:
            target = target.rpartition(".")[0]
        if not target:
            return m.group(1)
        return f"[{m.group(1)}](#{target})"

    return re.sub(r"\[(`([^`]+)`)\]\(#[^)]+\)", relink, page)


def main() -> int:
    text = render()
    if "--check" in sys.argv[1:]:
        if not TARGET.exists() or TARGET.read_text(encoding="utf-8") != text:
            print(
                f"{TARGET} is out of date: run python scripts/gen_values_docs.py", file=sys.stderr
            )
            return 1
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
