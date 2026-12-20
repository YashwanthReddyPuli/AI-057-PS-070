"""Rent calculation module (PS-070 BR-04, BR-06, BR-11 / FIN-BR-01, 04, 05, 06, 07)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.dal.json_store import money, parse_date, validate_month
from app.exceptions import ValidationError

AC_RENT_MULTIPLIER = Decimal("1.5")
HALF_FACTOR = Decimal("0.5")
PRORATION_CUTOFF_DAY = 15
TEMP_VACATE_MIN_DAYS = 30
TEMP_VACATE_MAX_DAYS = 90


def effective_rent(base_rent: Any, is_ac: bool) -> Decimal:
    """Normal or AC monthly rent (FIN-BR-01): base_rent * 1.5 if AC."""
    base = money(base_rent)
    return money(base * AC_RENT_MULTIPLIER) if is_ac else base


def prorate_joining(eff_rent: Any, join_date: str | date) -> Decimal:
    """Joining pro-ration (FIN-BR-04): <= 15th charges 0.5x, > 15th charges 1.0x."""
    rent = money(eff_rent)
    dt = parse_date(join_date)
    return money(rent * HALF_FACTOR) if dt.day <= PRORATION_CUTOFF_DAY else rent


def prorate_vacating(eff_rent: Any, vacate_date: str | date) -> Decimal:
    """Vacating pro-ration (FIN-BR-05): <= 15th charges 0.5x, > 15th charges 1.0x."""
    rent = money(eff_rent)
    dt = parse_date(vacate_date)
    return money(rent * HALF_FACTOR) if dt.day <= PRORATION_CUTOFF_DAY else rent


def room_change_rent(old_effective_rent: Any, new_effective_rent: Any) -> Decimal:
    """Mid-month room change rent (FIN-BR-06): higher of old and new effective rent."""
    return max(money(old_effective_rent), money(new_effective_rent))


def temp_vacate_rent(eff_rent: Any, duration_days: int) -> Decimal:
    """Temporary vacating rent (FIN-BR-07): 50% rent for 30-90 days (0 mess billing).

    Days > 90 trigger bed release in Prajwal's module; days < 30 are not a temp vacate.
    """
    if isinstance(duration_days, bool) or not isinstance(duration_days, int):
        raise ValidationError(f"duration_days must be an integer, got {duration_days!r}.")
    if duration_days < TEMP_VACATE_MIN_DAYS or duration_days > TEMP_VACATE_MAX_DAYS:
        raise ValidationError(
            f"Temporary vacate rent applies only for {TEMP_VACATE_MIN_DAYS}-{TEMP_VACATE_MAX_DAYS} days "
            f"(got {duration_days}; >90 days bed is released by Room Operations)."
        )
    return money(money(eff_rent) * HALF_FACTOR)


def _in_month(dt: date, billing_month: str | None) -> bool:
    return billing_month is None or f"{dt.year:04d}-{dt.month:02d}" == billing_month


def calculate_monthly_rent(
    base_rent: Any,
    is_ac: bool,
    *,
    billing_month: str | None = None,
    join_date: str | date | None = None,
    vacate_date: str | date | None = None,
    new_base_rent: Any | None = None,
    new_is_ac: bool | None = None,
    temp_vacate_days: int | None = None,
) -> Decimal:
    """Compute final monthly rent for one student across the documented rent scenarios."""
    month = validate_month(billing_month) if billing_month is not None else None
    eff = effective_rent(base_rent, is_ac)

    if temp_vacate_days is not None:
        return temp_vacate_rent(eff, temp_vacate_days)

    if new_base_rent is not None:
        if not isinstance(new_is_ac, bool):
            raise ValidationError("new_is_ac must be explicitly provided as a bool when new_base_rent is set.")
        new_eff = effective_rent(new_base_rent, new_is_ac)
        eff = room_change_rent(eff, new_eff)
    elif new_is_ac is not None:
        raise ValidationError("new_is_ac cannot be provided without new_base_rent.")

    join_dt = parse_date(join_date) if join_date is not None else None
    vacate_dt = parse_date(vacate_date) if vacate_date is not None else None
    if join_dt and vacate_dt and vacate_dt < join_dt:
        raise ValidationError("vacate_date cannot precede join_date.")

    # Apply half-month factor once if joining or vacating falls on/before the 15th in this month.
    if join_dt and _in_month(join_dt, month) and join_dt.day <= PRORATION_CUTOFF_DAY:
        return prorate_joining(eff, join_dt)
    if vacate_dt and _in_month(vacate_dt, month) and vacate_dt.day <= PRORATION_CUTOFF_DAY:
        return prorate_vacating(eff, vacate_dt)
    return eff
