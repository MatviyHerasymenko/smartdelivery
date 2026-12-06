"""Shared PostgreSQL helper function sd_forbid_mutation() for append-only logs."""

from django.db import migrations


CREATE_SD_FORBID_MUTATION_SQL = """
-- Universal guard function preventing UPDATE/DELETE on append-only tables
-- (OrderStatusTransition, OrderSettlement, LedgerEntry).
CREATE OR REPLACE FUNCTION sd_forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Table "%" is append-only: % is forbidden', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$;
"""

DROP_SD_FORBID_MUTATION_SQL = """
DROP FUNCTION IF EXISTS sd_forbid_mutation();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(
            sql=CREATE_SD_FORBID_MUTATION_SQL,
            reverse_sql=DROP_SD_FORBID_MUTATION_SQL,
        ),
    ]
