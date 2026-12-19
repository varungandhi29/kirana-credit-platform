"""Tests for health probes, Prometheus metrics, 7-year retention, soft deletes, and restore paths."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kirana_credit.app import create_app
from kirana_credit.config import Settings
from kirana_credit.db import connect_db

API_HEADERS = {"X-API-Key": "test-secret-key", "X-Actor": "officer_priya"}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    cfg = Settings(
        app_env="test",
        app_version="1.2.3",
        db_path=str(tmp_path / "kirana_test.db"),
        api_key="test-secret-key",
        retention_years=7,
    )
    return TestClient(create_app(cfg))


def test_health_readiness_drain_and_prometheus_metrics(client: TestClient) -> None:
    live = client.get("/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "alive"

    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["ready"] is True
    assert ready.json()["retention_years"] == 7

    # Simulate graceful shutdown drain -> readiness MUST flip to 503
    client.app.state.drain_state["draining"] = True
    draining = client.get("/health/ready")
    assert draining.status_code == 503
    client.app.state.drain_state["draining"] = False

    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "kirana_http_requests_total" in metrics.text
    assert "kirana_readiness_state" in metrics.text


def test_api_key_enforced(client: TestClient) -> None:
    resp = client.get("/api/v1/borrowers")
    assert resp.status_code == 401


def test_seven_year_retention_soft_delete_and_restore_lifecycle(client: TestClient) -> None:
    # 1. Create borrower (shop owner)
    b_resp = client.post(
        "/api/v1/borrowers",
        headers=API_HEADERS,
        json={
            "shop_name": "Shree Laxmi Kirana Store",
            "owner_name": "Rameshbhai Patel",
            "phone": "9825012345",
            "gstin": "24ABCDE1234F1Z5",
            "city": "Ahmedabad",
            "credit_score": 735,
        },
    )
    assert b_resp.status_code == 201
    borrower = b_resp.json()
    bid = borrower["id"]

    # Verify retention_until is at least 7 years (~2555 days) in the future
    created_dt = datetime.fromisoformat(borrower["created_at"].replace("Z", "+00:00"))
    retention_dt = datetime.fromisoformat(borrower["retention_until"].replace("Z", "+00:00"))
    assert (retention_dt - created_dt).days >= 2555
    assert retention_dt > datetime.now(timezone.utc)

    # 2. Create and disburse microloan
    l_resp = client.post(
        "/api/v1/loans",
        headers=API_HEADERS,
        json={
            "borrower_id": bid,
            "principal_inr": 75000.0,
            "interest_rate_pct": 14.0,
            "tenure_months": 12,
            "purpose": "Diwali inventory restocking",
        },
    )
    assert l_resp.status_code == 201
    lid = l_resp.json()["id"]

    disburse = client.patch(
        f"/api/v1/loans/{lid}/status",
        headers=API_HEADERS,
        json={"status": "disbursed"},
    )
    assert disburse.status_code == 200
    assert disburse.json()["status"] == "disbursed"
    assert disburse.json()["disbursed_at"] is not None

    # 3. Soft-delete loan & borrower (never removed from DB!)
    del_loan = client.request(
        "DELETE",
        f"/api/v1/loans/{lid}",
        headers=API_HEADERS,
        json={"reason": "Closed duplicate entry"},
    )
    assert del_loan.status_code == 200
    assert del_loan.json()["soft_deleted"] is True

    # Excluded from default view, preserved in compliance view
    assert client.get("/api/v1/loans", headers=API_HEADERS).json()["count"] == 0
    assert client.get("/api/v1/loans?include_deleted=true", headers=API_HEADERS).json()["count"] == 1

    # 4. Restore loan cleanly
    restore = client.post(f"/api/v1/loans/{lid}/restore", headers=API_HEADERS)
    assert restore.status_code == 200
    assert restore.json()["restored"] is True
    assert client.get("/api/v1/loans", headers=API_HEADERS).json()["count"] == 1

    # 5. Hard SQL DELETE MUST be aborted by 7-year retention trigger
    conn = connect_db(client.app.state.settings)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="7-year retention"):
            conn.execute("DELETE FROM loans WHERE id = ?", (lid,))
        with pytest.raises(sqlite3.IntegrityError, match="7-year retention"):
            conn.execute("DELETE FROM borrowers WHERE id = ?", (bid,))
    finally:
        conn.close()

    # 6. Audit trail captures CREATE, STATUS_CHANGE, SOFT_DELETE, RESTORE with previous_value
    audits = client.get(
        f"/api/v1/audit-logs?entity_type=loan&entity_id={lid}",
        headers=API_HEADERS,
    ).json()["items"]
    assert [a["action"] for a in audits] == ["RESTORE", "SOFT_DELETE", "STATUS_CHANGE", "CREATE"]
    assert audits[0]["previous_value"]["deleted_at"] is not None
    assert audits[0]["new_value"]["deleted_at"] is None
    assert all(a["actor"] == "officer_priya" for a in audits)
