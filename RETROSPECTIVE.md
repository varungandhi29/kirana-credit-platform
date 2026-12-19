# Capstone Retrospective — Stages 1–4 Engineering Journey

## Context
Across four progressive stages I built and productionised backend services spanning e-commerce, regional media, textile manufacturing, and micro-lending FinTech:
1. **Stage 1:** Inventory Reservation Engine (`en`/`hi`/`gu`, concurrency-safe, auto-expiry sweeper)
2. **Stage 2:** Samachar Gujarat High-Volume Search API (105,000+ Gujarati records, FTS5, cursor pagination, immutable audit logs)
3. **Stage 3:** SuratWeave Mills Caching Layer Overhaul (tag invalidation, singleflight, Redis adapter, k6 benchmarks)
4. **Stage 4:** KiranaCredit Production-Ready Deployment (7-year soft-delete retention, Docker, K8s, Prometheus/Grafana, CI/CD, rollback runbook)

## What Went Well
- **Defense-in-depth invariants:** Putting guarantees at the *database layer* (`CHECK (qty >= 0)` in Stage 1, append-only `audit_logs` triggers in Stages 2–4, and 7-year hard-delete abort triggers in Stage 4) prevented accidental corruption even outside the API layer.
- **Measurement-first performance work:** Benchmarking revealed real bottlenecks immediately — FTS5 wildcard expansion caused `122.5 ms` p95 BM25 queries (fixed to `21.5 ms` p95), and `k6` proved our cache layer delivered **8.2× throughput** (`14.99 → 122.98 rps`), **10.89× faster p95** (`3,776 ms → 347 ms`), `546` coalesced stampede requests, and `21` blocked stale in-flight cache fills.
- **Zero-downtime discipline:** Separating `/health/live` from `/health/ready`, setting `maxUnavailable: 0, maxSurge: 1`, and adding a `preStop` drain hook make rollouts and rollbacks predictable and safe.
- **Automated CI verification:** Running `ruff`, `pytest`, `docker build`, and live container smoke tests (`CREATE → SOFT_DELETE → RESTORE`) on every push catches regressions before production.

## Blockers Encountered & Solved
1. **Confirm-vs-Expire race counting (Stage 1):** Parallel tests initially appeared to drop outcomes until tracing showed lazy expiry inside `confirm_reservation()` won the lock first and raised `ReservationExpiredError`. Tracking `confirmed`, `lazy_expired`, and `sweeper_expired` separately proved single-winner transitions with zero stock leaks.
2. **FTS5 BM25 latency & temp B-tree sorts (Stage 2):** Replacing forced trailing wildcards with exact tokens + native FTS5 `rank` and switching cursor pagination to SQLite row-value comparisons `(published_at, id) < (?, ?)` cut BM25 latency **5.2×** and eliminated temp B-tree sorts.
3. **Stale in-flight cache fills (Stage 3):** Invalidating tags alone still leaves a window where a slow read started *before* a write repopulates stale data. Adding monotonic tag generation counters (`set_if_current`) eliminated the race entirely under live `k6` traffic.
4. **Local Docker daemon unavailable (Stage 4):** With Docker Desktop stopped locally, verifying the Dockerfile and live container smoke tests via GitHub Actions Ubuntu runners gave reproducible, publicly verifiable CI/CD proof.

## What I Would Change for Production v2
1. **Move from SQLite to managed PostgreSQL** (RDS / Cloud SQL) with `SELECT ... FOR UPDATE`, Read Replicas, automated PITR backups, and connection pooling (PgBouncer) to support multi-pod horizontal writes cleanly (`ReadWriteOnce` PVC limits SQLite to a single writer node).
2. **External Secrets Manager:** Replace Kubernetes `Secret` templates with AWS Secrets Manager / GCP Secret Manager + External Secrets Operator and automatic key rotation.
3. **Signed container images & CD:** Add Trivy vulnerability scanning, SBOM generation, Cosign image signing, and ArgoCD progressive canary rollouts (10% → 50% → 100%) with automated Prometheus-driven rollback.
4. **Regulatory archive tiering:** Offload soft-deleted records older than 12 months (still inside the 7-year window) to encrypted WORM cold storage (S3 Object Lock) with audit-logged retrieval workflows.
