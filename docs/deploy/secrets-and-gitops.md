# Secrets and GitOps

The chart generates every credential it needs and keeps them stable across upgrades. In production,
or when Argo CD or Flux renders the chart without cluster access, create the credentials yourself
and point the chart at them.

## Pre-Created Credential Secrets

Each credential can come from a Secret you create (External Secrets, Vault, SOPS) or one another tool already made, such as your managed Redis tooling or the LiveKit chart. Point the component at it and name the key; the chart then renders no copy of that credential and every consumer reads your Secret:

| Credential | Setting (key setting, default) | Used by | Rules |
|---|---|---|---|
| Dashboard → gateway proxy secret | `gateway.existingSecret` (key `proxySharedSecret`) | gateway, dashboard | 32+ of `A-Z a-z 0-9 . _ ~ + / = -` (nginx sends it in a quoted header) |
| Redis password | `redis.existingSecret` (`existingSecretPasswordKey`, `password`) | gateway, SIP; bundled Valkey (point `valkey.auth.usersExistingSecret` / `aclUsers.default.passwordKey` at it) | 32+ (bundled), 16+ (external); with it set an external Redis is always sent a password. livekit-server / egress still take it as a literal |
| LiveKit API key and secret | `livekit.existingSecret` (`existingSecretApiKeyKey` `apiKey`, `existingSecretApiSecretKey` `apiSecret`) | external LiveKit, gateway, SIP; bundled livekit-server through your key-file Secret (`livekit-server.storeKeysInSecret.existingSecret`) | key: letters, digits, `_`, `-`; secret 32+ |
| TURN shared secret | `coturn.existingSecret` (`existingSecretSharedSecretKey`, `sharedSecret`) | coturn, gateway | 32+ |

```yaml
redis:
  existingSecret: elasticache-auth      # created by your Redis tooling
  existingSecretPasswordKey: auth-token
livekit:
  existingSecret: livekit-keys
  existingSecretApiKeyKey: key
  existingSecretApiSecretKey: secret
```

No value may contain a newline. The matching values (`gateway.proxySharedSecret`, `redis.password`, `livekit.apiKey`/`apiSecret`, `coturn.sharedSecret`) must stay empty, and with cluster access `productionGuard` checks each Secret's key at install time. **Upgrading with `gateway.existingSecret`:** that Secret must now also hold `proxySharedSecret` (copy the current value from `<release>-secrets` to keep sessions undisturbed); `productionGuard` names the missing key. Once a component's Secret takes over, the chart deletes its own copy, so moving back to chart-managed credentials generates a new one (set the value explicitly to keep the old one). On `helm upgrade` with cluster access, the chart looks up each pre-created Secret and checksums the keys each workload consumes, so rotating an external Secret and running `helm upgrade` rolls the affected pods automatically. For out-of-band Secret rotations (without a `helm upgrade`) or offline/GitOps renders without cluster access, pods pick up the rotated value when they next restart; use a reloader (for example stakater/Reloader) or `kubectl rollout restart` to roll them automatically. The bundled Valkey and livekit-server roll in the same upgrade when `redis.password` or `livekit.apiSecret` changes, through a digest annotation on their pods (see [Rotating credentials](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/README.md#rotating-credentials)). The bundled Valkey reads its password from its mounted auth Secret (`<release>-valkey-auth`, holding only that password), livekit-server its keys from the mounted `<release>-livekit-keys` key file, and coturn its secret into a file on an in-memory volume, never from argv.

## GitOps Rendering (Argo CD / Flux / `helm template`)

Because offline template rendering has no Kubernetes API access (`lookup` returns empty), set `platform.clientSideRender: true` and supply:

- `networkPolicy.apiServerCidrs` — discover both the control-plane endpoints (`kubectl get endpointslice -n default kubernetes -o jsonpath='{.endpoints[*].addresses[*]}'`) and the `default/kubernetes` Service ClusterIP (`kubectl get svc -n default kubernetes -o jsonpath='{.spec.clusterIPs[*]}'`), then pin the stable ranges where applicable.
- `gateway.existingSecret`
- `proxySharedSecret` as a key of `gateway.existingSecret`, and each other infrastructure credential either from its component's Secret (`redis.existingSecret`, `livekit.existingSecret`, `coturn.existingSecret`; see [Pre-Created Credential Secrets](#pre-created-credential-secrets)) or as an explicit value stored encrypted via SOPS / Sealed Secrets: `livekit.apiSecret` (the API key defaults to `livekit-server.livekit.webhook.api_key`), `redis.password`, and `coturn.sharedSecret` (if `coturn.enabled: true`). The literals the livekit-server and egress charts need (`livekit-server.livekit.redis.password`, `egress.egress.api_secret`, ...) can stand in for `redis.password` / `livekit.apiSecret`. With `livekit.existingSecret`, also create the livekit-server key file Secret yourself and set `livekit-server.storeKeysInSecret.existingSecret`.
