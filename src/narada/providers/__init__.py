"""Provider registry: builds the provider objects declared in settings."""

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

from .. import conf
from .base import Provider
from .django_backend import DjangoBackendProvider

__all__ = ["Provider", "DjangoBackendProvider", "get_provider"]


def get_provider(name):
    """Build the provider declared under this name."""
    declared = conf.providers_config()
    if name not in declared:
        raise ImproperlyConfigured(f"NARADA provider '{name}' is not declared")
    config = declared[name]
    # "class" plugs a custom Provider; otherwise a Django backend is wrapped.
    cls = config.get("class")
    if cls is None:
        return DjangoBackendProvider(name, config)
    if isinstance(cls, str):
        cls = import_string(cls)
    return cls(name, config)
