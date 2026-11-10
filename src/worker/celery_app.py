from celery import Celery

from src.config import settings

# Initialize Celery app
celery_app = Celery(
    "invoice_processor",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
)

# Configuration settings
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Auto-discover tasks in tasks.py
    imports=["src.worker.tasks"],
)
