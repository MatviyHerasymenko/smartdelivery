"""Reusable field validators for Ukrainian phone numbers and uploaded images."""

from __future__ import annotations

import re

from django.core.exceptions import ValidationError
from PIL import Image, UnidentifiedImageError

UA_PHONE_RE = re.compile(r"^\+380[0-9]{9}$")
MAX_IMAGE_SIZE_BYTES = 2 * 1024 * 1024  # 2 MB
ALLOWED_IMAGE_FORMATS = frozenset({"JPEG", "PNG"})


def validate_ua_phone(value: str) -> None:
    """Validate Ukrainian phone format +380XXXXXXXXX with clear diagnostic messages."""
    if not isinstance(value, str) or not value:
        raise ValidationError(
            "Введіть номер телефону у форматі +380XXXXXXXXX.",
            code="invalid_phone",
        )

    if UA_PHONE_RE.fullmatch(value):
        return

    if any(ch.isspace() for ch in value):
        raise ValidationError(
            "Номер телефону не повинен містити пробілів. Формат: +380XXXXXXXXX.",
            code="invalid_phone",
        )

    if any(ch not in "+0123456789" for ch in value) or "+" in value[1:]:
        raise ValidationError(
            "Номер телефону може містити лише початковий знак «+» та цифри (формат: +380XXXXXXXXX).",
            code="invalid_phone",
        )

    if not value.startswith("+380"):
        raise ValidationError(
            "Номер має починатися з коду України +380 (приклад: +380991234567).",
            code="invalid_phone",
        )

    subscriber_digits = value[4:]
    if len(subscriber_digits) < 9:
        raise ValidationError(
            f"Недостатньо цифр у номері: після +380 потрібно 9 цифр (введено {len(subscriber_digits)} із 9).",
            code="invalid_phone",
        )
    if len(subscriber_digits) > 9:
        raise ValidationError(
            f"Забагато цифр у номері: після +380 потрібно 9 цифр (введено {len(subscriber_digits)} із 9).",
            code="invalid_phone",
        )

    raise ValidationError(
        "Введіть номер телефону у форматі +380XXXXXXXXX.",
        code="invalid_phone",
    )


def validate_image_file(file_obj) -> None:
    """Validate uploaded image size (<= 2 MB) and actual binary format (JPEG/PNG).

    Inspects the file content via Pillow rather than trusting the filename
    extension or Content-Type header, and rewinds the stream afterwards.
    """
    if not file_obj:
        return

    file_size = getattr(file_obj, "size", None)
    if file_size is not None and file_size > MAX_IMAGE_SIZE_BYTES:
        raise ValidationError(
            "Розмір зображення не повинен перевищувати 2 МБ.",
            code="image_too_large",
        )

    pos = file_obj.tell() if hasattr(file_obj, "tell") else None
    try:
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        with Image.open(file_obj) as img:
            detected_format = (img.format or "").upper()
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValidationError(
            "Завантажений файл не є коректним зображенням.",
            code="invalid_image",
        ) from exc
    finally:
        if hasattr(file_obj, "seek"):
            file_obj.seek(pos if pos is not None else 0)

    if detected_format not in ALLOWED_IMAGE_FORMATS:
        raise ValidationError(
            "Дозволено лише зображення у форматах JPEG або PNG.",
            code="unsupported_image_format",
        )
