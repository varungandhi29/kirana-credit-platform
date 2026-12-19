"""SQLite storage with 7-year retention enforcement, soft deletes, and immutable audits."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS borrowers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_name TEXT NOT NULL,
    owner_name TEXT NOT NULL,
    phone TEXT NOT NULL UNIQUE,
    gstin TEXT NULL,
    city TEXT NOT NULL,
    credit_score INTEGER NOT NULL CHECK (credit_score >= 300 AND credit_score <= 900),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retention_until TEXT NOT NULL,
    deleted_at TEXT NULL,
    deleted_by TEXT NULL,
    delete_reason TEXT NULL
);

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    borrower_id INTEGER NOT NULL,
    principal_inr REAL NOT NULL CHECK (principal_inr > 0),
    interest_rate_pct REAL NOT NULL CHECK (interest_rate_pct >= 0 AND interest_rate_pct <= 60),
    tenure_months INTEGER NOT NULL CHECK (tenure_months >= 1 AND tenure_months <= 60),
    purpose TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'disbursed', 'repaid', 'defaulted')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    disbursed_at TEXT NULL,
    retention_until TEXT NOT NULL,
    deleted_at TEXT NULL,
    deleted_by TEXT NULL,
    delete_reason TEXT NULL,
    FOREIGN KEY (borrower_id) REFERENCES borrowers (id)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    previous_value TEXT NULL,
    new_value TEXT NULL,
    request_id TEXT NULL
);

CREATE INDEX IF NOT EXISTS idx_borrowers_active ON borrowers (deleted_at, city);
CREATE INDEX IF NOT EXISTS idx_loans_active_status ON loans (deleted_at, status, borrower_id);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_logs (entity_type, entity_id, changed_at DESC);

-- Regulatory compliance: block hard deletes during the 7-year retention window.
CREATE TRIGGER IF NOT EXISTS trg_borrowers_no_hard_delete
BEFORE DELETE ON borrowers
WHEN OLD.retention_until > strftime('%Y-%m-%dT%H:%M:%S.000000Z', 'now')
BEGIN
    SELECT RAISE(ABORT, 'Hard delete forbidden: borrower inside 7-year retention period.');
END;

CREATE TRIGGER IF NOT EXISTS trg_loans_no_hard_delete
BEFORE DELETE ON loans
WHEN OLD.retention_until > strftime('%Y-%m-%dT%H:%M:%S.000000Z', 'now')
BEGIN
    SELECT RAISE(ABORT, 'Hard delete forbidden: loan inside 7-year retention period.');
END;

-- Append-only audit logs
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only and cannot be updated');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only and cannot be deleted');
END;
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def retention_deadline_iso(from_dt: datetime, retention_days: int) -> str:
    return format_iso(from_dt + timedelta(days=retention_days))


def connect_db(settings: Settings) -> sqlite3.Connection:
    if settings.db_path != ":memory:":
        Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=10.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    if settings.db_path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


def init_schema(settings: Settings) -> None:
    conn = connect_db(settings)
    try:
        conn.executescript(SCHEMA_SQL)
    finally:
        conn.close()


def write_audit(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: int | str,
    action: str,
    actor: str,
    previous_value: dict[str, Any] | None,
    new_value: dict[str, Any] | None,
    request_id: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (
            entity_type, entity_id, action, actor, changed_at,
            previous_value, new_value, request_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity_type,
            str(entity_id),
            action,
            actor,
            format_iso(utc_now()),
            json.dumps(previous_value) if previous_value is not None else None,
            json.dumps(new_value) if new_value is not None else None,
            request_id,
        ),
    )
