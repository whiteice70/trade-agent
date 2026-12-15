{{- define "trade-agent.name" -}}trade-agent{{- end -}}
{{- define "trade-agent.fullname" -}}{{ .Release.Name }}-trade-agent{{- end -}}
{{- define "trade-agent.labels" -}}
app.kubernetes.io/name: {{ include "trade-agent.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
{{- define "trade-agent.image" -}}
{{- if .digest -}}{{ .repository }}@{{ .digest }}{{- else -}}{{ .repository }}:{{ .tag }}{{- end -}}
{{- end -}}
{{- define "trade-agent.env" -}}
{{- range $k, $v := .Values.api.env }}
- name: {{ $k }}
  value: {{ $v | quote }}
{{- end }}
{{- range $k, $v := .Values.nonSecretEnv }}
- name: {{ $k }}
  value: {{ $v | quote }}
{{- end }}
{{- range $key := .Values.secrets.keys }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef: {name: {{ $.Values.secrets.externalSecretRef }}, key: {{ $key }}}
{{- end }}
{{- end -}}
