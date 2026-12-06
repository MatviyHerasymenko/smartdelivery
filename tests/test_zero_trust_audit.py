"""Zero-Trust Audit Regression, Security (CSRF/RBAC/IDOR), Admin & E2E Tests on PostgreSQL."""

from __future__ import annotations

import io
import json
from datetime import time
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from PIL import Image

from accounts.models import (
    ClientProfile,
    CourierProfile,
    CourierTransportType,
    User,
    UserRole,
)
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    set_user_active,
    update_client_delivery_address,
    verify_user,
)
from catalog.models import (
    MenuItem,
    Modifier,
    ModifierGroup,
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
    toggle_item_availability,
    update_working_hours,
)
from core.exceptions import DomainError, ValidationFailed
from core.models import PlatformSettings, SupportTicket, TicketCategory, TicketStatus
from core.services import create_support_ticket
from courier.services import (
    accept_order,
    deliver_order,
    fail_delivery,
    pickup_order,
    set_courier_online_status,
)
from finance.models import (
    ClientDebt,
    FinanceRequest,
    FinanceRequestStatus,
    LedgerEntry,
)
from finance.selectors import get_courier_cash_on_hand, get_venue_balance
from finance.services import create_partner_payout_request
from orders.cart_services import add_to_cart
from orders.checkout_services import create_order_from_cart
from orders.constants import OrderStatus, PaymentMethod, ReasonCode
from orders.guest_cart import add_to_guest_cart, merge_guest_cart_into_user_cart
from orders.models import CartItem, Order, VenueReview
from orders.review_services import set_review_visibility, submit_venue_review
from orders.services import confirm_order, mark_order_ready


def _make_png_bytes(width: int = 16, height: int = 16) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(20, 120, 90)).save(buf, format="PNG")
    return buf.getvalue()


class ZeroTrustAuditRegressionAndSecurityTests(TestCase):
    """Comprehensive regression tests for every bug fixed in the Zero-Trust audit."""

    @classmethod
    def setUpTestData(cls) -> None:
        settings_obj = PlatformSettings.load()
        settings_obj.commission_percent = Decimal("15.00")
        settings_obj.courier_cash_limit = Decimal("500.00")
        settings_obj.save()

        cls.admin = User.objects.create_superuser(
            email="zt.admin@example.com",
            password="AdminPassword123!",
            full_name="Адмін ZeroTrust",
            phone="+380670010001",
        )
        cls.category = VenueCategory.objects.create(
            name="Піца ZT",
            slug="pizza-zt",
            sort_order=1,
            is_active=True,
        )

        # Partner A & Venue A (24/7)
        cls.partner_a = register_partner(
            email="zt.partner.a@example.com",
            password="PartnerPassword123!",
            full_name="Партнер А",
            phone="+380670010002",
        )
        cls.partner_a = verify_user(cls.partner_a, actor=cls.admin)
        cls.venue_a = create_venue_for_partner(
            cls.partner_a,
            {
                "category": cls.category,
                "name": "Піца Альфа ZT",
                "phone": "+380670010002",
                "address_text": "м. Київ, вул. Хрещатик, 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
                "default_prep_minutes": 40,
            },
        )
        update_working_hours(
            cls.venue_a,
            actor=cls.partner_a,
            schedule_entries=[
                {"weekday": d, "mode": WorkingHoursMode.ALL_DAY, "opens_at": None, "closes_at": None}
                for d in Weekday.values
            ],
        )
        cls.sec_a = create_menu_section(cls.venue_a, actor=cls.partner_a, name="Піца", sort_order=1)
        cls.item_a1 = create_menu_item(
            cls.sec_a, actor=cls.partner_a, name="Маргарита A", price=Decimal("200.00"), sort_order=1
        )
        cls.item_a2 = create_menu_item(
            cls.sec_a, actor=cls.partner_a, name="Пепероні A", price=Decimal("250.00"), sort_order=2
        )
        cls.grp_a = create_modifier_group(
            cls.item_a1,
            actor=cls.partner_a,
            name="Добавки A",
            selection_type=ModifierSelectionType.MULTIPLE,
            is_required=False,
            sort_order=1,
        )
        cls.mod_a1 = create_modifier(
            cls.grp_a, actor=cls.partner_a, name="Сир A", price_delta=Decimal("30.00"), sort_order=1
        )
        cls.mod_a2 = create_modifier(
            cls.grp_a, actor=cls.partner_a, name="Оливки A", price_delta=Decimal("20.00"), sort_order=2
        )

        # Partner B & Venue B (24/7)
        cls.partner_b = register_partner(
            email="zt.partner.b@example.com",
            password="PartnerPassword123!",
            full_name="Партнер Б",
            phone="+380670010003",
        )
        cls.partner_b = verify_user(cls.partner_b, actor=cls.admin)
        cls.venue_b = create_venue_for_partner(
            cls.partner_b,
            {
                "category": cls.category,
                "name": "Бургери Бета ZT",
                "phone": "+380670010003",
                "address_text": "м. Київ, вул. Сагайдачного, 15",
                "latitude": Decimal("50.462000"),
                "longitude": Decimal("30.519000"),
            },
        )
        update_working_hours(
            cls.venue_b,
            actor=cls.partner_b,
            schedule_entries=[
                {"weekday": d, "mode": WorkingHoursMode.ALL_DAY, "opens_at": None, "closes_at": None}
                for d in Weekday.values
            ],
        )
        cls.sec_b = create_menu_section(cls.venue_b, actor=cls.partner_b, name="Бургери", sort_order=1)
        cls.item_b1 = create_menu_item(
            cls.sec_b, actor=cls.partner_b, name="Чізбургер B", price=Decimal("190.00"), sort_order=1
        )
        cls.item_b2 = create_menu_item(
            cls.sec_b, actor=cls.partner_b, name="Даблбургер B", price=Decimal("260.00"), sort_order=2
        )

        # Unverified partner & unverified courier
        cls.partner_unv = register_partner(
            email="zt.partner.unv@example.com",
            password="PartnerPassword123!",
            full_name="Партнер Невериф",
            phone="+380670010004",
            venue_data={
                "category": cls.category,
                "name": "Новий Заклад Невериф",
                "phone": "+380670010004",
                "address_text": "м. Київ, вул. Басейна, 1",
                "latitude": Decimal("50.442000"),
                "longitude": Decimal("30.521000"),
            },
        )
        cls.venue_unv = Venue.objects.get(owner=cls.partner_unv)

        cls.courier_a = register_courier(
            email="zt.courier.a@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр А",
            phone="+380930010005",
            transport_type=CourierTransportType.BICYCLE,
        )
        cls.courier_a = verify_user(cls.courier_a, actor=cls.admin)
        cls.courier_a_profile = CourierProfile.objects.get(user=cls.courier_a)

        cls.courier_b = register_courier(
            email="zt.courier.b@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр Б",
            phone="+380930010006",
            transport_type=CourierTransportType.SCOOTER,
        )
        cls.courier_b = verify_user(cls.courier_b, actor=cls.admin)
        cls.courier_b_profile = CourierProfile.objects.get(user=cls.courier_b)

        cls.courier_unv = register_courier(
            email="zt.courier.unv@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр Невериф",
            phone="+380930010007",
            transport_type=CourierTransportType.FOOT,
        )

        cls.client_a = register_client(
            email="zt.client.a@example.com",
            password="ClientPassword123!",
            full_name="Клієнт А",
            phone="+380500010008",
        )
        update_client_delivery_address(
            cls.client_a,
            delivery_lat=Decimal("50.452000"),
            delivery_lng=Decimal("30.520000"),
            delivery_address_text="м. Київ, вул. Прорізна, 5",
        )

        cls.client_b = register_client(
            email="zt.client.b@example.com",
            password="ClientPassword123!",
            full_name="Клієнт Б",
            phone="+380500010009",
        )
        update_client_delivery_address(
            cls.client_b,
            delivery_lat=Decimal("50.453000"),
            delivery_lng=Decimal("30.518000"),
            delivery_address_text="м. Київ, вул. Рейтарська, 9",
        )

    def _create_order(
        self,
        *,
        client: User | None = None,
        item: MenuItem | None = None,
        qty: int = 1,
        payment_method: str = PaymentMethod.CARD,
    ) -> Order:
        import uuid

        c = client or self.client_a
        mi = item or self.item_a1
        add_to_cart(c, menu_item_id=mi.pk, modifier_ids=[], quantity=qty, replace_venue=True)
        order, _ = create_order_from_cart(
            c,
            checkout_token=uuid.uuid4(),
            payment_method=payment_method,
            address_lat=Decimal("50.452000"),
            address_lng=Decimal("30.520000"),
            address_text="м. Київ, вул. Прорізна, 5",
            contact_phone=c.phone or "+380500010008",
        )
        return order

    # ------------------------------------------------------------------
    # 1. Regression: All 8 Admin quick_* endpoints forbid GET mutations & enforce CSRF on POST
    # ------------------------------------------------------------------

    def test_admin_quick_actions_require_post_and_csrf_never_mutate_on_get(self) -> None:
        # Prepare a delivered order so venue_a has balance for a pending FinanceRequest
        order = self._create_order(payment_method=PaymentMethod.CARD, qty=2)
        confirm_order(order.pk, self.partner_a)
        mark_order_ready(order.pk, self.partner_a)
        set_courier_online_status(self.courier_a, True)
        accept_order(order.pk, self.courier_a)
        pickup_order(order.pk, self.courier_a)
        order.refresh_from_db()
        deliver_order(order.pk, self.courier_a, cash_received=False, delivery_pin=order.delivery_pin)

        fin_req = create_partner_payout_request(
            self.partner_a,
            amount=Decimal("100.00"),
            payment_details="UA11223344556677889900",
        )
        ledger_before = LedgerEntry.objects.count()

        # Prepare an in_delivery order with pin attempts + open ticket
        active_order = self._create_order(payment_method=PaymentMethod.CASH, qty=1)
        confirm_order(active_order.pk, self.partner_a)
        mark_order_ready(active_order.pk, self.partner_a)
        accept_order(active_order.pk, self.courier_a)
        pickup_order(active_order.pk, self.courier_a)
        Order.objects.filter(pk=active_order.pk).update(delivery_pin_attempts=2)

        ticket = create_support_ticket(
            self.client_a,
            category=TicketCategory.ORDER_STUCK,
            subject="Довго чекаю",
            message="Перевірка GET vs POST",
            order_id=active_order.pk,
        )

        # Fresh unverified partner & courier for verify/toggle checks
        unv_user = register_client(
            email="zt.toggle.target@example.com",
            password="ClientPassword123!",
            full_name="Ціль Тогл",
            phone="+380500019999",
        )

        admin_http = Client(enforce_csrf_checks=True)
        admin_http.force_login(self.admin)

        # (a) FinanceRequest quick_approve: GET must NOT create LedgerEntry; POST without CSRF -> 403; POST with CSRF -> 302 + LedgerEntry
        url_approve = reverse("admin:finance_financerequest_quick_approve", args=[fin_req.pk])
        r_get = admin_http.get(url_approve)
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(LedgerEntry.objects.count(), ledger_before)
        fin_req.refresh_from_db()
        self.assertEqual(fin_req.request_status, FinanceRequestStatus.PENDING)

        r_no_csrf = admin_http.post(url_approve)
        self.assertEqual(r_no_csrf.status_code, 403)
        self.assertEqual(LedgerEntry.objects.count(), ledger_before)

        csrf = admin_http.cookies["csrftoken"].value
        r_post = admin_http.post(url_approve, data={"csrfmiddlewaretoken": csrf})
        self.assertEqual(r_post.status_code, 302)
        fin_req.refresh_from_db()
        self.assertEqual(fin_req.request_status, FinanceRequestStatus.APPROVED)
        self.assertEqual(LedgerEntry.objects.count(), ledger_before + 1)

        # (b) User quick_toggle_active: GET -> 200 (no mutation), POST w/o CSRF -> 403, POST w/ CSRF -> 302
        url_toggle = reverse("admin:accounts_user_quick_toggle_active", args=[unv_user.pk])
        self.assertEqual(admin_http.get(url_toggle).status_code, 200)
        unv_user.refresh_from_db()
        self.assertTrue(unv_user.is_active)
        self.assertEqual(admin_http.post(url_toggle).status_code, 403)
        csrf = admin_http.cookies["csrftoken"].value
        self.assertEqual(admin_http.post(url_toggle, data={"csrfmiddlewaretoken": csrf}).status_code, 302)
        unv_user.refresh_from_db()
        self.assertFalse(unv_user.is_active)

        # (c) Courier quick_verify: GET -> 200 (no mutation), POST w/ CSRF -> 302
        url_c_ver = reverse("admin:accounts_courierprofile_quick_verify", args=[self.courier_unv.courier_profile.pk])
        self.assertEqual(admin_http.get(url_c_ver).status_code, 200)
        self.courier_unv.refresh_from_db()
        self.assertFalse(self.courier_unv.is_verified)
        csrf = admin_http.cookies["csrftoken"].value
        self.assertEqual(admin_http.post(url_c_ver, data={"csrfmiddlewaretoken": csrf}).status_code, 302)
        self.courier_unv.refresh_from_db()
        self.assertTrue(self.courier_unv.is_verified)

        # (d) Venue quick_verify_owner & quick_toggle_active: GET -> 200 (no mutation), POST w/ CSRF -> 302
        url_v_ver = reverse("admin:catalog_venue_quick_verify_owner", args=[self.venue_unv.pk])
        self.assertEqual(admin_http.get(url_v_ver).status_code, 200)
        self.partner_unv.refresh_from_db()
        self.assertFalse(self.partner_unv.is_verified)
        csrf = admin_http.cookies["csrftoken"].value
        self.assertEqual(admin_http.post(url_v_ver, data={"csrfmiddlewaretoken": csrf}).status_code, 302)
        self.partner_unv.refresh_from_db()
        self.assertTrue(self.partner_unv.is_verified)

        # (e) SupportTicket quick_take: GET -> 200 (no mutation), POST w/ CSRF -> 302
        url_take = reverse("admin:core_supportticket_quick_take", args=[ticket.pk])
        self.assertEqual(admin_http.get(url_take).status_code, 200)
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_status, TicketStatus.OPEN)
        csrf = admin_http.cookies["csrftoken"].value
        self.assertEqual(admin_http.post(url_take, data={"csrfmiddlewaretoken": csrf}).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_status, TicketStatus.IN_PROGRESS)

        # (f) Order quick_reset_pin: GET -> 200 (no mutation), POST w/ CSRF -> 302
        url_pin = reverse("admin:orders_order_reset_pin", args=[active_order.pk])
        self.assertEqual(admin_http.get(url_pin).status_code, 200)
        active_order.refresh_from_db()
        self.assertEqual(active_order.delivery_pin_attempts, 2)
        csrf = admin_http.cookies["csrftoken"].value
        self.assertEqual(admin_http.post(url_pin, data={"csrfmiddlewaretoken": csrf}).status_code, 302)
        active_order.refresh_from_db()
        self.assertEqual(active_order.delivery_pin_attempts, 0)

    # ------------------------------------------------------------------
    # 2. Regression: AdminUserChangeForm allows saving edits on existing Admin user
    # ------------------------------------------------------------------

    def test_admin_can_save_changes_to_existing_admin_user(self) -> None:
        admin_http = Client()
        admin_http.force_login(self.admin)
        change_url = reverse("admin:accounts_user_change", args=[self.admin.pk])
        resp = admin_http.post(
            change_url,
            data={
                "email": self.admin.email,
                "full_name": "Адмін Оновлений",
                "phone": "+380670010001",
                "is_staff": "on",
                "is_superuser": "on",
            },
        )
        self.assertEqual(resp.status_code, 302, "Saving existing admin user failed validation!")
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.full_name, "Адмін Оновлений")

    # ------------------------------------------------------------------
    # 3. Regression: Admin forms validate DB CHECKs & A10 / cart resync (no HTTP 500)
    # ------------------------------------------------------------------

    def test_admin_forms_reject_invalid_values_cleanly_without_integrity_error_500(self) -> None:
        admin_http = Client()
        admin_http.force_login(self.admin)

        # PlatformSettings out-of-range commission & negative fee -> 200 form error (not 500)
        ps = PlatformSettings.load()
        r_ps = admin_http.post(
            reverse("admin:core_platformsettings_change", args=[ps.pk]),
            data={
                "commission_percent": "150.00",
                "delivery_base_fee": "-10.00",
                "delivery_fee_per_km": "10.00",
                "default_min_order_amount": "0.00",
                "max_delivery_distance_km": "0.00",
                "partner_confirm_timeout_min": "0",
                "courier_search_timeout_min": "30",
                "courier_requeue_grace_min": "10",
                "courier_pickup_sla_min": "25",
                "delivery_sla_min": "45",
                "courier_cash_limit": "2000.00",
            },
        )
        self.assertEqual(r_ps.status_code, 200)
        self.assertContains(r_ps, "Комісія платформи має бути в межах")

        # ClientProfile unpaired coordinates -> 200 form error (not 500)
        cp = ClientProfile.objects.get(user=self.client_a)
        r_cp = admin_http.post(
            reverse("admin:accounts_clientprofile_change", args=[cp.pk]),
            data={
                "user": str(self.client_a.pk),
                "delivery_address_text": "Київ",
                "delivery_lat": "50.450000",
                "delivery_lng": "",
            },
        )
        self.assertEqual(r_cp.status_code, 200)
        self.assertContains(r_cp, "повинні бути вказані разом")

        # MenuItem negative price & Modifier negative price_delta -> 200 form error (not 500)
        r_mi = admin_http.post(
            reverse("admin:catalog_menuitem_change", args=[self.item_a1.pk]),
            data={
                "section": str(self.sec_a.pk),
                "name": self.item_a1.name,
                "price": "-5.00",
                "sort_order": "1",
                "is_available": "on",
            },
        )
        self.assertEqual(r_mi.status_code, 200)
        self.assertContains(r_mi, "не може бути від")

        r_mod = admin_http.post(
            reverse("admin:catalog_modifier_change", args=[self.mod_a1.pk]),
            data={
                "group": str(self.grp_a.pk),
                "name": self.mod_a1.name,
                "price_delta": "-2.00",
                "sort_order": "1",
                "is_available": "on",
            },
        )
        self.assertEqual(r_mod.status_code, 200)
        self.assertContains(r_mod, "не може бути від")

        # VenueAdmin A10 guard: changing coordinates while active order exists -> blocked cleanly!
        _active_order = self._create_order(payment_method=PaymentMethod.CARD)
        wh_mgmt = {
            "working_hours-TOTAL_FORMS": "0",
            "working_hours-INITIAL_FORMS": "0",
            "working_hours-MIN_NUM_FORMS": "0",
            "working_hours-MAX_NUM_FORMS": "7",
            "menu_sections-TOTAL_FORMS": "0",
            "menu_sections-INITIAL_FORMS": "0",
            "menu_sections-MIN_NUM_FORMS": "0",
            "menu_sections-MAX_NUM_FORMS": "1000",
        }
        r_venue_coords = admin_http.post(
            reverse("admin:catalog_venue_change", args=[self.venue_a.pk]),
            data={
                **wh_mgmt,
                "name": self.venue_a.name,
                "category": str(self.category.pk),
                "owner": str(self.partner_a.pk),
                "phone": self.venue_a.phone,
                "description": "",
                "is_accepting_orders": "on",
                "commission_percent_override": "",
                "min_order_amount": "",
                "default_prep_minutes": "40",
                "payout_details": "",
                "address_text": self.venue_a.address_text,
                "latitude": "50.499999",
                "longitude": "30.599999",
            },
        )
        self.assertEqual(r_venue_coords.status_code, 200)
        self.assertContains(r_venue_coords, "поки є активні замовлення")
        self.venue_a.refresh_from_db()
        self.assertEqual(self.venue_a.latitude, Decimal("50.450100"))

        # ModifierAdmin deletion resyncs CartItem.configuration_key via service layer!
        add_to_cart(self.client_b, menu_item_id=self.item_a1.pk, modifier_ids=[], quantity=1, replace_venue=True)
        add_to_cart(self.client_b, menu_item_id=self.item_a1.pk, modifier_ids=[self.mod_a2.pk], quantity=2)
        self.assertEqual(CartItem.objects.filter(cart__client=self.client_b).count(), 2)
        r_del = admin_http.post(
            reverse("admin:catalog_modifier_delete", args=[self.mod_a2.pk]),
            data={"post": "yes"},
        )
        self.assertEqual(r_del.status_code, 302)
        self.assertFalse(Modifier.objects.filter(pk=self.mod_a2.pk).exists())
        # The two cart lines should have cleanly merged into one line with quantity=3 and key=""!
        remaining = list(CartItem.objects.filter(cart__client=self.client_b))
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].quantity, 3)
        self.assertEqual(remaining[0].configuration_key, "")

    # ------------------------------------------------------------------
    # 4. Regression: order_reorder_view IDOR returns 403/404 directly
    # ------------------------------------------------------------------

    def test_reorder_foreign_order_returns_403_and_missing_returns_404(self) -> None:
        order_a = self._create_order(client=self.client_a)
        c_b_http = Client()
        c_b_http.force_login(self.client_b)

        r_foreign = c_b_http.post(reverse("orders:reorder", args=[order_a.pk]))
        self.assertEqual(r_foreign.status_code, 403)

        r_missing = c_b_http.post(reverse("orders:reorder", args=[99999999]))
        self.assertEqual(r_missing.status_code, 404)

    # ------------------------------------------------------------------
    # 5. Regression: guest cart merge replaces old venue even when guest item #0 is skipped
    # ------------------------------------------------------------------

    def test_guest_cart_merge_replaces_old_venue_when_first_guest_item_unavailable(self) -> None:
        # User has existing cart from Venue A
        add_to_cart(self.client_a, menu_item_id=self.item_a1.pk, modifier_ids=[], quantity=1, replace_venue=True)

        # Guest adds 2 items from Venue B, then item #0 goes into stop-list before login
        guest_http = Client()
        session = guest_http.session
        add_to_guest_cart(session, menu_item_id=self.item_b1.pk, quantity=1)
        add_to_guest_cart(session, menu_item_id=self.item_b2.pk, quantity=2)
        toggle_item_availability(self.item_b1, actor=self.partner_b, is_available=False)

        merged = merge_guest_cart_into_user_cart(session, self.client_a)
        self.assertEqual(merged, 1)
        cart_items = list(CartItem.objects.filter(cart__client=self.client_a))
        self.assertEqual(len(cart_items), 1)
        self.assertEqual(cart_items[0].menu_item_id, self.item_b2.pk)
        self.assertEqual(cart_items[0].quantity, 2)

        # Restore availability
        toggle_item_availability(self.item_b1, actor=self.partner_b, is_available=True)

    # ------------------------------------------------------------------
    # 6. Regression: SupportTicket role-category RBAC & debt/order mismatch
    # ------------------------------------------------------------------

    def test_support_ticket_enforces_role_categories_and_debt_order_consistency(self) -> None:
        # Client cannot forge urgent COURIER_EMERGENCY ticket
        with self.assertRaises(DomainError) as ctx:
            create_support_ticket(
                self.client_a,
                category=TicketCategory.COURIER_EMERGENCY,
                subject="Фейкова тривога",
                message="Спроба клієнта",
            )
        self.assertEqual(ctx.exception.http_status, 403)

        # Partner cannot submit DEBT_DISPUTE
        with self.assertRaises(DomainError) as ctx2:
            create_support_ticket(
                self.partner_a,
                category=TicketCategory.DEBT_DISPUTE,
                subject="Фейковий борг",
                message="Спроба партнера",
            )
        self.assertEqual(ctx2.exception.http_status, 403)

        # Mismatched order_id and debt_id rejected cleanly
        o1 = self._create_order(client=self.client_b, payment_method=PaymentMethod.CASH)
        o2 = self._create_order(client=self.client_b, payment_method=PaymentMethod.CARD)
        confirm_order(o1.pk, self.partner_a)
        mark_order_ready(o1.pk, self.partner_a)
        set_courier_online_status(self.courier_b, True)
        accept_order(o1.pk, self.courier_b)
        pickup_order(o1.pk, self.courier_b)
        fail_delivery(o1.pk, self.courier_b, reason_code=ReasonCode.CLIENT_REFUSED)
        debt = ClientDebt.objects.get(order=o1)

        with self.assertRaises(ValidationFailed):
            create_support_ticket(
                self.client_b,
                category=TicketCategory.DEBT_DISPUTE,
                subject="Невідповідні ID",
                message="Спроба прив'язати інше замовлення",
                order_id=o2.pk,
                debt_id=debt.pk,
            )

    # ------------------------------------------------------------------
    # 7. Regression: Review moderation strict admin check, whitespace retained, prep_minutes preserved
    # ------------------------------------------------------------------

    def test_minor_defense_in_depth_regressions(self) -> None:
        # (a) set_review_visibility rejects non-staff user and non-admin staff
        order = self._create_order(client=self.client_a, payment_method=PaymentMethod.CASH, qty=1)
        confirm_order(order.pk, self.partner_a)
        mark_order_ready(order.pk, self.partner_a)
        set_courier_online_status(self.courier_a, True)
        accept_order(order.pk, self.courier_a)
        pickup_order(order.pk, self.courier_a)
        order.refresh_from_db()
        deliver_order(order.pk, self.courier_a, cash_received=True, delivery_pin=order.delivery_pin)

        review = submit_venue_review(order.pk, self.client_a, rating=5, comment="Смачно!")
        with self.assertRaises(DomainError) as ctx:
            set_review_visibility(review, self.client_a, is_visible=False)
        self.assertEqual(ctx.exception.http_status, 403)
        # Admin succeeds
        set_review_visibility(review, self.admin, is_visible=False)
        review.refresh_from_db()
        self.assertFalse(review.is_visible)

        # (b) CourierProfileAdmin.quick_cash_view handles whitespace-only retained as 0.00
        cash = get_courier_cash_on_hand(self.courier_a_profile)
        self.assertGreater(cash, Decimal("0.00"))
        admin_http = Client()
        admin_http.force_login(self.admin)
        r_cash = admin_http.post(
            reverse("admin:accounts_courierprofile_quick_cash", args=[self.courier_a_profile.pk]),
            data={"counted": f"{cash:.2f}", "retained": "   ", "memo": "Тест пробілів"},
        )
        self.assertEqual(r_cash.status_code, 302)
        self.assertEqual(get_courier_cash_on_hand(self.courier_a_profile), Decimal("0.00"))

        # (c) partner_profile_view preserves existing default_prep_minutes (40) when blank
        p_http = Client()
        p_http.force_login(self.partner_a)
        r_prof = p_http.post(
            reverse("catalog:partner_profile"),
            data={
                "name": self.venue_a.name,
                "category": str(self.category.pk),
                "phone": self.venue_a.phone,
                "description": "Оновлений опис",
                "address_text": self.venue_a.address_text,
                "latitude": f"{self.venue_a.latitude}",
                "longitude": f"{self.venue_a.longitude}",
                "min_order_amount": "",
                "default_prep_minutes": "",
                "payout_details": "UA1234567890",
            },
        )
        self.assertEqual(r_prof.status_code, 302)
        self.venue_a.refresh_from_db()
        self.assertEqual(self.venue_a.default_prep_minutes, 40)

    # ------------------------------------------------------------------
    # 8. Comprehensive RBAC, IDOR, Unverified, Deactivated & Upload Matrix
    # ------------------------------------------------------------------

    def test_full_rbac_idor_unverified_deactivated_and_upload_security_matrix(self) -> None:
        # Anonymous blocked from protected endpoints
        anon = Client()
        protected_urls = [
            reverse("accounts:client_profile"),
            reverse("accounts:courier_profile"),
            reverse("accounts:password_change"),
            reverse("orders:checkout"),
            reverse("orders:history"),
            reverse("orders:partner_dashboard"),
            reverse("orders:partner_history"),
            reverse("catalog:partner_profile"),
            reverse("catalog:partner_menu"),
            reverse("catalog:partner_schedule"),
            reverse("courier:queue"),
            reverse("courier:active_order"),
            reverse("courier:history"),
            reverse("finance:partner_summary"),
            reverse("finance:courier_summary"),
            reverse("core:support_list"),
            "/admin/finance/summary/",
        ]
        for url in protected_urls:
            resp = anon.get(url)
            self.assertEqual(resp.status_code, 302, f"Anon was not redirected on {url}")

        # Unverified partner & courier redirected to pending_verification
        unv_p_http = Client()
        unv_p_http.force_login(self.partner_unv)
        for url in (
            reverse("orders:partner_dashboard"),
            reverse("catalog:partner_menu"),
            reverse("finance:partner_summary"),
        ):
            r = unv_p_http.get(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn("pending-verification", r.headers["Location"])

        unv_c_http = Client()
        unv_c_http.force_login(self.courier_unv)
        for url in (
            reverse("courier:queue"),
            reverse("courier:active_order"),
            reverse("finance:courier_summary"),
        ):
            r = unv_c_http.get(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn("pending-verification", r.headers["Location"])

        # Cross-role isolation
        c_http = Client()
        c_http.force_login(self.client_a)
        for url in (
            reverse("orders:partner_dashboard"),
            reverse("courier:queue"),
            reverse("finance:partner_summary"),
            reverse("finance:courier_summary"),
            "/admin/finance/summary/",
        ):
            r = c_http.get(url)
            self.assertIn(r.status_code, (302, 403), f"Client accessed forbidden URL {url}")

        # Avatar upload validation: invalid non-image rejected, valid PNG accepted
        bad_file = SimpleUploadedFile("fake.png", b"not-an-image-bytes", content_type="image/png")
        r_bad_avatar = c_http.post(
            reverse("accounts:client_profile"),
            data={"full_name": "Клієнт А", "phone": "+380500010008", "avatar": bad_file},
        )
        self.assertEqual(r_bad_avatar.status_code, 200)
        self.assertFalse(self.client_a.avatar)

        good_file = SimpleUploadedFile("avatar.png", _make_png_bytes(), content_type="image/png")
        r_good_avatar = c_http.post(
            reverse("accounts:client_profile"),
            data={"full_name": "Клієнт А Оновлено", "phone": "+380500010008", "avatar": good_file},
        )
        self.assertEqual(r_good_avatar.status_code, 302)
        self.client_a.refresh_from_db()
        self.assertTrue(bool(self.client_a.avatar))
        # Clean up uploaded test file
        if self.client_a.avatar:
            self.client_a.avatar.delete(save=True)

        # Deactivated user cannot access protected views (redirected by Django auth middleware)
        temp_client = register_client(
            email="zt.deact@example.com",
            password="ClientPassword123!",
            full_name="Деактивований",
            phone="+380500018888",
        )
        d_http = Client()
        d_http.force_login(temp_client)
        set_user_active(temp_client, is_active=False, actor=self.admin)
        self.assertEqual(d_http.get(reverse("accounts:client_profile")).status_code, 302)

        # Client password change via HTTP
        r_pw_get = c_http.get(reverse("accounts:password_change"))
        self.assertEqual(r_pw_get.status_code, 200)
        r_pw_post = c_http.post(
            reverse("accounts:password_change"),
            data={
                "old_password": "ClientPassword123!",
                "new_password1": "NewClientPass456!",
                "new_password2": "NewClientPass456!",
            },
        )
        self.assertEqual(r_pw_post.status_code, 302)
        self.client_a.refresh_from_db()
        self.assertTrue(self.client_a.check_password("NewClientPass456!"))
        # Restore original password for other tests
        self.client_a.set_password("ClientPassword123!")
        self.client_a.save(update_fields=["password"])

    # ------------------------------------------------------------------
    # 9. Pre-Freeze Regressions: Reverse Proxy, Error 500 DB-Free Render,
    #    NUMERIC(10,2) Overflow Guards, Summary Single-Day, IDOR & Admin Guards
    # ------------------------------------------------------------------

    def test_pre_freeze_proxy_error500_numeric_bounds_summary_and_admin_guards(self) -> None:
        import os
        from unittest.mock import patch

        from django.core.exceptions import ImproperlyConfigured, PermissionDenied
        from django.db import DatabaseError
        from django.test import RequestFactory, override_settings

        from accounts.admin import CourierProfileAdminForm
        from accounts.forms import AdminUserChangeForm, AdminUserCreationForm
        from accounts.views import password_change_view, pending_verification_view
        from catalog.admin import VenueAdminForm
        from core.money import MAX_MONEY_AMOUNT, q2
        from core.timeutils import kyiv_now
        from core.views import error_403, error_404, error_500, support_tickets_view
        from orders.views import cart_detail_view
        from smartdelivery.settings import _parse_proxy_ssl_header

        # (1) Reverse proxy SSL header parser & HTTPS CSRF_TRUSTED_ORIGINS check
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SECURE_PROXY_SSL_HEADER", None)
            self.assertEqual(_parse_proxy_ssl_header(), ("HTTP_X_FORWARDED_PROTO", "https"))
        with patch.dict(os.environ, {"SECURE_PROXY_SSL_HEADER": "False"}):
            self.assertIsNone(_parse_proxy_ssl_header())
        with patch.dict(os.environ, {"SECURE_PROXY_SSL_HEADER": "HTTP_X_ARR_SSL,true"}):
            self.assertEqual(_parse_proxy_ssl_header(), ("HTTP_X_ARR_SSL", "true"))
        with patch.dict(os.environ, {"SECURE_PROXY_SSL_HEADER": "BROKEN_HEADER_ONLY"}):
            with self.assertRaises(ImproperlyConfigured):
                _parse_proxy_ssl_header()

        with override_settings(
            DEBUG=False,
            ALLOWED_HOSTS=["delivery.azure.example", "testserver"],
            CSRF_TRUSTED_ORIGINS=["https://delivery.azure.example"],
            SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
        ):
            https_client = Client(enforce_csrf_checks=True)
            r_login_get = https_client.get(
                reverse("accounts:login"),
                HTTP_HOST="delivery.azure.example",
                HTTP_X_FORWARDED_PROTO="https",
            )
            self.assertEqual(r_login_get.status_code, 200)
            csrf_tok = https_client.cookies["csrftoken"].value
            r_login_post = https_client.post(
                reverse("accounts:login"),
                data={
                    "csrfmiddlewaretoken": csrf_tok,
                    "email": self.client_a.email,
                    "password": "ClientPassword123!",
                },
                HTTP_HOST="delivery.azure.example",
                HTTP_ORIGIN="https://delivery.azure.example",
                HTTP_X_FORWARDED_PROTO="https",
            )
            self.assertEqual(r_login_post.status_code, 302)

        # (2) error_500 renders without DB context processors; 403/404 survive DatabaseError
        rf = RequestFactory()
        req = rf.get("/boom/")
        req.user = self.client_a
        with patch.object(
            SupportTicket.objects,
            "filter",
            side_effect=DatabaseError("simulated aborted transaction"),
        ):
            r500 = error_500(req)
            self.assertEqual(r500.status_code, 500)
            self.assertIn("500", r500.content.decode("utf-8"))

            r403 = error_403(req)
            self.assertEqual(r403.status_code, 403)

            r404 = error_404(req)
            self.assertEqual(r404.status_code, 404)

        # (3) q2() & NUMERIC(10,2) overflow / huge / malformed inputs never cause 500
        with self.assertRaises(ValueError):
            q2("1e30")
        self.assertEqual(q2(MAX_MONEY_AMOUNT), Decimal("99999999.99"))

        with self.assertRaises(ValidationFailed):
            create_menu_item(
                self.sec_a,
                actor=self.partner_a,
                name="Занадто дорого",
                price=Decimal("999999999.99"),
            )
        with self.assertRaises(ValidationFailed):
            create_menu_item(
                self.sec_a,
                actor=self.partner_a,
                name="Астрономічно",
                price="1e35",
            )

        add_to_cart(self.client_a, menu_item_id=self.item_a1.pk, modifier_ids=[], quantity=1, replace_venue=True)
        import uuid

        with self.assertRaises(ValidationFailed):
            create_order_from_cart(
                self.client_a,
                checkout_token=uuid.uuid4(),
                payment_method=PaymentMethod.CASH,
                address_lat=Decimal("50.452000"),
                address_lng=Decimal("30.520000"),
                address_text="м. Київ, вул. Прорізна, 5",
                contact_phone="+380500010008",
                cash_change_from="999999999.99",
            )

        admin_http = Client()
        admin_http.force_login(self.admin)
        for bad_val in ("", "-25.00", "abc", "1e35", "999999999.99"):
            r_vp = admin_http.post(
                reverse("admin:catalog_venue_changelist"),
                data={
                    "action": "action_record_partner_payout",
                    "_selected_action": [str(self.venue_a.pk)],
                    "apply": "1",
                    "amount": bad_val,
                    "memo": "Тест меж",
                },
            )
            self.assertEqual(r_vp.status_code, 200, f"Partner payout 500 on {bad_val!r}")

            r_cp = admin_http.post(
                reverse("admin:accounts_courierprofile_changelist"),
                data={
                    "action": "action_record_courier_payout",
                    "_selected_action": [str(self.courier_a_profile.pk)],
                    "apply": "1",
                    "amount": bad_val,
                    "memo": "Тест меж",
                },
            )
            self.assertEqual(r_cp.status_code, 200, f"Courier payout 500 on {bad_val!r}")

            r_ch = admin_http.post(
                reverse("admin:accounts_courierprofile_changelist"),
                data={
                    "action": "action_accept_cash_with_netting",
                    "_selected_action": [str(self.courier_a_profile.pk)],
                    "apply": "1",
                    "counted": bad_val,
                    "retained": "0.00",
                    "memo": "Тест меж",
                },
            )
            self.assertEqual(r_ch.status_code, 200, f"Cash handover 500 on {bad_val!r}")

        p_http = Client()
        p_http.force_login(self.partner_a)
        for bad_val in ("1e35", "999999999.99"):
            r_preq = p_http.post(
                reverse("finance:partner_request_payout"),
                data={"amount": bad_val, "payment_details": "UA1111111111111111"},
            )
            self.assertEqual(r_preq.status_code, 302)

        k_http = Client()
        k_http.force_login(self.courier_a)
        for bad_val in ("1e35", "999999999.99"):
            r_kreq = k_http.post(
                reverse("finance:courier_request_finance"),
                data={"request_type": "cash_handover", "amount": bad_val},
            )
            self.assertEqual(r_kreq.status_code, 302)

        # (4) /admin/finance/summary/ single-day and date-range filter
        delivered = self._create_order(client=self.client_a, payment_method=PaymentMethod.CARD)
        confirm_order(delivered.pk, self.partner_a)
        mark_order_ready(delivered.pk, self.partner_a)
        set_courier_online_status(self.courier_a, True)
        accept_order(delivered.pk, self.courier_a)
        pickup_order(delivered.pk, self.courier_a)
        delivered.refresh_from_db()
        deliver_order(delivered.pk, self.courier_a, delivery_pin=delivered.delivery_pin)

        today_iso = kyiv_now().date().isoformat()
        r_sum_today = admin_http.get(
            f"/admin/finance/summary/?date_from={today_iso}&date_to={today_iso}"
        )
        self.assertEqual(r_sum_today.status_code, 200)
        self.assertGreaterEqual(r_sum_today.context["summary"]["settlements_count"], 1)
        self.assertGreaterEqual(
            r_sum_today.context["summary"]["orders_by_status"][OrderStatus.DELIVERED], 1
        )

        r_sum_past = admin_http.get(
            "/admin/finance/summary/?date_from=2020-01-01&date_to=2020-01-01"
        )
        self.assertEqual(r_sum_past.status_code, 200)
        self.assertEqual(r_sum_past.context["summary"]["settlements_count"], 0)
        self.assertEqual(
            r_sum_past.context["summary"]["orders_by_status"][OrderStatus.DELIVERED], 0
        )

        # (5) order_feedback_view enforces 403/404 BEFORE verdict validation redirect
        cb_http = Client()
        cb_http.force_login(self.client_b)
        self.assertEqual(
            cb_http.post(
                reverse("orders:submit_feedback", args=[delivered.pk]),
                data={"verdict": "invalid_verdict"},
            ).status_code,
            403,
        )
        self.assertEqual(
            cb_http.post(
                reverse("orders:submit_feedback", args=[99999999]),
                data={"verdict": "invalid_verdict"},
            ).status_code,
            404,
        )

        # (6) Inactive user attached to request raises PermissionDenied (403)
        inactive_user = register_client(
            email="zt.inact.guard@example.com",
            password="ClientPassword123!",
            full_name="Неактивний Клієнт",
            phone="+380500017777",
        )
        inactive_user = set_user_active(inactive_user, is_active=False, actor=self.admin)
        self.assertFalse(inactive_user.is_active)
        inact_req = rf.get("/cart/")
        inact_req.user = inactive_user
        for view_fn in (
            cart_detail_view,
            pending_verification_view,
            password_change_view,
            support_tickets_view,
        ):
            with self.assertRaises(PermissionDenied):
                view_fn(inact_req)

        # (7) Admin role/superuser/owner/profile guards prevent DB IntegrityError
        bad_su_form = AdminUserChangeForm(
            data={
                "email": self.client_a.email,
                "full_name": self.client_a.full_name,
                "phone": self.client_a.phone,
                "role": UserRole.CLIENT,
                "is_active": True,
                "is_staff": False,
                "is_superuser": True,
            },
            instance=self.client_a,
        )
        self.assertFalse(bad_su_form.is_valid())
        self.assertIn("is_superuser", bad_su_form.errors)

        bad_courier_add = AdminUserCreationForm(
            data={
                "email": "zt.nophone.courier@example.com",
                "full_name": "Кур'єр без телефону",
                "phone": "",
                "role": UserRole.COURIER,
                "password1": "CourierPassword123!",
                "password2": "CourierPassword123!",
            }
        )
        self.assertFalse(bad_courier_add.is_valid())
        self.assertIn("phone", bad_courier_add.errors)

        bad_venue_owner = VenueAdminForm(
            data={
                "name": "Чужий Заклад",
                "category": self.category.pk,
                "owner": self.client_a.pk,
                "phone": "+380670010002",
                "address_text": "Хрещатик 1",
                "latitude": "50.450100",
                "longitude": "30.523400",
                "default_prep_minutes": 30,
            }
        )
        self.assertFalse(bad_venue_owner.is_valid())
        self.assertIn("owner", bad_venue_owner.errors)

        bad_cp_role = CourierProfileAdminForm(
            data={
                "user": self.client_a.pk,
                "transport_type": CourierTransportType.BICYCLE,
            }
        )
        self.assertFalse(bad_cp_role.is_valid())
        self.assertIn("user", bad_cp_role.errors)
