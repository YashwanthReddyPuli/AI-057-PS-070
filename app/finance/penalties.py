"""Late penalties, outstanding dues snapshots, and HOLD evaluation (FIN-BR-08, 10, 11, 12)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.dal.json_store import (
    BILLS_FILE,
    DEPOSITS_FILE,
    DUES_FILE,
    PAYMENTS_FILE,
    PENALTIES_FILE,
    JsonStore,
    fmt_money,
    money,
    month_diff,
    parse_date,
    parse_datetime,
    require_non_empty,
    validate_month,
)
from app.exceptions import (
    DuplicatePaymentError,
    DuplicatePenaltyError,
    InvalidAmountError,
    RecordNotFoundError,
    StudentNotFoundError,
)
from app.integration.contracts import ChangeEligibility

PENALTY_PER_DAY = Decimal("10.00")
MAX_PENALTY_PER_BILL = Decimal("300.00")
ROOM_CHANGE_DUES_LIMIT = Decimal("2000.00")
HOLD_DUES_THRESHOLD = Decimal("5000.00")


def calculate_penalty_amount(due_date: str | date, as_of_date: str | date) -> tuple[int, Decimal]:
    """Return (days_late, penalty) capped at Rs 300.00 per bill (FIN-BR-10).

    Due on the 10th; 11th is day 1 (Rs 10); 30th late day reaches Rs 300 cap.
    """
    due = parse_date(due_date)
    as_of = parse_date(as_of_date)
    if as_of <= due:
        return 0, Decimal("0.00")
    days_late = (as_of - due).days
    return days_late, min(MAX_PENALTY_PER_BILL, money(PENALTY_PER_DAY * days_late))


def has_consecutive_hold(snapshots: list[dict[str, Any]]) -> bool:
    """True iff the two most recent snapshots are consecutive months and both > Rs 5,000."""
    if len(snapshots) < 2:
        return False
    ordered = sorted(snapshots, key=lambda s: s["month"])
    prev, curr = ordered[-2], ordered[-1]
    if month_diff(prev["month"], curr["month"]) != 1:
        return False
    return money(prev["amount"]) > HOLD_DUES_THRESHOLD and money(curr["amount"]) > HOLD_DUES_THRESHOLD


class PenaltyAndDuesService:
    """Manages penalties.json and dues.json (current balances, snapshots, HOLD)."""

    def __init__(self, store: JsonStore) -> None:
        self.store = store

    def _bill_balances_by_student(self) -> tuple[dict[str, Decimal], dict[str, dict[str, Any]]]:
        bills = self.store.load(BILLS_FILE)
        payments = self.store.load(PAYMENTS_FILE)

        totals: dict[str, Decimal] = {}
        bill_map: dict[str, dict[str, Any]] = {}
        for b in bills:
            if b.get("record_type", "BILL") == "BILL":
                bid = b["bill_id"]
                bill_map[bid] = b
                totals[bid] = totals.get(bid, Decimal("0.00")) + money(b["total"], allow_negative=True)
            else:
                oid = b["original_bill_id"]
                totals[oid] = totals.get(oid, Decimal("0.00")) + money(b["total"], allow_negative=True)

        net_paid: dict[str, Decimal] = {}
        for p in payments:
            if p["target_type"] == "BILL":
                bid = p["target_id"]
                net_paid[bid] = net_paid.get(bid, Decimal("0.00")) + money(p["amount"], allow_negative=True)

        unpaid_by_student: dict[str, Decimal] = {}
        bill_balances: dict[str, dict[str, Any]] = {}
        for bid, b in bill_map.items():
            bal = money(max(Decimal("0.00"), totals.get(bid, Decimal("0.00")) - net_paid.get(bid, Decimal("0.00"))))
            bill_balances[bid] = {"bill": b, "balance": bal}
            sid = b["student_id"]
            unpaid_by_student[sid] = money(unpaid_by_student.get(sid, Decimal("0.00")) + bal)
        return unpaid_by_student, bill_balances

    def _latest_penalties_by_bill(self) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for rec in self.store.load(PENALTIES_FILE):
            bid = rec["bill_id"]
            if bid not in latest or rec["days_late"] >= latest[bid]["days_late"]:
                latest[bid] = rec
        return latest

    def apply_penalties(self, as_of_date: str | date) -> list[dict[str, Any]]:
        """Assess per-bill penalties for unpaid/partial bills past their due date."""
        as_of = parse_date(as_of_date)
        as_of_str = as_of.isoformat()
        _, bill_balances = self._bill_balances_by_student()

        penalties = self.store.load(PENALTIES_FILE)
        existing_keys = {(p["bill_id"], p["assessed_date"]) for p in penalties}
        created: list[dict[str, Any]] = []

        for bid, info in bill_balances.items():
            if info["balance"] <= Decimal("0.00"):
                continue
            bill = info["bill"]
            days_late, amt = calculate_penalty_amount(bill["due_date"], as_of)
            if days_late == 0:
                continue
            if (bid, as_of_str) in existing_keys:
                raise DuplicatePenaltyError(f"Penalty already assessed for {bid} on {as_of_str}.")
            rec = {
                "penalty_id": f"PEN-{bid}-{as_of_str}",
                "bill_id": bid,
                "student_id": bill["student_id"],
                "days_late": days_late,
                "amount": fmt_money(amt),
                "assessed_date": as_of_str,
            }
            penalties.append(rec)
            created.append(rec)

        if created:
            self.store.save(PENALTIES_FILE, penalties)
        self.recompute_dues()
        return created

    def _net_penalty_payments_by_bill(self) -> dict[str, Decimal]:
        net_paid: dict[str, Decimal] = {}
        for p in self.store.load(PAYMENTS_FILE):
            if p["target_type"] == "PENALTY":
                bid = p["target_id"]
                net_paid[bid] = money(net_paid.get(bid, Decimal("0.00")) + money(p["amount"], allow_negative=True), allow_negative=True)
        return net_paid

    def get_penalty_balance(self, bill_id: str) -> Decimal:
        """Return remaining unpaid penalty balance for a bill."""
        bid = require_non_empty(bill_id, "bill_id")
        latest = self._latest_penalties_by_bill().get(bid)
        if latest is None:
            raise RecordNotFoundError(f"No penalty assessed for bill {bid}.")
        paid = self._net_penalty_payments_by_bill().get(bid, Decimal("0.00"))
        return money(max(Decimal("0.00"), money(latest["amount"]) - paid))

    def record_penalty_payment(
        self,
        bill_id: str,
        amount: Any,
        paid_at: str | datetime,
        *,
        payment_id: str | None = None,
        mode: str = "UNSPECIFIED",
    ) -> dict[str, Any]:
        """Record a full or partial penalty payment (append-only, duplicate-checked)."""
        bid = require_non_empty(bill_id, "bill_id")
        paid_amt = money(amount, allow_zero=False)
        ts = parse_datetime(paid_at).isoformat(timespec="seconds")

        latest = self._latest_penalties_by_bill().get(bid)
        if latest is None:
            raise RecordNotFoundError(f"No penalty assessed for bill {bid}.")

        payments = self.store.load(PAYMENTS_FILE)
        pid = (
            payment_id.strip()
            if payment_id
            else f"PAY-PEN-{bid}-{sum(1 for p in payments if p['target_type'] == 'PENALTY' and p['target_id'] == bid) + 1}"
        )
        if any(p["payment_id"] == pid for p in payments):
            raise DuplicatePaymentError(f"Payment ID {pid} already exists.")

        reversed_ids = {p["original_record_id"] for p in payments if p.get("record_type") == "REVERSAL"}
        for p in payments:
            if (
                p["target_type"] == "PENALTY"
                and p["target_id"] == bid
                and p.get("record_type") == "PAYMENT"
                and p["payment_id"] not in reversed_ids
                and money(p["amount"]) == paid_amt
                and p["timestamp"] == ts
            ):
                raise DuplicatePaymentError(
                    f"Duplicate penalty payment detected for {bid} ({fmt_money(paid_amt)} at {ts})."
                )

        paid_so_far = Decimal("0.00")
        for p in payments:
            if p["target_type"] == "PENALTY" and p["target_id"] == bid:
                paid_so_far += money(p["amount"], allow_negative=True)
        balance = money(max(Decimal("0.00"), money(latest["amount"]) - paid_so_far))
        if paid_amt > balance:
            raise InvalidAmountError(
                f"Overpayment rejected for penalty on {bid}: payment {fmt_money(paid_amt)} exceeds balance {fmt_money(balance)}."
            )

        rec = {
            "payment_id": pid,
            "student_id": latest["student_id"],
            "target_type": "PENALTY",
            "target_id": bid,
            "record_type": "PAYMENT",
            "amount": fmt_money(paid_amt),
            "mode": mode,
            "timestamp": ts,
            "original_record_id": None,
            "reason": "Late payment penalty payment",
        }
        payments.append(rec)
        self.store.save(PAYMENTS_FILE, payments)
        self.recompute_dues()
        return rec

    def recompute_dues(self, snapshot_month: str | None = None) -> list[dict[str, Any]]:
        """Recompute current_dues (unpaid bills + unpaid penalties) and HOLD status."""
        snap_month = validate_month(snapshot_month) if snapshot_month else None
        unpaid_bills, _ = self._bill_balances_by_student()
        latest_penalties = self._latest_penalties_by_bill()
        penalty_paid = self._net_penalty_payments_by_bill()

        penalty_by_student: dict[str, Decimal] = {}
        for bid, pen in latest_penalties.items():
            sid = pen["student_id"]
            unpaid_pen = money(max(Decimal("0.00"), money(pen["amount"]) - penalty_paid.get(bid, Decimal("0.00"))))
            penalty_by_student[sid] = money(penalty_by_student.get(sid, Decimal("0.00")) + unpaid_pen)

        dues_records = self.store.load(DUES_FILE)
        by_student = {r["student_id"]: r for r in dues_records}
        all_students = sorted(set(by_student) | set(unpaid_bills) | set(penalty_by_student))

        updated: list[dict[str, Any]] = []
        for sid in all_students:
            bill_due = unpaid_bills.get(sid, Decimal("0.00"))
            pen_due = penalty_by_student.get(sid, Decimal("0.00"))
            total_due = money(bill_due + pen_due)
            existing = by_student.get(sid, {"student_id": sid, "monthly_snapshots": []})
            snapshots = list(existing.get("monthly_snapshots", []))

            if snap_month is not None:
                snapshots = [s for s in snapshots if s["month"] != snap_month]
                snapshots.append({"month": snap_month, "amount": fmt_money(total_due)})
                snapshots.sort(key=lambda s: s["month"])

            # Clear HOLD once current_dues drops to <= Rs 5,000 (SDD Section 3.2).
            hold_active = total_due > HOLD_DUES_THRESHOLD and has_consecutive_hold(snapshots)
            updated.append({
                "student_id": sid,
                "unpaid_bills": fmt_money(bill_due),
                "penalties": fmt_money(pen_due),
                "current_dues": fmt_money(total_due),
                "monthly_snapshots": snapshots,
                "hold_status": "ACTIVE" if hold_active else "NONE",
            })

        self.store.save(DUES_FILE, updated)
        return updated

    def record_month_snapshot(self, month: str) -> list[dict[str, Any]]:
        """Close a billing month by recording dues snapshots and evaluating HOLD."""
        return self.recompute_dues(snapshot_month=validate_month(month))

    def get_student_dues(self, student_id: str) -> dict[str, Any]:
        sid = require_non_empty(student_id, "student_id")
        all_dues = self.recompute_dues()
        rec = next((r for r in all_dues if r["student_id"] == sid), None)
        if rec is None:
            return {
                "student_id": sid,
                "unpaid_bills": "0.00",
                "penalties": "0.00",
                "current_dues": "0.00",
                "monthly_snapshots": [],
                "hold_status": "NONE",
            }
        return rec

    def check_change_eligibility(self, student_id: str, *, require_known: bool = False) -> ChangeEligibility:
        """Check whether a student can request a room change (FIN-BR-08, FIN-BR-11)."""
        sid = require_non_empty(student_id, "student_id")
        if require_known:
            known = (
                {r["student_id"] for r in self.store.load(DEPOSITS_FILE)}
                | {r["student_id"] for r in self.store.load(BILLS_FILE)}
                | {r["student_id"] for r in self.store.load(DUES_FILE)}
            )
            if sid not in known:
                raise StudentNotFoundError(f"Unknown student_id: {sid}")

        info = self.get_student_dues(sid)
        current = money(info["current_dues"])
        hold = info["hold_status"]
        if hold == "ACTIVE":
            return ChangeEligibility(sid, False, "HOLD active (dues > 5000.00 for 2 consecutive months).", current, hold)
        if current > ROOM_CHANGE_DUES_LIMIT:
            return ChangeEligibility(
                sid, False, f"Outstanding dues {fmt_money(current)} exceed 2000.00 limit.", current, hold
            )
        return ChangeEligibility(sid, True, "Eligible for room change.", current, hold)
