# Kubernetes & AWS Incident First-Responder Operator

A lightweight, security-hardened Kubernetes operator written in Python that watches cluster `Warning` events in real time, automatically collects diagnostic triage bundles before ephemeral failure context disappears, and persists structured **JSON + Markdown** incident reports locally and to **AWS S3**.

---

## Why This Exists

When a pod hits `OOMKilled` or enters `CrashLoopBackOff`, critical triage context (previous container stdout/stderr, exact termination exit code, pod-scoped events, and host node memory/disk pressure) is often rotated out or lost by the time an on-call engineer investigates.

This operator acts as an automated **first responder**: the moment an actionable `Warning` event fires, it captures a self-contained triage snapshot and archives it for post-incident review or downstream automation.

---

## Architecture

```mermaid
flowchart LR
    API["Kubernetes API Server<br/>(Events Watch Stream)"] --> WATCH["src/main.py<br/>Filter + TTL Dedup Cache"]
    WATCH -->|"Actionable Warning<br/>(not in cooldown)"| COLLECT["src/collector.py<br/>Pod Status, Current & Previous Logs,<br/>Pod Events, Node Conditions"]
    COLLECT --> REPORT["src/reporter.py<br/>JSON + Markdown Formatter"]
    REPORT --> LOCAL["LocalDiskSink<br/>/tmp/incidents/*.{json,md}"]
    REPORT --> S3["S3Sink (Optional)<br/>s3://bucket/incidents/YYYY/MM/DD/*"]
    HEALTH["HealthServer (:8080)<br/>/healthz & /readyz"] -.->|"Kubelet Probes"| WATCH
```

### Event Processing Pipeline

1. **Watch & Re-sync (`src/main.py`)**
   - Seeds the initial `resourceVersion` on startup so operator restarts do not replay historical cluster events.
   - Streams cluster events via `list_event_for_all_namespaces` with automatic recovery on watch timeout and `HTTP 410 Gone` resourceVersion expiration.
   - Handles `SIGINT` and `SIGTERM` cleanly so the watch loop and HTTP probe server terminate without tracebacks.
2. **Signal Filtering**
   - Triggers strictly on `Warning` events with actionable reasons:
     - `BackOff`
     - `OOMKilled` / `OOMKilling`
     - `FailedScheduling`
     - `Unhealthy`
     - `NodeNotReady`
   - Supports optional namespace scoping via `WATCH_NAMESPACES` (cluster-scoped `Node` events are always preserved).
3. **Alert-Storm Deduplication**
   - Maintains an in-memory monotonic-clock `TTLCache` keyed by `(namespace, pod_name, reason)` (default `300s` cooldown) to prevent duplicate triage bundles during rapid restart loops.
4. **Diagnostic Collection (`src/collector.py`)**
   - **Pod & Container Status:** Pod phase, node assignment, IPs, restart counts, current state, and `last_state` termination exit codes/reasons (e.g., `OOMKilled`, `exit=137`).
   - **Container Logs:** Fetches both current logs (`tail_lines=100`) and previous container logs (`previous=True`), gracefully handling `HTTP 400/404` when no prior container instance exists.
   - **Pod-Scoped Events:** Chronological list of recent events targeting the pod.
   - **Host Node Conditions:** Captures `MemoryPressure`, `DiskPressure`, `PIDPressure`, and `Ready` from the scheduling node (or directly from the target node on `NodeNotReady`).
5. **Reporting & Sinks (`src/reporter.py`, `src/sinks.py`)**
   - Produces both machine-readable JSON and human-readable Markdown triage reports.
   - Writes locally to `/tmp/incidents` (`emptyDir` in-cluster) and optionally uploads date-partitioned objects to AWS S3 (`AES256` server-side encryption).

---

## Repository Structure

```text
k8s-first-responder/
├── src/
│   ├── __init__.py          # Package marker
│   ├── main.py              # Dual kubeconfig loader, watch loop, filter, TTL cache, /healthz & /readyz, SIGTERM handling
│   ├── collector.py         # Pod status, current + previous logs, pod events, node pressure conditions
│   ├── reporter.py          # Structured JSON and Markdown incident report formatters
│   └── sinks.py             # IncidentSink interface, LocalDiskSink, and S3Sink (boto3)
├── tests/
│   └── test_operator.py     # Unit tests (unittest + mocks) for filtering, dedup, collector, probes, and sinks
├── k8s/
│   ├── namespace.yaml       # first-responder namespace with Pod Security Standards set to "restricted"
│   ├── rbac.yaml            # ServiceAccount + read-only ClusterRole (events, pods, pods/log, nodes)
│   ├── configmap.yaml       # Runtime configuration (namespaces, cooldown, log tail, S3 bucket)
│   └── deployment.yaml      # Hardened Deployment (non-root, readOnlyRootFilesystem, limits, HTTP probes)
├── terraform/
│   └── main.tf              # Private encrypted S3 bucket (TLS-only, 30-day lifecycle) + PutObject-only IAM policy
├── demos/
│   ├── oom-pod.yaml         # Deliberately triggers OOMKilled (exit code 137)
│   └── crashloop-pod.yaml   # Deliberately triggers CrashLoopBackOff (BackOff Warning)
├── Dockerfile               # python:3.11-slim non-root container (UID/GID 10001)
├── .dockerignore
├── requirements.txt
├── Makefile                 # One-command build, deploy, test, chaos demos, and cleanup
└── README.md
```

---

## Security & Operational Design

| Layer | Implementation |
| --- | --- |
| **Kubernetes RBAC** | `ClusterRole` grants strictly `get`, `list`, `watch` on `events`, `pods`, and `nodes`, plus `get`-only on `pods/log`. Zero access to `secrets` and zero write verbs. |
| **Pod Security Standards** | Namespace enforces `pod-security.kubernetes.io/enforce: restricted`. |
| **Container Hardening** | `runAsNonRoot: true` (`10001:10001`), `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `/tmp` mounted as a `64Mi` `emptyDir`. |
| **Probes & Graceful Exit** | Stdlib HTTP server on `:8080` serves `/healthz` (liveness) and `/readyz` (readiness). `SIGTERM` flips probes to `503` and stops the watch stream cleanly. |
| **AWS IAM Least Privilege** | Terraform provisions a `PutObject`-only IAM policy scoped strictly to `arn:aws:s3:::<bucket>/<prefix>/*` (no read, list, or delete permissions). |
| **S3 Hardening** | Public access fully blocked, `AES256` encryption enabled, versioning enabled, TLS-only bucket policy (`aws:SecureTransport`), and 30-day lifecycle expiration. |

---

## Configuration

All settings are injected via environment variables (managed in [k8s/configmap.yaml](k8s/configmap.yaml) when deployed in-cluster):

| Variable | Default | Description |
| --- | --- | --- |
| `WATCH_NAMESPACES` | `""` (all) | Comma-separated namespaces to watch (e.g., `default,prod`). Empty watches all namespaces. |
| `COOLDOWN_SECONDS` | `300` | Deduplication TTL per `(namespace, pod_name, reason)`. |
| `INCIDENT_DIR` | `/tmp/incidents` | Local directory for `.json` and `.md` incident reports. |
| `LOG_TAIL_LINES` | `100` | Number of log lines fetched for both current and previous containers. |
| `S3_BUCKET` | `""` (disabled) | Target AWS S3 bucket name. Leave empty to run with local disk sink only. |
| `S3_PREFIX` | `incidents` | Key prefix in S3 (`<prefix>/YYYY/MM/DD/<incident_id>.{json,md}`). |
| `HEALTH_PORT` | `8080` | Port for `/healthz` and `/readyz` probes (`0` disables the probe server). |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

---

## Quickstart (Local & Minikube)

### Prerequisites
- Python 3.10+ (Docker image uses Python 3.11-slim)
- Docker & Minikube (running on Linux / WSL2)
- `kubectl`
- *(Optional, for S3 archival)* Terraform 1.5+ and AWS CLI credentials

### 1. Run Unit Tests
```bash
pip install -r requirements.txt
make test
```

### 2. Run Locally Against Minikube (Out-of-Cluster)
`load_kube_client()` tries `load_incluster_config()` first and automatically falls back to `~/.kube/config`:
```bash
make run-local
```

### 3. Build & Deploy In-Cluster on Minikube
```bash
make build
make deploy
make logs
```

### 4. Trigger Chaos Demos & Inspect Reports
In a second terminal, deploy one or both demo workloads:
```bash
make trigger-oom
make trigger-crashloop
```

Within seconds, the operator logs the detected `Warning` events and writes triage bundles. Inspect them inside the operator pod:
```bash
make reports
kubectl -n first-responder exec deployment/first-responder -- sh -c 'cat /tmp/incidents/*.md'
```

### 5. Clean Up
```bash
make clean
```

---

## AWS S3 Archival (Terraform)

### 1. Provision S3 Bucket & Scoped IAM Policy
```bash
cd terraform
terraform init
terraform apply -var="bucket_name=my-unique-k8s-incidents-bucket"
```

### 2. Configure the Operator
Set `S3_BUCKET` in [k8s/configmap.yaml](k8s/configmap.yaml) to your bucket name and re-apply.

#### Local Minikube Authentication
Create the optional Kubernetes Secret referenced by [k8s/deployment.yaml](k8s/deployment.yaml) using credentials attached to the `k8s-first-responder-s3-put-only` IAM policy:
```bash
kubectl -n first-responder create secret generic first-responder-aws-creds \
  --from-literal=AWS_ACCESS_KEY_ID=<YOUR_KEY_ID> \
  --from-literal=AWS_SECRET_ACCESS_KEY=<YOUR_SECRET_KEY> \
  --from-literal=AWS_DEFAULT_REGION=us-east-1
```

#### Production EKS Authentication (Recommended)
In production on Amazon EKS, **do not use static IAM access keys or Kubernetes Secrets**. Instead:
1. Remove the `secretRef` block from [k8s/deployment.yaml](k8s/deployment.yaml).
2. Attach the `k8s-first-responder-s3-put-only` IAM policy to an IAM Role bound to the `first-responder` `ServiceAccount` via **EKS Pod Identity** or **IRSA (IAM Roles for Service Accounts)**.
3. `boto3` automatically discovers short-lived credentials from the pod's projected service account token.

---

## Sample Incident Report

````markdown
# Incident Report: BackOff — demo-crashloop-pod

## Incident Metadata

| Field | Value |
| --- | --- |
| **Incident ID** | `20260115T120000Z_default_demo-crashloop-pod_BackOff` |
| **Collected At** | `2026-01-15T12:00:00+00:00` |
| **Namespace** | `default` |
| **Target** | `Pod/demo-crashloop-pod` |
| **Reason** | `BackOff` |
| **Event Type** | `Warning` |
| **Count** | `3` |
| **Message** | Back-off restarting failed container flaky-app in pod demo-crashloop-pod |

## Pod Status

- **Phase:** `Running`
- **Node:** `minikube`
- **Pod IP:** `10.244.0.12`
- **Start Time:** `2026-01-15T11:59:10+00:00`

### Container Statuses

| Container | Image | Ready | Restarts | Current State | Last State |
| --- | --- | --- | --- | --- | --- |
| `flaky-app` | `busybox:1.36` | `False` | `3` | waiting (CrashLoopBackOff) | terminated (Error, exit=1) |

## Node Conditions (`minikube`)

| Condition | Status | Reason | Message |
| --- | --- | --- | --- |
| `MemoryPressure` | `False` | `KubeletHasSufficientMemory` | kubelet has sufficient memory available |
| `DiskPressure` | `False` | `KubeletHasNoDiskPressure` | kubelet has no disk pressure |
| `PIDPressure` | `False` | `KubeletHasSufficientPID` | kubelet has sufficient PID available |
| `Ready` | `True` | `KubeletReady` | kubelet is posting ready status |

## Recent Pod Events

| Last Seen | Type | Reason | Count | Message |
| --- | --- | --- | --- | --- |
| `2026-01-15T11:59:58+00:00` | `Warning` | `BackOff` | `3` | Back-off restarting failed container flaky-app in pod demo-crashloop-pod |

## Container Logs

### Container: `flaky-app`

#### Current Logs
```text
(logs unavailable: HTTP 400)
```

#### Previous Logs
```text
2026-01-15T11:59:42Z INFO starting flaky-app...
2026-01-15T11:59:42Z ERROR failed to connect to upstream database (ECONNREFUSED)
```
````
