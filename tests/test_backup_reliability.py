import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.services.backup_service import (
    BackupError,
    _safe_extract_tar,
    cleanup_backups,
    compute_file_sha256,
    create_backup_set,
    create_database_dump,
    create_documents_archive,
    list_backups,
    restore_test_backup_set,
    verify_backup_set,
)


def _make_valid_managed_backup(
    backup_root: Path,
    backup_id: str,
    uploads_files: dict = None,
    quarantine_files: dict = None,
    db_bytes: bytes = b"PGDMP-synthetic-valid-dump-content",
    status: str = "COMPLETE",
) -> Path:
    """Helper to build a synthetic managed backup set inside an isolated temp directory."""
    bdir = backup_root / backup_id
    bdir.mkdir(parents=True, exist_ok=True)

    ts = backup_id.replace("invoicesystem_backup_", "")
    db_name = f"invoicesystem_db_{ts}.dump"
    docs_name = f"invoicesystem_documents_{ts}.tar.gz"

    db_path = bdir / db_name
    db_path.write_bytes(db_bytes)

    with tempfile.TemporaryDirectory() as src_tmp:
        src_root = Path(src_tmp)
        u_dir = src_root / "uploads"
        q_dir = src_root / "quarantine"
        u_dir.mkdir()
        q_dir.mkdir()
        for rel, content in (uploads_files or {"a.pdf": b"%PDF-1.4 A"}).items():
            p = u_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
        for rel, content in (quarantine_files or {"q1.pdf": b"%PDF-1.4 Q"}).items():
            p = q_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)

        docs_meta = create_documents_archive(
            bdir / docs_name,
            uploads_dir=u_dir,
            quarantine_dir=q_dir,
            backup_root=backup_root,
        )

    manifest = {
        "backup_id": backup_id,
        "created_at_utc": "2026-11-27T12:00:00Z",
        "backup_version": "1.0",
        "status": status,
        "encryption": {"enabled": False, "status": "unencrypted_local_only"},
        "database": {
            "filename": db_name,
            "size_bytes": db_path.stat().st_size,
            "sha256": compute_file_sha256(db_path),
            "status": status,
        },
        "documents": docs_meta,
    }
    (bdir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return bdir


class TestBackupReliability(unittest.TestCase):
    """
    Stage 6.2 — Comprehensive Database & Document Backup Reliability Tests.
    All tests run strictly in isolated temporary directories and never touch
    real user uploads/, quarantine/, backups/, or live database records.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="invoicesystem_backup_unit_")
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.quarantine_dir = self.root / "quarantine"
        self.backup_dir = self.root / "backups"
        self.uploads_dir.mkdir()
        self.quarantine_dir.mkdir()
        self.backup_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    # -------------------------------------------------------------------------
    # 1. PostgreSQL Backup Unit Tests
    # -------------------------------------------------------------------------

    def test_01_pg_dump_success_atomic_and_no_overwrite(self):
        target = self.backup_dir / "invoicesystem_db_20261127_120000.dump"

        def fake_pg_dump(db_info, temp_path, docker_service=None):
            self.assertTrue(str(temp_path).endswith(".tmp"))
            temp_path.write_bytes(b"PGDMP-valid-custom-dump-bytes")

        with patch("src.services.backup_service._run_pg_dump_to_file", side_effect=fake_pg_dump), \
             patch("src.services.backup_service.verify_pg_dump_structure", return_value=["1; TABLE invoices"]):
            meta = create_database_dump(target)

        self.assertTrue(target.is_file())
        self.assertFalse(target.with_suffix(".dump.tmp").exists())
        self.assertEqual(meta["status"], "COMPLETE")
        self.assertEqual(meta["size_bytes"], len(b"PGDMP-valid-custom-dump-bytes"))
        self.assertEqual(meta["sha256"], compute_file_sha256(target))

        # Refuses to overwrite existing dump
        with self.assertRaises(BackupError):
            create_database_dump(target)

    def test_02_pg_dump_unavailable_or_empty_cleans_temp_file(self):
        target_fail = self.backup_dir / "fail.dump"
        with patch(
            "src.services.backup_service._run_pg_dump_to_file",
            side_effect=BackupError("PostgreSQL unavailable"),
        ):
            with self.assertRaises(BackupError):
                create_database_dump(target_fail)
        self.assertFalse(target_fail.exists())
        self.assertFalse(target_fail.with_suffix(".dump.tmp").exists())

        # Empty dump rejected
        target_empty = self.backup_dir / "empty.dump"

        def write_empty(db_info, temp_path, docker_service=None):
            temp_path.write_bytes(b"")

        with patch("src.services.backup_service._run_pg_dump_to_file", side_effect=write_empty):
            with self.assertRaises(BackupError):
                create_database_dump(target_empty)
        self.assertFalse(target_empty.exists())
        self.assertFalse(target_empty.with_suffix(".dump.tmp").exists())

    # -------------------------------------------------------------------------
    # 2. Document Archive Backup Tests
    # -------------------------------------------------------------------------

    def test_03_documents_archive_preserves_structure_counts_and_skips_temps(self):
        (self.uploads_dir / "inv1.pdf").write_bytes(b"%PDF-1.4 invoice 1")
        (self.uploads_dir / "inv2.pdf").write_bytes(b"%PDF-1.4 invoice 2")
        (self.uploads_dir / "partial.pdf.tmp").write_bytes(b"temp-ignore")
        (self.uploads_dir / ".DS_Store").write_bytes(b"mac-ignore")
        sub_q = self.quarantine_dir / "stage_5_5_4B"
        sub_q.mkdir()
        (sub_q / "dup1.pdf").write_bytes(b"%PDF-1.4 dup 1")

        archive_path = self.backup_dir / "invoicesystem_documents_20261127_120000.tar.gz"
        meta = create_documents_archive(
            archive_path,
            uploads_dir=self.uploads_dir,
            quarantine_dir=self.quarantine_dir,
            backup_root=self.backup_dir,
        )

        self.assertTrue(archive_path.is_file())
        self.assertEqual(meta["uploads_file_count"], 2)
        self.assertEqual(meta["quarantine_file_count"], 1)
        self.assertEqual(meta["total_file_count"], 3)
        self.assertEqual(meta["source_directories"], ["uploads", "quarantine"])

        # Verify archive members
        with tarfile.open(archive_path, "r:gz") as tar:
            names = set(tar.getnames())
        self.assertIn("uploads/inv1.pdf", names)
        self.assertIn("uploads/inv2.pdf", names)
        self.assertIn("quarantine/stage_5_5_4B/dup1.pdf", names)
        self.assertNotIn("uploads/partial.pdf.tmp", names)
        self.assertNotIn("uploads/.DS_Store", names)

        # Source files untouched
        self.assertEqual((self.uploads_dir / "inv1.pdf").read_bytes(), b"%PDF-1.4 invoice 1")
        self.assertEqual((sub_q / "dup1.pdf").read_bytes(), b"%PDF-1.4 dup 1")

    def test_04_documents_archive_handles_empty_source_dirs_and_cleans_on_failure(self):
        archive_path = self.backup_dir / "empty_docs.tar.gz"
        meta = create_documents_archive(
            archive_path,
            uploads_dir=self.uploads_dir,
            quarantine_dir=self.quarantine_dir,
            backup_root=self.backup_dir,
        )
        self.assertTrue(archive_path.is_file())
        self.assertEqual(meta["uploads_file_count"], 0)
        self.assertEqual(meta["quarantine_file_count"], 0)

        # Simulated failure cleans temporary file
        fail_path = self.backup_dir / "fail_docs.tar.gz"
        with patch("tarfile.open", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                create_documents_archive(
                    fail_path,
                    uploads_dir=self.uploads_dir,
                    quarantine_dir=self.quarantine_dir,
                    backup_root=self.backup_dir,
                )
        self.assertFalse(fail_path.exists())
        self.assertFalse(fail_path.with_suffix(".gz.tmp").exists())

    # -------------------------------------------------------------------------
    # 3. Manifest & Integrity Verification Tests
    # -------------------------------------------------------------------------

    def test_05_create_backup_set_manifest_and_integrity_checks(self):
        (self.uploads_dir / "doc1.pdf").write_bytes(b"%PDF-1.4 doc1")
        (self.quarantine_dir / "q1.pdf").write_bytes(b"%PDF-1.4 q1")

        def fake_pg_dump(db_info, temp_path, docker_service=None):
            temp_path.write_bytes(b"PGDMP-test-payload")

        with patch("src.services.backup_service._run_pg_dump_to_file", side_effect=fake_pg_dump), \
             patch("src.services.backup_service.verify_pg_dump_structure", return_value=["1; TABLE invoices"]):
            manifest = create_backup_set(
                backup_root=self.backup_dir,
                uploads_dir=self.uploads_dir,
                quarantine_dir=self.quarantine_dir,
            )

        self.assertEqual(manifest["status"], "COMPLETE")
        self.assertEqual(manifest["documents"]["uploads_file_count"], 1)
        self.assertEqual(manifest["documents"]["quarantine_file_count"], 1)
        # Ensure no credentials/secrets appear in manifest
        manifest_text = json.dumps(manifest)
        self.assertNotIn("postgres:postgres", manifest_text)
        self.assertNotIn("SESSION_SECRET_KEY", manifest_text)

        bdir = self.backup_dir / manifest["backup_id"]
        vres = verify_backup_set(bdir, check_pg_structure=False)
        self.assertTrue(vres.valid, f"Expected valid backup, got errors: {vres.errors}")

        # Tamper with DB dump -> size & SHA-256 mismatch detected
        db_file = bdir / manifest["database"]["filename"]
        db_file.write_bytes(b"TAMPERED-CONTENT-DIFF-SIZE")
        vres_tampered = verify_backup_set(bdir, check_pg_structure=False)
        self.assertFalse(vres_tampered.valid)
        self.assertTrue(any("Size mismatch" in e or "SHA-256" in e for e in vres_tampered.errors))

        # Delete DB dump -> missing file detected
        db_file.unlink()
        vres_missing = verify_backup_set(bdir, check_pg_structure=False)
        self.assertFalse(vres_missing.valid)
        self.assertTrue(any("Missing database file" in e for e in vres_missing.errors))

    def test_06_incomplete_backup_marked_and_rejected(self):
        (self.uploads_dir / "doc1.pdf").write_bytes(b"%PDF-1.4 doc1")
        with patch(
            "src.services.backup_service._run_pg_dump_to_file",
            side_effect=BackupError("connection refused"),
        ):
            with self.assertRaises(BackupError):
                create_backup_set(
                    backup_root=self.backup_dir,
                    uploads_dir=self.uploads_dir,
                    quarantine_dir=self.quarantine_dir,
                )

        items = list_backups(self.backup_dir)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "INCOMPLETE")

        bdir = self.backup_dir / items[0]["backup_id"]
        vres = verify_backup_set(bdir, check_pg_structure=False)
        self.assertFalse(vres.valid)

    # -------------------------------------------------------------------------
    # 4. Retention Policy Tests
    # -------------------------------------------------------------------------

    def test_07_retention_dry_run_execute_and_safety_guards(self):
        # Create an unmanaged historical directory that must NEVER be touched
        legacy_dir = self.backup_dir / "stage_5_5_4A_20261109_000037"
        legacy_dir.mkdir()
        (legacy_dir / "keep.txt").write_text("historical")

        # Create 3 valid managed backups and 1 incomplete managed backup
        _make_valid_managed_backup(self.backup_dir, "invoicesystem_backup_20261101_100000")
        _make_valid_managed_backup(self.backup_dir, "invoicesystem_backup_20261102_100000")
        _make_valid_managed_backup(self.backup_dir, "invoicesystem_backup_20261103_100000")
        _make_valid_managed_backup(
            self.backup_dir,
            "invoicesystem_backup_20261104_100000",
            status="INCOMPLETE",
        )

        # Dry-run with keep=2: should identify oldest valid (20261101) but delete NOTHING
        plan_dry = cleanup_backups(self.backup_dir, keep_count=2, dry_run=True)
        self.assertEqual(len(plan_dry.retained), 2)
        self.assertEqual(plan_dry.eligible_for_deletion, ["invoicesystem_backup_20261101_100000"])
        self.assertEqual(plan_dry.invalid_or_incomplete, ["invoicesystem_backup_20261104_100000"])
        self.assertEqual(plan_dry.deleted, [])
        self.assertTrue((self.backup_dir / "invoicesystem_backup_20261101_100000").exists())

        # Execute with keep=2: deletes ONLY 20261101; keeps 20261103, 20261102, incomplete 20261104, and legacy dir
        plan_exec = cleanup_backups(self.backup_dir, keep_count=2, dry_run=False)
        self.assertEqual(plan_exec.deleted, ["invoicesystem_backup_20261101_100000"])
        self.assertFalse((self.backup_dir / "invoicesystem_backup_20261101_100000").exists())
        self.assertTrue((self.backup_dir / "invoicesystem_backup_20261102_100000").exists())
        self.assertTrue((self.backup_dir / "invoicesystem_backup_20261103_100000").exists())
        self.assertTrue((self.backup_dir / "invoicesystem_backup_20261104_100000").exists())
        self.assertTrue(legacy_dir.exists())

        # Never delete the only known valid backup even if keep_count=0
        plan_keep1 = cleanup_backups(self.backup_dir, keep_count=1, dry_run=False)
        self.assertEqual(plan_keep1.deleted, ["invoicesystem_backup_20261102_100000"])
        plan_zero = cleanup_backups(self.backup_dir, keep_count=0, dry_run=False)
        self.assertEqual(plan_zero.keep_count, 1)
        self.assertEqual(plan_zero.deleted, [])
        self.assertTrue((self.backup_dir / "invoicesystem_backup_20261103_100000").exists())

    # -------------------------------------------------------------------------
    # 5. Restore Validation Tests (Documents + Corrupted Archive + Traversal)
    # -------------------------------------------------------------------------

    def test_08_restore_test_documents_and_corrupted_archive_detection(self):
        bdir = _make_valid_managed_backup(
            self.backup_dir,
            "invoicesystem_backup_20261127_150000",
            uploads_files={"u1.pdf": b"%PDF-1.4 U1", "u2.pdf": b"%PDF-1.4 U2"},
            quarantine_files={"q1.pdf": b"%PDF-1.4 Q1"},
        )

        # Valid isolated document restore test
        res = restore_test_backup_set(bdir, test_database_restore=False)
        self.assertTrue(res.success, f"Restore test failed: {res.errors}")
        self.assertTrue(res.documents_restored)
        self.assertEqual(res.extracted_uploads_count, 2)
        self.assertEqual(res.extracted_quarantine_count, 1)

        # Corrupt the tar.gz file -> detected and rejected
        docs_tar = bdir / "invoicesystem_documents_20261127_150000.tar.gz"
        docs_tar.write_bytes(b"not-a-valid-gzip-archive")
        res_bad = restore_test_backup_set(bdir, test_database_restore=False)
        self.assertFalse(res_bad.success)
        self.assertFalse(res_bad.verification_passed)

    def test_09_safe_extract_tar_rejects_path_traversal(self):
        bad_tar = self.root / "traversal.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tar:
            info = tarfile.TarInfo(name="../escape.txt")
            data = b"malicious"
            info.size = len(data)
            import io
            tar.addfile(info, io.BytesIO(data))

        extract_dest = self.root / "extract"
        extract_dest.mkdir()
        with self.assertRaises(BackupError):
            _safe_extract_tar(bad_tar, extract_dest)

    def test_10_live_isolated_database_restore_validation(self):
        """
        End-to-end isolated PostgreSQL dump + restore validation into a temporary
        database (`invoicesystem_restore_test_*`) that is dropped immediately after.
        Never touches real uploads/, quarantine/, or live invoice_db data.
        """
        (self.uploads_dir / "sample.pdf").write_bytes(b"%PDF-1.4 sample")
        manifest = create_backup_set(
            backup_root=self.backup_dir,
            uploads_dir=self.uploads_dir,
            quarantine_dir=self.quarantine_dir,
        )
        bdir = self.backup_dir / manifest["backup_id"]

        res = restore_test_backup_set(bdir, test_database_restore=True)
        self.assertTrue(res.success, f"Live isolated DB restore test failed: {res.errors}")
        self.assertTrue(res.verification_passed)
        self.assertTrue(res.documents_restored)
        self.assertTrue(res.db_restored)
        self.assertEqual(res.restored_alembic_revision, "e502_unique_invoice_identity")
        self.assertGreaterEqual(res.restored_invoice_count, 0)
        self.assertGreaterEqual(res.restored_job_count, 0)
        self.assertIn("uq_invoices_vat_invoice", res.restored_indexes)
        self.assertIn("uq_invoices_company_invoice", res.restored_indexes)


if __name__ == "__main__":
    unittest.main()
