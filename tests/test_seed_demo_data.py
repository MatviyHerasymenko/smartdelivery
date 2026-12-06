"""PostgreSQL tests for idempotent `seed_demo_data` management command."""

from __future__ import annotations

import io
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase

from accounts.models import CourierProfile, User, UserRole
from catalog.models import MenuItem, Modifier, ModifierSelectionType, Venue, VenueCategory, WorkingHoursMode
from core.models import PlatformSettings, SupportTicket, TicketCategory, TicketStatus
from finance.models import (
    ClientDebt,
    DebtStatus,
    FinanceRequest,
    FinanceRequestStatus,
    LedgerEntry,
    OrderSettlement,
)
from finance.selectors import get_courier_balance, get_courier_cash_on_hand
from finance.tests.test_settlement_and_scenarios import (
    assert_courier_identity,
    assert_platform_control_identity,
)
from orders.constants import OrderStatus
from orders.models import CourierReview, Order, OrderFeedback, VenueReview


class SeedDemoDataTests(TestCase):
    """Verify `seed_demo_data` completeness, idempotency, and global financial identity."""

    def test_seed_demo_data_is_idempotent_and_satisfies_global_identity(self) -> None:
        out1 = io.StringIO()
        call_command("seed_demo_data", stdout=out1)
        self.assertIn("Демонстраційні дані SmartDelivery готові", out1.getvalue())

        # Verify representative entities were created (preserving single admin + rich Kyiv scale)
        self.assertEqual(User.objects.filter(role=UserRole.ADMIN, is_staff=True).count(), 1)
        self.assertGreaterEqual(VenueCategory.objects.filter(is_active=True).count(), 8)
        self.assertGreaterEqual(Venue.objects.filter(owner__is_verified=True).count(), 18)
        self.assertGreaterEqual(Venue.objects.filter(owner__is_verified=False).count(), 3)
        self.assertGreaterEqual(Venue.objects.filter(is_accepting_orders=False).count(), 2)
        self.assertGreaterEqual(
            Venue.objects.filter(commission_percent_override__isnull=False).count(), 4
        )
        self.assertGreaterEqual(
            User.objects.filter(role=UserRole.COURIER, is_verified=True).count(), 10
        )
        self.assertGreaterEqual(
            User.objects.filter(role=UserRole.COURIER, is_verified=False).count(), 3
        )
        self.assertGreaterEqual(User.objects.filter(role=UserRole.CLIENT).count(), 18)

        # Schedule diversity: night shift (closes_at < opens_at) and 24/7 (all_day)
        self.assertTrue(
            Venue.objects.filter(working_hours__mode=WorkingHoursMode.ALL_DAY).exists()
        )
        night_venue = Venue.objects.filter(name__icontains="Нічний").first()
        self.assertIsNotNone(night_venue)
        assert night_venue is not None
        self.assertIsNotNone(night_venue.commission_percent_override)
        first_wh = night_venue.working_hours.first()
        self.assertIsNotNone(first_wh)
        assert first_wh is not None
        self.assertLess(first_wh.closes_at, first_wh.opens_at)

        # Modifiers (single + multiple) and stop-list items/modifiers exist
        self.assertTrue(
            MenuItem.objects.filter(modifier_groups__selection_type=ModifierSelectionType.SINGLE).exists()
        )
        self.assertTrue(
            MenuItem.objects.filter(modifier_groups__selection_type=ModifierSelectionType.MULTIPLE).exists()
        )
        self.assertTrue(MenuItem.objects.filter(is_available=False).exists())
        self.assertTrue(Modifier.objects.filter(is_available=False).exists())

        # Orders span ALL 7 statuses (40+ orders total, 25+ delivered)
        self.assertGreaterEqual(Order.objects.count(), 45)
        self.assertGreaterEqual(Order.objects.filter(status=OrderStatus.DELIVERED).count(), 25)
        statuses = set(Order.objects.values_list("status", flat=True))
        self.assertEqual(statuses, set(OrderStatus.values))

        # Courier 1 has positive cash on hand; Courier 5 reached cash limit; Client 2 has open debt
        courier1_profile = CourierProfile.objects.get(
            user__email="courier1@smartdelivery.local"
        )
        self.assertGreater(get_courier_cash_on_hand(courier1_profile), Decimal("0.00"))
        courier5_profile = CourierProfile.objects.get(
            user__email="courier5@smartdelivery.local"
        )
        self.assertGreaterEqual(
            get_courier_cash_on_hand(courier5_profile),
            PlatformSettings.load().courier_cash_limit,
        )
        self.assertTrue(
            ClientDebt.objects.filter(
                client__email="client2@smartdelivery.local",
                status=DebtStatus.OPEN,
            ).exists()
        )
        self.assertGreaterEqual(ClientDebt.objects.filter(status=DebtStatus.OPEN).count(), 3)
        self.assertTrue(ClientDebt.objects.filter(status=DebtStatus.PAID).exists())
        self.assertTrue(ClientDebt.objects.filter(status=DebtStatus.WRITTEN_OFF).exists())

        # Reversals, reviews, feedbacks, support tickets, and finance requests populated
        self.assertGreaterEqual(LedgerEntry.objects.filter(reversal_of__isnull=False).count(), 2)
        self.assertGreaterEqual(VenueReview.objects.count(), 15)
        self.assertGreaterEqual(CourierReview.objects.count(), 15)
        self.assertGreaterEqual(OrderFeedback.objects.count(), 8)
        self.assertGreaterEqual(SupportTicket.objects.count(), 6)
        self.assertTrue(
            SupportTicket.objects.filter(category=TicketCategory.COURIER_EMERGENCY).exists()
        )
        self.assertTrue(SupportTicket.objects.filter(ticket_status=TicketStatus.RESOLVED).exists())
        self.assertTrue(FinanceRequest.objects.filter(request_status=FinanceRequestStatus.PENDING).exists())
        self.assertTrue(FinanceRequest.objects.filter(request_status=FinanceRequestStatus.APPROVED).exists())
        self.assertTrue(FinanceRequest.objects.filter(request_status=FinanceRequestStatus.REJECTED).exists())

        # Global platform identity & courier identity hold after first run
        assert_platform_control_identity(self)
        for cp in CourierProfile.objects.all():
            assert_courier_identity(self, cp)

        snapshot_counts = {
            "users": User.objects.count(),
            "venues": Venue.objects.count(),
            "items": MenuItem.objects.count(),
            "modifiers": Modifier.objects.count(),
            "orders": Order.objects.count(),
            "settlements": OrderSettlement.objects.count(),
            "ledger": LedgerEntry.objects.count(),
            "debts": ClientDebt.objects.count(),
            "courier1_balance": get_courier_balance(courier1_profile),
            "courier1_cash": get_courier_cash_on_hand(courier1_profile),
        }

        # Second run must be completely idempotent (no duplicates, no errors)
        out2 = io.StringIO()
        call_command("seed_demo_data", stdout=out2)
        self.assertIn("створено за цей запуск: 0", out2.getvalue())

        self.assertEqual(User.objects.count(), snapshot_counts["users"])
        self.assertEqual(Venue.objects.count(), snapshot_counts["venues"])
        self.assertEqual(MenuItem.objects.count(), snapshot_counts["items"])
        self.assertEqual(Modifier.objects.count(), snapshot_counts["modifiers"])
        self.assertEqual(Order.objects.count(), snapshot_counts["orders"])
        self.assertEqual(OrderSettlement.objects.count(), snapshot_counts["settlements"])
        self.assertEqual(LedgerEntry.objects.count(), snapshot_counts["ledger"])
        self.assertEqual(ClientDebt.objects.count(), snapshot_counts["debts"])
        self.assertEqual(
            get_courier_balance(courier1_profile), snapshot_counts["courier1_balance"]
        )
        self.assertEqual(
            get_courier_cash_on_hand(courier1_profile), snapshot_counts["courier1_cash"]
        )

        assert_platform_control_identity(self)
