#!/usr/bin/env python3
"""
=============================================================================
InvoiceSystem — Historical Duplicate Reconciliation Script
Stage 5.5.4A: Read-Only Dry-Run and Integrity Analysis
=============================================================================
This script audits the database and file storage to identify historical
duplicate invoices, compute normalized values, identify canonical records,
and evaluate physical file references.

STRICT SAFETY GUARANTEES:
- DRY-RUN ONLY: Never performs SQL UPDATE, DELETE, INSERT, or DDL operations.
- Non-dry-run requests are explicitly rejected with an error.
- All database operations execute in a READ-ONLY transaction.
- Preserves all unnumbered invoices (never merges or groups them).
- Preserves all orphaned physical PDF files.
=============================================================================
"""

import argparse
import datetime
import json
import os
import sys
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

import sqlalchemy as sa
from sqlalchemy import create_engine, text

# Add workspace root to sys.path
WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, WORKSPACE_ROOT)

from src.config import settings
from src.services.deduplication_service import (
    can_invoices_match,
    compute_normalized_identity,
    normalize_company_name,
    normalize_invoice_number,
    normalize_vat_number,
)


class DecimalEncoder(json.JSONEncoder):
    """Custom JSON encoder to handle Decimals, Dates, and UUIDs."""

    def default(self, obj: Any) -> Any:
        if isinstance(obj, Decimal):
            return float(obj)
        if isinstance(obj, (datetime.date, datetime.datetime)):
            return obj.isoformat()
        return super().default(obj)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="InvoiceSystem Historical Duplicate Reconciliation (Stage 5.5.4A)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Run in dry-run mode (default and only permitted mode).",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="FORBIDDEN: Modifications are strictly prohibited in Stage 5.5.4A.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="FORBIDDEN: Modifications are strictly prohibited in Stage 5.5.4A.",
    )
    parser.add_argument(
        "--output-json",
        type=str,
        default="",
        help="Path to write the detailed machine-readable JSON report.",
    )
    parser.add_argument(
        "--uploads-dir",
        type=str,
        default="uploads",
        help="Path to the uploads directory.",
    )
    return parser.parse_args()


def fetch_database_state(engine: sa.Engine) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], str]:
    """
    Fetches all invoices, jobs, and alembic version within a strictly READ-ONLY transaction.
    """
    with engine.connect() as conn:
        # Enforce read-only transaction semantics
        conn.execute(text("SET TRANSACTION READ ONLY;"))

        # 1. Check Alembic version
        alembic_res = conn.execute(text("SELECT version_num FROM alembic_version;")).fetchall()
        alembic_version = alembic_res[0][0] if alembic_res else "UNKNOWN"

        # 2. Fetch all jobs
        jobs_res = conn.execute(
            text(
                "SELECT id, status, retry_count, lease_expires_at, invoice_id, created_at "
                "FROM jobs ORDER BY created_at ASC;"
            )
        ).mappings().fetchall()
        jobs_by_invoice_id: Dict[str, Dict[str, Any]] = {}
        for job in jobs_res:
            inv_id = str(job["invoice_id"]) if job["invoice_id"] else None
            if inv_id:
                jobs_by_invoice_id[inv_id] = {
                    "job_id": str(job["id"]),
                    "status": str(job["status"]),
                    "retry_count": job["retry_count"],
                    "lease_expires_at": job["lease_expires_at"].isoformat() if job["lease_expires_at"] else None,
                    "created_at": job["created_at"].isoformat() if job["created_at"] else None,
                }

        # 3. Fetch all invoices
        invoices_res = conn.execute(
            text(
                "SELECT id, company_name, vat_number, invoice_number, "
                "invoice_date, due_date, subtotal, vat_amount, total_amount, "
                "currency, original_filename, stored_filename, file_hash, "
                "raw_text, created_at, normalized_company_name, "
                "normalized_vat_number, normalized_invoice_number "
                "FROM invoices ORDER BY created_at ASC, id ASC;"
            )
        ).mappings().fetchall()

        invoices = [dict(row) for row in invoices_res]
        # Convert UUID to string for clean serialization
        for inv in invoices:
            inv["id"] = str(inv["id"])

        return invoices, jobs_by_invoice_id, alembic_version


def inspect_uploads_directory(uploads_dir: str) -> Tuple[Set[str], Set[str]]:
    """
    Scans the uploads directory for regular files and PDFs.
    """
    if not os.path.isdir(uploads_dir):
        return set(), set()

    all_regular_files = set()
    pdf_files = set()

    for entry in os.scandir(uploads_dir):
        if entry.is_file(follow_symlinks=False):
            all_regular_files.add(entry.name)
            if entry.name.lower().endswith(".pdf"):
                pdf_files.add(entry.name)

    return all_regular_files, pdf_files


def calculate_completeness_score(inv: Dict[str, Any]) -> int:
    """Calculates data completeness score for tie-breaking canonical candidates."""
    fields = [
        inv.get("total_amount"),
        inv.get("subtotal"),
        inv.get("vat_amount"),
        inv.get("vat_number"),
        inv.get("company_name"),
        inv.get("invoice_date"),
        inv.get("due_date"),
        inv.get("currency"),
        inv.get("original_filename"),
        inv.get("stored_filename"),
        inv.get("file_hash"),
    ]
    return sum(1 for f in fields if f is not None and str(f).strip() != "")


def perform_reconciliation_audit(
    invoices: List[Dict[str, Any]],
    jobs_by_invoice_id: Dict[str, Dict[str, Any]],
    all_uploads_files: Set[str],
) -> Dict[str, Any]:
    """
    Audits invoices against deduplication rules, identifying:
    - Unnumbered invoices (preserved, never merged)
    - Duplicate groups (with proposed canonical and candidate duplicates)
    - Unique invoices
    - File storage references, shared files, missing files, and orphaned files.
    """
    # 1. Compute normalized identity for every invoice
    for inv in invoices:
        identity = compute_normalized_identity(
            company_name=inv.get("company_name"),
            vat_number=inv.get("vat_number"),
            invoice_number=inv.get("invoice_number"),
        )
        inv["computed_norm_company"] = identity.company_name
        inv["computed_norm_vat"] = identity.vat_number
        inv["computed_norm_invoice"] = identity.invoice_number

        # Check job linkage
        inv["linked_job"] = jobs_by_invoice_id.get(inv["id"])

        # Check physical file existence
        stored_file = inv.get("stored_filename")
        inv["stored_file_exists"] = bool(stored_file and stored_file in all_uploads_files)
        inv["completeness_score"] = calculate_completeness_score(inv)

    # 2. Partition into unnumbered and numbered invoices
    unnumbered_invoices: List[Dict[str, Any]] = []
    numbered_invoices: List[Dict[str, Any]] = []

    for inv in invoices:
        if not inv["computed_norm_invoice"]:
            unnumbered_invoices.append(inv)
        else:
            numbered_invoices.append(inv)

    # 3. Group numbered invoices using can_invoices_match
    # Maintain equivalence clusters
    clusters: List[List[Dict[str, Any]]] = []

    for inv in numbered_invoices:
        matched_cluster = None
        for cluster in clusters:
            representative = cluster[0]
            if can_invoices_match(
                company_a=representative["computed_norm_company"],
                vat_a=representative["computed_norm_vat"],
                inv_num_a=representative["computed_norm_invoice"],
                company_b=inv["computed_norm_company"],
                vat_b=inv["computed_norm_vat"],
                inv_num_b=inv["computed_norm_invoice"],
                normalize=False,
            ):
                matched_cluster = cluster
                break

        if matched_cluster is not None:
            matched_cluster.append(inv)
        else:
            clusters.append([inv])

    duplicate_groups: List[Dict[str, Any]] = []
    unique_numbered_invoices: List[Dict[str, Any]] = []

    for cluster in clusters:
        if len(cluster) == 1:
            unique_numbered_invoices.append(cluster[0])
            continue

        # Multiple records matched -> Duplicate Group
        # Select canonical record using deterministic priority:
        # 1. Has linked job (MUST retain to preserve job foreign key)
        # 2. Physical file exists on disk (avoid keeping a record whose file was lost)
        # 3. Earliest created_at (ASC)
        # 4. Highest completeness score
        # 5. ID tie-break (ASC)
        sorted_candidates = sorted(
            cluster,
            key=lambda x: (
                0 if x["linked_job"] is not None else 1,
                0 if x["stored_file_exists"] else 1,
                x["created_at"],
                -x["completeness_score"],
                x["id"],
            ),
        )

        canonical = sorted_candidates[0]
        duplicates = sorted_candidates[1:]

        # Formulate clear rationale
        rationale_reasons = []
        if canonical["linked_job"] is not None:
            rationale_reasons.append(f"Linked to tracking Job {canonical['linked_job']['job_id']}")
        if canonical["stored_file_exists"]:
            missing_count = sum(1 for d in duplicates if not d["stored_file_exists"])
            if missing_count > 0:
                rationale_reasons.append(f"Physical file exists on disk (avoids {missing_count} record(s) with missing files)")
            else:
                rationale_reasons.append("Physical file exists on disk")
        rationale_reasons.append(f"Earliest created record in group (created {canonical['created_at']})")

        group_summary = {
            "group_identity": {
                "normalized_company": canonical["computed_norm_company"],
                "normalized_vat": canonical["computed_norm_vat"],
                "normalized_invoice": canonical["computed_norm_invoice"],
            },
            "total_records_in_group": len(cluster),
            "duplicate_candidates_count": len(duplicates),
            "canonical_record": {
                "id": canonical["id"],
                "company_name": canonical["company_name"],
                "vat_number": canonical["vat_number"],
                "invoice_number": canonical["invoice_number"],
                "total_amount": canonical["total_amount"],
                "currency": canonical["currency"],
                "original_filename": canonical["original_filename"],
                "stored_filename": canonical["stored_filename"],
                "file_hash": canonical["file_hash"],
                "created_at": canonical["created_at"],
                "stored_file_exists": canonical["stored_file_exists"],
                "has_job": canonical["linked_job"] is not None,
                "selection_rationale": "; ".join(rationale_reasons),
            },
            "duplicate_candidates": [
                {
                    "id": d["id"],
                    "company_name": d["company_name"],
                    "vat_number": d["vat_number"],
                    "invoice_number": d["invoice_number"],
                    "total_amount": d["total_amount"],
                    "currency": d["currency"],
                    "original_filename": d["original_filename"],
                    "stored_filename": d["stored_filename"],
                    "file_hash": d["file_hash"],
                    "created_at": d["created_at"],
                    "stored_file_exists": d["stored_file_exists"],
                    "has_job": d["linked_job"] is not None,
                }
                for d in duplicates
            ],
        }
        duplicate_groups.append(group_summary)

    # 4. File system cross-reference analysis
    referenced_files_map: Dict[str, List[str]] = {}
    missing_referenced_files: Dict[str, List[str]] = {}

    for inv in invoices:
        sf = inv.get("stored_filename")
        if sf:
            referenced_files_map.setdefault(sf, []).append(inv["id"])
            if sf not in all_uploads_files:
                missing_referenced_files.setdefault(sf, []).append(inv["id"])

    # Shared files: files referenced by more than 1 invoice
    shared_files = {
        fname: inv_ids for fname, inv_ids in referenced_files_map.items() if len(inv_ids) > 1
    }

    # Orphaned files: files in uploads/ not referenced by any invoice
    orphaned_files = sorted(list(all_uploads_files - set(referenced_files_map.keys())))

    # Total counts verification
    total_duplicate_candidates = sum(g["duplicate_candidates_count"] for g in duplicate_groups)
    total_canonical_records = len(duplicate_groups) + len(unique_numbered_invoices) + len(unnumbered_invoices)

    return {
        "summary": {
            "total_invoices": len(invoices),
            "total_jobs": len(jobs_by_invoice_id),
            "total_regular_files_in_uploads": len(all_uploads_files),
            "duplicate_groups_count": len(duplicate_groups),
            "total_duplicate_candidates": total_duplicate_candidates,
            "total_canonical_records": total_canonical_records,
            "unique_numbered_invoices_count": len(unique_numbered_invoices),
            "unnumbered_invoices_count": len(unnumbered_invoices),
            "distinct_referenced_files": len(referenced_files_map),
            "physical_referenced_files_present": len(referenced_files_map) - len(missing_referenced_files),
            "missing_referenced_files_count": len(missing_referenced_files),
            "orphaned_files_count": len(orphaned_files),
        },
        "duplicate_groups": duplicate_groups,
        "unique_numbered_invoices": [
            {
                "id": u["id"],
                "company_name": u["company_name"],
                "vat_number": u["vat_number"],
                "invoice_number": u["invoice_number"],
                "normalized_identity": {
                    "company": u["computed_norm_company"],
                    "vat": u["computed_norm_vat"],
                    "invoice": u["computed_norm_invoice"],
                },
                "total_amount": u["total_amount"],
                "currency": u["currency"],
                "original_filename": u["original_filename"],
                "stored_filename": u["stored_filename"],
                "has_job": u["linked_job"] is not None,
                "stored_file_exists": u["stored_file_exists"],
                "created_at": u["created_at"],
            }
            for u in unique_numbered_invoices
        ],
        "unnumbered_invoices_preserved": [
            {
                "id": u["id"],
                "company_name": u["company_name"],
                "invoice_number": u["invoice_number"],
                "total_amount": u["total_amount"],
                "currency": u["currency"],
                "stored_filename": u["stored_filename"],
                "has_job": u["linked_job"] is not None,
                "reason_preserved": "Unnumbered invoice (invoice_number is missing/unreliable); protected from semantic deduplication merging.",
            }
            for u in unnumbered_invoices
        ],
        "file_storage_analysis": {
            "total_uploads_files": len(all_uploads_files),
            "distinct_files_in_db": len(referenced_files_map),
            "shared_files": {
                fname: {"reference_count": len(invs), "invoice_ids": invs}
                for fname, invs in shared_files.items()
            },
            "missing_referenced_files": {
                fname: {"referenced_by_invoices": invs}
                for fname, invs in missing_referenced_files.items()
            },
            "orphaned_files_count": len(orphaned_files),
            "orphaned_files_sample": orphaned_files[:10],
        },
    }


def print_reconciliation_report(report: Dict[str, Any], alembic_version: str) -> None:
    s = report["summary"]
    print("=" * 80)
    print("INVOICESYSTEM — HISTORICAL DUPLICATE RECONCILIATION AUDIT (STAGE 5.5.4A)")
    print("=" * 80)
    print(f"Execution Mode:             STRICT DRY-RUN (Read-Only)")
    print(f"Alembic Current Revision:   {alembic_version}")
    print(f"Total Invoices in DB:       {s['total_invoices']}")
    print(f"Total Jobs in DB:           {s['total_jobs']}")
    print(f"Total Files in uploads/:    {s['total_regular_files_in_uploads']}")
    print("-" * 80)
    print("DEDUPLICATION BREAKDOWN:")
    print(f"  • Duplicate Groups Identified:     {s['duplicate_groups_count']}")
    print(f"  • Historical Duplicate Candidates: {s['total_duplicate_candidates']}")
    print(f"  • Expected Canonical Records:      {s['total_canonical_records']}")
    print(f"      - From Duplicate Groups:       {s['duplicate_groups_count']}")
    print(f"      - Unique Numbered Invoices:    {s['unique_numbered_invoices_count']}")
    print(f"      - Unnumbered Invoices:         {s['unnumbered_invoices_count']} (PROTECTED / NEVER MERGED)")
    print("-" * 80)
    print("FILE STORAGE INTEGRITY:")
    print(f"  • Distinct Stored Files in DB:     {s['distinct_referenced_files']}")
    print(f"  • Physical Files Present on Disk:  {s['physical_referenced_files_present']}")
    print(f"  • Missing Referenced Files:        {s['missing_referenced_files_count']}")
    print(f"  • Orphaned Files in uploads/:      {s['orphaned_files_count']} (PROTECTED / PRESERVED)")
    print("=" * 80)

    print("\n[PROPOSED DUPLICATE GROUPS & CANONICAL ASSIGNMENT]")
    for idx, grp in enumerate(report["duplicate_groups"], 1):
        gid = grp["group_identity"]
        canon = grp["canonical_record"]
        print(f"\nGroup {idx}: Company '{gid['normalized_company']}' | VAT '{gid['normalized_vat']}' | Inv# '{gid['normalized_invoice']}'")
        print(f"  Total Records: {grp['total_records_in_group']} (1 Canonical + {grp['duplicate_candidates_count']} Duplicates)")
        print(f"  --> CANONICAL: ID {canon['id']}")
        print(f"      Created: {canon['created_at']} | Stored File: {canon['stored_filename']} (Exists: {canon['stored_file_exists']})")
        print(f"      Rationale: {canon['selection_rationale']}")
        print("  --> DUPLICATE CANDIDATES TO RECONCILE:")
        for dup in grp["duplicate_candidates"]:
            print(f"      • ID {dup['id']} | Created: {dup['created_at']} | Stored: {dup['stored_filename']} (Exists: {dup['stored_file_exists']})")

    print("\n" + "=" * 80)
    print("[UNNUMBERED INVOICES — 100% PRESERVED]")
    for unnum in report["unnumbered_invoices_preserved"]:
        print(f"  • ID {unnum['id']} | Vendor: '{unnum['company_name']}' | Has Job: {unnum['has_job']} | File: {unnum['stored_filename']}")

    print("\n" + "=" * 80)
    print("[MISSING PHYSICAL FILES IN LIVE DB]")
    missing = report["file_storage_analysis"]["missing_referenced_files"]
    if missing:
        for fname, data in missing.items():
            print(f"  • Missing File: {fname}")
            print(f"    Referenced by {len(data['referenced_by_invoices'])} invoice(s): {', '.join(data['referenced_by_invoices'])}")
    else:
        print("  None. All referenced files exist on disk.")

    print("\n" + "=" * 80)
    print("[SHARED PHYSICAL FILES IN LIVE DB]")
    shared = report["file_storage_analysis"]["shared_files"]
    for fname, data in shared.items():
        print(f"  • Shared File: {fname} (Referenced {data['reference_count']} times)")
        print(f"    Invoices: {', '.join(data['invoice_ids'])}")

    print("=" * 80)
    print("STRICT DRY-RUN COMPLETE. ZERO RECORDS OR FILES WERE MODIFIED OR DELETED.")
    print("=" * 80)


def main() -> int:
    args = parse_arguments()

    # Safety Barrier: Explicitly reject non-dry-run requests
    if args.execute or args.apply:
        sys.stderr.write(
            "FATAL ERROR: Modifications are strictly forbidden in Stage 5.5.4A.\n"
            "This script operates exclusively in read-only dry-run mode.\n"
            "Aborting execution.\n"
        )
        return 1

    # Connect to database using settings
    engine = create_engine(settings.SYNC_DATABASE_URL, pool_pre_ping=True)

    # 1. Fetch DB state
    invoices, jobs_by_inv_id, alembic_version = fetch_database_state(engine)

    # 2. Inspect uploads directory
    uploads_dir = os.path.abspath(args.uploads_dir)
    all_uploads_files, pdf_files = inspect_uploads_directory(uploads_dir)

    # 3. Perform audit
    report = perform_reconciliation_audit(invoices, jobs_by_inv_id, all_uploads_files)

    # 4. Print formatted terminal output
    print_reconciliation_report(report, alembic_version)

    # 5. Output JSON if requested or default to backup dir
    output_json_path = args.output_json
    if not output_json_path:
        # Default to latest backup directory if present, else reports/
        output_json_path = "backups/stage_5_5_4A_20261109_000037/reconciliation_report.json"

    os.makedirs(os.path.dirname(os.path.abspath(output_json_path)), exist_ok=True)
    with open(output_json_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "audit_timestamp": datetime.datetime.now().isoformat(),
                "alembic_version": alembic_version,
                "report": report,
            },
            f,
            indent=2,
            cls=DecimalEncoder,
        )
    print(f"\n[INFO] Detailed JSON audit report written to: {output_json_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

