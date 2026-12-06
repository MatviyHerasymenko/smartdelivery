"""User accounts and role-specific profiles for SmartDelivery."""

from __future__ import annotations

from decimal import Decimal

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone

from core.validators import validate_image_file, validate_ua_phone


class UserManager(BaseUserManager):
    """Custom manager using lowercase email as the unique login identifier."""

    use_in_migrations = True

    @classmethod
    def normalize_email(cls, email: str | None) -> str:
        """Normalize the entire email address to lowercase and strip whitespace."""
        if not email:
            return ""
        return email.strip().lower()

    def _create_user(self, email: str, password: str | None, **extra_fields):
        if not email or not email.strip():
            raise ValueError("Електронна пошта є обов'язковою.")
        normalized_email = self.normalize_email(email)

        role = extra_fields.setdefault("role", self.model.Role.CLIENT)
        # Clients and admins are verified immediately upon creation;
        # partners and couriers default to unverified until admin approval.
        if "is_verified" not in extra_fields:
            extra_fields["is_verified"] = role in {
                self.model.Role.CLIENT,
                self.model.Role.ADMIN,
            }
        if extra_fields["is_verified"] and not extra_fields.get("verified_at"):
            extra_fields["verified_at"] = timezone.now()

        user = self.model(email=normalized_email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("role", self.model.Role.ADMIN)
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_verified", True)
        extra_fields.setdefault("is_active", True)
        extra_fields.setdefault("verified_at", timezone.now())

        if extra_fields.get("role") != self.model.Role.ADMIN:
            raise ValueError("Суперкористувач повинен мати роль 'admin'.")
        if extra_fields.get("is_staff") is not True:
            raise ValueError("Суперкористувач повинен мати is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Суперкористувач повинен мати is_superuser=True.")

        return self._create_user(email, password, **extra_fields)


class UserRole(models.TextChoices):
    CLIENT = "client", "Клієнт"
    PARTNER = "partner", "Партнер"
    COURIER = "courier", "Кур'єр"
    ADMIN = "admin", "Адміністратор"


class User(AbstractBaseUser, PermissionsMixin):
    """Platform user account (client, partner, courier, or admin)."""

    Role = UserRole

    email = models.EmailField(
        "Електронна пошта",
        max_length=254,
        unique=True,
    )
    full_name = models.CharField("Повне ім'я", max_length=150)
    phone = models.CharField(
        "Телефон",
        max_length=13,
        blank=True,
        default="",
        validators=[validate_ua_phone],
    )
    avatar = models.ImageField(
        "Фото профілю",
        upload_to="avatars/",
        blank=True,
        default="",
        validators=[validate_image_file],
    )
    role = models.CharField(
        "Роль",
        max_length=16,
        choices=Role.choices,
        default=Role.CLIENT,
    )
    is_verified = models.BooleanField("Верифікований", default=False)
    verified_at = models.DateTimeField("Дата верифікації", null=True, blank=True)
    is_active = models.BooleanField("Активний", default=True)
    is_staff = models.BooleanField("Доступ до адмінки", default=False)
    date_joined = models.DateTimeField("Дата реєстрації", default=timezone.now)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["full_name"]

    class Meta:
        verbose_name = "Користувач"
        verbose_name_plural = "Користувачі"
        constraints = [
            models.CheckConstraint(
                condition=Q(role__in=UserRole.values),
                name="accounts_user_role_valid",
            ),
            models.UniqueConstraint(
                Lower("email"),
                name="accounts_user_email_ci_unique",
            ),
            models.CheckConstraint(
                condition=Q(phone="") | Q(phone__regex=r"^\+380[0-9]{9}$"),
                name="accounts_user_phone_format",
            ),
            models.CheckConstraint(
                condition=Q(is_staff=False) | Q(role=UserRole.ADMIN),
                name="accounts_user_staff_only_admin",
            ),
            models.CheckConstraint(
                condition=Q(is_verified=False) | Q(verified_at__isnull=False),
                name="accounts_user_verified_at",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.full_name} ({self.email})"


class CourierTransportType(models.TextChoices):
    FOOT = "foot", "Пішки"
    BICYCLE = "bicycle", "Велосипед"
    SCOOTER = "scooter", "Скутер"
    CAR = "car", "Автомобіль"


class ClientProfile(models.Model):
    """Profile for client users; also serves as the row-level lock target for checkout/debt."""

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="client_profile",
        verbose_name="Користувач",
    )
    delivery_lat = models.DecimalField(
        "Широта адреси доставки",
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
    )
    delivery_lng = models.DecimalField(
        "Довгота адреси доставки",
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
    )
    delivery_address_text = models.CharField(
        "Адреса доставки",
        max_length=255,
        blank=True,
        default="",
    )
    delivery_entrance = models.CharField(
        "Під'їзд",
        max_length=16,
        blank=True,
        default="",
    )
    delivery_floor = models.CharField(
        "Поверх",
        max_length=16,
        blank=True,
        default="",
    )
    delivery_apartment = models.CharField(
        "Квартира / офіс",
        max_length=32,
        blank=True,
        default="",
    )
    delivery_intercom = models.CharField(
        "Домофон / код воріт",
        max_length=32,
        blank=True,
        default="",
    )
    courier_notes = models.CharField(
        "Коментар для кур'єра",
        max_length=255,
        blank=True,
        default="",
    )

    class Meta:
        verbose_name = "Профіль клієнта"
        verbose_name_plural = "Профілі клієнтів"
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(delivery_lat__isnull=True, delivery_lng__isnull=True)
                    | Q(delivery_lat__isnull=False, delivery_lng__isnull=False)
                ),
                name="accounts_client_coords_pair",
            ),
            models.CheckConstraint(
                condition=(
                    Q(delivery_lat__isnull=True)
                    | (
                        Q(delivery_lat__gte=Decimal("-90"), delivery_lat__lte=Decimal("90"))
                        & Q(delivery_lng__gte=Decimal("-180"), delivery_lng__lte=Decimal("180"))
                    )
                ),
                name="accounts_client_coords_range",
            ),
        ]

    def __str__(self) -> str:
        return f"Профіль клієнта: {self.user}"


class CourierProfile(models.Model):
    """Profile for courier users; also serves as the row-level lock target for dispatch/finance."""

    TransportType = CourierTransportType

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="courier_profile",
        verbose_name="Користувач",
    )
    transport_type = models.CharField(
        "Тип транспорту",
        max_length=16,
        choices=CourierTransportType.choices,
    )
    is_online = models.BooleanField("Онлайн", default=False)
    online_changed_at = models.DateTimeField(
        "Час зміни статусу онлайн",
        null=True,
        blank=True,
    )
    payout_details = models.CharField(
        "Реквізити для виплат (IBAN / картка)",
        max_length=120,
        blank=True,
        default="",
    )

    class Meta:
        verbose_name = "Профіль кур'єра"
        verbose_name_plural = "Профілі кур'єрів"
        constraints = [
            models.CheckConstraint(
                condition=Q(transport_type__in=CourierTransportType.values),
                name="accounts_courier_transport_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"Кур'єр: {self.user} ({self.get_transport_type_display()})"
