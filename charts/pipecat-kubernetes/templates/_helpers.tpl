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
{{- else -}}
redis://{{ include "pipecat-k8s.fullname" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}/0
{{- end -}}
{{- end -}}
