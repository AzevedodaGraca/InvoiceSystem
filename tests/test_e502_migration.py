"""
Unit tests for Alembic migration `e502_unique_invoice_identity.py` (Phase 4C.1).

Verifies fresh-database compatibility while preserving 100% of historical
safety checks and exact partial unique index definitions, without touching
Supabase or the local PostgreSQL database.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import List, Set
from unittest.mock import patch

import pytest

MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "alembic"
    / "versions"
    / "e502_unique_invoice_identity.py"
)

AUTHORIZED_IDS = [
    "9d1c7133-a902-45f9-aae5-72ee455111d2",
    "61883e9f-fc9c-4865-8d0a-915002d16dff",
    "272c09e2-22c4-4e55-9c50-b41f398da576",
    "ae012e8d-bcad-490c-a53b-8b572746a421",
]
CANONICAL_ID = "8c55dcde-e043-443b-9e12-c9f0cf12f583"


def _load_e502_module():
    spec = importlib.util.spec_from_file_location("e502_unique_invoice_identity", MIGRATION_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _FakeResult:
    def __init__(self, scalar_val=None, rowcount: int = 0):
        self._scalar_val = scalar_val
        self.rowcount = rowcount

    def scalar(self):
        return self._scalar_val


class _FakePGConn:
    """In-memory stand-in for SQLAlchemy connection used by e502 migration."""

    def __init__(self, invoice_ids: Set[str], job_invoice_ids: List[str] = None):
        self.invoice_ids: Set[str] = set(invoice_ids)
        self.job_invoice_ids: List[str] = list(job_invoice_ids or [])
        self.deleted_ids: List[str] = []
        self.ddl_statements: List[str] = []
        self.indexes: Set[str] = set()

    def execute(self, stmt, params=None):
        sql = str(stmt).strip()
        params = params or {}

        if sql == "SELECT COUNT(*) FROM invoices":
            return _FakeResult(scalar_val=len(self.invoice_ids))

        if sql == "SELECT COUNT(*) FROM invoices WHERE id::text = ANY(:ids)":
            ids = set(params["ids"])
            return _FakeResult(scalar_val=len(self.invoice_ids & ids))

        if sql == "SELECT COUNT(*) FROM invoices WHERE id::text = :cid":
            cid = params["cid"]
            return _FakeResult(scalar_val=1 if cid in self.invoice_ids else 0)

        if sql == "SELECT COUNT(*) FROM jobs WHERE invoice_id::text = ANY(:ids)":
            ids = set(params["ids"])
            cnt = sum(1 for jid in self.job_invoice_ids if jid in ids)
            return _FakeResult(scalar_val=cnt)

        if sql == "DELETE FROM invoices WHERE id::text = ANY(:ids)":
            ids = set(params["ids"])
            to_delete = self.invoice_ids & ids
            self.invoice_ids -= to_delete
            self.deleted_ids.extend(sorted(to_delete))
            return _FakeResult(rowcount=len(to_delete))

        raise AssertionError(f"Unexpected SQL in e502 migration: {sql}")

    def run_ddl(self, sql: str):
        normalized = " ".join(sql.split())
        self.ddl_statements.append(normalized)
        if "CREATE UNIQUE INDEX uq_invoices_vat_invoice" in normalized:
            assert "uq_invoices_vat_invoice" not in self.indexes, "Duplicate index creation"
            self.indexes.add("uq_invoices_vat_invoice")
        elif "CREATE UNIQUE INDEX uq_invoices_company_invoice" in normalized:
            assert "uq_invoices_company_invoice" not in self.indexes, "Duplicate index creation"
            self.indexes.add("uq_invoices_company_invoice")
        elif "DROP INDEX IF EXISTS uq_invoices_company_invoice" in normalized:
            self.indexes.discard("uq_invoices_company_invoice")
        elif "DROP INDEX IF EXISTS uq_invoices_vat_invoice" in normalized:
            self.indexes.discard("uq_invoices_vat_invoice")
        else:
            raise AssertionError(f"Unexpected DDL statement: {normalized}")


def _run_upgrade(mod, conn: _FakePGConn):
    with patch.object(mod.op, "get_bind", return_value=conn), patch.object(
        mod.op, "execute", side_effect=conn.run_ddl
    ):
        mod.upgrade()


def _run_downgrade(mod, conn: _FakePGConn):
    with patch.object(mod.op, "execute", side_effect=conn.run_ddl):
        mod.downgrade()


def test_e502_fresh_empty_database_creates_both_unique_indexes():
    mod = _load_e502_module()
    conn = _FakePGConn(invoice_ids=set())

    _run_upgrade(mod, conn)

    assert conn.deleted_ids == []
    assert conn.indexes == {"uq_invoices_vat_invoice", "uq_invoices_company_invoice"}
    ddl_joined = "\n".join(conn.ddl_statements)
    assert "ON invoices ( normalized_vat_number, normalized_invoice_number ) WHERE normalized_vat_number IS NOT NULL AND normalized_invoice_number IS NOT NULL;" in ddl_joined
    assert "ON invoices ( normalized_company_name, normalized_invoice_number ) WHERE normalized_vat_number IS NULL AND normalized_company_name IS NOT NULL AND normalized_invoice_number IS NOT NULL;" in ddl_joined


def test_e502_valid_historical_database_deletes_only_four_authorized_ids():
    mod = _load_e502_module()
    other_real_id = "11111111-2222-3333-4444-555555555555"
    conn = _FakePGConn(invoice_ids=set(AUTHORIZED_IDS) | {CANONICAL_ID, other_real_id})

    _run_upgrade(mod, conn)

    assert set(conn.deleted_ids) == set(AUTHORIZED_IDS)
    assert conn.invoice_ids == {CANONICAL_ID, other_real_id}
    assert conn.indexes == {"uq_invoices_vat_invoice", "uq_invoices_company_invoice"}


@pytest.mark.parametrize("present_count", [1, 2, 3])
def test_e502_partial_artifacts_abort_safely(present_count):
    mod = _load_e502_module()
    conn = _FakePGConn(invoice_ids=set(AUTHORIZED_IDS[:present_count]) | {CANONICAL_ID})

    with pytest.raises(RuntimeError, match="Partial historical artifacts detected"):
        _run_upgrade(mod, conn)

    assert conn.deleted_ids == []
    assert conn.indexes == set()


def test_e502_historical_missing_canonical_invoice_aborts():
    mod = _load_e502_module()
    conn = _FakePGConn(invoice_ids=set(AUTHORIZED_IDS))

    with pytest.raises(RuntimeError, match=f"Canonical invoice {CANONICAL_ID} not found"):
        _run_upgrade(mod, conn)

    assert conn.deleted_ids == []
    assert conn.indexes == set()


def test_e502_historical_referenced_by_jobs_aborts():
    mod = _load_e502_module()
    conn = _FakePGConn(
        invoice_ids=set(AUTHORIZED_IDS) | {CANONICAL_ID},
        job_invoice_ids=[AUTHORIZED_IDS[0]],
    )

    with pytest.raises(RuntimeError, match="jobs still reference authorized artifact IDs"):
        _run_upgrade(mod, conn)

    assert conn.deleted_ids == []
    assert conn.indexes == set()


def test_e502_unexpected_records_without_historical_state_abort():
    mod = _load_e502_module()
    unexpected_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    conn = _FakePGConn(invoice_ids={unexpected_id})

    with pytest.raises(RuntimeError, match="Unexpected invoice records found"):
        _run_upgrade(mod, conn)

    assert conn.deleted_ids == []
    assert conn.invoice_ids == {unexpected_id}
    assert conn.indexes == set()


def test_e502_repeated_downgrade_and_upgrade_on_fresh_and_historical_databases():
    mod = _load_e502_module()

    # 1. Fresh DB cycle: upgrade -> downgrade -> upgrade
    fresh_conn = _FakePGConn(invoice_ids=set())
    _run_upgrade(mod, fresh_conn)
    assert fresh_conn.indexes == {"uq_invoices_vat_invoice", "uq_invoices_company_invoice"}
    _run_downgrade(mod, fresh_conn)
    assert fresh_conn.indexes == set()
    _run_upgrade(mod, fresh_conn)
    assert fresh_conn.indexes == {"uq_invoices_vat_invoice", "uq_invoices_company_invoice"}

    # 2. Historical DB cycle: upgrade (deletes 4) -> downgrade -> re-upgrade (deletes 0, recreates indexes)
    hist_conn = _FakePGConn(invoice_ids=set(AUTHORIZED_IDS) | {CANONICAL_ID})
    _run_upgrade(mod, hist_conn)
    assert set(hist_conn.deleted_ids) == set(AUTHORIZED_IDS)
    assert hist_conn.invoice_ids == {CANONICAL_ID}
    assert hist_conn.indexes == {"uq_invoices_vat_invoice", "uq_invoices_company_invoice"}

    _run_downgrade(mod, hist_conn)
    assert hist_conn.indexes == set()

    _run_upgrade(mod, hist_conn)
    assert hist_conn.invoice_ids == {CANONICAL_ID}
    assert hist_conn.indexes == {"uq_invoices_vat_invoice", "uq_invoices_company_invoice"}
