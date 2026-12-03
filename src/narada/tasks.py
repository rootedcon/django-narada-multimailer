"""Entry points for the optional queue adapters; they hold no logic."""


def process_due_job():
    """Plain function a queue worker can run (RQ, or anything that calls it)."""
    from .mailer import process_due

    return process_due()


try:  # Celery is optional: register the task only when it is installed.
    from celery import shared_task
except ImportError:  # pragma: no cover
    process_due_task = None
else:
    process_due_task = shared_task(name="narada.process_due", ignore_result=True)(
        process_due_job
    )
