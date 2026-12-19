"""Production-ready FastAPI micro-lending service with Prometheus metrics and soft deletes."""

from __future__ import annotations

import hmac
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field

from .config import Settings
from .db import connect_db, format_iso, init_schema, retention_deadline_iso, utc_now, write_audit

LoanStatus = Literal["pending", "approved", "disbursed", "repaid", "defaulted"]

REQUEST_COUNT = Counter(
    "kirana_http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status"],
)
REQUEST_LATENCY = Histogram(
    "kirana_http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "path"],
)
SOFT_DELETES_TOTAL = Counter(
    "kirana_soft_deletes_total",
    "Total soft-delete operations executed",
    ["entity_type"],
)
RESTORES_TOTAL = Counter(
    "kirana_restores_total",
    "Total record restore operations executed",
    ["entity_type"],
)
LOANS_DISBURSED_TOTAL = Counter(
    "kirana_loans_disbursed_total",
    "Total loans disbursed",
)
READINESS_STATE = Gauge(
    "kirana_readiness_state",
    "1 when ready to serve traffic, 0 when draining",
)


class BorrowerCreate(BaseModel):
    shop_name: str = Field(min_length=2, max_length=120)
    owner_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=10, max_length=15)
    gstin: str | None = Field(default=None, max_length=20)
    city: str = Field(min_length=2, max_length=60)
    credit_score: int = Field(default=680, ge=300, le=900)


class LoanCreate(BaseModel):
    borrower_id: int = Field(gt=0)
    principal_inr: float = Field(gt=0, le=5_000_000)
    interest_rate_pct: float = Field(default=14.5, ge=0, le=60)
    tenure_months: int = Field(default=12, ge=1, le=60)
    purpose: str = Field(min_length=3, max_length=200)


class LoanStatusUpdate(BaseModel):
    status: LoanStatus


class SoftDeletePayload(BaseModel):
    reason: str = Field(min_length=3, max_length=240)


def _configure_json_logging(level: str) -> logging.Logger:
    logger = logging.getLogger("kirana_credit")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    return logger


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()
    logger = _configure_json_logging(cfg.log_level)
    init_schema(cfg)
    state = {"draining": False}
    READINESS_STATE.set(1)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        state["draining"] = False
        READINESS_STATE.set(1)
        logger.info(json.dumps({"event": "startup", "env": cfg.app_env, "version": cfg.app_version}))
        try:
            yield
        finally:
            state["draining"] = True
            READINESS_STATE.set(0)
            logger.info(json.dumps({"event": "shutdown_drain", "version": cfg.app_version}))

    app = FastAPI(
        title="KiranaCredit — Micro-Lending Platform API",
        version=cfg.app_version,
        description=(
            "Production-ready micro-lending API serving small shop owners with **7-year soft-delete "
            "retention**, restore paths, immutable audit logs, Prometheus metrics, and zero-downtime "
            "health probes."
        ),
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.drain_state = state

    @app.middleware("http")
    async def observability_middleware(request: Request, call_next):
        req_id = request.headers.get("X-Request-ID") or f"req_{uuid.uuid4().hex[:12]}"
        request.state.request_id = req_id
        t0 = time.perf_counter()
        response = await call_next(request)
        elapsed = time.perf_counter() - t0
        response.headers["X-Request-ID"] = req_id
        response.headers["X-App-Version"] = cfg.app_version
        route_path = request.url.path
        REQUEST_COUNT.labels(request.method, route_path, str(response.status_code)).inc()
        REQUEST_LATENCY.labels(request.method, route_path).observe(elapsed)
        if not route_path.startswith("/health") and route_path != "/metrics":
            logger.info(
                json.dumps(
                    {
                        "event": "http_request",
                        "request_id": req_id,
                        "method": request.method,
                        "path": route_path,
                        "status": response.status_code,
                        "duration_ms": round(elapsed * 1000.0, 2),
                    }
                )
            )
        return response

    def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
        if not x_api_key or not hmac.compare_digest(x_api_key, cfg.api_key):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header.")

    def get_actor(x_actor: str | None = Header(default=None)) -> str:
        return (x_actor or "system_officer").strip()

    @app.get("/health/live", tags=["Operations"])
    def liveness() -> dict[str, Any]:
        return {"status": "alive", "version": cfg.app_version, "env": cfg.app_env}

    @app.get("/health/ready", tags=["Operations"])
    def readiness(response: Response) -> dict[str, Any]:
        if state["draining"]:
            response.status_code = 503
            return {"status": "draining", "ready": False}
        conn = connect_db(cfg)
        try:
            conn.execute("SELECT 1 FROM borrowers LIMIT 1").fetchall()
            borrower_count = int(conn.execute("SELECT COUNT(*) FROM borrowers").fetchone()[0])
            loan_count = int(conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0])
        except Exception as exc:
            response.status_code = 503
            return {"status": "unhealthy", "ready": False, "error": str(exc)}
        finally:
            conn.close()
        return {
            "status": "ready",
            "ready": True,
            "version": cfg.app_version,
            "retention_years": cfg.retention_years,
            "records": {"borrowers": borrower_count, "loans": loan_count},
        }

    @app.get("/metrics", tags=["Operations"], include_in_schema=False)
    def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post(
        "/api/v1/borrowers",
        status_code=201,
        tags=["Borrowers"],
        dependencies=[Depends(require_api_key)],
    )
    def create_borrower(
        request: Request,
        payload: BorrowerCreate,
        actor: str = Depends(get_actor),
    ) -> dict[str, Any]:
        now = utc_now()
        now_iso = format_iso(now)
        ret_iso = retention_deadline_iso(now, cfg.retention_days)
        conn = connect_db(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO borrowers (
                        shop_name, owner_name, phone, gstin, city, credit_score,
                        created_at, updated_at, retention_until
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload.shop_name,
                        payload.owner_name,
                        payload.phone,
                        payload.gstin,
                        payload.city,
                        payload.credit_score,
                        now_iso,
                        now_iso,
                        ret_iso,
                    ),
                )
            except Exception as exc:
                if "UNIQUE" in str(exc).upper():
                    raise HTTPException(status_code=409, detail="Phone number already registered.") from exc
                raise
            bid = int(cur.lastrowid)
            fresh = dict(conn.execute("SELECT * FROM borrowers WHERE id = ?", (bid,)).fetchone())
            write_audit(
                conn,
                entity_type="borrower",
                entity_id=bid,
                action="CREATE",
                actor=actor,
                previous_value=None,
                new_value=fresh,
                request_id=request.state.request_id,
            )
            conn.execute("COMMIT")
            return fresh
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @app.get("/api/v1/borrowers", tags=["Borrowers"], dependencies=[Depends(require_api_key)])
    def list_borrowers(include_deleted: bool = Query(default=False)) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            sql = "SELECT * FROM borrowers ORDER BY id DESC" if include_deleted else (
                "SELECT * FROM borrowers WHERE deleted_at IS NULL ORDER BY id DESC"
            )
            items = [dict(r) for r in conn.execute(sql).fetchall()]
            return {"count": len(items), "include_deleted": include_deleted, "items": items}
        finally:
            conn.close()

    @app.delete(
        "/api/v1/borrowers/{borrower_id}",
        tags=["Borrowers"],
        dependencies=[Depends(require_api_key)],
    )
    def soft_delete_borrower(
        request: Request,
        borrower_id: int,
        payload: SoftDeletePayload,
        actor: str = Depends(get_actor),
    ) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM borrowers WHERE id = ?", (borrower_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Borrower not found.")
            if row["deleted_at"] is not None:
                raise HTTPException(status_code=409, detail="Borrower is already soft-deleted.")
            prev = dict(row)
            now_iso = format_iso(utc_now())
            conn.execute(
                """
                UPDATE borrowers
                SET deleted_at = ?, deleted_by = ?, delete_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, actor, payload.reason, now_iso, borrower_id),
            )
            fresh = dict(conn.execute("SELECT * FROM borrowers WHERE id = ?", (borrower_id,)).fetchone())
            write_audit(
                conn,
                entity_type="borrower",
                entity_id=borrower_id,
                action="SOFT_DELETE",
                actor=actor,
                previous_value=prev,
                new_value=fresh,
                request_id=request.state.request_id,
            )
            conn.execute("COMMIT")
            SOFT_DELETES_TOTAL.labels("borrower").inc()
            return {"soft_deleted": True, "retained_until": fresh["retention_until"], "borrower": fresh}
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @app.post(
        "/api/v1/borrowers/{borrower_id}/restore",
        tags=["Borrowers"],
        dependencies=[Depends(require_api_key)],
    )
    def restore_borrower(
        request: Request,
        borrower_id: int,
        actor: str = Depends(get_actor),
    ) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM borrowers WHERE id = ?", (borrower_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Borrower not found.")
            if row["deleted_at"] is None:
                raise HTTPException(status_code=409, detail="Borrower is not deleted.")
            prev = dict(row)
            now_iso = format_iso(utc_now())
            conn.execute(
                """
                UPDATE borrowers
                SET deleted_at = NULL, deleted_by = NULL, delete_reason = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, borrower_id),
            )
            fresh = dict(conn.execute("SELECT * FROM borrowers WHERE id = ?", (borrower_id,)).fetchone())
            write_audit(
                conn,
                entity_type="borrower",
                entity_id=borrower_id,
                action="RESTORE",
                actor=actor,
                previous_value=prev,
                new_value=fresh,
                request_id=request.state.request_id,
            )
            conn.execute("COMMIT")
            RESTORES_TOTAL.labels("borrower").inc()
            return {"restored": True, "borrower": fresh}
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @app.post("/api/v1/loans", status_code=201, tags=["Loans"], dependencies=[Depends(require_api_key)])
    def create_loan(
        request: Request,
        payload: LoanCreate,
        actor: str = Depends(get_actor),
    ) -> dict[str, Any]:
        now = utc_now()
        now_iso = format_iso(now)
        ret_iso = retention_deadline_iso(now, cfg.retention_days)
        conn = connect_db(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            borrower = conn.execute(
                "SELECT id FROM borrowers WHERE id = ? AND deleted_at IS NULL",
                (payload.borrower_id,),
            ).fetchone()
            if borrower is None:
                raise HTTPException(status_code=404, detail="Active borrower not found.")
            cur = conn.execute(
                """
                INSERT INTO loans (
                    borrower_id, principal_inr, interest_rate_pct, tenure_months,
                    purpose, status, created_at, updated_at, retention_until
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (
                    payload.borrower_id,
                    payload.principal_inr,
                    payload.interest_rate_pct,
                    payload.tenure_months,
                    payload.purpose,
                    now_iso,
                    now_iso,
                    ret_iso,
                ),
            )
            lid = int(cur.lastrowid)
            fresh = dict(conn.execute("SELECT * FROM loans WHERE id = ?", (lid,)).fetchone())
            write_audit(
                conn,
                entity_type="loan",
                entity_id=lid,
                action="CREATE",
                actor=actor,
                previous_value=None,
                new_value=fresh,
                request_id=request.state.request_id,
            )
            conn.execute("COMMIT")
            return fresh
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @app.get("/api/v1/loans", tags=["Loans"], dependencies=[Depends(require_api_key)])
    def list_loans(include_deleted: bool = Query(default=False)) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            sql = "SELECT * FROM loans ORDER BY id DESC" if include_deleted else (
                "SELECT * FROM loans WHERE deleted_at IS NULL ORDER BY id DESC"
            )
            items = [dict(r) for r in conn.execute(sql).fetchall()]
            return {"count": len(items), "include_deleted": include_deleted, "items": items}
        finally:
            conn.close()

    @app.patch("/api/v1/loans/{loan_id}/status", tags=["Loans"], dependencies=[Depends(require_api_key)])
    def update_loan_status(
        request: Request,
        loan_id: int,
        payload: LoanStatusUpdate,
        actor: str = Depends(get_actor),
    ) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM loans WHERE id = ? AND deleted_at IS NULL",
                (loan_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Active loan not found.")
            prev = dict(row)
            now_iso = format_iso(utc_now())
            disbursed_at = (
                now_iso
                if payload.status == "disbursed" and row["disbursed_at"] is None
                else row["disbursed_at"]
            )
            conn.execute(
                "UPDATE loans SET status = ?, disbursed_at = ?, updated_at = ? WHERE id = ?",
                (payload.status, disbursed_at, now_iso, loan_id),
            )
            fresh = dict(conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone())
            write_audit(
                conn,
                entity_type="loan",
                entity_id=loan_id,
                action="STATUS_CHANGE",
                actor=actor,
                previous_value=prev,
                new_value=fresh,
                request_id=request.state.request_id,
            )
            conn.execute("COMMIT")
            if payload.status == "disbursed":
                LOANS_DISBURSED_TOTAL.inc()
            return fresh
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @app.delete("/api/v1/loans/{loan_id}", tags=["Loans"], dependencies=[Depends(require_api_key)])
    def soft_delete_loan(
        request: Request,
        loan_id: int,
        payload: SoftDeletePayload,
        actor: str = Depends(get_actor),
    ) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Loan not found.")
            if row["deleted_at"] is not None:
                raise HTTPException(status_code=409, detail="Loan is already soft-deleted.")
            prev = dict(row)
            now_iso = format_iso(utc_now())
            conn.execute(
                """
                UPDATE loans
                SET deleted_at = ?, deleted_by = ?, delete_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, actor, payload.reason, now_iso, loan_id),
            )
            fresh = dict(conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone())
            write_audit(
                conn,
                entity_type="loan",
                entity_id=loan_id,
                action="SOFT_DELETE",
                actor=actor,
                previous_value=prev,
                new_value=fresh,
                request_id=request.state.request_id,
            )
            conn.execute("COMMIT")
            SOFT_DELETES_TOTAL.labels("loan").inc()
            return {"soft_deleted": True, "retained_until": fresh["retention_until"], "loan": fresh}
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @app.post("/api/v1/loans/{loan_id}/restore", tags=["Loans"], dependencies=[Depends(require_api_key)])
    def restore_loan(
        request: Request,
        loan_id: int,
        actor: str = Depends(get_actor),
    ) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Loan not found.")
            if row["deleted_at"] is None:
                raise HTTPException(status_code=409, detail="Loan is not deleted.")
            prev = dict(row)
            now_iso = format_iso(utc_now())
            conn.execute(
                """
                UPDATE loans
                SET deleted_at = NULL, deleted_by = NULL, delete_reason = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, loan_id),
            )
            fresh = dict(conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone())
            write_audit(
                conn,
                entity_type="loan",
                entity_id=loan_id,
                action="RESTORE",
                actor=actor,
                previous_value=prev,
                new_value=fresh,
                request_id=request.state.request_id,
            )
            conn.execute("COMMIT")
            RESTORES_TOTAL.labels("loan").inc()
            return {"restored": True, "loan": fresh}
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @app.get("/api/v1/audit-logs", tags=["Compliance"], dependencies=[Depends(require_api_key)])
    def list_audit_logs(
        entity_type: str | None = Query(default=None),
        entity_id: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        conn = connect_db(cfg)
        try:
            clauses, params = [], []
            if entity_type:
                clauses.append("entity_type = ?")
                params.append(entity_type)
            if entity_id:
                clauses.append("entity_id = ?")
                params.append(entity_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM audit_logs {where} ORDER BY changed_at DESC, id DESC LIMIT ?",
                tuple(params + [limit]),
            ).fetchall()
            items = [
                {
                    "id": int(r["id"]),
                    "entity_type": r["entity_type"],
                    "entity_id": r["entity_id"],
                    "action": r["action"],
                    "actor": r["actor"],
                    "changed_at": r["changed_at"],
                    "previous_value": json.loads(r["previous_value"]) if r["previous_value"] else None,
                    "new_value": json.loads(r["new_value"]) if r["new_value"] else None,
                    "request_id": r["request_id"],
                }
                for r in rows
            ]
            return {"count": len(items), "items": items}
        finally:
            conn.close()

    return app


app = create_app()
