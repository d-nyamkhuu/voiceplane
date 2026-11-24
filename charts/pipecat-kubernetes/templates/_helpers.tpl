{{- define "pipecat-k8s.fullname" -}}
{{- printf "%s" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "pipecat-k8s.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: pipecat-kubernetes
{{- end -}}

{{- define "pipecat-k8s.secretName" -}}
{{- if .Values.gateway.existingSecret -}}
{{ .Values.gateway.existingSecret }}
{{- else -}}
{{ include "pipecat-k8s.fullname" . }}-secrets
{{- end -}}
{{- end -}}

{{- define "pipecat-k8s.redisUrl" -}}
{{- if .Values.redis.externalUrl -}}
{{ .Values.redis.externalUrl }}
{{- else if .Values.redis.password -}}
redis://:$(REDIS_PASSWORD)@{{ include "pipecat-k8s.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}/0
{{- else -}}
redis://{{ include "pipecat-k8s.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}/0
{{- end -}}
{{- end -}}

{{- define "pipecat-k8s.redisHostPort" -}}
{{- if .Values.redis.externalUrl -}}
{{- .Values.redis.externalUrl | trimPrefix "redis://" | trimPrefix "rediss://" | splitList "/" | first -}}
{{- else -}}
{{ include "pipecat-k8s.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}
{{- end -}}
{{- end -}}

{{- define "pipecat-k8s.image" -}}
{{- $registry := trimSuffix "/" (.registry | default "") -}}
{{- $image := .image -}}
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

{{- define "pipecat-k8s.imagePullSecrets" -}}
{{- if .Values.global.imagePullSecrets }}
imagePullSecrets:
{{- range .Values.global.imagePullSecrets }}
  - name: {{ . }}
{{- end }}
{{- end }}
{{- end -}}
