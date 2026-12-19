# Monitoring, Zero-Downtime Release & Rollback Runbook

## 1. Service Level Objectives (SLOs) & Alerts

| SLI | SLO Target | Prometheus Alert | Severity |
| :--- | :--- | :--- | :--- |
| Availability | >= 99.9% | `ServiceNotReady` (`kirana_readiness_state == 0` for 1m) | Critical |
| Error Rate (5xx) | < 0.5% | `HighErrorRate` (5xx ratio > 0.5% for 2m) | Critical |
| Latency (p95) | < 250 ms | `HighP95Latency` (p95 > 250ms for 5m) | Warning |

- **Liveness:** `GET /health/live` (restarts crashed pods)
- **Readiness:** `GET /health/ready` (verifies DB access and returns `503` during graceful shutdown drain)
- **Metrics:** `GET /metrics` (scraped every 15s by Prometheus)

## 2. Zero-Downtime Release Strategy

Kubernetes `Deployment` (`k8s/deployment.yaml`) enforces:
- `strategy: RollingUpdate` with **`maxUnavailable: 0`** and **`maxSurge: 1`**.
- New pod boots, passes `/health/ready` (DB check + version header), and joins Service endpoints *before* any old pod receives `SIGTERM`.
- `preStop: sleep 5` drains in-flight requests cleanly while kube-proxy updates endpoints.
- **Database Compatibility (Expand-and-Contract):** All schema changes must remain backward-compatible with both `N-1` and `N` app versions, and **never** hard-delete rows inside the 7-year retention window.

## 3. Rollback Plan (< 60 seconds)

### Trigger Conditions
Roll back immediately if any of the following persist for > 2 minutes post-deploy:
- `HighErrorRate` alert fires (5xx > 0.5%)
- Readiness probes fail on newly rolled-out pods
- Unexpected soft-delete/restore/audit failures

### Kubernetes Rollback
```bash
# 1. Inspect rollout history
kubectl rollout history deployment/kirana-credit-api

# 2. Revert immediately to previous healthy revision (zero downtime)
kubectl rollout undo deployment/kirana-credit-api

# 3. Verify rollback completed and pods are healthy
kubectl rollout status deployment/kirana-credit-api
kubectl get pods -l app=kirana-credit-api
```

### Docker Compose Rollback
```bash
# Redeploy previous pinned image tag
APP_VERSION=1.0.0 docker compose up -d --no-deps api

# Confirm health & readiness
curl -sf http://127.0.0.1:8000/health/ready
```

### Post-Rollback Checklist
1. Confirm `X-App-Version` header matches the reverted version.
2. Check `/api/v1/audit-logs` to verify no financial/loan records were lost (guaranteed by 7-year soft-delete triggers).
3. Record incident root cause before attempting the next rollout.
