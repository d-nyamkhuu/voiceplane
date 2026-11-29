{{/* Resource-name prefix: fullnameOverride, else the release name. */}}
{{- define "voiceplane.fullname" -}}
{{- .Values.fullnameOverride | default .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Name of a component resource: <fullname>-<suffix>, with the prefix truncated so the whole name stays
a valid 63-character DNS label (Services, Pods). Usage: include "voiceplane.name" (list . "gateway")
*/}}
{{- define "voiceplane.name" -}}
{{- $suffix := index . 1 -}}
{{- printf "%s-%s" (include "voiceplane.fullname" (index . 0) | trunc (int (sub 62 (len $suffix))) | trimSuffix "-") $suffix -}}
{{- end -}}

{{/* Name of a cluster-scoped resource: unique per release AND release namespace. */}}
{{- define "voiceplane.clusterName" -}}
{{- $ctx := index . 0 -}}
{{- printf "%s-%s-%s" (include "voiceplane.fullname" $ctx) $ctx.Release.Namespace (index . 1) -}}
{{- end -}}

{{- define "voiceplane.chartLabel" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "voiceplane.labels" -}}
helm.sh/chart: {{ include "voiceplane.chartLabel" . }}
app.kubernetes.io/name: {{ .Values.nameOverride | default .Chart.Name | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: voiceplane
{{- end -}}

{{/*
Pod-level scheduling and metadata knobs shared by every chart-owned workload. Reads, from the
component's values: nodeSelector, tolerations, affinity, topologySpreadConstraints,
priorityClassName. When the component runs more than one replica and sets no
topologySpreadConstraints, a soft spread across nodes is added. Usage:
  include "voiceplane.podScheduling" (dict "ctx" $ "values" .Values.gateway "component" "gateway" "replicas" 2)
*/}}
{{- define "voiceplane.podScheduling" -}}
{{- $v := .values | default dict -}}
{{- /* "zoneSpread" true (gateway) also spreads the pods across zones, still ScheduleAnyway. */ -}}
{{- with $v.priorityClassName }}
priorityClassName: {{ . | quote }}
{{- end }}
{{- with $v.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $v.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $v.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- if $v.topologySpreadConstraints }}
topologySpreadConstraints:
  {{- toYaml $v.topologySpreadConstraints | nindent 2 }}
{{- else if gt (int (.replicas | default 1)) 1 }}
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: ScheduleAnyway
    labelSelector:
      matchLabels:
        {{- include "voiceplane.selectorLabels" (list .ctx .component) | nindent 8 }}
  {{- if .zoneSpread }}
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: ScheduleAnyway
    labelSelector:
      matchLabels:
        {{- include "voiceplane.selectorLabels" (list .ctx .component) | nindent 8 }}
  {{- end }}
{{- end }}
{{- end -}}

{{/* Extra pod labels/annotations of a component (podLabels / podAnnotations values). */}}
{{- define "voiceplane.podLabels" -}}
{{- with (.podLabels | default dict) }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/*
Checksum of exactly the credentials a component consumes, so a change to one component's secret
restarts only that component. Each id is a chart credential (see resolveSecrets/infraCredentials)
or "app:<key>" for a key of the gateway application Secret. Credentials held in a pre-created
Secret (existingSecret) are hashed from a lookup of that Secret, so rotating it rolls the pods on
the next helm upgrade (renders without cluster access hash only its name and key).
Usage: include "voiceplane.secretChecksum" (list . "redisPassword" "app:jwtSecret")
*/}}
{{- define "voiceplane.secretChecksum" -}}
{{- $ctx := index . 0 -}}
{{- include "voiceplane.resolveSecrets" $ctx -}}
{{- $s := $ctx.Values.platform.__voiceplaneSecrets -}}
{{- $creds := include "voiceplane.infraCredentials" $ctx | fromJson -}}
{{- $used := include "voiceplane.infraUsed" $ctx | fromJsonArray -}}
{{- $parts := list -}}
{{- range $id := rest . -}}
{{- if or (hasPrefix "app:" $id) (hasPrefix "ext:" $id) (not (hasKey $creds $id)) (has $id $used) -}}
{{- if hasPrefix "ext:" $id -}}
{{- $ref := splitList "/" (trimPrefix "ext:" $id) -}}
{{- $parts = append $parts (include "voiceplane.externalSecretDigest" (list $ctx (first $ref) (last $ref))) -}}
{{- else if hasPrefix "app:" $id -}}
{{- $key := trimPrefix "app:" $id -}}
{{- if $ctx.Values.gateway.existingSecret -}}
{{- $parts = append $parts (include "voiceplane.externalSecretDigest" (list $ctx $ctx.Values.gateway.existingSecret $key)) -}}
{{- else -}}
{{- $parts = append $parts (printf "%s=%s" $key (include "voiceplane.appSecretValue" (list $ctx $key))) -}}
{{- end -}}
{{- else if hasKey $creds $id -}}
{{- $c := index $creds $id -}}
{{- if $c.external -}}
{{- $parts = append $parts (include "voiceplane.externalSecretDigest" (list $ctx $c.secret $c.key)) -}}
{{- else -}}
{{- $parts = append $parts (printf "%s=%s" $id (index $s $id | default "")) -}}
{{- end -}}
{{- else -}}
{{- $parts = append $parts (printf "%s=%s" $id (index $s $id | default "")) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- join "\n" $parts | sha256sum -}}
{{- end -}}

{{/* "<secret>/<key>=<value hash>" of a pre-created Secret key (name and key only without cluster access). */}}
{{- define "voiceplane.externalSecretDigest" -}}
{{- $ctx := index . 0 -}}
{{- $name := index . 1 -}}
{{- $key := index . 2 -}}
{{- $found := lookup "v1" "Secret" $ctx.Release.Namespace $name -}}
{{- $val := "" -}}
{{- if $found -}}
{{- $val = dig "data" $key "" $found -}}
{{- end -}}
{{- printf "%s/%s=%s" $name $key ($val | sha256sum) -}}
{{- end -}}

{{/* Value of a gateway application key in the chart-managed Secret (used for checksums). */}}
{{- define "voiceplane.appSecretValue" -}}
{{- $ctx := index . 0 -}}
{{- $key := index . 1 -}}
{{- $s := $ctx.Values.platform.__voiceplaneSecrets -}}
{{- $g := $ctx.Values.gateway -}}
{{- $direct := dict
  "telephonyAuthSecret" $g.telephonyAuthSecret
  "oauth2ClientSecret" $g.auth.oauth2.clientSecret
  "scimBearerToken" $g.auth.scim.bearerToken
  "dailyApiKey" $g.dailyApiKey
  "publicApiKeys" $g.publicApiKeys
  "privateApiKeys" $g.privateApiKeys
  "databaseUrl" $g.databaseUrl -}}
{{- if hasKey $direct $key -}}
{{- index $direct $key | default "" | toString -}}
{{- else -}}
{{- index $s $key | default "" | toString -}}
{{- end -}}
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
{{ include "voiceplane.name" (list . "secrets") }}
{{- end -}}
{{- end -}}

{{/* Chart-managed Secret, always rendered: the credentials no component Secret supplies. */}}
{{- define "voiceplane.chartSecretName" -}}
{{ include "voiceplane.name" (list . "secrets") }}
{{- end -}}

{{- define "voiceplane.gatewaySaName" -}}
{{ include "voiceplane.name" (list . "gateway") }}
{{- end -}}

{{- define "voiceplane.operatorSaName" -}}
{{ include "voiceplane.name" (list . "operator") }}
{{- end -}}

{{- define "voiceplane.gatewayTenantRole" -}}
{{ include "voiceplane.clusterName" (list . "gateway-tenant") }}
{{- end -}}

{{- define "voiceplane.operatorTenantRole" -}}
{{ include "voiceplane.clusterName" (list . "operator-tenant") }}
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
Resolve every chart-owned credential exactly once per render (memoized in .Values.platform) so all
templates see the same value. Precedence: explicit value > existing chart Secret (lookup, kept
stable across upgrades unless it is a known default or too short) > randAlphaNum.
*/}}
{{- define "voiceplane.resolveSecrets" -}}
{{- if not (hasKey .Values.platform "__voiceplaneSecrets") -}}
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
  (list "redisPassword" (include "voiceplane.redisPasswordValue" .) 32 "")
  (list "livekitApiKey" (include "voiceplane.livekitApiKeyValue" .) 3 "API")
  (list "livekitApiSecret" (include "voiceplane.livekitApiSecretValue" .) 32 "")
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
{{- $_ := set .Values.platform "__voiceplaneSecrets" $out -}}
{{- $_ := set .Values.platform "__voiceplaneGenerated" $generated -}}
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

{{/* True when the bundled Valkey subchart is the Redis (validate.yaml refuses it with externalUrl). */}}
{{- define "voiceplane.bundledRedis" -}}
{{- if and .Values.valkey.enabled (not .Values.redis.externalUrl) -}}
true
{{- end -}}
{{- end -}}

{{/* Values of a subchart (empty dict when absent). Usage: include "voiceplane.sub" (list . "livekit-server") | fromJson */}}
{{- define "voiceplane.sub" -}}
{{- index (index . 0).Values (index . 1) | default dict | toJson -}}
{{- end -}}

{{/* Fullname a standard "helm create" chart gives itself (fullnameOverride, "release contains
chart name", else <release>-<name>). Usage: include "voiceplane.subFullname" (list . "valkey") */}}
{{- define "voiceplane.subFullname" -}}
{{- $ctx := index . 0 -}}
{{- $chart := index . 1 -}}
{{- $v := include "voiceplane.sub" (list $ctx $chart) | fromJson -}}
{{- if $v.fullnameOverride -}}
{{- $v.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := $v.nameOverride | default $chart -}}
{{- if contains $name $ctx.Release.Name -}}
{{- $ctx.Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" $ctx.Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* app.kubernetes.io/name a subchart gives its pods (nameOverride, else the chart name). */}}
{{- define "voiceplane.subName" -}}
{{- $v := include "voiceplane.sub" . | fromJson -}}
{{- $v.nameOverride | default (index . 1) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Valkey Service clients use: the HAProxy front end when enabled, else the primary Service. */}}
{{- define "voiceplane.valkeyService" -}}
{{- $full := include "voiceplane.subFullname" (list . "valkey") -}}
{{- if dig "haproxy" "enabled" false .Values.valkey -}}
{{- /* valkey.fullnameWithSuffix: <fullname truncated to 62 - len("haproxy")>-haproxy */ -}}
{{- printf "%s-haproxy" ($full | trunc 55 | trimSuffix "-") -}}
{{- else -}}
{{- $full -}}
{{- end -}}
{{- end -}}

{{- define "voiceplane.valkeyPort" -}}
{{- if dig "haproxy" "enabled" false .Values.valkey -}}
{{- dig "haproxy" "service" "port" 6379 .Values.valkey -}}
{{- else -}}
{{- dig "service" "port" 6379 .Values.valkey -}}
{{- end -}}
{{- end -}}

{{/* Valkey client-facing port on the pods (HAProxy's containerPort when enabled, else Valkey's). */}}
{{- define "voiceplane.valkeyPodPort" -}}
{{- include "voiceplane.valkeyPort" . -}}
{{- end -}}

{{/* NetworkPolicyPort list for client traffic to Valkey pods (Valkey port, plus HAProxy's when HAProxy is enabled). */}}
{{- define "voiceplane.valkeyPodPortList" -}}
{{- $ports := list (int (dig "service" "port" 6379 .Values.valkey)) -}}
{{- if dig "haproxy" "enabled" false .Values.valkey -}}
{{- $ports = append $ports (int (dig "haproxy" "service" "port" 6379 .Values.valkey)) -}}
{{- end -}}
{{- range uniq $ports }}
- protocol: TCP
  port: {{ . }}
{{- end }}
{{- end -}}

{{/* podSelector body matching the Valkey server, Sentinel and HAProxy pods of this release. */}}
{{- define "voiceplane.valkeyPodSelector" -}}
{{- $n := include "voiceplane.subName" (list . "valkey") -}}
matchLabels:
  app.kubernetes.io/instance: {{ .Release.Name | quote }}
matchExpressions:
  - key: app.kubernetes.io/name
    operator: In
    values:
      - {{ $n | quote }}
      - {{ printf "%s-sentinel" ($n | trunc 54 | trimSuffix "-") | quote }}
      - {{ printf "%s-haproxy" ($n | trunc 55 | trimSuffix "-") | quote }}
{{- end -}}

{{/* LiveKit server (subchart) Service name and port, and its pods' labels. */}}
{{- define "voiceplane.livekitServerService" -}}
{{- include "voiceplane.subFullname" (list . "livekit-server") -}}
{{- end -}}

{{- define "voiceplane.livekitServerServicePort" -}}
{{- dig "loadBalancer" "servicePort" 80 (index .Values "livekit-server") -}}
{{- end -}}

{{/* LiveKit ports from the livekit-server values, as JSON {ws, tcp, udp, rangeStart, rangeEnd}. */}}
{{- define "voiceplane.livekitPorts" -}}
{{- $lk := dig "livekit" dict (index .Values "livekit-server") -}}
{{- $rtc := $lk.rtc | default dict -}}
{{- dict "ws" (int ($lk.port | default 7880)) "tcp" (int ($rtc.tcp_port | default 0)) "udp" (int ($rtc.udp_port | default 0)) "rangeStart" (int ($rtc.port_range_start | default 50000)) "rangeEnd" (int ($rtc.port_range_end | default 60000)) | toJson -}}
{{- end -}}

{{- define "voiceplane.livekitPodSelector" -}}
matchLabels:
  app.kubernetes.io/instance: {{ .Release.Name | quote }}
  app.kubernetes.io/name: {{ include "voiceplane.subName" (list . "livekit-server") | quote }}
{{- end -}}

{{- define "voiceplane.egressPodSelector" -}}
matchLabels:
  app.kubernetes.io/instance: {{ .Release.Name | quote }}
  app.kubernetes.io/name: {{ include "voiceplane.subName" (list . "egress") | quote }}
{{- end -}}

{{/* PostgreSQL subchart: names, Secret and keys as charts/postgresql computes them. */}}
{{- define "voiceplane.pgService" -}}
{{- $v := .Values.postgresql -}}
{{- if $v.fullnameOverride -}}
{{- $v.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := $v.nameOverride | default "postgresql" -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "voiceplane.pgUser" -}}
{{- dig "auth" "username" "" .Values.postgresql | default "postgres" -}}
{{- end -}}

{{- define "voiceplane.pgDatabase" -}}
{{- dig "auth" "database" "" .Values.postgresql | default "postgres" -}}
{{- end -}}

{{- define "voiceplane.pgPort" -}}
{{- dig "primary" "service" "ports" "postgresql" 5432 .Values.postgresql -}}
{{- end -}}

{{- define "voiceplane.pgSecretName" -}}
{{- $ext := dig "auth" "existingSecret" "" .Values.postgresql -}}
{{- if $ext -}}{{- tpl $ext . -}}{{- else -}}{{- include "voiceplane.pgService" . -}}{{- end -}}
{{- end -}}

{{- define "voiceplane.pgPasswordKey" -}}
{{- $ext := dig "auth" "existingSecret" "" .Values.postgresql -}}
{{- $user := dig "auth" "username" "" .Values.postgresql -}}
{{- $admin := ternary (dig "auth" "secretKeys" "adminPasswordKey" "postgres-password" .Values.postgresql) "postgres-password" (ne $ext "") -}}
{{- if or (not $user) (eq $user "postgres") -}}
{{- $admin -}}
{{- else if $ext -}}
{{- dig "auth" "secretKeys" "userPasswordKey" "password" .Values.postgresql -}}
{{- else -}}
password
{{- end -}}
{{- end -}}

{{- define "voiceplane.pgPodSelector" -}}
matchLabels:
  app.kubernetes.io/instance: {{ .Release.Name | quote }}
  app.kubernetes.io/name: {{ .Values.postgresql.nameOverride | default "postgresql" | quote }}
  app.kubernetes.io/component: primary
{{- end -}}

{{/*
Explicit Redis password: redis.password, else the literal the livekit-server / egress subcharts
need (validate.yaml requires them to agree). Empty = generated (bundled Valkey).
*/}}
{{- define "voiceplane.redisPasswordValue" -}}
{{- $lk := "" -}}
{{- $eg := "" -}}
{{- if dig "enabled" false (index .Values "livekit-server") -}}
{{- $lk = dig "livekit" "redis" "password" "" (index .Values "livekit-server") | toString -}}
{{- end -}}
{{- if dig "enabled" false .Values.egress -}}
{{- $eg = dig "egress" "redis" "password" "" .Values.egress | toString -}}
{{- end -}}
{{- .Values.redis.password | default $lk | default $eg | toString -}}
{{- end -}}

{{/* Explicit LiveKit API key: livekit.apiKey, else the livekit-server webhook / egress literal. */}}
{{- define "voiceplane.livekitApiKeyValue" -}}
{{- $lk := "" -}}
{{- $eg := "" -}}
{{- if dig "enabled" false (index .Values "livekit-server") -}}
{{- $lk = dig "livekit" "webhook" "api_key" "" (index .Values "livekit-server") | toString -}}
{{- end -}}
{{- if dig "enabled" false .Values.egress -}}
{{- $eg = dig "egress" "api_key" "" .Values.egress | toString -}}
{{- end -}}
{{- .Values.livekit.apiKey | default $lk | default $eg | toString -}}
{{- end -}}

{{/* Explicit LiveKit API secret: livekit.apiSecret, else egress.egress.api_secret (egress enabled). */}}
{{- define "voiceplane.livekitApiSecretValue" -}}
{{- $eg := "" -}}
{{- if dig "enabled" false .Values.egress -}}
{{- $eg = dig "egress" "api_secret" "" .Values.egress | toString -}}
{{- end -}}
{{- .Values.livekit.apiSecret | default $eg | toString -}}
{{- end -}}

{{/* JSON list of the DNS names a Service of the release namespace answers to (short to FQDN). */}}
{{- define "voiceplane.svcHosts" -}}
{{- $ctx := index . 0 -}}
{{- $svc := index . 1 -}}
{{- $ns := $ctx.Release.Namespace -}}
{{- list $svc (printf "%s.%s" $svc $ns) (printf "%s.%s.svc" $svc $ns) (printf "%s.%s.svc.cluster.local" $svc $ns) | toJson -}}
{{- end -}}

{{/* True when consumers must send a Redis password: always for the bundled Redis; for an external
Redis when a password is given (redis.password, the livekit-server / egress literal) or
redis.existingSecret is set. */}}
{{- define "voiceplane.redisPasswordEnabled" -}}
{{- if or (include "voiceplane.bundledRedis" .) (and .Values.redis.externalUrl (or (include "voiceplane.redisPasswordValue" .) .Values.redis.existingSecret)) -}}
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
redis://{{ include "voiceplane.valkeyService" . }}.{{ .Release.Namespace }}.svc.cluster.local:{{ include "voiceplane.valkeyPort" . }}/0
{{- end -}}
{{- end -}}

{{/* host:port of the Redis server (port 6379 when the external URL names none). */}}
{{- define "voiceplane.redisHostPort" -}}
{{- if .Values.redis.externalUrl -}}
{{- $authority := .Values.redis.externalUrl | trimPrefix "redis://" | trimPrefix "rediss://" | splitList "/" | first | splitList "?" | first -}}
{{- $hasPort := ternary (contains "]:" $authority) (contains ":" $authority) (hasPrefix "[" $authority) -}}
{{- if $hasPort -}}{{ $authority }}{{- else -}}{{ $authority }}:6379{{- end -}}
{{- else -}}
{{ include "voiceplane.valkeyService" . }}.{{ .Release.Namespace }}.svc.cluster.local:{{ include "voiceplane.valkeyPort" . }}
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
{{- else if include "voiceplane.livekitBundled" . -}}
ws://{{ include "voiceplane.livekitServerService" . }}.{{ .Release.Namespace }}.svc.cluster.local:{{ include "voiceplane.livekitServerServicePort" . }}
{{- else -}}
{{ .Values.livekit.clientUrl }}
{{- end -}}
{{- end -}}

{{/* True when the gateway uses LiveKit: the bundled server, or an external one whose keys are given
as values (livekit.apiKey/apiSecret) or through livekit.existingSecret. */}}
{{- define "voiceplane.livekitGatewayEnabled" -}}
{{- if or (include "voiceplane.livekitBundled" .) (and .Values.livekit.apiKey .Values.livekit.apiSecret) .Values.livekit.existingSecret -}}
true
{{- end -}}
{{- end -}}

{{/* True when the livekit-server subchart is deployed. */}}
{{- define "voiceplane.livekitBundled" -}}
{{- if dig "enabled" false (index .Values "livekit-server") -}}
true
{{- end -}}
{{- end -}}

{{/* True when the egress subchart is deployed. */}}
{{- define "voiceplane.egressEnabled" -}}
{{- if dig "enabled" false .Values.egress -}}
true
{{- end -}}
{{- end -}}

{{/* True when something consumes the LiveKit API key/secret (gateway, SIP or Egress). */}}
{{- define "voiceplane.livekitKeysUsed" -}}
{{- if or (include "voiceplane.livekitGatewayEnabled" .) .Values.sip.enabled (include "voiceplane.egressEnabled" .) .Values.livekit.apiSecret -}}
true
{{- end -}}
{{- end -}}

{{/* True when the gateway stores recordings in GCS through Workload Identity / ADC (no key file). */}}
{{- define "voiceplane.gatewayUsesGkeMetadata" -}}
{{- if and (eq (.Values.gateway.recordingStorage.backend | default "filesystem") "gcs") (not (dig "gcs" "existingSecret" "" .Values.gateway.recordingStorage)) -}}
true
{{- end -}}
{{- end -}}

{{/* True when LiveKit Egress uploads to GCS through GKE Workload Identity / ADC (no static credentials). */}}
{{- define "voiceplane.egressUsesGkeMetadata" -}}
{{- if include "voiceplane.egressEnabled" . -}}
{{- $cfg := .Values.egress.egress | default dict -}}
{{- $gcp := (dig "storage" "gcp" nil $cfg) | default (dig "gcp" nil $cfg) -}}
{{- $hasGcpBucket := and (kindIs "map" $gcp) (ne (toString ($gcp.bucket | default "")) "") -}}
{{- $hasGcpStaticCreds := and (kindIs "map" $gcp) (or (ne (toString ($gcp.credentials_json | default "")) "") (ne (toString ($gcp.credentials | default "")) "")) -}}
{{- $hasGkeSaAnnotation := ne (toString (dig "serviceAccount" "annotations" "iam.gke.io/gcp-service-account" "" .Values.egress)) "" -}}
{{- if and (or $hasGcpBucket $hasGkeSaAnnotation) (not $hasGcpStaticCreds) -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{/* GKE Workload Identity metadata server egress rules (exact ports per GKE NetworkPolicy guidance). */}}
{{- define "voiceplane.gkeMetadataEgressRules" -}}
- to:
    - ipBlock:
        cidr: 169.254.169.252/32
  ports:
    - protocol: TCP
      port: 987
    - protocol: TCP
      port: 988
- to:
    - ipBlock:
        cidr: 169.254.169.254/32
  ports:
    - protocol: TCP
      port: 80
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
Mirror rewrite (platform.mirrorRegistry): replace the registry host of a qualified reference, or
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
SIP bridge ports read from the sip.sip pass-through config, as JSON:
{"sip": announced SIP port, "listen": port the container binds (sip_port_listen, else sip_port),
"rtpStart"/"rtpEnd": the rtp_port range, "health"/"metrics": 0 when disabled}.
Usage: $p := include "voiceplane.sipPorts" . | fromJson  (numbers come back as float64: use int)
*/}}
{{- define "voiceplane.sipPorts" -}}
{{- $c := .Values.sip.sip | default dict -}}
{{- $sip := int ($c.sip_port | default 5060) -}}
{{- $listen := int ($c.sip_port_listen | default $sip) -}}
{{- $rtp := toString ($c.rtp_port | default "10000-20000") -}}
{{- if not (regexMatch "^[0-9]+(-[0-9]+)?$" $rtp) -}}
{{- fail (printf "sip.sip.rtp_port must be a port range like \"10000-10100\" (got %q)" $rtp) -}}
{{- end -}}
{{- $parts := splitList "-" $rtp -}}
{{- $start := int (first $parts) -}}
{{- $end := int (last $parts) -}}
{{- if or (lt $start 1) (gt $end 65535) (gt $start $end) -}}
{{- fail (printf "sip.sip.rtp_port %q is not a valid port range" $rtp) -}}
{{- end -}}
{{- toJson (dict "sip" $sip "listen" $listen "rtpStart" $start "rtpEnd" $end "health" (int ($c.health_port | default 0)) "metrics" (int ($c.prometheus_port | default 0))) -}}
{{- end -}}

{{/*
Third-party image of a bundled component (coturn, SIP) from its image.repository / image.tag /
image.digest values: "repository:tag", or "repository:tag@digest" when a digest pins it, then
rewritten by platform.mirrorRegistry. The tag is required (there is no appVersion to fall back on).
Usage: include "voiceplane.componentImage" (dict "ctx" $ "key" "coturn")
*/}}
{{- define "voiceplane.componentImage" -}}
{{- $image := index .ctx.Values .key "image" -}}
{{- if kindIs "string" $image -}}
{{- fail (printf "%s.image is now a map like the official charts use: set %s.image.repository and %s.image.tag (and %s.image.digest instead of %s.imageDigest)" .key .key .key .key .key) -}}
{{- end -}}
{{- if or (not $image.repository) (eq (toString $image.tag) "") -}}
{{- fail (printf "%s.image.repository and %s.image.tag are required" .key .key) -}}
{{- end -}}
{{- include "voiceplane.image" (dict "registry" .ctx.Values.platform.mirrorRegistry "image" (printf "%s:%s" $image.repository (toString $image.tag)) "digest" $image.digest) -}}
{{- end -}}

{{/*
First-party image (gateway, operator, dashboard, default runner). Usage:
  (dict "ctx" $ "image" .Values.gateway.image)   repository + tag (empty = Chart.appVersion) / digest
  (dict "ctx" $ "ref" "registry/repo:tag")        a complete reference
Already-qualified references are used verbatim; unqualified ones get platform.imageRegistry.
platform.mirrorRegistry, when set, rewrites the result like every other image (unless noMirror).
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
{{- $registry := trimSuffix "/" ($ctx.Values.platform.imageRegistry | default "") -}}
{{- if and $registry (not (include "voiceplane.hasRegistryHost" $ref)) -}}
{{- $ref = printf "%s/%s" $registry $ref -}}
{{- end -}}
{{- if .noMirror -}}
{{- $ref -}}
{{- else -}}
{{- include "voiceplane.image" (dict "registry" $ctx.Values.platform.mirrorRegistry "image" $ref) -}}
{{- end -}}
{{- end -}}

{{/*
Default runner image handed to the gateway (VOICEPLANE_DEFAULT_RUNNER_IMAGE). It becomes a tenant
spec.image, which the operator rewrites with platform.mirrorRegistry (VOICEPLANE_DEFAULT_IMAGE_REGISTRY)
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

{{/* Deduplicated Secret names from global.imagePullSecrets (supports string or {name: ...} entries), as JSON array. */}}
{{- define "voiceplane.imagePullSecretNames" -}}
{{- $names := list -}}
{{- range (.Values.global.imagePullSecrets | default list) -}}
{{- $name := . -}}
{{- if kindIs "map" . -}}{{- $name = .name -}}{{- end -}}
{{- if $name -}}{{- $names = append $names (toString $name) -}}{{- end -}}
{{- end -}}
{{- uniq $names | toJson -}}
{{- end -}}

{{- define "voiceplane.imagePullSecrets" -}}
{{- $names := include "voiceplane.imagePullSecretNames" . | fromJsonArray -}}
{{- if $names }}
imagePullSecrets:
{{- range $names }}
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
{{- if .Values.postgresql.enabled -}}
{{- else if or .Values.gateway.databaseFromSecret .Values.gateway.databaseUrl -}}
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
    {{- range .Values.networkPolicy.dns.extraPodLabels }}
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: {{ $.Values.networkPolicy.dns.namespace | quote }}
      podSelector:
        matchLabels:
          {{- toYaml . | nindent 10 }}
    {{- end }}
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
    {{- include "voiceplane.componentPodSelector" . | nindent 4 }}
{{- end -}}

{{/*
podSelector body for a component of this release. Chart-owned pods are selected by component;
subchart pods (which carry only name + instance) by their chart's name label:
redis -> valkey, livekit -> livekit-server, livekit-egress -> egress, postgresql -> postgresql.
Usage: include "voiceplane.componentPodSelector" (list . "gateway")
*/}}
{{- define "voiceplane.componentPodSelector" -}}
{{- $ctx := index . 0 -}}
{{- $c := index . 1 -}}
{{- if eq $c "redis" -}}
{{- include "voiceplane.valkeyPodSelector" $ctx -}}
{{- else if eq $c "livekit" -}}
{{- include "voiceplane.livekitPodSelector" $ctx -}}
{{- else if eq $c "livekit-egress" -}}
{{- include "voiceplane.egressPodSelector" $ctx -}}
{{- else if eq $c "postgresql" -}}
{{- include "voiceplane.pgPodSelector" $ctx -}}
{{- else -}}
matchLabels:
  app.kubernetes.io/instance: {{ $ctx.Release.Name | quote }}
  app.kubernetes.io/component: {{ $c | quote }}
{{- end -}}
{{- end -}}

{{/* LiveKit signaling + RTC ports (NetworkPolicyPort list) from the livekit-server values. */}}
{{- define "voiceplane.livekitPortList" -}}
{{- $p := include "voiceplane.livekitPorts" . | fromJson -}}
- protocol: TCP
  port: {{ $p.ws }}
{{- if gt (int $p.tcp) 0 }}
- protocol: TCP
  port: {{ $p.tcp }}
{{- end }}
{{- if gt (int $p.udp) 0 }}
- protocol: UDP
  port: {{ $p.udp }}
{{- end }}
- protocol: UDP
  port: {{ $p.rangeStart }}
  endPort: {{ $p.rangeEnd }}
{{- end -}}

{{/* Egress rule to the bundled LiveKit server (signaling + RTC), for participants such as the
SIP bridge, egress and coturn. Empty when LiveKit is not bundled. */}}
{{- define "voiceplane.livekitPeerEgressRule" -}}
{{- if include "voiceplane.livekitBundled" . }}
- to:
    {{- include "voiceplane.releasePeer" (list . "livekit") | nindent 4 }}
    {{- with include "voiceplane.hostNetworkPeers" (list $ "livekit") }}{{ . | nindent 4 }}{{- end }}
  ports:
    {{- include "voiceplane.livekitPortList" . | nindent 4 }}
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
  {{- if include "voiceplane.livekitBundled" . }}
  # LiveKit signaling + RTC media.
  - to:
      {{- include "voiceplane.releasePeer" (list . "livekit") | nindent 6 }}
      {{- with include "voiceplane.hostNetworkPeers" (list $ "livekit") }}{{ . | nindent 6 }}{{- end }}
    ports:
      {{- include "voiceplane.livekitPortList" . | nindent 6 }}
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
  {{- if .Values.sip.enabled }}
  {{- $sp := include "voiceplane.sipPorts" . | fromJson }}
  # LiveKit SIP signaling + RTP.
  - to:
      {{- include "voiceplane.releasePeer" (list . "livekit-sip") | nindent 6 }}
      {{- with include "voiceplane.hostNetworkPeers" (list $ "livekit-sip") }}{{ . | nindent 6 }}{{- end }}
    ports:
      - protocol: UDP
        port: {{ int $sp.listen }}
      - protocol: TCP
        port: {{ int $sp.listen }}
      - protocol: UDP
        port: {{ int $sp.rtpStart }}
        endPort: {{ int $sp.rtpEnd }}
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

{{/*
Pod template metadata of a chart-owned workload: component labels plus podLabels, the checksum of
the credentials it consumes plus podAnnotations. Usage:
  include "voiceplane.podMetadata" (dict "ctx" $ "component" "gateway" "values" .Values.gateway
    "secrets" (list "proxySharedSecret" "app:jwtSecret") "extraAnnotations" (dict "checksum/config" "..."))
*/}}
{{- define "voiceplane.podMetadata" -}}
{{- $v := .values | default dict -}}
{{- $ctx := .ctx -}}
labels:
  {{- /* No helm.sh/chart or app.kubernetes.io/version: a chart bump alone must not restart
  pods (SIP and coturn would drop their live calls). The selector labels are a subset. */}}
  app.kubernetes.io/name: {{ $ctx.Values.nameOverride | default $ctx.Chart.Name | trunc 63 | trimSuffix "-" }}
  app.kubernetes.io/managed-by: {{ $ctx.Release.Service }}
  app.kubernetes.io/instance: {{ $ctx.Release.Name }}
  app.kubernetes.io/part-of: voiceplane
  app.kubernetes.io/component: {{ .component }}
  {{- with $v.podLabels }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
annotations:
  {{- if .secrets }}
  checksum/secrets: {{ include "voiceplane.secretChecksum" (concat (list .ctx) .secrets) }}
  {{- end }}
  {{- range $k, $val := (.extraAnnotations | default dict) }}
  {{ $k }}: {{ $val | quote }}
  {{- end }}
  {{- with $v.podAnnotations }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
{{- end -}}

{{/* Components on the host network that networkPolicy.hostNetworkCidrs covers (livekit-sip,
livekit-server), comma-separated; empty when none. Their traffic comes from, and is addressed to,
the node, which the label-based policies do not match. */}}
{{- define "voiceplane.hostNetworkComponents" -}}
{{- $c := list -}}
{{- if and .Values.sip.enabled .Values.sip.podHostNetwork -}}{{- $c = append $c "livekit-sip" -}}{{- end -}}
{{- if and (include "voiceplane.livekitBundled" .) (dig "podHostNetwork" false (index .Values "livekit-server")) -}}{{- $c = append $c "livekit-server" -}}{{- end -}}
{{- join ", " $c -}}
{{- end -}}

{{/* NetworkPolicyPeer ipBlocks (networkPolicy.hostNetworkCidrs) standing in for a host-network
component ("livekit" or "livekit-sip") next to its pod selector, so rules keep their own ports.
Empty while the component runs in the pod network. Usage: include "voiceplane.hostNetworkPeers" (list . "livekit") */}}
{{- define "voiceplane.hostNetworkPeers" -}}
{{- $ctx := index . 0 -}}
{{- $c := index . 1 -}}
{{- $on := "" -}}
{{- if and (eq $c "livekit") (include "voiceplane.livekitBundled" $ctx) (dig "podHostNetwork" false (index $ctx.Values "livekit-server")) -}}{{- $on = "true" -}}{{- end -}}
{{- if and (eq $c "livekit-sip") $ctx.Values.sip.enabled $ctx.Values.sip.podHostNetwork -}}{{- $on = "true" -}}{{- end -}}
{{- if $on -}}
{{- range $ctx.Values.networkPolicy.hostNetworkCidrs }}
- ipBlock:
    cidr: {{ . | quote }}
{{- end }}
{{- end -}}
{{- end -}}

{{/* "true" when the operator discovers node addresses for host-network components
(networkPolicy.hostNetworkDiscovery.enabled with sip or livekit-server on the host network).
Not tied to networkPolicy.enabled: the gateway isolates tenant agents either way, so the tenant
policy is needed either way. */}}
{{- define "voiceplane.hostNetworkDiscovery" -}}
{{- if and (dig "hostNetworkDiscovery" "enabled" true .Values.networkPolicy) (include "voiceplane.hostNetworkComponents" .) -}}true{{- end -}}
{{- end -}}

{{/* "true" when the operator also keeps the release-namespace node-address policies: only next
to the chart's own policies (networkPolicy.enabled). Without them those pods are not isolated,
and an operator policy would isolate them. */}}
{{- define "voiceplane.hostNetworkReleaseDiscovery" -}}
{{- if and .Values.networkPolicy.enabled (include "voiceplane.hostNetworkDiscovery" .) -}}true{{- end -}}
{{- end -}}

{{/* Name of the operator-owned node-address policy in the agents and tenant namespaces (fixed:
the gateway, not Helm, creates tenant namespaces). Keep in sync with HOST_NETWORK_TENANT_POLICY. */}}
{{- define "voiceplane.hostNetworkTenantPolicyName" -}}voiceplane-agents-host-network{{- end -}}

{{/* Names of every operator-owned node-address policy the release namespace may hold, as a JSON
list (RBAC resourceNames, admission policy, cleanup). */}}
{{- define "voiceplane.hostNetworkReleasePolicyNames" -}}
{{- $n := list -}}
{{- range list "gateway" "valkey" "livekit-sip" "livekit-egress" "coturn" -}}
{{- $n = append $n (include "voiceplane.name" (list $ (printf "host-network-%s" .))) -}}
{{- end -}}
{{- toJson $n -}}
{{- end -}}

{{/*
Rule skeletons of the operator-owned node-address policies (VOICEPLANE_HOST_NETWORK_POLICIES_JSON):
who may reach a host-network LiveKit/SIP, or be reached by it, and on which ports. The operator
adds the discovered node addresses as each rule's only peers and applies one policy per entry in
the release namespace ("release") and one in every tenant namespace ("tenant"). These are extra
policies (NetworkPolicies add up): the Helm and gateway policies are never edited. Same ports as
the hostNetworkPeers call sites. No "release" entries without networkPolicy.enabled; empty ({})
when discovery is off.
*/}}
{{- define "voiceplane.hostNetworkPolicySkeletons" -}}
{{- if include "voiceplane.hostNetworkDiscovery" . -}}
{{- $lk := and (include "voiceplane.livekitBundled" .) (dig "podHostNetwork" false (index .Values "livekit-server")) -}}
{{- $sip := and .Values.sip.enabled .Values.sip.podHostNetwork -}}
{{- $sp := include "voiceplane.sipPorts" . | fromJson -}}
{{- if include "voiceplane.hostNetworkReleaseDiscovery" . }}
release:
  - name: {{ include "voiceplane.name" (list . "host-network-gateway") }}
    podSelector:
      matchLabels:
        {{- include "voiceplane.selectorLabels" (list . "gateway") | nindent 8 }}
    {{- if $lk }}
    # LiveKit server webhooks.
    ingress:
      - ports:
          - protocol: TCP
            port: 8000
    {{- end }}
    egress:
      {{- if $lk }}
      - ports:
          - protocol: TCP
            port: {{ (include "voiceplane.livekitPorts" . | fromJson).ws }}
      {{- end }}
      {{- if $sip }}
      - ports:
          - protocol: UDP
            port: {{ int $sp.listen }}
          - protocol: TCP
            port: {{ int $sp.listen }}
      {{- end }}
  {{- if include "voiceplane.bundledRedis" . }}
  - name: {{ include "voiceplane.name" (list . "host-network-valkey") }}
    podSelector:
      {{- include "voiceplane.valkeyPodSelector" . | nindent 6 }}
    ingress:
      - ports:
          {{- include "voiceplane.valkeyPodPortList" . | nindent 10 }}
  {{- end }}
  {{- if $lk }}
  {{- if and .Values.sip.enabled (not .Values.sip.podHostNetwork) }}
  - name: {{ include "voiceplane.name" (list . "host-network-livekit-sip") }}
    podSelector:
      matchLabels:
        {{- include "voiceplane.selectorLabels" (list . "livekit-sip") | nindent 8 }}
    egress:
      - ports:
          {{- include "voiceplane.livekitPortList" . | nindent 10 }}
  {{- end }}
  {{- if include "voiceplane.egressEnabled" . }}
  - name: {{ include "voiceplane.name" (list . "host-network-livekit-egress") }}
    podSelector:
      {{- include "voiceplane.egressPodSelector" . | nindent 6 }}
    egress:
      - ports:
          {{- include "voiceplane.livekitPortList" . | nindent 10 }}
  {{- end }}
  {{- if and .Values.coturn.enabled .Values.coturn.allowClusterPeers (not .Values.coturn.hostNetwork) }}
  # Only when coturn may relay to in-cluster peers at all (coturn.allowClusterPeers).
  - name: {{ include "voiceplane.name" (list . "host-network-coturn") }}
    podSelector:
      matchLabels:
        {{- include "voiceplane.selectorLabels" (list . "coturn") | nindent 8 }}
    egress:
      - ports:
          {{- include "voiceplane.livekitPortList" . | nindent 10 }}
  {{- end }}
  {{- end }}
{{- end }}
tenant:
  name: {{ include "voiceplane.hostNetworkTenantPolicyName" . }}
  podSelector:
    matchLabels:
      app.kubernetes.io/managed-by: voiceplane-operator
  egress:
    {{- if $lk }}
    # LiveKit signaling + RTC media.
    - ports:
        {{- include "voiceplane.livekitPortList" . | nindent 8 }}
    {{- end }}
    {{- if $sip }}
    # LiveKit SIP signaling + RTP.
    - ports:
        - protocol: UDP
          port: {{ int $sp.listen }}
        - protocol: TCP
          port: {{ int $sp.listen }}
        - protocol: UDP
          port: {{ int $sp.rtpStart }}
          endPort: {{ int $sp.rtpEnd }}
    {{- end }}
{{- else -}}
{}
{{- end -}}
{{- end -}}

{{/* Egress rule to the Redis the release uses: the bundled Valkey pods, or nothing (an external
Redis is reached through the *AllowedEgressCidrs lists). */}}
{{- define "voiceplane.redisEgressRule" -}}
{{- if include "voiceplane.bundledRedis" . }}
- to:
    - podSelector:
        {{- include "voiceplane.valkeyPodSelector" . | nindent 8 }}
  ports:
    {{- include "voiceplane.valkeyPodPortList" . | nindent 4 }}
{{- end }}
{{- end -}}

{{/* Name of the livekit-server key-file Secret this chart renders. */}}
{{- define "voiceplane.livekitKeysSecret" -}}
{{- printf "%s-livekit-keys" .Release.Name -}}
{{- end -}}

{{/* Secret the bundled Valkey reads its password from (only that key: Valkey mounts all of it). */}}
{{- define "voiceplane.valkeyAuthSecret" -}}
{{- printf "%s-valkey-auth" .Release.Name -}}
{{- end -}}

{{/* Bytes of a Kubernetes memory quantity (plain bytes, k/M/G/T or Ki/Mi/Gi/Ti); 0 when unparsable. */}}
{{- define "voiceplane.memoryBytes" -}}
{{- $q := toString . | trim -}}
{{- $units := dict "Ki" 1024 "Mi" 1048576 "Gi" 1073741824 "Ti" 1099511627776 "k" 1000 "K" 1000 "M" 1000000 "G" 1000000000 "T" 1000000000000 -}}
{{- $m := regexFindAll "^([0-9]+)([KMGT]i|[kKMGT])?$" $q 1 -}}
{{- if $m -}}
{{- $num := regexReplaceAll "[^0-9]" $q "" | int64 -}}
{{- $suffix := regexReplaceAll "^[0-9]+" $q "" -}}
{{- if $suffix -}}{{- mul $num (index $units $suffix) -}}{{- else -}}{{- $num -}}{{- end -}}
{{- else -}}
0
{{- end -}}
{{- end -}}

{{/*
Valkey memory settings, included from valkey.extraConfig (rendered by the valkey subchart through
tpl, so "." is the subchart's context): maxmemory at 75% of resources.limits.memory, leaving room
for the AOF rewrite fork's copy-on-write pages, and noeviction, so a full Valkey refuses writes
instead of being OOM-killed or evicting claim/owner/revocation keys. Without a memory limit only
the policy is set.
*/}}
{{- define "voiceplane.valkeyMemoryConfig" -}}
{{- $limits := (.Values.resources | default dict).limits | default dict -}}
{{- $limit := int64 (include "voiceplane.memoryBytes" ($limits.memory | default "")) -}}
{{- if gt $limit 0 -}}
maxmemory {{ div (mul $limit 3) 4 }}
{{ end -}}
maxmemory-policy noeviction
{{- end -}}

{{/* Gateway replicas for sizing (PDB, spread, drain, pools): 1 with SQLite, the HPA maximum with autoscaling. */}}
{{- define "voiceplane.gatewayMaxReplicas" -}}
{{- if include "voiceplane.gatewayUsesSqlite" . -}}
1
{{- else if .Values.gateway.autoscaling.enabled -}}
{{- max (int .Values.gateway.autoscaling.maxReplicas) (int .Values.gateway.replicas) -}}
{{- else -}}
{{- int .Values.gateway.replicas -}}
{{- end -}}
{{- end -}}

{{/* "true" when the gateway may run more than one pod (replicas > 1 or autoscaling, never SQLite). */}}
{{- define "voiceplane.gatewayMulti" -}}
{{- if and (not (include "voiceplane.gatewayUsesSqlite" .)) (or .Values.gateway.autoscaling.enabled (gt (int .Values.gateway.replicas) 1)) -}}
true
{{- end -}}
{{- end -}}

{{/* VOICEPLANE_SHUTDOWN_DRAIN_SECONDS: the grace period minus 15 s for the final shutdown, at least 5. */}}
{{- define "voiceplane.gatewayDrainSeconds" -}}
{{- max 5 (sub (int .Values.gateway.terminationGracePeriodSeconds) 15) -}}
{{- end -}}

{{/*
The gateway's database connection env (VOICEPLANE_DATABASE_URL and, for the bundled PostgreSQL,
VOICEPLANE_DATABASE_PASSWORD), as a YAML list. Shared by the gateway Deployment and the
pre-upgrade migrations Job. Pass either the root context `.` or `(dict "ctx" . "secretName" "...")`
to override the chart-managed Secret name (used by the pre-upgrade hook Secret).
*/}}
{{- define "voiceplane.gatewayDatabaseEnv" -}}
{{- $ctx := . -}}
{{- $secretOverride := "" -}}
{{- if hasKey . "ctx" -}}
{{- $ctx = .ctx -}}
{{- $secretOverride = .secretName | default "" -}}
{{- end -}}
- name: VOICEPLANE_DATABASE_URL
  {{- if $ctx.Values.postgresql.enabled }}
  # Bundled PostgreSQL (postgresql subchart); the password comes separately below.
  value: {{ printf "postgresql+asyncpg://%s@%s.%s.svc.cluster.local:%v/%s" (include "voiceplane.pgUser" $ctx) (include "voiceplane.pgService" $ctx) $ctx.Release.Namespace (include "voiceplane.pgPort" $ctx) (include "voiceplane.pgDatabase" $ctx) | quote }}
- name: VOICEPLANE_DATABASE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $secretOverride | default (include "voiceplane.pgSecretName" $ctx) }}
      key: {{ include "voiceplane.pgPasswordKey" $ctx }}
  {{- else if $ctx.Values.gateway.databaseFromSecret }}
  valueFrom:
    secretKeyRef:
      name: {{ include "voiceplane.secretName" $ctx }}
      key: databaseUrl
  {{- else if $ctx.Values.gateway.databaseUrl }}
  valueFrom:
    secretKeyRef:
      name: {{ $secretOverride | default (include "voiceplane.chartSecretName" $ctx) }}
      key: databaseUrl
  {{- else }}
  value: "sqlite+aiosqlite:////data/voiceplane.db"
  {{- end }}
{{- end -}}

{{/*
Credential payload for the pre-upgrade migrations hook Secret, as JSON {"key": ..., "value": ...},
or "{}" when the migrations Job should read an external Secret directly (gateway.databaseFromSecret
or postgresql.auth.existingSecret) or no chart-managed value is available offline.
*/}}
{{- define "voiceplane.gatewayMigrationsHookSecretData" -}}
{{- if .Values.postgresql.enabled -}}
{{- $pgAuth := .Values.postgresql.auth | default dict -}}
{{- if not $pgAuth.existingSecret -}}
{{- $pgKey := include "voiceplane.pgPasswordKey" . -}}
{{- $pgUser := dig "username" "" $pgAuth | toString -}}
{{- $val := ternary ($pgAuth.postgresPassword | default "" | toString) ($pgAuth.password | default "" | toString) (or (not $pgUser) (eq $pgUser "postgres")) -}}
{{- if not $val -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace (include "voiceplane.pgService" .) -}}
{{- if $existing -}}{{- $val = dig "data" $pgKey "" $existing | b64dec -}}{{- end -}}
{{- end -}}
{{- if $val -}}
{{- dict "key" $pgKey "value" $val | toJson -}}
{{- else -}}
{}
{{- end -}}
{{- else -}}
{}
{{- end -}}
{{- else if and (not .Values.gateway.databaseFromSecret) .Values.gateway.databaseUrl -}}
{{- dict "key" "databaseUrl" "value" (toString .Values.gateway.databaseUrl) | toJson -}}
{{- else -}}
{}
{{- end -}}
{{- end -}}

{{/*
"true" when the pre-upgrade migrations Job should run: .Release.IsUpgrade is true (helm upgrade,
or helm template --is-upgrade), gateway.migrationsJob.enabled is true, an external or bundled
PostgreSQL is configured, and (when cluster access is available) the target database/Secret already
exists: the bundled PostgreSQL StatefulSet, or the databaseUrl key in gateway.existingSecret when
gateway.databaseFromSecret is true. Standard helm template (without --is-upgrade, e.g. Argo CD or
Flux) leaves .Release.IsUpgrade false so the Job is omitted and the gateway migrates at startup.
*/}}
{{- define "voiceplane.gatewayMigrationsJob" -}}
{{- if and .Release.IsUpgrade .Values.gateway.migrationsJob.enabled (not (include "voiceplane.gatewayUsesSqlite" .)) -}}
{{- $ok := true -}}
{{- if include "voiceplane.clusterAccess" . -}}
{{- if .Values.postgresql.enabled -}}
{{- $ok = not (empty (lookup "apps/v1" "StatefulSet" .Release.Namespace (include "voiceplane.pgService" .))) -}}
{{- else if .Values.gateway.databaseFromSecret -}}
{{- $sec := lookup "v1" "Secret" .Release.Namespace (include "voiceplane.secretName" .) -}}
{{- $ok = hasKey (dig "data" dict $sec) "databaseUrl" -}}
{{- end -}}
{{- end -}}
{{- if $ok -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Digests of the credentials the bundled servers read only at start-up (Valkey: the Redis password;
livekit-server: the API key file), as JSON {component: digest}. Chart-managed credentials are
hashed from their resolved value, pre-created Secrets from a lookup (so a rotation there shows up
too). templates/subchart-values/.../server-credential-annotations.yaml puts them on those servers'
pods so they roll with the credential; the "<release>-server-credentials" ConfigMap keeps them for
NOTES, which compares the previous one to say which servers this upgrade restarts.
*/}}
{{- define "voiceplane.serverCredentialDigests" -}}
{{- include "voiceplane.resolveSecrets" . -}}
{{- $s := .Values.platform.__voiceplaneSecrets -}}
{{- $creds := include "voiceplane.infraCredentials" . | fromJson -}}
{{- $out := dict -}}
{{- $ids := dict -}}
{{- if include "voiceplane.bundledRedis" . -}}{{- $_ := set $ids "valkey" (list "redisPassword") -}}{{- end -}}
{{- if include "voiceplane.livekitBundled" . -}}{{- $_ := set $ids "livekit-server" (list "livekitApiKey" "livekitApiSecret") -}}{{- end -}}
{{- range $component, $list := $ids -}}
{{- $parts := list -}}
{{- range $id := $list -}}
{{- $c := index $creds $id -}}
{{- if $c.external -}}
{{- $parts = append $parts (include "voiceplane.externalSecretDigest" (list $ $c.secret $c.key)) -}}
{{- else -}}
{{- $parts = append $parts (index $s $id | default "" | toString | sha256sum) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $out $component (join "," $parts | sha256sum | trunc 16) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
The bundled servers whose start-up credentials changed since the previous release (lookup of
"<release>-server-credentials"), comma-separated. Empty on a first install and without cluster
access.
*/}}
{{- define "voiceplane.rotatedServers" -}}
{{- $prev := lookup "v1" "ConfigMap" .Release.Namespace (include "voiceplane.name" (list . "server-credentials")) -}}
{{- $old := dig "data" dict $prev -}}
{{- $new := include "voiceplane.serverCredentialDigests" . | fromJson -}}
{{- $out := list -}}
{{- range $component, $digest := $new -}}
{{- if and (hasKey $old $component) (ne (index $old $component) $digest) -}}
{{- $out = append $out $component -}}
{{- end -}}
{{- end -}}
{{- join "," $out -}}
{{- end -}}
