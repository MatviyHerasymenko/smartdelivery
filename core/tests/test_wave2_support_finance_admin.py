"""PostgreSQL tests for Wave 2: SupportTicket, OrderFeedback, FinanceRequest, Admin Pulse & Quick Actions."""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import CourierProfile, CourierTransportType, User
from accounts.services import register_client, register_courier, register_partner, verify_user
from catalog.models import Venue, VenueCategory, WorkingHours, WorkingHoursMode
from catalog.services import create_menu_item, create_menu_section
from core.exceptions import DomainError, ValidationFailed
from core.models import SupportTicket, TicketCategory, TicketStatus
from core.services import (
    create_support_ticket,
    resolve_support_ticket,
    take_support_ticket_in_progress,
)
from courier.services import accept_order, deliver_order, pickup_order, set_courier_online_status
from finance.models import FinanceRequest, FinanceRequestStatus, FinanceRequestType, LedgerEntry
from finance.selectors import get_courier_cash_on_hand, get_venue_balance
from finance.services import (
    approve_finance_request,
    create_courier_finance_request,
    create_partner_payout_request,
    reject_finance_request,
)
from orders.cart_services import add_to_cart
from orders.checkout_services import create_order_from_cart
from orders.constants import OrderStatus, PaymentMethod
from orders.feedback_services import submit_order_feedback
from orders.models import Order, OrderFeedback
from orders.services import confirm_order, mark_order_ready


class Wave2SupportFinanceAdminTests(TestCase):
    """Verify SupportTicket, OrderFeedback, FinanceRequest, and user-friendly Admin quick actions."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            email="w2.admin@example.com",
            password="AdminPassword123!",
            full_name="Адмін Хвилі 2",
        )
        self.category = VenueCategory.objects.create(
            name="Бургери W2",
            slug="burgers-w2",
            sort_order=1,
            is_active=True,
        )
        self.partner = register_partner(
            email="w2.partner@example.com",
            password="PartnerPassword123!",
            full_name="Партнер W2",
            venue_data={
                "name": "Бургер W2",
                "category": self.category,
                "phone": "+380501112244",
                "address_text": "м. Київ, вул. Велика Васильківська, 20",
                "latitude": Decimal("50.440100"),
                "longitude": Decimal("30.517000"),
            },
        )
        self.partner = verify_user(self.partner, actor=self.admin)
        self.venue = Venue.objects.get(owner=self.partner)
        WorkingHours.objects.filter(venue=self.venue).update(
            mode=WorkingHoursMode.ALL_DAY, opens_at=None, closes_at=None
        )
        self.section = create_menu_section(self.venue, actor=self.partner, name="Бургери")
        self.item = create_menu_item(
            self.section, actor=self.partner, name="Чізбургер", price=Decimal("200.00")
        )
        self.client_1 = register_client(
            email="w2.client1@example.com",
            password="ClientPassword123!",
            full_name="Клієнт 1",
            phone="+380502223344",
        )
        self.client_2 = register_client(
            email="w2.client2@example.com",
            password="ClientPassword123!",
            full_name="Клієнт 2",
            phone="+380502223355",
        )
        self.courier = register_courier(
            email="w2.courier@example.com",
            password="CourierPassword123!",
            full_name="Кур'єр W2",
            phone="+380672223344",
            transport_type=CourierTransportType.SCOOTER,
        )
        self.courier = verify_user(self.courier, actor=self.admin)
        set_courier_online_status(self.courier, True)

    def _create_delivered_order(self, *, payment_method: str = PaymentMethod.CASH) -> Order:
        add_to_cart(self.client_1, menu_item_id=self.item.pk, quantity=2)
        order, _ = create_order_from_cart(
            self.client_1,
            checkout_token=uuid.uuid4(),
            payment_method=payment_method,
            address_lat=Decimal("50.445000"),
            address_lng=Decimal("30.520000"),
            address_text="м. Київ, вул. Антоновича, 10",
            contact_phone="+380502223344",
            cash_change_from=Decimal("1000.00") if payment_method == PaymentMethod.CASH else None,
        )
        confirm_order(order.pk, self.partner, estimated_prep_minutes=40)
        mark_order_ready(order.pk, self.partner)
        accept_order(order.pk, self.courier)
        pickup_order(order.pk, self.courier)
        deliver_order(
            order.pk,
            self.courier,
            cash_received=(payment_method == PaymentMethod.CASH),
            delivery_pin=order.delivery_pin,
            require_pin=True,
        )
        order.refresh_from_db()
        return order

    def test_c1_support_ticket_lifecycle_rbac_and_antispam(self) -> None:
        order = self._create_delivered_order(payment_method=PaymentMethod.CARD)

        # Foreign client cannot attach client_1's order -> 403
        with self.assertRaises(DomainError) as ctx:
            create_support_ticket(
                self.client_2,
                category=TicketCategory.DELIVERY_QUALITY,
                subject="Чуже замовлення",
                message="Спроба IDOR",
                order_id=order.pk,
            )
        self.assertEqual(ctx.exception.http_status, 403)

        ticket = create_support_ticket(
            self.client_1,
            category=TicketCategory.DELIVERY_QUALITY,
            subject="Не вистачає соусу",
            message="У пакеті не було соусу до чізбургера",
            order_id=order.pk,
        )
        self.assertEqual(ticket.ticket_status, TicketStatus.OPEN)

        # Anti-spam: second open ticket of same category for same order rejected
        with self.assertRaises(ValidationFailed):
            create_support_ticket(
                self.client_1,
                category=TicketCategory.DELIVERY_QUALITY,
                subject="Дубль",
                message="Ще раз",
                order_id=order.pk,
            )

        take_support_ticket_in_progress(ticket.pk, self.admin)
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_status, TicketStatus.IN_PROGRESS)

        with self.assertRaises(ValidationFailed):
            resolve_support_ticket(ticket.pk, self.admin, admin_reply="   ")

        resolve_support_ticket(
            ticket.pk,
            self.admin,
            admin_reply="Перепрошуємо, зв'язалися із закладом і зафіксували інцидент.",
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_status, TicketStatus.RESOLVED)
        self.assertIsNotNone(ticket.resolved_at)

        # Client sees reply on /support/
        http = Client()
        http.force_login(self.client_1)
        resp = http.get(reverse("core:support_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Не вистачає соусу")
        self.assertContains(resp, "Перепрошуємо")

    def test_g3_post_delivery_feedback_separate_table_respects_order_freeze(self) -> None:
        order = self._create_delivered_order(payment_method=PaymentMethod.CARD)
        fb = submit_order_feedback(order.pk, self.client_1, is_satisfied=True)
        self.assertTrue(fb.is_satisfied)
        self.assertEqual(OrderFeedback.objects.filter(order=order).count(), 1)

        with self.assertRaises(DomainError):
            submit_order_feedback(order.pk, self.client_2, is_satisfied=False)

    def test_c7_finance_request_two_way_payout_and_cash_handover_preserve_ledger(self) -> None:
        order = self._create_delivered_order(payment_method=PaymentMethod.CASH)
        ledger_before = LedgerEntry.objects.count()
        venue_bal = get_venue_balance(self.venue)
        courier_profile = CourierProfile.objects.get(user=self.courier)
        cash_on_hand = get_courier_cash_on_hand(courier_profile)

        # Partner requests payout -> zero new LedgerEntry yet
        p_req = create_partner_payout_request(
            self.partner,
            amount=venue_bal,
            payment_details="UA213223130000026007233566001",
        )
        self.assertEqual(LedgerEntry.objects.count(), ledger_before)
        self.assertEqual(p_req.request_status, FinanceRequestStatus.PENDING)

        # Duplicate pending request blocked
        with self.assertRaises(ValidationFailed):
            create_partner_payout_request(
                self.partner,
                amount=Decimal("10.00"),
                payment_details="UA213223130000026007233566001",
            )

        # Admin approves -> creates LedgerEntry atomically and zeroes balance
        approved_p = approve_finance_request(p_req.pk, self.admin)
        self.assertEqual(approved_p.request_status, FinanceRequestStatus.APPROVED)
        self.assertIsNotNone(approved_p.ledger_entry_id)
        self.assertEqual(get_venue_balance(self.venue), Decimal("0.00"))

        # Courier requests cash handover -> reject requires note -> re-request -> approve
        c_req = create_courier_finance_request(
            self.courier,
            request_type=FinanceRequestType.CASH_HANDOVER,
            amount=cash_on_hand,
            payment_details="Здам готівку в офісі",
        )
        with self.assertRaises(ValidationFailed):
            reject_finance_request(c_req.pk, self.admin, admin_note="")
        reject_finance_request(c_req.pk, self.admin, admin_note="Уточніть час візиту")
        c_req.refresh_from_db()
        self.assertEqual(c_req.request_status, FinanceRequestStatus.REJECTED)

        c_req2 = create_courier_finance_request(
            self.courier,
            request_type=FinanceRequestType.CASH_HANDOVER,
            amount=cash_on_hand,
            payment_details="Завтра о 12:00",
        )
        approved_c = approve_finance_request(c_req2.pk, self.admin)
        self.assertEqual(approved_c.request_status, FinanceRequestStatus.APPROVED)
        self.assertEqual(get_courier_cash_on_hand(courier_profile), Decimal("0.00"))

    def test_d2_g6_admin_pulse_and_one_click_venue_owner_verification(self) -> None:
        unv_partner = register_partner(
            email="w2.unv.partner@example.com",
            password="PartnerPassword123!",
            full_name="Новий Партнер",
            venue_data={
                "name": "Кав'ярня Нова",
                "category": self.category,
                "phone": "+380503334455",
                "address_text": "м. Київ, вул. Саксаганського, 5",
                "latitude": Decimal("50.438000"),
                "longitude": Decimal("30.511000"),
            },
        )
        new_venue = Venue.objects.get(owner=unv_partner)
        self.assertFalse(unv_partner.is_verified)

        admin_http = Client()
        admin_http.force_login(self.admin)

        # Admin home renders Operations Pulse without error
        r_index = admin_http.get("/admin/")
        self.assertEqual(r_index.status_code, 200)
        self.assertContains(r_index, "Операційний пульс платформи SmartDelivery")

        # 1-click verify partner directly from VenueAdmin requires POST (GET renders confirm page without mutating)!
        r_verify_get = admin_http.get(
            reverse("admin:catalog_venue_quick_verify_owner", args=[new_venue.pk])
        )
        self.assertEqual(r_verify_get.status_code, 200)
        unv_partner.refresh_from_db()
        self.assertFalse(unv_partner.is_verified)

        r_verify = admin_http.post(
            reverse("admin:catalog_venue_quick_verify_owner", args=[new_venue.pk])
        )
        self.assertEqual(r_verify.status_code, 302)
        unv_partner.refresh_from_db()
        self.assertTrue(unv_partner.is_verified)

        # VenueAdmin change page shows organized commission section cleanly
        r_venue_chg = admin_http.get(reverse("admin:catalog_venue_change", args=[new_venue.pk]))
        self.assertEqual(r_venue_chg.status_code, 200)
        self.assertContains(r_venue_chg, "Індивідуальна комісія")
