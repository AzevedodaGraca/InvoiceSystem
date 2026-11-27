#!/usr/bin/env python3
"""
=============================================================================
InvoiceSystem — Backup & Recovery CLI (Stage 6.2)
=============================================================================
Usage:
  .venv/bin/python scripts/backup.py create
  .venv/bin/python scripts/backup.py list
  .venv/bin/python scripts/backup.py verify [--backup-id <id>]
  .venv/bin/python scripts/backup.py cleanup --dry-run [--keep N]
  .venv/bin/python scripts/backup.py cleanup --execute [--keep N]
  .venv/bin/python scripts/backup.py restore-test [--backup-id <id>]
=============================================================================
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

# Ensure workspace root is on sys.path
WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, WORKSPACE_ROOT)

from src.config import settings
from src.services.backup_service import (
    BackupError,
    cleanup_backups,
    create_backup_set,
    list_backups,
    list_managed_backup_dirs,
    restore_test_backup_set,
    verify_backup_set,
)


def _resolve_target_backup_dir(backup_root: Path, backup_id: Optional[str]) -> Optional[Path]:
    if backup_id:
        candidate = (backup_root / backup_id).resolve()
        try:
            candidate.relative_to(backup_root.resolve())
        except ValueError:
            print(f"[ERROR] Invalid backup ID: {backup_id}", file=sys.stderr)
            return None
        if not candidate.is_dir():
            print(f"[ERROR] Backup set not found: {backup_id}", file=sys.stderr)
            return None
        return candidate

    managed = list_managed_backup_dirs(backup_root)
    if not managed:
        print(f"[ERROR] No managed backup sets found in {backup_root}", file=sys.stderr)
        return None
    return managed[0]


def cmd_create(args: argparse.Namespace) -> int:
    backup_root = Path(args.backup_dir or settings.BACKUP_DIR)
    try:
        manifest = create_backup_set(backup_root=backup_root)
    except BackupError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    db = manifest["database"]
    docs = manifest["documents"]
    print(f"[OK] Backup set created: {manifest['backup_id']}")
    print(f"     Created (UTC) : {manifest['created_at_utc']}")
    print(f"     Status        : {manifest['status']}")
    print(f"     Database dump : {db['filename']} ({db['size_bytes']} bytes, sha256={db['sha256'][:16]}...)")
    print(
        f"     Documents tar : {docs['filename']} ({docs['size_bytes']} bytes, "
        f"uploads={docs['uploads_file_count']}, quarantine={docs['quarantine_file_count']}, "
        f"sha256={docs['sha256'][:16]}...)"
    )
    print(f"     Encryption    : {manifest['encryption']['status']}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    backup_root = Path(args.backup_dir or settings.BACKUP_DIR)
    items = list_backups(backup_root=backup_root)
    if not items:
        print("No managed backup sets found.")
        return 0

    print(f"Managed backup sets in {backup_root} ({len(items)} total):")
    for item in items:
        print(
            f"  - {item['backup_id']} | status={item['status']} | "
            f"created={item.get('created_at_utc') or 'N/A'} | "
            f"db={item.get('db_size_bytes')}B | docs={item.get('docs_size_bytes')}B"
        )
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    backup_root = Path(args.backup_dir or settings.BACKUP_DIR)
    target_dir = _resolve_target_backup_dir(backup_root, args.backup_id)
    if not target_dir:
        return 1

    vres = verify_backup_set(target_dir, check_pg_structure=not args.skip_pg_structure)
    if vres.valid:
        print(f"[OK] Backup set verified: {vres.backup_id} (status={vres.status})")
        return 0

    print(f"[FAILED] Backup verification failed for {vres.backup_id}:", file=sys.stderr)
    for err in vres.errors:
        print(f"  - {err}", file=sys.stderr)
    return 1


def cmd_cleanup(args: argparse.Namespace) -> int:
    backup_root = Path(args.backup_dir or settings.BACKUP_DIR)
    # Require explicit --execute to delete; default to safe dry-run
    dry_run = not args.execute
    plan = cleanup_backups(
        backup_root=backup_root,
        keep_count=args.keep,
        dry_run=dry_run,
    )

    mode_label = "DRY-RUN (no files deleted)" if plan.dry_run else "EXECUTE"
    print(f"Backup Retention Cleanup [{mode_label}] — keep={plan.keep_count}")
    print(f"  Total managed sets       : {plan.total_managed}")
    print(f"  Valid COMPLETE sets      : {len(plan.valid_complete)}")
    print(f"  Invalid/Incomplete (kept): {len(plan.invalid_or_incomplete)}")
    print(f"  Retained valid sets      : {len(plan.retained)}")
    print(f"  Eligible for deletion    : {len(plan.eligible_for_deletion)}")
    for bid in plan.eligible_for_deletion:
        prefix = "Deleted" if not plan.dry_run else "Would delete"
        print(f"    - {prefix}: {bid}")
    return 0


def cmd_restore_test(args: argparse.Namespace) -> int:
    backup_root = Path(args.backup_dir or settings.BACKUP_DIR)
    target_dir = _resolve_target_backup_dir(backup_root, args.backup_id)
    if not target_dir:
        return 1

    res = restore_test_backup_set(
        target_dir,
        test_database_restore=not args.documents_only,
    )

    if res.success:
        print(f"[OK] Isolated restore validation PASSED for: {res.backup_id}")
        print(f"     Integrity check       : PASSED")
        print(
            f"     Documents extracted   : uploads={res.extracted_uploads_count}, "
            f"quarantine={res.extracted_quarantine_count}"
        )
        if res.db_restored:
            print(f"     Temp DB tested        : {res.temp_db_name} (dropped after test)")
            print(f"     Alembic revision      : {res.restored_alembic_revision}")
            print(
                f"     Restored row counts   : invoices={res.restored_invoice_count}, "
                f"jobs={res.restored_job_count}"
            )
            print(f"     Invoices indexes      : {', '.join(res.restored_indexes)}")
        return 0

    print(f"[FAILED] Restore validation failed for {res.backup_id}:", file=sys.stderr)
    for err in res.errors:
        print(f"  - {err}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup.py",
        description="InvoiceSystem Database & Document Backup and Recovery CLI",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="Override backup root directory (defaults to BACKUP_DIR from settings).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create a new complete database + documents backup set.")
    p_create.set_defaults(func=cmd_create)

    p_list = sub.add_parser("list", help="List all managed backup sets.")
    p_list.set_defaults(func=cmd_list)

    p_verify = sub.add_parser("verify", help="Verify manifest, sizes, SHA-256 checksums, and structure.")
    p_verify.add_argument("--backup-id", default=None, help="Backup set ID (defaults to latest).")
    p_verify.add_argument("--skip-pg-structure", action="store_true", help="Skip pg_restore -l check.")
    p_verify.set_defaults(func=cmd_verify)

    p_cleanup = sub.add_parser("cleanup", help="Apply retention policy to managed backup sets.")
    p_cleanup.add_argument("--dry-run", action="store_true", help="Report eligible backups without deleting (default).")
    p_cleanup.add_argument("--execute", action="store_true", help="Actually delete expired valid backup sets.")
    p_cleanup.add_argument("--keep", type=int, default=None, help="Number of recent valid backup sets to keep.")
    p_cleanup.set_defaults(func=cmd_cleanup)

    p_restore = sub.add_parser("restore-test", help="Run isolated restore validation into temp dir and temp DB.")
    p_restore.add_argument("--backup-id", default=None, help="Backup set ID (defaults to latest).")
    p_restore.add_argument("--documents-only", action="store_true", help="Skip temporary PostgreSQL restore.")
    p_restore.set_defaults(func=cmd_restore_test)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
