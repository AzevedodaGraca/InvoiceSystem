"""
Storage abstraction layer for InvoiceSystem (Portfolio Edition — Phase 2).

Supports:
- LocalStorageBackend (default): persists PDFs in settings.UPLOAD_DIR on disk.
- SupabaseStorageBackend: persists PDFs in a private Supabase Storage bucket
  via the official Supabase Storage REST API using server-side credentials.

Security invariants:
- Never exposes SUPABASE_SERVICE_ROLE_KEY or PDF binary contents in logs or errors.
- Never generates or uses public Supabase bucket URLs.
- Strictly validates filenames against path traversal on all backends.
"""

from __future__ import annotations

import logging
import os
import tempfile
from abc import ABC, abstractmethod
from typing import Optional, Tuple
from urllib.parse import quote

import httpx

from src.config import Settings, settings

logger = logging.getLogger(__name__)


class StorageError(Exception):
    """Base exception for storage backend failures."""


class StorageNotFoundError(StorageError):
    """Raised when a requested file does not exist in storage."""


class InvalidStorageFilenameError(StorageError):
    """Raised when a filename fails safety or path-traversal validation."""


class StorageConfigurationError(StorageError, RuntimeError):
    """Raised when storage backend configuration is invalid or incomplete."""


def validate_storage_filename(filename: str) -> str:
    """
    Validate a stored filename (e.g. '<uuid>.pdf') to prevent path traversal
    and malformed object keys across both local and remote backends.
    """
    if not isinstance(filename, str):
        raise InvalidStorageFilenameError("Invalid stored filename.")

    cleaned = filename.strip()
    if (
        not cleaned
        or "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or cleaned in (".", "..")
        or os.path.basename(cleaned) != cleaned
    ):
        raise InvalidStorageFilenameError("Invalid stored filename.")

    return cleaned


class StorageBackend(ABC):
    """Common interface for PDF invoice persistence backends."""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Identifier for the active storage backend ('local' or 'supabase')."""

    @abstractmethod
    def save(
        self,
        filename: str,
        content: bytes,
        content_type: str = "application/pdf",
    ) -> str:
        """Persist raw bytes under `filename` and return the stored filename."""

    def save_from_path(
        self,
        filename: str,
        source_path: str,
        content_type: str = "application/pdf",
    ) -> str:
        """Persist a local file's contents under `filename`."""
        with open(source_path, "rb") as handle:
            content = handle.read()
        return self.save(filename, content, content_type=content_type)

    @abstractmethod
    def read(self, filename: str) -> bytes:
        """Read and return raw bytes for `filename`. Raises StorageNotFoundError if absent."""

    @abstractmethod
    def delete(self, filename: str) -> bool:
        """Delete `filename` from storage. Returns True if deleted, False if absent."""

    @abstractmethod
    def exists(self, filename: str) -> bool:
        """Return True if `filename` exists in storage."""

    @abstractmethod
    def health_check(self) -> Tuple[bool, str]:
        """Return (is_healthy, safe_status_message) without leaking secrets."""

    def get_local_path(self, filename: str) -> Optional[str]:
        """
        Return the validated local filesystem path when backed by local disk,
        or None for remote backends.
        """
        return None


class LocalStorageBackend(StorageBackend):
    """Filesystem storage backend rooted at UPLOAD_DIR."""

    def __init__(self, base_dir: str):
        self._base_dir = os.path.abspath(base_dir)

    @property
    def backend_name(self) -> str:
        return "local"

    @property
    def base_dir(self) -> str:
        return self._base_dir

    def _resolve_safe_path(self, filename: str) -> str:
        safe_name = validate_storage_filename(filename)
        target_path = os.path.abspath(os.path.join(self._base_dir, safe_name))
        try:
            common = os.path.commonpath([self._base_dir, target_path])
        except ValueError as exc:
            raise InvalidStorageFilenameError("Invalid file path.") from exc

        if common != self._base_dir or os.path.dirname(target_path) != self._base_dir:
            raise InvalidStorageFilenameError("Path traversal attempt detected.")

        return target_path

    def get_local_path(self, filename: str) -> Optional[str]:
        return self._resolve_safe_path(filename)

    def save(
        self,
        filename: str,
        content: bytes,
        content_type: str = "application/pdf",
    ) -> str:
        target_path = self._resolve_safe_path(filename)
        try:
            os.makedirs(self._base_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=".tmp_upload_",
                suffix=".pdf",
                dir=self._base_dir,
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                os.replace(tmp_path, target_path)
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise
        except StorageError:
            raise
        except Exception as exc:
            logger.error(
                "Local storage save failed for '%s': %s",
                filename,
                type(exc).__name__,
            )
            raise StorageError("Failed to persist PDF to local storage.") from exc

        return os.path.basename(target_path)

    def save_from_path(
        self,
        filename: str,
        source_path: str,
        content_type: str = "application/pdf",
    ) -> str:
        target_path = self._resolve_safe_path(filename)
        if os.path.abspath(source_path) == target_path:
            return os.path.basename(target_path)
        return super().save_from_path(filename, source_path, content_type=content_type)

    def read(self, filename: str) -> bytes:
        target_path = self._resolve_safe_path(filename)
        if not os.path.isfile(target_path):
            raise StorageNotFoundError(f"File '{filename}' not found in local storage.")
        try:
            with open(target_path, "rb") as handle:
                return handle.read()
        except FileNotFoundError as exc:
            raise StorageNotFoundError(f"File '{filename}' not found in local storage.") from exc
        except Exception as exc:
            logger.error(
                "Local storage read failed for '%s': %s",
                filename,
                type(exc).__name__,
            )
            raise StorageError("Failed to read PDF from local storage.") from exc

    def delete(self, filename: str) -> bool:
        target_path = self._resolve_safe_path(filename)
        if not os.path.isfile(target_path):
            return False
        try:
            os.remove(target_path)
            return True
        except FileNotFoundError:
            return False
        except Exception as exc:
            logger.error(
                "Local storage delete failed for '%s': %s",
                filename,
                type(exc).__name__,
            )
            raise StorageError("Failed to delete PDF from local storage.") from exc

    def exists(self, filename: str) -> bool:
        target_path = self._resolve_safe_path(filename)
        return os.path.isfile(target_path)

    def health_check(self) -> Tuple[bool, str]:
        if os.path.isdir(self._base_dir) and os.access(self._base_dir, os.W_OK):
            return True, "local storage writable"
        return False, "local storage directory is missing or not writable"


class SupabaseStorageBackend(StorageBackend):
    """
    Private-bucket storage backend using the official Supabase Storage REST API.

    Uses server-side `service_role` authentication headers and never constructs or
    returns public object URLs.
    """

    def __init__(
        self,
        supabase_url: str,
        service_role_key: str,
        bucket: str,
        timeout_seconds: float = 15.0,
        client: Optional[httpx.Client] = None,
    ):
        self._base_url = supabase_url.strip().rstrip("/")
        self._service_role_key = service_role_key.strip()
        self._bucket = bucket.strip()
        self._timeout = float(timeout_seconds)
        self._external_client = client

    @property
    def backend_name(self) -> str:
        return "supabase"

    @property
    def bucket(self) -> str:
        return self._bucket

    def _auth_headers(self, extra: Optional[dict] = None) -> dict:
        headers = {
            "Authorization": f"Bearer {self._service_role_key}",
            "apikey": self._service_role_key,
        }
        if extra:
            headers.update(extra)
        return headers

    def _object_url(self, filename: str) -> str:
        safe_name = validate_storage_filename(filename)
        encoded_bucket = quote(self._bucket, safe="")
        encoded_name = quote(safe_name, safe="")
        return f"{self._base_url}/storage/v1/object/{encoded_bucket}/{encoded_name}"

    def _bucket_url(self) -> str:
        encoded_bucket = quote(self._bucket, safe="")
        return f"{self._base_url}/storage/v1/bucket/{encoded_bucket}"

    def _redact(self, message: str) -> str:
        if self._service_role_key and self._service_role_key in message:
            return message.replace(self._service_role_key, "[REDACTED]")
        return message

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            if self._external_client is not None:
                return self._external_client.request(
                    method, url, timeout=self._timeout, **kwargs
                )
            with httpx.Client(timeout=self._timeout) as client:
                return client.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            logger.error(
                "Supabase Storage %s request timed out after %.1fs.",
                method,
                self._timeout,
            )
            raise StorageError("Remote storage request timed out.") from exc
        except httpx.HTTPError as exc:
            logger.error(
                "Supabase Storage %s transport error: %s",
                method,
                self._redact(type(exc).__name__),
            )
            raise StorageError("Remote storage service is unavailable.") from exc

    def save(
        self,
        filename: str,
        content: bytes,
        content_type: str = "application/pdf",
    ) -> str:
        safe_name = validate_storage_filename(filename)
        url = self._object_url(safe_name)
        headers = self._auth_headers(
            {
                "Content-Type": content_type or "application/pdf",
                "x-upsert": "false",
            }
        )
        response = self._request("POST", url, headers=headers, content=content)
        if response.status_code not in (200, 201):
            logger.error(
                "Supabase Storage upload failed for '%s' (HTTP %s).",
                safe_name,
                response.status_code,
            )
            raise StorageError(
                f"Remote storage upload failed (HTTP {response.status_code})."
            )
        return safe_name

    @staticmethod
    def _is_not_found_response(response: httpx.Response) -> bool:
        """
        Supabase Storage returns HTTP 404 (or HTTP 400 with statusCode '404' / 'not_found')
        when a referenced object does not exist.
        """
        if response.status_code == 404:
            return True
        if response.status_code == 400:
            body_lower = response.content.lower()
            return b"not_found" in body_lower or b"404" in body_lower
        return False

    def read(self, filename: str) -> bytes:
        safe_name = validate_storage_filename(filename)
        url = self._object_url(safe_name)
        response = self._request("GET", url, headers=self._auth_headers())
        if self._is_not_found_response(response):
            raise StorageNotFoundError(
                f"File '{safe_name}' not found in remote storage."
            )
        if response.status_code != 200:
            logger.error(
                "Supabase Storage download failed for '%s' (HTTP %s).",
                safe_name,
                response.status_code,
            )
            raise StorageError(
                f"Remote storage download failed (HTTP {response.status_code})."
            )
        return response.content

    def delete(self, filename: str) -> bool:
        safe_name = validate_storage_filename(filename)
        url = self._object_url(safe_name)
        response = self._request("DELETE", url, headers=self._auth_headers())
        if response.status_code in (200, 204):
            return True
        if self._is_not_found_response(response):
            return False
        logger.error(
            "Supabase Storage delete failed for '%s' (HTTP %s).",
            safe_name,
            response.status_code,
        )
        raise StorageError(
            f"Remote storage delete failed (HTTP {response.status_code})."
        )

    def exists(self, filename: str) -> bool:
        safe_name = validate_storage_filename(filename)
        url = self._object_url(safe_name)
        response = self._request("HEAD", url, headers=self._auth_headers())
        if response.status_code == 200:
            return True
        if response.status_code in (400, 404):
            return False
        logger.error(
            "Supabase Storage exists check failed for '%s' (HTTP %s).",
            safe_name,
            response.status_code,
        )
        raise StorageError(
            f"Remote storage existence check failed (HTTP {response.status_code})."
        )

    def health_check(self) -> Tuple[bool, str]:
        try:
            response = self._request(
                "GET",
                self._bucket_url(),
                headers=self._auth_headers(),
            )
            if response.status_code == 200:
                return True, "supabase storage bucket reachable"
            logger.error(
                "Supabase Storage health check failed (HTTP %s).",
                response.status_code,
            )
            return False, f"supabase storage health check failed (HTTP {response.status_code})"
        except StorageError as exc:
            return False, self._redact(str(exc))


def get_storage_service(cfg: Optional[Settings] = None) -> StorageBackend:
    """
    Factory returning the active StorageBackend based on `STORAGE_BACKEND`.
    Defaults to LocalStorageBackend when STORAGE_BACKEND='local'.
    """
    active_cfg = cfg or settings
    try:
        active_cfg.validate_storage_config()
    except RuntimeError as exc:
        raise StorageConfigurationError(str(exc)) from exc

    if active_cfg.storage_backend_normalized == "supabase":
        return SupabaseStorageBackend(
            supabase_url=active_cfg.SUPABASE_URL or "",
            service_role_key=active_cfg.SUPABASE_SERVICE_ROLE_KEY or "",
            bucket=active_cfg.SUPABASE_STORAGE_BUCKET,
            timeout_seconds=active_cfg.SUPABASE_STORAGE_TIMEOUT_SECONDS,
        )

    return LocalStorageBackend(base_dir=active_cfg.UPLOAD_DIR)
