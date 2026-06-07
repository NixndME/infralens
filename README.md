# InfraLens v2.0

A Docker-based web application for gathering, exploring, and analyzing HPE Morpheus appliance inventory. Runs entirely locally — nothing leaves the container.

---

## Quick Start

```bash
# Pull from Docker Hub
docker pull <your-username>/infralens:latest
docker run -d --name infralens -p 8743:8743 <your-username>/infralens:latest

# Open browser
open http://localhost:8743
```

## Build locally

```bash
git clone <repo>
cd infralens
docker build -t infralens .
docker run -d --name infralens -p 8743:8743 infralens
```

---

## Features

### Gather
- Connects to any Morpheus appliance via API bearer token
- Test connection with live cloud preview before gathering
- Select individual resource types to include
- Full pagination on all 16 endpoints — no row caps
- Real-time progress via Server-Sent Events
- Download as **Excel** (multi-sheet), **CSV** (ZIP bundle), or **PDF** (A4 landscape)

### Inventory Preview
- Browse all 16 resource types in-browser
- Search, sort, and filter
- Expand any row for full field detail
- Per-resource CSV/Excel download

### License Analyzer
- Reads host and cluster data to count licensable sockets
- Physical hypervisor sockets + 2× per external K8s worker
- Recommends correct Morpheus SKU with usage gauge
- Flags powered-off hosts still consuming license
- Export to PDF sizing report

### Health Summary
- Automated findings across all resource types
- Severity levels: Critical / Warning / Info / Passed
- Overall health score (0–100)
- Per-cloud CPU/RAM health indicators
- Instance, datastore, and host stat breakdowns
- Clickable findings link directly to Inventory Preview

---

## 16 Resource Types

Clouds · Cloud Types · Groups · Networks · Network Groups · Network Domains · Virtual Images · Service Plans · Layouts · Instance Types · Clusters · Hosts · Instances · Apps · Datastores · Storage Volumes

---

## Privacy

- All API calls go from the container to your Morpheus appliance only
- No telemetry, no external requests, no data persisted to disk
- Session data lives in memory and is cleared on reset or container restart
- Container runs as non-root user (uid 1000)

---

## Stop / Remove

```bash
docker stop infralens && docker rm infralens
```

---

## Stack

FastAPI · uvicorn · httpx (async) · pandas · openpyxl · reportlab · Python 3.11-slim · Port **8743**

---

## Kubernetes Deployment (Homelab / init0xff.com)

All manifests are in the `k8s/` folder, modelled after your existing cluster pattern.

### Apply everything at once

```bash
# Option 1 — kubectl apply each file
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
kubectl apply -f k8s/ingress.yaml

# Option 2 — kustomize (applies all in correct order)
kubectl apply -k k8s/
```

### Verify

```bash
kubectl get all -n infralens
kubectl logs -n infralens deploy/infralens-app
```

### Access

Once the ingress is up: `http://infralens.init0xff.com`

Add the DNS entry in your homelab pointing to your Traefik/ingress controller IP,
same as you did for `poc.init0xff.com`.

### Update image after a new push

```bash
kubectl rollout restart deployment/infralens-app -n infralens
```

### Tear down

```bash
kubectl delete namespace infralens
```

---

## Resource notes

Memory limit is set to 512Mi. On large environments (500+ hosts with detail enrichment),
in-memory session data can be 50–150MB. If you see OOMKilled, raise the limit to 1Gi:

```bash
kubectl set resources deployment/infralens-app \
  -n infralens \
  --limits=memory=1Gi
```
