{{- define "voiceplane.fullname" -}}
{{- printf "%s" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "voiceplane.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: voiceplane
{{- end -}}

{{/* Labels for a component's resources. Usage: include "voiceplane.componentLabels" (list . "gateway") */}}
{{- define "voiceplane.componentLabels" -}}
{{ include "voiceplane.labels" (index . 0) }}
app.kubernetes.io/component: {{ index . 1 }}
{{- end -}}

{{/* Pod selector for a component. Usage: include "voiceplane.selectorLabels" (list . "gateway") */}}
{{- define "voiceplane.selectorLabels" -}}
app.kubernetes.io/instance: {{ (index . 0).Release.Name }}
app.kubernetes.io/component: {{ index . 1 }}
{{- end -}}

{{/*
Restricted pod securityContext. Usage: include "voiceplane.podSecurityContext" (dict "user" 10001 "group" 10001);
pass an empty dict to keep the image's own non-root user.
*/}}
{{- define "voiceplane.podSecurityContext" -}}
securityContext:
  runAsNonRoot: true
  {{- if .user }}
  runAsUser: {{ .user }}
  runAsGroup: {{ .group }}
  fsGroup: {{ .group }}
  {{- end }}
  seccompProfile:
    type: RuntimeDefault
{{- end -}}

{{/*
Container securityContext: no privilege escalation, every capability dropped. Options:
"readOnlyRootFilesystem" true, "add" (list of capabilities to keep in the bounding set).
*/}}
{{- define "voiceplane.containerSecurityContext" -}}
securityContext:
  allowPrivilegeEscalation: false
  {{- if .readOnlyRootFilesystem }}
  readOnlyRootFilesystem: true
  {{- end }}
  capabilities:
    drop: ["ALL"]
    {{- with .add }}
    add: {{ toJson . }}
    {{- end }}
{{- end -}}

{{/* Secret holding the gateway application keys (existingSecret or the chart-managed Secret). */}}
{{- define "voiceplane.secretName" -}}
{{- if .Values.gateway.existingSecret -}}
{{ .Values.gateway.existingSecret }}
{{- else -}}
{{ include "voiceplane.fullname" . }}-secrets
{{- end -}}
{{- end -}}

{{/* Chart-managed Secret, always rendered: the credentials no component Secret supplies. */}}
{{- define "voiceplane.chartSecretName" -}}
{{ include "voiceplane.fullname" . }}-secrets
{{- end -}}

{{- define "voiceplane.gatewaySaName" -}}
{{ include "voiceplane.fullname" . }}-gateway
{{- end -}}

{{- define "voiceplane.operatorSaName" -}}
{{ include "voiceplane.fullname" . }}-operator
{{- end -}}

{{- define "voiceplane.gatewayTenantRole" -}}
{{ include "voiceplane.fullname" . }}-gateway-tenant
{{- end -}}

{{- define "voiceplane.operatorTenantRole" -}}
{{ include "voiceplane.fullname" . }}-operator-tenant
{{- end -}}

{{/*
Known published development credentials. Any credential equal to one of these (or containing
"dev-insecure") is rejected by productionGuard and never reused from an existing Secret.
*/}}
{{- define "voiceplane.isKnownDefault" -}}
{{- $v := toString . -}}
{{- if or (has $v (list "admin123" "changeme" "devkey" "secret-dev-livekit-key-at-least-32-chars" "dev-token" "pk_dev_test")) (contains "dev-insecure" $v) -}}
true
{{- end -}}
{{- end -}}

{{/*
"true" when the render can see the cluster (helm install/upgrade, --dry-run=server). helm template,
helm lint, client-side --dry-run and GitOps renderers have no lookup; kube-system always exists, so
an empty lookup means "no cluster access", not "first install" (the release namespace may not exist
yet on a first install with --create-namespace).
*/}}
{{- define "voiceplane.clusterAccess" -}}
{{- if lookup "v1" "Namespace" "" "kube-system" -}}
true
{{- end -}}
{{- end -}}

{{/*
Resolve every chart-owned credential exactly once per render (memoized in .Values.global) so all
templates see the same value. Precedence: explicit value > existing chart Secret (lookup, kept
stable across upgrades unless it is a known default or too short) > randAlphaNum.
*/}}
{{- define "voiceplane.resolveSecrets" -}}
{{- if not (hasKey .Values.global "__voiceplaneSecrets") -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace (include "voiceplane.chartSecretName" .) -}}
{{- $data := dict -}}
{{- if $existing -}}
{{- $data = (get $existing "data") | default dict -}}
{{- end -}}
{{- $specs := list
  (list "jwtSecret" .Values.gateway.auth.jwtSecret 32 "")
  (list "sessionTokenSecret" .Values.gateway.sessionTokenSecret 32 "")
  (list "internalAuthSecret" .Values.gateway.internalAuthSecret 32 "")
  (list "adminPassword" .Values.gateway.auth.adminPassword 32 "")
  (list "proxySharedSecret" .Values.gateway.proxySharedSecret 32 "")
  (list "redisPassword" .Values.redis.password 32 "")
  (list "livekitApiKey" .Values.livekit.apiKey 8 "API")
  (list "livekitApiSecret" .Values.livekit.apiSecret 32 "")
  (list "turnSharedSecret" .Values.coturn.sharedSecret 32 "")
-}}
{{- $out := dict -}}
{{- $generated := list -}}
{{- range $specs -}}
{{- $key := index . 0 -}}
{{- $explicit := index . 1 | default "" | toString -}}
{{- $minLen := index . 2 -}}
{{- $prefix := index . 3 -}}
{{- $prev := "" -}}
{{- if hasKey $data $key -}}
{{- $prev = index $data $key | b64dec -}}
{{- end -}}
{{- if $explicit -}}
{{- $_ := set $out $key $explicit -}}
{{- else if and $prev (ge (len $prev) (int $minLen)) (not (include "voiceplane.isKnownDefault" $prev)) -}}
{{- $_ := set $out $key $prev -}}
{{- else if eq $key "livekitApiKey" -}}
{{- $_ := set $out $key (printf "%s%s" $prefix (randAlphaNum 16)) -}}
{{- $generated = append $generated $key -}}
{{- else -}}
{{- $_ := set $out $key (randAlphaNum 48) -}}
{{- $generated = append $generated $key -}}
{{- end -}}
{{- end -}}
{{- $_ := set .Values.global "__voiceplaneSecrets" $out -}}
{{- $_ := set .Values.global "__voiceplaneGenerated" $generated -}}
{{- end -}}
{{- end -}}

{{/*
Where each infrastructure credential comes from: the component's own pre-created Secret when set
(External Secrets, Vault, SOPS, or one another tool created), otherwise the chart-managed
<release>-secrets. Returns JSON: {id: {secret, key, external, from, value, valuePath, min}}.
  proxySharedSecret  gateway.existingSecret, key proxySharedSecret
  redisPassword      redis.existingSecret, key redis.existingSecretPasswordKey
  livekitApiKey      livekit.existingSecret, key livekit.existingSecretApiKeyKey
  livekitApiSecret   livekit.existingSecret, key livekit.existingSecretApiSecretKey
  turnSharedSecret   coturn.existingSecret, key coturn.existingSecretSharedSecretKey
*/}}
{{- define "voiceplane.infraCredentials" -}}
{{- $chart := include "voiceplane.chartSecretName" . -}}
{{- $g := .Values.gateway -}}
{{- $r := .Values.redis -}}
{{- $lk := .Values.livekit -}}
{{- $ct := .Values.coturn -}}
{{- $out := dict -}}
{{- range list
  (list "proxySharedSecret" $g.existingSecret "proxySharedSecret" "gateway.existingSecret" $g.proxySharedSecret "gateway.proxySharedSecret" 32)
  (list "redisPassword" $r.existingSecret ($r.existingSecretPasswordKey | default "password") "redis.existingSecret" $r.password "redis.password" (ternary 32 16 (eq (include "voiceplane.bundledRedis" .) "true")))
  (list "livekitApiKey" $lk.existingSecret ($lk.existingSecretApiKeyKey | default "apiKey") "livekit.existingSecret" $lk.apiKey "livekit.apiKey" 3)
  (list "livekitApiSecret" $lk.existingSecret ($lk.existingSecretApiSecretKey | default "apiSecret") "livekit.existingSecret" $lk.apiSecret "livekit.apiSecret" 32)
  (list "turnSharedSecret" $ct.existingSecret ($ct.existingSecretSharedSecretKey | default "sharedSecret") "coturn.existingSecret" $ct.sharedSecret "coturn.sharedSecret" 32)
-}}
{{- $id := index . 0 -}}
{{- $ext := toString (index . 1 | default "") -}}
{{- $_ := set $out $id (dict
  "secret" ($ext | default $chart)
  "key" (ternary (index . 2) $id (ne $ext ""))
  "external" (ne $ext "")
  "from" (index . 3)
  "value" (toString (index . 4 | default ""))
  "valuePath" (index . 5)
  "min" (index . 6)) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* JSON list of the infrastructure credentials the enabled components consume. */}}
{{- define "voiceplane.infraUsed" -}}
{{- $used := list "proxySharedSecret" -}}
{{- if include "voiceplane.redisPasswordEnabled" . }}{{ $used = append $used "redisPassword" }}{{ end -}}
{{- if include "voiceplane.livekitKeysUsed" . }}{{ $used = concat $used (list "livekitApiKey" "livekitApiSecret") }}{{ end -}}
{{- if .Values.coturn.enabled }}{{ $used = append $used "turnSharedSecret" }}{{ end -}}
{{- toJson $used -}}
{{- end -}}

{{/* secretKeyRef body (name + key) for one infrastructure credential.
Usage: include "voiceplane.infraKeyRef" (list . "redisPassword") | nindent N */}}
{{- define "voiceplane.infraKeyRef" -}}
{{- $c := index (include "voiceplane.infraCredentials" (index . 0) | fromJson) (index . 1) -}}
name: {{ $c.secret }}
key: {{ $c.key }}
{{- end -}}

{{/* "true" when an infrastructure credential comes from the component's own Secret. */}}
{{- define "voiceplane.infraExternal" -}}
{{- if (index (include "voiceplane.infraCredentials" (index . 0) | fromJson) (index . 1)).external -}}
true
{{- end -}}
{{- end -}}

{{/* True when the bundled Redis is deployed: redis.externalUrl always wins over redis.enabled. */}}
{{- define "voiceplane.bundledRedis" -}}
{{- if and .Values.redis.enabled (not .Values.redis.externalUrl) -}}
true
{{- end -}}
{{- end -}}

{{/* True when consumers must send a Redis password: always for the bundled Redis; for an external
Redis when redis.password or redis.existingSecret is set. */}}
{{- define "voiceplane.redisPasswordEnabled" -}}
{{- if or (include "voiceplane.bundledRedis" .) (and .Values.redis.externalUrl (or .Values.redis.password .Values.redis.existingSecret)) -}}
true
{{- end -}}
{{- end -}}

{{/* REDIS_PASSWORD env entry (redis.existingSecret or the chart Secret). */}}
{{- define "voiceplane.redisPasswordEnv" -}}
{{- if include "voiceplane.redisPasswordEnabled" . }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      {{- include "voiceplane.infraKeyRef" (list . "redisPassword") | nindent 6 }}
{{- end }}
{{- end -}}

{{/*
Redis client env for the gateway (prefix "VOICEPLANE_") and the operator (prefix ""): a URL that
never carries credentials, plus the username and password as separate variables, the password
from a Secret. Usage: include "voiceplane.redisClientEnv" (list . "VOICEPLANE_")
*/}}
{{- define "voiceplane.redisClientEnv" -}}
{{- $ := index . 0 -}}
{{- $p := index . 1 -}}
- name: {{ $p }}REDIS_URL
  value: {{ include "voiceplane.redisUrl" $ | quote }}
{{- if $.Values.redis.username }}
- name: {{ $p }}REDIS_USERNAME
  value: {{ $.Values.redis.username | quote }}
{{- end }}
{{- if include "voiceplane.redisPasswordEnabled" $ }}
- name: {{ $p }}REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      {{- include "voiceplane.infraKeyRef" (list $ "redisPassword") | nindent 6 }}
{{- end }}
{{- end -}}

{{/* Credential-free Redis URL (validate.yaml refuses an externalUrl with userinfo). */}}
{{- define "voiceplane.redisUrl" -}}
{{- if .Values.redis.externalUrl -}}
{{ .Values.redis.externalUrl }}
{{- else -}}
redis://{{ include "voiceplane.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}/0
{{- end -}}
{{- end -}}

{{/* host:port of the Redis server (port 6379 when the external URL names none). */}}
{{- define "voiceplane.redisHostPort" -}}
{{- if .Values.redis.externalUrl -}}
{{- $authority := .Values.redis.externalUrl | trimPrefix "redis://" | trimPrefix "rediss://" | splitList "/" | first | splitList "?" | first -}}
{{- $hasPort := ternary (contains "]:" $authority) (contains ":" $authority) (hasPrefix "[" $authority) -}}
{{- if $hasPort -}}{{ $authority }}{{- else -}}{{ $authority }}:6379{{- end -}}
{{- else -}}
{{ include "voiceplane.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}
{{- end -}}
{{- end -}}

{{/*
redis: block for the LiveKit server, SIP and Egress config bodies (the kubelet expands
$(REDIS_PASSWORD) from the Secret-backed env var; a block scalar keeps any character but a newline
literal). TLS follows a rediss:// external URL. Usage: include "voiceplane.livekitRedisConfig" . | nindent N
*/}}
{{- define "voiceplane.livekitRedisConfig" -}}
redis:
  address: {{ include "voiceplane.redisHostPort" . | quote }}
  {{- if .Values.redis.username }}
  username: {{ .Values.redis.username | quote }}
  {{- end }}
  {{- if include "voiceplane.redisPasswordEnabled" . }}
  password: |-
    $(REDIS_PASSWORD)
  {{- end }}
  {{- if hasPrefix "rediss://" (toString .Values.redis.externalUrl) }}
  tls:
    enabled: true
    insecure: false
  {{- end }}
{{- end -}}

{{/* True when the components can reach a Redis (bundled or external). */}}
{{- define "voiceplane.redisConfigured" -}}
{{- if or (include "voiceplane.bundledRedis" .) .Values.redis.externalUrl -}}
true
{{- end -}}
{{- end -}}

{{/* In-cluster LiveKit URL for the gateway, SIP and Egress: livekit.internalUrl (external LiveKit),
else the bundled server, else livekit.clientUrl. */}}
{{- define "voiceplane.livekitInternalUrl" -}}
{{- if .Values.livekit.internalUrl -}}
{{ .Values.livekit.internalUrl }}
{{- else if .Values.livekit.enabled -}}
ws://{{ include "voiceplane.fullname" . }}-livekit.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.livekit.service.wsPort }}
{{- else -}}
{{ .Values.livekit.clientUrl }}
{{- end -}}
{{- end -}}

{{/* True when the gateway uses LiveKit: the bundled server, or an external one whose keys are given
as values (livekit.apiKey/apiSecret) or through livekit.existingSecret. */}}
{{- define "voiceplane.livekitGatewayEnabled" -}}
{{- if or .Values.livekit.enabled (and .Values.livekit.apiKey .Values.livekit.apiSecret) .Values.livekit.existingSecret -}}
true
{{- end -}}
{{- end -}}

{{/* True when something consumes the LiveKit API key/secret (gateway, SIP or Egress). */}}
{{- define "voiceplane.livekitKeysUsed" -}}
{{- if or (include "voiceplane.livekitGatewayEnabled" .) .Values.livekitSip.enabled .Values.livekitEgress.enabled .Values.livekit.apiKey .Values.livekit.apiSecret -}}
true
{{- end -}}
{{- end -}}

{{/* True when the gateway stores recordings in GCS through Workload Identity / ADC (no key file). */}}
{{- define "voiceplane.gatewayUsesGkeMetadata" -}}
{{- if and (eq (.Values.gateway.recordingStorage.backend | default "filesystem") "gcs") (not (dig "gcs" "existingSecret" "" .Values.gateway.recordingStorage)) -}}
true
{{- end -}}
{{- end -}}

{{/* LIVEKIT_API_KEY / LIVEKIT_API_SECRET env entries (livekit.existingSecret or the chart Secret). */}}
{{- define "voiceplane.livekitKeyEnv" -}}
- name: LIVEKIT_API_KEY
  valueFrom:
    secretKeyRef:
      {{- include "voiceplane.infraKeyRef" (list . "livekitApiKey") | nindent 6 }}
- name: LIVEKIT_API_SECRET
  valueFrom:
    secretKeyRef:
      {{- include "voiceplane.infraKeyRef" (list . "livekitApiSecret") | nindent 6 }}
{{- end -}}

{{/* "true" when the first path segment of an image reference is a registry host. */}}
{{- define "voiceplane.hasRegistryHost" -}}
{{- $parts := splitList "/" (toString .) -}}
{{- $first := first $parts -}}
{{- if and (gt (len $parts) 1) (or (contains "." $first) (contains ":" $first) (eq $first "localhost")) -}}
true
{{- end -}}
{{- end -}}

{{/*
Mirror rewrite (global.mirrorRegistry): replace the registry host of a qualified reference, or
prefix an unqualified one. Usage: (dict "registry" <mirror> "image" <ref> "digest" <optional>)
*/}}
{{- define "voiceplane.image" -}}
{{- $registry := trimSuffix "/" (.registry | default "") -}}
{{- $image := .image -}}
{{- if .digest -}}
{{- $image = printf "%s@%s" $image .digest -}}
{{- end -}}
{{- if $registry -}}
{{- if include "voiceplane.hasRegistryHost" $image -}}
{{ printf "%s/%s" $registry (join "/" (rest (splitList "/" $image))) }}
{{- else -}}
{{ printf "%s/%s" $registry $image }}
{{- end -}}
{{- else -}}
{{ $image }}
{{- end -}}
{{- end -}}

{{/*
First-party image (gateway, operator, dashboard, default runner). Usage:
  (dict "ctx" $ "image" .Values.gateway.image)   repository + tag (empty = Chart.appVersion) / digest
  (dict "ctx" $ "ref" "registry/repo:tag")        a complete reference
Already-qualified references are used verbatim; unqualified ones get global.imageRegistry.
global.mirrorRegistry, when set, rewrites the result like every other image (unless noMirror).
*/}}
{{- define "voiceplane.firstPartyImage" -}}
{{- $ctx := .ctx -}}
{{- $ref := toString (.ref | default "") -}}
{{- if not $ref -}}
{{- $ref = printf "%s:%s" .image.repository (toString (.image.tag | default $ctx.Chart.AppVersion)) -}}
{{- if .image.digest -}}
{{- $ref = printf "%s@%s" .image.repository .image.digest -}}
{{- end -}}
{{- end -}}
{{- $registry := trimSuffix "/" ($ctx.Values.global.imageRegistry | default "") -}}
{{- if and $registry (not (include "voiceplane.hasRegistryHost" $ref)) -}}
{{- $ref = printf "%s/%s" $registry $ref -}}
{{- end -}}
{{- if .noMirror -}}
{{- $ref -}}
{{- else -}}
{{- include "voiceplane.image" (dict "registry" $ctx.Values.global.mirrorRegistry "image" $ref) -}}
{{- end -}}
{{- end -}}

{{/*
Default runner image handed to the gateway (VOICEPLANE_DEFAULT_RUNNER_IMAGE). It becomes a tenant
spec.image, which the operator rewrites with global.mirrorRegistry (VOICEPLANE_DEFAULT_IMAGE_REGISTRY)
itself, so it is passed un-mirrored to avoid a double rewrite.
*/}}
{{- define "voiceplane.runnerImage" -}}
{{- if .Values.gateway.defaultRunnerImage -}}
{{- include "voiceplane.firstPartyImage" (dict "ctx" . "ref" .Values.gateway.defaultRunnerImage "noMirror" true) -}}
{{- else -}}
{{- include "voiceplane.firstPartyImage" (dict "ctx" . "image" .Values.gateway.runnerImage "noMirror" true) -}}
{{- end -}}
{{- end -}}

{{/*
productionGuard image check: prints the problem with a first-party reference, or nothing.
The tag/digest is read from the last path segment only; no tag means "latest".
*/}}
{{- define "voiceplane.imageRefProblem" -}}
{{- $ref := toString . -}}
{{- if not (include "voiceplane.hasRegistryHost" $ref) -}}
has no registry host (it would resolve to Docker Hub)
{{- else -}}
{{- $last := last (splitList "/" $ref) -}}
{{- if not (contains "@" $last) -}}
{{- $tag := "latest" -}}
{{- if contains ":" $last -}}
{{- $tag = last (splitList ":" $last) -}}
{{- end -}}
{{- if has $tag (list "dev" "latest") -}}
uses the mutable tag {{ $tag | quote }} without a digest
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "voiceplane.imagePullSecrets" -}}
{{- if .Values.global.imagePullSecrets }}
imagePullSecrets:
{{- range .Values.global.imagePullSecrets }}
  - name: {{ . }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
Gateway paths routed publicly, as a JSON list of [path, "Prefix"|"Exact"]. Shared by the Ingress
(gateway.yaml) and the HTTPRoute (/ws gets its own rule there); dashboard/nginx.conf.template proxies
the same set. Never /internal or /metrics.
*/}}
{{- define "voiceplane.gatewayPublicPaths" -}}
[["/v1", "Prefix"], ["/auth", "Prefix"], ["/scim", "Prefix"], ["/ws", "Prefix"], ["/healthz", "Exact"]]
{{- end -}}

{{/* SQLite is used unless an external database URL is configured. */}}
{{- define "voiceplane.gatewayUsesSqlite" -}}
{{- if or .Values.gateway.databaseFromSecret .Values.gateway.databaseUrl -}}
{{- if hasPrefix "sqlite" (toString .Values.gateway.databaseUrl) -}}
true
{{- end -}}
{{- else -}}
true
{{- end -}}
{{- end -}}

{{/*
Private, loopback, link-local, CGNAT, "this network", IETF-reserved, benchmark, multicast and
reserved IPv4 ranges. Single source for the NetworkPolicy excepts (deniedCidrs) and coturn's
denied-peer-ip list. Space-separated; split with splitList " ".
*/}}
{{- define "voiceplane.baseDeniedCidrs" -}}
10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 127.0.0.0/8 100.64.0.0/10 0.0.0.0/8 192.0.0.0/24 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4
{{- end -}}

{{/* Ranges never reachable from agents/gateway via the public-internet egress rule. */}}
{{- define "voiceplane.deniedCidrs" -}}
- {{ splitList " " (include "voiceplane.baseDeniedCidrs" .) | join "\n- " }}
{{- range .Values.networkPolicy.extraDeniedCidrs }}
- {{ . | quote }}
{{- end }}
{{- end -}}

{{/* NetworkPolicy peer for cluster DNS pods (plus optional NodeLocal DNSCache CIDRs). */}}
{{- define "voiceplane.dnsEgressRule" -}}
- to:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: {{ .Values.networkPolicy.dns.namespace | quote }}
      podSelector:
        matchLabels:
          {{- toYaml .Values.networkPolicy.dns.podLabels | nindent 10 }}
    {{- range .Values.networkPolicy.dns.nodeLocalCidrs }}
    - ipBlock:
        cidr: {{ . | quote }}
    {{- end }}
  ports:
    - protocol: UDP
      port: 53
    - protocol: TCP
      port: 53
{{- end -}}

{{/* Runner ports the gateway may reach on agent pods. */}}
{{- define "voiceplane.runnerPorts" -}}
- protocol: TCP
  port: {{ .Values.networkPolicy.runnerPort }}
{{- range .Values.networkPolicy.extraRunnerPorts }}
- protocol: TCP
  port: {{ . }}
{{- end }}
{{- end -}}

{{/*
Kubernetes API endpoints for the gateway/operator egress policies, as JSON {"cidrs": [...], "ports": [...]}.
Explicit networkPolicy.apiServerCidrs win; otherwise they are discovered from both the
default/kubernetes EndpointSlice and the default/kubernetes Service clusterIP(s) (so pre-DNAT CNIs
such as AWS VPC CNI on EKS permit 10.96.0.1:443 alongside control-plane endpoint IPs). "cidrs" is
empty when neither is available (e.g. helm template).
*/}}
{{- define "voiceplane.apiServerEndpoints" -}}
{{- $cidrs := list -}}
{{- range .Values.networkPolicy.apiServerCidrs -}}
{{- $cidrs = append $cidrs (toString .) -}}
{{- end -}}
{{- $ports := list -}}
{{- range .Values.networkPolicy.apiServerPorts -}}
{{- $ports = append $ports (int .) -}}
{{- end -}}
{{- if not $cidrs -}}
{{- $slice := lookup "discovery.k8s.io/v1" "EndpointSlice" "default" "kubernetes" -}}
{{- if $slice -}}
{{- range ($slice.endpoints | default list) -}}
{{- range (.addresses | default list) -}}
{{- if contains ":" . -}}
{{- $cidrs = append $cidrs (printf "%s/128" .) -}}
{{- else -}}
{{- $cidrs = append $cidrs (printf "%s/32" .) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range ($slice.ports | default list) -}}
{{- $ports = append $ports (int .port) -}}
{{- end -}}
{{- end -}}
{{- $svc := lookup "v1" "Service" "default" "kubernetes" -}}
{{- if $svc -}}
{{- $svcSpec := get $svc "spec" | default dict -}}
{{- $clusterIps := get $svcSpec "clusterIPs" | default list -}}
{{- if and (not $clusterIps) (get $svcSpec "clusterIP") -}}
{{- $clusterIps = list (get $svcSpec "clusterIP") -}}
{{- end -}}
{{- range $clusterIps -}}
{{- if and . (ne (toString .) "None") -}}
{{- if contains ":" (toString .) -}}
{{- $cidrs = append $cidrs (printf "%s/128" (toString .)) -}}
{{- else -}}
{{- $cidrs = append $cidrs (printf "%s/32" (toString .)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range (get $svcSpec "ports" | default list) -}}
{{- if .port -}}
{{- $ports = append $ports (int .port) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- dict "cidrs" (uniq $cidrs) "ports" (uniq $ports) | toJson -}}
{{- end -}}

{{/*
Kubernetes API egress rule. Never port-only: without known endpoints no rule is emitted (the
gateway/operator then cannot reach the API server), and productionGuard fails the render instead.
*/}}
{{- define "voiceplane.apiServerEgressRule" -}}
{{- $api := include "voiceplane.apiServerEndpoints" . | fromJson -}}
{{- if $api.cidrs -}}
- to:
    {{- range $api.cidrs }}
    - ipBlock:
        cidr: {{ . | quote }}
    {{- end }}
  ports:
    {{- range $api.ports }}
    - protocol: TCP
      port: {{ int . }}
    {{- end }}
{{- else -}}
# No Kubernetes API egress rule: set networkPolicy.apiServerCidrs (endpoints could not be discovered).
{{- end }}
{{- end -}}

{{/*
NetworkPolicy peer: pods of one release component in the release namespace (usable from policies in
other namespaces). Usage: include "voiceplane.releasePeer" (list . "gateway")
*/}}
{{- define "voiceplane.releasePeer" -}}
{{- $ctx := index . 0 -}}
- namespaceSelector:
    matchLabels:
      kubernetes.io/metadata.name: {{ $ctx.Release.Namespace | quote }}
  podSelector:
    matchLabels:
      app.kubernetes.io/instance: {{ $ctx.Release.Name | quote }}
      app.kubernetes.io/component: {{ index . 1 | quote }}
{{- end -}}

{{/* Egress rule to the bundled LiveKit server (signaling + RTC), for participants such as the
SIP bridge, egress and coturn. Empty when LiveKit is not bundled. */}}
{{- define "voiceplane.livekitPeerEgressRule" -}}
{{- if .Values.livekit.enabled }}
- to:
    {{- include "voiceplane.releasePeer" (list . "livekit") | nindent 4 }}
  ports:
    - protocol: TCP
      port: {{ .Values.livekit.service.wsPort }}
    - protocol: TCP
      port: {{ .Values.livekit.service.rtcTcpPort }}
    {{- if gt (int (.Values.livekit.service.rtcUdpPort | default 0)) 0 }}
    - protocol: UDP
      port: {{ .Values.livekit.service.rtcUdpPort }}
    {{- end }}
    - protocol: UDP
      port: {{ .Values.livekit.rtcPortRangeStart }}
      endPort: {{ .Values.livekit.rtcPortRangeEnd }}
{{- end }}
{{- end -}}

{{/*
Single source of truth for the agent isolation NetworkPolicy spec. Rendered as the
voiceplane-agents-isolation NetworkPolicy in the agents namespace and passed verbatim (JSON) to the
gateway, which applies and verifies the same spec in every tenant namespace.
*/}}
{{- define "voiceplane.agentNetworkPolicySpec" -}}
podSelector:
  matchLabels:
    app.kubernetes.io/managed-by: voiceplane-operator
policyTypes:
  - Ingress
  - Egress
ingress:
  # Only the gateway may reach agent pods, and only on the runner port.
  - from:
      {{- include "voiceplane.releasePeer" (list . "gateway") | nindent 6 }}
    ports:
      {{- include "voiceplane.runnerPorts" . | nindent 6 }}
egress:
  # DNS only to the cluster DNS pods.
  {{- include "voiceplane.dnsEgressRule" . | nindent 2 }}
  # Gateway HTTP API (session callbacks).
  - to:
      {{- include "voiceplane.releasePeer" (list . "gateway") | nindent 6 }}
    ports:
      - protocol: TCP
        port: 8000
  {{- if .Values.livekit.enabled }}
  # LiveKit signaling + RTC media.
  - to:
      {{- include "voiceplane.releasePeer" (list . "livekit") | nindent 6 }}
    ports:
      - protocol: TCP
        port: {{ .Values.livekit.service.wsPort }}
      - protocol: TCP
        port: {{ .Values.livekit.service.rtcTcpPort }}
      {{- if gt (int (.Values.livekit.service.rtcUdpPort | default 0)) 0 }}
      - protocol: UDP
        port: {{ .Values.livekit.service.rtcUdpPort }}
      {{- end }}
      - protocol: UDP
        port: {{ .Values.livekit.rtcPortRangeStart }}
        endPort: {{ .Values.livekit.rtcPortRangeEnd }}
  {{- end }}
  {{- if .Values.coturn.enabled }}
  # coturn listener + relay ports.
  - to:
      {{- include "voiceplane.releasePeer" (list . "coturn") | nindent 6 }}
    ports:
      - protocol: UDP
        port: 3478
      - protocol: TCP
        port: 3478
      {{- if .Values.coturn.tls.enabled }}
      - protocol: TCP
        port: {{ .Values.coturn.tls.port | default 5349 }}
      - protocol: UDP
        port: {{ .Values.coturn.tls.port | default 5349 }}
      {{- end }}
      - protocol: UDP
        port: {{ .Values.coturn.minPort }}
        endPort: {{ .Values.coturn.maxPort }}
      {{- if not .Values.coturn.noTcpRelay }}
      - protocol: TCP
        port: {{ .Values.coturn.minPort }}
        endPort: {{ .Values.coturn.maxPort }}
      {{- end }}
  {{- end }}
  {{- if .Values.livekitSip.enabled }}
  # LiveKit SIP signaling + RTP.
  - to:
      {{- include "voiceplane.releasePeer" (list . "livekit-sip") | nindent 6 }}
    ports:
      - protocol: UDP
        port: {{ .Values.livekitSip.sipPort }}
      - protocol: TCP
        port: {{ .Values.livekitSip.sipPort }}
      - protocol: UDP
        port: {{ .Values.livekitSip.rtpPortRangeStart }}
        endPort: {{ .Values.livekitSip.rtpPortRangeEnd }}
  {{- end }}
  {{- if or .Values.gateway.moqRelayUrl .Values.gateway.moqInternalRelayUrl }}
  # In-cluster MOQ relay.
  - to:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: {{ .Release.Namespace | quote }}
        podSelector:
          matchLabels:
            app.kubernetes.io/component: "moq-relay"
    ports:
      {{- range .Values.networkPolicy.moqRelayPorts }}
      - protocol: {{ .protocol | default "TCP" }}
        port: {{ .port }}
        {{- if .endPort }}
        endPort: {{ .endPort }}
        {{- end }}
      {{- end }}
  {{- end }}
  # Public internet (LLM/STT/TTS providers), excluding private, CGNAT, metadata and reserved ranges.
  - to:
      - ipBlock:
          cidr: 0.0.0.0/0
          except:
            {{- include "voiceplane.deniedCidrs" . | nindent 12 }}
  {{- range .Values.networkPolicy.allowedEgressCidrs }}
  - to:
      - ipBlock:
          cidr: {{ . | quote }}
  {{- end }}
{{- end -}}

{{/* IPv4 CIDR -> "first-last" range for coturn peer-ip options (ranges and single IPs pass through). */}}
{{- define "voiceplane.cidrToRange" -}}
{{- $in := toString . -}}
{{- if and (contains "/" $in) (not (contains ":" $in)) -}}
{{- $parts := splitList "/" $in -}}
{{- $o := splitList "." (first $parts) -}}
{{- $prefix := int (last $parts) -}}
{{- $ip := add (mul (int (index $o 0)) 16777216) (mul (int (index $o 1)) 65536) (mul (int (index $o 2)) 256) (int (index $o 3)) -}}
{{- $size := 1 -}}
{{- range until (int (sub 32 $prefix)) -}}
{{- $size = mul $size 2 -}}
{{- end -}}
{{- $start := sub $ip (mod $ip $size) -}}
{{- $end := sub (add $start $size) 1 -}}
{{- printf "%d.%d.%d.%d-%d.%d.%d.%d" (div $start 16777216) (mod (div $start 65536) 256) (mod (div $start 256) 256) (mod $start 256) (div $end 16777216) (mod (div $end 65536) 256) (mod (div $end 256) 256) (mod $end 256) -}}
{{- else -}}
{{- $in -}}
{{- end -}}
{{- end -}}
