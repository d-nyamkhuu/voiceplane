{{/*
Cross-checks between this chart and the values it passes, unchanged, to the valkey, livekit-server,
egress and postgresql subcharts. Those charts cannot be templated from here, so whatever ties them
to this release (names, ports, credentials) is a literal in their values: verify each one and
fail with the exact value to set.
*/}}
{{- define "voiceplane.validateSubcharts" -}}
{{- include "voiceplane.resolveSecrets" . -}}
{{- $s := .Values.platform.__voiceplaneSecrets -}}
{{- $creds := include "voiceplane.infraCredentials" . | fromJson -}}
{{- $clusterAccess := include "voiceplane.clusterAccess" . -}}
{{- $mirror := trimSuffix "/" (toString (.Values.platform.mirrorRegistry | default "")) -}}

{{- /* ---------- valkey ---------- */ -}}
{{- if include "voiceplane.bundledRedis" . }}
{{- $vk := .Values.valkey -}}
{{- $auth := $vk.auth | default dict -}}
{{- $rc := $creds.redisPassword -}}
{{- if not $auth.enabled }}
{{- fail "valkey.auth.enabled must stay true: the bundled Valkey holds session routing and revocations and is reached by every component with the redis password" }}
{{- end }}
{{- $default := dig "aclUsers" "default" dict $auth -}}
{{- if not $default }}
{{- fail "valkey.auth.aclUsers.default must be defined (permissions \"~* &* +@all\", passwordKey pointing at the Redis password)" }}
{{- end }}
{{- if $default.password }}
{{- fail "valkey.auth.aclUsers.default.password must stay empty: the password comes from valkey.auth.usersExistingSecret (the chart Secret, or redis.existingSecret)" }}
{{- end }}
{{- $wantSecret := ternary $rc.secret (include "voiceplane.valkeyAuthSecret" .) $rc.external -}}
{{- $wantKey := ternary $rc.key "redisPassword" $rc.external -}}
{{- $gotSecret := tpl (toString ($auth.usersExistingSecret | default "")) . -}}
{{- $gotKey := $default.passwordKey | default "default" -}}
{{- if or (ne $gotSecret $wantSecret) (ne $gotKey $wantKey) }}
{{- fail (printf "valkey.auth must read the Redis password the other components use: set valkey.auth.usersExistingSecret=%q and valkey.auth.aclUsers.default.passwordKey=%q (got %q / %q)" $wantSecret $wantKey $gotSecret $gotKey) }}
{{- end }}
{{- if not (dig "persistence" "enabled" false $vk) }}
{{- fail "valkey.persistence.enabled must stay true: Valkey holds logout and account-disable revocations, SAML replay caches and live-call routing, which an emptyDir would drop whenever the pod is replaced" }}
{{- end }}
{{- if and (dig "sentinel" "enabled" false $vk) (not (dig "haproxy" "enabled" false $vk)) }}
{{- fail "valkey.sentinel.enabled requires valkey.haproxy.enabled: the gateway, operator and LiveKit connect to one address (HAProxy routes it to the current master), they do not speak Sentinel" }}
{{- end }}
{{- if dig "tls" "enabled" false $vk }}
{{- fail "valkey.tls.enabled is not supported with the bundled Valkey (the in-cluster clients connect with redis://); use redis.externalUrl=rediss://... for TLS" }}
{{- end }}
{{- if $mirror }}
{{- if ne (trimSuffix "/" (toString (dig "image" "registry" "" $vk))) $mirror }}
{{- fail (printf "platform.mirrorRegistry is set: also set valkey.image.registry=%q (subchart images are not rewritten by this chart)" $mirror) }}
{{- end }}
{{- if and (dig "haproxy" "enabled" false $vk) (ne (trimSuffix "/" (toString (dig "haproxy" "image" "registry" "" $vk))) $mirror) }}
{{- fail (printf "platform.mirrorRegistry is set: also set valkey.haproxy.image.registry=%q (subchart images are not rewritten by this chart)" $mirror) }}
{{- end }}
{{- if and (dig "metrics" "enabled" false $vk) (ne (trimSuffix "/" (toString (dig "metrics" "exporter" "image" "registry" "" $vk))) $mirror) }}
{{- fail (printf "platform.mirrorRegistry is set: also set valkey.metrics.exporter.image.registry=%q (subchart images are not rewritten by this chart)" $mirror) }}
{{- end }}
{{- end }}
{{- end }}

{{- /* ---------- livekit-server ---------- */ -}}
{{- $lks := index .Values "livekit-server" | default dict -}}
{{- $lkCfg := $lks.livekit | default dict -}}
{{- $redisNeeded := false -}}
{{- if include "voiceplane.livekitBundled" . }}
{{- $redisNeeded = or (gt (int ($lks.replicaCount | default 1)) 1) .Values.sip.enabled (eq (include "voiceplane.egressEnabled" .) "true") -}}
{{- $keys := $lks.storeKeysInSecret | default dict -}}
{{- $keysSecret := tpl (toString ($keys.existingSecret | default "")) . -}}
{{- if not $keys.enabled }}
{{- fail "livekit-server.storeKeysInSecret.enabled must stay true, so the API secret stays out of the livekit-server ConfigMap" }}
{{- end }}
{{- if and (ne $keysSecret (include "voiceplane.livekitKeysSecret" .)) (not $creds.livekitApiKey.external) }}
{{- fail (printf "livekit-server.storeKeysInSecret.existingSecret must be %q (the key-file Secret this chart renders from livekit.apiKey/apiSecret); a key file of your own is only for livekit.existingSecret" "{{ .Release.Name }}-livekit-keys") }}
{{- end }}
{{- if and $creds.livekitApiKey.external (eq $keysSecret (include "voiceplane.livekitKeysSecret" .)) (not $clusterAccess) }}
{{- fail (printf "livekit.existingSecret without cluster access (helm template, GitOps): this chart cannot read it to build livekit-server's key file. Pre-create a Secret with key %q holding \"<api key>: <api secret>\" and set livekit-server.storeKeysInSecret.existingSecret to its name" (toString ($lkCfg.key_file | default "keys.yaml"))) }}
{{- end }}
{{- if $lkCfg.keys }}
{{- fail "livekit-server.livekit.keys must stay empty: it would store the API secret in a plain ConfigMap. The key file from livekit.apiKey/apiSecret (or livekit.existingSecret) is mounted instead" }}
{{- end }}
{{- if not $lkCfg.key_file }}
{{- fail "livekit-server.livekit.key_file must name the key file (e.g. keys.yaml)" }}
{{- end }}
{{- $sa := $lks.serviceAccount | default dict -}}
{{- if $sa.create }}
{{- fail "livekit-server.serviceAccount.create must stay false: that chart's ServiceAccount mounts an API token. This chart renders livekit-server.serviceAccount.name with automountServiceAccountToken=false" }}
{{- end }}
{{- if $mirror }}
{{- if not (hasPrefix (printf "%s/" $mirror) (toString (dig "image" "repository" "" $lks))) }}
{{- fail (printf "platform.mirrorRegistry is set: also set livekit-server.image.repository=%q (subchart images are not rewritten by this chart)" (printf "%s/%s" $mirror (dig "image" "repository" "livekit/livekit-server" $lks))) }}
{{- end }}
{{- end }}
{{- /* Webhooks to the gateway. */ -}}
{{- if .Values.livekit.webhookEnabled }}
{{- $wh := $lkCfg.webhook | default dict -}}
{{- $gwSvc := include "voiceplane.name" (list . "gateway") -}}
{{- $want := list -}}
{{- range include "voiceplane.svcHosts" (list . $gwSvc) | fromJsonArray }}
{{- $want = append $want (printf "http://%s:%v/internal/livekit/webhook" . $.Values.gateway.service.port) }}
{{- end }}
{{- $ok := false -}}
{{- range ($wh.urls | default list) }}{{- if has (toString .) $want }}{{- $ok = true -}}{{- end }}{{- end }}
{{- if not $ok }}
{{- fail (printf "livekit.webhookEnabled=true: set livekit-server.livekit.webhook.urls to [%q] (the gateway of this release)" (first $want)) }}
{{- end }}
{{- $wantKey := include "voiceplane.effectiveLivekitApiKey" . -}}
{{- if and $wantKey (ne (toString $wh.api_key) $wantKey) }}
{{- fail (printf "livekit-server.livekit.webhook.api_key must equal the LiveKit API key of this release (%q)" $wantKey) }}
{{- end }}
{{- end }}
{{- /* Redis for multi-node routing, SIP and Egress. */ -}}
{{- if $redisNeeded }}
{{- include "voiceplane.validateLivekitRedis" (list . "livekit-server.livekit.redis" ($lkCfg.redis | default dict)) }}
{{- end }}
{{- end }}

{{- /* ---------- egress ---------- */ -}}
{{- if include "voiceplane.egressEnabled" . }}
{{- $eg := .Values.egress -}}
{{- $cfg := $eg.egress | default dict -}}
{{- if not (include "voiceplane.livekitGatewayEnabled" .) }}
{{- fail "egress.enabled requires a LiveKit server (livekit-server.enabled, or an external LiveKit with livekit.internalUrl and keys)" }}
{{- end }}
{{- $wantKey := include "voiceplane.effectiveLivekitApiKey" . -}}
{{- if and $wantKey (ne (toString $cfg.api_key) $wantKey) }}
{{- fail (printf "egress.egress.api_key must equal the LiveKit API key of this release (%q)" $wantKey) }}
{{- end }}
{{- if $creds.livekitApiSecret.external }}
{{- $ext := lookup "v1" "Secret" .Release.Namespace $creds.livekitApiSecret.secret }}
{{- if and $ext (ne (dig "data" $creds.livekitApiSecret.key "" $ext | b64dec) (toString $cfg.api_secret)) }}
{{- fail (printf "egress.egress.api_secret must equal the API secret in livekit.existingSecret %q key %q" $creds.livekitApiSecret.secret $creds.livekitApiSecret.key) }}
{{- end }}
{{- end }}
{{- if not $creds.livekitApiKey.external }}
{{- if not $cfg.api_secret }}
{{- fail "egress.enabled requires egress.egress.api_secret (>= 32 characters): the egress chart reads it from its ConfigMap, and it becomes livekit.apiSecret for the whole release" }}
{{- end }}
{{- if and .Values.livekit.apiSecret (ne (toString $cfg.api_secret) (toString .Values.livekit.apiSecret)) }}
{{- fail "egress.egress.api_secret must equal livekit.apiSecret" }}
{{- end }}
{{- end }}
{{- $wantWs := list -}}
{{- if .Values.livekit.internalUrl }}
{{- $wantWs = list (toString .Values.livekit.internalUrl) -}}
{{- else if include "voiceplane.livekitBundled" . }}
{{- range include "voiceplane.svcHosts" (list . (include "voiceplane.livekitServerService" .)) | fromJsonArray }}
{{- $wantWs = append $wantWs (printf "ws://%s:%v" . (include "voiceplane.livekitServerServicePort" $)) }}
{{- end }}
{{- end }}
{{- if and $wantWs (not (has (toString $cfg.ws_url) $wantWs)) }}
{{- fail (printf "egress.egress.ws_url must point at this release's LiveKit: set it to %q" (first $wantWs)) }}
{{- end }}
{{- include "voiceplane.validateLivekitRedis" (list . "egress.egress.redis" ($cfg.redis | default dict)) }}
{{- $esa := $eg.serviceAccount | default dict -}}
{{- if $esa.create }}
{{- fail "egress.serviceAccount.create must stay false: that chart's ServiceAccount mounts an API token. This chart renders egress.serviceAccount.name with automountServiceAccountToken=false" }}
{{- end }}
{{- if $mirror }}
{{- if not (hasPrefix (printf "%s/" $mirror) (toString (dig "image" "repository" "" $eg))) }}
{{- fail (printf "platform.mirrorRegistry is set: also set egress.image.repository=%q (subchart images are not rewritten by this chart)" (printf "%s/%s" $mirror (dig "image" "repository" "livekit/egress" $eg))) }}
{{- end }}
{{- end }}
{{- end }}

{{- /* ---------- postgresql ---------- */ -}}
{{- if .Values.postgresql.enabled }}
{{- if or .Values.gateway.databaseUrl .Values.gateway.databaseFromSecret }}
{{- fail "postgresql.enabled=true deploys the gateway's database: leave gateway.databaseUrl and gateway.databaseFromSecret unset (or disable postgresql to use your own)" }}
{{- end }}
{{- if $mirror }}
{{- if ne (trimSuffix "/" (toString (dig "image" "registry" "" .Values.postgresql))) $mirror }}
{{- fail (printf "platform.mirrorRegistry is set: also set postgresql.image.registry=%q (subchart images are not rewritten by this chart)" $mirror) }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
The literal redis block livekit-server / egress need: the address of this release's Redis and the
same password as every other component. Usage: include "voiceplane.validateLivekitRedis" (list . "<path>" <redis dict>)
*/}}
{{- define "voiceplane.validateLivekitRedis" -}}
{{- $ctx := index . 0 -}}
{{- $path := index . 1 -}}
{{- $r := index . 2 -}}
{{- $s := $ctx.Values.platform.__voiceplaneSecrets -}}
{{- $rc := (include "voiceplane.infraCredentials" $ctx | fromJson).redisPassword -}}
{{- $want := list -}}
{{- if $ctx.Values.redis.externalUrl }}
{{- $want = list (include "voiceplane.redisHostPort" $ctx) -}}
{{- else }}
{{- range include "voiceplane.svcHosts" (list $ctx (include "voiceplane.valkeyService" $ctx)) | fromJsonArray }}
{{- $want = append $want (printf "%s:%v" . (include "voiceplane.valkeyPort" $ctx)) }}
{{- end }}
{{- end }}
{{- if not (has (toString $r.address) $want) }}
{{- fail (printf "%s.address must be this release's Redis: set it to %q (needed with livekit-server.replicaCount > 1, SIP or egress)" $path (first $want)) }}
{{- end }}
{{- if include "voiceplane.redisPasswordEnabled" $ctx }}
{{- if not $r.password }}
{{- fail (printf "%s.password is required: that chart stores it in its ConfigMap (plain text) and it must equal the Redis password of this release (it is used as redis.password when that is empty)" $path) }}
{{- end }}
{{- if $rc.external }}
{{- $ext := lookup "v1" "Secret" $ctx.Release.Namespace $rc.secret }}
{{- if and $ext (ne (dig "data" $rc.key "" $ext | b64dec) (toString $r.password)) }}
{{- fail (printf "%s.password must equal the password in %s %q key %q" $path $rc.from $rc.secret $rc.key) }}
{{- end }}
{{- else if ne (toString $r.password) (toString $s.redisPassword) }}
{{- fail (printf "%s.password must equal redis.password and every other redis.password literal (livekit-server.livekit.redis / egress.egress.redis)" $path) }}
{{- end }}
{{- end }}
{{- if $ctx.Values.redis.username }}
{{- if ne (toString $r.username) (toString $ctx.Values.redis.username) }}
{{- fail (printf "%s.username must equal redis.username (%q)" $path (toString $ctx.Values.redis.username)) }}
{{- end }}
{{- end }}
{{- if hasPrefix "rediss://" (toString $ctx.Values.redis.externalUrl) }}
{{- if not $r.use_tls }}
{{- fail (printf "redis.externalUrl uses TLS (rediss://): set %s.use_tls=true" $path) }}
{{- end }}
{{- end }}
{{- end -}}

{{/* The LiveKit API key every component must use: the chart-resolved one, or the one in
livekit.existingSecret (lookup; empty without cluster access, when it cannot be checked). */}}
{{- define "voiceplane.effectiveLivekitApiKey" -}}
{{- include "voiceplane.resolveSecrets" . -}}
{{- $c := (include "voiceplane.infraCredentials" . | fromJson).livekitApiKey -}}
{{- if $c.external -}}
{{- $ext := lookup "v1" "Secret" .Release.Namespace $c.secret -}}
{{- if $ext -}}{{- dig "data" $c.key "" $ext | b64dec -}}{{- end -}}
{{- else -}}
{{- .Values.platform.__voiceplaneSecrets.livekitApiKey -}}
{{- end -}}
{{- end -}}
