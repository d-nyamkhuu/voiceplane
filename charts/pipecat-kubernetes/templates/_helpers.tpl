{{- define "pipecat-k8s.fullname" -}}
{{- printf "%s" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "pipecat-k8s.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: pipecat-kubernetes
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
{{- else -}}
{{- $_ := set $out $key (randAlphaNum 48) -}}
{{- end -}}
{{- end -}}
{{- $_ := set .Values.global "__pipecatSecrets" $out -}}
{{- end -}}
{{- end -}}

{{/* Usage: include "pipecat-k8s.secretValue" (dict "ctx" $ "key" "jwtSecret") */}}
{{- define "pipecat-k8s.secretValue" -}}
{{- include "pipecat-k8s.resolveSecrets" .ctx -}}
{{- index .ctx.Values.global.__pipecatSecrets .key -}}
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

{{- define "pipecat-k8s.image" -}}
{{- $registry := trimSuffix "/" (.registry | default "") -}}
{{- $image := .image -}}
{{- if .digest -}}
{{- $image = printf "%s@%s" $image .digest -}}
{{- end -}}
{{- if $registry -}}
{{- $parts := splitList "/" $image -}}
{{- $first := first $parts -}}
{{- if and (gt (len $parts) 1) (or (contains "." $first) (contains ":" $first) (eq $first "localhost")) -}}
{{- $rest := join "/" (rest $parts) -}}
{{ printf "%s/%s" $registry $rest }}
{{- else -}}
{{ printf "%s/%s" $registry $image }}
{{- end -}}
{{- else -}}
{{ $image }}
{{- end -}}
{{- end -}}

{{/* First-party image: repo@digest when image.digest is set, else repo:tag. Usage: (dict "ctx" $ "image" .Values.gateway.image) */}}
{{- define "pipecat-k8s.firstPartyImage" -}}
{{- $ref := printf "%s:%s" .image.repository (toString .image.tag) -}}
{{- if .image.digest -}}
{{- $ref = printf "%s@%s" .image.repository .image.digest -}}
{{- end -}}
{{- include "pipecat-k8s.image" (dict "registry" .ctx.Values.global.imageRegistry "image" $ref) -}}
{{- end -}}

{{- define "pipecat-k8s.imagePullSecrets" -}}
{{- if .Values.global.imagePullSecrets }}
imagePullSecrets:
{{- range .Values.global.imagePullSecrets }}
  - name: {{ . }}
{{- end }}
{{- end }}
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

{{/* Ranges never reachable from agents/gateway via the public-internet egress rule. */}}
{{- define "pipecat-k8s.deniedCidrs" -}}
- 10.0.0.0/8
- 172.16.0.0/12
- 192.168.0.0/16
- 169.254.0.0/16
- 127.0.0.0/8
- 100.64.0.0/10
- 0.0.0.0/8
- 192.0.0.0/24
- 198.18.0.0/15
- 224.0.0.0/4
- 240.0.0.0/4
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
Kubernetes API egress rule. Explicit networkPolicy.apiServerCidrs win; otherwise the apiserver
endpoints are discovered from the default/kubernetes EndpointSlice at install time. If neither is
available (e.g. helm template), the rule is port-only.
*/}}
{{- define "pipecat-k8s.apiServerEgressRule" -}}
{{- $cidrs := list -}}
{{- range .Values.networkPolicy.apiServerCidrs -}}
{{- $cidrs = append $cidrs . -}}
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
{{- end }}
- {{- if $cidrs }}
  to:
    {{- range (uniq $cidrs) }}
    - ipBlock:
        cidr: {{ . | quote }}
    {{- end }}
  {{- end }}
  ports:
    {{- range (uniq $ports) }}
    - protocol: TCP
      port: {{ . }}
    {{- end }}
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
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: {{ .Release.Namespace | quote }}
        podSelector:
          matchLabels:
            app.kubernetes.io/instance: {{ .Release.Name | quote }}
            app.kubernetes.io/component: "gateway"
    ports:
      {{- include "pipecat-k8s.runnerPorts" . | nindent 6 }}
egress:
  # DNS only to the cluster DNS pods.
  {{- include "pipecat-k8s.dnsEgressRule" . | nindent 2 }}
  # Gateway HTTP API (session callbacks).
  - to:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: {{ .Release.Namespace | quote }}
        podSelector:
          matchLabels:
            app.kubernetes.io/instance: {{ .Release.Name | quote }}
            app.kubernetes.io/component: "gateway"
    ports:
      - protocol: TCP
        port: 8000
  {{- if .Values.livekit.enabled }}
  # LiveKit signaling + RTC media.
  - to:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: {{ .Release.Namespace | quote }}
        podSelector:
          matchLabels:
            app.kubernetes.io/instance: {{ .Release.Name | quote }}
            app.kubernetes.io/component: "livekit"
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
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: {{ .Release.Namespace | quote }}
        podSelector:
          matchLabels:
            app.kubernetes.io/instance: {{ .Release.Name | quote }}
            app.kubernetes.io/component: "coturn"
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
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: {{ .Release.Namespace | quote }}
        podSelector:
          matchLabels:
            app.kubernetes.io/instance: {{ .Release.Name | quote }}
            app.kubernetes.io/component: "livekit-sip"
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
