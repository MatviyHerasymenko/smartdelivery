"""Comprehensive QA audit regression and 4-role E2E / RBAC / Admin tests."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db.models import Sum
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import CourierTransportType, User, UserRole
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    verify_user,
)
from catalog.models import Venue, VenueCategory, Weekday, WorkingHoursMode
from catalog.services import (
    create_menu_item,
    create_menu_section,
    update_working_hours,
)
from core.models import PlatformSettings, SupportTicket, TicketCategory, TicketStatus
from core.services import create_support_ticket
from core.templatetags.admin_pulse import get_admin_operations_pulse
from courier.services import (
    accept_order,
    deliver_order,
    fail_delivery,
    pickup_order,
    set_courier_online_status,
)
from finance.models import (
    ClientDebt,
    DebtStatus,
    FinanceRequest,
    FinanceRequestStatus,
    FinanceRequestType,
    LedgerEntry,
    LedgerEntryType,
    OrderSettlement,
)
from finance.selectors import (
    get_courier_balance,
    get_courier_cash_on_hand,
    get_venue_balance,
)
from finance.services import (
    accept_cash_with_netting,
    create_partner_payout_request,
    pay_debt_by_client,
    record_partner_payout,
    reverse_entry,
    write_off_debt,
)
from orders.cart_services import add_to_cart
from orders.checkout_services import create_order_from_cart
from orders.constants import OrderStatus, PaymentMethod, ReasonCode
from orders.forms import CheckoutForm
from orders.guest_cart import add_to_guest_cart, build_guest_cart_summary
from orders.models import Order, OrderFeedback
from orders.services import (
    confirm_order,
    get_order_sla_info,
    mark_order_ready,
)


class QAAuditRegressionsTest(TestCase):
    """Regression suite verifying every fix from the end-to-end QA & security audit."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            email="qa_admin@example.com",
            password="Password123!",
            full_name="QA Адмін",
            phone="+380670000001",
        )
        self.category = VenueCategory.objects.create(
            name="QA Ресторани",
            slug="qa-restaurants",
            sort_order=1,
            is_active=True,
        )
        self.client_a = register_client(
            email="qa_client_a@example.com",
            password="Password123!",
            full_name="Клієнт Альфа",
            phone="+380670000011",
        )
        self.client_b = register_client(
            email="qa_client_b@example.com",
            password="Password123!",
            full_name="Клієнт Бета",
            phone="+380670000012",
        )
        self.partner_a = register_partner(
            email="qa_partner_a@example.com",
            password="Password123!",
            full_name="Партнер Альфа",
            phone="+380670000021",
            venue_data={
                "name": "Кафе Альфа",
                "category": self.category,
                "phone": "+380670000022",
                "address_text": "Хрещатик 1",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        verify_user(self.partner_a, actor=self.admin)
        self.partner_a.refresh_from_db()
        self.venue_a = Venue.objects.get(owner=self.partner_a)
        update_working_hours(
            self.venue_a,
            actor=self.admin,
            schedule_entries=[
                {"weekday": day, "mode": WorkingHoursMode.ALL_DAY, "opens_at": None, "closes_at": None}
                for day in Weekday.values
            ],
        )
        self.section_a = create_menu_section(self.venue_a, actor=self.partner_a, name="Страви")
        self.dish_a = create_menu_item(
            self.section_a,
            actor=self.partner_a,
            name="Борщ QA",
            price=Decimal("120.00"),
        )

        self.partner_b = register_partner(
            email="qa_partner_b@example.com",
            password="Password123!",
            full_name="Партнер Бета",
            phone="+380670000031",
            venue_data={
                "name": "Кафе Бета",
                "category": self.category,
                "phone": "+380670000032",
                "address_text": "Хрещатик 2",
                "latitude": Decimal("50.450500"),
                "longitude": Decimal("30.523800"),
            },
        )
        verify_user(self.partner_b, actor=self.admin)
        self.partner_b.refresh_from_db()

        self.courier_user = register_courier(
            email="qa_courier@example.com",
            password="Password123!",
            full_name="Кур'єр QA",
            phone="+380670000041",
            transport_type=CourierTransportType.BICYCLE,
        )
        verify_user(self.courier_user, actor=self.admin)
        self.courier_user.refresh_from_db()
        self.courier = self.courier_user.courier_profile

    def _create_order(
        self,
        *,
        client_user: User | None = None,
        payment_method: str = PaymentMethod.CARD,
        quantity: int = 2,
    ) -> Order:
        buyer = client_user or self.client_a
        add_to_cart(buyer, menu_item_id=self.dish_a.pk, quantity=quantity)
        order, _ = create_order_from_cart(
            buyer,
            checkout_token=uuid.uuid4(),
            payment_method=payment_method,
            address_lat=Decimal("50.452000"),
            address_lng=Decimal("30.525000"),
            address_text="Хрещатик 20",
            contact_phone=buyer.phone,
        )
        return order

    def _complete_order(
        self,
        *,
        payment_method: str = PaymentMethod.CARD,
        fail: bool = False,
        client_user: User | None = None,
    ) -> Order:
        order = self._create_order(client_user=client_user, payment_method=payment_method)
        confirm_order(order.pk, self.partner_a, estimated_prep_minutes=20)
        set_courier_online_status(self.courier_user, is_online=True)
        accept_order(order.pk, self.courier_user)
        mark_order_ready(order.pk, self.partner_a)
        pickup_order(order.pk, self.courier_user)
        order.refresh_from_db()
        if fail:
            fail_delivery(
                order.pk,
                self.courier_user,
                reason_code=ReasonCode.CLIENT_UNREACHABLE,
                reason_text="Клієнт не відповідає",
            )
        else:
            deliver_order(
                order.pk,
                self.courier_user,
                cash_received=(payment_method == PaymentMethod.CASH),
                delivery_pin=order.delivery_pin,
            )
        order.refresh_from_db()
        return order

    # 1. Partner finance without venue redirects cleanly (no 500 NoReverseMatch)
    def test_partner_finance_without_venue_redirects_to_catalog_partner_profile(self) -> None:
        partner_no_venue = User.objects.create_user(
            email="qa_novenue@example.com",
            password="Password123!",
            full_name="Партнер без закладу",
            phone="+380670000099",
            role=UserRole.PARTNER,
            is_verified=True,
        )
        http = Client()
        http.force_login(partner_no_venue)
        resp = http.get(reverse("finance:partner_summary"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], reverse("catalog:partner_profile"))

    # 2. Courier history shows earnings_total and failed-delivery fee
    def test_courier_history_shows_earnings_total_and_failed_delivery_fee(self) -> None:
        delivered = self._complete_order(payment_method=PaymentMethod.CARD, fail=False)
        failed = self._complete_order(payment_method=PaymentMethod.CARD, fail=True)
        expected_total = delivered.delivery_fee + failed.delivery_fee

        http = Client()
        http.force_login(self.courier_user)
        resp = http.get(reverse("courier:history"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        expected_total_uk = f"{expected_total:.2f}".replace(".", ",")
        fee_uk = f"{delivered.delivery_fee:.2f}".replace(".", ",")
        self.assertIn(f"Загалом зароблено: <strong>{expected_total_uk} грн</strong>", html)
        self.assertNotIn("0.00 грн", html)
        self.assertEqual(html.count(f"+{fee_uk} грн"), 2)

    # 3. SLA overdue filter & Admin Pulse align with get_order_sla_info(ready_at)
    def test_sla_overdue_filter_and_pulse_align_with_ready_at_logic(self) -> None:
        settings_obj = PlatformSettings.load()
        settings_obj.courier_pickup_sla_min = 20
        settings_obj.save()

        now_dt = timezone.now()
        t_created = now_dt - timedelta(minutes=60)
        t_confirmed = now_dt - timedelta(minutes=55)
        t_assigned = now_dt - timedelta(minutes=45)

        # Order 1: assigned 45 min ago, ready only 5 min ago -> NOT overdue per get_order_sla_info
        with patch("django.utils.timezone.now", return_value=t_created):
            order_ok = self._create_order()
        confirm_order(order_ok.pk, self.partner_a, now=t_confirmed)
        set_courier_online_status(self.courier_user, is_online=True)
        accept_order(order_ok.pk, self.courier_user, now=t_assigned)
        mark_order_ready(order_ok.pk, self.partner_a, now=now_dt - timedelta(minutes=5))
        order_ok.refresh_from_db()

        self.assertFalse(get_order_sla_info(order_ok, settings_obj, now=now_dt)["is_sla_overdue"])
        self.assertEqual(get_admin_operations_pulse()["stuck_orders"], 0)

        admin_http = Client()
        admin_http.force_login(self.admin)
        resp_ok = admin_http.get("/admin/orders/order/?sla_state=overdue")
        self.assertEqual(resp_ok.status_code, 200)
        self.assertNotIn(f"/admin/orders/order/{order_ok.pk}/change/", resp_ok.content.decode("utf-8"))

        # Order 2 (second courier): assigned 45 min ago AND ready 30 min ago (> 20 min pickup SLA) -> overdue!
        courier2 = register_courier(
            email="qa_courier_sla@example.com",
            password="Password123!",
            full_name="Кур'єр SLA",
            phone="+380670000049",
            transport_type=CourierTransportType.FOOT,
        )
        verify_user(courier2, actor=self.admin)
        courier2.refresh_from_db()
        set_courier_online_status(courier2, is_online=True)
        with patch("django.utils.timezone.now", return_value=t_created):
            order_late = self._create_order(client_user=self.client_b)
        confirm_order(order_late.pk, self.partner_a, now=t_confirmed)
        accept_order(order_late.pk, courier2, now=t_assigned)
        mark_order_ready(order_late.pk, self.partner_a, now=now_dt - timedelta(minutes=30))
        order_late.refresh_from_db()

        self.assertTrue(get_order_sla_info(order_late, settings_obj, now=now_dt)["is_sla_overdue"])
        self.assertEqual(get_admin_operations_pulse()["stuck_orders"], 1)

        resp_overdue = admin_http.get("/admin/orders/order/?sla_state=overdue")
        self.assertEqual(resp_overdue.status_code, 200)
        overdue_html = resp_overdue.content.decode("utf-8")
        self.assertIn(f"/admin/orders/order/{order_late.pk}/change/", overdue_html)
        self.assertNotIn(f"/admin/orders/order/{order_ok.pk}/change/", overdue_html)

    # 4. Open-redirect protection on Admin quick actions
    def test_admin_quick_actions_block_external_referer_redirect(self) -> None:
        unverified_partner = register_partner(
            email="qa_unver_p@example.com",
            password="Password123!",
            full_name="Новий Партнер",
            phone="+380670000051",
            venue_data={
                "name": "Нове Кафе",
                "category": self.category,
                "phone": "+380670000052",
                "address_text": "Хрещатик 5",
                "latitude": Decimal("50.451000"),
                "longitude": Decimal("30.524000"),
            },
        )
        new_venue = Venue.objects.get(owner=unverified_partner)
        unverified_courier = register_courier(
            email="qa_unver_c@example.com",
            password="Password123!",
            full_name="Новий Кур'єр",
            phone="+380670000053",
            transport_type=CourierTransportType.FOOT,
        )

        admin_http = Client()
        admin_http.force_login(self.admin)
        evil_referer = "https://evil.example/phish"

        # GET renders CSRF confirmation page without mutating state
        r1_get = admin_http.get(
            reverse("admin:accounts_user_quick_verify", args=[unverified_partner.pk]),
            HTTP_REFERER=evil_referer,
        )
        self.assertEqual(r1_get.status_code, 200)
        unverified_partner.refresh_from_db()
        self.assertFalse(unverified_partner.is_verified)

        r1 = admin_http.post(
            reverse("admin:accounts_user_quick_verify", args=[unverified_partner.pk]),
            HTTP_REFERER=evil_referer,
        )
        self.assertEqual(r1.status_code, 302)
        self.assertNotIn("evil.example", r1.headers["Location"])
        self.assertEqual(
            r1.headers["Location"],
            reverse("admin:accounts_user_change", args=[unverified_partner.pk]),
        )

        r2 = admin_http.post(
            reverse("admin:catalog_venue_quick_toggle_active", args=[new_venue.pk]),
            HTTP_REFERER=evil_referer,
        )
        self.assertEqual(r2.status_code, 302)
        self.assertNotIn("evil.example", r2.headers["Location"])

        r3 = admin_http.post(
            reverse("admin:accounts_courierprofile_quick_verify", args=[unverified_courier.courier_profile.pk]),
            HTTP_REFERER=evil_referer,
        )
        self.assertEqual(r3.status_code, 302)
        self.assertNotIn("evil.example", r3.headers["Location"])

        # Same-host internal referer IS allowed
        internal_ref = "http://testserver/admin/catalog/venue/"
        r4 = admin_http.post(
            reverse("admin:catalog_venue_quick_toggle_active", args=[new_venue.pk]),
            HTTP_REFERER=internal_ref,
        )
        self.assertEqual(r4.status_code, 302)
        self.assertEqual(r4.headers["Location"], internal_ref)

    # 5. All Admin pulse links, quick buttons, summary label, and readonly guards
    def test_admin_pulse_buttons_forms_and_readonly_guards(self) -> None:
        order_in_del = self._create_order(payment_method=PaymentMethod.CASH)
        confirm_order(order_in_del.pk, self.partner_a)
        set_courier_online_status(self.courier_user, is_online=True)
        accept_order(order_in_del.pk, self.courier_user)
        mark_order_ready(order_in_del.pk, self.partner_a)
        pickup_order(order_in_del.pk, self.courier_user)

        ticket = create_support_ticket(
            self.client_a,
            category=TicketCategory.DELIVERY_QUALITY,
            subject="Питання щодо доставки",
            message="Перевірка адмінки",
            order_id=order_in_del.pk,
        )

        admin_http = Client()
        admin_http.force_login(self.admin)

        # Pulse & Summary label
        for url in (
            "/admin/",
            "/admin/accounts/user/?is_verified__exact=0&is_active__exact=1",
            "/admin/core/supportticket/?ticket_status__in=open,in_progress",
            "/admin/finance/financerequest/?request_status__exact=pending",
            "/admin/orders/order/?sla_state=overdue",
            "/admin/finance/clientdebt/?status__exact=open",
            "/admin/finance/summary/",
        ):
            r = admin_http.get(url)
            self.assertEqual(r.status_code, 200, f"Admin URL failed: {url}")

        summary_html = admin_http.get("/admin/finance/summary/").content.decode("utf-8")
        self.assertIn("Дата до (включно):", summary_html)
        self.assertNotIn("Дата до (виключно):", summary_html)

        # Readonly guard: POST to Order change cannot mutate Order.status
        admin_http.post(
            reverse("admin:orders_order_change", args=[order_in_del.pk]),
            {"status": OrderStatus.CANCELLED},
        )
        order_in_del.refresh_from_db()
        self.assertEqual(order_in_del.status, OrderStatus.IN_DELIVERY)

        # Reset PIN & Deliver override via Admin quick actions (POST required for mutation)
        r_rst_get = admin_http.get(reverse("admin:orders_order_reset_pin", args=[order_in_del.pk]))
        self.assertEqual(r_rst_get.status_code, 200)
        r_rst = admin_http.post(reverse("admin:orders_order_reset_pin", args=[order_in_del.pk]))
        self.assertEqual(r_rst.status_code, 302)

        r_ov_get = admin_http.get(reverse("admin:orders_order_deliver_override", args=[order_in_del.pk]))
        self.assertEqual(r_ov_get.status_code, 200)
        r_ov_post = admin_http.post(
            reverse("admin:orders_order_deliver_override", args=[order_in_del.pk]),
            {"reason_text": "Підтверджено голосом по телефону", "cash_received": "1"},
        )
        self.assertEqual(r_ov_post.status_code, 302)
        order_in_del.refresh_from_db()
        self.assertEqual(order_in_del.status, OrderStatus.DELIVERED)

        # Support ticket quick take (POST required) & resolve
        r_take_get = admin_http.get(reverse("admin:core_supportticket_quick_take", args=[ticket.pk]))
        self.assertEqual(r_take_get.status_code, 200)
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_status, TicketStatus.OPEN)

        r_take = admin_http.post(reverse("admin:core_supportticket_quick_take", args=[ticket.pk]))
        self.assertEqual(r_take.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_status, TicketStatus.IN_PROGRESS)

        r_res = admin_http.post(
            reverse("admin:core_supportticket_quick_resolve", args=[ticket.pk]),
            {"admin_reply": "Питання успішно вирішено."},
        )
        self.assertEqual(r_res.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_status, TicketStatus.RESOLVED)

        # LedgerEntry strictly readonly (no add, no change POST mutation, no delete)
        ledger = LedgerEntry.objects.first()
        assert ledger is not None
        r_add = admin_http.get(reverse("admin:finance_ledgerentry_add"))
        self.assertEqual(r_add.status_code, 403)
        r_del = admin_http.get(reverse("admin:finance_ledgerentry_delete", args=[ledger.pk]))
        self.assertEqual(r_del.status_code, 403)

    # 6. Guest cart & catalog use effective min_order_amount (PlatformSettings fallback)
    def test_guest_cart_and_catalog_use_effective_min_order_amount(self) -> None:
        settings_obj = PlatformSettings.load()
        settings_obj.default_min_order_amount = Decimal("200.00")
        settings_obj.save()
        self.assertIsNone(self.venue_a.min_order_amount)

        guest_http = Client()
        home_resp = guest_http.get(reverse("catalog:home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertIn("200,00 грн", home_resp.content.decode("utf-8"))

        venue_resp = guest_http.get(reverse("catalog:venue_detail", args=[self.venue_a.pk]))
        self.assertEqual(venue_resp.status_code, 200)
        self.assertIn("200,00 грн", venue_resp.content.decode("utf-8"))

        session = guest_http.session
        add_to_guest_cart(session, menu_item_id=self.dish_a.pk, quantity=1)
        summary = build_guest_cart_summary(session)
        self.assertEqual(summary.min_order_amount, Decimal("200.00"))
        self.assertEqual(summary.min_order_shortfall, Decimal("80.00"))

    # 7. Partner profile venue creation persists operational fields
    def test_partner_profile_create_venue_persists_min_order_prep_and_payout_details(self) -> None:
        fresh_partner = User.objects.create_user(
            email="qa_fresh_partner@example.com",
            password="Password123!",
            full_name="Новий Власник",
            phone="+380670000077",
            role=UserRole.PARTNER,
            is_verified=True,
        )
        http = Client()
        http.force_login(fresh_partner)
        resp = http.post(
            reverse("catalog:partner_profile"),
            {
                "name": "Новий Заклад QA",
                "category": self.category.pk,
                "description": "Тестовий опис",
                "phone": "+380670000078",
                "address_text": "Саксаганського 10",
                "latitude": "50.440000",
                "longitude": "30.510000",
                "min_order_amount": "175.00",
                "default_prep_minutes": "35",
                "payout_details": "UA213223130000026007233566001",
            },
        )
        self.assertEqual(resp.status_code, 302)
        created = Venue.objects.get(owner=fresh_partner)
        self.assertEqual(created.min_order_amount, Decimal("175.00"))
        self.assertEqual(created.default_prep_minutes, 35)
        self.assertEqual(created.payout_details, "UA213223130000026007233566001")

    # 8. Partner poll payload includes support URL & default prep minutes; order detail venue phone ID
    def test_partner_poll_urls_and_order_detail_venue_phone_visibility(self) -> None:
        order = self._create_order()
        partner_http = Client()
        partner_http.force_login(self.partner_a)
        poll_resp = partner_http.get(reverse("orders:partner_orders_poll"))
        self.assertEqual(poll_resp.status_code, 200)
        data = poll_resp.json()["data"]
        self.assertEqual(data["venue_default_prep_minutes"], self.venue_a.default_prep_minutes)
        self.assertEqual(
            data["incoming"][0]["urls"]["support"],
            f"{reverse('core:support_list')}?order_id={order.pk}",
        )

        client_http = Client()
        client_http.force_login(self.client_a)
        active_html = client_http.get(reverse("orders:detail", args=[order.pk])).content.decode("utf-8")
        self.assertIn('id="sdOrderVenuePhone"', active_html)
        self.assertIn(self.venue_a.phone, active_html)

        # Finalize via delivery
        confirm_order(order.pk, self.partner_a)
        set_courier_online_status(self.courier_user, is_online=True)
        accept_order(order.pk, self.courier_user)
        mark_order_ready(order.pk, self.partner_a)
        pickup_order(order.pk, self.courier_user)
        order.refresh_from_db()
        deliver_order(order.pk, self.courier_user, delivery_pin=order.delivery_pin)

        final_html = client_http.get(reverse("orders:detail", args=[order.pk])).content.decode("utf-8")
        self.assertNotIn('id="sdOrderVenuePhone"', final_html)
        final_poll = client_http.get(reverse("orders:status_poll", args=[order.pk])).json()["data"]
        self.assertIsNone(final_poll["venue_phone"])

    # 9. Malformed JSON, JSON cart update, BigInt overflow guards, feedback verdict, CheckoutForm
    def test_json_validation_bigint_guards_feedback_verdict_and_checkout_form(self) -> None:
        order = self._create_order()

        partner_http = Client()
        partner_http.force_login(self.partner_a)

        # Malformed JSON on partner_order_confirm -> 400 (not silent ignore)
        r_bad = partner_http.post(
            reverse("orders:partner_order_confirm", args=[order.pk]),
            data="{broken-json",
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_bad.status_code, 400)
        self.assertEqual(r_bad.json()["error"]["code"], "invalid_json")

        # Non-dict JSON -> 400
        r_arr = partner_http.post(
            reverse("orders:partner_order_confirm", args=[order.pk]),
            data="[1, 2]",
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_arr.status_code, 400)

        # BigInt overflow on partner history search -> 200 (no 500 DataError)
        r_hist = partner_http.get(
            reverse("orders:partner_history"),
            {"q": "99999999999999999999999999999"},
        )
        self.assertEqual(r_hist.status_code, 200)

        # Cart item update accepts JSON payload and rejects malformed JSON / bool
        client_http = Client()
        client_http.force_login(self.client_a)
        cart_item = add_to_cart(self.client_a, menu_item_id=self.dish_a.pk, quantity=1)
        r_cart_ok = client_http.post(
            reverse("orders:cart_item_update", args=[cart_item.pk]),
            data=json.dumps({"quantity": 3}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_cart_ok.status_code, 200)
        self.assertEqual(r_cart_ok.json()["data"]["quantity"], 3)

        r_cart_bad = client_http.post(
            reverse("orders:cart_item_update", args=[cart_item.pk]),
            data="{broken",
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_cart_bad.status_code, 400)

        # BigInt overflow on support tickets -> 200 with validation error (no 500 DataError)
        r_sup = client_http.post(
            reverse("core:support_list"),
            {
                "category": TicketCategory.DELIVERY_QUALITY,
                "subject": "Тест переповнення",
                "message": "Перевірка bigint",
                "order_id": "99999999999999999999999999999",
            },
        )
        self.assertEqual(r_sup.status_code, 200)
        self.assertEqual(SupportTicket.objects.filter(author=self.client_a).count(), 0)

        # Invalid feedback verdict does not silently record is_satisfied=False
        delivered = self._complete_order(payment_method=PaymentMethod.CARD)
        r_fb = client_http.post(
            reverse("orders:submit_feedback", args=[delivered.pk]),
            {"verdict": "invalid_value"},
        )
        self.assertEqual(r_fb.status_code, 302)
        self.assertFalse(OrderFeedback.objects.filter(order=delivered).exists())

        # CheckoutForm clears cash_change_from when payment_method == card
        form = CheckoutForm(
            data={
                "checkout_token": str(uuid.uuid4()),
                "delivery_lat": "50.452000",
                "delivery_lng": "30.525000",
                "delivery_address_text": "Хрещатик 25",
                "contact_phone": "+380670000011",
                "payment_method": PaymentMethod.CARD,
                "cash_change_from": "500.00",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["cash_change_from"])

    # 10. RBAC & IDOR isolation across roles and users of same role
    def test_rbac_idor_isolation_including_finance_request_cancel(self) -> None:
        # Give partner_a positive balance so they can create a payout request
        self._complete_order(payment_method=PaymentMethod.CARD)
        req_a = create_partner_payout_request(
            self.partner_a,
            amount=Decimal("50.00"),
            payment_details="UA111111111111111111111111111",
        )

        # Client cannot call cancel_finance_request -> 403
        client_http = Client()
        client_http.force_login(self.client_a)
        r_client_cancel = client_http.post(reverse("finance:cancel_finance_request", args=[req_a.pk]))
        self.assertEqual(r_client_cancel.status_code, 403)

        # Partner B cannot cancel Partner A's finance request -> 403
        partner_b_http = Client()
        partner_b_http.force_login(self.partner_b)
        r_foreign_cancel = partner_b_http.post(reverse("finance:cancel_finance_request", args=[req_a.pk]))
        self.assertEqual(r_foreign_cancel.status_code, 403)
        req_a.refresh_from_db()
        self.assertEqual(req_a.request_status, FinanceRequestStatus.PENDING)

        # Partner B cannot confirm Partner A's order -> 403
        order_a = self._create_order(client_user=self.client_a)
        r_foreign_confirm = partner_b_http.post(reverse("orders:partner_order_confirm", args=[order_a.pk]))
        self.assertEqual(r_foreign_confirm.status_code, 403)

        # Client B cannot view/poll/cancel Client A's order -> 403
        client_b_http = Client()
        client_b_http.force_login(self.client_b)
        self.assertEqual(client_b_http.get(reverse("orders:detail", args=[order_a.pk])).status_code, 403)
        self.assertEqual(client_b_http.get(reverse("orders:status_poll", args=[order_a.pk])).status_code, 403)
        self.assertEqual(client_b_http.post(reverse("orders:cancel_by_client", args=[order_a.pk])).status_code, 403)

        # Client B cannot pay Client A's open debt -> 403
        failed_cash = self._complete_order(
            payment_method=PaymentMethod.CASH,
            fail=True,
            client_user=self.client_a,
        )
        debt_a = ClientDebt.objects.get(order=failed_cash)
        r_pay_foreign = client_b_http.post(reverse("finance:pay_debt", args=[debt_a.pk]))
        self.assertEqual(r_pay_foreign.status_code, 403)
        debt_a.refresh_from_db()
        self.assertEqual(debt_a.status, DebtStatus.OPEN)

    # 11. Global financial identity invariant across full mixed lifecycle (03_FSM_AND_FINANCE.md §7.2)
    def test_global_financial_identity_holds_across_all_settlements_and_operations(self) -> None:
        # 1) Card delivered
        self._complete_order(payment_method=PaymentMethod.CARD, fail=False)
        # 2) Cash delivered
        self._complete_order(payment_method=PaymentMethod.CASH, fail=False)
        # 3) Card delivery_failed
        self._complete_order(payment_method=PaymentMethod.CARD, fail=True)
        # 4) Cash delivery_failed -> creates ClientDebt, then client pays it
        o_debt_paid = self._complete_order(payment_method=PaymentMethod.CASH, fail=True, client_user=self.client_a)
        debt_paid = ClientDebt.objects.get(order=o_debt_paid)
        pay_debt_by_client(debt_paid.pk, self.client_a)
        # 5) Cash delivery_failed for client_b -> admin writes off debt
        o_debt_wo = self._complete_order(payment_method=PaymentMethod.CASH, fail=True, client_user=self.client_b)
        debt_wo = ClientDebt.objects.get(order=o_debt_wo)
        write_off_debt(debt_wo.pk, self.admin, reason="Тестове списання")

        # Partner payout + reversal + second payout
        p_entry = record_partner_payout(self.venue_a, Decimal("100.00"), self.admin, memo="Виплата 1")
        reverse_entry(p_entry.pk, self.admin, reason="Сторно тестової виплати")
        record_partner_payout(self.venue_a, Decimal("150.00"), self.admin, memo="Виплата 2")

        # Courier cash handover with netting (counted + retained <= cash_on_hand)
        cash_held = get_courier_cash_on_hand(self.courier)
        self.assertGreater(cash_held, Decimal("50.00"))
        accept_cash_with_netting(
            self.courier,
            counted=cash_held - Decimal("50.00"),
            retained=Decimal("50.00"),
            admin=self.admin,
            memo="Здача готівки із взаємозаліком",
        )

        # Verify Global Financial Identity (03_FSM_AND_FINANCE.md §7.2):
        # SUM(partner_accrual) + SUM(courier_earning) + SUM(commission) == SUM(items_total + delivery_fee)
        # AND for every venue/courier: balance == SUM(ledger entries)
        settlements = OrderSettlement.objects.all()
        total_volume = sum((s.items_total + s.delivery_fee for s in settlements), Decimal("0.00"))
        total_commission = sum((s.commission_amount for s in settlements), Decimal("0.00"))
        total_partner_accruals = (
            LedgerEntry.objects.filter(entry_type=LedgerEntryType.PARTNER_ACCRUAL)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0.00")
        )
        total_courier_earnings = (
            LedgerEntry.objects.filter(entry_type=LedgerEntryType.COURIER_EARNING)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0.00")
        )
        self.assertEqual(
            total_partner_accruals + total_courier_earnings + total_commission,
            total_volume,
        )

        # Courier balance identity: B_c == Earn_c - Payout_c - Cash_c
        earn_c = (
            LedgerEntry.objects.filter(courier=self.courier, entry_type=LedgerEntryType.COURIER_EARNING)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0.00")
        )
        payout_c = -(
            LedgerEntry.objects.filter(courier=self.courier, entry_type=LedgerEntryType.COURIER_PAYOUT)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0.00")
        )
        cash_c = get_courier_cash_on_hand(self.courier)
        self.assertEqual(get_courier_balance(self.courier), earn_c - payout_c - cash_c)

        # Venue balance identity: B_v == Accrual_v - Payout_v
        accrual_v = (
            LedgerEntry.objects.filter(venue=self.venue_a, entry_type=LedgerEntryType.PARTNER_ACCRUAL)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0.00")
        )
        payout_v = -(
            LedgerEntry.objects.filter(venue=self.venue_a, entry_type=LedgerEntryType.PARTNER_PAYOUT)
            .aggregate(s=Sum("amount"))["s"]
            or Decimal("0.00")
        )
        self.assertEqual(get_venue_balance(self.venue_a), accrual_v - payout_v)
