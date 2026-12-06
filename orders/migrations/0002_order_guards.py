"""PostgreSQL guard triggers for orders, order snapshots, and transition log (02_DB_SCHEMA.md §6)."""

from django.db import migrations

CREATE_ORDER_GUARDS_SQL = """
-- 1. Guard trigger for orders_order:
--    - forbids DELETE;
--    - freezes final orders (delivered, cancelled, delivery_failed);
--    - restricts status changes to valid pairs from TZ Table 4.1;
--    - protects checkout snapshot fields from modification;
--    - allows courier_id changes only together with a status transition;
--    - makes ready_at write-once (cannot be cleared or overwritten).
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

    -- Checkout snapshot fields are immutable once created.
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

DROP TRIGGER IF EXISTS orders_order_guard_trigger ON orders_order;
CREATE TRIGGER orders_order_guard_trigger
    BEFORE UPDATE OR DELETE ON orders_order
    FOR EACH ROW
    EXECUTE FUNCTION orders_order_guard();


-- 2. Guard trigger for order item & modifier snapshots:
--    - forbids DELETE;
--    - allows UPDATE only when Django emulates ON DELETE SET NULL on the catalog FK
--      (menu_item_id -> NULL or modifier_id -> NULL) with all snapshot columns unchanged.
CREATE OR REPLACE FUNCTION orders_snapshot_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Order snapshot rows in "%" cannot be deleted', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    IF TG_TABLE_NAME = 'orders_orderitem' THEN
        IF (
            NEW.id, NEW.order_id, NEW.item_name, NEW.base_price,
            NEW.modifiers_price, NEW.quantity
        ) IS DISTINCT FROM (
            OLD.id, OLD.order_id, OLD.item_name, OLD.base_price,
            OLD.modifiers_price, OLD.quantity
        ) OR NOT (OLD.menu_item_id IS NOT NULL AND NEW.menu_item_id IS NULL) THEN
            RAISE EXCEPTION 'OrderItem snapshot fields are immutable'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN NEW;
    ELSIF TG_TABLE_NAME = 'orders_orderitemmodifier' THEN
        IF (
            NEW.id, NEW.order_item_id, NEW.group_name,
            NEW.modifier_name, NEW.price_delta
        ) IS DISTINCT FROM (
            OLD.id, OLD.order_item_id, OLD.group_name,
            OLD.modifier_name, OLD.price_delta
        ) OR NOT (OLD.modifier_id IS NOT NULL AND NEW.modifier_id IS NULL) THEN
            RAISE EXCEPTION 'OrderItemModifier snapshot fields are immutable'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'Unsupported table "%" for orders_snapshot_guard', TG_TABLE_NAME
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$;

DROP TRIGGER IF EXISTS orders_orderitem_snapshot_guard ON orders_orderitem;
CREATE TRIGGER orders_orderitem_snapshot_guard
    BEFORE UPDATE OR DELETE ON orders_orderitem
    FOR EACH ROW
    EXECUTE FUNCTION orders_snapshot_guard();

DROP TRIGGER IF EXISTS orders_orderitemmodifier_snapshot_guard ON orders_orderitemmodifier;
CREATE TRIGGER orders_orderitemmodifier_snapshot_guard
    BEFORE UPDATE OR DELETE ON orders_orderitemmodifier
    FOR EACH ROW
    EXECUTE FUNCTION orders_snapshot_guard();


-- 3. Append-only protection for orders_orderstatustransition using core.sd_forbid_mutation().
DROP TRIGGER IF EXISTS orders_orderstatustransition_immutable ON orders_orderstatustransition;
CREATE TRIGGER orders_orderstatustransition_immutable
    BEFORE UPDATE OR DELETE ON orders_orderstatustransition
    FOR EACH ROW
    EXECUTE FUNCTION sd_forbid_mutation();
"""

DROP_ORDER_GUARDS_SQL = """
DROP TRIGGER IF EXISTS orders_orderstatustransition_immutable ON orders_orderstatustransition;
DROP TRIGGER IF EXISTS orders_orderitemmodifier_snapshot_guard ON orders_orderitemmodifier;
DROP TRIGGER IF EXISTS orders_orderitem_snapshot_guard ON orders_orderitem;
DROP FUNCTION IF EXISTS orders_snapshot_guard();
DROP TRIGGER IF EXISTS orders_order_guard_trigger ON orders_order;
DROP FUNCTION IF EXISTS orders_order_guard();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0002_sql_functions"),
        ("orders", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(
            sql=CREATE_ORDER_GUARDS_SQL,
            reverse_sql=DROP_ORDER_GUARDS_SQL,
        ),
    ]
