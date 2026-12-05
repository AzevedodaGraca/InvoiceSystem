#!/usr/bin/env python3
"""
=============================================================================
InvoiceSystem — Standalone Encrypted Offsite Backup Helper (`age`)
Stage 6.5B — Pure Python Standard Library (No venv / App Dependencies)
=============================================================================
Wraps completed Stage 6.2 backup sets into public-key encrypted `.tar.age`
archives ready for offsite replication (e.g. via `rclone` to Backblaze B2,
Cloudflare R2, Hetzner Storage Box, or S3-compatible storage).

Runs with plain host `python3` (no virtualenv or Docker container required).

Usage:
  python3 scripts/backup_encrypt.py encrypt --recipient age1... [--backup-id <id>]
  python3 scripts/backup_encrypt.py decrypt-verify --archive <path.tar.age> --identity <key.txt>

Security guarantees:
  - Uses standard `age` public-key encryption (no custom cryptography).
  - Only encrypts verified `COMPLETE` Stage 6.2 backup sets.
  - Never stores private keys, passphrases, or secrets in manifests or logs.
  - Writes encrypted archives atomically via `.tmp` + `os.replace()`.
  - Never modifies or deletes original Stage 6.2 backup sets.
=============================================================================
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

MANAGED_BACKUP_PATTERN = re.compile(r"^invoicesystem_backup_\d{8}_\d{6}(?:_\d+)?$")
AGE_RECIPIENT_PATTERN = re.compile(r"^age1[0-9a-z]{50,}$")


class BackupEncryptionError(Exception):
    """Raised when backup encryption or decrypt-verification fails."""
    pass


def _compute_file_sha256(file_path: Path) -> str:
    """Calculate SHA-256 hex digest of a file in streaming 64 KB chunks."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _list_managed_backup_dirs(backup_root: Path) -> List[Path]:
    """Return managed Stage 6.2 backup directories sorted newest-first."""
    root = Path(backup_root).resolve()
    if not root.exists() or not root.is_dir():
        return []
    managed = [
        p for p in root.iterdir()
        if p.is_dir() and MANAGED_BACKUP_PATTERN.match(p.name)
    ]
    managed.sort(key=lambda p: p.name, reverse=True)
    return managed


def _verify_pg_dump_standalone(dump_path: Path) -> Optional[str]:
    """
    Verify PostgreSQL custom-format dump readability using host `pg_restore -l`
    if installed, or check the `PGDMP` magic header as a standalone fallback.
    Returns an error string if invalid, or None if valid.
    """
    if not dump_path.is_file() or dump_path.stat().st_size == 0:
        return f"Database dump file is missing or empty: {dump_path.name}"

    pg_restore = shutil.which("pg_restore")
    if pg_restore:
        proc = subprocess.run([pg_restore, "-l", str(dump_path)], capture_output=True, text=True)
        if proc.returncode != 0:
            return f"pg_restore -l failed (exit {proc.returncode}): {proc.stderr.strip()}"
        toc_lines = [line for line in proc.stdout.splitlines() if line.strip() and not line.startswith(";")]
        if not toc_lines:
            return "PostgreSQL dump table-of-contents is empty."
        return None

    with open(dump_path, "rb") as f:
        header = f.read(5)
    if header != b"PGDMP":
        return f"Database dump '{dump_path.name}' does not start with valid PostgreSQL PGDMP header."
    return None


def _verify_backup_set_standalone(
    backup_dir: Path,
    check_pg_structure: bool = False,
) -> Tuple[bool, str, List[str]]:
    """
    Standalone stdlib verification of a Stage 6.2 backup set:
    1. manifest.json exists, parses cleanly, and status == COMPLETE.
    2. Both `database` and `documents` sections report COMPLETE with safe filenames.
    3. Referenced files exist and match exact byte sizes and SHA-256 checksums.
    4. Document `.tar.gz` archive can be opened and listed cleanly.
    5. Optionally validates PostgreSQL dump structure (`pg_restore -l` or `PGDMP` header).
    Returns (is_valid, backup_id, errors).
    """
    bdir = Path(backup_dir).resolve()
    backup_id = bdir.name
    errors: List[str] = []

    manifest_path = bdir / "manifest.json"
    if not manifest_path.is_file():
        return False, backup_id, ["manifest.json is missing."]

    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception as exc:
        return False, backup_id, [f"Failed to parse manifest.json: {exc}"]

    backup_id = str(manifest.get("backup_id", backup_id))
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

        actual_sha = _compute_file_sha256(artifact_path)
        expected_sha = sec.get("sha256")
        if actual_sha != expected_sha:
            errors.append(f"SHA-256 checksum mismatch for {fname}.")

        if section_name == "documents":
            try:
                with tarfile.open(artifact_path, mode="r:gz") as tar:
                    tar.getmembers()
            except Exception as exc:
                errors.append(f"Document archive '{fname}' is unreadable/corrupted: {exc}")
        elif section_name == "database" and check_pg_structure:
            pg_err = _verify_pg_dump_standalone(artifact_path)
            if pg_err:
                errors.append(pg_err)

    return len(errors) == 0, backup_id, errors


def _ensure_age_binary() -> str:
    age_bin = shutil.which("age")
    if not age_bin:
        raise BackupEncryptionError(
            "'age' binary not found in PATH. Install it (Ubuntu: 'sudo apt install age', macOS: 'brew install age')."
        )
    return age_bin


def validate_age_recipient(recipient: str) -> str:
    cleaned = (recipient or "").strip()
    if not cleaned or not AGE_RECIPIENT_PATTERN.match(cleaned):
        raise BackupEncryptionError(
            "Invalid age public-key recipient format (expected 'age1...' public key)."
        )
    return cleaned


def encrypt_backup_set(
    backup_dir: Path,
    recipient: str,
    output_dir: Optional[Path] = None,
) -> Path:
    """
    Verify a Stage 6.2 backup set is COMPLETE and intact, package it into a
    tarball, encrypt it using `age -r <recipient>`, and write an atomic
    `<backup_id>.tar.age` + `.sha256` sidecar.
    """
    age_bin = _ensure_age_binary()
    clean_recipient = validate_age_recipient(recipient)

    bdir = Path(backup_dir).resolve()
    if not bdir.is_dir():
        raise BackupEncryptionError(f"Backup directory does not exist: {bdir.name}")

    is_valid, _, errors = _verify_backup_set_standalone(bdir, check_pg_structure=False)
    if not is_valid:
        raise BackupEncryptionError(
            f"Refusing to encrypt incomplete or invalid backup set '{bdir.name}': {'; '.join(errors)}"
        )

    out_root = Path(output_dir).resolve() if output_dir else (bdir.parent / "encrypted").resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    final_archive = out_root / f"{bdir.name}.tar.age"
    if final_archive.exists():
        raise BackupEncryptionError(f"Refusing to overwrite existing encrypted archive: {final_archive.name}")

    temp_tar = out_root / f".{bdir.name}.tar.tmp"
    temp_age = out_root / f".{bdir.name}.tar.age.tmp"
    temp_sha = out_root / f".{bdir.name}.sha256.tmp"
    sha_sidecar = out_root / f"{bdir.name}.tar.age.sha256"

    try:
        with tarfile.open(temp_tar, mode="w") as tar:
            tar.add(bdir, arcname=bdir.name)

        proc = subprocess.run(
            [age_bin, "-r", clean_recipient, "-o", str(temp_age), str(temp_tar)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise BackupEncryptionError(
                f"age encryption failed (exit {proc.returncode}): {proc.stderr.strip() or 'unknown error'}"
            )
        if not temp_age.is_file() or temp_age.stat().st_size == 0:
            raise BackupEncryptionError("age encryption produced an empty output file.")

        os.replace(temp_age, final_archive)

        digest = _compute_file_sha256(final_archive)
        temp_sha.write_text(f"{digest}  {final_archive.name}\n", encoding="utf-8")
        os.replace(temp_sha, sha_sidecar)
        return final_archive
    finally:
        for tmp_file in (temp_tar, temp_age, temp_sha):
            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass


def decrypt_and_verify_archive(
    encrypted_archive: Path,
    identity_file: Path,
    check_pg_structure: bool = False,
) -> str:
    """
    Verify optional `.sha256` sidecar, decrypt `<backup_id>.tar.age` into an isolated
    temporary directory using an external `age` private key file, extract safely
    (rejecting path traversal and symlinks), and verify the Stage 6.2 backup set.
    Returns the verified backup_id on success, or raises BackupEncryptionError.
    """
    age_bin = _ensure_age_binary()
    enc_path = Path(encrypted_archive).resolve()
    id_path = Path(identity_file).resolve()

    if not enc_path.is_file():
        raise BackupEncryptionError(f"Encrypted archive not found: {enc_path.name}")
    if not id_path.is_file():
        raise BackupEncryptionError("age identity (private key) file not found.")

    sha_sidecar = enc_path.with_name(f"{enc_path.name}.sha256")
    if sha_sidecar.is_file():
        expected_line = sha_sidecar.read_text(encoding="utf-8").strip()
        expected_sha = expected_line.split()[0] if expected_line else ""
        actual_sha = _compute_file_sha256(enc_path)
        if expected_sha and actual_sha != expected_sha:
            raise BackupEncryptionError(
                f"SHA-256 mismatch on encrypted archive '{enc_path.name}'."
            )

    with tempfile.TemporaryDirectory(prefix="invoicesystem_decrypt_verify_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        decrypted_tar = tmp_path / "decrypted.tar"
        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()

        proc = subprocess.run(
            [age_bin, "-d", "-i", str(id_path), "-o", str(decrypted_tar), str(enc_path)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise BackupEncryptionError(
                f"age decryption failed (exit {proc.returncode}): {proc.stderr.strip() or 'invalid key or corrupt archive'}"
            )

        try:
            resolved_dest = extract_dir.resolve()
            with tarfile.open(decrypted_tar, mode="r:*") as tar:
                for member in tar.getmembers():
                    if member.issym() or member.islnk():
                        raise BackupEncryptionError(f"Unsafe link entry in archive: {member.name}")
                    member_path = (resolved_dest / member.name).resolve()
                    try:
                        member_path.relative_to(resolved_dest)
                    except ValueError:
                        raise BackupEncryptionError(f"Unsafe path traversal entry in archive: {member.name}")
                tar.extractall(path=resolved_dest)
        except tarfile.TarError as exc:
            raise BackupEncryptionError(f"Failed to extract decrypted archive: {exc}") from exc

        subdirs = [p for p in extract_dir.iterdir() if p.is_dir()]
        if len(subdirs) != 1:
            raise BackupEncryptionError(
                f"Expected exactly 1 backup directory inside decrypted archive, found {len(subdirs)}."
            )

        is_valid, backup_id, errors = _verify_backup_set_standalone(
            subdirs[0], check_pg_structure=check_pg_structure
        )
        if not is_valid:
            raise BackupEncryptionError(
                f"Decrypted backup set '{backup_id}' failed integrity verification: {'; '.join(errors)}"
            )
        return backup_id


def _resolve_backup_dir(backup_root: Path, backup_id: Optional[str]) -> Optional[Path]:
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

    managed = _list_managed_backup_dirs(backup_root)
    if not managed:
        print(f"[ERROR] No managed backup sets found in {backup_root}", file=sys.stderr)
        return None
    return managed[0]


def cmd_encrypt(args: argparse.Namespace) -> int:
    backup_root = Path(args.backup_dir or os.environ.get("BACKUP_DIR", "./backups"))
    target_dir = _resolve_backup_dir(backup_root, args.backup_id)
    if not target_dir:
        return 1

    recipient = args.recipient or os.environ.get("AGE_RECIPIENT", "")
    out_dir = Path(args.output_dir) if args.output_dir else None

    try:
        out_path = encrypt_backup_set(target_dir, recipient=recipient, output_dir=out_dir)
    except BackupEncryptionError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print(f"[OK] Encrypted backup created: {out_path.name} ({out_path.stat().st_size} bytes)")
    print(f"     Checksum sidecar        : {out_path.name}.sha256")
    return 0


def cmd_decrypt_verify(args: argparse.Namespace) -> int:
    try:
        backup_id = decrypt_and_verify_archive(
            Path(args.archive),
            Path(args.identity),
            check_pg_structure=args.check_pg_structure,
        )
    except BackupEncryptionError as exc:
        print(f"[FAILED] {exc}", file=sys.stderr)
        return 1

    print(f"[OK] Encrypted archive decrypted and verified successfully: {backup_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup_encrypt.py",
        description="InvoiceSystem Standalone Encrypted Offsite Backup CLI (using age)",
    )
    parser.add_argument("--backup-dir", default=None, help="Override BACKUP_DIR (defaults to ./backups).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_enc = sub.add_parser("encrypt", help="Encrypt a verified COMPLETE Stage 6.2 backup set with age.")
    p_enc.add_argument("--backup-id", default=None, help="Backup set ID (defaults to latest).")
    p_enc.add_argument("--recipient", default=None, help="age public key (age1...); or set AGE_RECIPIENT env var.")
    p_enc.add_argument("--output-dir", default=None, help="Output directory (defaults to <backup_dir>/encrypted).")
    p_enc.set_defaults(func=cmd_encrypt)

    p_dec = sub.add_parser("decrypt-verify", help="Decrypt an encrypted backup into a temp dir and verify integrity.")
    p_dec.add_argument("--archive", required=True, help="Path to <backup_id>.tar.age archive.")
    p_dec.add_argument("--identity", required=True, help="Path to external age private key file.")
    p_dec.add_argument("--check-pg-structure", action="store_true", help="Also verify PostgreSQL dump header/TOC.")
    p_dec.set_defaults(func=cmd_decrypt_verify)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
