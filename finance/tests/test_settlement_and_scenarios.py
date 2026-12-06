"""Numerical scenarios (a)-(e), rounding edge cases, and global platform identity tests.

Covers docs/03_FSM_AND_FINANCE.md §7 and docs/04_IMPLEMENTATION_PLAN.md Stage 6:
- All 6 numerical scenarios (a)-(e) with exact amounts (I=500.00, D=80.00, p=15%).
- Rounding boundary: 333.33 * 15% = 49.9995 -> 50.00 (ROUND_HALF_UP matches PG ROUND).
- Venue custom commission override vs global commission and checkout snapshot isolation.
- Zero-remainder split invariant (partner + courier + commission == items_total + delivery_fee).
- Global platform control identity: C - W == CardIn + CashIn + DebtIn - PayOut - sum(B_v) - sum(B_c) + OD
  verified after EVERY step across scenarios (a)-(e).
- Courier control identity: B_c == Earn_c - Payout_c - Cash_c.
- Period summary selectors (`get_venue_financial_summary`, `get_courier_financial_summary`,
  `get_platform_summary`) and strict Decimal enforcement (forbidding float).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from django.db.models import F, Q, Sum
from django.db.models.functions import Coalesce
from django.test import TestCase
from django.utils import timezone

from accounts.models import CourierProfile, CourierTransportType, User
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    verify_user,
)
from catalog.models import Venue, VenueCategory
from catalog.services import create_venue_for_partner
from core.models import PlatformSettings
from core.money import MONEY_ZERO, q2
from courier.services import accept_order, deliver_order, fail_delivery, pickup_order
from finance.models import (
    ClientDebt,
    DebtCloseMethod,
    DebtStatus,
    LedgerEntry,
    LedgerEntryType,
    OrderSettlement,
    SettlementOutcome,
)
from finance.selectors import (
    get_courier_balance,
    get_courier_cash_on_hand,
    get_courier_financial_summary,
    get_platform_summary,
    get_venue_balance,
    get_venue_financial_summary,
)
from finance.services import (
    accept_cash_with_netting,
    accept_courier_cash,
    close_debt_by_admin,
    pay_debt_by_client,
    record_courier_payout,
    record_partner_payout,
    reverse_entry,
    write_off_debt,
)
from orders.constants import OrderStatus, PaymentMethod, PaymentStatus, ReasonCode
from orders.models import Order
from orders.services import admin_cancel_order, confirm_order, mark_order_ready


def assert_platform_control_identity(test_case: TestCase) -> None:
    """Verify the global platform identity (03_FSM_AND_FINANCE.md §7.1):

        C - W == CardIn + CashIn + DebtIn - PayOut - sum(B_v) - sum(B_c) + OD
    """
    c_total = q2(
        OrderSettlement.objects.aggregate(v=Coalesce(Sum("commission_amount"), MONEY_ZERO))["v"]
    )
    w_total = q2(
        ClientDebt.objects.filter(status=DebtStatus.WRITTEN_OFF).aggregate(
            v=Coalesce(Sum("amount"), MONEY_ZERO)
        )["v"]
    )
    card_in = q2(
        OrderSettlement.objects.filter(payment_method=PaymentMethod.CARD).aggregate(
            v=Coalesce(Sum(F("items_total") + F("delivery_fee")), MONEY_ZERO)
        )["v"]
    )
    cash_in = q2(
        LedgerEntry.objects.filter(
            entry_type=LedgerEntryType.COURIER_CASH_HANDOVER
        ).aggregate(v=Coalesce(Sum("amount"), MONEY_ZERO))["v"]
    )
    debt_in = q2(
        ClientDebt.objects.filter(status=DebtStatus.PAID).aggregate(
            v=Coalesce(Sum("amount"), MONEY_ZERO)
        )["v"]
    )
    payouts_raw = q2(
        LedgerEntry.objects.filter(
            entry_type__in=(
                LedgerEntryType.PARTNER_PAYOUT,
                LedgerEntryType.COURIER_PAYOUT,
            )
        ).aggregate(v=Coalesce(Sum("amount"), MONEY_ZERO))["v"]
    )
    pay_out = q2(-payouts_raw)
    sum_b_v = q2(
        LedgerEntry.objects.filter(venue__isnull=False).aggregate(
            v=Coalesce(Sum("amount"), MONEY_ZERO)
        )["v"]
    )
    sum_b_c = q2(
        LedgerEntry.objects.filter(courier__isnull=False).aggregate(
            v=Coalesce(Sum("amount"), MONEY_ZERO)
        )["v"]
    )
    od_total = q2(
        ClientDebt.objects.filter(status=DebtStatus.OPEN).aggregate(
            v=Coalesce(Sum("amount"), MONEY_ZERO)
        )["v"]
    )

    lhs = q2(c_total - w_total)
    rhs = q2(card_in + cash_in + debt_in - pay_out - sum_b_v - sum_b_c + od_total)
    test_case.assertEqual(
        lhs,
        rhs,
        f"Global identity mismatch: C-W={lhs} != RHS={rhs} "
        f"(C={c_total}, W={w_total}, CardIn={card_in}, CashIn={cash_in}, "
        f"DebtIn={debt_in}, PayOut={pay_out}, B_v={sum_b_v}, B_c={sum_b_c}, OD={od_total})",
    )


def assert_courier_identity(test_case: TestCase, courier: CourierProfile) -> None:
    """Verify the courier accounting identity: B_c == Earn_c - Payout_c - Cash_c."""
    b_c = get_courier_balance(courier)
    cash_c = get_courier_cash_on_hand(courier)
    agg = LedgerEntry.objects.filter(courier=courier).aggregate(
        earn=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.COURIER_EARNING)),
            MONEY_ZERO,
        ),
        payout_raw=Coalesce(
            Sum("amount", filter=Q(entry_type=LedgerEntryType.COURIER_PAYOUT)),
            MONEY_ZERO,
        ),
    )
    earn_c = q2(agg["earn"])
    payout_c = q2(-agg["payout_raw"])
    test_case.assertEqual(b_c, q2(earn_c - payout_c - cash_c))


def create_finance_world(prefix: str = "fin") -> dict[str, object]:
    """Create admin, client, verified partner + venue, and verified online courier."""
    settings_obj = PlatformSettings.load()
    settings_obj.commission_percent = Decimal("15.00")
    settings_obj.delivery_base_fee = Decimal("40.00")
    settings_obj.delivery_fee_per_km = Decimal("10.00")
    settings_obj.courier_cash_limit = Decimal("2000.00")
    settings_obj.save()

    admin = User.objects.create_superuser(
        email=f"{prefix}.admin@example.com",
        password="AdminPassword123!",
        full_name="Адміністратор Фінансів",
    )
    client = register_client(
        email=f"{prefix}.client@example.com",
        password="ClientPassword123!",
        full_name="Марія Клієнт",
        phone="+380501112233",
    )
    partner = register_partner(
        email=f"{prefix}.partner@example.com",
        password="PartnerPassword123!",
        full_name="Іван Партнер",
        phone="+380671112233",
    )
    partner = verify_user(partner, actor=admin)

    category, _ = VenueCategory.objects.get_or_create(
        slug=f"{prefix}-pizza",
        defaults={"name": f"Піцерії {prefix}"},
    )
    venue = create_venue_for_partner(
        partner,
        {
            "category": category,
            "name": "Піца Маргарита",
            "phone": "+380671112233",
            "address_text": "м. Київ, вул. Хрещатик, 10",
            "latitude": Decimal("50.450100"),
            "longitude": Decimal("30.523400"),
        },
    )

    courier_user = register_courier(
        email=f"{prefix}.courier@example.com",
        password="CourierPassword123!",
        full_name="Петро Кур'єр",
        phone="+380931112233",
        transport_type=CourierTransportType.BICYCLE,
    )
    courier_user = verify_user(courier_user, actor=admin)
    courier_profile = courier_user.courier_profile
    courier_profile.is_online = True
    courier_profile.save(update_fields=["is_online"])

    return {
        "admin": admin,
        "client": client,
        "partner": partner,
        "venue": venue,
        "courier_user": courier_user,
        "courier_profile": courier_profile,
        "settings": settings_obj,
    }


def create_pending_order(
    *,
    client: User,
    venue: Venue,
    payment_method: str,
    items_total: Decimal = Decimal("500.00"),
    distance_km: Decimal = Decimal("4.00"),
    delivery_base_fee: Decimal = Decimal("40.00"),
    delivery_fee_per_km: Decimal = Decimal("10.00"),
    commission_percent: Decimal | None = None,
) -> Order:
    """Create a valid pending_partner Order matching DB formula CHECKs."""
    delivery_fee = q2(delivery_base_fee + delivery_fee_per_km * distance_km)
    if commission_percent is None:
        settings_obj = PlatformSettings.load()
        commission_percent = (
            venue.commission_percent_override
            if venue.commission_percent_override is not None
            else settings_obj.commission_percent
        )
    payment_status = (
        PaymentStatus.PAID if payment_method == PaymentMethod.CARD else PaymentStatus.PENDING
    )
    order = Order.objects.create(
        checkout_token=uuid.uuid4(),
        client=client,
        venue=venue,
        status=OrderStatus.PENDING_PARTNER,
        payment_method=payment_method,
        payment_status=payment_status,
        delivery_address_text="м. Київ, пр. Берестейський, 37",
        delivery_lat=Decimal("50.449500"),
        delivery_lng=Decimal("30.461200"),
        contact_phone="+380501112233",
        distance_km=distance_km,
        items_total=items_total,
        delivery_base_fee=delivery_base_fee,
        delivery_fee_per_km=delivery_fee_per_km,
        delivery_fee=delivery_fee,
        commission_percent=commission_percent,
    )
    order.refresh_from_db()
    return order


def advance_order_to_in_delivery(
    order: Order,
    *,
    partner: User,
    courier_user: User,
) -> Order:
    """Run T1 -> ready_at -> T6 -> T11 via real service functions."""
    confirm_order(order.pk, partner)
    mark_order_ready(order.pk, partner)
    accept_order(order.pk, courier_user)
    pickup_order(order.pk, courier_user)
    order.refresh_from_db()
    return order


class SettlementAndScenariosTests(TestCase):
    """Exact verification of scenarios (a)-(e), rounding, overrides, and platform identity."""

    def setUp(self):
        self.w = create_finance_world("scen")

    def test_scenario_a_delivered_card(self):
        """Scenario (a): T13 card -> partner +425, courier +80, no cash collected."""
        order = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CARD,
        )
        advance_order_to_in_delivery(
            order, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order.pk, self.w["courier_user"], cash_received=False)

        settlement = OrderSettlement.objects.get(order=order)
        self.assertEqual(settlement.outcome, SettlementOutcome.DELIVERED)
        self.assertEqual(settlement.items_total, Decimal("500.00"))
        self.assertEqual(settlement.delivery_fee, Decimal("80.00"))
        self.assertEqual(settlement.commission_percent, Decimal("15.00"))
        self.assertEqual(settlement.commission_amount, Decimal("75.00"))
        self.assertEqual(settlement.partner_amount, Decimal("425.00"))
        self.assertEqual(settlement.courier_amount, Decimal("80.00"))
        self.assertEqual(settlement.cash_collected, Decimal("0.00"))
        self.assertEqual(
            settlement.partner_amount + settlement.courier_amount + settlement.commission_amount,
            settlement.items_total + settlement.delivery_fee,
        )

        entries = list(LedgerEntry.objects.filter(order=order))
        self.assertEqual(len(entries), 2)
        self.assertEqual(len({e.operation_id for e in entries}), 1)
        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("425.00"))
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("80.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        self.assertFalse(ClientDebt.objects.filter(order=order).exists())

        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

    def test_scenario_b_and_v1_v2_v3_cash_delivered_and_handovers(self):
        """Scenarios (b), (v1), (v2), (v3): cash delivery, full handover, netting, partial handover."""
        # --- Scenario (b): delivered cash ---
        order_b = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            order_b, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order_b.pk, self.w["courier_user"], cash_received=True)

        settlement_b = OrderSettlement.objects.get(order=order_b)
        self.assertEqual(settlement_b.cash_collected, Decimal("580.00"))
        entries_b = list(LedgerEntry.objects.filter(order=order_b))
        self.assertEqual(len(entries_b), 3)
        self.assertEqual(len({e.operation_id for e in entries_b}), 1)

        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("425.00"))
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("-500.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("580.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

        # --- Scenario (v1): full cash handover + subsequent courier payout ---
        accept_courier_cash(self.w["courier_profile"], Decimal("580.00"), self.w["admin"])
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("80.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

        record_courier_payout(self.w["courier_profile"], Decimal("80.00"), self.w["admin"])
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("0.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

        # --- Scenario (v2): another cash order + handover with netting (500 physical + 80 retained) ---
        order_v2 = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            order_v2, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order_v2.pk, self.w["courier_user"], cash_received=True)

        handover_entry, payout_entry = accept_cash_with_netting(
            self.w["courier_profile"],
            counted=Decimal("500.00"),
            retained=Decimal("80.00"),
            admin=self.w["admin"],
        )
        self.assertIsNotNone(payout_entry)
        self.assertEqual(handover_entry.operation_id, payout_entry.operation_id)
        self.assertEqual(handover_entry.amount, Decimal("580.00"))
        self.assertEqual(payout_entry.amount, Decimal("-80.00"))
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("0.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

        # --- Scenario (v3): another cash order + partial handover 300.00 (retained=0 -> no payout row) ---
        order_v3 = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            order_v3, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order_v3.pk, self.w["courier_user"], cash_received=True)

        handover_v3, payout_v3 = accept_cash_with_netting(
            self.w["courier_profile"],
            counted=Decimal("300.00"),
            retained=Decimal("0.00"),
            admin=self.w["admin"],
        )
        self.assertIsNone(payout_v3)
        self.assertEqual(handover_v3.amount, Decimal("300.00"))
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("-200.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("280.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

    def test_scenario_g_failed_delivery_card(self):
        """Scenario (g): T14 card -> partner +425, courier +80, paid stays paid, no debt."""
        order = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CARD,
        )
        advance_order_to_in_delivery(
            order, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        fail_delivery(
            order.pk,
            self.w["courier_user"],
            reason_code=ReasonCode.CLIENT_UNREACHABLE,
            reason_text="Клієнт не відповідає",
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertFalse(ClientDebt.objects.filter(order=order).exists())

        settlement = OrderSettlement.objects.get(order=order)
        self.assertEqual(settlement.outcome, SettlementOutcome.DELIVERY_FAILED)
        self.assertEqual(settlement.cash_collected, Decimal("0.00"))
        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("425.00"))
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("80.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

    def test_scenario_d_failed_cash_and_three_debt_closures(self):
        """Scenario (d): T14 cash creates debt; verify (d1) client card, (d2) admin manual, (d3) write-off."""
        # (d1) Paid by client (demo card)
        o1 = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            o1, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        fail_delivery(o1.pk, self.w["courier_user"], reason_code=ReasonCode.CLIENT_REFUSED)
        o1.refresh_from_db()
        self.assertEqual(o1.payment_status, PaymentStatus.UNPAID)
        self.assertFalse(
            LedgerEntry.objects.filter(
                order=o1, entry_type=LedgerEntryType.COURIER_CASH_COLLECTED
            ).exists()
        )
        debt1 = ClientDebt.objects.get(order=o1)
        self.assertEqual(debt1.status, DebtStatus.OPEN)
        self.assertEqual(debt1.amount, Decimal("580.00"))
        assert_platform_control_identity(self)

        debt1 = pay_debt_by_client(debt1.pk, self.w["client"])
        self.assertEqual(debt1.status, DebtStatus.PAID)
        self.assertEqual(debt1.close_method, DebtCloseMethod.CLIENT_CARD_DEMO)
        self.assertEqual(get_platform_summary()["net_platform_result"], Decimal("75.00"))
        assert_platform_control_identity(self)

        # (d2) Closed manually by admin
        o2 = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            o2, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        fail_delivery(o2.pk, self.w["courier_user"], reason_code=ReasonCode.WRONG_ADDRESS)
        debt2 = ClientDebt.objects.get(order=o2)
        debt2 = close_debt_by_admin(debt2.pk, self.w["admin"], note="Сплатив готівкою в офісі")
        self.assertEqual(debt2.status, DebtStatus.PAID)
        self.assertEqual(debt2.close_method, DebtCloseMethod.ADMIN_MANUAL)
        assert_platform_control_identity(self)

        # (d3) Written off by admin -> platform loss -505.00 for that order
        o3 = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            o3, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        fail_delivery(o3.pk, self.w["courier_user"], reason_code=ReasonCode.CLIENT_UNREACHABLE)
        debt3 = ClientDebt.objects.get(order=o3)
        debt3 = write_off_debt(
            debt3.pk,
            self.w["admin"],
            reason="Невірна позначка через збій карти, клієнт не винен",
        )
        self.assertEqual(debt3.status, DebtStatus.WRITTEN_OFF)
        self.assertEqual(debt3.close_method, DebtCloseMethod.ADMIN_WRITE_OFF)
        # 3 orders * 75.00 commission - 580.00 write-off = -355.00
        self.assertEqual(get_platform_summary()["net_platform_result"], Decimal("-355.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

    def test_scenario_e_reversal_of_mistaken_partner_payout(self):
        """Scenario (e): B_v=1275 -> mistaken payout -1275 -> reversal +1275 -> payout -425 -> B_v=850."""
        for _ in range(3):
            order = create_pending_order(
                client=self.w["client"],
                venue=self.w["venue"],
                payment_method=PaymentMethod.CARD,
            )
            advance_order_to_in_delivery(
                order, partner=self.w["partner"], courier_user=self.w["courier_user"]
            )
            deliver_order(order.pk, self.w["courier_user"], cash_received=False)

        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("1275.00"))
        assert_platform_control_identity(self)

        wrong_payout = record_partner_payout(
            self.w["venue"], Decimal("1275.00"), self.w["admin"], memo="Виплата за тиждень"
        )
        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("0.00"))
        assert_platform_control_identity(self)

        reversal = reverse_entry(
            wrong_payout.pk, self.w["admin"], reason="Сторно: помилкова сума"
        )
        self.assertEqual(reversal.amount, Decimal("1275.00"))
        self.assertEqual(reversal.reversal_of_id, wrong_payout.pk)
        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("1275.00"))
        assert_platform_control_identity(self)

        record_partner_payout(
            self.w["venue"],
            Decimal("425.00"),
            self.w["admin"],
            memo="Виплата за тиждень (виправлено)",
        )
        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("850.00"))
        # All three payout-related entries remain permanently in ledger.
        self.assertEqual(
            LedgerEntry.objects.filter(
                venue=self.w["venue"], entry_type=LedgerEntryType.PARTNER_PAYOUT
            ).count(),
            3,
        )
        assert_platform_control_identity(self)

    def test_rounding_boundary_and_custom_commission_snapshot(self):
        """333.33 * 15% = 49.9995 -> 50.00; custom commission override & snapshot immutability."""
        # 1. Exact rounding boundary from 03_FSM §7.2
        order_round = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CARD,
            items_total=Decimal("333.33"),
            distance_km=Decimal("1.75"),  # 40 + 10 * 1.75 = 57.50
            commission_percent=Decimal("15.00"),
        )
        advance_order_to_in_delivery(
            order_round, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order_round.pk, self.w["courier_user"], cash_received=False)

        s_round = OrderSettlement.objects.get(order=order_round)
        self.assertEqual(s_round.commission_amount, Decimal("50.00"))
        self.assertEqual(s_round.partner_amount, Decimal("283.33"))
        self.assertEqual(s_round.courier_amount, Decimal("57.50"))
        self.assertEqual(
            s_round.partner_amount + s_round.courier_amount + s_round.commission_amount,
            Decimal("390.83"),
        )

        # 2. Custom venue commission override fixed at checkout, unaffected by later setting change
        venue = self.w["venue"]
        venue.commission_percent_override = Decimal("12.50")
        venue.save(update_fields=["commission_percent_override"])

        order_custom = create_pending_order(
            client=self.w["client"],
            venue=venue,
            payment_method=PaymentMethod.CARD,
            items_total=Decimal("200.00"),
        )
        # Mutate both global and override commission AFTER order creation
        settings_obj = PlatformSettings.load()
        settings_obj.commission_percent = Decimal("25.00")
        settings_obj.save()
        venue.commission_percent_override = Decimal("30.00")
        venue.save(update_fields=["commission_percent_override"])

        advance_order_to_in_delivery(
            order_custom, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order_custom.pk, self.w["courier_user"], cash_received=False)

        s_custom = OrderSettlement.objects.get(order=order_custom)
        self.assertEqual(s_custom.commission_percent, Decimal("12.50"))
        self.assertEqual(s_custom.commission_amount, Decimal("25.00"))
        self.assertEqual(s_custom.partner_amount, Decimal("175.00"))
        assert_platform_control_identity(self)

    def test_cancelled_in_delivery_creates_no_settlement_or_ledger(self):
        """T15 (admin cancel in_delivery) must NOT create OrderSettlement, LedgerEntry, or ClientDebt."""
        order = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CARD,
        )
        advance_order_to_in_delivery(
            order, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        admin_cancel_order(order.pk, self.w["admin"], reason_text="Форс-мажор під час доставки")

        self.assertFalse(OrderSettlement.objects.filter(order=order).exists())
        self.assertFalse(LedgerEntry.objects.filter(order=order).exists())
        self.assertFalse(ClientDebt.objects.filter(order=order).exists())
        assert_platform_control_identity(self)

    def test_summary_selectors_period_filtering_and_float_forbid(self):
        """Verify venue, courier, and platform summary selectors & float rejection."""
        now = timezone.now()
        order = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            order, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order.pk, self.w["courier_user"], cash_received=True)
        record_partner_payout(self.w["venue"], Decimal("100.00"), self.w["admin"])

        # Period covering now
        v_sum = get_venue_financial_summary(
            self.w["venue"],
            date_from=now - timedelta(hours=1),
            date_to=now + timedelta(hours=1),
        )
        self.assertEqual(v_sum["balance"], Decimal("325.00"))
        self.assertEqual(v_sum["items_revenue"], Decimal("500.00"))
        self.assertEqual(v_sum["commission_total"], Decimal("75.00"))
        self.assertEqual(v_sum["accruals_total"], Decimal("425.00"))
        self.assertEqual(v_sum["payouts_total"], Decimal("100.00"))
        self.assertEqual(v_sum["delivered_count"], 1)

        # Future empty period -> point-in-time balance stays 325.00, period totals are 0.00
        v_future = get_venue_financial_summary(
            self.w["venue"],
            date_from=now + timedelta(days=2),
            date_to=now + timedelta(days=3),
        )
        self.assertEqual(v_future["balance"], Decimal("325.00"))
        self.assertEqual(v_future["items_revenue"], Decimal("0.00"))
        self.assertEqual(v_future["payouts_total"], Decimal("0.00"))

        c_sum = get_courier_financial_summary(
            self.w["courier_profile"],
            date_from=now - timedelta(hours=1),
            date_to=now + timedelta(hours=1),
        )
        self.assertEqual(c_sum["balance"], Decimal("-500.00"))
        self.assertEqual(c_sum["cash_on_hand"], Decimal("580.00"))
        self.assertEqual(c_sum["earnings_total"], Decimal("80.00"))
        self.assertEqual(c_sum["delivered_count"], 1)
        self.assertEqual(c_sum["failed_count"], 0)

        p_sum = get_platform_summary(
            date_from=now - timedelta(hours=1),
            date_to=now + timedelta(hours=1),
        )
        self.assertEqual(p_sum["orders_by_status"][OrderStatus.DELIVERED], 1)
        self.assertEqual(p_sum["orders_volume"], Decimal("580.00"))
        self.assertEqual(p_sum["commission_total"], Decimal("75.00"))
        self.assertEqual(p_sum["payouts_total"], Decimal("100.00"))
        self.assertEqual(p_sum["cash_on_hand_total"], Decimal("580.00"))

        # Strict Decimal enforcement: float must raise TypeError
        with self.assertRaises(TypeError):
            record_partner_payout(self.w["venue"], 50.0, self.w["admin"])  # type: ignore[arg-type]
