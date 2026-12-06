"""Catalog, venue, working hours, menu, and modifier models (02_DB_SCHEMA.md §4 & §9.4)."""

from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Q

from core.validators import validate_image_file, validate_ua_phone


class VenueCategory(models.Model):
    """Top-level classification for venues (e.g., Restaurants, Groceries, Pharmacies)."""

    name = models.CharField("Назва категорії", max_length=100, unique=True)
    slug = models.SlugField("Слаг", max_length=100, unique=True)
    sort_order = models.PositiveSmallIntegerField("Порядок сортування", default=0)
    is_active = models.BooleanField("Активна", default=True)

    class Meta:
        verbose_name = "Категорія закладів"
        verbose_name_plural = "Категорії закладів"
        ordering = ("sort_order", "name")

    def __str__(self) -> str:
        return self.name


class Venue(models.Model):
    """Partner venue (one-to-one with a partner user account)."""

    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="venue",
        verbose_name="Власник (партнер)",
    )
    category = models.ForeignKey(
        VenueCategory,
        on_delete=models.PROTECT,
        related_name="venues",
        verbose_name="Категорія",
    )
    name = models.CharField("Назва закладу", max_length=150)
    description = models.TextField("Опис", blank=True, default="")
    phone = models.CharField(
        "Контактний телефон",
        max_length=13,
        validators=[validate_ua_phone],
    )
    logo = models.ImageField(
        "Логотип",
        upload_to="venues/logos/",
        blank=True,
        default="",
        validators=[validate_image_file],
    )
    address_text = models.CharField("Адреса закладу", max_length=255)
    latitude = models.DecimalField("Широта", max_digits=9, decimal_places=6)
    longitude = models.DecimalField("Довгота", max_digits=9, decimal_places=6)
    is_active = models.BooleanField("Активний", default=True)
    is_accepting_orders = models.BooleanField("Приймає замовлення", default=True)
    commission_percent_override = models.DecimalField(
        "Індивідуальна комісія (%)",
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Якщо не вказано, застосовується глобальна комісія платформи.",
    )
    min_order_amount = models.DecimalField(
        "Мінімальна сума замовлення (грн)",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Якщо порожньо, застосовується глобальна мінімальна сума платформи (сума товарів без доставки).",
    )
    default_prep_minutes = models.PositiveSmallIntegerField(
        "Орієнтовний час приготування (хв)",
        default=25,
        help_text="Середній час приготування замовлення на кухні (від 5 до 240 хв).",
    )
    payout_details = models.CharField(
        "Реквізити для виплат (IBAN / картка)",
        max_length=120,
        blank=True,
        default="",
    )
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Заклад"
        verbose_name_plural = "Заклади"
        ordering = ("name",)
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    latitude__gte=Decimal("-90"),
                    latitude__lte=Decimal("90"),
                    longitude__gte=Decimal("-180"),
                    longitude__lte=Decimal("180"),
                ),
                name="catalog_venue_coords_range",
            ),
            models.CheckConstraint(
                condition=Q(phone__regex=r"^\+380[0-9]{9}$"),
                name="catalog_venue_phone_format",
            ),
            models.CheckConstraint(
                condition=Q(commission_percent_override__isnull=True)
                | Q(
                    commission_percent_override__gte=Decimal("0.00"),
                    commission_percent_override__lte=Decimal("100.00"),
                ),
                name="catalog_venue_commission_range",
            ),
            models.CheckConstraint(
                condition=Q(min_order_amount__isnull=True)
                | Q(min_order_amount__gte=Decimal("0.00")),
                name="catalog_venue_min_order_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(default_prep_minutes__gte=5, default_prep_minutes__lte=240),
                name="catalog_venue_prep_minutes_range",
            ),
        ]
        indexes = [
            models.Index(
                fields=["category"],
                condition=Q(is_active=True),
                name="catalog_venue_catalog_idx",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    def get_effective_min_order_amount(self, platform_settings=None) -> Decimal:
        """Return venue-specific minimum order amount or platform default."""
        if self.min_order_amount is not None:
            return self.min_order_amount
        if platform_settings is None:
            from core.models import PlatformSettings

            platform_settings = PlatformSettings.load()
        return platform_settings.default_min_order_amount


class Weekday(models.IntegerChoices):
    MONDAY = 0, "Понеділок"
    TUESDAY = 1, "Вівторок"
    WEDNESDAY = 2, "Середа"
    THURSDAY = 3, "Четвер"
    FRIDAY = 4, "П'ятниця"
    SATURDAY = 5, "Субота"
    SUNDAY = 6, "Неділя"


class WorkingHoursMode(models.TextChoices):
    CLOSED = "closed", "Вихідний"
    HOURS = "hours", "За графіком"
    ALL_DAY = "all_day", "Цілодобово"


class WorkingHours(models.Model):
    """Per-weekday venue schedule in Europe/Kyiv local wall-clock time."""

    Weekday = Weekday
    Mode = WorkingHoursMode

    venue = models.ForeignKey(
        Venue,
        on_delete=models.CASCADE,
        related_name="working_hours",
        verbose_name="Заклад",
    )
    weekday = models.PositiveSmallIntegerField("День тижня", choices=Weekday.choices)
    mode = models.CharField(
        "Режим роботи",
        max_length=8,
        choices=WorkingHoursMode.choices,
        default=WorkingHoursMode.HOURS,
    )
    opens_at = models.TimeField("Час відкриття", null=True, blank=True)
    closes_at = models.TimeField("Час закриття", null=True, blank=True)

    class Meta:
        verbose_name = "Графік роботи"
        verbose_name_plural = "Графік роботи"
        ordering = ("weekday",)
        constraints = [
            models.UniqueConstraint(
                fields=["venue", "weekday"],
                name="catalog_hours_venue_weekday_unique",
            ),
            models.CheckConstraint(
                condition=Q(weekday__gte=0, weekday__lte=6),
                name="catalog_hours_weekday_range",
            ),
            models.CheckConstraint(
                condition=Q(mode__in=WorkingHoursMode.values),
                name="catalog_hours_mode_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        mode=WorkingHoursMode.HOURS,
                        opens_at__isnull=False,
                        closes_at__isnull=False,
                    )
                    & ~Q(opens_at=F("closes_at"))
                )
                | Q(
                    mode__in=[WorkingHoursMode.CLOSED, WorkingHoursMode.ALL_DAY],
                    opens_at__isnull=True,
                    closes_at__isnull=True,
                ),
                name="catalog_hours_times_consistent",
            ),
        ]

    def __str__(self) -> str:
        day_label = self.get_weekday_display()
        if self.mode == WorkingHoursMode.ALL_DAY:
            return f"{self.venue}: {day_label} — цілодобово"
        if self.mode == WorkingHoursMode.CLOSED:
            return f"{self.venue}: {day_label} — вихідний"
        opens = self.opens_at.strftime("%H:%M") if self.opens_at else "--:--"
        closes = self.closes_at.strftime("%H:%M") if self.closes_at else "--:--"
        return f"{self.venue}: {day_label} — {opens}–{closes}"


class MenuSection(models.Model):
    """Logical section inside a venue's menu (e.g., Pizza, Drinks)."""

    venue = models.ForeignKey(
        Venue,
        on_delete=models.CASCADE,
        related_name="menu_sections",
        verbose_name="Заклад",
        db_index=False,
    )
    name = models.CharField("Назва розділу", max_length=100)
    sort_order = models.PositiveSmallIntegerField("Порядок", default=0)

    class Meta:
        verbose_name = "Розділ меню"
        verbose_name_plural = "Розділи меню"
        ordering = ("sort_order", "id")
        constraints = [
            models.UniqueConstraint(
                fields=["venue", "name"],
                name="catalog_section_venue_name_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["venue", "sort_order"],
                name="catalog_section_venue_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.venue.name} — {self.name}"


class MenuItem(models.Model):
    """Orderable menu item belonging to a venue's menu section."""

    section = models.ForeignKey(
        MenuSection,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="Розділ меню",
        db_index=False,
    )
    name = models.CharField("Назва позиції", max_length=150)
    description = models.TextField("Опис", blank=True, default="")
    price = models.DecimalField("Ціна (грн)", max_digits=10, decimal_places=2)
    photo = models.ImageField(
        "Фото",
        upload_to="menu/",
        blank=True,
        default="",
        validators=[validate_image_file],
    )
    is_available = models.BooleanField("В наявності", default=True)
    sort_order = models.PositiveSmallIntegerField("Порядок", default=0)
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Позиція меню"
        verbose_name_plural = "Позиції меню"
        ordering = ("sort_order", "id")
        constraints = [
            models.CheckConstraint(
                condition=Q(price__gte=Decimal("0.00")),
                name="catalog_item_price_non_negative",
            ),
        ]
        indexes = [
            models.Index(
                fields=["section", "sort_order"],
                name="catalog_item_section_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.price} грн)"

    @property
    def is_orderable(self) -> bool:
        """Return True only when item is available AND every required modifier group has >=1 available option (A3)."""
        if not self.is_available:
            return False
        for group in self.modifier_groups.all():
            if group.is_required and not any(m.is_available for m in group.modifiers.all()):
                return False
        return True


class ModifierSelectionType(models.TextChoices):
    SINGLE = "single", "Один варіант"
    MULTIPLE = "multiple", "Декілька варіантів"


class ModifierGroup(models.Model):
    """Group of selectable modifiers for a menu item (e.g., Size, Toppings)."""

    SelectionType = ModifierSelectionType

    menu_item = models.ForeignKey(
        MenuItem,
        on_delete=models.CASCADE,
        related_name="modifier_groups",
        verbose_name="Позиція меню",
        db_index=False,
    )
    name = models.CharField("Назва групи", max_length=100)
    selection_type = models.CharField(
        "Тип вибору",
        max_length=8,
        choices=ModifierSelectionType.choices,
        default=ModifierSelectionType.SINGLE,
    )
    is_required = models.BooleanField("Обов'язковий вибір", default=False)
    sort_order = models.PositiveSmallIntegerField("Порядок", default=0)

    class Meta:
        verbose_name = "Група модифікаторів"
        verbose_name_plural = "Групи модифікаторів"
        ordering = ("sort_order", "id")
        constraints = [
            models.UniqueConstraint(
                fields=["menu_item", "name"],
                name="catalog_modgroup_item_name_unique",
            ),
            models.CheckConstraint(
                condition=Q(selection_type__in=ModifierSelectionType.values),
                name="catalog_modgroup_selection_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["menu_item", "sort_order"],
                name="catalog_modgroup_item_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.menu_item.name} — {self.name}"


class Modifier(models.Model):
    """Individual option inside a ModifierGroup with non-negative price delta."""

    group = models.ForeignKey(
        ModifierGroup,
        on_delete=models.CASCADE,
        related_name="modifiers",
        verbose_name="Група модифікаторів",
    )
    name = models.CharField("Назва модифікатора", max_length=100)
    price_delta = models.DecimalField(
        "Надбавка до ціни (грн)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    is_available = models.BooleanField("В наявності", default=True)
    sort_order = models.PositiveSmallIntegerField("Порядок", default=0)

    class Meta:
        verbose_name = "Модифікатор"
        verbose_name_plural = "Модифікатори"
        ordering = ("sort_order", "id")
        constraints = [
            models.UniqueConstraint(
                fields=["group", "name"],
                name="catalog_modifier_group_name_unique",
            ),
            models.CheckConstraint(
                condition=Q(price_delta__gte=Decimal("0.00")),
                name="catalog_modifier_delta_non_negative",
            ),
        ]

    def __str__(self) -> str:
        if self.price_delta > 0:
            return f"{self.name} (+{self.price_delta} грн)"
        return self.name
