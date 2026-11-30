# Security Policy

## Reporting a Vulnerability

Please **do not** open public GitHub issues for suspected security vulnerabilities.

Instead, report vulnerabilities privately via [GitHub Security Advisories](https://github.com/d-nyamkhuu/voiceplane/security/advisories/new) on this repository with:
- A clear description of the issue and affected component (Gateway, Operator, Runner, CLI, Dashboard, or Helm chart).
- Steps to reproduce or a minimal proof of concept.
- Potential impact and any suggested remediation.

We will acknowledge receipt promptly and coordinate a fix and disclosure timeline.

## Security Architecture Highlights

Voiceplane is designed with defense-in-depth defaults for multi-tenant Kubernetes clusters:

- **Fail-Closed Helm Guardrails (`platform.productionGuard: true`):** Refuses to render with weak/published credentials, unauthenticated `auth.mode=optional`, missing `ValidatingAdmissionPolicy`, unqualified or mutable `dev`/`latest` first-party images, or non-deterministic client-side secret generation.
- **Namespace-Scoped Tenant Isolation:** Every tenant namespace requires the `voiceplane.io/tenant=true` label and `pod-security.kubernetes.io/enforce=restricted`. A Kubernetes `ValidatingAdmissionPolicy` (`admissionregistration.k8s.io/v1`, K8s >= 1.30) prevents the Gateway ServiceAccount from binding roles outside tenant-labelled namespaces.
- **Per-Pod Derived Internal Keys:** The master `VOICEPLANE_INTERNAL_AUTH_SECRET` never enters agent pods. Each pod receives directional HMAC-derived keys (`VOICEPLANE_RUNNER_COMMAND_KEY` and `VOICEPLANE_RUNNER_CALLBACK_KEY`) plus v2 replay-protected signatures (`X-Voiceplane-Timestamp`, `X-Voiceplane-Nonce`, `X-Voiceplane-Signature`, `X-Voiceplane-Sig-Version`) and session-bound callback tokens.
- **Egress & SSRF Protection:** Agent pods receive a default-deny `NetworkPolicy` blocking RFC1918/link-local/metadata ranges, Kubernetes API server, and kubelet. Outbound webhook and provider model discovery requests validate resolved IPs against SSRF blocklists.
- **Browser & Session Hardening:** Session JWTs are stored exclusively in `HttpOnly`, `SameSite=Lax`, `Secure` (`__Host-voiceplane_session`) cookies, paired with `CookieOriginCheckMiddleware` CSRF origin verification, strict CSP headers, and nginx `X-Voiceplane-Proxy-Secret` header validation.
- **Privacy-Preserving Defaults:** Both runner-side call recording (`spec.observability.autoRecord`) and LiveKit Egress archival (`egress.enabled`), plus call timeline transcript/tool-payload capture (`spec.observability.captureTranscripts`, `captureToolPayloads`), are disabled by default, with automatic retention cleanup (`VOICEPLANE_SESSION_EVENT_RETENTION_DAYS=30` purges both timeline events and stored WAV recordings; see [docs/deployment.md](docs/deployment.md#data-retention-session-reaper--operator-tuning)). These defaults reduce what is stored; they do not by themselves make a deployment HIPAA or SOC 2 compliant.
- **CLI Secret Hygiene:** `~/.config/voiceplane/config.toml` is written atomically with `0600` permissions, and `voiceplane secrets set` / `image-pull-secret` refuse plaintext secret values on `argv`.

See [docs/security-and-auth.md](docs/security-and-auth.md) for full configuration details.
