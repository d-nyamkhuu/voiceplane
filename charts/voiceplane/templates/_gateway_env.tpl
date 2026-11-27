{{/*
The gateway's environment, as a YAML list. templates/gateway.yaml moves every plain value into the
"<release>-gateway-env" ConfigMap (envFrom) and keeps Secret references inline.
*/}}
{{- define "voiceplane.gatewayEnv" -}}
{{- $sqlite := include "voiceplane.gatewayUsesSqlite" . -}}
{{- $chartSecret := include "voiceplane.chartSecretName" . -}}
{{- $appSecret := include "voiceplane.secretName" . -}}
{{- $turnUrls := .Values.gateway.turn.urls -}}
{{- $internalTurnUrls := .Values.gateway.turn.internalUrls -}}
{{- if and .Values.coturn.enabled (not $internalTurnUrls) -}}
{{- $internalTurnUrls = list (printf "turn:%s.%s.svc.cluster.local:%v?transport=udp" (include "voiceplane.name" (list . "coturn")) .Release.Namespace (.Values.coturn.service.port | default 3478)) -}}
{{- end }}
            {{- include "voiceplane.redisClientEnv" (list . "VOICEPLANE_") | nindent 12 }}
            - name: VOICEPLANE_AGENTS_NAMESPACE
              value: {{ .Values.platform.agentsNamespace | quote }}
            - name: POD_NAMESPACE
              valueFrom:
                fieldRef:
                  fieldPath: metadata.namespace
            {{- range $e := list
                (list "VOICEPLANE_CONTROL_PLANE_NAMESPACE" .Release.Namespace)
                (list "VOICEPLANE_GATEWAY_SERVICE_ACCOUNT" (include "voiceplane.gatewaySaName" .))
                (list "VOICEPLANE_OPERATOR_SERVICE_ACCOUNT" (include "voiceplane.operatorSaName" .))
                (list "VOICEPLANE_GATEWAY_TENANT_CLUSTERROLE" (include "voiceplane.gatewayTenantRole" .))
                (list "VOICEPLANE_OPERATOR_TENANT_CLUSTERROLE" (include "voiceplane.operatorTenantRole" .))
                (list "VOICEPLANE_TENANT_RESOURCE_QUOTA_JSON" (.Values.tenantDefaults.resourceQuota.hard | toJson))
                (list "VOICEPLANE_TENANT_LIMIT_RANGE_JSON" (.Values.tenantDefaults.limitRange.limits | toJson))
                (list "VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON" (include "voiceplane.agentNetworkPolicySpec" . | fromYaml | toJson))
                (list "VOICEPLANE_ALLOW_INSECURE_DEFAULTS" .Values.platform.allowInsecureDefaults)
            }}
            - name: {{ index $e 0 }}
              value: {{ index $e 1 | quote }}
            {{- end }}
            - name: VOICEPLANE_DATABASE_URL
              {{- if .Values.postgresql.enabled }}
              # Bundled PostgreSQL (postgresql subchart); the password comes separately below.
              value: {{ printf "postgresql+asyncpg://%s@%s.%s.svc.cluster.local:%v/%s" (include "voiceplane.pgUser" .) (include "voiceplane.pgService" .) .Release.Namespace (include "voiceplane.pgPort" .) (include "voiceplane.pgDatabase" .) | quote }}
            - name: VOICEPLANE_DATABASE_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: {{ include "voiceplane.pgSecretName" . }}
                  key: {{ include "voiceplane.pgPasswordKey" . }}
              {{- else if .Values.gateway.databaseFromSecret }}
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: databaseUrl
              {{- else if .Values.gateway.databaseUrl }}
              valueFrom:
                secretKeyRef:
                  name: {{ $chartSecret }}
                  key: databaseUrl
              {{- else }}
              value: "sqlite+aiosqlite:////data/voiceplane.db"
              {{- end }}
            - name: VOICEPLANE_GATEWAY_PUBLIC_URL
              value: {{ .Values.gateway.publicUrl | quote }}
            - name: VOICEPLANE_CORS_ORIGINS
              value: {{ .Values.gateway.corsOrigins | quote }}
            - name: VOICEPLANE_TRUSTED_PROXIES
              value: {{ .Values.gateway.trustedProxies | quote }}
            - name: VOICEPLANE_PROXY_SHARED_SECRET
              valueFrom:
                secretKeyRef:
                  {{- include "voiceplane.infraKeyRef" (list . "proxySharedSecret") | nindent 18 }}
            - name: VOICEPLANE_ALLOWED_INTERNAL_HOSTS
              value: {{ .Values.gateway.allowedInternalHosts | quote }}
            - name: VOICEPLANE_GATEWAY_INTERNAL_URL
              value: "http://{{ include "voiceplane.name" (list . "gateway") }}.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.gateway.service.port }}"
            - name: VOICEPLANE_METRICS_PORT
              value: {{ .Values.gateway.metricsPort | quote }}
            - name: VOICEPLANE_PUBLIC_API_KEYS
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: publicApiKeys
                  optional: true
            - name: VOICEPLANE_PRIVATE_API_KEYS
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: privateApiKeys
                  optional: true
            - name: VOICEPLANE_STATIC_KEY_NAMESPACES
              value: {{ .Values.gateway.staticKeyNamespaces | quote }}
            - name: VOICEPLANE_SESSION_TOKEN_SECRET
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: sessionTokenSecret
            - name: VOICEPLANE_INTERNAL_AUTH_SECRET
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: internalAuthSecret
            - name: VOICEPLANE_TELEPHONY_AUTH_SECRET
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: telephonyAuthSecret
                  optional: true
            - name: VOICEPLANE_RATE_LIMIT_LOGIN_RPM
              value: {{ .Values.gateway.rateLimitLoginRpm | quote }}
            - name: VOICEPLANE_RATE_LIMIT_START_RPM
              value: {{ .Values.gateway.rateLimitStartRpm | quote }}
            - name: VOICEPLANE_AUTH_MODE
              value: {{ .Values.gateway.auth.mode | quote }}
            - name: VOICEPLANE_JWT_SECRET
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: jwtSecret
            - name: VOICEPLANE_COOKIE_SECURE
              value: {{ .Values.gateway.auth.cookieSecure | quote }}
            - name: VOICEPLANE_LOCAL_AUTH_ENABLED
              value: {{ .Values.gateway.auth.localEnabled | quote }}
            - name: VOICEPLANE_ADMIN_EMAIL
              value: {{ .Values.gateway.auth.adminEmail | quote }}
            {{- if .Values.gateway.auth.localEnabled }}
            - name: VOICEPLANE_ADMIN_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: adminPassword
            {{- end }}
            {{- range $e := list
                (list "VOICEPLANE_ADMIN_NAME" .Values.gateway.auth.adminName)
                (list "VOICEPLANE_OAUTH2_ENABLED" .Values.gateway.auth.oauth2.enabled)
                (list "VOICEPLANE_OAUTH2_PROVIDER_NAME" .Values.gateway.auth.oauth2.providerName)
                (list "VOICEPLANE_OAUTH2_ISSUER_URL" .Values.gateway.auth.oauth2.issuerUrl)
                (list "VOICEPLANE_OAUTH2_AUTHORIZE_URL" .Values.gateway.auth.oauth2.authorizeUrl)
                (list "VOICEPLANE_OAUTH2_TOKEN_URL" .Values.gateway.auth.oauth2.tokenUrl)
                (list "VOICEPLANE_OAUTH2_USERINFO_URL" .Values.gateway.auth.oauth2.userinfoUrl)
                (list "VOICEPLANE_OAUTH2_CLIENT_ID" .Values.gateway.auth.oauth2.clientId)
            }}
            - name: {{ index $e 0 }}
              value: {{ index $e 1 | quote }}
            {{- end }}
            - name: VOICEPLANE_OAUTH2_CLIENT_SECRET
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: oauth2ClientSecret
                  optional: true
            {{- range $e := list
                (list "VOICEPLANE_OAUTH2_REDIRECT_URI" .Values.gateway.auth.oauth2.redirectUri)
                (list "VOICEPLANE_OAUTH2_SCOPES" .Values.gateway.auth.oauth2.scopes)
                (list "VOICEPLANE_OAUTH2_ALLOWED_DOMAINS" .Values.gateway.auth.oauth2.allowedDomains)
                (list "VOICEPLANE_OAUTH2_DEFAULT_ROLE" .Values.gateway.auth.oauth2.defaultRole)
                (list "VOICEPLANE_OAUTH2_ADMIN_EMAILS" .Values.gateway.auth.oauth2.adminEmails)
                (list "VOICEPLANE_OAUTH2_ALLOW_OPEN_REGISTRATION" .Values.gateway.auth.oauth2.allowOpenRegistration)
                (list "VOICEPLANE_OAUTH2_GROUPS_CLAIM" .Values.gateway.auth.oauth2.groupsClaim)
                (list "VOICEPLANE_OAUTH2_GROUP_ROLE_MAP_JSON" .Values.gateway.auth.oauth2.groupRoleMapJson)
                (list "VOICEPLANE_OAUTH2_GROUP_NAMESPACE_MAP_JSON" .Values.gateway.auth.oauth2.groupNamespaceMapJson)
                (list "VOICEPLANE_SAML_ENABLED" .Values.gateway.auth.saml.enabled)
                (list "VOICEPLANE_SAML_PROVIDER_NAME" .Values.gateway.auth.saml.providerName)
                (list "VOICEPLANE_SAML_SP_ENTITY_ID" .Values.gateway.auth.saml.spEntityId)
                (list "VOICEPLANE_SAML_ACS_URL" .Values.gateway.auth.saml.acsUrl)
                (list "VOICEPLANE_SAML_IDP_ENTITY_ID" .Values.gateway.auth.saml.idpEntityId)
                (list "VOICEPLANE_SAML_IDP_SSO_URL" .Values.gateway.auth.saml.idpSsoUrl)
                (list "VOICEPLANE_SAML_IDP_X509_CERT" .Values.gateway.auth.saml.idpX509Cert)
                (list "VOICEPLANE_SAML_ATTRIBUTE_EMAIL" .Values.gateway.auth.saml.attributeEmail)
                (list "VOICEPLANE_SAML_ATTRIBUTE_NAME" .Values.gateway.auth.saml.attributeName)
                (list "VOICEPLANE_SAML_ATTRIBUTE_GROUPS" .Values.gateway.auth.saml.attributeGroups)
                (list "VOICEPLANE_SAML_ALLOWED_DOMAINS" .Values.gateway.auth.saml.allowedDomains)
                (list "VOICEPLANE_SAML_DEFAULT_ROLE" .Values.gateway.auth.saml.defaultRole)
                (list "VOICEPLANE_SAML_ADMIN_EMAILS" .Values.gateway.auth.saml.adminEmails)
                (list "VOICEPLANE_SAML_ALLOW_OPEN_REGISTRATION" .Values.gateway.auth.saml.allowOpenRegistration)
                (list "VOICEPLANE_SAML_GROUP_ROLE_MAP_JSON" .Values.gateway.auth.saml.groupRoleMapJson)
                (list "VOICEPLANE_SAML_GROUP_NAMESPACE_MAP_JSON" .Values.gateway.auth.saml.groupNamespaceMapJson)
                (list "VOICEPLANE_SAML_CLOCK_SKEW_SECONDS" .Values.gateway.auth.saml.clockSkewSeconds)
                (list "VOICEPLANE_SCIM_ENABLED" .Values.gateway.auth.scim.enabled)
            }}
            - name: {{ index $e 0 }}
              value: {{ index $e 1 | quote }}
            {{- end }}
            - name: VOICEPLANE_SCIM_BEARER_TOKEN
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: scimBearerToken
                  optional: true
            - name: VOICEPLANE_SCIM_DEFAULT_ROLE
              value: {{ .Values.gateway.auth.scim.defaultRole | quote }}
            - name: VOICEPLANE_SCIM_DEFAULT_NAMESPACE
              value: {{ .Values.gateway.auth.scim.defaultNamespace | quote }}
            {{- $livekitGatewayEnabled := eq (include "voiceplane.livekitGatewayEnabled" .) "true" }}
            - name: VOICEPLANE_LIVEKIT_ENABLED
              value: {{ $livekitGatewayEnabled | quote }}
            {{- if include "voiceplane.egressEnabled" . }}
            - name: VOICEPLANE_LIVEKIT_EGRESS_ENABLED
              value: "true"
            {{- end }}
            - name: VOICEPLANE_LIVEKIT_URL
              value: {{ .Values.livekit.clientUrl | quote }}
            - name: VOICEPLANE_LIVEKIT_INTERNAL_URL
              value: {{ include "voiceplane.livekitInternalUrl" . | quote }}
            - name: VOICEPLANE_LIVEKIT_API_KEY
              valueFrom:
                secretKeyRef:
                  {{- include "voiceplane.infraKeyRef" (list . "livekitApiKey") | nindent 18 }}
                  {{- if not $livekitGatewayEnabled }}
                  optional: true
                  {{- end }}
            - name: VOICEPLANE_LIVEKIT_API_SECRET
              valueFrom:
                secretKeyRef:
                  {{- include "voiceplane.infraKeyRef" (list . "livekitApiSecret") | nindent 18 }}
                  {{- if not $livekitGatewayEnabled }}
                  optional: true
                  {{- end }}
            - name: VOICEPLANE_DAILY_API_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ $appSecret }}
                  key: dailyApiKey
                  optional: true
            - name: VOICEPLANE_DAILY_API_URL
              value: {{ .Values.gateway.dailyApiUrl | default "https://api.daily.co/v1" | quote }}
            - name: VOICEPLANE_ICE_SERVERS_JSON
              value: {{ .Values.gateway.iceServersJson | quote }}
            {{- if .Values.gateway.internalIceServersJson }}
            - name: VOICEPLANE_INTERNAL_ICE_SERVERS_JSON
              value: {{ .Values.gateway.internalIceServersJson | quote }}
            {{- end }}
            {{- if .Values.gateway.iceCredentialsUrl }}
            - name: VOICEPLANE_ICE_CREDENTIALS_URL
              value: {{ .Values.gateway.iceCredentialsUrl | quote }}
            {{- end }}
            {{- if .Values.coturn.enabled }}
            - name: VOICEPLANE_TURN_SHARED_SECRET
              valueFrom:
                secretKeyRef:
                  {{- include "voiceplane.infraKeyRef" (list . "turnSharedSecret") | nindent 18 }}
            {{- end }}
            - name: VOICEPLANE_TURN_URLS
              value: {{ join "," $turnUrls | quote }}
            - name: VOICEPLANE_INTERNAL_TURN_URLS
              value: {{ join "," $internalTurnUrls | quote }}
            - name: VOICEPLANE_TURN_CREDENTIAL_TTL_SECONDS
              value: {{ .Values.gateway.turn.credentialTtlSeconds | quote }}
            {{- if .Values.gateway.sipDefaultDomain }}
            - name: VOICEPLANE_SIP_DEFAULT_DOMAIN
              value: {{ .Values.gateway.sipDefaultDomain | quote }}
            {{- end }}
            - name: VOICEPLANE_SIP_DEFAULT_USER
              value: {{ .Values.gateway.sipDefaultUser | default "voiceplane" | quote }}
            - name: VOICEPLANE_SIP_DEFAULT_TRANSPORT
              value: {{ .Values.gateway.sipDefaultTransport | default "udp" | quote }}
            {{- if .Values.gateway.moqRelayUrl }}
            - name: VOICEPLANE_MOQ_RELAY_URL
              value: {{ .Values.gateway.moqRelayUrl | quote }}
            {{- end }}
            {{- if .Values.gateway.moqInternalRelayUrl }}
            - name: VOICEPLANE_MOQ_INTERNAL_RELAY_URL
              value: {{ .Values.gateway.moqInternalRelayUrl | quote }}
            {{- end }}
            - name: VOICEPLANE_MOQ_VERIFY_SSL
              value: {{ .Values.gateway.moqVerifySsl | quote }}
            - name: VOICEPLANE_DEFAULT_RUNNER_IMAGE
              value: {{ include "voiceplane.runnerImage" . | quote }}
            {{- if .Values.gateway.extraProviders }}
            - name: VOICEPLANE_EXTRA_PROVIDERS_JSON
              value: {{ .Values.gateway.extraProviders | toJson | quote }}
            {{- end }}
            - name: VOICEPLANE_RECORDING_STORAGE_BACKEND
              value: {{ .Values.gateway.recordingStorage.backend | default "filesystem" | quote }}
            {{- if .Values.gateway.recordingStorage.dir }}
            - name: VOICEPLANE_RECORDING_STORAGE_DIR
              value: {{ .Values.gateway.recordingStorage.dir | quote }}
            {{- end }}
            {{- if eq (.Values.gateway.recordingStorage.backend | default "filesystem") "s3" }}
            - name: VOICEPLANE_RECORDING_S3_BUCKET
              value: {{ .Values.gateway.recordingStorage.s3.bucket | quote }}
            - name: VOICEPLANE_RECORDING_S3_REGION
              value: {{ .Values.gateway.recordingStorage.s3.region | default "us-east-1" | quote }}
            {{- if .Values.gateway.recordingStorage.s3.endpoint }}
            - name: VOICEPLANE_RECORDING_S3_ENDPOINT
              value: {{ .Values.gateway.recordingStorage.s3.endpoint | quote }}
            {{- end }}
            - name: VOICEPLANE_RECORDING_S3_PREFIX
              value: {{ .Values.gateway.recordingStorage.s3.prefix | default "recordings" | quote }}
            {{- if .Values.gateway.recordingStorage.s3.existingSecret }}
            - name: VOICEPLANE_RECORDING_S3_ACCESS_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ .Values.gateway.recordingStorage.s3.existingSecret }}
                  key: AWS_ACCESS_KEY_ID
            - name: VOICEPLANE_RECORDING_S3_SECRET_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ .Values.gateway.recordingStorage.s3.existingSecret }}
                  key: AWS_SECRET_ACCESS_KEY
            - name: VOICEPLANE_RECORDING_S3_SESSION_TOKEN
              valueFrom:
                secretKeyRef:
                  name: {{ .Values.gateway.recordingStorage.s3.existingSecret }}
                  key: AWS_SESSION_TOKEN
                  optional: true
            {{- end }}
            {{- end }}
            {{- $gcs := .Values.gateway.recordingStorage.gcs | default dict }}
            {{- if eq (.Values.gateway.recordingStorage.backend | default "filesystem") "gcs" }}
            - name: VOICEPLANE_RECORDING_GCS_BUCKET
              value: {{ $gcs.bucket | quote }}
            - name: VOICEPLANE_RECORDING_GCS_PREFIX
              value: {{ $gcs.prefix | default "recordings" | quote }}
            {{- if $gcs.endpoint }}
            - name: VOICEPLANE_RECORDING_GCS_ENDPOINT
              value: {{ $gcs.endpoint | quote }}
            {{- end }}
            {{- if $gcs.existingSecret }}
            - name: VOICEPLANE_RECORDING_GCS_CREDENTIALS_FILE
              value: {{ printf "/var/run/secrets/voiceplane-gcs/%s" ($gcs.credentialsKey | default "credentials.json") | quote }}
            {{- end }}
            {{- end }}
            - name: TMPDIR
              value: /tmp
{{- end -}}
