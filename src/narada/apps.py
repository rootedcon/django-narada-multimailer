from django.apps import AppConfig


class NaradaConfig(AppConfig):
    name = "narada"
    verbose_name = "Narada multimailer"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        # Provider webhooks arrive through anymail's views and its signal.
        from anymail.signals import tracking

        from .tracking import handle_tracking_event

        tracking.connect(handle_tracking_event, dispatch_uid="narada.tracking")
