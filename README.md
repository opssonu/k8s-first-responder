# 🚨 Kubernetes & AWS Incident First-Responder Operator

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Kubernetes](https://img.shields.io/badge/Kubernetes-Operator-326CE5?style=for-the-badge&logo=kubernetes&logoColor=white)](https://kubernetes.io/)
[![AWS S3](https://img.shields.io/badge/AWS-S3%20Archival-FF9900?style=for-the-badge&logo=amazons3&logoColor=white)](https://aws.amazon.com/s3/)
[![Terraform](https://img.shields.io/badge/Terraform-IaC-7B42BC?style=for-the-badge&logo=terraform&logoColor=white)](https://www.terraform.io/)
[![Docker](https://img.shields.io/badge/Docker-Non--Root-2496ED?style=for-the-badge&logo=docker&logoColor=white)](https://www.docker.com/)
[![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-CI%2FCD-2088FF?style=for-the-badge&logo=githubactions&logoColor=white)](.github/workflows/ci-cd.yml)
[![Pod Security](https://img.shields.io/badge/Pod%20Security-Restricted-2EA043?style=for-the-badge&logo=linux&logoColor=white)](https://kubernetes.io/docs/concepts/security/pod-security-standards/)

A lightweight, security-hardened Kubernetes operator written in Python that watches cluster `Warning` events in real time, automatically collects diagnostic triage bundles before ephemeral failure context disappears, and persists structured **JSON + Markdown** incident reports locally and to **AWS S3**.

---

## 🎯 Why This Exists

When a pod hits `OOMKilled` or enters `CrashLoopBackOff`, critical triage evidence — previous container stdout/stderr, exact termination exit code, pod-scoped events, and host node memory/disk pressure — is often rotated out or lost by the time an on-call engineer logs in.

> [!IMPORTANT]
> This operator acts as an automated **first responder**: the moment an actionable `Warning` event fires, it captures a self-contained triage snapshot in milliseconds and archives it for post-incident review or downstream automation.

---

## 🏗️ Architecture

```mermaid
flowchart LR
    API["☸️ Kubernetes API Server<br/>(Events Watch Stream)"]:::k8s --> WATCH["🔍 src/main.py<br/>Filter + TTL Dedup Cache"]:::core
    WATCH -->|"⚠️ Actionable Warning<br/>(not in cooldown)"| COLLECT["📦 src/collector.py<br/>Pod Status, Current & Previous Logs,<br/>Pod Events, Node Conditions"]:::collect
    COLLECT --> REPORT["📝 src/reporter.py<br/>JSON + Markdown Formatter"]:::report
    REPORT --> LOCAL["💾 LocalDiskSink<br/>/tmp/incidents/*.{json,md}"]:::sink
    REPORT --> S3["☁️ S3Sink (Optional)<br/>s3://bucket/incidents/YYYY/MM/DD/*"]:::aws
    HEALTH["💓 HealthServer (:8080)<br/>/healthz & /readyz"]:::health -.->|"Kubelet Probes"| WATCH

    classDef k8s fill:#326CE5,stroke:#1D4ED8,color:#FFFFFF
    classDef core fill:#0F766E,stroke:#115E59,color:#FFFFFF
    classDef collect fill:#7C3AED,stroke:#5B21B6,color:#FFFFFF
    classDef report fill:#B45309,stroke:#92400E,color:#FFFFFF
    classDef sink fill:#334155,stroke:#1E293B,color:#FFFFFF
    classDef aws fill:#EA580C,stroke:#C2410C,color:#FFFFFF
    classDef health fill:#15803D,stroke:#166534,color:#FFFFFF
```

### 🔄 Event Processing Pipeline

1. **👀 Watch & Re-sync (`src/main.py`)**
   - Seeds the initial `resourceVersion` on startup so operator restarts never replay historical cluster events.
   - Streams cluster events via `list_event_for_all_namespaces` with automatic recovery on watch timeout and `HTTP 410 Gone` resourceVersion expiration.
   - Handles `SIGINT` and `SIGTERM` cleanly so the watch loop and HTTP probe server terminate without tracebacks.
2. **🎯 Signal Filtering**
   - Triggers strictly on `Warning` events with actionable reasons:
     - `BackOff`
     - `OOMKilled` / `OOMKilling`
     - `FailedScheduling`
     - `Unhealthy`
     - `NodeNotReady`
   - Supports optional namespace scoping via `WATCH_NAMESPACES` (cluster-scoped `Node` events are always preserved).
3. **🛡️ Alert-Storm Deduplication**
   - Maintains an in-memory monotonic-clock `TTLCache` keyed by `(namespace, pod_name, reason)` (default `300s` cooldown) to prevent duplicate triage bundles during rapid restart loops.
4. **📦 Diagnostic Collection (`src/collector.py`)**
   - **Pod & Container Status:** Pod phase, node assignment, IPs, restart counts, current state, and `last_state` termination exit codes/reasons (e.g., `OOMKilled`, `exit=137`) for both init and app containers.
   - **Container Logs:** Fetches both current logs (`tail_lines=100`) and previous container logs (`previous=True`), gracefully handling `HTTP 400/404` when no prior container instance exists.
   - **Pod-Scoped Events:** Chronological list of recent events filtered strictly by `involvedObject.name=<pod>,involvedObject.kind=Pod`.
   - **Host Node Conditions:** Captures `MemoryPressure`, `DiskPressure`, `PIDPressure`, and `Ready` from the scheduling node (or directly from the target node on `NodeNotReady`).
5. **📝 Reporting & Sinks (`src/reporter.py`, `src/sinks.py`)**
   - Produces both machine-readable JSON and Markdown-safe triage reports (with escaped table cells and dynamic code fences).
   - Writes locally to `/tmp/incidents` (`emptyDir` in-cluster) and optionally uploads date-partitioned objects to AWS S3 (`AES256` server-side encryption).

---

## 📁 Repository Structure

```text
k8s-first-responder/
├── .github/
│   └── workflows/
│       └── ci-cd.yml        # GitHub Actions CI/CD (Ruff, unittest, kubeconform, Terraform, Trivy, GHCR)
├── src/
│   ├── __init__.py          # Package marker
│   ├── main.py              # Dual kubeconfig loader, watch loop, filter, TTL cache, /healthz & /readyz, SIGTERM handling
│   ├── collector.py         # Pod status, init + app container logs (current & previous), pod events, node conditions
│   ├── reporter.py          # Structured JSON and Markdown incident report formatters
│   └── sinks.py             # IncidentSink interface, LocalDiskSink, and S3Sink (boto3)
├── tests/
│   └── test_operator.py     # 16 unit tests (unittest + mocks) for filtering, dedup, collector, probes, and sinks
├── k8s/
│   ├── namespace.yaml       # first-responder namespace with Pod Security Standards set to "restricted"
│   ├── rbac.yaml            # ServiceAccount + least-privilege ClusterRole (read-only)
│   ├── configmap.yaml       # Runtime configuration (namespaces, cooldown, log tail, S3 bucket)
│   └── deployment.yaml      # Hardened Deployment (non-root, readOnlyRootFilesystem, limits, HTTP probes)
├── terraform/
│   └── main.tf              # Private encrypted S3 bucket (TLS-only, 30-day lifecycle) + PutObject-only IAM policy
├── demos/
│   ├── oom-pod.yaml         # Deliberately triggers OOMKilled (exit code 137)
│   └── crashloop-pod.yaml   # Deliberately triggers CrashLoopBackOff (BackOff Warning)
├── Dockerfile               # python:3.11-slim non-root container (UID/GID 10001)
├── .dockerignore
├── .gitignore
├── requirements.txt
├── Makefile                 # One-command build, deploy, test, chaos demos, and cleanup
└── README.md
```

---

## 🔐 Security & Operational Design

| Layer | Status | Implementation |
| --- | :---: | --- |
| **Kubernetes RBAC** | 🟢 Least-Privilege | `ClusterRole` grants strictly `get`, `list`, `watch` on `events`, `pods`, and `nodes`, plus `get`-only on `pods/log`. Zero `secrets` access and zero write verbs. |
| **Pod Security Standards** | 🟢 Restricted | Namespace enforces `pod-security.kubernetes.io/enforce: restricted`. |
| **Container Hardening** | 🟢 Hardened | `runAsNonRoot: true` (`10001:10001`), `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `/tmp` mounted as a `64Mi` `emptyDir`. |
| **Probes & Graceful Exit** | 🟢 Active | Stdlib HTTP server on `:8080` serves `/healthz` (liveness) and `/readyz` (readiness). `SIGTERM` flips probes to `503` and stops the watch stream cleanly. |
| **AWS IAM Policy** | 🟢 Write-Only | Terraform provisions a `s3:PutObject`-only IAM policy scoped strictly to `arn:aws:s3:::<bucket>/<prefix>/*` (no read, list, or delete permissions). |
| **S3 Bucket Security** | 🟢 Encrypted | Public access fully blocked, `AES256` encryption enabled, versioning enabled, TLS-only bucket policy (`aws:SecureTransport`), and 30-day lifecycle expiration. |

---

## ⚙️ Configuration

All settings are injected via environment variables (managed in [k8s/configmap.yaml](k8s/configmap.yaml) when deployed in-cluster):

| Variable | Default | Description |
| --- | --- | --- |
| `WATCH_NAMESPACES` | `""` *(all)* | Comma-separated namespaces to watch (e.g., `default,prod`). Empty watches all namespaces. |
| `COOLDOWN_SECONDS` | `300` | Deduplication TTL per `(namespace, pod_name, reason)`. |
| `INCIDENT_DIR` | `/tmp/incidents` | Local directory for `.json` and `.md` incident reports. |
| `LOG_TAIL_LINES` | `100` | Number of log lines fetched for both current and previous containers. |
| `S3_BUCKET` | `""` *(disabled)* | Target AWS S3 bucket name. Leave empty to run with local disk sink only. |
| `S3_PREFIX` | `incidents` | Key prefix in S3 (`<prefix>/YYYY/MM/DD/<incident_id>.{json,md}`). |
| `HEALTH_PORT` | `8080` | Port for `/healthz` and `/readyz` probes (`0` disables the probe server). |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

---

## 🚀 Quickstart (Local & Minikube)

### Prerequisites
- **Python 3.10+** *(container image uses `python:3.11-slim`)*
- **Docker & Minikube** *(Linux / WSL2)*
- **`kubectl`**
- *(Optional, for S3 archival)* **Terraform 1.5+** and AWS CLI credentials

### 1. 🧪 Run Unit Tests
```bash
pip install -r requirements.txt
make test
```

### 2. 💻 Run Locally Against Minikube (Out-of-Cluster)
`load_kube_client()` tries `load_incluster_config()` first and automatically falls back to `~/.kube/config`:
```bash
make run-local
```

### 3. ☸️ Build & Deploy In-Cluster on Minikube
```bash
make build
make deploy
make logs
```

### 4. 💥 Trigger Chaos Demos & Inspect Reports
In a second terminal, deploy one or both demo workloads:
```bash
make trigger-oom
make trigger-crashloop
```

Within seconds, the operator detects the `Warning` events and writes triage bundles. Inspect them inside the operator pod:
```bash
make reports
kubectl -n first-responder exec deployment/first-responder -- sh -c 'cat /tmp/incidents/*oom*.md'
```

### 5. 🔍 Verify Security Posture Live
```bash
# Least-privilege RBAC checks
kubectl auth can-i watch events --as=system:serviceaccount:first-responder:first-responder   # yes
kubectl auth can-i get secrets  --as=system:serviceaccount:first-responder:first-responder   # no
kubectl auth can-i delete pods  --as=system:serviceaccount:first-responder:first-responder   # no

# Non-root user & read-only root filesystem check
kubectl -n first-responder exec deployment/first-responder -- id                           # uid=10001(appuser)
kubectl -n first-responder exec deployment/first-responder -- touch /app/test              # Read-only file system
```

### 6. 🧹 Clean Up
```bash
make clean
```

---

## ☁️ AWS S3 Archival (Terraform)

### 1. Provision S3 Bucket & Scoped IAM Policy
```bash
cd terraform
terraform init
terraform apply -var="bucket_name=my-unique-k8s-incidents-bucket"
```

### 2. Configure the Operator
Set `S3_BUCKET` in [k8s/configmap.yaml](k8s/configmap.yaml) to your bucket name and re-apply.

#### 🧪 Local Minikube Authentication
Create the optional Kubernetes Secret referenced by [k8s/deployment.yaml](k8s/deployment.yaml) using credentials attached to the `k8s-first-responder-s3-put-only` IAM policy:
```bash
kubectl -n first-responder create secret generic first-responder-aws-creds \
  --from-literal=AWS_ACCESS_KEY_ID=<YOUR_KEY_ID> \
  --from-literal=AWS_SECRET_ACCESS_KEY=<YOUR_SECRET_KEY> \
  --from-literal=AWS_DEFAULT_REGION=us-east-1
```

#### 🏢 Production EKS Authentication (Recommended)
> [!TIP]
> In production on Amazon EKS, **avoid static IAM access keys and Kubernetes Secrets**.
> 1. Remove the `secretRef` block from [k8s/deployment.yaml](k8s/deployment.yaml).
> 2. Attach `k8s-first-responder-s3-put-only` to an IAM Role bound to the `first-responder` `ServiceAccount` via **EKS Pod Identity** or **IRSA (IAM Roles for Service Accounts)**.
> 3. `boto3` automatically discovers short-lived credentials from the projected service account token.

---

## 🔁 CI/CD Pipeline (GitHub Actions)

Defined in [.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml), the pipeline runs on every pull request, push to `main`, and `v*` release tag with least-privilege `GITHUB_TOKEN` permissions:

| Stage | Job | What It Checks / Does |
| :---: | :--- | :--- |
| **1** | 🐍 **Python CI Matrix** | Runs `ruff check` + `unittest` across Python `3.10`, `3.11`, and `3.12`. |
| **2** | ☸️ **Kubernetes Validation** | Validates all manifests in `k8s/` and `demos/` with `kubeconform -strict`. |
| **3** | 🏗️ **Terraform Validation** | Runs `terraform fmt -check`, `terraform init -backend=false`, and `terraform validate`. |
| **4** | 🛡️ **Build, Scan & Publish** | Builds with Docker Buildx, scans with **Trivy** (`CRITICAL`/`HIGH`, ignoring unfixed), and publishes tagged OCI images to **GHCR (`ghcr.io`)** on `main` pushes and `v*` tags. |

---

## 📋 Sample Incident Report

Below is an actual triage report generated by the operator (rendered directly as Markdown so every section, table, and log block is easy to read):

<details open>
<summary><strong>📄 Preview: <code>20261201T211228Z_default_demo-oom-pod_BackOff.md</code></strong></summary>

<br>

### 🚨 Incident Report: `BackOff` — `demo-oom-pod`

#### 📌 Incident Metadata

| Field | Value |
| :--- | :--- |
| **Incident ID** | `20261201T211228Z_default_demo-oom-pod_BackOff` |
| **Collected At** | `2026-12-01T21:12:28.465583+00:00` |
| **Namespace** | `default` |
| **Target** | `Pod/demo-oom-pod` |
| **Reason** | ⚠️ `BackOff` |
| **Event Type** | `Warning` |
| **Count** | `1` |
| **Message** | `Back-off restarting failed container memory-hog in pod demo-oom-pod_default` |

#### 📦 Pod Status

| Phase | Node | Pod IP | Start Time |
| :---: | :---: | :---: | :---: |
| `Running` | `minikube` | `10.244.0.4` | `2026-12-01T21:12:22+00:00` |

##### Container Statuses

| Container | Image | Ready | Restarts | Current State | Last State |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `memory-hog` | `python:3.11-slim` | ❌ `False` | `1` | 🔴 `terminated (OOMKilled, exit=137)` | 🔴 `terminated (OOMKilled, exit=137)` |

#### 🖥️ Node Conditions (`minikube`)

| Condition | Status | Reason | Message |
| :--- | :---: | :--- | :--- |
| `MemoryPressure` | 🟢 `False` | `KubeletHasSufficientMemory` | kubelet has sufficient memory available |
| `DiskPressure` | 🟢 `False` | `KubeletHasNoDiskPressure` | kubelet has no disk pressure |
| `PIDPressure` | 🟢 `False` | `KubeletHasSufficientPID` | kubelet has sufficient PID available |
| `Ready` | 🟢 `True` | `KubeletReady` | kubelet is posting ready status |

#### 🕒 Recent Pod Events

| Last Seen | Type | Reason | Count | Message |
| :--- | :---: | :--- | :---: | :--- |
| `2026-12-01T21:12:22Z` | ℹ️ `Normal` | `Scheduled` | `1` | Successfully assigned `default/demo-oom-pod` to `minikube` |
| `2026-12-01T21:12:23Z` | ℹ️ `Normal` | `Pulled` | `1` | Successfully pulled image `"python:3.11-slim"` |
| `2026-12-01T21:12:26Z` | ℹ️ `Normal` | `Started` | `2` | Container started |
| `2026-12-01T21:12:28Z` | ⚠️ `Warning` | `BackOff` | `1` | Back-off restarting failed container `memory-hog` |

#### 📜 Container Logs (`memory-hog`)

**Current Logs**
```text
Starting memory allocation demo...
Allocating chunk 1 (8 MiB)...
Allocating chunk 2 (8 MiB)...
Allocating chunk 3 (8 MiB)...
Allocating chunk 4 (8 MiB)...
```

**Previous Logs**
```text
(no previous container logs available)
```

</details>
