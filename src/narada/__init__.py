"""narada-multimailer: multi-provider email delivery for Django."""

__version__ = "0.1.0a1"

_EXPORTS = {
    "Envelope": "narada.envelope",
    "Attachment": "narada.envelope",
    "NaradaMultiMailer": "narada.mailer",
    "SendResult": "narada.mailer",
    "DeliveryResult": "narada.mailer",
    "send": "narada.mailer",
    "send_many": "narada.mailer",
    "send_mailing": "narada.mailer",
    "Mailing": "narada.mailing",
    "Variant": "narada.mailing",
    "Recipient": "narada.mailing",
    "MailingResult": "narada.mailing",
    "get_mailing": "narada.mailing",
    "process_due": "narada.mailer",
    "get_delivery": "narada.mailer",
    "changed_since": "narada.mailer",
    "Allow": "narada.hooks",
    "Block": "narada.hooks",
    "Rewrite": "narada.hooks",
    "Pause": "narada.hooks",
    "SendCheck": "narada.hooks",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name):
    # Lazy exports: models cannot be imported before the app registry is ready.
    if name in _EXPORTS:
        from importlib import import_module

        return getattr(import_module(_EXPORTS[name]), name)
    raise AttributeError(f"module 'narada' has no attribute {name!r}")
