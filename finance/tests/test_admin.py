"""PostgreSQL tests for safe Django Admin, custom service actions, and /admin/finance/summary/.

Covers docs/04_IMPLEMENTATION_PLAN.md Stage 7:
- `PlatformSettingsAdmin`: singleton add/delete forbidden, edit logs `updated_by`.
- `OrderAdmin`: add/delete forbidden; direct POST to change page NEVER mutates `Order.status`
  (including on final orders); custom actions «Примусово скасувати замовлення» and
  «Зняти кур'єра до забору» delegate to `orders.services` and require mandatory reason.
- `OrderStatusTransitionAdmin`, `OrderSettlementAdmin`, `LedgerEntryAdmin`, `ClientDebtAdmin`:
  strictly prohibit add/change/delete.
- Custom financial actions on `VenueAdmin`, `CourierProfileAdmin`, `LedgerEntryAdmin`,
  and `ClientDebtAdmin` delegate to `finance.services` and reject invalid inputs.
- `/admin/finance/summary/` computes all 7 platform metrics accurately, supports period
  filtering `[date_from, date_to)`, and is blocked for non-admin users (302/403).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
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
from core.timeutils import kyiv_now
from courier.services import (
    accept_order,
    deliver_order,
    fail_delivery,
    pickup_order,
    set_courier_online_status,
)
from finance.models import (
    ClientDebt,
    DebtCloseMethod,
    DebtStatus,
    LedgerEntry,
    LedgerEntryType,
    OrderSettlement,
)
from finance.selectors import (
    get_courier_balance,
    get_courier_cash_on_hand,
    get_venue_balance,
)
from finance.tests.test_settlement_and_scenarios import assert_platform_control_identity
from orders.constants import OrderStatus, PaymentMethod, PaymentStatus, ReasonCode
from orders.models import Order, OrderStatusTransition
from orders.services import confirm_order, mark_order_ready


class AdminSecurityAndActionsTests(TestCase):
    """Comprehensive HTTP tests for Django Admin readonly invariants, actions, and summary."""

    @classmethod
    def setUpTestData(cls) -> None:
        PlatformSettings.load()
        cls.admin = User.objects.create_superuser(
            email="admin.stage7@example.com",
            password="AdminPassword123!",
            full_name="Адміністратор Тест",
            phone="+380670001122",
        )
        cls.category = VenueCategory.objects.create(
            name="Ресторани Тест",
            slug="restaurants-admin-test",
            sort_order=1,
            is_active=True,
        )
        cls.partner = register_partner(
            email="partner.stage7@example.com",
            password="PartnerPassword123!",
            full_name="Партнер Тест",
            phone="+380670001123",
        )
        cls.partner = verify_user(cls.partner, actor=cls.admin)
        cls.venue = create_venue_for_partner(
            cls.partner,
            {
                "category": cls.category,
                "name": "Тестова Піцерія",
                "phone": "+380670001123",
                "address_text": "м. Київ, вул. Хрещатик, 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        cls.unverified_partner = register_partner(
            email="partner.unv.stage7@example.com",
            password="PartnerPassword123!",
            full_name="Неверифікований Партнер",
            phone="+380670001124",
        )
        cls.courier = register_courier(
            email="courier.stage7@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр Тест",
            phone="+380930001125",
            transport_type=CourierTransportType.BICYCLE,
        )
        cls.courier = verify_user(cls.courier, actor=cls.admin)
        set_courier_online_status(cls.courier, True)
        cls.courier_profile = CourierProfile.objects.get(user=cls.courier)

        cls.client_user = register_client(
            email="client.stage7@example.com",
            password="ClientPassword123!",
            full_name="Клієнт Тест",
            phone="+380500001126",
        )

    def setUp(self) -> None:
        self.admin_client = Client(enforce_csrf_checks=True)
        self.admin_client.force_login(self.admin)

    def _get_csrf(self, url: str = "/admin/") -> str:
        resp = self.admin_client.get(url)
        self.assertEqual(resp.status_code, 200)
        return self.admin_client.cookies["csrftoken"].value

    def _create_order(
        self,
        *,
        payment_method: str = PaymentMethod.CARD,
        items_total: Decimal = Decimal("500.00"),
        delivery_fee: Decimal = Decimal("80.00"),
    ) -> Order:
        order = Order.objects.create(
            checkout_token=uuid.uuid4(),
            client=self.client_user,
            venue=self.venue,
            status=OrderStatus.PENDING_PARTNER,
            payment_method=payment_method,
            payment_status=(
                PaymentStatus.PAID
                if payment_method == PaymentMethod.CARD
                else PaymentStatus.PENDING
            ),
            delivery_address_text="м. Київ, вул. Тестова, 1",
            delivery_lat=Decimal("50.454700"),
            delivery_lng=Decimal("30.523800"),
            contact_phone="+380500001126",
            distance_km=Decimal("4.00"),
            items_total=items_total,
            delivery_base_fee=Decimal("40.00"),
            delivery_fee_per_km=Decimal("10.00"),
            delivery_fee=delivery_fee,
            commission_percent=Decimal("15.00"),
        )
        order.refresh_from_db()
        return order

    def _deliver_order(self, payment_method: str = PaymentMethod.CARD) -> Order:
        order = self._create_order(payment_method=payment_method)
        confirm_order(order.pk, self.partner)
        mark_order_ready(order.pk, self.partner)
        accept_order(order.pk, self.courier)
        pickup_order(order.pk, self.courier)
        deliver_order(
            order.pk,
            self.courier,
            cash_received=(payment_method == PaymentMethod.CASH),
        )
        order.refresh_from_db()
        return order

    def _fail_cash_order(self) -> tuple[Order, ClientDebt]:
        order = self._create_order(payment_method=PaymentMethod.CASH)
        confirm_order(order.pk, self.partner)
        mark_order_ready(order.pk, self.partner)
        accept_order(order.pk, self.courier)
        pickup_order(order.pk, self.courier)
        fail_delivery(order.pk, self.courier, ReasonCode.CLIENT_REFUSED, "Відмовився")
        order.refresh_from_db()
        debt = ClientDebt.objects.get(order=order)
        return order, debt

    def test_platform_settings_admin_singleton_and_updated_by(self) -> None:
        ps = PlatformSettings.load()
        add_url = reverse("admin:core_platformsettings_add")
        del_url = reverse("admin:core_platformsettings_delete", args=[ps.pk])
        change_url = reverse("admin:core_platformsettings_change", args=[ps.pk])

        self.assertEqual(self.admin_client.get(add_url).status_code, 403)
        self.assertEqual(self.admin_client.get(del_url).status_code, 403)

        csrf = self._get_csrf(change_url)
        resp = self.admin_client.post(
            change_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "commission_percent": "16.50",
                "delivery_base_fee": "45.00",
                "delivery_fee_per_km": "12.00",
                "max_delivery_distance_km": "18.00",
                "partner_confirm_timeout_min": "12",
                "courier_search_timeout_min": "35",
                "courier_cash_limit": "2500.00",
            },
        )
        self.assertEqual(resp.status_code, 302)
        ps.refresh_from_db()
        self.assertEqual(ps.commission_percent, Decimal("16.50"))
        self.assertEqual(ps.updated_by_id, self.admin.pk)

    def test_user_admin_verification_readonly_and_actions(self) -> None:
        user_change_url = reverse("admin:accounts_user_change", args=[self.unverified_partner.pk])
        user_changelist_url = reverse("admin:accounts_user_changelist")
        csrf = self._get_csrf(user_change_url)

        # Direct POST attempting to toggle is_verified must NOT verify user.
        self.admin_client.post(
            user_change_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "email": self.unverified_partner.email,
                "full_name": self.unverified_partner.full_name,
                "phone": self.unverified_partner.phone,
                "role": self.unverified_partner.role,
                "is_verified": "on",
                "is_active": "on",
            },
        )
        self.unverified_partner.refresh_from_db()
        self.assertFalse(self.unverified_partner.is_verified)

        # Custom action verifies via accounts.services.verify_user.
        csrf = self._get_csrf(user_changelist_url)
        resp = self.admin_client.post(
            user_changelist_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_verify_users",
                "_selected_action": [str(self.unverified_partner.pk)],
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.unverified_partner.refresh_from_db()
        self.assertTrue(self.unverified_partner.is_verified)
        self.assertIsNotNone(self.unverified_partner.verified_at)

    def test_order_admin_forbids_add_delete_and_direct_status_change(self) -> None:
        pending_order = self._create_order(payment_method=PaymentMethod.CARD)
        delivered_order = self._deliver_order(payment_method=PaymentMethod.CARD)

        self.assertEqual(
            self.admin_client.get(reverse("admin:orders_order_add")).status_code,
            403,
        )
        self.assertEqual(
            self.admin_client.get(
                reverse("admin:orders_order_delete", args=[pending_order.pk])
            ).status_code,
            403,
        )

        # Direct POST trying to alter status on pending order does NOT change status.
        change_url = reverse("admin:orders_order_change", args=[pending_order.pk])
        csrf = self._get_csrf(change_url)
        resp = self.admin_client.post(
            change_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "status": OrderStatus.CANCELLED,
                "payment_status": PaymentStatus.REFUNDED,
                "items_total": "1.00",
            },
        )
        self.assertIn(resp.status_code, (200, 302))
        pending_order.refresh_from_db()
        self.assertEqual(pending_order.status, OrderStatus.PENDING_PARTNER)
        self.assertEqual(pending_order.items_total, Decimal("500.00"))

        # Direct POST on final order also does not crash or mutate DB.
        final_change_url = reverse("admin:orders_order_change", args=[delivered_order.pk])
        csrf = self._get_csrf(final_change_url)
        resp_final = self.admin_client.post(
            final_change_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "status": OrderStatus.CANCELLED,
            },
        )
        self.assertIn(resp_final.status_code, (200, 302))
        delivered_order.refresh_from_db()
        self.assertEqual(delivered_order.status, OrderStatus.DELIVERED)

    def test_immutable_models_forbid_add_change_delete_in_admin(self) -> None:
        order = self._deliver_order(payment_method=PaymentMethod.CARD)
        transition = OrderStatusTransition.objects.filter(order=order).first()
        settlement = OrderSettlement.objects.get(order=order)
        ledger = LedgerEntry.objects.filter(order=order).first()
        assert transition is not None and ledger is not None

        for url_prefix, pk in [
            ("orders_orderstatustransition", transition.pk),
            ("finance_ordersettlement", settlement.pk),
            ("finance_ledgerentry", ledger.pk),
        ]:
            with self.subTest(model=url_prefix):
                self.assertEqual(
                    self.admin_client.get(reverse(f"admin:{url_prefix}_add")).status_code,
                    403,
                )
                self.assertEqual(
                    self.admin_client.get(
                        reverse(f"admin:{url_prefix}_delete", args=[pk])
                    ).status_code,
                    403,
                )
                change_url = reverse(f"admin:{url_prefix}_change", args=[pk])
                # GET view-only page succeeds (200), POST change is strictly 403.
                self.assertEqual(self.admin_client.get(change_url).status_code, 200)
                csrf = self.admin_client.cookies["csrftoken"].value
                self.assertEqual(
                    self.admin_client.post(
                        change_url,
                        data={"csrfmiddlewaretoken": csrf},
                    ).status_code,
                    403,
                )

    def test_order_admin_custom_actions_cancel_and_remove_courier(self) -> None:
        order = self._create_order(payment_method=PaymentMethod.CARD)
        confirm_order(order.pk, self.partner)
        mark_order_ready(order.pk, self.partner)
        accept_order(order.pk, self.courier)

        changelist_url = reverse("admin:orders_order_changelist")
        csrf = self._get_csrf(changelist_url)

        # 1. Remove courier action: step 1 renders intermediate form.
        r_form = self.admin_client.post(
            changelist_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_admin_remove_courier",
                "_selected_action": [str(order.pk)],
            },
        )
        self.assertEqual(r_form.status_code, 200)
        self.assertContains(r_form, "Зняти кур&#x27;єра")

        # Empty reason rejected (re-renders form, order stays courier_assigned).
        csrf = self.admin_client.cookies["csrftoken"].value
        r_empty = self.admin_client.post(
            changelist_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_admin_remove_courier",
                "_selected_action": [str(order.pk)],
                "apply": "1",
                "reason_text": "   ",
            },
        )
        self.assertEqual(r_empty.status_code, 200)
        self.assertContains(r_empty, "необхідно вказати причину")
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.COURIER_ASSIGNED)

        # Valid reason executes T10 via orders.services.admin_remove_courier.
        csrf = self.admin_client.cookies["csrftoken"].value
        r_ok = self.admin_client.post(
            changelist_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_admin_remove_courier",
                "_selected_action": [str(order.pk)],
                "apply": "1",
                "reason_text": "Кур'єр потрапив у затор",
            },
        )
        self.assertEqual(r_ok.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PROCESSING)
        self.assertIsNone(order.courier_id)
        self.assertIsNotNone(order.ready_at)

        # 2. Force cancel action: empty reason rejected, valid reason cancels via orders.services.
        csrf = self._get_csrf(changelist_url)
        r_cancel_empty = self.admin_client.post(
            changelist_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_admin_cancel_order",
                "_selected_action": [str(order.pk)],
                "apply": "1",
                "reason_text": "",
            },
        )
        self.assertEqual(r_cancel_empty.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PROCESSING)

        csrf = self.admin_client.cookies["csrftoken"].value
        r_cancel_ok = self.admin_client.post(
            changelist_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_admin_cancel_order",
                "_selected_action": [str(order.pk)],
                "apply": "1",
                "reason_text": "Клієнт звернувся до підтримки",
            },
        )
        self.assertEqual(r_cancel_ok.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.CANCELLED)
        self.assertEqual(order.payment_status, PaymentStatus.REFUNDED)
        self.assertEqual(order.outcome_reason_code, ReasonCode.ADMIN_CANCELLED)
        self.assertFalse(OrderSettlement.objects.filter(order=order).exists())

    def test_finance_admin_actions_payouts_cash_netting_reversal_and_debts(self) -> None:
        # Deliver one CARD order (partner +425, courier +80) and one CASH order
        # (partner +425, courier +80 - 580 => B_v=850, B_c=-420, Cash_c=580).
        self._deliver_order(payment_method=PaymentMethod.CARD)
        self._deliver_order(payment_method=PaymentMethod.CASH)
        self.assertEqual(get_venue_balance(self.venue), Decimal("850.00"))
        self.assertEqual(get_courier_balance(self.courier_profile), Decimal("-420.00"))
        self.assertEqual(get_courier_cash_on_hand(self.courier_profile), Decimal("580.00"))

        # 1. VenueAdmin partner payout: reject exceeding amount, then accept valid 425.00.
        venue_url = reverse("admin:catalog_venue_changelist")
        csrf = self._get_csrf(venue_url)
        r_v_bad = self.admin_client.post(
            venue_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_record_partner_payout",
                "_selected_action": [str(self.venue.pk)],
                "apply": "1",
                "amount": "999.00",
                "memo": "Занадто багато",
            },
        )
        self.assertEqual(r_v_bad.status_code, 200)
        self.assertContains(r_v_bad, "перевищує доступний баланс")
        self.assertEqual(get_venue_balance(self.venue), Decimal("850.00"))

        csrf = self.admin_client.cookies["csrftoken"].value
        r_v_ok = self.admin_client.post(
            venue_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_record_partner_payout",
                "_selected_action": [str(self.venue.pk)],
                "apply": "1",
                "amount": "425.00",
                "memo": "Виплата партнеру",
            },
        )
        self.assertEqual(r_v_ok.status_code, 302)
        self.assertEqual(get_venue_balance(self.venue), Decimal("425.00"))
        partner_payout_entry = LedgerEntry.objects.get(
            entry_type=LedgerEntryType.PARTNER_PAYOUT,
            venue=self.venue,
        )

        # 2. CourierProfileAdmin cash handover: first partial with retained=0 (only 1 entry),
        #    then netting with retained>0 (2 entries sharing operation_id).
        courier_url = reverse("admin:accounts_courierprofile_changelist")
        csrf = self._get_csrf(courier_url)
        # Reject exceeding cash_on_hand
        r_c_bad = self.admin_client.post(
            courier_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_accept_cash_with_netting",
                "_selected_action": [str(self.courier_profile.pk)],
                "apply": "1",
                "counted": "600.00",
                "retained": "0.00",
            },
        )
        self.assertEqual(r_c_bad.status_code, 200)
        self.assertContains(r_c_bad, "перевищує готівку")

        # Valid pure cash handover (retained == 0): counted=200.00, retained=0.00
        csrf = self.admin_client.cookies["csrftoken"].value
        r_c_pure = self.admin_client.post(
            courier_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_accept_cash_with_netting",
                "_selected_action": [str(self.courier_profile.pk)],
                "apply": "1",
                "counted": "200.00",
                "retained": "0.00",
                "memo": "Часткова здача",
            },
        )
        self.assertEqual(r_c_pure.status_code, 302)
        self.assertEqual(get_courier_cash_on_hand(self.courier_profile), Decimal("380.00"))
        self.assertEqual(
            LedgerEntry.objects.filter(entry_type=LedgerEntryType.COURIER_PAYOUT).count(),
            0,
        )

        # Valid cash handover WITH netting (retained > 0): counted=300.00, retained=80.00
        csrf = self._get_csrf(courier_url)
        r_c_net = self.admin_client.post(
            courier_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_accept_cash_with_netting",
                "_selected_action": [str(self.courier_profile.pk)],
                "apply": "1",
                "counted": "300.00",
                "retained": "80.00",
                "memo": "Здача із взаємозаліком",
            },
        )
        self.assertEqual(r_c_net.status_code, 302)
        self.assertEqual(get_courier_cash_on_hand(self.courier_profile), Decimal("0.00"))
        self.assertEqual(get_courier_balance(self.courier_profile), Decimal("80.00"))

        # 3. CourierProfileAdmin payout: pay remaining 80.00.
        csrf = self._get_csrf(courier_url)
        r_cp_ok = self.admin_client.post(
            courier_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_record_courier_payout",
                "_selected_action": [str(self.courier_profile.pk)],
                "apply": "1",
                "amount": "80.00",
                "memo": "Фінальна виплата кур'єру",
            },
        )
        self.assertEqual(r_cp_ok.status_code, 302)
        self.assertEqual(get_courier_balance(self.courier_profile), Decimal("0.00"))

        # 4. LedgerEntryAdmin reversal: empty reason rejected, valid reason creates mirror entry,
        #    second reversal rejected.
        ledger_url = reverse("admin:finance_ledgerentry_changelist")
        csrf = self._get_csrf(ledger_url)
        r_rev_bad = self.admin_client.post(
            ledger_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_reverse_entry",
                "_selected_action": [str(partner_payout_entry.pk)],
                "apply": "1",
                "reason": "   ",
            },
        )
        self.assertEqual(r_rev_bad.status_code, 200)
        self.assertContains(r_rev_bad, "необхідно вказати причину")

        csrf = self.admin_client.cookies["csrftoken"].value
        r_rev_ok = self.admin_client.post(
            ledger_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_reverse_entry",
                "_selected_action": [str(partner_payout_entry.pk)],
                "apply": "1",
                "reason": "Помилкові реквізити виплати",
            },
        )
        self.assertEqual(r_rev_ok.status_code, 302)
        self.assertEqual(get_venue_balance(self.venue), Decimal("850.00"))
        self.assertTrue(
            LedgerEntry.objects.filter(reversal_of=partner_payout_entry).exists()
        )

        # Second reversal attempt is rejected cleanly.
        csrf = self._get_csrf(ledger_url)
        r_rev_dup = self.admin_client.post(
            ledger_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_reverse_entry",
                "_selected_action": [str(partner_payout_entry.pk)],
                "apply": "1",
                "reason": "Повторна спроба",
            },
        )
        self.assertEqual(r_rev_dup.status_code, 200)
        self.assertContains(r_rev_dup, "вже було сторновано")

        # 5. ClientDebtAdmin manual close & write-off actions.
        _, debt_manual = self._fail_cash_order()
        _, debt_writeoff = self._fail_cash_order()
        debt_url = reverse("admin:finance_clientdebt_changelist")

        self.assertEqual(
            self.admin_client.get(reverse("admin:finance_clientdebt_add")).status_code,
            403,
        )
        self.assertEqual(
            self.admin_client.get(
                reverse("admin:finance_clientdebt_delete", args=[debt_manual.pk])
            ).status_code,
            403,
        )

        csrf = self._get_csrf(debt_url)
        r_manual = self.admin_client.post(
            debt_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_close_debt_manually",
                "_selected_action": [str(debt_manual.pk)],
                "apply": "1",
                "note": "Клієнт сплатив переказом",
            },
        )
        self.assertEqual(r_manual.status_code, 302)
        debt_manual.refresh_from_db()
        self.assertEqual(debt_manual.status, DebtStatus.PAID)
        self.assertEqual(debt_manual.close_method, DebtCloseMethod.ADMIN_MANUAL)

        # Write-off requires reason
        csrf = self._get_csrf(debt_url)
        r_wo_bad = self.admin_client.post(
            debt_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_write_off_debt",
                "_selected_action": [str(debt_writeoff.pk)],
                "apply": "1",
                "reason": "",
            },
        )
        self.assertEqual(r_wo_bad.status_code, 200)
        self.assertContains(r_wo_bad, "необхідно вказати причину")
        debt_writeoff.refresh_from_db()
        self.assertEqual(debt_writeoff.status, DebtStatus.OPEN)

        csrf = self.admin_client.cookies["csrftoken"].value
        r_wo_ok = self.admin_client.post(
            debt_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "action": "action_write_off_debt",
                "_selected_action": [str(debt_writeoff.pk)],
                "apply": "1",
                "reason": "Збій карти, списання за рішенням підтримки",
            },
        )
        self.assertEqual(r_wo_ok.status_code, 302)
        debt_writeoff.refresh_from_db()
        self.assertEqual(debt_writeoff.status, DebtStatus.WRITTEN_OFF)
        self.assertEqual(debt_writeoff.close_method, DebtCloseMethod.ADMIN_WRITE_OFF)

        assert_platform_control_identity(self)

    def test_platform_summary_page_access_control_and_7_metrics(self) -> None:
        summary_url = "/admin/finance/summary/"

        # Anonymous, client, partner, courier are blocked (302 redirect to admin login or 403).
        anon = Client()
        self.assertIn(anon.get(summary_url).status_code, (302, 403))

        for non_admin in (self.client_user, self.partner, self.courier):
            c = Client()
            c.force_login(non_admin)
            self.assertIn(c.get(summary_url).status_code, (302, 403))

        # Populate representative data for all 7 metrics:
        # 1 delivered CARD (580, comm 75), 1 delivered CASH (580, comm 75, cash_on_hand 580),
        # 1 failed CASH -> open debt (580, comm 75), 1 failed CASH -> written off (580, comm 75),
        # 1 pending order (no settlement), plus partner payout 425.
        self._deliver_order(payment_method=PaymentMethod.CARD)
        self._deliver_order(payment_method=PaymentMethod.CASH)
        self._fail_cash_order()
        _, debt_to_write_off = self._fail_cash_order()
        self._create_order(payment_method=PaymentMethod.CARD)

        from finance.services import record_partner_payout, write_off_debt

        record_partner_payout(self.venue, Decimal("425.00"), admin=self.admin, memo="Виплата")
        write_off_debt(debt_to_write_off.pk, admin=self.admin, reason="Списання тесту")

        resp = self.admin_client.get(summary_url)
        self.assertEqual(resp.status_code, 200)
        summary = resp.context["summary"]

        # Verify all 7 metrics from 03_FSM_AND_FINANCE.md §7.3:
        # 1. Orders by status
        self.assertEqual(summary["orders_total"], 5)
        self.assertEqual(summary["orders_by_status"][OrderStatus.DELIVERED], 2)
        self.assertEqual(summary["orders_by_status"][OrderStatus.DELIVERY_FAILED], 2)
        self.assertEqual(summary["orders_by_status"][OrderStatus.PENDING_PARTNER], 1)
        # 2. Orders volume: 4 settlements * 580.00 = 2320.00
        self.assertEqual(summary["orders_volume"], Decimal("2320.00"))
        # 3. Commission total: 4 * 75.00 = 300.00
        self.assertEqual(summary["commission_total"], Decimal("300.00"))
        # 4. Payouts total: 425.00
        self.assertEqual(summary["payouts_total"], Decimal("425.00"))
        # 5. Cash on hand across couriers: 580.00
        self.assertEqual(summary["cash_on_hand_total"], Decimal("580.00"))
        # 6. Open client debt: 580.00
        self.assertEqual(summary["open_debt_total"], Decimal("580.00"))
        # 7. Written-off client debt: 580.00 (and net = 300 - 580 = -280)
        self.assertEqual(summary["written_off_debt_total"], Decimal("580.00"))
        self.assertEqual(summary["net_platform_result"], Decimal("-280.00"))

        # Period filter excluding today yields 0 period metrics while keeping point-in-time metrics.
        past_from = (kyiv_now().date() - timedelta(days=30)).isoformat()
        past_to = (kyiv_now().date() - timedelta(days=20)).isoformat()
        resp_past = self.admin_client.get(
            f"{summary_url}?date_from={past_from}&date_to={past_to}"
        )
        self.assertEqual(resp_past.status_code, 200)
        past_summary = resp_past.context["summary"]
        self.assertEqual(past_summary["orders_total"], 0)
        self.assertEqual(past_summary["orders_volume"], Decimal("0.00"))
        self.assertEqual(past_summary["commission_total"], Decimal("0.00"))
        self.assertEqual(past_summary["payouts_total"], Decimal("0.00"))
        self.assertEqual(past_summary["written_off_debt_total"], Decimal("0.00"))
        # Point-in-time metrics remain current
        self.assertEqual(past_summary["cash_on_hand_total"], Decimal("580.00"))
        self.assertEqual(past_summary["open_debt_total"], Decimal("580.00"))

        assert_platform_control_identity(self)
