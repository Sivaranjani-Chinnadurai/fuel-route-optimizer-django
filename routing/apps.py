"""App configuration for the routing application."""

from django.apps import AppConfig


class RoutingConfig(AppConfig):
    """Configuration for the fuel route optimization app."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "routing"
