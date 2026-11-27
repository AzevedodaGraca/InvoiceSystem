"""
=============================================================================
InvoiceSystem — Database & Document Backup and Recovery Service (Stage 6.2)
=============================================================================
Provides reliable, atomic, manifest-verified backup and restore-validation
operations for a single-user InvoiceSystem deployment:
- PostgreSQL custom-format dump (`pg_dump -Fc`) via host tools or Docker Compose
- Gzipped TAR archive of `uploads/` and `quarantine/` preserving structure & metadata
- SHA-256 manifest generation and integrity verification
- Safe retention cleanup with dry-run support (never touches unmanaged backups)
- Isolated restore validation (temp extraction directory + temp PostgreSQL DB)
=============================================================================
"""

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import psycopg
from psycopg import sql as pg_sql

from src.config import settings

logger = logging.getLogger(__name__)

BACKUP_VERSION = "1.0"
MANAGED_BACKUP_PREFIX = "invoicesystem_backup_"
MANAGED_BACKUP_PATTERN = re.compile(r"^invoicesystem_backup_\d{8}_\d{6}(?:_\d+)?$")
RESTORE_TEST_DB_PREFIX = "invoicesystem_restore_test_"
IGNORED_TEMP_SUFFIXES = (".tmp", ".part", ".swp", ".swo")
IGNORED_FILENAMES = {".DS_Store", "Thumbs.db"}


class BackupError(Exception):
    """Raised when a backup, verification, cleanup, or restore-test operation fails."""
    pass


@dataclass
class VerificationResult:
    backup_id: str
    backup_dir: str
    valid: bool
    status: str
    errors: List[str] = field(default_factory=list)
    manifest: Optional[Dict[str, Any]] = None


@dataclass
class CleanupPlan:
    keep_count: int
    total_managed: int
    valid_complete: List[str] = field(default_factory=list)
    invalid_or_incomplete: List[str] = field(default_factory=list)
    retained: List[str] = field(default_factory=list)
    eligible_for_deletion: List[str] = field(default_factory=list)
    deleted: List[str] = field(default_factory=list)
    dry_run: bool = True


@dataclass
class RestoreTestResult:
    backup_id: str
    success: bool
    verification_passed: bool
    documents_restored: bool
    extracted_uploads_count: int = 0
    extracted_quarantine_count: int = 0
    db_restored: bool = False
    temp_db_name: Optional[str] = None
    restored_alembic_revision: Optional[str] = None
    restored_invoice_count: Optional[int] = None
    restored_job_count: Optional[int] = None
    restored_indexes: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def compute_file_sha256(file_path: Path) -> str:
    """Calculate SHA-256 hex digest of a file in streaming chunks."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def parse_sync_database_url(sync_url: str) -> Dict[str, Any]:
    """
    Parse SQLAlchemy SYNC_DATABASE_URL into connection components.
    Never logs or returns raw credentials in error messages.
    """
    normalized = sync_url.replace("postgresql+psycopg://", "postgresql://", 1)
    parsed = urlparse(normalized)
    if parsed.scheme not in ("postgresql", "postgres") or not parsed.path or parsed.path == "/":
        raise BackupError("Invalid PostgreSQL SYNC_DATABASE_URL configuration.")
    return {
        "host": parsed.hostname or "localhost",
        "port": parsed.port or 5432,
        "user": parsed.username or "postgres",
        "password": parsed.password or "",
        "dbname": parsed.path.lstrip("/"),
        "libpq_url": normalized,
    }


def _has_host_pg_tools() -> bool:
    return bool(shutil.which("pg_dump") and shutil.which("pg_restore"))


def _has_docker() -> bool:
    return bool(shutil.which("docker"))


def _run_pg_dump_to_file(
    db_info: Dict[str, Any],
    temp_dump_path: Path,
    docker_service: Optional[str] = None,
) -> None:
    """
    Execute `pg_dump -Fc` using host binaries if available, or Docker Compose postgres service.
    Never logs credentials or exposes passwords on stdout/stderr.
    """
    service = docker_service or settings.BACKUP_PG_DOCKER_SERVICE

    if _has_host_pg_tools():
        cmd = [
            "pg_dump",
            "-Fc",
            "-h", str(db_info["host"]),
            "-p", str(db_info["port"]),
            "-U", str(db_info["user"]),
            "-d", str(db_info["dbname"]),
            "-f", str(temp_dump_path),
        ]
        env = os.environ.copy()
        if db_info["password"]:
            env["PGPASSWORD"] = db_info["password"]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise BackupError(
                f"PostgreSQL pg_dump failed (exit {proc.returncode}): {proc.stderr.strip() or 'unknown error'}"
            )
        return

    if _has_docker():
        cmd = [
            "docker", "compose", "exec", "-T",
            service,
            "pg_dump", "-Fc",
            "-U", str(db_info["user"]),
            "-d", str(db_info["dbname"]),
        ]
        with open(temp_dump_path, "wb") as out_f:
            proc = subprocess.run(cmd, stdout=out_f, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
            raise BackupError(
                f"PostgreSQL pg_dump via Docker failed (exit {proc.returncode}): {err_msg or 'unknown error'}"
            )
        return

    raise BackupError(
        "Neither local 'pg_dump' nor 'docker' is available in PATH to create PostgreSQL backup."
    )


def verify_pg_dump_structure(
    dump_path: Path,
    docker_service: Optional[str] = None,
) -> List[str]:
    """
    Verify that a PostgreSQL custom-format dump is structurally valid using `pg_restore -l`.
    Returns the TOC lines on success or raises BackupError on failure.
    """
    if not dump_path.is_file() or dump_path.stat().st_size == 0:
        raise BackupError(f"Database dump file is missing or empty: {dump_path.name}")

    service = docker_service or settings.BACKUP_PG_DOCKER_SERVICE

    if shutil.which("pg_restore"):
        proc = subprocess.run(
            ["pg_restore", "-l", str(dump_path)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise BackupError(
                f"PostgreSQL dump structure check failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        lines = [line for line in proc.stdout.splitlines() if line.strip() and not line.startswith(";")]
        if not lines:
            raise BackupError("PostgreSQL dump table-of-contents is empty.")
        return lines

    if _has_docker():
        with open(dump_path, "rb") as in_f:
            proc = subprocess.run(
                ["docker", "compose", "exec", "-T", service, "pg_restore", "-l"],
                stdin=in_f,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        if proc.returncode != 0:
            err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
            raise BackupError(
                f"PostgreSQL dump structure check via Docker failed (exit {proc.returncode}): {err_msg}"
            )
        stdout_text = proc.stdout.decode("utf-8", errors="replace")
        lines = [line for line in stdout_text.splitlines() if line.strip() and not line.startswith(";")]
        if not lines:
            raise BackupError("PostgreSQL dump table-of-contents is empty.")
        return lines

    raise BackupError("Neither 'pg_restore' nor 'docker' is available to verify dump structure.")


def create_database_dump(
    target_dump_path: Path,
    sync_database_url: Optional[str] = None,
    docker_service: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create an atomic, verified PostgreSQL custom-format dump at `target_dump_path`.
    Writes to `<name>.tmp`, verifies non-empty + `pg_restore -l`, then atomically renames.
    """
    if target_dump_path.exists():
        raise BackupError(f"Refusing to overwrite existing dump file: {target_dump_path}")

    db_info = parse_sync_database_url(sync_database_url or settings.SYNC_DATABASE_URL)
    target_dump_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target_dump_path.with_suffix(target_dump_path.suffix + ".tmp")

    try:
        _run_pg_dump_to_file(db_info, temp_path, docker_service=docker_service)
        if not temp_path.is_file() or temp_path.stat().st_size == 0:
            raise BackupError("PostgreSQL dump produced an empty file.")

        verify_pg_dump_structure(temp_path, docker_service=docker_service)
        os.replace(temp_path, target_dump_path)
    except Exception:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise

    return {
        "filename": target_dump_path.name,
        "size_bytes": target_dump_path.stat().st_size,
        "sha256": compute_file_sha256(target_dump_path),
        "status": "COMPLETE",
    }


def _should_skip_document_file(file_path: Path, backup_root: Optional[Path]) -> bool:
    """Return True if a file is a temporary artifact or inside the backups directory."""
    if file_path.name in IGNORED_FILENAMES:
        return True
    if any(file_path.name.endswith(sfx) for sfx in IGNORED_TEMP_SUFFIXES):
        return True
    if backup_root is not None:
        try:
            file_path.resolve().relative_to(backup_root.resolve())
            return True
        except ValueError:
            pass
    return False


def create_documents_archive(
    target_archive_path: Path,
    uploads_dir: Optional[Path] = None,
    quarantine_dir: Optional[Path] = None,
    backup_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Create an atomic `.tar.gz` archive containing `uploads/` and `quarantine/`
    preserving directory structure, filenames, contents, and file metadata.
    Never modifies or deletes source files, and never recursively includes `backups/`.
    """
    if target_archive_path.exists():
        raise BackupError(f"Refusing to overwrite existing archive file: {target_archive_path}")

    uploads_path = Path(uploads_dir or settings.UPLOAD_DIR).resolve()
    quarantine_path = Path(quarantine_dir or settings.QUARANTINE_DIR).resolve()
    resolved_backup_root = Path(backup_root or settings.BACKUP_DIR).resolve()

    target_archive_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target_archive_path.with_suffix(target_archive_path.suffix + ".tmp")

    uploads_count = 0
    quarantine_count = 0
    included_sources: List[str] = []

    try:
        with tarfile.open(temp_path, mode="w:gz") as tar:
            for label, src_dir in (("uploads", uploads_path), ("quarantine", quarantine_path)):
                if not src_dir.exists() or not src_dir.is_dir():
                    continue
                included_sources.append(label)
                # Ensure the top-level directory entry itself is recorded (handles empty dirs)
                dir_info = tarfile.TarInfo(name=label)
                dir_info.type = tarfile.DIRTYPE
                dir_info.mode = 0o755
                tar.addfile(dir_info)

                for root, dirs, files in os.walk(src_dir):
                    dirs.sort()
                    root_path = Path(root)
                    # Prevent descending into backup_root if ever nested
                    dirs[:] = [
                        d for d in dirs
                        if (root_path / d).resolve() != resolved_backup_root
                    ]
                    for fname in sorted(files):
                        fpath = root_path / fname
                        if not fpath.is_file() or _should_skip_document_file(fpath, resolved_backup_root):
                            continue
                        rel_path = fpath.relative_to(src_dir)
                        arcname = str(Path(label) / rel_path)
                        tar.add(fpath, arcname=arcname, recursive=False)
                        if label == "uploads":
                            uploads_count += 1
                        else:
                            quarantine_count += 1

        if not temp_path.is_file() or temp_path.stat().st_size == 0:
            raise BackupError("Document archive creation produced an empty file.")

        os.replace(temp_path, target_archive_path)
    except Exception:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise

    return {
        "filename": target_archive_path.name,
        "size_bytes": target_archive_path.stat().st_size,
        "sha256": compute_file_sha256(target_archive_path),
        "status": "COMPLETE",
        "source_directories": included_sources,
        "uploads_file_count": uploads_count,
        "quarantine_file_count": quarantine_count,
        "total_file_count": uploads_count + quarantine_count,
    }


def _write_manifest_atomic(manifest_path: Path, manifest_data: Dict[str, Any]) -> None:
    temp_path = manifest_path.with_suffix(".json.tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(manifest_data, f, indent=2, sort_keys=False)
            f.write("\n")
        os.replace(temp_path, manifest_path)
    except Exception:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise


def _allocate_backup_dir(backup_root: Path, timestamp_str: str) -> Tuple[str, Path]:
    """Allocate a unique managed backup set directory without overwriting previous runs."""
    base_id = f"{MANAGED_BACKUP_PREFIX}{timestamp_str}"
    candidate = backup_root / base_id
    if not candidate.exists():
        candidate.mkdir(parents=True, exist_ok=False)
        return base_id, candidate

    suffix = 1
    while True:
        alt_id = f"{base_id}_{suffix}"
        alt_dir = backup_root / alt_id
        if not alt_dir.exists():
            alt_dir.mkdir(parents=True, exist_ok=False)
            return alt_id, alt_dir
        suffix += 1


def create_backup_set(
    backup_root: Optional[Path] = None,
    uploads_dir: Optional[Path] = None,
    quarantine_dir: Optional[Path] = None,
    sync_database_url: Optional[str] = None,
    docker_service: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a complete, verified backup set containing:
    1. Documents TAR.GZ archive (uploads + quarantine) — captured first so every DB
       reference has its corresponding immutable PDF present in the archive.
    2. PostgreSQL custom-format dump (`pg_dump -Fc`) verified with `pg_restore -l`.
    3. Atomic `manifest.json` with sizes, SHA-256 checksums, and completion status.
    """
    root = Path(backup_root or settings.BACKUP_DIR).resolve()
    root.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc)
    ts = now_utc.strftime("%Y%m%d_%H%M%S")
    backup_id, backup_dir = _allocate_backup_dir(root, ts)

    docs_filename = f"invoicesystem_documents_{ts}.tar.gz"
    db_filename = f"invoicesystem_db_{ts}.dump"
    manifest_path = backup_dir / "manifest.json"

    manifest: Dict[str, Any] = {
        "backup_id": backup_id,
        "created_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "backup_version": BACKUP_VERSION,
        "status": "INCOMPLETE",
        "encryption": {
            "enabled": False,
            "status": "unencrypted_local_only",
            "note": "Local Stage 6.2 backups are unencrypted. Encrypt offsite copies in production before upload.",
        },
        "database": {"status": "PENDING"},
        "documents": {"status": "PENDING"},
    }
    _write_manifest_atomic(manifest_path, manifest)

    try:
        # 1. Backup documents first (PDFs are immutable once written)
        docs_meta = create_documents_archive(
            backup_dir / docs_filename,
            uploads_dir=uploads_dir,
            quarantine_dir=quarantine_dir,
            backup_root=root,
        )
        manifest["documents"] = docs_meta
        _write_manifest_atomic(manifest_path, manifest)

        # 2. Backup PostgreSQL database
        db_meta = create_database_dump(
            backup_dir / db_filename,
            sync_database_url=sync_database_url,
            docker_service=docker_service,
        )
        manifest["database"] = db_meta

        # 3. Mark backup set COMPLETE only when both artifacts succeeded and are verified
        manifest["status"] = "COMPLETE"
        _write_manifest_atomic(manifest_path, manifest)
        return manifest

    except Exception as exc:
        if manifest["documents"].get("status") != "COMPLETE":
            manifest["documents"]["status"] = "FAILED"
        elif manifest["database"].get("status") != "COMPLETE":
            manifest["database"]["status"] = "FAILED"
        manifest["status"] = "INCOMPLETE"
        _write_manifest_atomic(manifest_path, manifest)
        raise BackupError(f"Backup set '{backup_id}' failed and was marked INCOMPLETE: {exc}") from exc


def list_managed_backup_dirs(backup_root: Optional[Path] = None) -> List[Path]:
    """Return managed backup set directories sorted newest-first by name."""
    root = Path(backup_root or settings.BACKUP_DIR).resolve()
    if not root.exists() or not root.is_dir():
        return []
    managed = [
        p for p in root.iterdir()
        if p.is_dir() and MANAGED_BACKUP_PATTERN.match(p.name)
    ]
    managed.sort(key=lambda p: p.name, reverse=True)
    return managed


def list_backups(backup_root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return summary metadata for all managed backup sets (newest first)."""
    summaries: List[Dict[str, Any]] = []
    for bdir in list_managed_backup_dirs(backup_root):
        manifest_path = bdir / "manifest.json"
        if not manifest_path.is_file():
            summaries.append({
                "backup_id": bdir.name,
                "status": "INVALID_NO_MANIFEST",
                "created_at_utc": None,
                "db_size_bytes": None,
                "docs_size_bytes": None,
            })
            continue
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            summaries.append({
                "backup_id": data.get("backup_id", bdir.name),
                "status": data.get("status", "UNKNOWN"),
                "created_at_utc": data.get("created_at_utc"),
                "db_size_bytes": data.get("database", {}).get("size_bytes"),
                "docs_size_bytes": data.get("documents", {}).get("size_bytes"),
                "uploads_file_count": data.get("documents", {}).get("uploads_file_count"),
                "quarantine_file_count": data.get("documents", {}).get("quarantine_file_count"),
            })
        except Exception:
            summaries.append({
                "backup_id": bdir.name,
                "status": "INVALID_CORRUPT_MANIFEST",
                "created_at_utc": None,
                "db_size_bytes": None,
                "docs_size_bytes": None,
            })
    return summaries


def verify_backup_set(
    backup_dir: Path,
    check_pg_structure: bool = True,
    docker_service: Optional[str] = None,
) -> VerificationResult:
    """
    Verify a backup set against its `manifest.json`:
    1. Manifest exists, parses cleanly, and reports COMPLETE.
    2. Referenced DB dump and document archive exist.
    3. File sizes and SHA-256 checksums match the manifest.
    4. Document archive can be opened and listed; DB dump passes `pg_restore -l` if enabled.
    """
    bdir = Path(backup_dir).resolve()
    backup_id = bdir.name
    errors: List[str] = []

    manifest_path = bdir / "manifest.json"
    if not manifest_path.is_file():
        return VerificationResult(
            backup_id=backup_id,
            backup_dir=str(bdir),
            valid=False,
            status="MISSING_MANIFEST",
            errors=["manifest.json is missing."],
        )

    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception as exc:
        return VerificationResult(
            backup_id=backup_id,
            backup_dir=str(bdir),
            valid=False,
            status="CORRUPT_MANIFEST",
            errors=[f"Failed to parse manifest.json: {exc}"],
        )

    status = str(manifest.get("status", "UNKNOWN"))
    if status != "COMPLETE":
        errors.append(f"Backup set status is '{status}' (expected 'COMPLETE').")

    for section_name in ("database", "documents"):
        sec = manifest.get(section_name)
        if not isinstance(sec, dict):
            errors.append(f"Manifest missing '{section_name}' metadata section.")
            continue
        if sec.get("status") != "COMPLETE":
            errors.append(f"Section '{section_name}' status is '{sec.get('status')}' (expected 'COMPLETE').")

        fname = sec.get("filename")
        if not fname or "/" in fname or "\\" in fname or ".." in fname:
            errors.append(f"Invalid filename in '{section_name}' section.")
            continue

        artifact_path = bdir / fname
        if not artifact_path.is_file():
            errors.append(f"Missing {section_name} file: {fname}")
            continue

        actual_size = artifact_path.stat().st_size
        expected_size = sec.get("size_bytes")
        if actual_size != expected_size:
            errors.append(
                f"Size mismatch for {fname}: expected {expected_size} bytes, got {actual_size} bytes."
            )

        actual_sha = compute_file_sha256(artifact_path)
        expected_sha = sec.get("sha256")
        if actual_sha != expected_sha:
            errors.append(f"SHA-256 checksum mismatch for {fname}.")

        # Format-level readability checks
        if section_name == "documents":
            try:
                with tarfile.open(artifact_path, mode="r:gz") as tar:
                    tar.getmembers()
            except Exception as exc:
                errors.append(f"Document archive '{fname}' is unreadable/corrupted: {exc}")
        elif section_name == "database" and check_pg_structure:
            try:
                verify_pg_dump_structure(artifact_path, docker_service=docker_service)
            except BackupError as exc:
                errors.append(str(exc))

    return VerificationResult(
        backup_id=manifest.get("backup_id", backup_id),
        backup_dir=str(bdir),
        valid=len(errors) == 0,
        status=status,
        errors=errors,
        manifest=manifest,
    )


def cleanup_backups(
    backup_root: Optional[Path] = None,
    keep_count: Optional[int] = None,
    dry_run: bool = True,
    check_pg_structure: bool = False,
) -> CleanupPlan:
    """
    Evaluate and optionally remove expired managed backup sets according to retention policy.
    Safety guarantees:
    - Only managed `invoicesystem_backup_*` directories are ever inspected.
    - Invalid or incomplete backup sets are NEVER deleted automatically.
    - At least `max(1, keep_count)` most recent valid COMPLETE backup sets are ALWAYS retained.
    - Never deletes the only known valid backup.
    - Never touches `uploads/`, `quarantine/`, or unmanaged directories (e.g. `stage_5_5_*`).
    """
    root = Path(backup_root or settings.BACKUP_DIR).resolve()
    effective_keep = max(1, int(keep_count if keep_count is not None else settings.BACKUP_RETENTION_COUNT))

    managed_dirs = list_managed_backup_dirs(root)
    plan = CleanupPlan(
        keep_count=effective_keep,
        total_managed=len(managed_dirs),
        dry_run=dry_run,
    )

    valid_dirs: List[Path] = []
    for bdir in managed_dirs:
        vres = verify_backup_set(bdir, check_pg_structure=check_pg_structure)
        if vres.valid:
            valid_dirs.append(bdir)
            plan.valid_complete.append(bdir.name)
        else:
            plan.invalid_or_incomplete.append(bdir.name)

    # Retain the newest `effective_keep` valid backups (and always at least 1 if any valid exists)
    retained_dirs = valid_dirs[:effective_keep]
    expired_dirs = valid_dirs[effective_keep:]

    plan.retained = [d.name for d in retained_dirs]
    plan.eligible_for_deletion = [d.name for d in expired_dirs]

    if not dry_run and expired_dirs:
        for d in expired_dirs:
            # Double-check managed naming convention before removal
            if d.parent.resolve() == root and MANAGED_BACKUP_PATTERN.match(d.name):
                shutil.rmtree(d)
                plan.deleted.append(d.name)

    return plan


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract a tar.gz archive into `dest_dir`, rejecting path traversal members."""
    resolved_dest = dest_dir.resolve()
    with tarfile.open(archive_path, mode="r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            member_path = (resolved_dest / member.name).resolve()
            try:
                member_path.relative_to(resolved_dest)
            except ValueError:
                raise BackupError(f"Unsafe path traversal entry in archive: {member.name}")
        tar.extractall(path=resolved_dest)


def _restore_pg_dump_to_temp_db(
    dump_path: Path,
    db_info: Dict[str, Any],
    temp_db_name: str,
    docker_service: Optional[str] = None,
) -> None:
    """Restore a `.dump` file into a strictly isolated temporary PostgreSQL database."""
    if not temp_db_name.startswith(RESTORE_TEST_DB_PREFIX):
        raise BackupError(f"Refusing to restore into non-temporary database '{temp_db_name}'.")
    if temp_db_name == db_info["dbname"]:
        raise BackupError("Refusing to restore into the live application database.")

    service = docker_service or settings.BACKUP_PG_DOCKER_SERVICE

    if _has_host_pg_tools():
        cmd = [
            "pg_restore",
            "--no-owner",
            "--no-privileges",
            "-h", str(db_info["host"]),
            "-p", str(db_info["port"]),
            "-U", str(db_info["user"]),
            "-d", temp_db_name,
            str(dump_path),
        ]
        env = os.environ.copy()
        if db_info["password"]:
            env["PGPASSWORD"] = db_info["password"]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise BackupError(
                f"pg_restore into temporary DB failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return

    if _has_docker():
        with open(dump_path, "rb") as in_f:
            proc = subprocess.run(
                [
                    "docker", "compose", "exec", "-T", service,
                    "pg_restore", "--no-owner", "--no-privileges",
                    "-U", str(db_info["user"]),
                    "-d", temp_db_name,
                ],
                stdin=in_f,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        if proc.returncode != 0:
            err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
            raise BackupError(
                f"pg_restore via Docker into temporary DB failed (exit {proc.returncode}): {err_msg}"
            )
        return

    raise BackupError("Neither 'pg_restore' nor 'docker' is available for temporary database restore.")


def restore_test_backup_set(
    backup_dir: Path,
    sync_database_url: Optional[str] = None,
    docker_service: Optional[str] = None,
    test_database_restore: bool = True,
) -> RestoreTestResult:
    """
    Perform an end-to-end isolated restore validation of a backup set:
    1. Verifies manifest, file sizes, SHA-256 checksums, and archive/dump readability.
    2. Extracts documents archive into a temporary directory and verifies structure & counts.
    3. Optionally restores the PostgreSQL dump into a fresh isolated temporary database
       (`invoicesystem_restore_test_<random>`) and queries schema, Alembic revision,
       invoices/jobs counts, and unique indexes.
    4. Always cleans up ONLY temporary resources created by this test.
    Never modifies the real database, `uploads/`, or `quarantine/`.
    """
    bdir = Path(backup_dir).resolve()
    vres = verify_backup_set(
        bdir,
        check_pg_structure=test_database_restore,
        docker_service=docker_service,
    )

    result = RestoreTestResult(
        backup_id=vres.backup_id,
        success=False,
        verification_passed=vres.valid,
        documents_restored=False,
        errors=list(vres.errors),
    )

    if not vres.valid or not vres.manifest:
        return result

    manifest = vres.manifest
    docs_archive = bdir / manifest["documents"]["filename"]
    db_dump = bdir / manifest["database"]["filename"]

    # Step 1: Isolated document archive extraction & count verification
    try:
        with tempfile.TemporaryDirectory(prefix="invoicesystem_restore_test_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            _safe_extract_tar(docs_archive, tmp_path)

            ext_uploads = tmp_path / "uploads"
            ext_quarantine = tmp_path / "quarantine"

            u_count = sum(1 for p in ext_uploads.rglob("*") if p.is_file()) if ext_uploads.is_dir() else 0
            q_count = sum(1 for p in ext_quarantine.rglob("*") if p.is_file()) if ext_quarantine.is_dir() else 0

            result.extracted_uploads_count = u_count
            result.extracted_quarantine_count = q_count

            exp_u = manifest["documents"].get("uploads_file_count", 0)
            exp_q = manifest["documents"].get("quarantine_file_count", 0)

            if u_count != exp_u:
                result.errors.append(
                    f"Extracted uploads file count mismatch: expected {exp_u}, got {u_count}."
                )
            if q_count != exp_q:
                result.errors.append(
                    f"Extracted quarantine file count mismatch: expected {exp_q}, got {q_count}."
                )

            if u_count == exp_u and q_count == exp_q:
                result.documents_restored = True
    except Exception as exc:
        result.errors.append(f"Document restore extraction failed: {exc}")
        return result

    if not test_database_restore:
        result.success = len(result.errors) == 0
        return result

    # Step 2: Isolated PostgreSQL restore into a newly created temporary database
    db_info = parse_sync_database_url(sync_database_url or settings.SYNC_DATABASE_URL)
    temp_db_name = f"{RESTORE_TEST_DB_PREFIX}{secrets.token_hex(6)}"
    result.temp_db_name = temp_db_name

    # Connect to the maintenance 'postgres' DB for CREATE/DROP DATABASE
    admin_url = (
        f"postgresql://{db_info['user']}:{db_info['password']}@"
        f"{db_info['host']}:{db_info['port']}/postgres"
    )
    temp_db_url = (
        f"postgresql://{db_info['user']}:{db_info['password']}@"
        f"{db_info['host']}:{db_info['port']}/{temp_db_name}"
    )

    created_temp_db = False
    try:
        with psycopg.connect(admin_url, autocommit=True) as admin_conn:
            admin_conn.execute(
                pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(temp_db_name))
            )
            created_temp_db = True

        _restore_pg_dump_to_temp_db(
            db_dump,
            db_info,
            temp_db_name,
            docker_service=docker_service,
        )

        # Query restored database to confirm schema, Alembic revision, data, and indexes
        with psycopg.connect(temp_db_url) as test_conn:
            rev_row = test_conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            inv_row = test_conn.execute("SELECT COUNT(*) FROM invoices").fetchone()
            job_row = test_conn.execute("SELECT COUNT(*) FROM jobs").fetchone()
            idx_rows = test_conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'invoices' ORDER BY indexname"
            ).fetchall()

            result.restored_alembic_revision = rev_row[0] if rev_row else None
            result.restored_invoice_count = int(inv_row[0]) if inv_row else 0
            result.restored_job_count = int(job_row[0]) if job_row else 0
            result.restored_indexes = [r[0] for r in idx_rows]
            result.db_restored = True

    except Exception as exc:
        result.errors.append(f"Temporary PostgreSQL restore test failed: {exc}")
    finally:
        if created_temp_db and temp_db_name.startswith(RESTORE_TEST_DB_PREFIX) and temp_db_name != db_info["dbname"]:
            try:
                with psycopg.connect(admin_url, autocommit=True) as admin_conn:
                    admin_conn.execute(
                        pg_sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                            pg_sql.Identifier(temp_db_name)
                        )
                    )
            except Exception as drop_err:
                result.errors.append(
                    f"Warning: failed to drop temporary test database '{temp_db_name}': {drop_err}"
                )

    result.success = len(result.errors) == 0
    return result
