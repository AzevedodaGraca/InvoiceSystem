"""
=============================================================================
InvoiceSystem — Portfolio Edition Operational Status Service (Zero Redis/Celery)
=============================================================================
Collects sanitized operational telemetry without Redis or Celery:
- PostgreSQL connectivity & historical job counts
- Storage backend health (local filesystem or private Supabase Storage bucket)
- Optional local disk utilization (when using local storage)

Security guarantees:
- Never exposes passwords, tokens, connection strings, or internal absolute paths.
- Handles unavailable services gracefully (degraded status, never unhandled 500).
=============================================================================
"""

import logging
import os
import shutil
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, text as sa_text
from sqlalchemy.orm import Session

from src.config import Settings, settings
from src.database.models import Job
from src.database.session import get_sync_db
from src.services.storage_service import StorageError, get_storage_service

logger = logging.getLogger(__name__)


def _check_database_and_jobs(db: Optional[Session]) -> Dict[str, Any]:
    """Query PostgreSQL health and historical job status counts."""
    result: Dict[str, Any] = {
        "status": "error",
        "jobs": {
            "PENDING": 0,
            "PROCESSING": 0,
            "COMPLETED": 0,
            "FAILED": 0,
        },
    }

    def _run_queries(session: Session) -> None:
        session.execute(sa_text("SELECT 1"))
        result["status"] = "ok"

        rows = (
            session.query(Job.status, func.count(Job.id))
            .group_by(Job.status)
            .all()
        )
        for status_val, cnt in rows:
            key = status_val.value if hasattr(status_val, "value") else str(status_val)
            result["jobs"][key] = int(cnt)

    try:
        if db is not None:
            _run_queries(db)
        else:
            with get_sync_db() as session:
                _run_queries(session)
    except Exception as exc:
        logger.error(f"Ops check database error: {type(exc).__name__}")
        result["status"] = "error"

    return result


def _check_storage(
    cfg: Settings,
    upload_dir: Optional[str],
    disk_warn_percent: int,
) -> Dict[str, Any]:
    """Check configured storage backend health (local or Supabase) without leaking secrets."""
    result: Dict[str, Any] = {
        "backend": cfg.storage_backend_normalized,
        "status": "error",
        "detail": "storage unavailable",
        "disk_used_percent": None,
        "disk_free_mb": None,
        "disk_total_mb": None,
        "disk_warning": False,
    }

    try:
        if upload_dir is not None and cfg.storage_backend_normalized == "local":
            resolved = os.path.abspath(upload_dir)
            writable = os.path.isdir(resolved) and os.access(resolved, os.W_OK)
            result["status"] = "ok" if writable else "error"
            result["detail"] = (
                "local storage writable"
                if writable
                else "local storage directory is missing or not writable"
            )
            usage_target = resolved if os.path.exists(resolved) else os.path.dirname(resolved) or "."
            usage = shutil.disk_usage(usage_target)
            used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
            result["disk_used_percent"] = used_pct
            result["disk_free_mb"] = round(usage.free / (1024 * 1024), 1)
            result["disk_total_mb"] = round(usage.total / (1024 * 1024), 1)
            result["disk_warning"] = used_pct >= float(disk_warn_percent)
            return result

        storage = get_storage_service(cfg)
        ok, detail = storage.health_check()
        result["backend"] = storage.backend_name
        result["status"] = "ok" if ok else "error"
        result["detail"] = detail

        if storage.backend_name == "local":
            resolved = os.path.abspath(cfg.UPLOAD_DIR)
            usage_target = resolved if os.path.exists(resolved) else os.path.dirname(resolved) or "."
            usage = shutil.disk_usage(usage_target)
            used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
            result["disk_used_percent"] = used_pct
            result["disk_free_mb"] = round(usage.free / (1024 * 1024), 1)
            result["disk_total_mb"] = round(usage.total / (1024 * 1024), 1)
            result["disk_warning"] = used_pct >= float(disk_warn_percent)
    except StorageError as exc:
        logger.error(f"Ops check storage error: {type(exc).__name__}")
        result["status"] = "error"
        result["detail"] = str(exc)
    except Exception as exc:
        logger.error(f"Ops check storage error: {type(exc).__name__}")
        result["status"] = "error"
        result["detail"] = "storage health check failed"

    return result


def collect_operational_status(
    db: Optional[Session] = None,
    disk_warn_percent: Optional[int] = None,
    upload_dir: Optional[str] = None,
    cfg: Optional[Settings] = None,
) -> Dict[str, Any]:
    """
    Collect secret-free operational status for Portfolio Edition (PostgreSQL + Storage).
    Zero Redis or Celery dependencies.
    """
    active_cfg = cfg or settings
    eff_disk_warn = int(
        disk_warn_percent if disk_warn_percent is not None else active_cfg.OPS_DISK_WARN_PERCENT
    )

    db_info = _check_database_and_jobs(db)
    storage_info = _check_storage(active_cfg, upload_dir, eff_disk_warn)

    alerts: List[str] = []
    if db_info["status"] != "ok":
        alerts.append("PostgreSQL database is unavailable.")
    if storage_info["status"] != "ok":
        alerts.append("Configured storage backend is unavailable.")
    if storage_info.get("disk_warning"):
        alerts.append(
            f"Disk usage exceeds threshold ({storage_info['disk_used_percent']}% >= {eff_disk_warn}%)."
        )

    return {
        "status": "healthy" if not alerts else "degraded",
        "mode": "synchronous",
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checks": {
            "database": db_info["status"],
            "storage": storage_info["status"],
        },
        "jobs": db_info["jobs"],
        "storage": storage_info,
        "thresholds": {
            "disk_warn_percent": eff_disk_warn,
        },
        "alerts": alerts,
    }
