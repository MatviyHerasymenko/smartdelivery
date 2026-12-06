"""Update PostgreSQL orders_order_guard() trigger to freeze new checkout snapshot fields."""

from django.db import migrations

UPDATE_ORDER_GUARD_SQL = """
CREATE OR REPLACE FUNCTION orders_order_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Orders are never deleted'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Final orders are completely immutable.
    IF OLD.status IN ('delivered', 'cancelled', 'delivery_failed') THEN
        RAISE EXCEPTION 'Order % is final and immutable', OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Status transitions must match allowed pairs from TZ Table 4.1 (roles enforced by FSM).
    IF NEW.status IS DISTINCT FROM OLD.status AND (OLD.status, NEW.status) NOT IN (
        ('pending_partner', 'processing'),
        ('pending_partner', 'cancelled'),
        ('processing', 'courier_assigned'),
        ('processing', 'cancelled'),
        ('courier_assigned', 'processing'),
        ('courier_assigned', 'in_delivery'),
        ('courier_assigned', 'cancelled'),
        ('in_delivery', 'delivered'),
        ('in_delivery', 'delivery_failed'),
        ('in_delivery', 'cancelled')
    ) THEN
        RAISE EXCEPTION 'Forbidden status change % -> %', OLD.status, NEW.status
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Checkout snapshot fields are immutable once created (including structured address & PIN).
    IF (
        NEW.checkout_token, NEW.client_id, NEW.venue_id, NEW.payment_method,
        NEW.items_total, NEW.delivery_fee, NEW.delivery_base_fee, NEW.delivery_fee_per_km,
        NEW.distance_km, NEW.commission_percent, NEW.delivery_lat, NEW.delivery_lng,
        NEW.delivery_address_text, NEW.delivery_entrance, NEW.delivery_floor,
        NEW.delivery_apartment, NEW.delivery_intercom, NEW.courier_comment,
        NEW.cash_change_from, NEW.delivery_pin, NEW.contact_phone, NEW.created_at
    ) IS DISTINCT FROM (
        OLD.checkout_token, OLD.client_id, OLD.venue_id, OLD.payment_method,
        OLD.items_total, OLD.delivery_fee, OLD.delivery_base_fee, OLD.delivery_fee_per_km,
        OLD.distance_km, OLD.commission_percent, OLD.delivery_lat, OLD.delivery_lng,
        OLD.delivery_address_text, OLD.delivery_entrance, OLD.delivery_floor,
        OLD.delivery_apartment, OLD.delivery_intercom, OLD.courier_comment,
        OLD.cash_change_from, OLD.delivery_pin, OLD.contact_phone, OLD.created_at
    ) THEN
        RAISE EXCEPTION 'Order snapshot fields are immutable'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Courier assignment may change only within a status transition (T6, T10, cancellation).
    IF NEW.courier_id IS DISTINCT FROM OLD.courier_id AND NEW.status = OLD.status THEN
        RAISE EXCEPTION 'Courier can change only within a status transition'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- Ready-for-pickup timestamp is write-once.
    IF OLD.ready_at IS NOT NULL AND NEW.ready_at IS DISTINCT FROM OLD.ready_at THEN
        RAISE EXCEPTION 'ready_at is set once'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    RETURN NEW;
END;
$$;
"""

REVERT_ORDER_GUARD_SQL = """
CREATE OR REPLACE FUNCTION orders_order_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Orders are never deleted'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF OLD.status IN ('delivered', 'cancelled', 'delivery_failed') THEN
        RAISE EXCEPTION 'Order % is final and immutable', OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF NEW.status IS DISTINCT FROM OLD.status AND (OLD.status, NEW.status) NOT IN (
        ('pending_partner', 'processing'),
        ('pending_partner', 'cancelled'),
        ('processing', 'courier_assigned'),
        ('processing', 'cancelled'),
        ('courier_assigned', 'processing'),
        ('courier_assigned', 'in_delivery'),
        ('courier_assigned', 'cancelled'),
        ('in_delivery', 'delivered'),
        ('in_delivery', 'delivery_failed'),
        ('in_delivery', 'cancelled')
    ) THEN
        RAISE EXCEPTION 'Forbidden status change % -> %', OLD.status, NEW.status
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF (
        NEW.checkout_token, NEW.client_id, NEW.venue_id, NEW.payment_method,
        NEW.items_total, NEW.delivery_fee, NEW.delivery_base_fee, NEW.delivery_fee_per_km,
        NEW.distance_km, NEW.commission_percent, NEW.delivery_lat, NEW.delivery_lng,
        NEW.delivery_address_text, NEW.contact_phone, NEW.created_at
    ) IS DISTINCT FROM (
        OLD.checkout_token, OLD.client_id, OLD.venue_id, OLD.payment_method,
        OLD.items_total, OLD.delivery_fee, OLD.delivery_base_fee, OLD.delivery_fee_per_km,
        OLD.distance_km, OLD.commission_percent, OLD.delivery_lat, OLD.delivery_lng,
        OLD.delivery_address_text, OLD.contact_phone, OLD.created_at
    ) THEN
        RAISE EXCEPTION 'Order snapshot fields are immutable'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF NEW.courier_id IS DISTINCT FROM OLD.courier_id AND NEW.status = OLD.status THEN
        RAISE EXCEPTION 'Courier can change only within a status transition'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF OLD.ready_at IS NOT NULL AND NEW.ready_at IS DISTINCT FROM OLD.ready_at THEN
        RAISE EXCEPTION 'ready_at is set once'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    RETURN NEW;
END;
$$;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0003_order_cash_change_from_order_courier_comment_and_more"),
    ]

    operations = [
        migrations.RunSQL(
            sql=UPDATE_ORDER_GUARD_SQL,
            reverse_sql=REVERT_ORDER_GUARD_SQL,
        ),
    ]
