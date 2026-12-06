"""Cash limit, payout bounds, netting, client debt, and PostgreSQL concurrency tests.

Covers docs/03_FSM_AND_FINANCE.md §§6.3, 6.4, 7, 8 and docs/04_IMPLEMENTATION_PLAN.md Stage 6:
- Payout bounds (`0 < a <= B_v`, `0 < a <= B_c`) and handover bounds (`0 < h <= Cash_c`).
- Netting (`accept_cash_with_netting`): shared `operation_id`, `r <= B_c + h`, `r == 0` skips payout row.
- Cash limit enforcement (`courier_cash_limit`): reaching limit blocks cash order acceptance
  (`CashLimitReached`) and marks cash orders unavailable in queue while keeping card orders
  available; cash handover unblocks acceptance.
- Client debt blocking checkout (`OpenDebtError`), 3 closure modes (`client_card_demo`,
  `admin_manual`, `admin_write_off` with mandatory reason), and DB immutability trigger
  `finance_debt_guard` on closed debts & immutable columns.
- Concurrency tests (`TransactionTestCase` + `threading.Barrier` on real PostgreSQL):
  1. Two simultaneous partner payouts for full balance -> exactly 1 succeeds.
  2. Simultaneous client card payment vs admin write-off of same open debt -> exactly 1 succeeds.
  3. Simultaneous T14 cash delivery failure (opening debt) vs new order checkout by same client ->
     strictly serialized via `ClientProfile FOR UPDATE` without deadlock.
"""

from __future__ import annotations

import threading
import uuid
from decimal import Decimal

from django.db import (
    IntegrityError,
    close_old_connections,
    connection,
    connections,
    transaction,
)
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from catalog.models import MenuItem, MenuSection, WorkingHours
from catalog.schedule import create_default_working_hours
from core.exceptions import CashLimitReached, ValidationFailed
from core.models import PlatformSettings
from courier.selectors import get_available_queue
from courier.services import accept_order, deliver_order, fail_delivery, pickup_order
from finance.models import ClientDebt, DebtCloseMethod, DebtStatus, LedgerEntry, LedgerEntryType
from finance.selectors import (
    get_courier_balance,
    get_courier_cash_on_hand,
    get_venue_balance,
    has_open_debt,
)
from finance.services import (
    DebtAlreadyClosed,
    accept_cash_with_netting,
    accept_courier_cash,
    close_debt_by_admin,
    pay_debt_by_client,
    record_courier_payout,
    record_partner_payout,
    write_off_debt,
)
from finance.tests.test_settlement_and_scenarios import (
    advance_order_to_in_delivery,
    assert_platform_control_identity,
    create_finance_world,
    create_pending_order,
)
from orders.cart_services import add_to_cart
from orders.checkout_services import OpenDebtError, create_order_from_cart, prepare_checkout
from orders.constants import OrderStatus, PaymentMethod, ReasonCode
from orders.models import Order
from orders.services import confirm_order, mark_order_ready


def _setup_open_24_7_menu(venue) -> MenuItem:
    """Configure venue as 24/7 open with one available menu item for checkout tests."""
    if not WorkingHours.objects.filter(venue=venue).exists():
        create_default_working_hours(venue)
    WorkingHours.objects.filter(venue=venue).update(
        mode=WorkingHours.Mode.ALL_DAY,
        opens_at=None,
        closes_at=None,
    )
    section = MenuSection.objects.create(venue=venue, name="Основне меню", sort_order=1)
    return MenuItem.objects.create(
        section=section,
        name="Піца Маргарита",
        price=Decimal("250.00"),
        is_available=True,
        sort_order=1,
    )


class CashLimitPayoutsAndDebtTests(TestCase):
    """Unit & integration tests for payouts, netting, cash limit, and debt lifecycle."""

    def setUp(self):
        self.w = create_finance_world("limit")

    def test_payout_and_handover_validation_bounds(self):
        """Reject non-positive amounts or amounts exceeding balance / cash on hand."""
        # Zero balance initially -> both payouts and handover rejected
        with self.assertRaises(ValidationFailed):
            record_partner_payout(self.w["venue"], Decimal("1.00"), self.w["admin"])
        with self.assertRaises(ValidationFailed):
            record_partner_payout(self.w["venue"], Decimal("0.00"), self.w["admin"])
        with self.assertRaises(ValidationFailed):
            record_partner_payout(self.w["venue"], Decimal("-10.00"), self.w["admin"])

        with self.assertRaises(ValidationFailed):
            record_courier_payout(self.w["courier_profile"], Decimal("1.00"), self.w["admin"])
        with self.assertRaises(ValidationFailed):
            accept_courier_cash(self.w["courier_profile"], Decimal("1.00"), self.w["admin"])

        # Deliver 1 cash order: B_v=425.00, B_c=-500.00, Cash_c=580.00
        order = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            order, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(order.pk, self.w["courier_user"], cash_received=True)

        # Partner payout exceeding 425.00 rejected; exact 425.00 succeeds
        with self.assertRaises(ValidationFailed):
            record_partner_payout(self.w["venue"], Decimal("425.01"), self.w["admin"])
        record_partner_payout(self.w["venue"], Decimal("425.00"), self.w["admin"])
        self.assertEqual(get_venue_balance(self.w["venue"]), Decimal("0.00"))

        # Courier balance is negative (-500.00) -> payout rejected
        with self.assertRaises(ValidationFailed):
            record_courier_payout(self.w["courier_profile"], Decimal("10.00"), self.w["admin"])

        # Handover > 580.00 rejected
        with self.assertRaises(ValidationFailed):
            accept_courier_cash(self.w["courier_profile"], Decimal("580.01"), self.w["admin"])

        # Netting bounds:
        # 1) m + r > Cash_c (580.00) rejected
        with self.assertRaises(ValidationFailed):
            accept_cash_with_netting(
                self.w["courier_profile"],
                counted=Decimal("550.00"),
                retained=Decimal("40.00"),
                admin=self.w["admin"],
            )
        # 2) r > B_c + h (-500 + 580 = 80.00) rejected
        with self.assertRaises(ValidationFailed):
            accept_cash_with_netting(
                self.w["courier_profile"],
                counted=Decimal("490.00"),
                retained=Decimal("90.00"),
                admin=self.w["admin"],
            )
        # 3) Negative or zero total rejected
        with self.assertRaises(ValidationFailed):
            accept_cash_with_netting(
                self.w["courier_profile"],
                counted=Decimal("0.00"),
                retained=Decimal("0.00"),
                admin=self.w["admin"],
            )
        with self.assertRaises(ValidationFailed):
            accept_cash_with_netting(
                self.w["courier_profile"],
                counted=Decimal("-10.00"),
                retained=Decimal("50.00"),
                admin=self.w["admin"],
            )

        # Valid netting: counted=500, retained=80 -> 2 entries with same operation_id
        h_entry, p_entry = accept_cash_with_netting(
            self.w["courier_profile"],
            counted=Decimal("500.00"),
            retained=Decimal("80.00"),
            admin=self.w["admin"],
        )
        self.assertIsNotNone(p_entry)
        self.assertEqual(h_entry.operation_id, p_entry.operation_id)
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("0.00"))
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        assert_platform_control_identity(self)

    def test_cash_limit_blocks_cash_orders_allows_card_and_unblocks_after_handover(self):
        """Reaching courier_cash_limit blocks cash orders (card stays available) until handover."""
        settings_obj = PlatformSettings.load()
        settings_obj.courier_cash_limit = Decimal("1000.00")
        settings_obj.save()

        # Deliver two cash orders of 580.00 -> Cash_c = 1160.00 >= 1000.00
        for _ in range(2):
            o = create_pending_order(
                client=self.w["client"],
                venue=self.w["venue"],
                payment_method=PaymentMethod.CASH,
            )
            advance_order_to_in_delivery(
                o, partner=self.w["partner"], courier_user=self.w["courier_user"]
            )
            deliver_order(o.pk, self.w["courier_user"], cash_received=True)

        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("1160.00"))

        # Put one cash order and one card order into the queue
        cash_q = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        confirm_order(cash_q.pk, self.w["partner"])
        card_q = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CARD,
        )
        confirm_order(card_q.pk, self.w["partner"])

        # Queue selector flags cash order unavailable, card order acceptable
        queue = {item.order.pk: item for item in get_available_queue(self.w["courier_profile"])}
        self.assertFalse(queue[cash_q.pk].is_cash_available)
        self.assertFalse(queue[cash_q.pk].is_acceptable)
        self.assertTrue(queue[card_q.pk].is_cash_available)
        self.assertTrue(queue[card_q.pk].is_acceptable)

        # T6 rejects cash order with CashLimitReached
        with self.assertRaises(CashLimitReached):
            accept_order(cash_q.pk, self.w["courier_user"])

        # T6 allows card order even when cash limit is reached!
        accept_order(card_q.pk, self.w["courier_user"])
        mark_order_ready(card_q.pk, self.w["partner"])
        pickup_order(card_q.pk, self.w["courier_user"])
        deliver_order(card_q.pk, self.w["courier_user"], cash_received=False)

        # After handing over cash, Cash_c drops below limit and cash order can be accepted
        accept_courier_cash(self.w["courier_profile"], Decimal("1160.00"), self.w["admin"])
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        accept_order(cash_q.pk, self.w["courier_user"])
        cash_q.refresh_from_db()
        self.assertEqual(cash_q.status, OrderStatus.COURIER_ASSIGNED)

    def test_open_debt_blocks_checkout_and_closure_unblocks_and_freezes_debt(self):
        """Open debt blocks GET & POST checkout; all 3 closure modes unblock; closed debt frozen."""
        menu_item = _setup_open_24_7_menu(self.w["venue"])

        # Prepare cart & open GET checkout BEFORE debt exists (simulates open browser tab)
        add_to_cart(self.w["client"], menu_item_id=menu_item.pk, modifier_ids=[], quantity=1)
        profile = self.w["client"].client_profile
        profile.delivery_lat = Decimal("50.450500")
        profile.delivery_lng = Decimal("30.524000")
        profile.delivery_address_text = "вул. Хрещатик, 12"
        profile.save(update_fields=["delivery_lat", "delivery_lng", "delivery_address_text"])

        http_client = Client(enforce_csrf_checks=True)
        http_client.force_login(self.w["client"])
        pre_get = http_client.get(reverse("orders:checkout"))
        self.assertEqual(pre_get.status_code, 200)
        pre_token = str(pre_get.context["form"]["checkout_token"].value())
        csrf_token = http_client.cookies["csrftoken"].value

        # Trigger T14 cash -> ClientDebt(open)
        o_fail = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            o_fail, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        fail_delivery(o_fail.pk, self.w["courier_user"], reason_code=ReasonCode.CLIENT_REFUSED)

        self.assertTrue(has_open_debt(self.w["client"]))
        debt = ClientDebt.objects.get(order=o_fail)
        orders_count_before = Order.objects.count()
        ledger_count_before = LedgerEntry.objects.count()

        # Service-level checkout preparation & creation are both blocked with OpenDebtError
        with self.assertRaises(OpenDebtError):
            prepare_checkout(
                self.w["client"],
                session=None,
                delivery_lat=Decimal("50.450500"),
                delivery_lng=Decimal("30.524000"),
                delivery_address_text="вул. Хрещатик, 12",
            )
        with self.assertRaises(OpenDebtError):
            create_order_from_cart(
                self.w["client"],
                checkout_token=uuid.uuid4(),
                payment_method=PaymentMethod.CARD,
                address_lat=Decimal("50.450500"),
                address_lng=Decimal("30.524000"),
                address_text="вул. Хрещатик, 12",
                contact_phone="+380501112233",
                session=None,
            )

        # Bypassing UI via HTTP POST /orders/checkout/ with valid pre-existing token is blocked!
        post_payload = {
            "checkout_token": pre_token,
            "delivery_lat": "50.450500",
            "delivery_lng": "30.524000",
            "delivery_address_text": "вул. Хрещатик, 12",
            "contact_phone": "+380501112233",
            "payment_method": PaymentMethod.CARD,
            "customer_comment": "Спроба обійти блокування боргу",
        }
        ajax_post = http_client.post(
            reverse("orders:checkout"),
            data={**post_payload, "csrfmiddlewaretoken": csrf_token},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(ajax_post.status_code, 409)
        self.assertEqual(ajax_post.json()["error"]["code"], "open_debt_exists")
        self.assertEqual(Order.objects.count(), orders_count_before)

        html_post = http_client.post(
            reverse("orders:checkout"),
            data={**post_payload, "csrfmiddlewaretoken": csrf_token},
        )
        self.assertEqual(html_post.status_code, 200)
        self.assertContains(html_post, "заборгованість")
        self.assertContains(html_post, reverse("accounts:client_profile"))
        self.assertEqual(Order.objects.count(), orders_count_before)

        # Checkout HTML GET page also renders blocking error with link to profile debt payment
        resp = http_client.get(reverse("orders:checkout"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "заборгованість")
        self.assertContains(resp, reverse("accounts:client_profile"))

        # Write-off without reason fails validation
        with self.assertRaises(ValidationFailed):
            write_off_debt(debt.pk, self.w["admin"], reason="   ")

        # Client pays debt via HTTP POST with CSRF (demo card) -> unblocks checkout, zero LedgerEntry writes
        pay_resp = http_client.post(
            reverse("finance:pay_debt", kwargs={"debt_id": debt.pk}),
            data={"csrfmiddlewaretoken": csrf_token},
        )
        self.assertRedirects(pay_resp, reverse("accounts:client_profile"))
        self.assertFalse(has_open_debt(self.w["client"]))
        self.assertEqual(LedgerEntry.objects.count(), ledger_count_before)

        debt.refresh_from_db()
        self.assertEqual(debt.status, DebtStatus.PAID)
        self.assertEqual(debt.close_method, DebtCloseMethod.CLIENT_CARD_DEMO)

        # Second attempt to close already closed debt raises DebtAlreadyClosed
        with self.assertRaises(DebtAlreadyClosed):
            pay_debt_by_client(debt.pk, self.w["client"])
        with self.assertRaises(DebtAlreadyClosed):
            close_debt_by_admin(debt.pk, self.w["admin"], note="Повтор")
        with self.assertRaises(DebtAlreadyClosed):
            write_off_debt(debt.pk, self.w["admin"], reason="Списання закритого")

        # DB trigger finance_debt_guard freezes closed debt and forbids DELETE
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE finance_clientdebt SET close_reason = 'tampered' WHERE id = %s",
                        [debt.pk],
                    )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "DELETE FROM finance_clientdebt WHERE id = %s",
                        [debt.pk],
                    )

        # Now checkout succeeds!
        prepared = prepare_checkout(
            self.w["client"],
            session=None,
            delivery_lat=Decimal("50.450500"),
            delivery_lng=Decimal("30.524000"),
            delivery_address_text="вул. Хрещатик, 12",
        )
        new_order, created = create_order_from_cart(
            self.w["client"],
            checkout_token=prepared.checkout_token,
            payment_method=PaymentMethod.CARD,
            address_lat=Decimal("50.450500"),
            address_lng=Decimal("30.524000"),
            address_text="вул. Хрещатик, 12",
            contact_phone="+380501112233",
            session=None,
        )
        self.assertTrue(created)
        self.assertEqual(new_order.status, OrderStatus.PENDING_PARTNER)

    def test_debt_guard_blocks_immutable_field_update_even_while_open(self):
        """finance_debt_guard rejects modifying amount/client_id/order_id on an open debt."""
        o_fail = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            o_fail, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        fail_delivery(o_fail.pk, self.w["courier_user"], reason_code=ReasonCode.CLIENT_REFUSED)
        debt = ClientDebt.objects.get(order=o_fail)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE finance_clientdebt SET amount = 1.00 WHERE id = %s",
                        [debt.pk],
                    )


class FinanceConcurrencyTests(TransactionTestCase):
    """Real PostgreSQL multithreaded concurrency tests (03_FSM §8 #8, #11, #12)."""

    def _run_two_threads(self, fn_a, fn_b):
        barrier = threading.Barrier(2)
        results: list[tuple[str, object]] = []
        lock = threading.Lock()

        def runner(label, fn):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                val = fn()
                with lock:
                    results.append((label, ("ok", val)))
            except Exception as exc:  # noqa: BLE001
                with lock:
                    results.append((label, ("err", exc)))
            finally:
                connections.close_all()

        t1 = threading.Thread(target=runner, args=("a", fn_a))
        t2 = threading.Thread(target=runner, args=("b", fn_b))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertFalse(t1.is_alive(), "Thread A hung (potential deadlock)")
        self.assertFalse(t2.is_alive(), "Thread B hung (potential deadlock)")
        return dict(results)

    def test_concurrent_full_balance_courier_payouts_allow_only_one(self):
        """Scenario #8 (courier): two simultaneous courier payouts for full B_c -> 1 succeeds."""
        w = create_finance_world("conc_cpay")
        order = create_pending_order(
            client=w["client"],
            venue=w["venue"],
            payment_method=PaymentMethod.CARD,
        )
        advance_order_to_in_delivery(
            order, partner=w["partner"], courier_user=w["courier_user"]
        )
        deliver_order(order.pk, w["courier_user"], cash_received=False)
        self.assertEqual(get_courier_balance(w["courier_profile"]), Decimal("80.00"))

        outcomes = self._run_two_threads(
            lambda: record_courier_payout(
                w["courier_profile"].pk, Decimal("80.00"), w["admin"]
            ),
            lambda: record_courier_payout(
                w["courier_profile"].pk, Decimal("80.00"), w["admin"]
            ),
        )
        statuses = [kind for kind, _ in outcomes.values()]
        self.assertEqual(statuses.count("ok"), 1, f"Unexpected outcomes: {outcomes}")
        self.assertEqual(statuses.count("err"), 1, f"Unexpected outcomes: {outcomes}")
        err_exc = next(val for kind, val in outcomes.values() if kind == "err")
        self.assertIsInstance(err_exc, ValidationFailed)
        self.assertEqual(get_courier_balance(w["courier_profile"]), Decimal("0.00"))
        self.assertEqual(
            LedgerEntry.objects.filter(
                courier=w["courier_profile"], entry_type=LedgerEntryType.COURIER_PAYOUT
            ).count(),
            1,
        )

    def test_concurrent_full_balance_partner_payouts_allow_only_one(self):
        """Scenario #8: two simultaneous partner payouts for full B_v -> exactly 1 succeeds."""
        w = create_finance_world("conc_pay")
        order = create_pending_order(
            client=w["client"],
            venue=w["venue"],
            payment_method=PaymentMethod.CARD,
        )
        advance_order_to_in_delivery(
            order, partner=w["partner"], courier_user=w["courier_user"]
        )
        deliver_order(order.pk, w["courier_user"], cash_received=False)
        self.assertEqual(get_venue_balance(w["venue"]), Decimal("425.00"))

        outcomes = self._run_two_threads(
            lambda: record_partner_payout(w["venue"].pk, Decimal("425.00"), w["admin"]),
            lambda: record_partner_payout(w["venue"].pk, Decimal("425.00"), w["admin"]),
        )
        statuses = [kind for kind, _ in outcomes.values()]
        self.assertEqual(statuses.count("ok"), 1, f"Unexpected outcomes: {outcomes}")
        self.assertEqual(statuses.count("err"), 1, f"Unexpected outcomes: {outcomes}")
        err_exc = next(val for kind, val in outcomes.values() if kind == "err")
        self.assertIsInstance(err_exc, ValidationFailed)
        self.assertEqual(get_venue_balance(w["venue"]), Decimal("0.00"))
        self.assertEqual(
            LedgerEntry.objects.filter(
                venue=w["venue"], entry_type=LedgerEntryType.PARTNER_PAYOUT
            ).count(),
            1,
        )

    def test_concurrent_client_pay_vs_admin_write_off_debt_allow_only_one(self):
        """Scenario #12: client pays debt while admin writes it off -> exactly 1 succeeds."""
        w = create_finance_world("conc_debt")
        order = create_pending_order(
            client=w["client"],
            venue=w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            order, partner=w["partner"], courier_user=w["courier_user"]
        )
        fail_delivery(order.pk, w["courier_user"], reason_code=ReasonCode.CLIENT_REFUSED)
        debt = ClientDebt.objects.get(order=order)

        outcomes = self._run_two_threads(
            lambda: pay_debt_by_client(debt.pk, w["client"]),
            lambda: write_off_debt(debt.pk, w["admin"], reason="Списання за зверненням"),
        )
        statuses = [kind for kind, _ in outcomes.values()]
        self.assertEqual(statuses.count("ok"), 1, f"Unexpected outcomes: {outcomes}")
        self.assertEqual(statuses.count("err"), 1, f"Unexpected outcomes: {outcomes}")
        err_exc = next(val for kind, val in outcomes.values() if kind == "err")
        self.assertIsInstance(err_exc, DebtAlreadyClosed)

        debt.refresh_from_db()
        self.assertIn(debt.status, (DebtStatus.PAID, DebtStatus.WRITTEN_OFF))
        self.assertFalse(has_open_debt(w["client"]))

    def test_concurrent_t14_cash_debt_vs_new_checkout_serialized_cleanly(self):
        """Scenario #11: T14 cash debt creation vs new checkout serialize on ClientProfile."""
        w = create_finance_world("conc_t14")
        menu_item = _setup_open_24_7_menu(w["venue"])

        # Order 1 is in_delivery (cash) and about to fail (T14 -> opens ClientDebt)
        order1 = create_pending_order(
            client=w["client"],
            venue=w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            order1, partner=w["partner"], courier_user=w["courier_user"]
        )

        # Client simultaneously prepares a cart and submits a new order checkout
        add_to_cart(w["client"], menu_item_id=menu_item.pk, modifier_ids=[], quantity=1)
        new_token = uuid.uuid4()

        outcomes = self._run_two_threads(
            lambda: fail_delivery(
                order1.pk, w["courier_user"], reason_code=ReasonCode.CLIENT_REFUSED
            ),
            lambda: create_order_from_cart(
                w["client"],
                checkout_token=new_token,
                payment_method=PaymentMethod.CARD,
                address_lat=Decimal("50.450500"),
                address_lng=Decimal("30.524000"),
                address_text="вул. Хрещатик, 12",
                contact_phone="+380501112233",
                session=None,
            ),
        )

        # T14 must always succeed and create the open ClientDebt
        self.assertEqual(outcomes["a"][0], "ok", f"T14 failed unexpectedly: {outcomes}")
        self.assertTrue(has_open_debt(w["client"]))

        # Checkout either committed cleanly BEFORE T14 locked ClientProfile, or raised OpenDebtError AFTER
        b_kind, b_val = outcomes["b"]
        if b_kind == "ok":
            new_order, created = b_val
            self.assertTrue(created)
            self.assertEqual(Order.objects.filter(client=w["client"]).count(), 2)
        else:
            self.assertIsInstance(b_val, OpenDebtError)
            self.assertEqual(Order.objects.filter(client=w["client"]).count(), 1)
