"""Immutability (ORM + QuerySet + PostgreSQL triggers), CHECKs, and reversal tests.

Covers docs/02_DB_SCHEMA.md §§7, 9.3, 10.4 and docs/04_IMPLEMENTATION_PLAN.md Stage 6.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from core.exceptions import ImmutableRecordError, ValidationFailed
from courier.services import deliver_order
from finance.models import LedgerEntry, LedgerEntryType, OrderSettlement, SettlementOutcome
from finance.selectors import get_courier_balance, get_courier_cash_on_hand
from finance.services import (
    accept_courier_cash,
    record_partner_payout,
    reverse_entry,
    settle_order,
)
from finance.tests.test_settlement_and_scenarios import (
    advance_order_to_in_delivery,
    assert_courier_identity,
    assert_platform_control_identity,
    create_finance_world,
    create_pending_order,
)
from orders.constants import PaymentMethod


class ImmutabilityAndReversalsTests(TestCase):
    """Multi-layered defense-in-depth tests for ledger & settlement immutability."""

    def setUp(self):
        self.w = create_finance_world("immut")
        self.order = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CASH,
        )
        advance_order_to_in_delivery(
            self.order,
            partner=self.w["partner"],
            courier_user=self.w["courier_user"],
        )
        deliver_order(self.order.pk, self.w["courier_user"], cash_received=True)
        self.order.refresh_from_db()
        self.settlement = OrderSettlement.objects.get(order=self.order)
        self.accrual_entry = LedgerEntry.objects.get(
            order=self.order, entry_type=LedgerEntryType.PARTNER_ACCRUAL
        )

    def test_required_postgresql_indexes_exist(self):
        """Verify covering index and partial unique index exist in PostgreSQL catalog."""
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE tablename IN ('finance_ledgerentry', 'finance_ordersettlement', 'finance_clientdebt')
                """
            )
            indexes = dict(cursor.fetchall())

        self.assertIn("finance_ledger_courier_cover_idx", indexes)
        self.assertIn("INCLUDE (amount)", indexes["finance_ledger_courier_cover_idx"])
        self.assertIn("finance_ledger_order_type_unique", indexes)
        self.assertIn("UNIQUE", indexes["finance_ledger_order_type_unique"])
        self.assertIn("finance_debt_open_client_idx", indexes)
        self.assertIn("finance_settlement_created_idx", indexes)

    def test_ordersettlement_orm_and_queryset_immutability(self):
        """OrderSettlement blocks ORM save(), delete(), QuerySet.update()/delete(), bulk_update()."""
        self.settlement.commission_amount = Decimal("10.00")
        with self.assertRaises(ImmutableRecordError):
            self.settlement.save()

        with self.assertRaises(ImmutableRecordError):
            self.settlement.delete()

        with self.assertRaises(ImmutableRecordError):
            OrderSettlement.objects.filter(pk=self.settlement.pk).update(
                commission_amount=Decimal("10.00")
            )

        with self.assertRaises(ImmutableRecordError):
            OrderSettlement.objects.filter(pk=self.settlement.pk).delete()

        with self.assertRaises(ImmutableRecordError):
            OrderSettlement.objects.bulk_update([self.settlement], ["commission_amount"])

    def test_ordersettlement_raw_sql_immutability_trigger(self):
        """PostgreSQL sd_forbid_mutation trigger blocks raw SQL UPDATE and DELETE on OrderSettlement."""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE finance_ordersettlement SET cash_collected = 0 WHERE id = %s",
                        [self.settlement.pk],
                    )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "DELETE FROM finance_ordersettlement WHERE id = %s",
                        [self.settlement.pk],
                    )

    def test_ledgerentry_orm_and_queryset_immutability(self):
        """LedgerEntry blocks ORM save(), delete(), QuerySet.update()/delete(), bulk_update()."""
        self.accrual_entry.memo = "Змінено"
        with self.assertRaises(ImmutableRecordError):
            self.accrual_entry.save()

        with self.assertRaises(ImmutableRecordError):
            self.accrual_entry.delete()

        with self.assertRaises(ImmutableRecordError):
            LedgerEntry.objects.filter(pk=self.accrual_entry.pk).update(memo="Змінено")

        with self.assertRaises(ImmutableRecordError):
            LedgerEntry.objects.filter(pk=self.accrual_entry.pk).delete()

        with self.assertRaises(ImmutableRecordError):
            LedgerEntry.objects.bulk_update([self.accrual_entry], ["memo"])

    def test_ledgerentry_raw_sql_immutability_trigger(self):
        """PostgreSQL sd_forbid_mutation trigger blocks raw SQL UPDATE and DELETE on LedgerEntry."""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE finance_ledgerentry SET amount = 999.00 WHERE id = %s",
                        [self.accrual_entry.pk],
                    )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "DELETE FROM finance_ledgerentry WHERE id = %s",
                        [self.accrual_entry.pk],
                    )

    def test_duplicate_settle_order_rejected_by_unique_constraints(self):
        """Calling settle_order twice on the same order raises IntegrityError."""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                settle_order(self.order, self.w["courier_user"])

        # Also verify partial unique index finance_ledger_order_type_unique directly
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=LedgerEntryType.PARTNER_ACCRUAL,
                    venue=self.w["venue"],
                    order=self.order,
                    amount=Decimal("425.00"),
                    created_by=self.w["courier_user"],
                    memo="Duplicate accrual attempt",
                )

    def test_ledger_check_constraints_reject_invalid_entries(self):
        """CHECK constraints reject zero amount, wrong sign, wrong party, and bad order linkage."""
        # Zero amount
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=LedgerEntryType.PARTNER_PAYOUT,
                    venue=self.w["venue"],
                    amount=Decimal("0.00"),
                    created_by=self.w["admin"],
                )

        # Positive partner_payout (must be negative when non-reversal)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=LedgerEntryType.PARTNER_PAYOUT,
                    venue=self.w["venue"],
                    amount=Decimal("10.00"),
                    created_by=self.w["admin"],
                )

        # Partner entry pointing to courier
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=LedgerEntryType.PARTNER_PAYOUT,
                    courier=self.w["courier_profile"],
                    amount=Decimal("-10.00"),
                    created_by=self.w["admin"],
                )

        # Payout with order_id (forbidden)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=LedgerEntryType.PARTNER_PAYOUT,
                    venue=self.w["venue"],
                    order=self.order,
                    amount=Decimal("-10.00"),
                    created_by=self.w["admin"],
                )

        # OrderSettlement formula CHECK violation
        order2 = create_pending_order(
            client=self.w["client"],
            venue=self.w["venue"],
            payment_method=PaymentMethod.CARD,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OrderSettlement.objects.create(
                    order=order2,
                    outcome=SettlementOutcome.DELIVERED,
                    payment_method=PaymentMethod.CARD,
                    items_total=Decimal("500.00"),
                    delivery_fee=Decimal("80.00"),
                    commission_percent=Decimal("15.00"),
                    commission_amount=Decimal("70.00"),  # Wrong: must be 75.00
                    partner_amount=Decimal("430.00"),
                    courier_amount=Decimal("80.00"),
                    cash_collected=Decimal("0.00"),
                )

    def test_reversal_validation_db_trigger_and_cash_effect(self):
        """Test reason requirement, double reversal, reversal-of-reversal, mirror trigger, and cash."""
        payout = record_partner_payout(
            self.w["venue"], Decimal("200.00"), self.w["admin"], memo="Тестова виплата"
        )

        # Blank reason rejected by service
        with self.assertRaises(ValidationFailed):
            reverse_entry(payout.pk, self.w["admin"], reason="   ")

        # Valid reversal
        rev = reverse_entry(payout.pk, self.w["admin"], reason="Помилкова виплата")
        self.assertEqual(rev.amount, Decimal("200.00"))
        self.assertEqual(rev.reversal_of_id, payout.pk)

        # Second reversal of same entry rejected by service
        with self.assertRaises(ValidationFailed):
            reverse_entry(payout.pk, self.w["admin"], reason="Повторне сторно")

        # Second reversal at DB level rejected by UNIQUE(reversal_of_id)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=payout.entry_type,
                    venue=self.w["venue"],
                    amount=-payout.amount,
                    reversal_of=payout,
                    created_by=self.w["admin"],
                    memo="Direct DB duplicate reversal",
                )

        # Reversing a reversal rejected by service and by DB trigger
        with self.assertRaises(ValidationFailed):
            reverse_entry(rev.pk, self.w["admin"], reason="Сторно на сторно")

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=rev.entry_type,
                    venue=self.w["venue"],
                    amount=-rev.amount,
                    reversal_of=rev,
                    created_by=self.w["admin"],
                    memo="Direct DB reversal of reversal",
                )

        # Non-mirror reversal (wrong amount) rejected by finance_ledger_reversal_guard trigger
        payout2 = record_partner_payout(
            self.w["venue"], Decimal("100.00"), self.w["admin"], memo="Виплата 2"
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LedgerEntry.objects.create(
                    entry_type=payout2.entry_type,
                    venue=self.w["venue"],
                    amount=Decimal("50.00"),  # Wrong: must be +100.00
                    reversal_of=payout2,
                    created_by=self.w["admin"],
                    memo="Wrong amount reversal",
                )

        # Cash handover reversal restores courier cash_on_hand accurately
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("580.00"))
        handover = accept_courier_cash(
            self.w["courier_profile"], Decimal("580.00"), self.w["admin"]
        )
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("80.00"))

        reverse_entry(handover.pk, self.w["admin"], reason="Помилкове приймання готівки")
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("580.00"))
        self.assertEqual(get_courier_balance(self.w["courier_profile"]), Decimal("-500.00"))
        assert_courier_identity(self, self.w["courier_profile"])
        assert_platform_control_identity(self)

    def test_raw_sql_reversal_guard_and_order_linked_reversal(self):
        """Hit PostgreSQL triggers directly via raw SQL for reversal-of-reversal & non-mirror reversals."""
        payout = record_partner_payout(
            self.w["venue"], Decimal("150.00"), self.w["admin"], memo="Виплата SQL-тест"
        )
        rev = reverse_entry(payout.pk, self.w["admin"], reason="Сторно для SQL-перевірки")

        raw_insert_sql = """
            INSERT INTO finance_ledgerentry
                (operation_id, entry_type, venue_id, courier_id, amount, order_id, reversal_of_id, created_by_id, memo)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """

        # 1. Raw SQL reversal of a reversal -> blocked by finance_ledger_reversal_guard
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        raw_insert_sql,
                        [
                            uuid.uuid4(),
                            rev.entry_type,
                            self.w["venue"].pk,
                            None,
                            Decimal("-150.00"),
                            None,
                            rev.pk,
                            self.w["admin"].pk,
                            "Raw SQL reversal of reversal",
                        ],
                    )

        # 2. Raw SQL non-mirror reversals (wrong amount, wrong order_id, wrong entry_type) -> blocked
        payout2 = record_partner_payout(
            self.w["venue"], Decimal("100.00"), self.w["admin"], memo="Виплата SQL 2"
        )
        bad_payloads = [
            # Wrong magnitude (+99.99 instead of +100.00)
            (payout2.entry_type, self.w["venue"].pk, None, Decimal("99.99"), None, payout2.pk),
            # Wrong party / entry_type
            (
                LedgerEntryType.PARTNER_ACCRUAL,
                self.w["venue"].pk,
                None,
                Decimal("-100.00"),
                self.order.pk,
                payout2.pk,
            ),
            # Non-mirror order_id on order-linked accrual
            (
                LedgerEntryType.PARTNER_ACCRUAL,
                self.w["venue"].pk,
                None,
                Decimal("-425.00"),
                None,
                self.accrual_entry.pk,
            ),
        ]
        for entry_type, venue_id, courier_id, amount, order_id, rev_of_id in bad_payloads:
            with self.subTest(entry_type=entry_type, amount=amount, order_id=order_id):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute(
                                raw_insert_sql,
                                [
                                    uuid.uuid4(),
                                    entry_type,
                                    venue_id,
                                    courier_id,
                                    amount,
                                    order_id,
                                    rev_of_id,
                                    self.w["admin"].pk,
                                    "Raw SQL non-mirror attempt",
                                ],
                            )

        # 3. Raw SQL duplicate non-reversal partner_accrual for same order -> blocked by partial unique index
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        raw_insert_sql,
                        [
                            uuid.uuid4(),
                            LedgerEntryType.PARTNER_ACCRUAL,
                            self.w["venue"].pk,
                            None,
                            Decimal("425.00"),
                            self.order.pk,
                            None,
                            self.w["admin"].pk,
                            "Raw SQL duplicate accrual",
                        ],
                    )

        # 4. Valid reversal of an order-linked entry (courier_cash_collected) is allowed by partial index
        cash_collected_entry = LedgerEntry.objects.get(
            order=self.order, entry_type=LedgerEntryType.COURIER_CASH_COLLECTED
        )
        rev_cash = reverse_entry(
            cash_collected_entry.pk,
            self.w["admin"],
            reason="Тестове сторно готівкового нарахування",
        )
        self.assertEqual(rev_cash.amount, Decimal("580.00"))
        self.assertEqual(rev_cash.order_id, self.order.pk)
        self.assertEqual(get_courier_cash_on_hand(self.w["courier_profile"]), Decimal("0.00"))
