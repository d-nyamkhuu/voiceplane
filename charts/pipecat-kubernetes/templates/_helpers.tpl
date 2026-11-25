{{- define "pipecat-k8s.fullname" -}}
{{- printf "%s" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "pipecat-k8s.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: pipecat-kubernetes
{{- end -}}

{{/* Labels for a component's resources. Usage: include "pipecat-k8s.componentLabels" (list . "gateway") */}}
{{- define "pipecat-k8s.componentLabels" -}}
{{ include "pipecat-k8s.labels" (index . 0) }}
app.kubernetes.io/component: {{ index . 1 }}
{{- end -}}

{{/* Pod selector for a component. Usage: include "pipecat-k8s.selectorLabels" (list . "gateway") */}}
{{- define "pipecat-k8s.selectorLabels" -}}
app.kubernetes.io/instance: {{ (index . 0).Release.Name }}
app.kubernetes.io/component: {{ index . 1 }}
{{- end -}}

{{/*
Restricted pod securityContext. Usage: include "pipecat-k8s.podSecurityContext" (dict "user" 10001 "group" 10001);
pass an empty dict to keep the image's own non-root user.
*/}}
{{- define "pipecat-k8s.podSecurityContext" -}}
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
{{- define "pipecat-k8s.containerSecurityContext" -}}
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
{{- define "pipecat-k8s.secretName" -}}
{{- if .Values.gateway.existingSecret -}}
{{ .Values.gateway.existingSecret }}
{{- else -}}
{{ include "pipecat-k8s.fullname" . }}-secrets
{{- end -}}
{{- end -}}

{{/* Chart-managed Secret, always rendered: infrastructure credentials (LiveKit, Redis, TURN, proxy). */}}
{{- define "pipecat-k8s.chartSecretName" -}}
{{ include "pipecat-k8s.fullname" . }}-secrets
{{- end -}}

{{- define "pipecat-k8s.gatewaySaName" -}}
{{ include "pipecat-k8s.fullname" . }}-gateway
{{- end -}}

{{- define "pipecat-k8s.operatorSaName" -}}
{{ include "pipecat-k8s.fullname" . }}-operator
{{- end -}}

{{- define "pipecat-k8s.gatewayTenantRole" -}}
{{ include "pipecat-k8s.fullname" . }}-gateway-tenant
{{- end -}}

{{- define "pipecat-k8s.operatorTenantRole" -}}
{{ include "pipecat-k8s.fullname" . }}-operator-tenant
{{- end -}}

{{/*
Known published development credentials. Any credential equal to one of these (or containing
"dev-insecure") is rejected by productionGuard and never reused from an existing Secret.
*/}}
{{- define "pipecat-k8s.isKnownDefault" -}}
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
{{- define "pipecat-k8s.clusterAccess" -}}
{{- if lookup "v1" "Namespace" "" "kube-system" -}}
true
{{- end -}}
{{- end -}}

{{/*
Resolve every chart-owned credential exactly once per render (memoized in .Values.global) so all
templates see the same value. Precedence: explicit value > existing chart Secret (lookup, kept
stable across upgrades unless it is a known default or too short) > randAlphaNum.
*/}}
{{- define "pipecat-k8s.resolveSecrets" -}}
{{- if not (hasKey .Values.global "__pipecatSecrets") -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace (include "pipecat-k8s.chartSecretName" .) -}}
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
{{- else if and $prev (ge (len $prev) (int $minLen)) (not (include "pipecat-k8s.isKnownDefault" $prev)) -}}
{{- $_ := set $out $key $prev -}}
{{- else if eq $key "livekitApiKey" -}}
{{- $_ := set $out $key (printf "%s%s" $prefix (randAlphaNum 16)) -}}
{{- $generated = append $generated $key -}}
{{- else -}}
{{- $_ := set $out $key (randAlphaNum 48) -}}
{{- $generated = append $generated $key -}}
{{- end -}}
{{- end -}}
{{- $_ := set .Values.global "__pipecatSecrets" $out -}}
{{- $_ := set .Values.global "__pipecatGenerated" $generated -}}
{{- end -}}
{{- end -}}

{{/* True when the bundled Redis is used (always password-protected). */}}
{{- define "pipecat-k8s.bundledRedis" -}}
{{- if and .Values.redis.enabled (not .Values.redis.externalUrl) -}}
true
{{- end -}}
{{- end -}}

{{/* True when consumers must send a Redis password (bundled Redis, or external Redis with an explicit password). */}}
{{- define "pipecat-k8s.redisPasswordEnabled" -}}
{{- if or (include "pipecat-k8s.bundledRedis" .) (and .Values.redis.externalUrl .Values.redis.password) -}}
true
{{- end -}}
{{- end -}}

{{/* REDIS_PASSWORD env entry (from the chart Secret). */}}
{{- define "pipecat-k8s.redisPasswordEnv" -}}
{{- if include "pipecat-k8s.redisPasswordEnabled" . }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "pipecat-k8s.chartSecretName" . }}
      key: redisPassword
{{- end }}
{{- end -}}

{{- define "pipecat-k8s.redisUrl" -}}
{{- if .Values.redis.externalUrl -}}
{{ .Values.redis.externalUrl }}
{{- else -}}
redis://:$(REDIS_PASSWORD)@{{ include "pipecat-k8s.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}/0
{{- end -}}
{{- end -}}

{{- define "pipecat-k8s.redisHostPort" -}}
{{- if .Values.redis.externalUrl -}}
{{- .Values.redis.externalUrl | trimPrefix "redis://" | trimPrefix "rediss://" | splitList "/" | first | splitList "@" | last -}}
{{- else -}}
{{ include "pipecat-k8s.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}
{{- end -}}
{{- end -}}

{{/* LIVEKIT_API_KEY / LIVEKIT_API_SECRET env entries (from the chart Secret). */}}
{{- define "pipecat-k8s.livekitKeyEnv" -}}
- name: LIVEKIT_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "pipecat-k8s.chartSecretName" . }}
      key: livekitApiKey
- name: LIVEKIT_API_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "pipecat-k8s.chartSecretName" . }}
      key: livekitApiSecret
{{- end -}}

{{/* "true" when the first path segment of an image reference is a registry host. */}}
{{- define "pipecat-k8s.hasRegistryHost" -}}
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
{{- define "pipecat-k8s.image" -}}
{{- $registry := trimSuffix "/" (.registry | default "") -}}
{{- $image := .image -}}
{{- if .digest -}}
{{- $image = printf "%s@%s" $image .digest -}}
{{- end -}}
{{- if $registry -}}
{{- if include "pipecat-k8s.hasRegistryHost" $image -}}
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
{{- define "pipecat-k8s.firstPartyImage" -}}
{{- $ctx := .ctx -}}
{{- $ref := toString (.ref | default "") -}}
{{- if not $ref -}}
{{- $ref = printf "%s:%s" .image.repository (toString (.image.tag | default $ctx.Chart.AppVersion)) -}}
{{- if .image.digest -}}
{{- $ref = printf "%s@%s" .image.repository .image.digest -}}
{{- end -}}
{{- end -}}
{{- $registry := trimSuffix "/" ($ctx.Values.global.imageRegistry | default "") -}}
{{- if and $registry (not (include "pipecat-k8s.hasRegistryHost" $ref)) -}}
{{- $ref = printf "%s/%s" $registry $ref -}}
{{- end -}}
{{- if .noMirror -}}
{{- $ref -}}
{{- else -}}
{{- include "pipecat-k8s.image" (dict "registry" $ctx.Values.global.mirrorRegistry "image" $ref) -}}
{{- end -}}
{{- end -}}

{{/*
Default runner image handed to the gateway (PIPECAT_DEFAULT_RUNNER_IMAGE). It becomes a tenant
spec.image, which the operator rewrites with global.mirrorRegistry (PIPECAT_DEFAULT_IMAGE_REGISTRY)
itself, so it is passed un-mirrored to avoid a double rewrite.
*/}}
{{- define "pipecat-k8s.runnerImage" -}}
{{- if .Values.gateway.defaultRunnerImage -}}
{{- include "pipecat-k8s.firstPartyImage" (dict "ctx" . "ref" .Values.gateway.defaultRunnerImage "noMirror" true) -}}
{{- else -}}
{{- include "pipecat-k8s.firstPartyImage" (dict "ctx" . "image" .Values.gateway.runnerImage "noMirror" true) -}}
{{- end -}}
{{- end -}}

{{/*
productionGuard image check: prints the problem with a first-party reference, or nothing.
The tag/digest is read from the last path segment only; no tag means "latest".
*/}}
{{- define "pipecat-k8s.imageRefProblem" -}}
{{- $ref := toString . -}}
{{- if not (include "pipecat-k8s.hasRegistryHost" $ref) -}}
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

{{- define "pipecat-k8s.imagePullSecrets" -}}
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
{{- define "pipecat-k8s.gatewayPublicPaths" -}}
[["/v1", "Prefix"], ["/auth", "Prefix"], ["/scim", "Prefix"], ["/ws", "Prefix"], ["/healthz", "Exact"]]
{{- end -}}

{{/* SQLite is used unless an external database URL is configured. */}}
{{- define "pipecat-k8s.gatewayUsesSqlite" -}}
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
{{- define "pipecat-k8s.baseDeniedCidrs" -}}
10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 127.0.0.0/8 100.64.0.0/10 0.0.0.0/8 192.0.0.0/24 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4
{{- end -}}

{{/* Ranges never reachable from agents/gateway via the public-internet egress rule. */}}
{{- define "pipecat-k8s.deniedCidrs" -}}
- {{ splitList " " (include "pipecat-k8s.baseDeniedCidrs" .) | join "\n- " }}
{{- range .Values.networkPolicy.extraDeniedCidrs }}
- {{ . | quote }}
{{- end }}
{{- end -}}

{{/* NetworkPolicy peer for cluster DNS pods. */}}
{{- define "pipecat-k8s.dnsEgressRule" -}}
- to:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: {{ .Values.networkPolicy.dns.namespace | quote }}
      podSelector:
        matchLabels:
          {{- toYaml .Values.networkPolicy.dns.podLabels | nindent 10 }}
  ports:
    - protocol: UDP
      port: 53
    - protocol: TCP
      port: 53
{{- end -}}

{{/* Runner ports the gateway may reach on agent pods. */}}
{{- define "pipecat-k8s.runnerPorts" -}}
- protocol: TCP
  port: {{ .Values.networkPolicy.runnerPort }}
{{- range .Values.networkPolicy.extraRunnerPorts }}
- protocol: TCP
  port: {{ . }}
{{- end }}
{{- end -}}

{{/*
Kubernetes API endpoints for the gateway/operator egress policies, as JSON {"cidrs": [...], "ports": [...]}.
Explicit networkPolicy.apiServerCidrs win; otherwise they are discovered from the default/kubernetes
EndpointSlice at install time. "cidrs" is empty when neither is available (e.g. helm template).
*/}}
{{- define "pipecat-k8s.apiServerEndpoints" -}}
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
{{- end -}}
{{- dict "cidrs" (uniq $cidrs) "ports" (uniq $ports) | toJson -}}
{{- end -}}

{{/*
Kubernetes API egress rule. Never port-only: without known endpoints no rule is emitted (the
gateway/operator then cannot reach the API server), and productionGuard fails the render instead.
*/}}
{{- define "pipecat-k8s.apiServerEgressRule" -}}
{{- $api := include "pipecat-k8s.apiServerEndpoints" . | fromJson -}}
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
other namespaces). Usage: include "pipecat-k8s.releasePeer" (list . "gateway")
*/}}
{{- define "pipecat-k8s.releasePeer" -}}
{{- $ctx := index . 0 -}}
- namespaceSelector:
    matchLabels:
      kubernetes.io/metadata.name: {{ $ctx.Release.Namespace | quote }}
  podSelector:
    matchLabels:
      app.kubernetes.io/instance: {{ $ctx.Release.Name | quote }}
      app.kubernetes.io/component: {{ index . 1 | quote }}
{{- end -}}

{{/*
Single source of truth for the agent isolation NetworkPolicy spec. Rendered as the
pipecat-agents-isolation NetworkPolicy in the agents namespace and passed verbatim (JSON) to the
gateway, which applies and verifies the same spec in every tenant namespace.
*/}}
{{- define "pipecat-k8s.agentNetworkPolicySpec" -}}
podSelector:
  matchLabels:
    app.kubernetes.io/managed-by: pipecat-k8s-operator
policyTypes:
  - Ingress
  - Egress
ingress:
  # Only the gateway may reach agent pods, and only on the runner port.
  - from:
      {{- include "pipecat-k8s.releasePeer" (list . "gateway") | nindent 6 }}
    ports:
      {{- include "pipecat-k8s.runnerPorts" . | nindent 6 }}
egress:
  # DNS only to the cluster DNS pods.
  {{- include "pipecat-k8s.dnsEgressRule" . | nindent 2 }}
  # Gateway HTTP API (session callbacks).
  - to:
      {{- include "pipecat-k8s.releasePeer" (list . "gateway") | nindent 6 }}
    ports:
      - protocol: TCP
        port: 8000
  {{- if .Values.livekit.enabled }}
  # LiveKit signaling + RTC media.
  - to:
      {{- include "pipecat-k8s.releasePeer" (list . "livekit") | nindent 6 }}
    ports:
      - protocol: TCP
        port: {{ .Values.livekit.service.wsPort }}
      - protocol: TCP
        port: {{ .Values.livekit.service.rtcTcpPort }}
      - protocol: UDP
        port: {{ .Values.livekit.rtcPortRangeStart }}
        endPort: {{ .Values.livekit.rtcPortRangeEnd }}
  {{- end }}
  {{- if .Values.coturn.enabled }}
  # coturn listener + relay ports.
  - to:
      {{- include "pipecat-k8s.releasePeer" (list . "coturn") | nindent 6 }}
    ports:
      - protocol: UDP
        port: 3478
      - protocol: TCP
        port: 3478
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
      {{- include "pipecat-k8s.releasePeer" (list . "livekit-sip") | nindent 6 }}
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
            {{- include "pipecat-k8s.deniedCidrs" . | nindent 12 }}
  {{- range .Values.networkPolicy.allowedEgressCidrs }}
  - to:
      - ipBlock:
          cidr: {{ . | quote }}
  {{- end }}
{{- end -}}

{{/* IPv4 CIDR -> "first-last" range for coturn peer-ip options (ranges and single IPs pass through). */}}
{{- define "pipecat-k8s.cidrToRange" -}}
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
