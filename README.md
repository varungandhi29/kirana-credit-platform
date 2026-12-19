# KiranaCredit — Production-Ready Micro-Lending Platform

Productionised micro-lending API serving small shop owners (kirana stores, tailors, dairy booths) with **Docker**, **Docker Compose (API + Prometheus + Grafana)**, **Kubernetes zero-downtime manifests**, **GitHub Actions CI/CD**, **health/readiness probes**, **rollback runbook**, and **7-year soft-delete data retention with a restore path**.

- **CI/CD Pipeline & Live Smoke Proof:** [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml) — check the **Actions** tab on GitHub for live lint, pytest, Docker build, and container smoke-test runs.
- **Runbook & Rollback Plan:** [docs/RUNBOOK_AND_ROLLBACK.md](docs/RUNBOOK_AND_ROLLBACK.md)
- **Retrospective:** [RETROSPECTIVE.md](RETROSPECTIVE.md)
- **Demo Video:** [docs/demo-video.mp4](docs/demo-video.mp4)

---

## Key Capabilities

- **7-Year Data Retention (Soft Deletes Only):** `DELETE /api/v1/borrowers/{id}` and `DELETE /api/v1/loans/{id}` never remove rows — they set `deleted_at`, `deleted_by`, `delete_reason`, and retain `retention_until = created_at + 2,555 days` (7 years). **Database triggers block hard `DELETE` statements** during the retention window.
- **Full Restore Path:** `POST /api/v1/borrowers/{id}/restore` and `POST /api/v1/loans/{id}/restore` bring records back cleanly, recording every `CREATE`, `STATUS_CHANGE`, `SOFT_DELETE`, and `RESTORE` in append-only `audit_logs`.
- **Health Checks & Observability:** `/health/live` (liveness), `/health/ready` (readiness + graceful `503` drain), `/metrics` (Prometheus counters, histograms, readiness gauge), and structured JSON request logs with `X-Request-ID`.
- **Zero-Downtime Releases:** Kubernetes `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`) + `preStop: sleep 5` drain hook + `HorizontalPodAutoscaler` (2–8 pods).
- **Hardened Container & Secrets Hygiene:** Multi-stage non-root `Dockerfile` (UID `10001`), `.env.example`, `k8s/secret.example.yaml` (zero real secrets committed).

---

## Quick Start

### Local Python
```bash
git clone https://github.com/varungandhi29/kirana-credit-platform.git
cd kirana-credit-platform
python -m pip install -e ".[dev]"
ruff check src tests
pytest -v --tb=short
KIRANA_API_KEY=local-dev-key PYTHONPATH=src uvicorn kirana_credit.app:app --reload --port 8000
```

### Docker Compose (API + Prometheus + Grafana)
```bash
cp .env.example .env
# Edit .env and set strong KIRANA_API_KEY and GRAFANA_ADMIN_PASSWORD
docker compose up --build -d
curl http://127.0.0.1:8000/health/ready
```
- API & Swagger UI: `http://127.0.0.1:8000/docs`
- Prometheus: `http://127.0.0.1:9090`
- Grafana: `http://127.0.0.1:3000`

### Kubernetes
```bash
kubectl apply -f k8s/configmap.yaml
kubectl create secret generic kirana-credit-secret --from-literal=KIRANA_API_KEY=<strong-random-key>
kubectl apply -f k8s/pvc.yaml -f k8s/deployment.yaml -f k8s/service-and-hpa.yaml
kubectl rollout status deployment/kirana-credit-api
```

For rollback commands, see [docs/RUNBOOK_AND_ROLLBACK.md](docs/RUNBOOK_AND_ROLLBACK.md).
