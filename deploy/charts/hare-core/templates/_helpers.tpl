{{/*
Expand the name of the chart.
*/}}
{{- define "hare-core.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
If release name contains chart name it is used as a full name.
*/}}
{{- define "hare-core.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "hare-core.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "hare-core.labels" -}}
helm.sh/chart: {{ include "hare-core.chart" . }}
{{ include "hare-core.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels.
*/}}
{{- define "hare-core.selectorLabels" -}}
app.kubernetes.io/name: {{ include "hare-core.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Container image reference: immutable `repository@digest` when image.digest is set,
otherwise `repository:tag` (used by local kind loads).
*/}}
{{- define "hare-core.image" -}}
{{- if .Values.image.digest -}}
{{- if not (hasPrefix "sha256:" .Values.image.digest) -}}
{{- fail (printf "image.digest must start with 'sha256:', got %q" .Values.image.digest) -}}
{{- end -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" .Values.image.repository .Values.image.tag -}}
{{- end -}}
{{- end }}

{{/*
Labels of the sandboxes, for the network rules. Not hare-core's selector labels: its Service
and its own rules must not take a sandbox for it.
*/}}
{{- define "hare-core.sandboxLabels" -}}
app.kubernetes.io/name: {{ include "hare-core.name" . | trunc 55 | trimSuffix "-" }}-sandbox
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
PriorityClass has no namespace, so its name holds the release's.
*/}}
{{- define "hare-core.sandboxPriorityClass" -}}
{{- printf "%s-%s-sandbox" .Release.Namespace (include "hare-core.fullname" .) -}}
{{- end }}

{{/*
Where a sandbox's runner listens: DEFAULT_SANDBOX_PORT in src/hare_code/sandbox/protocol.py.
*/}}
{{- define "hare-core.sandboxPort" -}}
7439
{{- end }}

{{/*
A sandbox's Pod (docs/design/cloud-native-phase5.md 3.6), in YAML; sandbox.yaml turns it
into JSON. It gets nothing of hare-core's: no Secret, no ServiceAccount token, no variable.
*/}}
{{- define "hare-core.sandboxPod" -}}
apiVersion: v1
kind: Pod
metadata:
  labels:
    {{- include "hare-core.sandboxLabels" . | nindent 4 }}
spec:
  automountServiceAccountToken: false
  enableServiceLinks: false
  restartPolicy: Never
  terminationGracePeriodSeconds: 5
  priorityClassName: {{ include "hare-core.sandboxPriorityClass" . }}
  {{- with .Values.sandbox.runtimeClassName }}
  runtimeClassName: {{ . | quote }}
  {{- end }}
  # The workspace volume is ReadWriteOnce: only hare-core's node can mount it.
  affinity:
    podAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - topologyKey: kubernetes.io/hostname
          labelSelector:
            matchLabels:
              {{- include "hare-core.selectorLabels" . | nindent 14 }}
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    fsGroup: 10001
    fsGroupChangePolicy: OnRootMismatch
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: sandbox
      image: {{ include "hare-core.image" . | quote }}
      imagePullPolicy: {{ .Values.image.pullPolicy }}
      command: ["tini", "--", "hare-sandbox"]
      ports:
        - name: runner
          containerPort: {{ include "hare-core.sandboxPort" . }}
          protocol: TCP
      env:
        - name: HOME
          value: /home/sandbox
        {{- with .Values.sandbox.env }}
        # Commands get only the variables named here.
        - name: HARE_BASH_ENV
          value: {{ keys . | sortAlpha | join "," | quote }}
        {{- range $name, $value := . }}
        - name: {{ $name | quote }}
          value: {{ $value | quote }}
        {{- end }}
        {{- end }}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop:
            - ALL
      resources:
        {{- toYaml .Values.sandbox.resources | nindent 8 }}
      volumeMounts:
        - name: home
          mountPath: /home/sandbox
        - name: tmp
          mountPath: /tmp
  volumes:
    # Mounted by hare-core, only the session's own repo of it.
    - name: workspace
      persistentVolumeClaim:
        claimName: workspace-{{ include "hare-core.fullname" . }}-0
    - name: home
      emptyDir:
        sizeLimit: {{ .Values.sandbox.storage.home.sizeLimit }}
    - name: tmp
      emptyDir:
        sizeLimit: {{ .Values.sandbox.storage.tmp.sizeLimit }}
{{- end }}
