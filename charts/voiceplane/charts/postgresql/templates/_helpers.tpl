{{/* Names follow the Bitnami postgresql chart (common.names.* / postgresql.v1.*). */}}
{{- define "postgresql.v1.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "postgresql.v1.chart.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Standalone only: the primary objects carry the chart fullname, as in Bitnami. */}}
{{- define "postgresql.v1.primary.fullname" -}}
{{- include "postgresql.v1.chart.fullname" . -}}
{{- end -}}

{{- define "postgresql.v1.primary.svc.headless" -}}
{{- printf "%s-hl" (include "postgresql.v1.primary.fullname" . | trunc 60 | trimSuffix "-") -}}
{{- end -}}

{{- define "postgresql.v1.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "postgresql.v1.labels" -}}
helm.sh/chart: {{ include "postgresql.v1.chart" . }}
app.kubernetes.io/name: {{ include "postgresql.v1.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- with .Values.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/* Primary pod selector (Bitnami: name + instance + component=primary). */}}
{{- define "postgresql.v1.primary.selectorLabels" -}}
app.kubernetes.io/name: {{ include "postgresql.v1.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: primary
{{- end -}}

{{- define "postgresql.v1.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "postgresql.v1.chart.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "postgresql.v1.image" -}}
{{- $img := printf "%s/%s" (trimSuffix "/" .Values.image.registry) .Values.image.repository -}}
{{- if not .Values.image.registry -}}{{- $img = .Values.image.repository -}}{{- end -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" $img .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" $img (toString (.Values.image.tag | default .Chart.AppVersion)) -}}
{{- end -}}
{{- end -}}

{{/* Secret holding the passwords: auth.existingSecret (templated) or the chart's own. */}}
{{- define "postgresql.v1.secretName" -}}
{{- if .Values.auth.existingSecret -}}
{{- tpl .Values.auth.existingSecret . -}}
{{- else -}}
{{- include "postgresql.v1.chart.fullname" . -}}
{{- end -}}
{{- end -}}

{{- define "postgresql.v1.adminPasswordKey" -}}
{{- if .Values.auth.existingSecret -}}
{{- tpl (.Values.auth.secretKeys.adminPasswordKey | default "postgres-password") . -}}
{{- else -}}
postgres-password
{{- end -}}
{{- end -}}

{{/* The postgres superuser's key when no separate user is configured (as in Bitnami). */}}
{{- define "postgresql.v1.userPasswordKey" -}}
{{- if or (not .Values.auth.username) (eq .Values.auth.username "postgres") -}}
{{- include "postgresql.v1.adminPasswordKey" . -}}
{{- else if .Values.auth.existingSecret -}}
{{- tpl (.Values.auth.secretKeys.userPasswordKey | default "password") . -}}
{{- else -}}
password
{{- end -}}
{{- end -}}

{{- define "postgresql.v1.database" -}}
{{- .Values.auth.database | default "postgres" -}}
{{- end -}}

{{/*
A password of the chart-managed Secret: the explicit value, else the one already stored (lookup, so
upgrades keep it), else a new random one. Usage: include "postgresql.v1.password" (list . "password" .Values.auth.password)
*/}}
{{- define "postgresql.v1.password" -}}
{{- $ctx := index . 0 -}}
{{- $key := index . 1 -}}
{{- $explicit := index . 2 | default "" | toString -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else -}}
{{- $existing := lookup "v1" "Secret" $ctx.Release.Namespace (include "postgresql.v1.chart.fullname" $ctx) -}}
{{- $prev := "" -}}
{{- if $existing -}}{{- $prev = dig "data" $key "" $existing | b64dec -}}{{- end -}}
{{- $prev | default (randAlphaNum 32) -}}
{{- end -}}
{{- end -}}

{{- define "postgresql.v1.validate" -}}
{{- if ne (toString .Values.architecture) "standalone" -}}
{{- fail (printf "postgresql.architecture=%q is not supported by this chart (only standalone)" (toString .Values.architecture)) -}}
{{- end -}}
{{- if not .Values.auth.enablePostgresUser -}}
{{- fail "postgresql.auth.enablePostgresUser=false is not supported: the official image needs the superuser password at initdb" -}}
{{- end -}}
{{- if and .Values.auth.username (not .Values.auth.database) -}}
{{- fail "postgresql.auth.username requires postgresql.auth.database (the database the user owns)" -}}
{{- end -}}
{{- if and .Values.auth.username (not (regexMatch "^[a-z_][a-z0-9_]*$" (toString .Values.auth.username))) -}}
{{- fail "postgresql.auth.username must be a lower-case SQL identifier ([a-z_][a-z0-9_]*)" -}}
{{- end -}}
{{- if and .Values.auth.database (not (regexMatch "^[a-z_][a-z0-9_]*$" (toString .Values.auth.database))) -}}
{{- fail "postgresql.auth.database must be a lower-case SQL identifier ([a-z_][a-z0-9_]*)" -}}
{{- end -}}
{{- end -}}
