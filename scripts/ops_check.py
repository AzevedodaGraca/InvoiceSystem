#!/usr/bin/env python3
"""
=============================================================================
InvoiceSystem — Operational Health Check & Alerting CLI (Stage 6.4)
=============================================================================
Usage:
  .venv/bin/python scripts/ops_check.py
  .venv/bin/python scripts/ops_check.py --json
  .venv/bin/python scripts/ops_check.py --disk-warn 80 --backup-max-age 36
  .venv/bin/python scripts/ops_check.py --recover-stale

Exit codes:
  0 — All operational checks healthy
  1 — One or more degraded conditions detected (alerts reported)

Note:
  - Never exposes passwords, tokens, connection strings, or webhook URLs.
  - `--recover-stale` is strictly opt-in and reuses the existing `recover_stale_jobs`
    implementation with `FOR UPDATE SKIP LOCKED` and `max_retries=3`.
=============================================================================
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

# Ensure workspace root is on sys.path
WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, WORKSPACE_ROOT)

from src.config import settings
from src.database.session import get_sync_db
from src.services.ops_service import collect_operational_status
from src.worker.tasks import recover_stale_jobs


def send_webhook_alert(webhook_url: str, report: Dict[str, Any]) -> bool:
    """
    Send a sanitized alert summary to an optional webhook URL.
    Handles network/HTTP errors gracefully without crashing or logging the webhook URL.
    """
    if not webhook_url or not webhook_url.strip():
        return False

    summary_lines = [f"[InvoiceSystem Alert] Status: {report.get('status', 'degraded').upper()}"]
    for alert in report.get("alerts", []):
        summary_lines.append(f"- {alert}")
    text_body = "\n".join(summary_lines)

    payload = {
        "text": text_body,       # Slack / Mattermost compatible
        "content": text_body,    # Discord compatible
        "status": report.get("status"),
        "checked_at_utc": report.get("checked_at_utc"),
        "alerts": report.get("alerts", []),
    }

    try:
        req = urllib.request.Request(
            webhook_url.strip(),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            status_code = getattr(resp, "status", 200)
            if 200 <= status_code < 300:
                return True
            print(
                f"[WARN] Webhook alert returned HTTP {status_code}.",
                file=sys.stderr,
            )
            return False
    except urllib.error.HTTPError as exc:
        print(
            f"[WARN] Webhook alert returned HTTP {exc.code}.",
            file=sys.stderr,
        )
        return False
    except Exception as exc:
        print(
            f"[WARN] Failed to deliver webhook alert ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return False


def run_ops_check(
    disk_warn_percent: Optional[int] = None,
    backup_max_age_hours: Optional[int] = None,
    stale_pending_minutes: Optional[int] = None,
    do_recover_stale: bool = False,
    max_retries: int = 3,
    webhook_url: Optional[str] = None,
    output_json: bool = False,
    check_workers: bool = True,
) -> int:
    """Execute operational checks, optional explicit stale-job recovery, and optional webhook alert."""
    recovery_result: Optional[Dict[str, Any]] = None

    if do_recover_stale:
        pending_min = int(
            stale_pending_minutes
            if stale_pending_minutes is not None
            else settings.OPS_STALE_PENDING_MINUTES
        )
        with get_sync_db() as sync_db:
            recovery_result = recover_stale_jobs(
                sync_db,
                max_retries=max_retries,
                pending_timeout_minutes=pending_min,
            )

    report = collect_operational_status(
        disk_warn_percent=disk_warn_percent,
        backup_max_age_hours=backup_max_age_hours,
        stale_pending_minutes=stale_pending_minutes,
        check_workers=check_workers,
    )
    if recovery_result is not None:
        report["stale_recovery"] = recovery_result

    if output_json:
        print(json.dumps(report, indent=2))
    else:
        status_label = report["status"].upper()
        checks = report["checks"]
        jobs = report["jobs"]
        queue = report["queue"]
        storage = report["storage"]
        backup = report["backup"]
        workers = report["workers"]

        print(f"InvoiceSystem Operational Check — {status_label} ({report['checked_at_utc']})")
        print(
            f"  Core checks  : db={checks['database']} | redis={checks['redis']} | "
            f"storage={checks['storage']} | worker={checks['celery_worker']} | backup={checks['backup']}"
        )
        print(
            f"  Workers/Queue: online={workers['workers_online']} | "
            f"celery_queue={queue['celery_length']} | redis_mem_mb={queue['redis_used_memory_mb']}"
        )
        print(
            f"  Jobs         : PENDING={jobs['PENDING']} PROCESSING={jobs['PROCESSING']} "
            f"COMPLETED={jobs['COMPLETED']} FAILED={jobs['FAILED']} (stale={jobs['stale_total']})"
        )
        print(
            f"  Disk         : used={storage['disk_used_percent']}% | "
            f"free={storage['disk_free_mb']} MB"
        )
        print(
            f"  Backup       : id={backup['latest_backup_id'] or 'NONE'} | "
            f"status={backup['status']} | age_h={backup['age_hours']}"
        )
        if recovery_result is not None:
            print(
                f"  Recovery run : recovered={recovery_result['recovered_count']} | "
                f"failed={recovery_result['failed_count']}"
            )
        if report["alerts"]:
            print("  Alerts:")
            for alert in report["alerts"]:
                print(f"    - {alert}")

    effective_webhook = webhook_url if webhook_url is not None else settings.ALERT_WEBHOOK_URL
    if report["status"] != "healthy" and effective_webhook:
        send_webhook_alert(effective_webhook, report)

    return 0 if report["status"] == "healthy" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ops_check.py",
        description="InvoiceSystem Operational Health Check & Alerting CLI",
    )
    parser.add_argument("--disk-warn", type=int, default=None, help="Disk usage warning threshold percent (default: 80).")
    parser.add_argument("--backup-max-age", type=int, default=None, help="Maximum allowed backup age in hours (default: 36).")
    parser.add_argument("--stale-minutes", type=int, default=None, help="PENDING job staleness threshold in minutes (default: 10).")
    parser.add_argument("--recover-stale", action="store_true", help="Explicitly invoke stale job recovery before reporting.")
    parser.add_argument("--max-retries", type=int, default=3, help="Max retries for --recover-stale (default: 3).")
    parser.add_argument("--webhook-url", default=None, help="Override ALERT_WEBHOOK_URL for degraded alerts.")
    parser.add_argument("--skip-workers", action="store_true", help="Skip Celery worker inspect ping.")
    parser.add_argument("--json", dest="output_json", action="store_true", help="Output full report as JSON.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return run_ops_check(
        disk_warn_percent=args.disk_warn,
        backup_max_age_hours=args.backup_max_age,
        stale_pending_minutes=args.stale_minutes,
        do_recover_stale=args.recover_stale,
        max_retries=args.max_retries,
        webhook_url=args.webhook_url,
        output_json=args.output_json,
        check_workers=not args.skip_workers,
    )


if __name__ == "__main__":
    sys.exit(main())
