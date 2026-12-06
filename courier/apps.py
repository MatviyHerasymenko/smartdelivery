"""Django AppConfig for the courier delivery workflow application."""

from django.apps import AppConfig


class CourierConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "courier"
    verbose_name = "Доставка та черга кур'єрів"
