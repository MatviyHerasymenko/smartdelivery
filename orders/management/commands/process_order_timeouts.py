"""Management command for periodic order timeout processing (T4 & T8).

Intended to run every minute via cron or Windows Task Scheduler.
Delegates strictly to `orders.services.process_all_overdue_orders()`, which
locks each candidate row with `select_for_update(skip_locked=True)` inside
an individual `transaction.atomic()` block.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from orders.services import process_all_overdue_orders


class Command(BaseCommand):
    help = (
        "Скасовує прострочені замовлення за таймаутами підтвердження партнера (T4) "
        "та пошуку кур'єра (T8)."
    )

    def handle(self, *args, **options) -> None:
        counts = process_all_overdue_orders()
        self.stdout.write(
            self.style.SUCCESS(
                "Оброблено таймаути замовлень: "
                f"partner_timeout={counts['partner_timeout']}, "
                f"courier_timeout={counts['courier_timeout']}, "
                f"всього={counts['total']}."
            )
        )
