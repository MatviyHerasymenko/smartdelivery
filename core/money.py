"""Monetary helpers enforcing Decimal-only arithmetic and ROUND_HALF_UP to 0.01."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Union

MoneyInput = Union[Decimal, int, str]

MONEY_QUANT = Decimal("0.01")
MONEY_ZERO = Decimal("0.00")
# Maximum value representable in PostgreSQL NUMERIC(10,2) columns.
MAX_MONEY_AMOUNT = Decimal("99999999.99")


def _to_decimal_strict(value: MoneyInput) -> Decimal:
    """Convert Decimal, int, or str to a finite Decimal; forbid float and bool.

    Binary floating-point numbers (float) introduce representation drift (e.g.
    0.1 + 0.2 != 0.3), which can cause ledger/settlement mismatches against
    PostgreSQL NUMERIC(10,2) CHECK constraints. Passing float raises TypeError.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(
            f"Грошові розрахунки забороняють тип {type(value).__name__}; "
            "використовуйте Decimal, int або str."
        )
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, str)):
        try:
            dec = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f"Некоректне грошове значення: {value!r}") from exc
    else:
        raise TypeError(
            f"Непідтримуваний тип грошового значення: {type(value).__name__}."
        )

    if not dec.is_finite():
        raise ValueError(f"Грошове значення має бути скінченним числом: {value!r}")
    return dec


def q2(value: MoneyInput) -> Decimal:
    """Round a Decimal/int/str value to 2 decimal places using ROUND_HALF_UP.

    For non-negative numbers ROUND_HALF_UP matches PostgreSQL's ROUND(numeric, 2)
    (which rounds half away from zero), keeping Python calculations consistent
    with database-level formula CHECK constraints.
    """
    dec = _to_decimal_strict(value)
    try:
        rounded = dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Грошове значення виходить за допустимі межі точності: {value!r}") from exc
    # Normalize negative zero (-0.00) to canonical 0.00.
    return MONEY_ZERO if rounded == 0 else rounded


def money(value: MoneyInput) -> Decimal:
    """Strict constructor for monetary Decimal values quantized to 0.01."""
    return q2(value)
