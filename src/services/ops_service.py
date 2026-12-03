"""
=============================================================================
InvoiceSystem — Operational Status & Monitoring Service (Stage 6.4)
=============================================================================
Collects sanitized operational telemetry for a single-user deployment without
external monitoring stacks (no Prometheus/Grafana/Flower):
- PostgreSQL connectivity & job status/stale counts
- Redis connectivity, Celery queue length & memory utilization
- Celery worker availability (inspect ping)
- Storage writability & disk usage percentage / free MB
- Latest Stage 6.2 backup manifest status & age

Security guarantees:
- Never exposes passwords, tokens, connection strings, or internal absolute paths.
- Handles unavailable services gracefully (degraded status, never unhandled 500).
=============================================================================
"""

import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import redis
from sqlalchemy import and_, func, or_, text as sa_text
from sqlalchemy.orm import Session

from src.config import settings
from src.database.models import Job, JobStatus
from src.database.session import get_sync_db
from src.services.backup_service import list_backups
from src.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

REDIS_MEMORY_WARN_PERCENT = 85.0


def _check_database_and_jobs(
    db: Optional[Session],
    stale_pending_minutes: int,
) -> Dict[str, Any]:
    """Query PostgreSQL health, job status counts, and stale job counts."""
    result: Dict[str, Any] = {
        "status": "error",
        "jobs": {
            "PENDING": 0,
            "PROCESSING": 0,
            "COMPLETED": 0,
            "FAILED": 0,
            "stale_pending": 0,
            "stale_processing": 0,
            "stale_total": 0,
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

        now = datetime.utcnow()
        pending_threshold = now - timedelta(minutes=max(1, stale_pending_minutes))

        stale_processing = (
            session.query(func.count(Job.id))
            .filter(
                and_(
                    Job.status == JobStatus.PROCESSING,
                    Job.lease_expires_at.isnot(None),
                    Job.lease_expires_at < now,
                )
            )
            .scalar()
            or 0
        )
        stale_pending = (
            session.query(func.count(Job.id))
            .filter(
                and_(
                    Job.status == JobStatus.PENDING,
                    Job.updated_at < pending_threshold,
                )
            )
            .scalar()
            or 0
        )
        result["jobs"]["stale_processing"] = int(stale_processing)
        result["jobs"]["stale_pending"] = int(stale_pending)
        result["jobs"]["stale_total"] = int(stale_processing) + int(stale_pending)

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


def _check_redis_and_queue(broker_url: str) -> Dict[str, Any]:
    """Check Redis connectivity, Celery queue depth, and Redis memory usage."""
    result: Dict[str, Any] = {
        "status": "error",
        "celery_queue_length": None,
        "used_memory_mb": None,
        "maxmemory_mb": None,
        "memory_used_percent": None,
        "memory_warning": False,
    }
    try:
        client = redis.from_url(
            broker_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        if not client.ping():
            return result

        result["status"] = "ok"
        result["celery_queue_length"] = int(client.llen("celery"))

        mem_info = client.info("memory")
        used_bytes = int(mem_info.get("used_memory") or 0)
        max_bytes = int(mem_info.get("maxmemory") or 0)
        result["used_memory_mb"] = round(used_bytes / (1024 * 1024), 2)
        if max_bytes > 0:
            result["maxmemory_mb"] = round(max_bytes / (1024 * 1024), 2)
            pct = round((used_bytes / max_bytes) * 100.0, 1)
            result["memory_used_percent"] = pct
            result["memory_warning"] = pct >= REDIS_MEMORY_WARN_PERCENT
    except Exception as exc:
        logger.error(f"Ops check Redis error: {type(exc).__name__}")
        result["status"] = "error"

    return result


def _check_celery_workers(ping_timeout: float = 1.5) -> Dict[str, Any]:
    """Inspect active Celery workers without exposing broker URLs or credentials."""
    result: Dict[str, Any] = {
        "status": "offline",
        "workers_online": 0,
    }
    try:
        inspector = celery_app.control.inspect(timeout=ping_timeout)
        pong = inspector.ping() or {}
        online = len(pong)
        result["workers_online"] = online
        result["status"] = "ok" if online > 0 else "offline"
    except Exception as exc:
        logger.warning(f"Ops check Celery inspect error: {type(exc).__name__}")
        result["status"] = "offline"
        result["workers_online"] = 0

    return result


def _check_storage_and_disk(upload_dir: str, disk_warn_percent: int) -> Dict[str, Any]:
    """Check upload directory writability and filesystem disk usage without exposing paths."""
    result: Dict[str, Any] = {
        "status": "error",
        "writable": False,
        "disk_used_percent": None,
        "disk_free_mb": None,
        "disk_total_mb": None,
        "disk_warning": False,
    }
    try:
        resolved = os.path.abspath(upload_dir)
        writable = os.path.isdir(resolved) and os.access(resolved, os.W_OK)
        result["writable"] = writable
        result["status"] = "ok" if writable else "error"

        usage_target = resolved if os.path.exists(resolved) else os.path.dirname(resolved) or "."
        usage = shutil.disk_usage(usage_target)
        used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
        result["disk_used_percent"] = used_pct
        result["disk_free_mb"] = round(usage.free / (1024 * 1024), 1)
        result["disk_total_mb"] = round(usage.total / (1024 * 1024), 1)
        result["disk_warning"] = used_pct >= float(disk_warn_percent)
    except Exception as exc:
        logger.error(f"Ops check storage error: {type(exc).__name__}")
        result["status"] = "error"

    return result


def _check_latest_backup(backup_dir: str, max_age_hours: int) -> Dict[str, Any]:
    """Inspect latest managed Stage 6.2 backup manifest status and age."""
    result: Dict[str, Any] = {
        "status": "missing",
        "latest_backup_id": None,
        "created_at_utc": None,
        "age_hours": None,
        "is_stale": True,
    }
    try:
        backups = list_backups(Path(backup_dir))
        if not backups:
            return result

        latest = backups[0]
        result["latest_backup_id"] = latest.get("backup_id")
        b_status = latest.get("status", "UNKNOWN")
        result["status"] = b_status
        created_str = latest.get("created_at_utc")
        result["created_at_utc"] = created_str

        if created_str:
            created_dt = datetime.strptime(created_str, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
            age_hours = round(
                (datetime.now(timezone.utc) - created_dt).total_seconds() / 3600.0, 2
            )
            result["age_hours"] = max(0.0, age_hours)
            result["is_stale"] = (b_status != "COMPLETE") or (age_hours > float(max_age_hours))
        else:
            result["is_stale"] = True
    except Exception as exc:
        logger.error(f"Ops check backup inspection error: {type(exc).__name__}")
        result["status"] = "error"
        result["is_stale"] = True

    return result


def collect_operational_status(
    db: Optional[Session] = None,
    disk_warn_percent: Optional[int] = None,
    backup_max_age_hours: Optional[int] = None,
    stale_pending_minutes: Optional[int] = None,
    upload_dir: Optional[str] = None,
    backup_dir: Optional[str] = None,
    broker_url: Optional[str] = None,
    check_workers: bool = True,
) -> Dict[str, Any]:
    """
    Collect complete, secret-free operational status across all InvoiceSystem components.
    """
    eff_disk_warn = int(
        disk_warn_percent if disk_warn_percent is not None else settings.OPS_DISK_WARN_PERCENT
    )
    eff_backup_age = int(
        backup_max_age_hours if backup_max_age_hours is not None else settings.OPS_BACKUP_MAX_AGE_HOURS
    )
    eff_stale_min = int(
        stale_pending_minutes if stale_pending_minutes is not None else settings.OPS_STALE_PENDING_MINUTES
    )

    db_info = _check_database_and_jobs(db, eff_stale_min)
    redis_info = _check_redis_and_queue(broker_url or settings.CELERY_BROKER_URL)
    worker_info = _check_celery_workers() if check_workers else {"status": "skipped", "workers_online": None}
    storage_info = _check_storage_and_disk(upload_dir or settings.UPLOAD_DIR, eff_disk_warn)
    backup_info = _check_latest_backup(backup_dir or settings.BACKUP_DIR, eff_backup_age)

    alerts: List[str] = []
    if db_info["status"] != "ok":
        alerts.append("PostgreSQL database is unavailable.")
    if redis_info["status"] != "ok":
        alerts.append("Redis broker is unavailable.")
    if redis_info.get("memory_warning"):
        alerts.append(
            f"Redis memory usage high ({redis_info['memory_used_percent']}% of maxmemory; noeviction active)."
        )
    if storage_info["status"] != "ok":
        alerts.append("Upload storage directory is not writable.")
    if storage_info.get("disk_warning"):
        alerts.append(
            f"Disk usage exceeds threshold ({storage_info['disk_used_percent']}% >= {eff_disk_warn}%)."
        )
    if check_workers and worker_info["status"] != "ok":
        alerts.append("No Celery workers online.")
    if db_info["jobs"]["stale_total"] > 0:
        alerts.append(
            f"{db_info['jobs']['stale_total']} stale background job(s) detected "
            f"(pending={db_info['jobs']['stale_pending']}, processing={db_info['jobs']['stale_processing']})."
        )
    if backup_info["status"] == "missing":
        alerts.append("No managed Stage 6.2 backups found.")
    elif backup_info["status"] != "COMPLETE":
        alerts.append(f"Latest backup status is '{backup_info['status']}' (expected COMPLETE).")
    elif backup_info["is_stale"]:
        alerts.append(
            f"Latest backup is older than {eff_backup_age}h (age={backup_info['age_hours']}h)."
        )

    return {
        "status": "healthy" if not alerts else "degraded",
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checks": {
            "database": db_info["status"],
            "redis": redis_info["status"],
            "storage": storage_info["status"],
            "celery_worker": worker_info["status"],
            "backup": "ok" if (backup_info["status"] == "COMPLETE" and not backup_info["is_stale"]) else "warning",
        },
        "jobs": db_info["jobs"],
        "queue": {
            "celery_length": redis_info["celery_queue_length"],
            "redis_used_memory_mb": redis_info["used_memory_mb"],
            "redis_maxmemory_mb": redis_info["maxmemory_mb"],
            "redis_memory_used_percent": redis_info["memory_used_percent"],
        },
        "workers": worker_info,
        "storage": storage_info,
        "backup": backup_info,
        "thresholds": {
            "disk_warn_percent": eff_disk_warn,
            "backup_max_age_hours": eff_backup_age,
            "stale_pending_minutes": eff_stale_min,
        },
        "alerts": alerts,
    }
