"""PostgreSQL model, CHECK/UNIQUE constraint, and index tests for catalog (Stage 2)."""

from __future__ import annotations

from datetime import time
from decimal import Decimal

from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from accounts.models import UserRole
from accounts.services import register_partner
from catalog.models import (
    MenuItem,
    MenuSection,
    Modifier,
    ModifierGroup,
    ModifierSelectionType,
    Venue,
    VenueCategory,
    Weekday,
    WorkingHours,
    WorkingHoursMode,
)


class CatalogModelConstraintTests(TestCase):
    def setUp(self):
        self.category = VenueCategory.objects.create(
            name="Ресторани",
            slug="restaurants",
            sort_order=1,
            is_active=True,
        )
        self.partner = register_partner(
            email="model.partner@example.com",
            password="StrongPassword123!",
            full_name="Партнер Модель",
        )
        self.venue = Venue.objects.create(
            owner=self.partner,
            category=self.category,
            name="Тест Бістро",
            phone="+380501234567",
            address_text="м. Київ, вул. Хрещатик, 10",
            latitude=Decimal("50.450100"),
            longitude=Decimal("30.523400"),
        )

    def test_expected_catalog_indexes_exist_in_postgresql(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT indexname FROM pg_indexes
                WHERE schemaname = 'public'
                  AND indexname IN (
                      'catalog_venue_catalog_idx',
                      'catalog_section_venue_idx',
                      'catalog_item_section_idx',
                      'catalog_modgroup_item_idx'
                  )
                """
            )
            found = {row[0] for row in cursor.fetchall()}
        self.assertEqual(
            found,
            {
                "catalog_venue_catalog_idx",
                "catalog_section_venue_idx",
                "catalog_item_section_idx",
                "catalog_modgroup_item_idx",
            },
        )

    def test_venue_coords_phone_and_commission_checks(self):
        # Out-of-range coordinates
        for bad_lat, bad_lng in (
            (Decimal("90.000001"), Decimal("30.000000")),
            (Decimal("-90.000001"), Decimal("30.000000")),
            (Decimal("50.000000"), Decimal("180.000001")),
            (Decimal("50.000000"), Decimal("-180.000001")),
        ):
            with self.subTest(bad_lat=bad_lat, bad_lng=bad_lng):
                p = register_partner(
                    email=f"coord_{abs(hash((bad_lat, bad_lng)))}@example.com",
                    password="StrongPassword123!",
                    full_name="Партнер Координати",
                )
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        Venue.objects.create(
                            owner=p,
                            category=self.category,
                            name="Погані Координати",
                            phone="+380501234567",
                            address_text="Київ",
                            latitude=bad_lat,
                            longitude=bad_lng,
                        )

        # Invalid phone format
        p_phone = register_partner(
            email="badphone.partner@example.com",
            password="StrongPassword123!",
            full_name="Поганий Телефон",
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Venue.objects.create(
                    owner=p_phone,
                    category=self.category,
                    name="Телефон",
                    phone="0501234567",
                    address_text="Київ",
                    latitude=Decimal("50.450100"),
                    longitude=Decimal("30.523400"),
                )

        # Commission override range [0.00, 100.00] or NULL
        for bad_comm in (Decimal("-0.01"), Decimal("100.01")):
            with self.subTest(bad_comm=bad_comm):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        Venue.objects.filter(pk=self.venue.pk).update(
                            commission_percent_override=bad_comm
                        )

        for ok_comm in (None, Decimal("0.00"), Decimal("12.50"), Decimal("100.00")):
            Venue.objects.filter(pk=self.venue.pk).update(
                commission_percent_override=ok_comm
            )

    def test_working_hours_checks_and_uniqueness(self):
        # opens_at == closes_at forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WorkingHours.objects.create(
                    venue=self.venue,
                    weekday=Weekday.MONDAY,
                    mode=WorkingHoursMode.HOURS,
                    opens_at=time(10, 0),
                    closes_at=time(10, 0),
                )

        # closed / all_day with non-null times forbidden
        for mode in (WorkingHoursMode.CLOSED, WorkingHoursMode.ALL_DAY):
            with self.subTest(mode=mode):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        WorkingHours.objects.create(
                            venue=self.venue,
                            weekday=Weekday.MONDAY,
                            mode=mode,
                            opens_at=time(9, 0),
                            closes_at=time(21, 0),
                        )

        # hours with missing times forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WorkingHours.objects.create(
                    venue=self.venue,
                    weekday=Weekday.MONDAY,
                    mode=WorkingHoursMode.HOURS,
                    opens_at=time(9, 0),
                    closes_at=None,
                )

        # weekday out of 0..6 forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WorkingHours.objects.create(
                    venue=self.venue,
                    weekday=7,
                    mode=WorkingHoursMode.CLOSED,
                )

        # invalid mode forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WorkingHours.objects.create(
                    venue=self.venue,
                    weekday=Weekday.MONDAY,
                    mode="night",
                )

        # duplicate (venue, weekday) forbidden
        WorkingHours.objects.create(
            venue=self.venue,
            weekday=Weekday.MONDAY,
            mode=WorkingHoursMode.HOURS,
            opens_at=time(18, 0),
            closes_at=time(2, 0),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WorkingHours.objects.create(
                    venue=self.venue,
                    weekday=Weekday.MONDAY,
                    mode=WorkingHoursMode.CLOSED,
                )

    def test_menu_section_item_and_modifier_constraints(self):
        section = MenuSection.objects.create(venue=self.venue, name="Піца")

        # Duplicate section name in same venue
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MenuSection.objects.create(venue=self.venue, name="Піца")

        # Negative item price forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MenuItem.objects.create(
                    section=section,
                    name="Мінус ціна",
                    price=Decimal("-1.00"),
                )

        # Zero price allowed
        item = MenuItem.objects.create(
            section=section,
            name="Маргарита",
            price=Decimal("0.00"),
        )

        # Invalid modifier group selection_type forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ModifierGroup.objects.create(
                    menu_item=item,
                    name="Поганий тип",
                    selection_type="radio",
                )

        group = ModifierGroup.objects.create(
            menu_item=item,
            name="Розмір",
            selection_type=ModifierSelectionType.SINGLE,
            is_required=True,
        )

        # Duplicate group name per item forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ModifierGroup.objects.create(
                    menu_item=item,
                    name="Розмір",
                    selection_type=ModifierSelectionType.MULTIPLE,
                )

        # Negative price_delta forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Modifier.objects.create(
                    group=group,
                    name="Знижка",
                    price_delta=Decimal("-5.00"),
                )

        Modifier.objects.create(group=group, name="30 см", price_delta=Decimal("0.00"))
        # Duplicate modifier name per group forbidden
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Modifier.objects.create(
                    group=group,
                    name="30 см",
                    price_delta=Decimal("10.00"),
                )
