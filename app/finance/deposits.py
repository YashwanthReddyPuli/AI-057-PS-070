"""Security deposit management (PS-070 BR-04, BR-05 / FIN-BR-01, 02, 03)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.dal.json_store import (
    DEPOSITS_FILE,
    PAYMENTS_FILE,
    SETTLEMENTS_FILE,
    JsonStore,
    fmt_money,
    money,
    parse_date,
    parse_datetime,
    require_bool,
    require_non_empty,
)
from app.exceptions import (
    DuplicateDepositError,
    DuplicatePaymentError,
    InvalidAmountError,
    RecordNotFoundError,
    ValidationError,
)
from app.finance.rent import effective_rent
from app.integration.contracts import DepositExpiredEvent

AC_DEPOSIT_AMOUNT = Decimal("5000.00")
DEPOSIT_MONTHS = Decimal("2")
DEPOSIT_DEADLINE_DAYS = 7


def calculate_deposit(base_rent: Any, is_ac: bool) -> dict[str, Decimal]:
    """Return effective_rent, room_deposit (2x), ac_deposit (5000 if AC), and total."""
    flag = require_bool(is_ac, "is_ac")
    eff = effective_rent(base_rent, flag)
    room_dep = money(eff * DEPOSIT_MONTHS)
    ac_dep = AC_DEPOSIT_AMOUNT if flag else Decimal("0.00")
    return {
        "effective_rent": eff,
        "room_deposit": room_dep,
        "ac_deposit": ac_dep,
        "total_deposit": money(room_dep + ac_dep),
    }


def deposit_cycle_id(dep: dict[str, Any]) -> str:
    """Return the cycle identifier for a deposit (fallback to deposit_id for legacy records)."""
    return dep.get("cycle_id") or dep["deposit_id"]


def is_deposit_settled(dep: dict[str, Any], settlements: list[dict[str, Any]]) -> bool:
    """Return True if a deposit record belongs to an already-settled stay cycle."""
    if dep.get("status") == "SETTLED":
        return True
    dep_id = dep["deposit_id"]
    cyc_id = deposit_cycle_id(dep)
    sid = dep["student_id"]
    for s in settlements:
        if s.get("deposit_id") == dep_id:
            return True
        if s.get("cycle_id") and s["cycle_id"] == cyc_id:
            return True
        # Legacy compatibility: settlement with no deposit/cycle id settles a legacy deposit with no cycle_id.
        if (
            s["student_id"] == sid
            and not s.get("deposit_id")
            and not s.get("cycle_id")
            and not dep.get("cycle_id")
        ):
            return True
    return False


def deposit_deadline_iso(allotment_date: str | date) -> str:
    """Day 7 cutoff at 23:59:59 in INTERNAL_TIMEZONE (IST) (FIN-BR-03)."""
    dt = parse_date(allotment_date) + timedelta(days=DEPOSIT_DEADLINE_DAYS)
    return f"{dt.isoformat()}T23:59:59"


class DepositService:
    """Manages deposits.json and records paid deposits in payments.json."""

    def __init__(self, store: JsonStore) -> None:
        self.store = store

    def create_deposit(
        self,
        student_id: str,
        room_id: str,
        allotment_date: str | date,
        base_rent: Any,
        is_ac: bool,
        *,
        cycle_id: str | None = None,
    ) -> dict[str, Any]:
        sid = require_non_empty(student_id, "student_id")
        rid = require_non_empty(room_id, "room_id")
        allot_dt = parse_date(allotment_date)
        flag = require_bool(is_ac, "is_ac")
        requested_cycle = require_non_empty(cycle_id, "cycle_id") if cycle_id is not None else None

        with self.store.transaction():
            deposits = self.store.load(DEPOSITS_FILE)
            settlements = self.store.load(SETTLEMENTS_FILE)

            for rec in deposits:
                if rec["student_id"] != sid:
                    continue
                if requested_cycle is not None and deposit_cycle_id(rec) == requested_cycle:
                    raise DuplicateDepositError(
                        f"Deposit {rec['deposit_id']} already exists for cycle {requested_cycle} ({sid})."
                    )
                if rec["status"] in ("PENDING", "PAID") and not is_deposit_settled(rec, settlements):
                    raise DuplicateDepositError(
                        f"Active deposit {rec['deposit_id']} ({rec['status']}) already exists for {sid}."
                    )

            calc = calculate_deposit(base_rent, flag)
            seq = sum(1 for d in deposits if d["student_id"] == sid) + 1
            deposit_id = f"DEP-{allot_dt.isoformat()}-{sid}-{seq}"
            cyc_id = requested_cycle if requested_cycle is not None else f"CYC-{allot_dt.isoformat()}-{sid}-{seq}"
            record = {
                "deposit_id": deposit_id,
                "cycle_id": cyc_id,
                "student_id": sid,
                "room_id": rid,
                "allotment_date": allot_dt.isoformat(),
                "is_ac": flag,
                "room_deposit": fmt_money(calc["room_deposit"]),
                "ac_deposit": fmt_money(calc["ac_deposit"]),
                "amount": fmt_money(calc["total_deposit"]),
                "deadline": deposit_deadline_iso(allot_dt),
                "paid_at": None,
                "status": "PENDING",
            }
            deposits.append(record)
            self.store.save(DEPOSITS_FILE, deposits)
            return record

    def get_paid_deposit_total(self, student_id: str, *, as_of_date: str | date | None = None) -> Decimal:
        sid = require_non_empty(student_id, "student_id")
        cutoff = parse_date(as_of_date) if as_of_date is not None else None
        settlements = self.store.load(SETTLEMENTS_FILE)
        total = Decimal("0.00")
        for rec in self.store.load(DEPOSITS_FILE):
            if rec["student_id"] != sid or rec["status"] != "PAID":
                continue
            if is_deposit_settled(rec, settlements):
                continue
            if cutoff is not None and rec.get("paid_at") and parse_datetime(rec["paid_at"]).date() > cutoff:
                continue
            total += money(rec["amount"])
        return money(total)

    def get_latest_deposit(self, student_id: str) -> dict[str, Any] | None:
        sid = require_non_empty(student_id, "student_id")
        matches = [r for r in self.store.load(DEPOSITS_FILE) if r["student_id"] == sid]
        return matches[-1] if matches else None

    def record_deposit_payment(
        self,
        student_id: str,
        amount: Any,
        paid_at: str | datetime,
        mode: str = "UNSPECIFIED",
        *,
        cycle_id: str | None = None,
    ) -> tuple[dict[str, Any], DepositExpiredEvent | None]:
        """Record deposit payment; returns (updated_deposit, expired_event_or_None)."""
        sid = require_non_empty(student_id, "student_id")
        paid_amt = money(amount, allow_zero=False)
        pay_dt = parse_datetime(paid_at)
        requested_cycle = require_non_empty(cycle_id, "cycle_id") if cycle_id is not None else None

        with self.store.transaction():
            deposits = self.store.load(DEPOSITS_FILE)
            settlements = self.store.load(SETTLEMENTS_FILE)
            pending = next(
                (
                    r
                    for r in reversed(deposits)
                    if r["student_id"] == sid
                    and r["status"] == "PENDING"
                    and (requested_cycle is None or deposit_cycle_id(r) == requested_cycle)
                ),
                None,
            )
            if pending is None:
                if any(
                    r["student_id"] == sid
                    and r["status"] == "PAID"
                    and not is_deposit_settled(r, settlements)
                    and (requested_cycle is None or deposit_cycle_id(r) == requested_cycle)
                    for r in deposits
                ):
                    raise DuplicatePaymentError(f"Deposit already PAID for student {sid}.")
                raise RecordNotFoundError(f"No PENDING deposit found for student {sid}.")

            if pay_dt.date() < parse_date(pending["allotment_date"]):
                raise ValidationError(
                    f"Deposit payment date ({pay_dt.date().isoformat()}) cannot precede allotment date "
                    f"({pending['allotment_date']})."
                )

            required = money(pending["amount"])
            if paid_amt != required:
                raise InvalidAmountError(
                    f"Deposit payment for {sid} must equal required amount {fmt_money(required)}, got {fmt_money(paid_amt)}."
                )

            deadline_dt = parse_datetime(pending["deadline"])
            if pay_dt > deadline_dt:
                pending["status"] = "EXPIRED"
                self.store.save(DEPOSITS_FILE, deposits)
                event = DepositExpiredEvent(
                    deposit_id=pending["deposit_id"],
                    student_id=sid,
                    room_id=pending["room_id"],
                    deadline=pending["deadline"],
                    detected_at=pay_dt.isoformat(timespec="seconds"),
                )
                return pending, event

            pending["status"] = "PAID"
            pending["paid_at"] = pay_dt.isoformat(timespec="seconds")

            payments = self.store.load(PAYMENTS_FILE)
            payments.append({
                "payment_id": f"PAY-DEP-{pending['deposit_id']}",
                "student_id": sid,
                "target_type": "DEPOSIT",
                "target_id": pending["deposit_id"],
                "record_type": "PAYMENT",
                "amount": fmt_money(paid_amt),
                "mode": mode,
                "timestamp": pending["paid_at"],
                "original_record_id": None,
                "reason": "Security deposit acceptance payment",
            })
            self.store.save_many({DEPOSITS_FILE: deposits, PAYMENTS_FILE: payments})
            return pending, None

    def expire_overdue_deposits(self, as_of: str | datetime) -> list[DepositExpiredEvent]:
        """Mark all PENDING deposits past Day 7 23:59:59 as EXPIRED and emit events."""
        cutoff = parse_datetime(as_of)
        with self.store.transaction():
            deposits = self.store.load(DEPOSITS_FILE)
            events: list[DepositExpiredEvent] = []
            changed = False
            for rec in deposits:
                if rec["status"] == "PENDING" and cutoff > parse_datetime(rec["deadline"]):
                    rec["status"] = "EXPIRED"
                    changed = True
                    events.append(
                        DepositExpiredEvent(
                            deposit_id=rec["deposit_id"],
                            student_id=rec["student_id"],
                            room_id=rec["room_id"],
                            deadline=rec["deadline"],
                            detected_at=cutoff.isoformat(timespec="seconds"),
                        )
                    )
            if changed:
                self.store.save(DEPOSITS_FILE, deposits)
            return events
