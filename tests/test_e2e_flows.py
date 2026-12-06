"""End-to-end HTTP acceptance tests (TZ §7, 04_IMPLEMENTATION_PLAN.md Stage 7).

All 7 complete flows run via Django `Client(enforce_csrf_checks=True)` across client,
partner, courier, and admin HTTP/JSON endpoints on PostgreSQL:
1. Successful CARD lifecycle (register -> address -> cart with modifiers -> checkout ->
   confirm -> ready -> courier accept -> pickup -> deliver -> partner/courier/admin summaries).
2. Successful CASH lifecycle -> admin cash handover with netting -> admin partner payout.
3. Courier refusal before pickup (T10, preserving `ready_at`) -> second courier accepts -> delivers.
4. Failed CASH delivery -> ClientDebt(open) -> checkout blocked -> client demo card repayment ->
   checkout unblocked.
5. Failed CARD delivery (paid, no refund, no debt) + admin cash debt write-off reflected in summary.
6. Client cancel, partner reject, T4 partner timeout, and T8 courier timeout -> card `refunded`
   and zero financial records.
7. Error pages (403, 404), XSS HTML escaping in menu item names/comments, and absence of
   out-of-MVP features.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import CourierProfile, CourierTransportType, User
from accounts.services import register_courier, register_partner, verify_user
from catalog.models import (
    ModifierSelectionType,
    Venue,
    VenueCategory,
    Weekday,
    WorkingHoursMode,
)
from catalog.services import (
    create_menu_item,
    create_menu_section,
    create_modifier,
    create_modifier_group,
    create_venue_for_partner,
    update_working_hours,
)
from core.models import PlatformSettings
from finance.models import (
    ClientDebt,
    DebtCloseMethod,
    DebtStatus,
    LedgerEntry,
    OrderSettlement,
)
from finance.selectors import (
    get_courier_balance,
    get_courier_cash_on_hand,
    get_venue_balance,
)
from finance.tests.test_settlement_and_scenarios import (
    assert_courier_identity,
    assert_platform_control_identity,
)
from orders.constants import OrderStatus, PaymentMethod, PaymentStatus, ReasonCode
from orders.models import Order, OrderStatusTransition


class EndToEndHttpFlowsTests(TestCase):
    """Full-stack HTTP + CSRF acceptance scenarios on PostgreSQL."""

    @classmethod
    def setUpTestData(cls) -> None:
        PlatformSettings.load()
        cls.admin = User.objects.create_superuser(
            email="e2e.admin@example.com",
            password="AdminPassword123!",
            full_name="Адмін E2E",
            phone="+380671110001",
        )
        cls.category = VenueCategory.objects.create(
            name="Ресторани E2E",
            slug="restaurants-e2e",
            sort_order=1,
            is_active=True,
        )
        cls.partner = register_partner(
            email="e2e.partner@example.com",
            password="PartnerPassword123!",
            full_name="Партнер E2E",
            phone="+380671110002",
        )
        cls.partner = verify_user(cls.partner, actor=cls.admin)
        cls.venue = create_venue_for_partner(
            cls.partner,
            {
                "category": cls.category,
                "name": "Піца E2E 24/7",
                "phone": "+380671110002",
                "address_text": "м. Київ, вул. Хрещатик, 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        update_working_hours(
            cls.venue,
            actor=cls.partner,
            schedule_entries=[
                {
                    "weekday": d,
                    "mode": WorkingHoursMode.ALL_DAY,
                    "opens_at": None,
                    "closes_at": None,
                }
                for d in Weekday.values
            ],
        )
        cls.section = create_menu_section(cls.venue, actor=cls.partner, name="Піца", sort_order=1)
        cls.pizza = create_menu_item(
            cls.section,
            actor=cls.partner,
            name="Маргарита E2E",
            price=Decimal("180.00"),
            sort_order=1,
        )
        cls.size_group = create_modifier_group(
            cls.pizza,
            actor=cls.partner,
            name="Розмір",
            selection_type=ModifierSelectionType.SINGLE,
            is_required=True,
            sort_order=1,
        )
        cls.size_40 = create_modifier(
            cls.size_group,
            actor=cls.partner,
            name="40 см",
            price_delta=Decimal("40.00"),
            sort_order=1,
        )
        cls.extras_group = create_modifier_group(
            cls.pizza,
            actor=cls.partner,
            name="Добавки",
            selection_type=ModifierSelectionType.MULTIPLE,
            is_required=False,
            sort_order=2,
        )
        cls.extra_cheese = create_modifier(
            cls.extras_group,
            actor=cls.partner,
            name="Сир",
            price_delta=Decimal("30.00"),
            sort_order=1,
        )

        cls.courier1 = register_courier(
            email="e2e.courier1@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр 1 E2E",
            phone="+380931110003",
            transport_type=CourierTransportType.BICYCLE,
        )
        cls.courier1 = verify_user(cls.courier1, actor=cls.admin)
        cls.courier1_profile = CourierProfile.objects.get(user=cls.courier1)

        cls.courier2 = register_courier(
            email="e2e.courier2@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр 2 E2E",
            phone="+380931110004",
            transport_type=CourierTransportType.SCOOTER,
        )
        cls.courier2 = verify_user(cls.courier2, actor=cls.admin)
        cls.courier2_profile = CourierProfile.objects.get(user=cls.courier2)

    # ------------------------------------------------------------------
    # HTTP + CSRF Helpers
    # ------------------------------------------------------------------

    def _register_client_via_http(self, email: str, full_name: str, phone: str) -> Client:
        http = Client(enforce_csrf_checks=True)
        reg_url = reverse("accounts:register")
        resp_get = http.get(reg_url)
        self.assertEqual(resp_get.status_code, 200)
        csrf = http.cookies["csrftoken"].value

        resp_post = http.post(
            reg_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "role": "client",
                "email": email,
                "full_name": full_name,
                "phone": phone,
                "password1": "ClientPass123!",
                "password2": "ClientPass123!",
                "accept_terms": "on",
            },
        )
        self.assertEqual(resp_post.status_code, 302)
        return http

    def _save_address_via_http(
        self,
        http: Client,
        *,
        lat: str = "50.454700",
        lng: str = "30.523800",
        text: str = "м. Київ, вул. Прорізна, 8",
    ) -> None:
        resp_profile = http.get(reverse("accounts:client_profile"))
        self.assertEqual(resp_profile.status_code, 200)
        csrf = http.cookies["csrftoken"].value
        resp_save = http.post(
            reverse("accounts:client_delivery_address"),
            data={
                "csrfmiddlewaretoken": csrf,
                "delivery_lat": lat,
                "delivery_lng": lng,
                "delivery_address_text": text,
            },
        )
        self.assertEqual(resp_save.status_code, 302)

    def _add_pizza_and_checkout_via_http(
        self,
        http: Client,
        *,
        payment_method: str,
        quantity: int = 2,
        comment: str = "Доставка до під'їзду",
        menu_item_id: int | None = None,
        modifier_ids: list[int] | None = None,
    ) -> Order:
        resp_venue = http.get(reverse("catalog:venue_detail", args=[self.venue.pk]))
        self.assertEqual(resp_venue.status_code, 200)
        csrf = http.cookies["csrftoken"].value

        item_id = menu_item_id if menu_item_id is not None else self.pizza.pk
        mods = (
            modifier_ids
            if modifier_ids is not None
            else [self.size_40.pk, self.extra_cheese.pk]
        )

        resp_add = http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": item_id,
                    "modifier_ids": mods,
                    "quantity": quantity,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(resp_add.status_code, 200)

        checkout_url = reverse("orders:checkout")
        resp_get = http.get(checkout_url)
        self.assertEqual(resp_get.status_code, 200)
        html = resp_get.content.decode()
        token_match = re.search(r'name="checkout_token" value="([^"]+)"', html)
        self.assertIsNotNone(token_match, "checkout_token input missing from checkout page")
        assert token_match is not None
        checkout_token = token_match.group(1)

        csrf = http.cookies["csrftoken"].value
        resp_post = http.post(
            checkout_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "checkout_token": checkout_token,
                "delivery_lat": "50.454700",
                "delivery_lng": "30.523800",
                "delivery_address_text": "м. Київ, вул. Прорізна, 8",
                "contact_phone": "+380501234567",
                "payment_method": payment_method,
                "customer_comment": comment,
            },
        )
        self.assertEqual(resp_post.status_code, 302)
        order = Order.objects.get(checkout_token=checkout_token)
        return order

    def _logged_in_client(self, user: User, seed_url: str) -> tuple[Client, str]:
        http = Client(enforce_csrf_checks=True)
        http.force_login(user)
        resp = http.get(seed_url)
        self.assertEqual(resp.status_code, 200)
        return http, http.cookies["csrftoken"].value

    def _courier_go_online_via_http(self, courier_http: Client, csrf: str) -> None:
        resp = courier_http.post(
            reverse("courier:toggle_online"),
            data=json.dumps({"is_online": True}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["data"]["is_online"])

    # ------------------------------------------------------------------
    # Flow 1: Card full lifecycle + partner / courier / admin summaries
    # ------------------------------------------------------------------

    def test_e2e_1_card_full_lifecycle_and_all_summaries(self) -> None:
        client_http = self._register_client_via_http(
            "e2e.flow1@example.com", "Олена E2E", "+380501234567"
        )
        self._save_address_via_http(client_http)
        order = self._add_pizza_and_checkout_via_http(
            client_http,
            payment_method=PaymentMethod.CARD,
            quantity=2,
        )
        self.assertEqual(order.status, OrderStatus.PENDING_PARTNER)
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        # (180 + 40 + 30) * 2 = 500.00
        self.assertEqual(order.items_total, Decimal("500.00"))

        partner_http, p_csrf = self._logged_in_client(
            self.partner, reverse("orders:partner_dashboard")
        )
        r_confirm = partner_http.post(
            reverse("orders:partner_order_confirm", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        self.assertEqual(r_confirm.status_code, 200)

        r_ready = partner_http.post(
            reverse("orders:partner_order_ready", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        self.assertEqual(r_ready.status_code, 200)

        courier_http, k_csrf = self._logged_in_client(
            self.courier1, reverse("courier:queue")
        )
        self._courier_go_online_via_http(courier_http, k_csrf)

        r_accept = courier_http.post(
            reverse("courier:accept_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=k_csrf,
        )
        self.assertEqual(r_accept.status_code, 200)

        r_pickup = courier_http.post(
            reverse("courier:pickup_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=k_csrf,
        )
        self.assertEqual(r_pickup.status_code, 200)

        r_deliver = courier_http.post(
            reverse("courier:deliver_order", args=[order.pk]),
            data=json.dumps({"cash_received": False, "delivery_pin": order.delivery_pin}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=k_csrf,
        )
        self.assertEqual(r_deliver.status_code, 200)

        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.DELIVERED)
        self.assertEqual(order.payment_status, PaymentStatus.PAID)

        # Verify partner, courier, and admin financial summaries via HTTP
        p_fin = partner_http.get(reverse("finance:partner_summary"))
        self.assertEqual(p_fin.status_code, 200)
        self.assertEqual(p_fin.context["summary"]["balance"], Decimal("425.00"))
        self.assertEqual(p_fin.context["summary"]["commission_total"], Decimal("75.00"))

        k_fin = courier_http.get(reverse("finance:courier_summary"))
        self.assertEqual(k_fin.status_code, 200)
        self.assertEqual(k_fin.context["summary"]["balance"], order.delivery_fee)
        self.assertEqual(k_fin.context["summary"]["cash_on_hand"], Decimal("0.00"))
        self.assertEqual(k_fin.context["summary"]["delivered_count"], 1)

        admin_http, _ = self._logged_in_client(self.admin, "/admin/finance/summary/")
        a_fin = admin_http.get("/admin/finance/summary/")
        self.assertEqual(a_fin.status_code, 200)
        self.assertEqual(a_fin.context["summary"]["orders_volume"], order.total)
        self.assertEqual(a_fin.context["summary"]["commission_total"], Decimal("75.00"))

        assert_courier_identity(self, self.courier1_profile)
        assert_platform_control_identity(self)

    # ------------------------------------------------------------------
    # Flow 2: Cash delivery -> netting handover -> partner payout
    # ------------------------------------------------------------------

    def test_e2e_2_cash_delivery_netting_and_partner_payout(self) -> None:
        client_http = self._register_client_via_http(
            "e2e.flow2@example.com", "Максим E2E", "+380501234568"
        )
        self._save_address_via_http(client_http)
        order = self._add_pizza_and_checkout_via_http(
            client_http,
            payment_method=PaymentMethod.CASH,
            quantity=2,
        )

        partner_http, p_csrf = self._logged_in_client(
            self.partner, reverse("orders:partner_dashboard")
        )
        partner_http.post(
            reverse("orders:partner_order_confirm", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        partner_http.post(
            reverse("orders:partner_order_ready", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )

        courier_http, k_csrf = self._logged_in_client(
            self.courier1, reverse("courier:queue")
        )
        self._courier_go_online_via_http(courier_http, k_csrf)
        courier_http.post(
            reverse("courier:accept_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=k_csrf,
        )
        courier_http.post(
            reverse("courier:pickup_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=k_csrf,
        )
        r_deliver = courier_http.post(
            reverse("courier:deliver_order", args=[order.pk]),
            data=json.dumps({"cash_received": True, "delivery_pin": order.delivery_pin}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=k_csrf,
        )
        self.assertEqual(r_deliver.status_code, 200)

        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertEqual(get_courier_cash_on_hand(self.courier1_profile), order.total)
        self.assertEqual(
            get_courier_balance(self.courier1_profile),
            order.delivery_fee - order.total,
        )

        # Admin executes cash handover WITH netting via CourierProfileAdmin
        admin_http, a_csrf = self._logged_in_client(
            self.admin, reverse("admin:accounts_courierprofile_changelist")
        )
        counted = order.total - order.delivery_fee  # items_total = 500.00
        retained = order.delivery_fee
        r_net = admin_http.post(
            reverse("admin:accounts_courierprofile_changelist"),
            data={
                "csrfmiddlewaretoken": a_csrf,
                "action": "action_accept_cash_with_netting",
                "_selected_action": [str(self.courier1_profile.pk)],
                "apply": "1",
                "counted": f"{counted:.2f}",
                "retained": f"{retained:.2f}",
                "memo": "Взаємозалік E2E",
            },
        )
        self.assertEqual(r_net.status_code, 302)
        self.assertEqual(get_courier_cash_on_hand(self.courier1_profile), Decimal("0.00"))
        self.assertEqual(get_courier_balance(self.courier1_profile), Decimal("0.00"))

        # Admin pays out partner via VenueAdmin
        admin_http.get(reverse("admin:catalog_venue_changelist"))
        a_csrf = admin_http.cookies["csrftoken"].value
        r_payout = admin_http.post(
            reverse("admin:catalog_venue_changelist"),
            data={
                "csrfmiddlewaretoken": a_csrf,
                "action": "action_record_partner_payout",
                "_selected_action": [str(self.venue.pk)],
                "apply": "1",
                "amount": "425.00",
                "memo": "Виплата партнеру E2E",
            },
        )
        self.assertEqual(r_payout.status_code, 302)
        self.assertEqual(get_venue_balance(self.venue), Decimal("0.00"))

        assert_courier_identity(self, self.courier1_profile)
        assert_platform_control_identity(self)

    # ------------------------------------------------------------------
    # Flow 3: T10 courier refuse before pickup -> second courier -> deliver
    # ------------------------------------------------------------------

    def test_e2e_3_courier_refusal_t10_and_second_courier_delivery(self) -> None:
        client_http = self._register_client_via_http(
            "e2e.flow3@example.com", "Тарас E2E", "+380501234569"
        )
        self._save_address_via_http(client_http)
        order = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CARD, quantity=1
        )

        partner_http, p_csrf = self._logged_in_client(
            self.partner, reverse("orders:partner_dashboard")
        )
        partner_http.post(
            reverse("orders:partner_order_confirm", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        partner_http.post(
            reverse("orders:partner_order_ready", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        order.refresh_from_db()
        original_ready_at = order.ready_at
        self.assertIsNotNone(original_ready_at)

        # Courier 1 accepts, then refuses with mandatory reason (T10)
        c1_http, c1_csrf = self._logged_in_client(self.courier1, reverse("courier:queue"))
        self._courier_go_online_via_http(c1_http, c1_csrf)
        c1_http.post(
            reverse("courier:accept_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=c1_csrf,
        )
        r_refuse = c1_http.post(
            reverse("courier:refuse_order", args=[order.pk]),
            data=json.dumps({"reason_text": "Пробило колесо"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=c1_csrf,
        )
        self.assertEqual(r_refuse.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PROCESSING)
        self.assertIsNone(order.courier_id)
        self.assertEqual(order.ready_at, original_ready_at)

        # Courier 2 accepts, picks up (ready_at preserved!), and delivers
        c2_http, c2_csrf = self._logged_in_client(self.courier2, reverse("courier:queue"))
        self._courier_go_online_via_http(c2_http, c2_csrf)
        self.assertEqual(
            c2_http.post(
                reverse("courier:accept_order", args=[order.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=c2_csrf,
            ).status_code,
            200,
        )
        self.assertEqual(
            c2_http.post(
                reverse("courier:pickup_order", args=[order.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=c2_csrf,
            ).status_code,
            200,
        )
        self.assertEqual(
            c2_http.post(
                reverse("courier:deliver_order", args=[order.pk]),
                data=json.dumps({"cash_received": False, "delivery_pin": order.delivery_pin}),
                content_type="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=c2_csrf,
            ).status_code,
            200,
        )

        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.DELIVERED)
        self.assertEqual(order.courier_id, self.courier2_profile.pk)
        self.assertTrue(
            OrderStatusTransition.objects.filter(
                order=order,
                reason_code=ReasonCode.COURIER_REFUSED,
                courier=self.courier1_profile,
            ).exists()
        )
        assert_platform_control_identity(self)

    # ------------------------------------------------------------------
    # Flow 4: Failed cash -> open debt -> checkout blocked -> demo pay -> unblocked
    # ------------------------------------------------------------------

    def test_e2e_4_failed_cash_debt_blocks_checkout_and_demo_card_unblocks(self) -> None:
        client_http = self._register_client_via_http(
            "e2e.flow4@example.com", "Софія E2E", "+380501234570"
        )
        self._save_address_via_http(client_http)
        order = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CASH, quantity=1
        )

        partner_http, p_csrf = self._logged_in_client(
            self.partner, reverse("orders:partner_dashboard")
        )
        partner_http.post(
            reverse("orders:partner_order_confirm", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        partner_http.post(
            reverse("orders:partner_order_ready", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )

        c1_http, c1_csrf = self._logged_in_client(self.courier1, reverse("courier:queue"))
        self._courier_go_online_via_http(c1_http, c1_csrf)
        c1_http.post(
            reverse("courier:accept_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=c1_csrf,
        )
        c1_http.post(
            reverse("courier:pickup_order", args=[order.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=c1_csrf,
        )
        r_fail = c1_http.post(
            reverse("courier:fail_delivery", args=[order.pk]),
            data=json.dumps(
                {
                    "reason_code": ReasonCode.CLIENT_REFUSED,
                    "reason_text": "Клієнт відмовився на порозі",
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=c1_csrf,
        )
        self.assertEqual(r_fail.status_code, 200)

        debt = ClientDebt.objects.get(order=order)
        self.assertEqual(debt.status, DebtStatus.OPEN)
        self.assertEqual(debt.amount, order.total)

        # Client adds item to cart and tries to open checkout -> blocked with debt message
        client_http.get(reverse("catalog:venue_detail", args=[self.venue.pk]))
        csrf = client_http.cookies["csrftoken"].value
        client_http.post(
            reverse("orders:cart_add"),
            data=json.dumps(
                {
                    "menu_item_id": self.pizza.pk,
                    "modifier_ids": [self.size_40.pk],
                    "quantity": 1,
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf,
        )
        resp_blocked = client_http.get(reverse("orders:checkout"))
        self.assertEqual(resp_blocked.status_code, 200)
        self.assertContains(resp_blocked, "заборгованість")
        self.assertNotContains(resp_blocked, 'name="checkout_token"')

        # Client pays debt in profile via demo card
        resp_prof = client_http.get(reverse("accounts:client_profile"))
        self.assertEqual(resp_prof.context["open_debt_total"], debt.amount)
        self.assertContains(resp_prof, reverse("finance:pay_debt", args=[debt.pk]))
        csrf = client_http.cookies["csrftoken"].value
        resp_pay = client_http.post(
            reverse("finance:pay_debt", args=[debt.pk]),
            data={"csrfmiddlewaretoken": csrf},
        )
        self.assertEqual(resp_pay.status_code, 302)
        debt.refresh_from_db()
        self.assertEqual(debt.status, DebtStatus.PAID)
        self.assertEqual(debt.close_method, DebtCloseMethod.CLIENT_CARD_DEMO)

        # Checkout is now unblocked and creates a new order
        resp_unblocked = client_http.get(reverse("orders:checkout"))
        self.assertEqual(resp_unblocked.status_code, 200)
        self.assertContains(resp_unblocked, 'name="checkout_token"')
        new_order = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CARD, quantity=1
        )
        self.assertEqual(new_order.status, OrderStatus.PENDING_PARTNER)
        assert_platform_control_identity(self)

    # ------------------------------------------------------------------
    # Flow 5: Failed card delivery (no refund, no debt) + admin cash write-off
    # ------------------------------------------------------------------

    def test_e2e_5_failed_card_no_debt_and_admin_cash_writeoff_in_summary(self) -> None:
        client_http = self._register_client_via_http(
            "e2e.flow5@example.com", "Ігор E2E", "+380501234571"
        )
        self._save_address_via_http(client_http)

        card_order = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CARD, quantity=2
        )
        cash_order = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CASH, quantity=2
        )

        partner_http, p_csrf = self._logged_in_client(
            self.partner, reverse("orders:partner_dashboard")
        )
        c1_http, c1_csrf = self._logged_in_client(self.courier1, reverse("courier:queue"))
        self._courier_go_online_via_http(c1_http, c1_csrf)

        for ord_obj in (card_order, cash_order):
            partner_http.post(
                reverse("orders:partner_order_confirm", args=[ord_obj.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=p_csrf,
            )
            partner_http.post(
                reverse("orders:partner_order_ready", args=[ord_obj.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=p_csrf,
            )
            c1_http.post(
                reverse("courier:accept_order", args=[ord_obj.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=c1_csrf,
            )
            c1_http.post(
                reverse("courier:pickup_order", args=[ord_obj.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=c1_csrf,
            )
            c1_http.post(
                reverse("courier:fail_delivery", args=[ord_obj.pk]),
                data=json.dumps({"reason_code": ReasonCode.CLIENT_UNREACHABLE}),
                content_type="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_X_CSRFTOKEN=c1_csrf,
            )

        card_order.refresh_from_db()
        cash_order.refresh_from_db()
        self.assertEqual(card_order.status, OrderStatus.DELIVERY_FAILED)
        self.assertEqual(card_order.payment_status, PaymentStatus.PAID)
        self.assertFalse(ClientDebt.objects.filter(order=card_order).exists())

        self.assertEqual(cash_order.status, OrderStatus.DELIVERY_FAILED)
        self.assertEqual(cash_order.payment_status, PaymentStatus.UNPAID)
        cash_debt = ClientDebt.objects.get(order=cash_order)

        # Admin writes off cash debt via ClientDebtAdmin action
        admin_http, a_csrf = self._logged_in_client(
            self.admin, reverse("admin:finance_clientdebt_changelist")
        )
        r_wo = admin_http.post(
            reverse("admin:finance_clientdebt_changelist"),
            data={
                "csrfmiddlewaretoken": a_csrf,
                "action": "action_write_off_debt",
                "_selected_action": [str(cash_debt.pk)],
                "apply": "1",
                "reason": "Помилка геокодування адреси",
            },
        )
        self.assertEqual(r_wo.status_code, 302)

        # Verify summary reflects written-off loss and C - W
        resp_summary = admin_http.get("/admin/finance/summary/")
        self.assertEqual(resp_summary.status_code, 200)
        summary = resp_summary.context["summary"]
        self.assertEqual(summary["commission_total"], Decimal("150.00"))
        self.assertEqual(summary["written_off_debt_total"], cash_order.total)
        self.assertEqual(
            summary["net_platform_result"],
            Decimal("150.00") - cash_order.total,
        )
        assert_platform_control_identity(self)

    # ------------------------------------------------------------------
    # Flow 6: Client cancel, partner reject, T4 & T8 timeouts -> refunded, no ledger
    # ------------------------------------------------------------------

    def test_e2e_6_cancellations_and_timeouts_refund_card_without_financial_records(self) -> None:
        client_http = self._register_client_via_http(
            "e2e.flow6@example.com", "Вікторія E2E", "+380501234572"
        )
        self._save_address_via_http(client_http)

        o_client_cancel = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CARD, quantity=1
        )
        o_partner_reject = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CARD, quantity=1
        )
        o_t4 = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CARD, quantity=1
        )
        o_t8 = self._add_pizza_and_checkout_via_http(
            client_http, payment_method=PaymentMethod.CARD, quantity=1
        )

        # 1. Client cancels pending card order
        client_http.get(reverse("orders:detail", args=[o_client_cancel.pk]))
        c_csrf = client_http.cookies["csrftoken"].value
        r_cc = client_http.post(
            reverse("orders:cancel_by_client", args=[o_client_cancel.pk]),
            data=json.dumps({"reason_text": "Передумала"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=c_csrf,
        )
        self.assertEqual(r_cc.status_code, 200)

        # 2. Partner rejects pending card order and confirms o_t8
        partner_http, p_csrf = self._logged_in_client(
            self.partner, reverse("orders:partner_dashboard")
        )
        r_pr = partner_http.post(
            reverse("orders:partner_order_reject", args=[o_partner_reject.pk]),
            data=json.dumps({"reason_text": "Немає інгредієнтів"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        self.assertEqual(r_pr.status_code, 200)

        r_conf = partner_http.post(
            reverse("orders:partner_order_confirm", args=[o_t8.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=p_csrf,
        )
        self.assertEqual(r_conf.status_code, 200)

        # 3. Advance clock past both partner_confirm (10m) and courier_search (30m) timeouts
        #    without mutating immutable Order.created_at, then invoke `process_order_timeouts`
        future_now = timezone.now() + timedelta(minutes=45)
        with patch("orders.services.timezone.now", return_value=future_now):
            call_command("process_order_timeouts")

        for ord_obj, expected_reason in [
            (o_client_cancel, ReasonCode.CLIENT_CANCELLED),
            (o_partner_reject, ReasonCode.PARTNER_REJECTED),
            (o_t4, ReasonCode.PARTNER_TIMEOUT),
            (o_t8, ReasonCode.COURIER_TIMEOUT),
        ]:
            ord_obj.refresh_from_db()
            self.assertEqual(ord_obj.status, OrderStatus.CANCELLED)
            self.assertEqual(ord_obj.payment_status, PaymentStatus.REFUNDED)
            self.assertEqual(ord_obj.outcome_reason_code, expected_reason)

        self.assertEqual(OrderSettlement.objects.count(), 0)
        self.assertEqual(LedgerEntry.objects.count(), 0)
        self.assertEqual(ClientDebt.objects.count(), 0)
        assert_platform_control_identity(self)

    # ------------------------------------------------------------------
    # Flow 7: 403/404 pages, XSS escaping, and MVP scope compliance
    # ------------------------------------------------------------------

    def test_e2e_7_error_pages_xss_escaping_and_mvp_scope_compliance(self) -> None:
        client_http = self._register_client_via_http(
            "e2e.flow7@example.com", "Дарина E2E", "+380501234573"
        )
        self._save_address_via_http(client_http)

        # 403 error page when client accesses partner/courier workspace
        r_403 = client_http.get(reverse("orders:partner_dashboard"))
        self.assertEqual(r_403.status_code, 403)
        self.assertContains(r_403, "403", status_code=403)

        # 404 error page for nonexistent route
        r_404 = client_http.get("/nonexistent-smartdelivery-route-404/")
        self.assertEqual(r_404.status_code, 404)
        self.assertContains(r_404, "404", status_code=404)

        # XSS payload in menu item name and customer comment must be HTML-escaped everywhere
        xss_item_name = '<script>alert("xss-item")</script> Піца'
        xss_comment = '<img src=x onerror="alert(1)"> Без цибулі'
        xss_item = create_menu_item(
            self.section,
            actor=self.partner,
            name=xss_item_name,
            price=Decimal("150.00"),
            sort_order=9,
        )

        r_venue = client_http.get(reverse("catalog:venue_detail", args=[self.venue.pk]))
        self.assertEqual(r_venue.status_code, 200)
        self.assertNotContains(r_venue, '<script>alert("xss-item")</script>')
        self.assertContains(r_venue, "&lt;script&gt;alert(&quot;xss-item&quot;)&lt;/script&gt;")

        order = self._add_pizza_and_checkout_via_http(
            client_http,
            payment_method=PaymentMethod.CARD,
            quantity=1,
            comment=xss_comment,
            menu_item_id=xss_item.pk,
            modifier_ids=[],
        )

        r_detail = client_http.get(reverse("orders:detail", args=[order.pk]))
        self.assertEqual(r_detail.status_code, 200)
        self.assertNotContains(r_detail, '<script>alert("xss-item")</script>')
        self.assertNotContains(r_detail, '<img src=x onerror="alert(1)">')
        self.assertContains(r_detail, "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;")

        partner_http, _ = self._logged_in_client(
            self.partner, reverse("orders:partner_dashboard")
        )
        r_pdash = partner_http.get(reverse("orders:partner_dashboard"))
        self.assertEqual(r_pdash.status_code, 200)
        self.assertNotContains(r_pdash, '<img src=x onerror="alert(1)">')

        # MVP scope check: public/client pages must NOT advertise out-of-scope features
        forbidden_mvp_phrases = (
            "Google Pay",
            "Apple Pay",
            "Увійти через Google",
            "Apple ID",
            "програма лояльності",
        )
        for url in (
            reverse("catalog:home"),
            reverse("accounts:login"),
            reverse("accounts:register"),
            reverse("orders:detail", args=[order.pk]),
        ):
            page_html = client_http.get(url).content.decode("utf-8", errors="ignore")
            for phrase in forbidden_mvp_phrases:
                self.assertNotIn(
                    phrase.lower(),
                    page_html.lower(),
                    msg=f"Out-of-MVP phrase '{phrase}' found on {url}",
                )
