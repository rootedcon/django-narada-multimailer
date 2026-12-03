"""Optional queue adapters: they only wake process_due earlier, never required."""

from . import conf


class NoQueue:
    """Default adapter: nothing to wake, the periodic sweep picks the work up."""

    def wake(self):
        return None


class RQQueue:
    """Enqueues the sweep on an RQ queue (needs django-rq)."""

    def wake(self):
        import django_rq

        from .tasks import process_due_job

        name = conf.get("QUEUE_OPTIONS").get("queue", "default")
        django_rq.get_queue(name).enqueue(process_due_job)


class CeleryQueue:
    """Sends the sweep to Celery."""

    def wake(self):
        from .tasks import process_due_task

        if process_due_task is None:
            raise RuntimeError("Celery is not installed")
        process_due_task.apply_async(**conf.get("QUEUE_OPTIONS"))
