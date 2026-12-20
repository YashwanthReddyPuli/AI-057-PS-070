"""Permanent vacating financial settlement (PS-070 BR-12 / SET-BR-01, 02, 03; DEC-013)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.dal.json_store import SETTLEMENTS_FILE, JsonStore, fmt_money, money, parse_date, require_non_empty
from app.exceptions import AlreadySettledError, ValidationError
from app.finance.deposits import DepositService
from app.finance.penalties import PenaltyAndDuesService

NOTICE_DAYS_REQUIRED = 7
FORFEITURE_RATE = Decimal("0.25")
# Provisional default pending team sign-off on DEC-013 (Option A vs Option B).
OPTION_A_PRE_DUES = "OPTION_A_PRE_DUES"
OPTION_B_POST_DUES = "OPTION_B_POST_DUES"
VALID_ORDERS = (OPTION_A_PRE_DUES, OPTION_B_POST_DUES)


class SettlementService:
    """Computes and persists permanent vacating settlements in settlements.json."""

    def __init__(
        self,
        store: JsonStore,
        deposit_service: DepositService,
        dues_service: PenaltyAndDuesService,
    ) -> None:
        self.store = store
        self.deposit_service = deposit_service
        self.dues_service = dues_service

    def settle_permanent_vacate(
        self,
        student_id: str,
        vacate_date: str | date,
        notice_days: int,
        damage_charges: Any = "0.00",
        *,
        forfeiture_order: str = OPTION_A_PRE_DUES,
    ) -> dict[str, Any]:
        sid = require_non_empty(student_id, "student_id")
        vdate = parse_date(vacate_date)
        if isinstance(notice_days, bool) or not isinstance(notice_days, int) or notice_days < 0:
            raise ValidationError(f"notice_days must be a non-negative integer, got {notice_days!r}.")
        order = forfeiture_order.strip().upper()
        if order not in VALID_ORDERS:
            raise ValidationError(f"forfeiture_order must be one of {VALID_ORDERS}, got {forfeiture_order!r}.")

        settlements = self.store.load(SETTLEMENTS_FILE)
        if any(s["student_id"] == sid for s in settlements):
            raise AlreadySettledError(f"Settlement already completed for student {sid}.")

        deposit = self.deposit_service.get_paid_deposit_total(sid)
        dues = money(self.dues_service.get_student_dues(sid)["current_dues"])
        damages = money(damage_charges)

        # Provisional order parameterized per DEC-013 until team confirms Option A vs Option B.
        if notice_days < NOTICE_DAYS_REQUIRED:
            if order == OPTION_A_PRE_DUES:
                forfeiture = money(deposit * FORFEITURE_RATE)
                refund = money(deposit - forfeiture - dues - damages, allow_negative=True)
            else:
                remaining = money(deposit - dues - damages, allow_negative=True)
                forfeiture = money(remaining * FORFEITURE_RATE) if remaining > Decimal("0.00") else Decimal("0.00")
                refund = money(remaining - forfeiture, allow_negative=True)
        else:
            forfeiture = Decimal("0.00")
            refund = money(deposit - dues - damages, allow_negative=True)

        status = "REFUNDABLE" if refund >= Decimal("0.00") else "RECOVERABLE"
        recoverable = money(abs(refund)) if refund < Decimal("0.00") else Decimal("0.00")

        record = {
            "settlement_id": f"SET-{vdate.isoformat()}-{sid}",
            "student_id": sid,
            "vacate_date": vdate.isoformat(),
            "notice_days": notice_days,
            "forfeiture_order": order,
            "deposit": fmt_money(deposit),
            "forfeiture": fmt_money(forfeiture),
            "dues": fmt_money(dues),
            "damages": fmt_money(damages),
            "refund": fmt_money(refund),
            "recoverable_balance": fmt_money(recoverable),
            "status": status,
        }
        settlements.append(record)
        self.store.save(SETTLEMENTS_FILE, settlements)
        return record
