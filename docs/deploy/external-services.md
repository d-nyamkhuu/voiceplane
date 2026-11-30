# External services

By default the chart runs Valkey and LiveKit itself and keeps the gateway database in SQLite. Point
any of them, and call recordings, at services you run or buy instead.

Every stateful dependency can live outside the chart. This chart's own components read credentials only from Kubernetes Secrets: nothing secret is rendered into their Deployments, ConfigMaps or argv. The exception is the official livekit-server and egress charts, which take the Redis password (and, for egress, the LiveKit API secret) as literal values in their ConfigMaps. See the [chart README](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/README.md#release-name-and-literal-values).

## Redis / Valkey (`redis.externalUrl`)

```yaml
valkey:
  enabled: false
redis:
  externalUrl: "rediss://master.voiceplane.abc123.use1.cache.amazonaws.com:6379/0"  # rediss:// = TLS
  username: "voiceplane"   # optional ACL user (Redis 6+ / ElastiCache RBAC)
  existingSecret: voiceplane-redis      # or redis.password (stored in the chart Secret)
  existingSecretPasswordKey: password
networkPolicy:
  gatewayAllowedEgressCidrs: ["10.20.0.0/24"]   # the Redis subnet, if private
  operatorAllowedEgressCidrs: ["10.20.0.0/24"]
  livekitAllowedEgressCidrs: ["10.20.0.0/24"]
```

- Set `valkey.enabled: false` together with `externalUrl`: the render refuses both a bundled Valkey and an external URL, and `valkey.enabled: false` without `externalUrl`.
- The URL must not contain credentials: it is plain env in the gateway and operator Deployments, so the render fails on `user:pass@`. The gateway and operator get the password as a separate Secret-backed variable, so it needs no URL escaping.
- SIP uses the same server: `rediss://` turns on TLS (certificate verified), and `username` and the password are passed through. livekit-server and egress need the same server as literals (`livekit-server.livekit.redis` / `egress.egress.redis`: `address`, `username`, `password`, `use_tls`), and the render prints the values to set.
- `rediss://` verifies the server against the public CA bundles in the images; a Redis whose certificate is signed by a private CA is not supported yet.

## Bundled PostgreSQL (`postgresql.enabled: true`)

`charts/postgresql` keeps the Bitnami postgresql chart's value names (`auth.*`, `primary.persistence.*`) on the official `postgres` image. The gateway connects with a password-free URL, and its password comes from the `<release>-postgresql` Secret (key `password`) or `postgresql.auth.existingSecret`. `gateway.databaseUrl` / `databaseFromSecret` must then stay empty.

- **GitOps:** PostgreSQL reads its passwords only at initdb, and a client-side render cannot keep generated ones stable. With `platform.clientSideRender`, set `postgresql.auth.existingSecret`, or both `auth.password` and `auth.postgresPassword` from an encrypted values file. Otherwise the render fails.
- **Connections:** the default `max_connections` is 100. Keep gateway replicas (or `autoscaling.maxReplicas`) × (`gateway.dbPool.size` + `maxOverflow`) + about 10 spare below it. Raise it with `postgresql.primary.extendedConfiguration: "max_connections = 300"`, which restarts PostgreSQL.
- **Production:** it is a single primary without backups. Prefer an external HA PostgreSQL (managed, or CloudNativePG) with PgBouncer in transaction mode.

## External PostgreSQL (`gateway.databaseUrl` / `gateway.databaseFromSecret`)

`databaseUrl` is stored in the chart Secret; `databaseFromSecret: true` reads key `databaseUrl` from `gateway.existingSecret` instead. For TLS with full certificate verification against a private CA, append `?ssl=verify-full` and give asyncpg the CA through `PGSSLROOTCERT`:

```yaml
gateway:
  databaseFromSecret: true   # databaseUrl: postgresql+asyncpg://vp:...@db.internal:5432/vp?ssl=verify-full
  extraVolumes:
    - name: db-ca
      secret: {secretName: voiceplane-db-ca}   # kubectl create secret generic voiceplane-db-ca --from-file=ca.crt
  extraVolumeMounts:
    - {name: db-ca, mountPath: /etc/voiceplane/db-ca, readOnly: true}
  extraEnv:
    - {name: PGSSLROOTCERT, value: /etc/voiceplane/db-ca/ca.crt}
```

`verify-full` always needs a CA file (asyncpg does not use the system trust store for it), including for managed databases: mount the provider's bundle (for example the RDS or Cloud SQL server CA) the same way. `?ssl=require` encrypts without verifying the server.

## S3 Call Recordings (`gateway.recordingStorage`)

```yaml
gateway:
  recordingStorage:
    backend: s3
    s3:
      bucket: voiceplane-recordings
      region: eu-west-1
      endpoint: ""        # set for MinIO, RustFS, Ceph, Cloudflare R2, ...
      existingSecret: ""  # static keys: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY (+ optional AWS_SESSION_TOKEN)
  serviceAccount:
    annotations:
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/voiceplane-recordings   # IRSA
```

With `existingSecret` empty the gateway uses the standard AWS credential chain: IRSA, EKS Pod Identity, `AWS_*` variables from `gateway.extraEnv`, or the instance role, refreshing temporary credentials before they expire. It refuses to start when it finds none instead of sending unsigned requests. IRSA reaches the public STS endpoint through the default egress policy; EKS Pod Identity needs `networkPolicy.gatewayAllowedEgressCidrs: ["169.254.170.23/32"]`, and a private STS VPC endpoint needs its subnet listed there too. The role needs `s3:PutObject`, `s3:GetObject` and `s3:DeleteObject` on `arn:aws:s3:::<bucket>/<prefix>/*`.

## Google Cloud Storage Call Recordings (`gateway.recordingStorage.backend: gcs`)

```yaml
gateway:
  recordingStorage:
    backend: gcs
    gcs:
      bucket: voiceplane-recordings
      prefix: recordings
      existingSecret: ""   # empty = GKE Workload Identity; or a Secret with a service-account JSON key
      credentialsKey: credentials.json
  serviceAccount:
    annotations:
      iam.gke.io/gcp-service-account: voiceplane-recordings@my-project.iam.gserviceaccount.com
```

The gateway talks to the Cloud Storage JSON API with OAuth2 tokens and refreshes them before they expire. With `existingSecret` empty it uses Application Default Credentials, which on GKE means Workload Identity:

1. Enable Workload Identity Federation for GKE on the cluster and node pool.
2. Grant the identity `roles/storage.objectUser` on the bucket: either a Google service account that the Kubernetes ServiceAccount impersonates (`gcloud iam service-accounts add-iam-policy-binding GSA --role roles/iam.workloadIdentityUser --member "serviceAccount:PROJECT.svc.id.goog[voiceplane-system/voiceplane-gateway]"` plus the annotation above), or the Kubernetes ServiceAccount directly as a `principal://iam.googleapis.com/projects/NUMBER/locations/global/workloadIdentityPools/PROJECT.svc.id.goog/subject/ns/voiceplane-system/sa/voiceplane-gateway` member, with no annotation.
3. Nothing to open by hand: in this mode the chart's gateway egress policy allows exactly the GKE metadata server (`169.254.169.252/32` TCP 987-988 and `169.254.169.254/32` TCP 80, per GKE's network-policy guidance) and nothing else link-local. The gateway's SSRF guard still refuses metadata addresses in tenant-supplied URLs (webhooks, providers).

With `existingSecret` set, the key file is mounted read-only at `/var/run/secrets/voiceplane-gcs/` and the metadata server stays blocked. The gateway refuses to start when it finds no credentials. `endpoint` overrides `https://storage.googleapis.com` for Private Service Connect or an emulator (list a private host in `gateway.allowedInternalHosts`). Recordings are stored as `gs://<bucket>/<prefix>/<namespace>/<session>.<ext>`.

## LiveKit (`livekit-server.enabled: false`)

Point the gateway, SIP and Egress at your own LiveKit with `livekit.internalUrl` (in-cluster or private URL) and `livekit.clientUrl` (what browsers connect to), and give its API key and secret as `livekit.apiKey` / `livekit.apiSecret` or through `livekit.existingSecret`.
