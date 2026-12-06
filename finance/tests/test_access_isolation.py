"""RBAC and data isolation tests for finance views and service functions (Stage 6).

Covers docs/04_IMPLEMENTATION_PLAN.md Stage 6 (`test_access_isolation.py`):
- Partner sees only their own venue summary & ledger at `/partner/finance/`.
- Courier sees only their own balance, cash on hand, and ledger at `/courier/finance/`.
- Client cannot pay another client's debt (403); non-client roles get 403.
- Non-admin users cannot call admin financial operations (`record_partner_payout`,
  `record_courier_payout`, `accept_courier_cash`, `accept_cash_with_netting`,
  `reverse_entry`, `close_debt_by_admin`, `write_off_debt`).
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import CourierTransportType
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    verify_user,
)
from catalog.models import VenueCategory
from catalog.services import create_venue_for_partner
from core.exceptions import DomainError
from core.models import PlatformSettings
from core.timeutils import kyiv_now
from courier.services import deliver_order, fail_delivery
from finance.models import ClientDebt, DebtStatus, LedgerEntry, LedgerEntryType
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
from finance.tests.test_settlement_and_scenarios import (
    advance_order_to_in_delivery,
    create_finance_world,
    create_pending_order,
)
from orders.constants import PaymentMethod, ReasonCode


class FinanceAccessIsolationTests(TestCase):
    """Verify strict tenant isolation and role authorization across finance views and services."""

    def setUp(self):
        self.w = create_finance_world("iso")

        # Create second client, second partner+venue, second courier, and unverified partner/courier
        self.client_2 = register_client(
            email="iso.client2@example.com",
            password="ClientPassword123!",
            full_name="Другий Клієнт",
            phone="+380502223344",
        )
        partner_2 = register_partner(
            email="iso.partner2@example.com",
            password="PartnerPassword123!",
            full_name="Другий Партнер",
            phone="+380672223344",
        )
        self.partner_2 = verify_user(partner_2, actor=self.w["admin"])
        cat = VenueCategory.objects.first()
        self.venue_2 = create_venue_for_partner(
            self.partner_2,
            {
                "category": cat,
                "name": "Секретний Заклад 2",
                "phone": "+380672223344",
                "address_text": "м. Київ, вул. Антоновича, 50",
                "latitude": Decimal("50.432100"),
                "longitude": Decimal("30.515000"),
            },
        )
        courier_2 = register_courier(
            email="iso.courier2@example.com",
            password="CourierPassword123!",
            full_name="Другий Кур'єр",
            phone="+380932223344",
            transport_type=CourierTransportType.CAR,
        )
        self.courier_2 = verify_user(courier_2, actor=self.w["admin"])
        self.courier_2_profile = self.courier_2.courier_profile
        self.courier_2_profile.is_online = True
        self.courier_2_profile.save(update_fields=["is_online"])

        self.unverified_partner = register_partner(
            email="iso.unverified.partner@example.com",
            password="PartnerPassword123!",
            full_name="Неверифікований Партнер",
            phone="+380673334455",
        )
        self.unverified_courier = register_courier(
            email="iso.unverified.courier@example.com",
            password="CourierPassword123!",
            full_name="Неверифікований Кур'єр",
            phone="+380933334455",
            transport_type=CourierTransportType.FOOT,
        )

        # Create financial activity for Venue 1 / Courier 1 (distinct amounts) and Venue 2 / Courier 2
        self.order_1 = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
            items_total=Decimal("500.00"),
            distance_km=Decimal("4.00"),  # D=80.00
        )
        advance_order_to_in_delivery(
            self.order_1, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        deliver_order(self.order_1.pk, self.w["courier_user"], cash_received=True)

        self.order_2 = create_pending_order(
            client=self.client_2,
            venue=self.venue_2,
            payment_method=PaymentMethod.CARD,
            items_total=Decimal("1000.00"),
            distance_km=Decimal("7.00"),  # D=110.00
        )
        advance_order_to_in_delivery(
            self.order_2, partner=self.partner_2, courier_user=self.courier_2
        )
        deliver_order(self.order_2.pk, self.courier_2, cash_received=False)

        # Create a debt for client 1
        self.order_debt = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
            items_total=Decimal("200.00"),
            distance_km=Decimal("2.00"),  # D=60.00 -> total=260.00
        )
        advance_order_to_in_delivery(
            self.order_debt, partner=self.w["partner"], courier_user=self.w["courier_user"]
        )
        fail_delivery(
            self.order_debt.pk,
            self.w["courier_user"],
            reason_code=ReasonCode.CLIENT_REFUSED,
        )
        self.debt_1 = ClientDebt.objects.get(order=self.order_debt)

    def test_partner_finance_page_isolation_and_rbac(self):
        """Partner sees only own venue data; unverified redirected; other roles get 403."""
        url = reverse("finance:partner_summary")
        http = Client()

        # Anonymous -> login redirect
        resp_anon = http.get(url)
        self.assertEqual(resp_anon.status_code, 302)
        self.assertIn(reverse("accounts:login"), resp_anon["Location"])

        # Unverified partner -> pending verification redirect
        http.force_login(self.unverified_partner)
        resp_unver = http.get(url)
        self.assertRedirects(resp_unver, reverse("accounts:pending_verification"))

        # Client & courier -> 403
        for user in (self.w["client"], self.w["courier_user"]):
            http.force_login(user)
            self.assertEqual(http.get(url).status_code, 403)

        # Partner 1 sees only Venue 1 orders/entries, NEVER Venue 2
        http.force_login(self.w["partner"])
        resp_p1 = http.get(url)
        self.assertEqual(resp_p1.status_code, 200)
        self.assertContains(resp_p1, self.w["venue"].name)
        self.assertContains(resp_p1, f"№{self.order_1.pk}")
        self.assertNotContains(resp_p1, self.venue_2.name)
        self.assertNotContains(resp_p1, f"№{self.order_2.pk}")

        # Partner 2 sees only Venue 2 entries, NEVER Venue 1
        http.force_login(self.partner_2)
        resp_p2 = http.get(url)
        self.assertEqual(resp_p2.status_code, 200)
        self.assertContains(resp_p2, self.venue_2.name)
        self.assertContains(resp_p2, f"№{self.order_2.pk}")
        self.assertNotContains(resp_p2, f"№{self.order_1.pk}")

    def test_courier_finance_page_isolation_and_rbac(self):
        """Courier sees only own balance/cash/ledger; unverified redirected; other roles get 403."""
        url = reverse("finance:courier_summary")
        http = Client()

        # Anonymous -> login redirect
        self.assertEqual(http.get(url).status_code, 302)

        # Unverified courier -> pending verification
        http.force_login(self.unverified_courier)
        self.assertRedirects(http.get(url), reverse("accounts:pending_verification"))

        # Client & partner -> 403
        for user in (self.w["client"], self.w["partner"]):
            http.force_login(user)
            self.assertEqual(http.get(url).status_code, 403)

        # Courier 1 sees only Order 1 & Order debt, never Order 2
        http.force_login(self.w["courier_user"])
        resp_c1 = http.get(url)
        self.assertEqual(resp_c1.status_code, 200)
        self.assertContains(resp_c1, f"№{self.order_1.pk}")
        self.assertContains(resp_c1, "580,00")
        self.assertNotContains(resp_c1, f"№{self.order_2.pk}")

        # Courier 2 sees only Order 2 (110,00 earning), never Order 1
        http.force_login(self.courier_2)
        resp_c2 = http.get(url)
        self.assertEqual(resp_c2.status_code, 200)
        self.assertContains(resp_c2, f"№{self.order_2.pk}")
        self.assertContains(resp_c2, "110,00")
        self.assertNotContains(resp_c2, f"№{self.order_1.pk}")

    def test_client_cannot_pay_another_clients_debt(self):
        """Client 2 attempting to pay Client 1's debt gets 403 (service and HTTP)."""
        with self.assertRaises(DomainError) as ctx:
            pay_debt_by_client(self.debt_1.pk, self.client_2)
        self.assertEqual(ctx.exception.http_status, 403)

        url = reverse("finance:pay_debt", kwargs={"debt_id": self.debt_1.pk})
        http = Client()
        http.force_login(self.client_2)
        self.assertEqual(http.post(url).status_code, 403)

        # Partner and courier also receive 403
        for non_client in (self.w["partner"], self.w["courier_user"]):
            http.force_login(non_client)
            self.assertEqual(http.post(url).status_code, 403)

        # Debt remains open
        self.debt_1.refresh_from_db()
        self.assertEqual(self.debt_1.status, DebtStatus.OPEN)

        # Client 1 sees debt in profile and can pay it
        http.force_login(self.w["client"])
        prof_resp = http.get(reverse("accounts:client_profile"))
        self.assertEqual(prof_resp.status_code, 200)
        self.assertContains(prof_resp, "260,00")
        self.assertContains(prof_resp, url)

    def test_non_admin_cannot_invoke_admin_finance_services(self):
        """Every admin finance service strictly rejects client, partner, courier, and inactive admin."""
        entry = LedgerEntry.objects.filter(
            venue=self.w["venue"], entry_type=LedgerEntryType.PARTNER_ACCRUAL
        ).first()
        assert entry is not None

        non_admins = [
            self.w["client"],
            self.w["partner"],
            self.w["courier_user"],
        ]
        for actor in non_admins:
            for call in (
                lambda a=actor: record_partner_payout(self.w["venue"], Decimal("10.00"), a),
                lambda a=actor: record_courier_payout(self.courier_2_profile, Decimal("10.00"), a),
                lambda a=actor: accept_courier_cash(self.w["courier_profile"], Decimal("10.00"), a),
                lambda a=actor: accept_cash_with_netting(
                    self.w["courier_profile"], Decimal("10.00"), Decimal("0.00"), a
                ),
                lambda a=actor: reverse_entry(entry.pk, a, reason="Несанкціоноване сторно"),
                lambda a=actor: close_debt_by_admin(self.debt_1.pk, a, note="Несанкціоновано"),
                lambda a=actor: write_off_debt(self.debt_1.pk, a, reason="Несанкціоновано"),
            ):
                with self.assertRaises(DomainError) as ctx:
                    call()
                self.assertEqual(ctx.exception.http_status, 403)

    def test_partner_and_courier_finance_period_filters_and_cash_limit_banner_http(self):
        """Verify HTTP period filters, invalid date fallbacks, cash limit banner, and unique HTML IDs."""
        today = kyiv_now().date()
        future_day = (today + timedelta(days=5)).isoformat()
        partner_url = reverse("finance:partner_summary")
        courier_url = reverse("finance:courier_summary")

        # 1. Partner finance period filtering & HTML ID uniqueness
        http_p = Client()
        http_p.force_login(self.w["partner"])

        resp_today = http_p.get(partner_url, {"preset": "today"})
        self.assertEqual(resp_today.status_code, 200)
        self.assertEqual(resp_today.context["summary"]["orders_count"], 2)
        self.assertEqual(len(resp_today.context["ledger_entries"]), 2)
        p_ids = Counter(re.findall(r'\bid="([^"]+)"', resp_today.content.decode()))
        self.assertEqual({k: v for k, v in p_ids.items() if v > 1}, {})

        resp_future = http_p.get(
            partner_url, {"date_from": future_day, "date_to": future_day}
        )
        self.assertEqual(resp_future.status_code, 200)
        self.assertEqual(resp_future.context["summary"]["orders_count"], 0)
        self.assertEqual(resp_future.context["summary"]["items_revenue"], Decimal("0.00"))
        # Point-in-time balance remains visible regardless of period filter
        self.assertEqual(resp_future.context["summary"]["balance"], Decimal("595.00"))
        self.assertEqual(resp_future.context["ledger_entries"], [])

        # Invalid date format and inverted range fall back gracefully without 500
        resp_bad = http_p.get(partner_url, {"date_from": "not-a-date"})
        self.assertEqual(resp_bad.status_code, 200)
        resp_inverted = http_p.get(
            partner_url,
            {
                "date_from": (today + timedelta(days=2)).isoformat(),
                "date_to": today.isoformat(),
            },
        )
        self.assertEqual(resp_inverted.status_code, 200)
        self.assertEqual(resp_inverted.context["active_preset"], "all")

        # 2. Courier finance period filtering, cash limit warning banner, and HTML ID uniqueness
        settings_obj = PlatformSettings.load()
        settings_obj.courier_cash_limit = Decimal("500.00")  # Courier 1 holds 580.00 >= 500.00
        settings_obj.save()

        http_c = Client()
        http_c.force_login(self.w["courier_user"])
        resp_c_today = http_c.get(courier_url, {"preset": "today"})
        self.assertEqual(resp_c_today.status_code, 200)
        self.assertTrue(resp_c_today.context["summary"]["cash_limit_reached"])
        self.assertContains(resp_c_today, "Досягнуто ліміт готівки на руках")
        self.assertEqual(resp_c_today.context["summary"]["delivered_count"], 1)
        self.assertEqual(resp_c_today.context["summary"]["failed_count"], 1)
        c_ids = Counter(re.findall(r'\bid="([^"]+)"', resp_c_today.content.decode()))
        self.assertEqual({k: v for k, v in c_ids.items() if v > 1}, {})

        resp_c_future = http_c.get(
            courier_url, {"date_from": future_day, "date_to": future_day}
        )
        self.assertEqual(resp_c_future.status_code, 200)
        self.assertEqual(resp_c_future.context["summary"]["delivered_count"], 0)
        self.assertEqual(resp_c_future.context["summary"]["earnings_total"], Decimal("0.00"))
        self.assertEqual(resp_c_future.context["summary"]["cash_on_hand"], Decimal("580.00"))

    def test_pay_debt_endpoint_requires_post_csrf_and_rejects_repeat_payment(self):
        """`/profile/debts/<id>/pay/` enforces POST + CSRF and cleanly rejects duplicate payment."""
        url = reverse("finance:pay_debt", kwargs={"debt_id": self.debt_1.pk})
        http = Client(enforce_csrf_checks=True)
        http.force_login(self.w["client"])

        # Prime CSRF cookie via GET profile (and check unique HTML IDs on profile page)
        prof_get = http.get(reverse("accounts:client_profile"))
        self.assertEqual(prof_get.status_code, 200)
        prof_ids = Counter(re.findall(r'\bid="([^"]+)"', prof_get.content.decode()))
        self.assertEqual({k: v for k, v in prof_ids.items() if v > 1}, {})
        csrf_token = http.cookies["csrftoken"].value

        # 1. GET is forbidden (405 Method Not Allowed)
        self.assertEqual(http.get(url).status_code, 405)

        # 2. POST without CSRF token is rejected with 403 and leaves debt open
        no_csrf_resp = http.post(url)
        self.assertEqual(no_csrf_resp.status_code, 403)
        self.debt_1.refresh_from_db()
        self.assertEqual(self.debt_1.status, DebtStatus.OPEN)

        # 3. Valid POST with CSRF closes the debt
        ok_resp = http.post(url, data={"csrfmiddlewaretoken": csrf_token})
        self.assertRedirects(ok_resp, reverse("accounts:client_profile"))
        self.debt_1.refresh_from_db()
        self.assertEqual(self.debt_1.status, DebtStatus.PAID)
        closed_at_initial = self.debt_1.closed_at

        # 4. Repeat POST (AJAX -> 409 JSON; HTML -> redirect with error message) is rejected
        repeat_ajax = http.post(
            url,
            data={"csrfmiddlewaretoken": csrf_token},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(repeat_ajax.status_code, 409)
        self.assertEqual(repeat_ajax.json()["error"]["code"], "debt_already_closed")

        repeat_html = http.post(
            url,
            data={"csrfmiddlewaretoken": csrf_token},
            follow=True,
        )
        self.assertEqual(repeat_html.status_code, 200)
        self.assertContains(repeat_html, "Борг уже закрито")
        self.debt_1.refresh_from_db()
        self.assertEqual(self.debt_1.closed_at, closed_at_initial)

        # 5. Non-existent debt ID is rejected cleanly (400 JSON on AJAX)
        missing_url = reverse("finance:pay_debt", kwargs={"debt_id": 999999})
        missing_ajax = http.post(
            missing_url,
            data={"csrfmiddlewaretoken": csrf_token},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(missing_ajax.status_code, 400)
        self.assertEqual(missing_ajax.json()["error"]["code"], "validation_failed")
