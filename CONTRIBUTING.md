# Contributing to Voiceplane

Thank you for contributing to Voiceplane. This repository is a `uv` Python monorepo paired with a React + Vite dashboard and a Helm chart. Everyone taking part is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md); report security issues privately as described in [SECURITY.md](SECURITY.md).

## Repository Layout

```text
packages/
  common/     # voiceplane-common: CRD models, constants, compute profiles, auth/HMAC, pod-state transitions
  gateway/    # voiceplane-gateway: FastAPI control plane, data plane, DB/Alembic migrations
  operator/   # voiceplane-operator: Kopf Kubernetes controller & reconciler
  runner/     # voiceplane-runner: In-pod FastAPI runner shim, WAV recorder & `--dev` playground
  cli/        # voiceplane-cli: `voiceplane` Typer CLI (`dev`, `deploy`, `agent`, `sessions`, ...)
dashboard/    # React 19 + TypeScript + Vite + Tailwind CSS v4 SPA + Nginx config
charts/
  voiceplane/ # Helm chart + VoiceAgent CRD + productionGuard + NetworkPolicies
deploy/       # Dockerfiles and local kind cluster scripts
examples/     # Reference agent implementations and voiceplane.toml
tests/        # Unit (tests/unit/) and integration (tests/integration/) test suites
docs/         # Architecture, CLI, deployment, transports, security, and API docs
```

## Local Setup

```bash
# Install all workspace packages in editable mode plus dev dependencies
make install

# Run the full test suite (unit + integration + Helm chart security tests)
make test

# Run linter
make lint

# Lint the Helm chart
make helm-lint

# Type-check and build the dashboard
make dashboard-build
```

### Running Targeted Tests

```bash
.venv/bin/pytest tests/unit/test_cli_workflows.py -v
.venv/bin/pytest tests/unit/test_chart_security.py -v
.venv/bin/pytest tests/integration/test_multitenant_isolation.py -v
```

### Syncing the AI Provider Catalog

The gateway serves a curated declarative catalog (`packages/gateway/voiceplane_gateway/providers_catalog.json`) without importing `pipecat-ai` at runtime. After upgrading `pipecat-ai` in `packages/runner/pyproject.toml`, refresh the catalog with:

```bash
.venv/bin/python scripts/sync_pipecat_providers.py          # Dry-run diff
.venv/bin/python scripts/sync_pipecat_providers.py --write  # Merge new providers
```

## Coding & Security Guidelines

- **Python style:** Target Python 3.12+, line length 100, enforced by Ruff (`E`, `F`, `I`, `UP`, `B`, `SIM`, `ASYNC`, and Bandit security rules `S102`, `S103`, `S307`, `S324`, `S602`, `S608`).
- **Preserve security invariants:**
  - Never accept secrets as positional CLI arguments (`argv`); use stdin, files, or hidden prompts.
  - Every route that writes a `VoiceAgent` spec must call `enforce_agent_spec_write(...)`.
  - Every route that ends a session must call `finish_session(...)`.
  - Never weaken `productionGuard`, `ValidatingAdmissionPolicy`, or tenant `NetworkPolicy` rules without corresponding tests in `tests/unit/test_chart_security.py` and `tests/unit/test_chart_guards.py`.
- **Migrations:** Database schema changes in `packages/gateway/voiceplane_gateway/db.py` must include a corresponding Alembic revision under `packages/gateway/voiceplane_gateway/migrations/versions/`.

## Pull Request Checklist

1. `make lint` passes with zero errors.
2. `make test` passes (add unit or integration tests for new features or bug fixes).
3. `make helm-lint` passes if Helm templates or `values.yaml` changed.
4. `cd dashboard && npm run lint && npm test && npm run build` (or `make dashboard-build`) passes if `dashboard/` changed.
5. Relevant documentation under `docs/` or `README.md` is updated.
6. User-visible changes are listed under the upcoming version in [CHANGELOG.md](CHANGELOG.md).
