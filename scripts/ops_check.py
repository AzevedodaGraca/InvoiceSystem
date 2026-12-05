#!/usr/bin/env python3
"""
=============================================================================
InvoiceSystem — Portfolio Edition Operational Health Check CLI (Zero Redis)
=============================================================================
Usage:
  .venv/bin/python scripts/ops_check.py
  .venv/bin/python scripts/ops_check.py --json
  .venv/bin/python scripts/ops_check.py --disk-warn 80

Exit codes:
  0 — All operational checks healthy
  1 — One or more degraded conditions detected (alerts reported)

Note:
  - Never exposes passwords, tokens, connection strings, or webhook URLs.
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
from src.services.ops_service import collect_operational_status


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
    webhook_url: Optional[str] = None,
    output_json: bool = False,
) -> int:
    """Execute operational checks (PostgreSQL + Storage) and optional webhook alert."""
    report = collect_operational_status(
        disk_warn_percent=disk_warn_percent,
    )

    effective_webhook = webhook_url if webhook_url is not None else settings.ALERT_WEBHOOK_URL
    if report["status"] != "healthy" and effective_webhook:
        report["webhook_notified"] = send_webhook_alert(effective_webhook, report)

    if output_json:
        print(json.dumps(report, indent=2, default=str))
    else:
        status_label = report["status"].upper()
        checks = report["checks"]
        storage = report["storage"]
        print(
            f"[OPS] status={status_label} mode={report['mode']} "
            f"db={checks['database']} storage={checks['storage']} "
            f"backend={storage['backend']} disk={storage['disk_used_percent']}%"
        )
        if report["alerts"]:
            for alert in report["alerts"]:
                print(f"[ALERT] {alert}")

    return 0 if report["status"] == "healthy" else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="InvoiceSystem Portfolio Edition Operational Health Check CLI."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="Emit full sanitized report as JSON.",
    )
    parser.add_argument(
        "--disk-warn",
        type=int,
        default=None,
        help="Disk usage warning threshold percentage (default from OPS_DISK_WARN_PERCENT).",
    )
    parser.add_argument(
        "--webhook-url",
        type=str,
        default=None,
        help="Optional alert webhook URL override (defaults to ALERT_WEBHOOK_URL).",
    )
    args = parser.parse_args()

    return run_ops_check(
        disk_warn_percent=args.disk_warn,
        webhook_url=args.webhook_url,
        output_json=args.output_json,
    )


if __name__ == "__main__":
    sys.exit(main())
