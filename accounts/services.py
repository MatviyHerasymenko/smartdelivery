"""Service layer for account registration, profile management, verification, and activation."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import ClientProfile, CourierProfile, CourierTransportType, User, UserRole
from core.exceptions import DomainError, ValidationFailed
from core.geo import validate_coordinates
from core.validators import validate_image_file, validate_ua_phone

_UNSET = object()
_COORD_QUANT = Decimal("0.000001")
MIN_PASSWORD_LENGTH = 8

VenueCreator = Callable[[User, dict[str, Any]], Any]


def _normalize_and_validate_email(email: str, *, exclude_user_id: int | None = None) -> str:
    normalized = User.objects.normalize_email(email)
    if not normalized:
        raise ValidationFailed("Вкажіть електронну пошту.")
    try:
        validate_email(normalized)
    except DjangoValidationError as exc:
        raise ValidationFailed("Введіть коректну електронну пошту.") from exc
    qs = User.objects.filter(email__iexact=normalized)
    if exclude_user_id is not None:
        qs = qs.exclude(pk=exclude_user_id)
    if qs.exists():
        raise ValidationFailed("Користувач із такою електронною поштою вже існує.")
    return normalized


def _validate_full_name(full_name: str) -> str:
    cleaned = (full_name or "").strip()
    if not cleaned:
        raise ValidationFailed("Вкажіть повне ім'я.")
    if len(cleaned) > 150:
        raise ValidationFailed("Повне ім'я не повинно перевищувати 150 символів.")
    return cleaned


def _validate_phone(phone: str, *, required: bool = False) -> str:
    cleaned = (phone or "").strip()
    if not cleaned:
        if required:
            raise ValidationFailed("Вкажіть номер телефону у форматі +380XXXXXXXXX.")
        return ""
    try:
        validate_ua_phone(cleaned)
    except DjangoValidationError as exc:
        raise ValidationFailed(exc.messages[0]) from exc
    return cleaned


def _validate_raw_password(password: str, *, email: str, full_name: str) -> None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise ValidationFailed(
            f"Пароль повинен містити щонайменше {MIN_PASSWORD_LENGTH} символів."
        )
    candidate_user = User(email=email, full_name=full_name)
    try:
        validate_password(password, user=candidate_user)
    except DjangoValidationError as exc:
        raise ValidationFailed(" ".join(exc.messages)) from exc


def _validate_avatar(avatar: Any) -> None:
    try:
        validate_image_file(avatar)
    except DjangoValidationError as exc:
        raise ValidationFailed(exc.messages[0]) from exc


def _validate_admin_actor(actor: User | None) -> None:
    if actor is None:
        return
    if not actor.is_active or not actor.is_staff or actor.role != UserRole.ADMIN:
        raise DomainError(
            "Тільки активний адміністратор може виконувати цю дію.",
            code="forbidden",
            http_status=403,
        )


def _create_account(
    *,
    email: str,
    password: str,
    full_name: str,
    phone: str,
    role: str,
    is_verified: bool,
) -> User:
    normalized_email = _normalize_and_validate_email(email)
    cleaned_name = _validate_full_name(full_name)
    _validate_raw_password(password, email=normalized_email, full_name=cleaned_name)

    verified_at = timezone.now() if is_verified else None
    try:
        return User.objects.create_user(
            email=normalized_email,
            password=password,
            full_name=cleaned_name,
            phone=phone,
            role=role,
            is_verified=is_verified,
            verified_at=verified_at,
            is_active=True,
        )
    except IntegrityError as exc:
        raise ValidationFailed(
            "Користувач із такою електронною поштою вже існує."
        ) from exc


@transaction.atomic
def register_client(
    *,
    email: str,
    password: str,
    full_name: str,
    phone: str = "",
) -> User:
    """Register a new client account (verified immediately) with ClientProfile."""
    cleaned_phone = _validate_phone(phone, required=False)
    user = _create_account(
        email=email,
        password=password,
        full_name=full_name,
        phone=cleaned_phone,
        role=UserRole.CLIENT,
        is_verified=True,
    )
    ClientProfile.objects.create(user=user)
    return user


@transaction.atomic
def register_partner(
    *,
    email: str,
    password: str,
    full_name: str,
    phone: str = "",
    venue_data: dict[str, Any] | None = None,
    venue_creator: VenueCreator | None = None,
) -> User:
    """Register a new partner account awaiting administrator verification.

    When `venue_data` is supplied, atomically creates the partner's `Venue`
    (and its 7 default working hours) using `catalog.services.create_venue_for_partner`
    by default, or a custom `venue_creator` callback when explicitly provided.
    """
    cleaned_phone = _validate_phone(phone, required=False)
    user = _create_account(
        email=email,
        password=password,
        full_name=full_name,
        phone=cleaned_phone,
        role=UserRole.PARTNER,
        is_verified=False,
    )
    if venue_data is not None:
        creator = venue_creator
        if creator is None:
            from catalog.services import create_venue_for_partner

            creator = create_venue_for_partner
        creator(user, venue_data)
    return user


@transaction.atomic
def register_courier(
    *,
    email: str,
    password: str,
    full_name: str,
    phone: str,
    transport_type: str,
) -> User:
    """Register a new courier account awaiting administrator verification."""
    cleaned_phone = _validate_phone(phone, required=True)
    if transport_type not in CourierTransportType.values:
        raise ValidationFailed("Оберіть коректний тип транспорту.")

    user = _create_account(
        email=email,
        password=password,
        full_name=full_name,
        phone=cleaned_phone,
        role=UserRole.COURIER,
        is_verified=False,
    )
    CourierProfile.objects.create(
        user=user,
        transport_type=transport_type,
        is_online=False,
    )
    return user


@transaction.atomic
def update_client_profile(
    user: User,
    *,
    full_name: str,
    phone: str = "",
    email: str | None = None,
    avatar: Any = _UNSET,
    remove_avatar: bool = False,
) -> User:
    """Update client personal details, optional email, and optional profile photo."""
    if user.role != UserRole.CLIENT:
        raise ValidationFailed("Редагування профілю клієнта доступне лише для клієнтів.")

    cleaned_name = _validate_full_name(full_name)
    cleaned_phone = _validate_phone(phone, required=False)

    locked_user = User.objects.select_for_update().get(pk=user.pk)
    locked_user.full_name = cleaned_name
    locked_user.phone = cleaned_phone
    update_fields = ["full_name", "phone"]

    if email is not None and email.strip():
        normalized_email = _normalize_and_validate_email(email, exclude_user_id=locked_user.pk)
        if normalized_email != locked_user.email:
            locked_user.email = normalized_email
            update_fields.append("email")

    if avatar is not _UNSET and avatar is not None:
        _validate_avatar(avatar)
        locked_user.avatar = avatar
        update_fields.append("avatar")
    elif remove_avatar:
        if locked_user.avatar:
            locked_user.avatar.delete(save=False)
        locked_user.avatar = ""
        update_fields.append("avatar")

    try:
        locked_user.save(update_fields=update_fields)
    except IntegrityError as exc:
        raise ValidationFailed(
            "Користувач із такою електронною поштою вже існує."
        ) from exc
    ClientProfile.objects.get_or_create(user=locked_user)
    return locked_user


@transaction.atomic
def update_client_delivery_address(
    user: User,
    *,
    delivery_lat: Decimal | str | int | float | None,
    delivery_lng: Decimal | str | int | float | None,
    delivery_address_text: str = "",
    delivery_entrance: str | None = None,
    delivery_floor: str | None = None,
    delivery_apartment: str | None = None,
    delivery_intercom: str | None = None,
    courier_notes: str | None = None,
) -> ClientProfile:
    """Update client's saved delivery coordinates, text address, and structured details."""
    if user.role != UserRole.CLIENT:
        raise ValidationFailed("Адресу доставки може змінювати лише клієнт.")

    cleaned_text = (delivery_address_text or "").strip()
    if len(cleaned_text) > 255:
        raise ValidationFailed("Текст адреси не повинен перевищувати 255 символів.")

    lat_empty = delivery_lat is None or delivery_lat == ""
    lng_empty = delivery_lng is None or delivery_lng == ""
    if lat_empty != lng_empty:
        raise ValidationFailed("Необхідно вказати обидві координати (широту та довготу).")

    if lat_empty and lng_empty:
        lat_val: Decimal | None = None
        lng_val: Decimal | None = None
    else:
        lat_dec, lng_dec = validate_coordinates(delivery_lat, delivery_lng)
        lat_val = lat_dec.quantize(_COORD_QUANT, rounding=ROUND_HALF_UP)
        lng_val = lng_dec.quantize(_COORD_QUANT, rounding=ROUND_HALF_UP)

    ClientProfile.objects.get_or_create(user=user)
    profile = ClientProfile.objects.select_for_update().get(pk=user.pk)
    profile.delivery_lat = lat_val
    profile.delivery_lng = lng_val
    profile.delivery_address_text = cleaned_text
    update_fields = ["delivery_lat", "delivery_lng", "delivery_address_text"]

    optional_fields = [
        ("delivery_entrance", delivery_entrance, 16, "Під'їзд"),
        ("delivery_floor", delivery_floor, 16, "Поверх"),
        ("delivery_apartment", delivery_apartment, 32, "Квартира / офіс"),
        ("delivery_intercom", delivery_intercom, 32, "Домофон / код воріт"),
        ("courier_notes", courier_notes, 255, "Коментар для кур'єра"),
    ]
    for field_name, raw_val, max_len, label in optional_fields:
        if raw_val is not None:
            cleaned = raw_val.strip()
            if len(cleaned) > max_len:
                raise ValidationFailed(
                    f"Поле «{label}» не повинно перевищувати {max_len} символів."
                )
            setattr(profile, field_name, cleaned)
            update_fields.append(field_name)

    profile.save(update_fields=update_fields)
    return profile


@transaction.atomic
def update_courier_profile(
    user: User,
    *,
    full_name: str,
    phone: str,
    transport_type: str,
    email: str | None = None,
    avatar: Any = _UNSET,
    remove_avatar: bool = False,
    payout_details: Any = _UNSET,
) -> CourierProfile:
    """Update courier account details, email, transport type, and optional payout details."""
    if user.role != UserRole.COURIER:
        raise ValidationFailed("Редагування профілю кур'єра доступне лише для кур'єрів.")

    cleaned_name = _validate_full_name(full_name)
    cleaned_phone = _validate_phone(phone, required=True)
    if transport_type not in CourierTransportType.values:
        raise ValidationFailed("Оберіть коректний тип транспорту.")

    locked_user = User.objects.select_for_update().get(pk=user.pk)
    profile = CourierProfile.objects.select_for_update().get(pk=user.pk)

    locked_user.full_name = cleaned_name
    locked_user.phone = cleaned_phone
    update_fields = ["full_name", "phone"]

    if email is not None and email.strip():
        normalized_email = _normalize_and_validate_email(email, exclude_user_id=locked_user.pk)
        if normalized_email != locked_user.email:
            locked_user.email = normalized_email
            update_fields.append("email")

    if avatar is not _UNSET and avatar is not None:
        _validate_avatar(avatar)
        locked_user.avatar = avatar
        update_fields.append("avatar")
    elif remove_avatar:
        if locked_user.avatar:
            locked_user.avatar.delete(save=False)
        locked_user.avatar = ""
        update_fields.append("avatar")

    try:
        locked_user.save(update_fields=update_fields)
    except IntegrityError as exc:
        raise ValidationFailed(
            "Користувач із такою електронною поштою вже існує."
        ) from exc
    profile.transport_type = transport_type
    profile_update_fields = ["transport_type"]
    if payout_details is not _UNSET:
        cleaned_payout = (payout_details or "").strip()
        if len(cleaned_payout) > 120:
            raise ValidationFailed("Реквізити для виплат не повинні перевищувати 120 символів.")
        profile.payout_details = cleaned_payout
        profile_update_fields.append("payout_details")
    profile.save(update_fields=profile_update_fields)
    return profile


@transaction.atomic
def update_partner_account_profile(
    user: User,
    *,
    full_name: str,
    phone: str = "",
    email: str | None = None,
) -> User:
    """Update partner owner's personal contact details (name, phone, and email)."""
    if user.role != UserRole.PARTNER:
        raise ValidationFailed("Редагування особистого профілю партнера доступне лише партнерам.")
    cleaned_name = _validate_full_name(full_name)
    cleaned_phone = _validate_phone(phone, required=False)
    locked_user = User.objects.select_for_update().get(pk=user.pk)
    locked_user.full_name = cleaned_name
    locked_user.phone = cleaned_phone
    update_fields = ["full_name", "phone"]
    if email is not None and email.strip():
        normalized_email = _normalize_and_validate_email(email, exclude_user_id=locked_user.pk)
        if normalized_email != locked_user.email:
            locked_user.email = normalized_email
            update_fields.append("email")
    try:
        locked_user.save(update_fields=update_fields)
    except IntegrityError as exc:
        raise ValidationFailed(
            "Користувач із такою електронною поштою вже існує."
        ) from exc
    return locked_user


@transaction.atomic
def verify_user(user: User, *, actor: User | None = None) -> User:
    """Verify a user account (idempotent). Intended for administrator actions."""
    _validate_admin_actor(actor)
    locked_user = User.objects.select_for_update().get(pk=user.pk)
    if locked_user.is_verified and locked_user.verified_at is not None:
        return locked_user

    locked_user.is_verified = True
    locked_user.verified_at = timezone.now()
    locked_user.save(update_fields=["is_verified", "verified_at"])
    return locked_user


@transaction.atomic
def set_user_active(
    user: User,
    *,
    is_active: bool,
    actor: User | None = None,
) -> User:
    """Activate or deactivate a user account.

    Guards:
    - Prevents admin self-deactivation.
    - Prevents deactivating a courier who currently holds an active order
      (`courier_assigned` / `in_delivery`) so orders are never orphaned.
    - Prevents deactivating a partner whose venue currently has active non-final orders.
    """
    _validate_admin_actor(actor)
    if actor is not None and actor.pk == user.pk and not is_active:
        raise ValidationFailed("Адміністратор не може деактивувати власний обліковий запис.")

    locked_user = User.objects.select_for_update().get(pk=user.pk)
    new_active = bool(is_active)

    if not new_active and locked_user.is_active:
        from orders.constants import ACTIVE_COURIER_STATUSES, FINAL_STATUSES
        from orders.models import Order

        if locked_user.role == UserRole.COURIER:
            active_courier_orders = Order.objects.filter(
                courier_id=locked_user.pk,
                status__in=ACTIVE_COURIER_STATUSES,
            ).count()
            if active_courier_orders > 0:
                raise ValidationFailed(
                    "Неможливо деактивувати кур'єра: у нього є активне замовлення. "
                    "Спочатку зніміть кур'єра або скасуйте замовлення."
                )
        elif locked_user.role == UserRole.PARTNER:
            active_venue_orders = (
                Order.objects.filter(venue__owner_id=locked_user.pk)
                .exclude(status__in=FINAL_STATUSES)
                .count()
            )
            if active_venue_orders > 0:
                raise ValidationFailed(
                    f"Неможливо деактивувати партнера: у закладу є активні замовлення ({active_venue_orders}). "
                    "Спочатку завершіть або скасуйте їх."
                )

    if locked_user.is_active != new_active:
        locked_user.is_active = new_active
        locked_user.save(update_fields=["is_active"])

    # If a courier is deactivated, force their online flag off to keep dispatch state clean.
    if not new_active and locked_user.role == UserRole.COURIER:
        CourierProfile.objects.filter(pk=locked_user.pk, is_online=True).update(
            is_online=False,
            online_changed_at=timezone.now(),
        )

    return locked_user
