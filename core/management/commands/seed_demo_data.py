"""Idempotent management command seeding realistic Kyiv demo data via service layer.

All domain entities, orders, FSM transitions, financial settlements, payouts,
handovers, netting, reversals, debts, reviews, feedbacks, support tickets, and
finance requests are created strictly through the service layer so all DB
constraints, PostgreSQL triggers, AST architectural rules, and the global
platform financial identity hold unconditionally at any time of day or night
in `Europe/Kyiv`.
"""

from __future__ import annotations

import io
import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.utils import timezone
from PIL import Image, ImageDraw

from accounts.models import CourierProfile, User, UserRole
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    update_client_delivery_address,
    verify_user,
)
from catalog.models import (
    MenuItem,
    MenuSection,
    Modifier,
    ModifierGroup,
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
    set_accepting_orders,
    set_venue_commission_override,
    update_working_hours,
)
from core.management.commands._seed_catalog_data import (
    CATEGORY_SPECS,
    CLIENT_SPECS,
    COURIER_SPECS,
    VENUE_SPECS,
)
from core.models import PlatformSettings, SupportTicket, TicketCategory, TicketStatus
from core.services import (
    create_support_ticket,
    resolve_support_ticket,
    take_support_ticket_in_progress,
)
from core.timeutils import KYIV_TZ, kyiv_now
from courier.services import (
    accept_order,
    deliver_order,
    fail_delivery,
    pickup_order,
    refuse_order,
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
)
from finance.selectors import (
    get_courier_balance,
    get_courier_cash_on_hand,
    get_venue_balance,
)
from finance.services import (
    accept_cash_with_netting,
    accept_courier_cash,
    approve_finance_request,
    close_debt_by_admin,
    create_courier_finance_request,
    create_partner_payout_request,
    pay_debt_by_client,
    record_courier_payout,
    record_partner_payout,
    reject_finance_request,
    reverse_entry,
    write_off_debt,
)
from orders.cart_services import add_to_cart, clear_cart
from orders.checkout_services import create_order_from_cart
from orders.constants import OrderStatus, PaymentMethod, ReasonCode
from orders.feedback_services import submit_order_feedback
from orders.models import CourierReview, Order, OrderFeedback, VenueReview
from orders.review_services import submit_courier_review, submit_venue_review
from orders.services import (
    admin_cancel_order,
    cancel_order_by_client,
    cancel_order_by_partner,
    confirm_order,
    expire_order_if_overdue,
    mark_order_ready,
    reject_order,
)

DEMO_ORDER_NAMESPACE = uuid.UUID("7f3b5492-3c8c-4c36-9f91-5d90a9d41e21")

# Standard demo credentials documented in README.md.
ADMIN_EMAIL = "admin@smartdelivery.local"
ADMIN_PASSWORD = "AdminPass123!"
PARTNER_PASSWORD = "PartnerPass123!"
COURIER_PASSWORD = "CourierPass123!"
CLIENT_PASSWORD = "ClientPass123!"

CATEGORY_COLORS: dict[str, tuple[int, int, int]] = {
    slug: rgb for _, slug, _, rgb in CATEGORY_SPECS
}

SEED_VENUE_ASSETS_DIR = Path(__file__).resolve().parent / "seed_assets" / "venues"

VENUE_LOGO_ASSETS: dict[str, str] = {
    "pizza": "venue_01_napoli_pizza.jpg",
    "wok": "venue_02_night_wok_ramen.jpg",
    "market": "venue_03_fresh_market.jpg",
    "pharmacy": "venue_04_health_pharmacy.jpg",
    "pending": "venue_05_morning_coffee.jpg",
    "burger24": "venue_07_kyiv_burger.jpg",
    "sushi24": "venue_08_tokyo_sushi.jpg",
    "pharma_left": "venue_09_pulse_pharmacy.jpg",
    "minimarket": "venue_10_express_gastronom.jpg",
    "nightpizza": "venue_11_evening_rome_pizza.jpg",
    "nightgrill": "venue_12_smoke_coal_grill.jpg",
    "trattoria": "venue_13_bella_roma.jpg",
    "streetburger": "venue_14_smash_burger_podil.jpg",
    "kyivbistro": "venue_15_borsch_varenyky.jpg",
    "puzata": "venue_16_ukrainian_kitchen.jpg",
    "bakery": "venue_17_bread_croissant.jpg",
    "coffee_podil": "venue_18_specialty_coffee_podil.jpg",
    "petshop": "venue_19_lapka_petshop.jpg",
    "flowers_paused": "venue_20_flora_flowers.jpg",
    "bistro_paused": "venue_21_bistro_provence.jpg",
    "pending_sushi": "venue_22_osaka_sushi.jpg",
    "pending_market": "venue_23_farm_shop.jpg",
}


def _demo_token(key: str) -> uuid.UUID:
    return uuid.uuid5(DEMO_ORDER_NAMESPACE, key)


def _all_day_schedule() -> list[dict]:
    return [
        {
            "weekday": day,
            "mode": WorkingHoursMode.ALL_DAY,
            "opens_at": None,
            "closes_at": None,
        }
        for day in Weekday.values
    ]


def _hours_schedule(opens: time, closes: time) -> list[dict]:
    return [
        {
            "weekday": day,
            "mode": WorkingHoursMode.HOURS,
            "opens_at": opens,
            "closes_at": closes,
        }
        for day in Weekday.values
    ]


def _kyiv_open_dt(hour: int, minute: int = 0) -> datetime:
    """Return a timezone-aware datetime today in Europe/Kyiv at the given local hour."""
    today = kyiv_now().date()
    return datetime(today.year, today.month, today.day, hour, minute, tzinfo=KYIV_TZ)


def _generate_venue_logo_png(key: str, base_rgb: tuple[int, int, int]) -> bytes:
    """Generate a lightweight, deterministic local PNG badge for a venue (no HTTP calls)."""
    r, g, b = base_rgb
    # Deterministic slight accent shift per venue key
    seed = sum(ord(ch) for ch in key) % 30
    bg = (max(0, r - seed), max(0, g - seed // 2), min(255, b + seed))
    accent = (min(255, r + 45), min(255, g + 45), min(255, b + 45))

    img = Image.new("RGB", (320, 200), color=bg)
    draw = ImageDraw.Draw(img)
    # Soft geometric circles & central badge
    draw.ellipse((-40, -40, 140, 140), fill=accent)
    draw.ellipse((210, 80, 370, 240), fill=(max(0, r - 25), max(0, g - 25), max(0, b - 25)))
    draw.rounded_rectangle((112, 52, 208, 148), radius=24, fill=(255, 255, 255))
    draw.rounded_rectangle((128, 68, 192, 132), radius=16, fill=bg)
    draw.ellipse((146, 86, 174, 114), fill=(255, 255, 255))

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


class Command(BaseCommand):
    help = "Ідемпотентно наповнює БД масштабними реалістичними даними SmartDelivery (Київ)."

    def handle(self, *args, **options) -> None:
        settings_obj = PlatformSettings.load()
        admin = self._ensure_admin()
        if settings_obj.updated_by_id is None:
            settings_obj.updated_by = admin
            settings_obj.save(update_fields=["updated_by", "updated_at"])

        categories = self._ensure_categories()
        venues = self._ensure_venues_and_menus(admin, categories)
        couriers = self._ensure_couriers(admin)
        clients = self._ensure_clients()

        created_orders, order_map = self._ensure_demo_orders(admin, venues, couriers, clients)
        self._ensure_financial_operations(admin, venues, couriers, order_map)
        self._ensure_reviews_and_feedback(order_map)
        self._ensure_support_tickets(admin, clients, venues, couriers, order_map)
        self._ensure_finance_requests(admin, venues, couriers)
        self._finalize_courier_online_states(couriers)

        self.stdout.write(
            self.style.SUCCESS(
                "Демонстраційні дані SmartDelivery готові: "
                f"категорій={VenueCategory.objects.filter(is_active=True).count()}, "
                f"закладів={Venue.objects.count()}, "
                f"користувачів={User.objects.count()}, "
                f"замовлень={Order.objects.count()} "
                f"(створено за цей запуск: {created_orders})."
            )
        )

    # ------------------------------------------------------------------
    # 1. Single Admin Preservation
    # ------------------------------------------------------------------

    def _ensure_admin(self) -> User:
        existing = (
            User.objects.filter(role=UserRole.ADMIN, is_staff=True, is_active=True)
            .order_by("id")
            .first()
        )
        if existing is not None:
            return existing
        return User.objects.create_superuser(
            email=ADMIN_EMAIL,
            password=ADMIN_PASSWORD,
            full_name="Адміністратор SmartDelivery",
            phone="+380671000001",
        )

    # ------------------------------------------------------------------
    # 2. Categories (8 rich Ukrainian categories)
    # ------------------------------------------------------------------

    def _ensure_categories(self) -> dict[str, VenueCategory]:
        result: dict[str, VenueCategory] = {}
        for name, slug, sort_order, _rgb in CATEGORY_SPECS:
            cat, created = VenueCategory.objects.get_or_create(
                slug=slug,
                defaults={"name": name, "sort_order": sort_order, "is_active": True},
            )
            if not created and (cat.name != name or cat.sort_order != sort_order or not cat.is_active):
                cat.name = name
                cat.sort_order = sort_order
                cat.is_active = True
                cat.save(update_fields=["name", "sort_order", "is_active"])
            result[slug] = cat
        return result

    # ------------------------------------------------------------------
    # 3. 22 Kyiv Venues + Menus + Modifiers + Stop-lists + Local PNG Logos
    # ------------------------------------------------------------------

    def _ensure_section(self, venue: Venue, actor: User, name: str, sort_order: int) -> MenuSection:
        section = MenuSection.objects.filter(venue=venue, name=name).first()
        if section is None:
            section = create_menu_section(venue, actor=actor, name=name, sort_order=sort_order)
        return section

    def _ensure_item(
        self,
        section: MenuSection,
        actor: User,
        *,
        name: str,
        price: Decimal,
        description: str = "",
        is_available: bool = True,
        sort_order: int = 0,
    ) -> MenuItem:
        item = MenuItem.objects.filter(section=section, name=name).first()
        if item is None:
            item = create_menu_item(
                section,
                actor=actor,
                name=name,
                price=price,
                description=description,
                is_available=is_available,
                sort_order=sort_order,
            )
        return item

    def _ensure_mod_group(
        self,
        item: MenuItem,
        actor: User,
        *,
        name: str,
        selection_type: str,
        is_required: bool,
        sort_order: int = 0,
    ) -> ModifierGroup:
        group = ModifierGroup.objects.filter(menu_item=item, name=name).first()
        if group is None:
            group = create_modifier_group(
                item,
                actor=actor,
                name=name,
                selection_type=selection_type,
                is_required=is_required,
                sort_order=sort_order,
            )
        return group

    def _ensure_modifier(
        self,
        group: ModifierGroup,
        actor: User,
        *,
        name: str,
        price_delta: Decimal,
        is_available: bool = True,
        sort_order: int = 0,
    ) -> Modifier:
        mod = Modifier.objects.filter(group=group, name=name).first()
        if mod is None:
            mod = create_modifier(
                group,
                actor=actor,
                name=name,
                price_delta=price_delta,
                is_available=is_available,
                sort_order=sort_order,
            )
        return mod

    def _ensure_venue_logo(self, venue: Venue, venue_key: str, category_slug: str) -> None:
        """Assign curated .jpg logo from seed_assets/venues/ (with PNG fallback), idempotently."""
        asset_name = VENUE_LOGO_ASSETS.get(venue_key)
        asset_path = SEED_VENUE_ASSETS_DIR / asset_name if asset_name else None
        has_curated_asset = asset_path is not None and asset_path.is_file()

        current_name = Path(venue.logo.name).name if venue.logo else ""
        is_legacy_seed_png = current_name.startswith("seed_") and current_name.endswith(".png")

        if venue.logo and not is_legacy_seed_png:
            return

        if has_curated_asset and asset_path is not None:
            if is_legacy_seed_png:
                venue.logo.delete(save=False)
            venue.logo.save(
                asset_name,
                ContentFile(asset_path.read_bytes()),
                save=True,
            )
            return

        if not venue.logo:
            png_bytes = _generate_venue_logo_png(venue_key, CATEGORY_COLORS[category_slug])
            venue.logo.save(
                f"seed_{venue_key}.png",
                ContentFile(png_bytes),
                save=True,
            )

    def _ensure_venues_and_menus(
        self,
        admin: User,
        categories: dict[str, VenueCategory],
    ) -> dict[str, dict]:
        bundle: dict[str, dict] = {}
        for spec in VENUE_SPECS:
            category = categories[spec["category_slug"]]
            owner = User.objects.filter(email=spec["email"]).first()
            if owner is None:
                owner = register_partner(
                    email=spec["email"],
                    password=PARTNER_PASSWORD,
                    full_name=spec["owner_name"],
                    phone=spec["phone"],
                    venue_data={
                        "category": category,
                        "name": spec["name"],
                        "description": spec["description"],
                        "phone": spec["phone"],
                        "address_text": spec["address_text"],
                        "latitude": spec["latitude"],
                        "longitude": spec["longitude"],
                        "min_order_amount": spec["min_order_amount"],
                        "default_prep_minutes": spec["default_prep_minutes"],
                        "payout_details": spec["payout_details"],
                    },
                )
            if spec["verified"] and not owner.is_verified:
                owner = verify_user(owner, actor=admin)

            venue = Venue.objects.get(owner=owner)
            # Align existing venue category/operational defaults smoothly
            update_fields: list[str] = []
            if venue.category_id != category.pk:
                venue.category = category
                update_fields.append("category")
            if spec["payout_details"] and not venue.payout_details:
                venue.payout_details = spec["payout_details"]
                update_fields.append("payout_details")
            if spec["min_order_amount"] is not None and venue.min_order_amount is None:
                venue.min_order_amount = spec["min_order_amount"]
                update_fields.append("min_order_amount")
            if update_fields:
                venue.save(update_fields=[*update_fields, "updated_at"])

            # Local venue logo: prefer curated .jpg from seed_assets/venues/, fallback to generated PNG.
            self._ensure_venue_logo(venue, spec["key"], spec["category_slug"])

            if spec["schedule_kind"] == "all_day":
                schedule = _all_day_schedule()
            else:
                schedule = _hours_schedule(spec["opens_at"], spec["closes_at"])
            update_working_hours(venue, actor=admin, schedule_entries=schedule)

            if spec["commission_override"] is not None:
                venue = set_venue_commission_override(
                    venue,
                    actor=admin,
                    commission_percent_override=spec["commission_override"],
                )

            if venue.is_accepting_orders != spec["is_accepting_orders"]:
                venue = set_accepting_orders(
                    venue,
                    actor=admin,
                    is_accepting_orders=spec["is_accepting_orders"],
                )

            # Build menu sections, items, modifier groups, modifiers
            actor = owner if owner.is_verified else admin
            items_by_name: dict[str, MenuItem] = {}
            mods_by_item: dict[str, dict[str, Modifier]] = {}
            for sec_idx, (sec_name, item_specs) in enumerate(spec["sections"], start=1):
                section = self._ensure_section(venue, actor, sec_name, sec_idx)
                for item_idx, (
                    item_name,
                    price,
                    desc,
                    is_avail,
                    mod_groups,
                ) in enumerate(item_specs, start=1):
                    item = self._ensure_item(
                        section,
                        actor,
                        name=item_name,
                        price=price,
                        description=desc,
                        is_available=is_avail,
                        sort_order=item_idx,
                    )
                    items_by_name[item_name] = item
                    mods_map: dict[str, Modifier] = {}
                    for grp_idx, grp_spec in enumerate(mod_groups, start=1):
                        grp = self._ensure_mod_group(
                            item,
                            actor,
                            name=grp_spec["name"],
                            selection_type=grp_spec["selection_type"],
                            is_required=grp_spec["is_required"],
                            sort_order=grp_idx,
                        )
                        for mod_idx, (m_name, m_delta, m_avail) in enumerate(
                            grp_spec["modifiers"], start=1
                        ):
                            mod = self._ensure_modifier(
                                grp,
                                actor,
                                name=m_name,
                                price_delta=m_delta,
                                is_available=m_avail,
                                sort_order=mod_idx,
                            )
                            mods_map[m_name] = mod
                    mods_by_item[item_name] = mods_map

            bundle[spec["key"]] = {
                "owner": owner,
                "venue": venue,
                "items": items_by_name,
                "mods": mods_by_item,
                "schedule_kind": spec["schedule_kind"],
            }

        # Deactivate empty legacy categories (e.g. `restaurants`) if no venue points to them
        for legacy_slug in ("restaurants", "stores"):
            legacy_cat = VenueCategory.objects.filter(slug=legacy_slug).first()
            if legacy_cat is not None and not Venue.objects.filter(category=legacy_cat).exists():
                if legacy_cat.is_active:
                    legacy_cat.is_active = False
                    legacy_cat.save(update_fields=["is_active"])

        return bundle

    # ------------------------------------------------------------------
    # 4. 14 Couriers (11 verified: 8 online, 3 offline; 3 unverified)
    # ------------------------------------------------------------------

    def _ensure_couriers(self, admin: User) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for spec in COURIER_SPECS:
            user = User.objects.filter(email=spec["email"]).first()
            if user is None:
                user = register_courier(
                    email=spec["email"],
                    password=COURIER_PASSWORD,
                    full_name=spec["full_name"],
                    phone=spec["phone"],
                    transport_type=spec["transport"],
                )
            if spec["verified"] and not user.is_verified:
                user = verify_user(user, actor=admin)
            profile = CourierProfile.objects.get(user=user)
            if spec["payout_details"] and not profile.payout_details:
                profile.payout_details = spec["payout_details"]
                profile.save(update_fields=["payout_details"])
            # Bring verified couriers online during seeding so historical deliveries can run
            if spec["verified"] and not profile.is_online:
                set_courier_online_status(user, True)
                profile.refresh_from_db()
            result[spec["key"]] = {
                "user": user,
                "profile": profile,
                "final_online": spec["final_online"],
                "verified": spec["verified"],
            }
        return result

    def _finalize_courier_online_states(self, couriers: dict[str, dict]) -> None:
        for data in couriers.values():
            if not data["verified"]:
                continue
            profile = CourierProfile.objects.get(user=data["user"])
            target_online = data["final_online"]
            if profile.is_online != target_online:
                set_courier_online_status(data["user"], target_online)

    # ------------------------------------------------------------------
    # 5. 18 Clients across Kyiv districts
    # ------------------------------------------------------------------

    def _ensure_clients(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for spec in CLIENT_SPECS:
            user = User.objects.filter(email=spec["email"]).first()
            if user is None:
                user = register_client(
                    email=spec["email"],
                    password=CLIENT_PASSWORD,
                    full_name=spec["full_name"],
                    phone=spec["phone"],
                )
            update_client_delivery_address(
                user,
                delivery_lat=spec["lat"],
                delivery_lng=spec["lng"],
                delivery_address_text=spec["address"],
                delivery_entrance=spec["entrance"],
                delivery_floor=spec["floor"],
                delivery_apartment=spec["apartment"],
                delivery_intercom=spec["intercom"],
                courier_notes=spec["notes"],
            )
            result[spec["key"]] = {
                "user": user,
                "lat": spec["lat"],
                "lng": spec["lng"],
                "address": spec["address"],
            }
        return result

    # ------------------------------------------------------------------
    # 6. Order Placement & Full Lifecycle Orchestration (52 Orders)
    # ------------------------------------------------------------------

    def _place_demo_order(
        self,
        *,
        token_key: str,
        client_data: dict,
        venue_data: dict,
        lines: list[tuple[str, list[str], int]],
        payment_method: str,
        comment: str,
        open_now: datetime | None = None,
        cash_change_from: Decimal | None = None,
    ) -> tuple[Order, bool]:
        token = _demo_token(token_key)
        existing = Order.objects.filter(checkout_token=token).first()
        if existing is not None:
            return existing, False

        client = client_data["user"]
        clear_cart(client)
        for item_name, mod_names, qty in lines:
            item = venue_data["items"][item_name]
            mod_ids = [venue_data["mods"][item_name][mn].pk for mn in mod_names]
            add_to_cart(
                client,
                menu_item_id=item.pk,
                modifier_ids=mod_ids,
                quantity=qty,
            )

        return create_order_from_cart(
            client,
            checkout_token=token,
            payment_method=payment_method,
            address_lat=client_data["lat"],
            address_lng=client_data["lng"],
            address_text=client_data["address"],
            contact_phone=client.phone or "+380501000301",
            comment=comment,
            cash_change_from=cash_change_from,
            session=None,
            now=open_now,
        )

    def _deliver_full(
        self,
        order: Order,
        partner: User,
        courier_user: User,
        *,
        cash_received: bool,
        prep_minutes: int = 25,
    ) -> Order:
        confirm_order(order.pk, partner, estimated_prep_minutes=prep_minutes)
        mark_order_ready(order.pk, partner)
        accept_order(order.pk, courier_user)
        pickup_order(order.pk, courier_user)
        order.refresh_from_db()
        deliver_order(
            order.pk,
            courier_user,
            cash_received=cash_received,
            delivery_pin=order.delivery_pin,
            require_pin=True,
        )
        order.refresh_from_db()
        return order

    def _fail_full(
        self,
        order: Order,
        partner: User,
        courier_user: User,
        *,
        reason_code: str,
        reason_text: str,
    ) -> Order:
        confirm_order(order.pk, partner)
        mark_order_ready(order.pk, partner)
        accept_order(order.pk, courier_user)
        pickup_order(order.pk, courier_user)
        fail_delivery(
            order.pk,
            courier_user,
            reason_code=reason_code,
            reason_text=reason_text,
        )
        order.refresh_from_db()
        return order

    def _ensure_demo_orders(
        self,
        admin: User,
        venues: dict[str, dict],
        couriers: dict[str, dict],
        clients: dict[str, dict],
    ) -> tuple[int, dict[str, Order]]:
        created_count = 0
        orders: dict[str, Order] = {}

        day_open = _kyiv_open_dt(14, 0)
        night_open = _kyiv_open_dt(21, 30)

        def open_time_for(v_key: str) -> datetime | None:
            kind = venues[v_key]["schedule_kind"]
            if kind == "daytime":
                return day_open
            if kind == "night":
                return night_open
            return None

        # --- Preserved original 6 demo tokens (compatible with live DB & existing tests) ---
        o1, created = self._place_demo_order(
            token_key="demo-order-1-card-delivered",
            client_data=clients["client1"],
            venue_data=venues["pizza"],
            lines=[
                ("Піца Маргарита", ["40 см", "Подвійний сир"], 2),
                ("Кола 0.5 л", [], 2),
            ],
            payment_method=PaymentMethod.CARD,
            comment="Домофон 24, прошу подзвонити за 5 хвилин.",
        )
        if created:
            created_count += 1
            self._deliver_full(o1, venues["pizza"]["owner"], couriers["courier1"]["user"], cash_received=False)
        orders["o1"] = o1

        o2, created = self._place_demo_order(
            token_key="demo-order-2-cash-delivered",
            client_data=clients["client1"],
            venue_data=venues["market"],
            lines=[
                ("Фруктовий набір 1.5 кг", [], 1),
                ("Зернова кава 250 г", [], 1),
                ("Круасан вершковий", [], 2),
            ],
            payment_method=PaymentMethod.CASH,
            comment="Решта з 1000 грн, будь ласка.",
            cash_change_from=Decimal("1000.00"),
        )
        if created:
            created_count += 1
            self._deliver_full(o2, venues["market"]["owner"], couriers["courier1"]["user"], cash_received=True, prep_minutes=15)
        orders["o2"] = o2

        o3, created = self._place_demo_order(
            token_key="demo-order-3-cash-failed-debt",
            client_data=clients["client2"],
            venue_data=venues["pharmacy"],
            lines=[
                ("Домашня міні-аптечка", [], 1),
                ("Вітамін C 500 мг (30 табл.)", [], 1),
            ],
            payment_method=PaymentMethod.CASH,
            comment="Офіс 12, другий поверх.",
        )
        if created:
            created_count += 1
            self._fail_full(
                o3,
                venues["pharmacy"]["owner"],
                couriers["courier1"]["user"],
                reason_code=ReasonCode.CLIENT_UNREACHABLE,
                reason_text="Клієнт не відповідав на дзвінки протягом 15 хвилин.",
            )
        orders["o3"] = o3

        o4, created = self._place_demo_order(
            token_key="demo-order-4-processing-queue",
            client_data=clients["client1"],
            venue_data=venues["pizza"],
            lines=[
                ("Піца Діавола", ["30 см"], 1),
                ("Кола 0.5 л", [], 1),
            ],
            payment_method=PaymentMethod.CARD,
            comment="Без гострого соусу окремо.",
        )
        if created:
            created_count += 1
            confirm_order(o4.pk, venues["pizza"]["owner"])
            mark_order_ready(o4.pk, venues["pizza"]["owner"])
        orders["o4"] = o4

        o5, created = self._place_demo_order(
            token_key="demo-order-5-in-delivery",
            client_data=clients["client1"],
            venue_data=venues["market"],
            lines=[
                ("Зернова кава 250 г", [], 1),
                ("Круасан вершковий", [], 3),
            ],
            payment_method=PaymentMethod.CASH,
            comment="Зустріну біля шлагбаума.",
        )
        if created:
            created_count += 1
            confirm_order(o5.pk, venues["market"]["owner"])
            mark_order_ready(o5.pk, venues["market"]["owner"])
            accept_order(o5.pk, couriers["courier2"]["user"])
            pickup_order(o5.pk, couriers["courier2"]["user"])
        orders["o5"] = o5

        o6, created = self._place_demo_order(
            token_key="demo-order-6-pending-partner",
            client_data=clients["client1"],
            venue_data=venues["pizza"],
            lines=[("Піца Маргарита", ["30 см"], 1)],
            payment_method=PaymentMethod.CASH,
            comment="Прошу покласти серветки.",
        )
        if created:
            created_count += 1
        orders["o6"] = o6

        # --- 25 New DELIVERED orders across all venue types, districts, and couriers ---
        delivered_specs: list[tuple[str, str, str, str, str, list, str]] = [
            # key, client, venue, courier, payment, lines, comment
            ("d07", "client3", "wok", "courier1", PaymentMethod.CARD, [("Рамен зі свининою", ["Гострий", "Додаткове яйце"], 2), ("Гьодза зі свининою (6 шт)", [], 1)], "Поділ, без зайвих приборів."),
            ("d08", "client4", "burger24", "courier3", PaymentMethod.CARD, [("Київський Класік Бургер", ["Medium", "Сир чеддер", "Хрусткий бекон"], 2), ("Картопля фрі велика", [], 2)], "Покладіть, будь ласка, 2 пакетики кетчупу."),
            ("d09", "client5", "sushi24", "courier4", PaymentMethod.CARD, [("Сет Токіо (24 шт)", ["Додатковий соєвий соус"], 1), ("Місо суп із лососем", [], 2)], "Оболонь, зателефонуйте біля під'їзду."),
            ("d10", "client6", "minimarket", "courier6", PaymentMethod.CASH, [("Філе лосося слабосолене 180 г", [], 2), ("Авокадо Хасс (2 шт)", [], 1), ("Сік апельсиновий прямого віджиму 1 л", [], 2)], "Оплата готівкою, без решти."),
            ("d11", "client7", "trattoria", "courier6", PaymentMethod.CARD, [("Піца Капрічоза", ["40 см"], 1), ("Паста Карбонара класична", [], 2)], "Лук'янівка, домофон 33#."),
            ("d12", "client8", "kyivbistro", "courier7", PaymentMethod.CASH, [("Український борщ із пампушками", ["Класична зі сметаною"], 2), ("Котлета по-київськи з пюре", [], 2), ("Узвар домашній 0.5 л", [], 2)], "Солом'янка, прошу запакувати гарячим."),
            ("d13", "client9", "puzata", "courier7", PaymentMethod.CARD, [("Бізнес-ланч Домашній", [], 2), ("Бограч закарпатський", [], 1)], "Голосієво, обід в офіс."),
            ("d14", "client10", "bakery", "courier8", PaymentMethod.CARD, [("Круасан із лососем та авокадо", [], 2), ("Капучино 250 мл", ["Вівсяне", "Солона карамель"], 2), ("Чізкейк Сан-Себастьян", [], 1)], "Теремки, каву гарячою."),
            ("d15", "client11", "pharma_left", "courier9", PaymentMethod.CASH, [("Омега-3 1000 мг (60 капс.)", [], 1), ("Електролітний комплекс (10 саше)", [], 2), ("Крем-бальзам із пантенолом 75 мл", [], 1)], "Лівобережна, ЖК Галактика."),
            ("d16", "client12", "pizza", "courier9", PaymentMethod.CARD, [("Піца Чотири Сири", ["40 см"], 2), ("Салат Цезар із куркою", [], 1), ("Лимонад цитрусовий 0.5 л", [], 2)], "Центр, офіс 4."),
            ("d17", "client13", "coffee_podil", "courier10", PaymentMethod.CARD, [("Авокадо-тост із яйцем пашот", [], 2), ("Лате Солона Карамель 300 мл", ["Кокосове"], 2)], "Сніданок біля ботсаду."),
            ("d18", "client14", "nightpizza", "courier10", PaymentMethod.CASH, [("Римська Пепероні", ["40 см", "Подвійний сир"], 2), ("Брускети з томатами та песто (4 шт)", [], 1)], "Вечірнє замовлення, готівка."),
            ("d19", "client7", "nightgrill", "courier11", PaymentMethod.CARD, [("Свинячі ребра BBQ 450 г", ["Гострий"], 2), ("Кукурудза на грилі з вершковим маслом", [], 2), ("Квас крафтовий 0.5 л", [], 2)], "Гриль на вечерю."),
            ("d20", "client6", "petshop", "courier11", PaymentMethod.CARD, [("Корм сухий для котів Лосось 1.5 кг", [], 1), ("Наповнювач тофу зелений чай 6 л", [], 1), ("Крем-ласощі для котів (5 стіків)", [], 2)], "Позняки, доставка зоотоварів."),
            ("d21", "client3", "streetburger", "courier1", PaymentMethod.CARD, [("Дабл Смаш Чіз", ["Сир чеддер", "Хрусткий бекон"], 2), ("Цибулеві кільця в паніровці", [], 2)], "Поділ, код воріт 1450."),
            ("d22", "client4", "pizza", "courier3", PaymentMethod.CASH, [("Піца Прошуто Фунгі", ["40 см"], 2), ("Фокача з розмарином", [], 1)], "Печерськ, оплата готівкою."),
            ("d23", "client5", "sushi24", "courier4", PaymentMethod.CARD, [("Філадельфія Класік з лососем", ["Навчальні палички"], 2), ("Зелений Дракон з вугром", [], 1)], "Оболонь, без васабі."),
            ("d24", "client12", "pharmacy", "courier8", PaymentMethod.CARD, [("Вітамін D3 2000 МО (60 капс.)", [], 2), ("Магній B6 Антистрес (50 табл.)", [], 1)], "Прорізна, офіс 4."),
            ("d25", "client13", "burger24", "courier9", PaymentMethod.CARD, [("Дабл Бекон Чізбургер", ["Well Done", "Соус барбекю"], 2), ("Батат фрі з пармезаном", [], 2), ("Мілкшейк солона карамель", [], 2)], "Бульвар Шевченка."),
            ("d26", "client14", "wok", "courier10", PaymentMethod.CARD, [("Пад Тай із креветками", ["Лагідний"], 2), ("Спрінг-роли з овочами", [], 2)], "Саксаганського, вечірня доставка."),
            ("d27", "client8", "market", "courier11", PaymentMethod.CARD, [("Фруктовий набір 1.5 кг", [], 2), ("Сир Гауда нарізка 200 г", [], 2), ("Молоко фермерське 2.5% 1 л", [], 2)], "Солом'янка, продукти додому."),
            ("d28", "client11", "minimarket", "courier7", PaymentMethod.CASH, [("Набір для сніданку (яйця, тости, масло)", [], 2), ("Горіховий мікс преміум 200 г", [], 1)], "Лівобережна, готівкою."),
            # Courier 5 delivers 3 large CASH orders so cash_on_hand >= 2000.00 (cash limit reached!)
            ("d29_c5_cash1", "client5", "sushi24", "courier5", PaymentMethod.CASH, [("Сет Токіо (24 шт)", [], 1), ("Том Ям із морепродуктами", ["Гострий"], 1)], "Велика компанія на Оболоні, готівка."),
            ("d30_c5_cash2", "client4", "burger24", "courier5", PaymentMethod.CASH, [("Трюфельний Бургер", ["Medium"], 2), ("Батат фрі з пармезаном", [], 2)], "Печерськ, готівка без решти."),
            ("d31_c5_cash3", "client6", "petshop", "courier5", PaymentMethod.CASH, [("Корм для малих порід Індичка 2 кг", [], 1), ("Корм сухий для котів Лосось 1.5 кг", [], 1)], "Позняки, готівка кур'єру."),
        ]
        for key, c_key, v_key, k_key, p_method, lines, comment in delivered_specs:
            order, created = self._place_demo_order(
                token_key=f"seed-v2-{key}",
                client_data=clients[c_key],
                venue_data=venues[v_key],
                lines=lines,
                payment_method=p_method,
                comment=comment,
                open_now=open_time_for(v_key),
            )
            if created:
                created_count += 1
                self._deliver_full(
                    order,
                    venues[v_key]["owner"],
                    couriers[k_key]["user"],
                    cash_received=(p_method == PaymentMethod.CASH),
                )
            orders[key] = order

        # --- Order demonstrating T10 (courier6 refuses before pickup -> courier7 delivers) ---
        o_t10, created = self._place_demo_order(
            token_key="seed-v2-d32-t10-refuse-redeliver",
            client_data=clients["client12"],
            venue_data=venues["pizza"],
            lines=[("Піца Маргарита", ["40 см", "Пепероні"], 2), ("Кола 0.5 л", [], 2)],
            payment_method=PaymentMethod.CARD,
            comment="Офіс 4, прошу гарячою.",
        )
        if created:
            created_count += 1
            confirm_order(o_t10.pk, venues["pizza"]["owner"], estimated_prep_minutes=20)
            mark_order_ready(o_t10.pk, venues["pizza"]["owner"])
            accept_order(o_t10.pk, couriers["courier6"]["user"])
            refuse_order(o_t10.pk, couriers["courier6"]["user"], reason_text="Пробило камеру велосипеда біля Майдану")
            accept_order(o_t10.pk, couriers["courier7"]["user"])
            pickup_order(o_t10.pk, couriers["courier7"]["user"])
            o_t10.refresh_from_db()
            deliver_order(o_t10.pk, couriers["courier7"]["user"], cash_received=False, delivery_pin=o_t10.delivery_pin)
        orders["d32_t10"] = o_t10

        # --- 6 CANCELLED orders across ALL cancellation types (T2, T3, T4, T7, T8, T15) ---
        # T3: Client cancel (card -> refunded)
        o_c_client, created = self._place_demo_order(
            token_key="seed-v2-cancel-client-t3",
            client_data=clients["client3"],
            venue_data=venues["pizza"],
            lines=[("Піца Діавола", ["30 см"], 1)],
            payment_method=PaymentMethod.CARD,
            comment="Помилилась адресою.",
        )
        if created:
            created_count += 1
            cancel_order_by_client(o_c_client.pk, clients["client3"]["user"], reason_text="Змінилися плани")
        orders["c_client"] = o_c_client

        # T2: Partner reject (card -> refunded)
        o_c_reject, created = self._place_demo_order(
            token_key="seed-v2-cancel-partner-t2",
            client_data=clients["client4"],
            venue_data=venues["burger24"],
            lines=[("Трюфельний Бургер", ["Medium"], 2)],
            payment_method=PaymentMethod.CARD,
            comment="Без цибулі.",
        )
        if created:
            created_count += 1
            reject_order(o_c_reject.pk, venues["burger24"]["owner"], reason_text="Закінчився трюфельний соус на кухні")
        orders["c_reject"] = o_c_reject

        # T7: Partner cancel after confirmation (cash -> unpaid)
        o_c_pcancel, created = self._place_demo_order(
            token_key="seed-v2-cancel-partner-t7",
            client_data=clients["client5"],
            venue_data=venues["sushi24"],
            lines=[("Зелений Дракон з вугром", [], 1)],
            payment_method=PaymentMethod.CASH,
            comment="Доставка до 2-го під'їзду.",
        )
        if created:
            created_count += 1
            confirm_order(o_c_pcancel.pk, venues["sushi24"]["owner"])
            cancel_order_by_partner(
                o_c_pcancel.pk,
                venues["sushi24"]["owner"],
                reason_text="Аварійне вимкнення електроенергії на кухні",
            )
        orders["c_pcancel"] = o_c_pcancel

        # T15: Admin cancel in_delivery (card -> refunded, zero financial records)
        o_c_admin, created = self._place_demo_order(
            token_key="seed-v2-cancel-admin-t15",
            client_data=clients["client13"],
            venue_data=venues["market"],
            lines=[("Овочевий кошик 2 кг", [], 1), ("Молоко фермерське 2.5% 1 л", [], 2)],
            payment_method=PaymentMethod.CARD,
            comment="Біля ботсаду.",
        )
        if created:
            created_count += 1
            confirm_order(o_c_admin.pk, venues["market"]["owner"])
            mark_order_ready(o_c_admin.pk, venues["market"]["owner"])
            accept_order(o_c_admin.pk, couriers["courier8"]["user"])
            pickup_order(o_c_admin.pk, couriers["courier8"]["user"])
            admin_cancel_order(
                o_c_admin.pk,
                admin,
                reason_text="Форс-мажор під час доставки: пошкоджено пакування в дорозі",
            )
        orders["c_admin"] = o_c_admin

        # T4: Partner confirmation timeout (card -> refunded)
        o_c_t4, created = self._place_demo_order(
            token_key="seed-v2-cancel-timeout-t4",
            client_data=clients["client14"],
            venue_data=venues["pharmacy"],
            lines=[("Антисептик-спрей 100 мл", [], 2)],
            payment_method=PaymentMethod.CARD,
            comment="Терміново.",
        )
        if created:
            created_count += 1
            expire_order_if_overdue(o_c_t4.pk, now=timezone.now() + timedelta(hours=2))
        orders["c_t4"] = o_c_t4

        # T8: Courier search timeout (cash -> unpaid)
        o_c_t8, created = self._place_demo_order(
            token_key="seed-v2-cancel-timeout-t8",
            client_data=clients["client11"],
            venue_data=venues["pharma_left"],
            lines=[("Фіточай Імбир-Малина (20 пак.)", [], 2)],
            payment_method=PaymentMethod.CASH,
            comment="Пізній вечір.",
        )
        if created:
            created_count += 1
            confirm_order(o_c_t8.pk, venues["pharma_left"]["owner"])
            expire_order_if_overdue(o_c_t8.pk, now=timezone.now() + timedelta(hours=3))
        orders["c_t8"] = o_c_t8

        # --- 6 New DELIVERY_FAILED orders (1 card + 5 cash: 2 more open debts + 1 client paid + 1 admin paid + 1 written off) ---
        # Failed CARD (no debt, partner & courier still earn)
        o_f_card, created = self._place_demo_order(
            token_key="seed-v2-failed-card",
            client_data=clients["client14"],
            venue_data=venues["burger24"],
            lines=[("Кріспі Чікен Бургер", ["Сир чеддер"], 1), ("Картопля фрі велика", [], 1)],
            payment_method=PaymentMethod.CARD,
            comment="Олімпійська.",
        )
        if created:
            created_count += 1
            self._fail_full(
                o_f_card,
                venues["burger24"]["owner"],
                couriers["courier6"]["user"],
                reason_code=ReasonCode.CLIENT_UNREACHABLE,
                reason_text="Клієнт не вийшов на зв'язок після 3 дзвінків і 15 хв очікування.",
            )
        orders["f_card"] = o_f_card

        # Failed CASH -> OPEN debt on client15
        o_f_open2, created = self._place_demo_order(
            token_key="seed-v2-failed-cash-open-c15",
            client_data=clients["client15"],
            venue_data=venues["pizza"],
            lines=[("Піца Чотири Сири", ["30 см"], 1), ("Лимонад цитрусовий 0.5 л", [], 1)],
            payment_method=PaymentMethod.CASH,
            comment="Басейна, 12.",
        )
        if created:
            created_count += 1
            self._fail_full(
                o_f_open2,
                venues["pizza"]["owner"],
                couriers["courier7"]["user"],
                reason_code=ReasonCode.CLIENT_REFUSED,
                reason_text="Клієнт відмовився оплачувати замовлення готівкою при отриманні.",
            )
        orders["f_open2"] = o_f_open2

        # Failed CASH -> OPEN debt on client16
        o_f_open3, created = self._place_demo_order(
            token_key="seed-v2-failed-cash-open-c16",
            client_data=clients["client16"],
            venue_data=venues["sushi24"],
            lines=[("Каліфорнія з креветкою", [], 2)],
            payment_method=PaymentMethod.CASH,
            comment="Оболонська набережна.",
        )
        if created:
            created_count += 1
            self._fail_full(
                o_f_open3,
                venues["sushi24"]["owner"],
                couriers["courier4"]["user"],
                reason_code=ReasonCode.WRONG_ADDRESS,
                reason_text="Вказано неіснуючий номер квартири, телефон поза зоною.",
            )
        orders["f_open3"] = o_f_open3

        # Failed CASH -> PAID by client demo card (`client17`), followed by a new delivered order!
        o_f_paid_client, created = self._place_demo_order(
            token_key="seed-v2-failed-cash-paid-client17",
            client_data=clients["client17"],
            venue_data=venues["market"],
            lines=[("Фруктовий набір 1.5 кг", [], 1), ("Круасан вершковий", [], 2)],
            payment_method=PaymentMethod.CASH,
            comment="КПІ, під'їзд 3.",
        )
        if created:
            created_count += 1
            self._fail_full(
                o_f_paid_client,
                venues["market"]["owner"],
                couriers["courier1"]["user"],
                reason_code=ReasonCode.CLIENT_UNREACHABLE,
                reason_text="Телефон був розряджений під час доставки.",
            )
            debt_c17 = ClientDebt.objects.get(order=o_f_paid_client)
            pay_debt_by_client(debt_c17.pk, clients["client17"]["user"])
        orders["f_paid_client"] = o_f_paid_client

        # New successful order by client17 AFTER repaying debt!
        o_c17_after, created = self._place_demo_order(
            token_key="seed-v2-d33-client17-after-repay",
            client_data=clients["client17"],
            venue_data=venues["market"],
            lines=[("Зернова кава 250 г", [], 1), ("Чіабата оливкова", [], 2)],
            payment_method=PaymentMethod.CARD,
            comment="Дякую, борг погасила, тепер оплачую карткою!",
        )
        if created:
            created_count += 1
            self._deliver_full(o_c17_after, venues["market"]["owner"], couriers["courier1"]["user"], cash_received=False)
        orders["d33_after_repay"] = o_c17_after

        # Failed CASH -> PAID manually by admin (`client18`)
        o_f_paid_admin, created = self._place_demo_order(
            token_key="seed-v2-failed-cash-paid-admin-c18",
            client_data=clients["client18"],
            venue_data=venues["minimarket"],
            lines=[("Вода мінеральна 6 х 1.5 л", [], 1), ("Авокадо Хасс (2 шт)", [], 1)],
            payment_method=PaymentMethod.CASH,
            comment="Срібнокільська, 12.",
        )
        if created:
            created_count += 1
            self._fail_full(
                o_f_paid_admin,
                venues["minimarket"]["owner"],
                couriers["courier6"]["user"],
                reason_code=ReasonCode.CLIENT_UNREACHABLE,
                reason_text="Домофон не працював, зв'язок зник.",
            )
            debt_c18_paid = ClientDebt.objects.get(order=o_f_paid_admin)
            close_debt_by_admin(
                debt_c18_paid.pk,
                admin,
                note="Клієнт компенсував заборгованість переказом за реквізитами.",
            )
        orders["f_paid_admin"] = o_f_paid_admin

        # Failed CASH -> WRITTEN OFF by admin (`client18`, platform loss W)
        o_f_writeoff, created = self._place_demo_order(
            token_key="seed-v2-failed-cash-writeoff-c18",
            client_data=clients["client18"],
            venue_data=venues["minimarket"],
            lines=[("Набір для сніданку (яйця, тости, масло)", [], 1)],
            payment_method=PaymentMethod.CASH,
            comment="Срібнокільська, 12.",
        )
        if created:
            created_count += 1
            self._fail_full(
                o_f_writeoff,
                venues["minimarket"]["owner"],
                couriers["courier7"]["user"],
                reason_code=ReasonCode.WRONG_ADDRESS,
                reason_text="Збій геокодування точки на карті під час тривоги.",
            )
            debt_c18_wo = ClientDebt.objects.get(order=o_f_writeoff)
            write_off_debt(
                debt_c18_wo.pk,
                admin,
                reason="Списано на користь клієнта через підтверджений технічний збій геокодування.",
            )
        orders["f_writeoff"] = o_f_writeoff

        # --- LIVE ACTIVE ORDERS (24/7 venues so valid at ANY hour of day/night) ---
        # 2 more `pending_partner` orders (total 3 with o6)
        o_p2, created = self._place_demo_order(
            token_key="seed-v2-live-pending-burger24",
            client_data=clients["client4"],
            venue_data=venues["burger24"],
            lines=[("Дабл Бекон Чізбургер", ["Medium", "Сир чеддер"], 1), ("Картопля фрі велика", [], 1)],
            payment_method=PaymentMethod.CARD,
            comment="Очікую підтвердження від кухні.",
        )
        if created:
            created_count += 1
        orders["live_pending_2"] = o_p2

        o_p3, created = self._place_demo_order(
            token_key="seed-v2-live-pending-sushi24",
            client_data=clients["client5"],
            venue_data=venues["sushi24"],
            lines=[("Філадельфія Класік з лососем", ["Додатковий соєвий соус"], 2)],
            payment_method=PaymentMethod.CASH,
            comment="Решта з 1000 грн.",
            cash_change_from=Decimal("1000.00"),
        )
        if created:
            created_count += 1
        orders["live_pending_3"] = o_p3

        # 4 more `processing` orders in courier queue (total 5 with o4: mix ready_at & cooking, card & cash)
        proc_specs = [
            ("live_proc_ready_cash", "client12", "burger24", PaymentMethod.CASH, [("Київський Класік Бургер", ["Well Done"], 2), ("Мілкшейк солона карамель", [], 1)], True, "Готово на видачі, готівка."),
            ("live_proc_cook_card1", "client3", "pizza", PaymentMethod.CARD, [("Піца Чотири Сири", ["40 см"], 1), ("Салат Цезар із куркою", [], 1)], False, "Ще готується в печі."),
            ("live_proc_cook_cash", "client6", "minimarket", PaymentMethod.CASH, [("Філе лосося слабосолене 180 г", [], 1), ("Сік апельсиновий прямого віджиму 1 л", [], 1)], False, "Збирають пакет у маркеті."),
            ("live_proc_cook_card2", "client11", "pharma_left", PaymentMethod.CARD, [("Омега-3 1000 мг (60 капс.)", [], 1), ("Пластирі бактерицидні набір 40 шт", [], 1)], False, "Аптека комплектує замовлення."),
        ]
        for key, c_key, v_key, pm, lines, mark_ready_flag, comment in proc_specs:
            ord_obj, created = self._place_demo_order(
                token_key=f"seed-v2-{key}",
                client_data=clients[c_key],
                venue_data=venues[v_key],
                lines=lines,
                payment_method=pm,
                comment=comment,
            )
            if created:
                created_count += 1
                confirm_order(ord_obj.pk, venues[v_key]["owner"], estimated_prep_minutes=20)
                if mark_ready_flag:
                    mark_order_ready(ord_obj.pk, venues[v_key]["owner"])
            orders[key] = ord_obj

        # 2 `courier_assigned` orders (courier3 not-ready, courier8 ready_at set)
        o_ca1, created = self._place_demo_order(
            token_key="seed-v2-live-assigned-c3",
            client_data=clients["client13"],
            venue_data=venues["pizza"],
            lines=[("Піца Прошуто Фунгі", ["30 см"], 2), ("Кола 0.5 л", [], 2)],
            payment_method=PaymentMethod.CARD,
            comment="Кур'єр вже прямує до закладу.",
        )
        if created:
            created_count += 1
            confirm_order(o_ca1.pk, venues["pizza"]["owner"], estimated_prep_minutes=25)
            accept_order(o_ca1.pk, couriers["courier3"]["user"])
        orders["live_assigned_1"] = o_ca1

        o_ca2, created = self._place_demo_order(
            token_key="seed-v2-live-assigned-c8",
            client_data=clients["client14"],
            venue_data=venues["pharmacy"],
            lines=[("Домашня міні-аптечка", [], 1), ("Термометр електронний", [], 1)],
            payment_method=PaymentMethod.CASH,
            comment="Замовлення готове до забору кур'єром.",
        )
        if created:
            created_count += 1
            confirm_order(o_ca2.pk, venues["pharmacy"]["owner"], estimated_prep_minutes=15)
            mark_order_ready(o_ca2.pk, venues["pharmacy"]["owner"])
            accept_order(o_ca2.pk, couriers["courier8"]["user"])
        orders["live_assigned_2"] = o_ca2

        # 1 more `in_delivery` order (courier4; total 2 with o5 on courier2)
        o_ind2, created = self._place_demo_order(
            token_key="seed-v2-live-indelivery-c4",
            client_data=clients["client5"],
            venue_data=venues["sushi24"],
            lines=[("Сет Токіо (24 шт)", ["Імбир та васабі+"], 1)],
            payment_method=PaymentMethod.CARD,
            comment="Кур'єр у дорозі, код під'їзду 112#.",
        )
        if created:
            created_count += 1
            confirm_order(o_ind2.pk, venues["sushi24"]["owner"], estimated_prep_minutes=25)
            mark_order_ready(o_ind2.pk, venues["sushi24"]["owner"])
            accept_order(o_ind2.pk, couriers["courier4"]["user"])
            pickup_order(o_ind2.pk, couriers["courier4"]["user"])
        orders["live_indelivery_2"] = o_ind2

        return created_count, orders

    # ------------------------------------------------------------------
    # 7. Full Financial Operations (Payouts, Handovers, Netting, Reversals)
    # ------------------------------------------------------------------

    def _ensure_financial_operations(
        self,
        admin: User,
        venues: dict[str, dict],
        couriers: dict[str, dict],
        orders: dict[str, Order],
    ) -> None:
        # 1. Partner payouts (incl. 1 mistaken payout -> mirror reversal -> corrected payout!)
        v_pizza = venues["pizza"]["venue"]
        memo_wrong_p = "[SEED] Помилкова виплата Піца Неаполь (буде сторновано)"
        if not LedgerEntry.objects.filter(venue=v_pizza, memo=memo_wrong_p).exists():
            bal = get_venue_balance(v_pizza)
            if bal >= Decimal("500.00"):
                wrong_entry = record_partner_payout(v_pizza, Decimal("500.00"), admin, memo=memo_wrong_p)
                reverse_entry(
                    wrong_entry.pk,
                    admin,
                    reason="Сторно: помилково вказано суму 500 грн замість 300 грн.",
                )
                record_partner_payout(
                    v_pizza,
                    Decimal("300.00"),
                    admin,
                    memo="[SEED] Планова виплата Піца Неаполь (скоригована)",
                )

        for v_key, amount_str, memo in (
            ("burger24", "400.00", "[SEED] Щотижнева виплата Київський Бургер 24/7"),
            ("sushi24", "600.00", "[SEED] Щотижнева виплата Токіо Експрес Суші"),
            ("market", "350.00", "[SEED] Щотижнева виплата Свіжий Маркет 24/7"),
            ("wok", "300.00", "[SEED] Щотижнева виплата Нічний Вок & Рамен"),
        ):
            venue = venues[v_key]["venue"]
            if not LedgerEntry.objects.filter(venue=venue, memo=memo).exists():
                bal = get_venue_balance(venue)
                amt = Decimal(amount_str)
                if bal >= amt:
                    record_partner_payout(venue, amt, admin, memo=memo)

        # 2. Courier 1: partial cash handover keeping cash_on_hand > 0.00 (as required by tests!)
        cp1 = couriers["courier1"]["profile"]
        memo_c1_ho = "[SEED] Часткова здача готівки Дмитром Шевченком"
        if not LedgerEntry.objects.filter(courier=cp1, memo=memo_c1_ho).exists():
            cash1 = get_courier_cash_on_hand(cp1)
            if cash1 > Decimal("200.00"):
                accept_courier_cash(cp1, Decimal("150.00"), admin, memo=memo_c1_ho)

        # 3. Courier 6: Cash handover WITH NETTING (retained > 0)
        cp6 = couriers["courier6"]["profile"]
        memo_c6_net = "[SEED] Інкасація готівки із взаємозаліком (retained > 0)"
        if not LedgerEntry.objects.filter(courier=cp6, memo=memo_c6_net).exists():
            cash6 = get_courier_cash_on_hand(cp6)
            if cash6 >= Decimal("200.00"):
                retained = Decimal("80.00")
                counted = cash6 - retained
                accept_cash_with_netting(
                    cp6,
                    counted=counted,
                    retained=retained,
                    admin=admin,
                    memo=memo_c6_net,
                )

        # 4. Courier 7: Cash handover WITH NETTING (retained == 0 -> partial handover only)
        cp7 = couriers["courier7"]["profile"]
        memo_c7_part = "[SEED] Часткова інкасація готівки без утримання (retained == 0)"
        if not LedgerEntry.objects.filter(courier=cp7, memo=memo_c7_part).exists():
            cash7 = get_courier_cash_on_hand(cp7)
            if cash7 >= Decimal("300.00"):
                accept_cash_with_netting(
                    cp7,
                    counted=Decimal("250.00"),
                    retained=Decimal("0.00"),
                    admin=admin,
                    memo=memo_c7_part,
                )

        # 5. Courier 9: Full cash handover + mistaken payout reversed via mirror reversal + clean payout
        cp9 = couriers["courier9"]["profile"]
        memo_c9_ho = "[SEED] Повна здача готівки Назаром Гнатюком"
        if not LedgerEntry.objects.filter(courier=cp9, memo=memo_c9_ho).exists():
            cash9 = get_courier_cash_on_hand(cp9)
            if cash9 > Decimal("0.00"):
                accept_courier_cash(cp9, cash9, admin, memo=memo_c9_ho)

        memo_c9_wrong_pay = "[SEED] Помилкова виплата кур'єру (дубль — сторновано)"
        if not LedgerEntry.objects.filter(courier=cp9, memo=memo_c9_wrong_pay).exists():
            bal9 = get_courier_balance(cp9)
            if bal9 >= Decimal("100.00"):
                wrong_c_entry = record_courier_payout(cp9, Decimal("100.00"), admin, memo=memo_c9_wrong_pay)
                reverse_entry(
                    wrong_c_entry.pk,
                    admin,
                    reason="Сторно: помилково обрано не ту картку отримувача.",
                )
                record_courier_payout(
                    cp9,
                    Decimal("100.00"),
                    admin,
                    memo="[SEED] Виплата кур'єру на коректні реквізити",
                )

        # 6. Courier 11: Regular payout
        cp11 = couriers["courier11"]["profile"]
        memo_c11_pay = "[SEED] Виплата винагороди Юрію Романюку"
        if not LedgerEntry.objects.filter(courier=cp11, memo=memo_c11_pay).exists():
            bal11 = get_courier_balance(cp11)
            if bal11 >= Decimal("100.00"):
                record_courier_payout(cp11, Decimal("100.00"), admin, memo=memo_c11_pay)

    # ------------------------------------------------------------------
    # 8. Reviews (VenueReview, CourierReview) & OrderFeedback
    # ------------------------------------------------------------------

    def _ensure_reviews_and_feedback(self, orders: dict[str, Order]) -> None:
        venue_review_specs = [
            ("o1", 5, "Чудова хрустка піца, приїхала гарячою та запашною!"),
            ("o2", 5, "Свіжі круасани та якісні продукти, усе охайно запаковано."),
            ("d07", 5, "Найсмачніший нічний рамен на Подолі, бульйон неймовірний."),
            ("d08", 5, "Соковиті бургери, котлета саме medium як просив!"),
            ("d09", 4, "Свіжі роли, гарна подача, трішки затримали пакування."),
            ("d10", 5, "Усе свіже, лосось і авокадо супер якості."),
            ("d11", 5, "Справжня італійська паста та римська піца, дуже смачно!"),
            ("d12", 5, "Борщ із пампушками — як удома, порції великі."),
            ("d13", 4, "Смачний ситний обід, бограч приїхав гарячим."),
            ("d14", 5, "Мигдальні круасани та капучино на вівсяному молоці — топ!"),
            ("d15", 5, "Швидко зібрали аптечне замовлення, все з належними строками."),
            ("d16", 5, "Піца Чотири Сири та лимонад — замовляємо в офіс постійно."),
            ("d17", 5, "Чудовий сніданок, яйце пашот ідеальне."),
            ("d18", 4, "Смачна римська пепероні, але хотілось трохи більше соусу."),
            ("d19", 5, "Ребра BBQ просто тануть у роті!"),
            ("d20", 5, "Кіт у захваті, корм привезли за 30 хвилин."),
            ("d21", 5, "Хрусткі смаш-бургери на Подолі — найкращі в місті."),
            ("d22", 3, "Піца смачна, але фокача вже встигла трохи охолонути."),
            ("d23", 5, "Зелений Дракон із вугром — дуже щедра начинка."),
            ("d32_t10", 5, "Попри зміну кур'єра піца приїхала гарячою, дякую!"),
        ]
        for o_key, rating, comment in venue_review_specs:
            order = orders.get(o_key)
            if order is None or order.status != OrderStatus.DELIVERED:
                continue
            if not VenueReview.objects.filter(order=order).exists():
                submit_venue_review(order.pk, order.client, rating=rating, comment=comment)

        courier_review_specs = [
            ("o1", 5, "Дуже ввічливий і пунктуальний кур'єр, привіз без затримок."),
            ("o2", 5, "Швидка доставка, решту підготував заздалегідь. Дякую!"),
            ("d07", 5, "Блискавична вечірня доставка на велосипеді!"),
            ("d08", 5, "Замовлення доїхало ідеально гарячим, кур'єр привітний."),
            ("d09", 5, "Акуратна доставка суші, нічого не перевернулось."),
            ("d10", 5, "Усе чітко за інструкцією, зателефонував заздалегідь."),
            ("d11", 4, "Доставив вчасно, ввічливий."),
            ("d12", 5, "Термосумка супер, борщ киплячий!"),
            ("d13", 5, "Швидко знайшов вхід в офіс, рекомендую."),
            ("d14", 5, "Кава не розлилася, усе акуратно."),
            ("d15", 5, "Дякую за оперативність із ліками!"),
            ("d16", 5, "Приємний кур'єр, доставка на 10/10."),
            ("d17", 5, "Пунктуально та з посмішкою."),
            ("d19", 5, "Доставив ребра гарячими попри затори."),
            ("d20", 5, "Підняв важкий пакет із кормом прямо до дверей."),
            ("d21", 5, "Швидко знайшов двір на Подолі."),
            ("d29_c5_cash1", 5, "Ввічливий кур'єр, швидко привіз великий сет."),
            ("d32_t10", 5, "Дякую Тарасу, що оперативно підхопив замовлення!"),
        ]
        for o_key, rating, comment in courier_review_specs:
            order = orders.get(o_key)
            if order is None or order.status != OrderStatus.DELIVERED or not order.courier_id:
                continue
            if not CourierReview.objects.filter(order=order).exists():
                submit_courier_review(order.pk, order.client, rating=rating, comment=comment)

        feedback_specs = [
            ("o1", True, "Піца приїхала гарячою, все супер!"),
            ("d07", True, "Ідеальний нічний перекус, сервіс на висоті."),
            ("d08", True, "Бургери та фрі дуже смачні."),
            ("d09", True, "Суші свіжі, доставка швидка."),
            ("d12", True, "Борщ і котлета — просто 5 із 5."),
            ("d14", True, "Капучино й круасан чудові!"),
            ("d19", True, "Ребра BBQ — замовлятиму ще."),
            ("d20", True, "Дуже зручно замовляти зоотовари поруч."),
            ("d22", False, "Фокача була ледь теплою, прошу перевірити термоупаковку."),
            ("d18", False, "Замало серветок поклали в пакет, хоча піца смачна."),
        ]
        for o_key, is_satisfied, comment in feedback_specs:
            order = orders.get(o_key)
            if order is None or order.status != OrderStatus.DELIVERED:
                continue
            if not OrderFeedback.objects.filter(order=order).exists():
                submit_order_feedback(order.pk, order.client, is_satisfied=is_satisfied, comment=comment)

    # ------------------------------------------------------------------
    # 9. Support Tickets (open, in_progress, resolved, urgent courier_emergency)
    # ------------------------------------------------------------------

    def _ensure_support_tickets(
        self,
        admin: User,
        clients: dict[str, dict],
        venues: dict[str, dict],
        couriers: dict[str, dict],
        orders: dict[str, Order],
    ) -> None:
        # 1. Preserved OPEN debt dispute from client2
        o3 = orders.get("o3")
        c2 = clients["client2"]["user"]
        if o3 is not None:
            open_debt = ClientDebt.objects.filter(order=o3, client=c2, status=DebtStatus.OPEN).first()
            if open_debt is not None and not SupportTicket.objects.filter(author=c2, debt=open_debt).exists():
                create_support_ticket(
                    author=c2,
                    category=TicketCategory.DEBT_DISPUTE,
                    subject=f"Оскарження боргу по замовленню №{o3.pk}",
                    message="Був у дорозі без зв'язку 10 хвилин, прошу переглянути ситуацію з боргом.",
                    order_id=o3.pk,
                    debt_id=open_debt.pk,
                )

        # 2. URGENT OPEN courier_emergency ticket from courier4 on active in_delivery order
        o_ind2 = orders.get("live_indelivery_2")
        k4 = couriers["courier4"]["user"]
        if o_ind2 is not None and not SupportTicket.objects.filter(
            author=k4, category=TicketCategory.COURIER_EMERGENCY, order=o_ind2
        ).exists():
            create_support_ticket(
                author=k4,
                category=TicketCategory.COURIER_EMERGENCY,
                subject=f"Терміново: клієнт не відкриває шлагбаум (замовлення №{o_ind2.pk})",
                message="Очікую біля ЖК на Оболонському проспекті, охорона не пропускає скутер без дзвінка від клієнта.",
                order_id=o_ind2.pk,
            )

        # 3. IN_PROGRESS client delivery quality ticket on d22
        o_d22 = orders.get("d22")
        c4 = clients["client4"]["user"]
        if o_d22 is not None and not SupportTicket.objects.filter(
            author=c4, category=TicketCategory.DELIVERY_QUALITY, order=o_d22
        ).exists():
            t = create_support_ticket(
                author=c4,
                category=TicketCategory.DELIVERY_QUALITY,
                subject=f"Холодна фокача у замовленні №{o_d22.pk}",
                message="Піца була гарячою, а фокача окремо в паперовому пакеті майже холодна.",
                order_id=o_d22.pk,
            )
            take_support_ticket_in_progress(t.pk, admin)

        # 4. OPEN partner issue ticket from Pizza Napoli
        p_pizza = venues["pizza"]["owner"]
        subj_p1 = "Запит на оновлення реквізитів IBAN закладу"
        if not SupportTicket.objects.filter(author=p_pizza, subject=subj_p1).exists():
            create_support_ticket(
                author=p_pizza,
                category=TicketCategory.FINANCE_QUESTION,
                subject=subj_p1,
                message="Плануємо змінити розрахунковий рахунок ФОП з наступного місяця — підкажіть процедуру.",
            )

        # 5. IN_PROGRESS partner operational issue from Tokyo Express
        p_sushi = venues["sushi24"]["owner"]
        o_p3 = orders.get("live_pending_3")
        if o_p3 is not None and not SupportTicket.objects.filter(
            author=p_sushi, category=TicketCategory.PARTNER_ISSUE, order=o_p3
        ).exists():
            t = create_support_ticket(
                author=p_sushi,
                category=TicketCategory.PARTNER_ISSUE,
                subject=f"Уточнення готівкової решти по замовленню №{o_p3.pk}",
                message="Клієнт вказав решту з 1000 грн — чи має кур'єр розмінну купюру?",
                order_id=o_p3.pk,
            )
            take_support_ticket_in_progress(t.pk, admin)

        # 6. RESOLVED courier finance question from courier5 (about cash limit!)
        k5 = couriers["courier5"]["user"]
        subj_k5 = "Досягнуто ліміт готівки — узгодження інкасації"
        if not SupportTicket.objects.filter(author=k5, subject=subj_k5).exists():
            t = create_support_ticket(
                author=k5,
                category=TicketCategory.FINANCE_QUESTION,
                subject=subj_k5,
                message="Зібрав понад 2000 грн готівки за три замовлення, коли можна здати касу в офісі?",
            )
            resolve_support_ticket(
                t.pk,
                admin,
                admin_reply="Чекаємо вас сьогодні до 20:00 у пункті інкасації на вул. Хрещатик, 22 або подайте заявку в розділі «Фінанси».",
            )

        # 7. RESOLVED client debt dispute on client18 (linked to written-off debt!)
        o_wo = orders.get("f_writeoff")
        c18 = clients["client18"]["user"]
        if o_wo is not None:
            wo_debt = ClientDebt.objects.filter(order=o_wo, client=c18).first()
            if wo_debt is not None and not SupportTicket.objects.filter(author=c18, debt=wo_debt).exists():
                t = create_support_ticket(
                    author=c18,
                    category=TicketCategory.DEBT_DISPUTE,
                    subject=f"Помилкове геокодування по замовленню №{o_wo.pk}",
                    message="Під час тривоги GPS змістив точку на сусідній квартал, прошу списати борг.",
                    order_id=o_wo.pk,
                    debt_id=wo_debt.pk,
                )
                resolve_support_ticket(
                    t.pk,
                    admin,
                    admin_reply="Перевірили логи доставки — заборгованість списано адміністратором. Приємних замовлень!",
                )

        # 8. RESOLVED order_stuck ticket on o_t10
        o_t10 = orders.get("d32_t10")
        c12 = clients["client12"]["user"]
        if o_t10 is not None and not SupportTicket.objects.filter(
            author=c12, category=TicketCategory.ORDER_STUCK, order=o_t10
        ).exists():
            t = create_support_ticket(
                author=c12,
                category=TicketCategory.ORDER_STUCK,
                subject=f"Зміна кур'єра по замовленню №{o_t10.pk}",
                message="Бачу, що попередній кур'єр відмовився — чи довго ще чекати?",
                order_id=o_t10.pk,
            )
            resolve_support_ticket(
                t.pk,
                admin,
                admin_reply="Новий кур'єр уже забрав замовлення із закладу та успішно доставив його.",
            )

    # ------------------------------------------------------------------
    # 10. Finance Requests (pending, approved, rejected)
    # ------------------------------------------------------------------

    def _ensure_finance_requests(
        self,
        admin: User,
        venues: dict[str, dict],
        couriers: dict[str, dict],
    ) -> None:
        # 1. Preserved PENDING partner payout request (Pizza Napoli)
        v_pizza = venues["pizza"]["venue"]
        p_pizza = venues["pizza"]["owner"]
        if (
            get_venue_balance(v_pizza) >= Decimal("100.00")
            and not FinanceRequest.objects.filter(
                venue=v_pizza,
                request_type=FinanceRequestType.PARTNER_PAYOUT,
                request_status=FinanceRequestStatus.PENDING,
            ).exists()
        ):
            create_partner_payout_request(
                p_pizza,
                amount=Decimal("100.00"),
                payment_details="UA213223130000026007233566001",
            )

        # 2. PENDING courier cash handover request (courier5 at/above cash limit!)
        k5 = couriers["courier5"]["user"]
        cp5 = couriers["courier5"]["profile"]
        cash5 = get_courier_cash_on_hand(cp5)
        if (
            cash5 >= Decimal("1500.00")
            and not FinanceRequest.objects.filter(
                requester=k5,
                request_type=FinanceRequestType.CASH_HANDOVER,
                request_status=FinanceRequestStatus.PENDING,
            ).exists()
        ):
            create_courier_finance_request(
                k5,
                request_type=FinanceRequestType.CASH_HANDOVER,
                amount=Decimal("1500.00"),
                payment_details="Здача готівки сьогодні о 18:00 (перевищено ліміт 2000 грн)",
            )

        # 3. PENDING courier payout request (courier8 with positive balance from card deliveries)
        k8 = couriers["courier8"]["user"]
        cp8 = couriers["courier8"]["profile"]
        bal8 = get_courier_balance(cp8)
        if (
            bal8 >= Decimal("50.00")
            and not FinanceRequest.objects.filter(
                requester=k8,
                request_type=FinanceRequestType.COURIER_PAYOUT,
                request_status=FinanceRequestStatus.PENDING,
            ).exists()
        ):
            create_courier_finance_request(
                k8,
                request_type=FinanceRequestType.COURIER_PAYOUT,
                amount=Decimal("50.00"),
                payment_details=cp8.payout_details,
            )

        # 4. APPROVED partner payout request (Trattoria Bella Roma)
        v_trat = venues["trattoria"]["venue"]
        p_trat = venues["trattoria"]["owner"]
        if (
            get_venue_balance(v_trat) >= Decimal("200.00")
            and not FinanceRequest.objects.filter(
                venue=v_trat,
                request_type=FinanceRequestType.PARTNER_PAYOUT,
                request_status=FinanceRequestStatus.APPROVED,
            ).exists()
        ):
            req = create_partner_payout_request(
                p_trat,
                amount=Decimal("200.00"),
                payment_details=v_trat.payout_details,
            )
            approve_finance_request(req.pk, admin, admin_note="Виплачено за плановим реєстром.")

        # 5. APPROVED courier cash handover request (courier10)
        k10 = couriers["courier10"]["user"]
        cp10 = couriers["courier10"]["profile"]
        cash10 = get_courier_cash_on_hand(cp10)
        if (
            cash10 >= Decimal("200.00")
            and not FinanceRequest.objects.filter(
                requester=k10,
                request_type=FinanceRequestType.CASH_HANDOVER,
                request_status=FinanceRequestStatus.APPROVED,
            ).exists()
        ):
            req = create_courier_finance_request(
                k10,
                request_type=FinanceRequestType.CASH_HANDOVER,
                amount=Decimal("200.00"),
                payment_details="Здача готівки в офісі на Подолі",
            )
            approve_finance_request(req.pk, admin, admin_note="Готівку прийнято та перераховано.")

        # 6. REJECTED partner payout request (Borshch & Varenyky)
        v_kyiv = venues["kyivbistro"]["venue"]
        p_kyiv = venues["kyivbistro"]["owner"]
        if (
            get_venue_balance(v_kyiv) >= Decimal("150.00")
            and not FinanceRequest.objects.filter(
                venue=v_kyiv,
                request_type=FinanceRequestType.PARTNER_PAYOUT,
                request_status=FinanceRequestStatus.REJECTED,
            ).exists()
        ):
            req = create_partner_payout_request(
                p_kyiv,
                amount=Decimal("150.00"),
                payment_details="UA000000000000000000000000000 (старі реквізити)",
            )
            reject_finance_request(
                req.pk,
                admin,
                admin_note="Вказано застарілий IBAN. Оновіть реквізити у профілі закладу та подайте заявку повторно.",
            )
