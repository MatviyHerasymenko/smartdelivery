"""PostgreSQL guard triggers for OrderSettlement, LedgerEntry, and ClientDebt (02_DB_SCHEMA.md §7)."""

from django.db import migrations

CREATE_FINANCE_GUARDS_SQL = """
-- 1. Append-only protection for finance_ordersettlement using core.sd_forbid_mutation().
DROP TRIGGER IF EXISTS finance_ordersettlement_immutable ON finance_ordersettlement;
CREATE TRIGGER finance_ordersettlement_immutable
    BEFORE UPDATE OR DELETE ON finance_ordersettlement
    FOR EACH ROW
    EXECUTE FUNCTION sd_forbid_mutation();


-- 2. Append-only protection for finance_ledgerentry using core.sd_forbid_mutation().
DROP TRIGGER IF EXISTS finance_ledger_immutable ON finance_ledgerentry;
CREATE TRIGGER finance_ledger_immutable
    BEFORE UPDATE OR DELETE ON finance_ledgerentry
    FOR EACH ROW
    EXECUTE FUNCTION sd_forbid_mutation();


-- 3. Reversal integrity guard on finance_ledgerentry:
--    - original entry must exist and must NOT itself be a reversal;
--    - reversal must exactly mirror (entry_type, venue_id, courier_id, order_id)
--      and have amount = -original.amount.
CREATE OR REPLACE FUNCTION finance_ledger_reversal_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    orig finance_ledgerentry%ROWTYPE;
BEGIN
    SELECT * INTO orig FROM finance_ledgerentry WHERE id = NEW.reversal_of_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Original ledger entry % does not exist', NEW.reversal_of_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF orig.reversal_of_id IS NOT NULL THEN
        RAISE EXCEPTION 'A reversal entry cannot be reversed'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF (NEW.entry_type, NEW.venue_id, NEW.courier_id, NEW.order_id, NEW.amount)
       IS DISTINCT FROM
       (orig.entry_type, orig.venue_id, orig.courier_id, orig.order_id, -orig.amount) THEN
        RAISE EXCEPTION 'Reversal must mirror the original entry'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS finance_ledger_reversal_guard_trigger ON finance_ledgerentry;
CREATE TRIGGER finance_ledger_reversal_guard_trigger
    BEFORE INSERT ON finance_ledgerentry
    FOR EACH ROW
    WHEN (NEW.reversal_of_id IS NOT NULL)
    EXECUTE FUNCTION finance_ledger_reversal_guard();


-- 4. ClientDebt lifecycle guard on finance_clientdebt:
--    - DELETE is always forbidden;
--    - UPDATE is allowed ONLY from OLD.status = 'open';
--    - immutable identity/snapshot fields (client_id, order_id, amount, created_at)
--      cannot be modified even while open.
CREATE OR REPLACE FUNCTION finance_debt_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Client debts are never deleted'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF OLD.status <> 'open' THEN
        RAISE EXCEPTION 'Closed client debt % is immutable', OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF (NEW.client_id, NEW.order_id, NEW.amount, NEW.created_at)
       IS DISTINCT FROM
       (OLD.client_id, OLD.order_id, OLD.amount, OLD.created_at) THEN
        RAISE EXCEPTION 'Client debt immutable fields cannot be modified'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS finance_debt_guard_trigger ON finance_clientdebt;
CREATE TRIGGER finance_debt_guard_trigger
    BEFORE UPDATE OR DELETE ON finance_clientdebt
    FOR EACH ROW
    EXECUTE FUNCTION finance_debt_guard();
"""

DROP_FINANCE_GUARDS_SQL = """
DROP TRIGGER IF EXISTS finance_debt_guard_trigger ON finance_clientdebt;
DROP FUNCTION IF EXISTS finance_debt_guard();
DROP TRIGGER IF EXISTS finance_ledger_reversal_guard_trigger ON finance_ledgerentry;
DROP FUNCTION IF EXISTS finance_ledger_reversal_guard();
DROP TRIGGER IF EXISTS finance_ledger_immutable ON finance_ledgerentry;
DROP TRIGGER IF EXISTS finance_ordersettlement_immutable ON finance_ordersettlement;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0002_sql_functions"),
        ("finance", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(
            sql=CREATE_FINANCE_GUARDS_SQL,
            reverse_sql=DROP_FINANCE_GUARDS_SQL,
        ),
    ]
