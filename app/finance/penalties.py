"""Late penalties, outstanding dues snapshots, and HOLD evaluation (FIN-BR-08, 10, 11, 12)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.dal import json_store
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
    month_end_date,
    parse_date,
    parse_datetime,
    parse_event_date,
    require_non_empty,
    validate_month,
)
from app.exceptions import (
    DuplicatePaymentError,
    DuplicatePenaltyError,
    InvalidAmountError,
    RecordNotFoundError,
    StudentNotFoundError,
    ValidationError,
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


def bill_effective_date(bill: dict[str, Any]) -> date:
    """Return a bill or adjustment's effective date for historical reconstruction (DEC-019).

    Prefers explicit ``effective_date`` when present, then legacy/existing ``created_at``,
    and otherwise falls back to the last calendar day of ``month``.
    """
    raw = bill.get("effective_date") or bill.get("created_at")
    return parse_event_date(raw) if raw else month_end_date(bill["month"])


def calculate_bill_penalty_as_of(
    bill: dict[str, Any],
    adjustments: list[dict[str, Any]],
    payments: list[dict[str, Any]],
    as_of_date: str | date,
) -> tuple[int, Decimal]:
    """Reconstruct daily unpaid status on a bill using dated events up to as_of_date.

    Event-based policy (DEC-008 / DEC-016):
    - Payments (PAYMENT) and deposit offsets (SETTLEMENT_RECOVERY) reduce the
      balance from their effective timestamp date.
    - Reversals (REVERSAL, stored with negative amount) restore the balance from
      their reversal timestamp date without erasing the prior effect of the
      original payment before the reversal occurred.
    - A calendar day d in (due_date, as_of_date] accrues a late day iff the
      effective balance entering day d (events effective <= d - 1) is > 0.00.
    """
    as_of = parse_date(as_of_date)
    due = parse_date(bill["due_date"])
    if as_of <= due:
        return 0, Decimal("0.00")

    bill_eff = bill_effective_date(bill)
    if bill_eff > as_of:
        return 0, Decimal("0.00")

    bid = bill["bill_id"]
    deltas: list[tuple[date, Decimal]] = [(bill_eff, money(bill["total"], allow_negative=True))]
    for adj in adjustments:
        if adj.get("original_bill_id") != bid:
            continue
        adj_eff = bill_effective_date(adj)
        if adj_eff <= as_of:
            deltas.append((adj_eff, money(adj["total"], allow_negative=True)))

    for p in payments:
        if p.get("target_type") != "BILL" or p.get("target_id") != bid:
            continue
        ev_date = parse_datetime(p["timestamp"]).date()
        if ev_date > as_of:
            continue
        # PAYMENT/SETTLEMENT_RECOVERY have positive amount (reduce balance);
        # REVERSAL has negative amount (increases balance back).
        deltas.append((ev_date, -money(p["amount"], allow_negative=True)))

    deltas.sort(key=lambda item: item[0])
    balance = Decimal("0.00")
    idx = 0
    days_late = 0
    total_days = (as_of - due).days
    for day_offset in range(1, total_days + 1):
        entering_cutoff = due + timedelta(days=day_offset - 1)
        while idx < len(deltas) and deltas[idx][0] <= entering_cutoff:
            balance = money(balance + deltas[idx][1], allow_negative=True)
            idx += 1
        if balance > Decimal("0.00"):
            days_late += 1

    if days_late == 0:
        return 0, Decimal("0.00")
    return days_late, min(MAX_PENALTY_PER_BILL, money(PENALTY_PER_DAY * days_late))


def _latest_penalties_map(penalties: list[dict[str, Any]], as_of: date | None = None) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for rec in penalties:
        if as_of is not None and parse_date(rec["assessed_date"]) > as_of:
            continue
        bid = rec["bill_id"]
        if bid not in latest or rec["days_late"] >= latest[bid]["days_late"]:
            latest[bid] = rec
    return latest


class PenaltyAndDuesService:
    """Manages penalties.json and dues.json (current balances, snapshots, HOLD)."""

    def __init__(self, store: JsonStore) -> None:
        self.store = store

    def _bill_balances_by_student(
        self,
        bills: list[dict[str, Any]] | None = None,
        payments: list[dict[str, Any]] | None = None,
        *,
        as_of_date: str | date | None = None,
    ) -> tuple[dict[str, Decimal], dict[str, dict[str, Any]]]:
        bills = self.store.load(BILLS_FILE) if bills is None else bills
        payments = self.store.load(PAYMENTS_FILE) if payments is None else payments
        cutoff = parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()

        totals: dict[str, Decimal] = {}
        bill_map: dict[str, dict[str, Any]] = {}
        for b in bills:
            if bill_effective_date(b) > cutoff:
                continue
            if b.get("record_type", "BILL") == "BILL":
                bid = b["bill_id"]
                bill_map[bid] = b
                totals[bid] = totals.get(bid, Decimal("0.00")) + money(b["total"], allow_negative=True)
            else:
                oid = b["original_bill_id"]
                if oid in bill_map:
                    totals[oid] = totals.get(oid, Decimal("0.00")) + money(b["total"], allow_negative=True)

        net_paid: dict[str, Decimal] = {}
        for p in payments:
            if parse_datetime(p["timestamp"]).date() > cutoff:
                continue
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

    def _latest_penalties_by_bill(
        self,
        penalties: list[dict[str, Any]] | None = None,
        as_of: date | None = None,
    ) -> dict[str, dict[str, Any]]:
        records = self.store.load(PENALTIES_FILE) if penalties is None else penalties
        return _latest_penalties_map(records, as_of=as_of)

    def _compute_dues_records(
        self,
        *,
        bills: list[dict[str, Any]],
        payments: list[dict[str, Any]],
        penalties: list[dict[str, Any]],
        existing_dues: list[dict[str, Any]],
        snapshot_month: str | None = None,
        as_of_date: str | date | None = None,
    ) -> list[dict[str, Any]]:
        cutoff = parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()
        unpaid_bills, _ = self._bill_balances_by_student(bills=bills, payments=payments, as_of_date=cutoff)
        latest_penalties = self._latest_penalties_by_bill(penalties=penalties, as_of=cutoff)
        penalty_paid = self._net_penalty_payments_by_bill(payments=payments, as_of_date=cutoff)

        penalty_by_student: dict[str, Decimal] = {}
        for bid, pen in latest_penalties.items():
            sid = pen["student_id"]
            unpaid_pen = money(max(Decimal("0.00"), money(pen["amount"]) - penalty_paid.get(bid, Decimal("0.00"))))
            penalty_by_student[sid] = money(penalty_by_student.get(sid, Decimal("0.00")) + unpaid_pen)

        recovered_by_student: dict[str, Decimal] = {}
        for p in payments:
            if parse_datetime(p["timestamp"]).date() > cutoff:
                continue
            if p.get("record_type") == "SETTLEMENT_RECOVERY":
                sid = p["student_id"]
                recovered_by_student[sid] = money(
                    recovered_by_student.get(sid, Decimal("0.00")) + money(p["amount"], allow_negative=True)
                )

        by_student = {r["student_id"]: r for r in existing_dues}
        all_students = sorted(
            set(by_student) | set(unpaid_bills) | set(penalty_by_student) | set(recovered_by_student)
        )

        updated: list[dict[str, Any]] = []
        for sid in all_students:
            bill_due = unpaid_bills.get(sid, Decimal("0.00"))
            pen_due = penalty_by_student.get(sid, Decimal("0.00"))
            recovered = recovered_by_student.get(sid, Decimal("0.00"))
            total_due = money(bill_due + pen_due)
            existing = by_student.get(sid, {"student_id": sid, "monthly_snapshots": []})
            snapshots = list(existing.get("monthly_snapshots", []))

            if snapshot_month is not None:
                snapshots = [s for s in snapshots if s["month"] != snapshot_month]
                snapshots.append({"month": snapshot_month, "amount": fmt_money(total_due)})
                snapshots.sort(key=lambda s: s["month"])

            effective_snaps = [s for s in snapshots if month_end_date(s["month"]) <= cutoff]
            # Clear HOLD once effective current_dues drops to <= Rs 5,000 (SDD Section 3.2).
            hold_active = total_due > HOLD_DUES_THRESHOLD and has_consecutive_hold(effective_snaps)
            updated.append({
                "student_id": sid,
                "unpaid_bills": fmt_money(bill_due),
                "penalties": fmt_money(pen_due),
                "recovered": fmt_money(recovered),
                "current_dues": fmt_money(total_due),
                "monthly_snapshots": snapshots,
                "hold_status": "ACTIVE" if hold_active else "NONE",
            })
        return updated

    def apply_penalties(self, as_of_date: str | date) -> list[dict[str, Any]]:
        """Assess per-bill penalties using dated financial events up to as_of_date.

        Bills paid late (after due_date, even if balance is now 0.00) still receive
        penalties for the days they remained unpaid. Repeated assessment on the exact
        same (bill_id, assessed_date) raises DuplicatePenaltyError; later assessments
        with unchanged or already-capped penalty amounts are skipped idempotently.
        """
        as_of = parse_date(as_of_date)
        as_of_str = as_of.isoformat()
        with self.store.transaction():
            bills = self.store.load(BILLS_FILE)
            payments = self.store.load(PAYMENTS_FILE)
            penalties = self.store.load(PENALTIES_FILE)
            existing_dues = self.store.load(DUES_FILE)

            orig_bills = [b for b in bills if b.get("record_type", "BILL") == "BILL"]
            adjustments = [b for b in bills if b.get("record_type", "BILL") != "BILL"]
            existing_keys = {(p["bill_id"], p["assessed_date"]) for p in penalties}
            latest_as_of = _latest_penalties_map(penalties, as_of=as_of)
            created: list[dict[str, Any]] = []

            for bill in orig_bills:
                bid = bill["bill_id"]
                days_late, amt = calculate_bill_penalty_as_of(bill, adjustments, payments, as_of)
                if days_late == 0 or amt <= Decimal("0.00"):
                    continue
                if (bid, as_of_str) in existing_keys:
                    raise DuplicatePenaltyError(f"Penalty already assessed for {bid} on {as_of_str}.")
                prev = latest_as_of.get(bid)
                if prev is not None:
                    prev_amt = money(prev["amount"])
                    if amt <= prev_amt and days_late <= prev["days_late"]:
                        continue
                    if amt == prev_amt:
                        continue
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

            updated_dues = self._compute_dues_records(
                bills=bills,
                payments=payments,
                penalties=penalties,
                existing_dues=existing_dues,
            )
            if created:
                self.store.save_many({PENALTIES_FILE: penalties, DUES_FILE: updated_dues})
            else:
                self.store.save(DUES_FILE, updated_dues)
            return created

    def _net_penalty_payments_by_bill(
        self,
        payments: list[dict[str, Any]] | None = None,
        *,
        as_of_date: str | date | None = None,
        include_future: bool = False,
    ) -> dict[str, Decimal]:
        records = self.store.load(PAYMENTS_FILE) if payments is None else payments
        cutoff = None if include_future else (
            parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()
        )
        net_paid: dict[str, Decimal] = {}
        for p in records:
            if p["target_type"] != "PENALTY":
                continue
            if cutoff is not None and parse_datetime(p["timestamp"]).date() > cutoff:
                continue
            bid = p["target_id"]
            net_paid[bid] = money(
                net_paid.get(bid, Decimal("0.00")) + money(p["amount"], allow_negative=True),
                allow_negative=True,
            )
        return net_paid

    def get_penalty_balance(self, bill_id: str, *, as_of_date: str | date | None = None) -> Decimal:
        """Return remaining unpaid penalty balance effective <= as_of_date (default today IST)."""
        bid = require_non_empty(bill_id, "bill_id")
        cutoff = parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()
        latest = self._latest_penalties_by_bill(as_of=cutoff).get(bid)
        if latest is None:
            raise RecordNotFoundError(f"No penalty assessed for bill {bid}.")
        paid = self._net_penalty_payments_by_bill(as_of_date=cutoff).get(bid, Decimal("0.00"))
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
        pay_dt = parse_datetime(paid_at)
        ts = pay_dt.isoformat(timespec="seconds")

        with self.store.transaction():
            penalties = self.store.load(PENALTIES_FILE)
            latest = _latest_penalties_map(penalties).get(bid)
            if latest is None:
                raise RecordNotFoundError(f"No penalty assessed for bill {bid}.")

            applicable = _latest_penalties_map(penalties, as_of=pay_dt.date()).get(bid)
            if applicable is None:
                earliest = min(
                    (parse_date(p["assessed_date"]) for p in penalties if p["bill_id"] == bid)
                )
                raise ValidationError(
                    f"Penalty payment date ({pay_dt.date().isoformat()}) cannot precede penalty assessment date "
                    f"({earliest.isoformat()}) for bill {bid}."
                )

            payments = self.store.load(PAYMENTS_FILE)
            pid = (
                require_non_empty(payment_id, "payment_id")
                if payment_id is not None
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
                    and parse_datetime(p["timestamp"]) == pay_dt
                ):
                    raise DuplicatePaymentError(
                        f"Duplicate penalty payment detected for {bid} ({fmt_money(paid_amt)} at {ts})."
                    )

            paid_as_of = Decimal("0.00")
            paid_so_far = Decimal("0.00")
            for p in payments:
                if p["target_type"] == "PENALTY" and p["target_id"] == bid:
                    amt = money(p["amount"], allow_negative=True)
                    paid_so_far += amt
                    if parse_datetime(p["timestamp"]).date() <= pay_dt.date():
                        paid_as_of += amt

            bal_as_of = money(max(Decimal("0.00"), money(applicable["amount"]) - paid_as_of))
            if paid_amt > bal_as_of:
                raise InvalidAmountError(
                    f"Overpayment rejected for penalty on {bid} as of {pay_dt.date().isoformat()}: "
                    f"payment {fmt_money(paid_amt)} exceeds assessed balance {fmt_money(bal_as_of)}."
                )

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
            bills = self.store.load(BILLS_FILE)
            existing_dues = self.store.load(DUES_FILE)
            updated_dues = self._compute_dues_records(
                bills=bills,
                payments=payments,
                penalties=penalties,
                existing_dues=existing_dues,
            )
            self.store.save_many({PAYMENTS_FILE: payments, DUES_FILE: updated_dues})
            return rec

    def recompute_dues(
        self,
        snapshot_month: str | None = None,
        *,
        as_of_date: str | date | None = None,
    ) -> list[dict[str, Any]]:
        """Recompute current_dues (unpaid bills + unpaid penalties) and HOLD status <= cutoff."""
        snap_month = validate_month(snapshot_month) if snapshot_month else None
        cutoff = parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()
        with self.store.transaction():
            updated = self._compute_dues_records(
                bills=self.store.load(BILLS_FILE),
                payments=self.store.load(PAYMENTS_FILE),
                penalties=self.store.load(PENALTIES_FILE),
                existing_dues=self.store.load(DUES_FILE),
                snapshot_month=snap_month,
                as_of_date=cutoff,
            )
            self.store.save(DUES_FILE, updated)
            return updated

    def compute_dues_as_of(
        self,
        as_of_date: str | date,
        *,
        bills: list[dict[str, Any]] | None = None,
        payments: list[dict[str, Any]] | None = None,
        penalties: list[dict[str, Any]] | None = None,
        dues_records: list[dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Reconstruct unpaid bills, net penalties, recovered debt, total dues, and HOLD <= as_of_date."""
        as_of = parse_date(as_of_date)
        bills = self.store.load(BILLS_FILE) if bills is None else bills
        payments = self.store.load(PAYMENTS_FILE) if payments is None else payments
        penalties = self.store.load(PENALTIES_FILE) if penalties is None else penalties
        dues_records = self.store.load(DUES_FILE) if dues_records is None else dues_records
        snaps_by_student = {r["student_id"]: r.get("monthly_snapshots", []) for r in dues_records}

        totals: dict[str, Decimal] = {}
        bill_student: dict[str, str] = {}
        for b in bills:
            rec_type = b.get("record_type", "BILL")
            eff_date = bill_effective_date(b)
            if rec_type == "BILL":
                if eff_date <= as_of:
                    bid = b["bill_id"]
                    bill_student[bid] = b["student_id"]
                    totals[bid] = totals.get(bid, Decimal("0.00")) + money(b["total"], allow_negative=True)
            else:
                oid = b["original_bill_id"]
                if eff_date <= as_of and oid in bill_student:
                    totals[oid] = totals.get(oid, Decimal("0.00")) + money(b["total"], allow_negative=True)

        bill_paid: dict[str, Decimal] = {}
        pen_paid: dict[str, Decimal] = {}
        recovered_by_student: dict[str, Decimal] = {}
        for p in payments:
            if parse_datetime(p["timestamp"]).date() > as_of:
                continue
            amt = money(p["amount"], allow_negative=True)
            if p.get("record_type") == "SETTLEMENT_RECOVERY":
                sid = p["student_id"]
                recovered_by_student[sid] = money(recovered_by_student.get(sid, Decimal("0.00")) + amt)
            if p["target_type"] == "BILL":
                bill_paid[p["target_id"]] = bill_paid.get(p["target_id"], Decimal("0.00")) + amt
            elif p["target_type"] == "PENALTY":
                pen_paid[p["target_id"]] = pen_paid.get(p["target_id"], Decimal("0.00")) + amt

        unpaid_bills: dict[str, Decimal] = {}
        for bid, sid in bill_student.items():
            bal = money(max(Decimal("0.00"), totals.get(bid, Decimal("0.00")) - bill_paid.get(bid, Decimal("0.00"))))
            unpaid_bills[sid] = money(unpaid_bills.get(sid, Decimal("0.00")) + bal)

        latest_pen = _latest_penalties_map(penalties, as_of=as_of)
        unpaid_pen: dict[str, Decimal] = {}
        for bid, p in latest_pen.items():
            sid = p["student_id"]
            net = money(max(Decimal("0.00"), money(p["amount"]) - pen_paid.get(bid, Decimal("0.00"))))
            unpaid_pen[sid] = money(unpaid_pen.get(sid, Decimal("0.00")) + net)

        result: dict[str, dict[str, Any]] = {}
        for sid in sorted(set(unpaid_bills) | set(unpaid_pen) | set(snaps_by_student) | set(recovered_by_student)):
            bill_due = unpaid_bills.get(sid, Decimal("0.00"))
            pen_due = unpaid_pen.get(sid, Decimal("0.00"))
            recovered = recovered_by_student.get(sid, Decimal("0.00"))
            total_due = money(bill_due + pen_due)
            snaps = [s for s in snaps_by_student.get(sid, []) if month_end_date(s["month"]) <= as_of]
            is_hold = total_due > HOLD_DUES_THRESHOLD and has_consecutive_hold(snaps)
            result[sid] = {
                "student_id": sid,
                "unpaid_bills": fmt_money(bill_due),
                "penalties": fmt_money(pen_due),
                "recovered": fmt_money(recovered),
                "current_dues": fmt_money(total_due),
                "monthly_snapshots": snaps,
                "hold_status": "ACTIVE" if is_hold else "NONE",
            }
        return result

    def get_open_dues_items_as_of(
        self,
        student_id: str,
        as_of_date: str | date,
        *,
        bills: list[dict[str, Any]] | None = None,
        payments: list[dict[str, Any]] | None = None,
        penalties: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return student's open BILL and PENALTY items <= as_of_date in FIFO order.

        Used by SettlementService to allocate deposit recoveries deterministically
        (oldest bills first by due_date, then oldest penalties by assessed_date).
        """
        sid = require_non_empty(student_id, "student_id")
        as_of = parse_date(as_of_date)
        bills = self.store.load(BILLS_FILE) if bills is None else bills
        payments = self.store.load(PAYMENTS_FILE) if payments is None else payments
        penalties = self.store.load(PENALTIES_FILE) if penalties is None else penalties

        totals: dict[str, Decimal] = {}
        bill_meta: dict[str, dict[str, Any]] = {}
        for b in bills:
            if b["student_id"] != sid:
                continue
            eff_date = bill_effective_date(b)
            if eff_date > as_of:
                continue
            if b.get("record_type", "BILL") == "BILL":
                bid = b["bill_id"]
                bill_meta[bid] = b
                totals[bid] = totals.get(bid, Decimal("0.00")) + money(b["total"], allow_negative=True)
            else:
                oid = b["original_bill_id"]
                if oid in bill_meta:
                    totals[oid] = totals.get(oid, Decimal("0.00")) + money(b["total"], allow_negative=True)

        bill_paid: dict[str, Decimal] = {}
        pen_paid: dict[str, Decimal] = {}
        for p in payments:
            if p["student_id"] != sid or parse_datetime(p["timestamp"]).date() > as_of:
                continue
            amt = money(p["amount"], allow_negative=True)
            if p["target_type"] == "BILL":
                bill_paid[p["target_id"]] = bill_paid.get(p["target_id"], Decimal("0.00")) + amt
            elif p["target_type"] == "PENALTY":
                pen_paid[p["target_id"]] = pen_paid.get(p["target_id"], Decimal("0.00")) + amt

        open_bills: list[dict[str, Any]] = []
        for bid, b in bill_meta.items():
            bal = money(max(Decimal("0.00"), totals.get(bid, Decimal("0.00")) - bill_paid.get(bid, Decimal("0.00"))))
            if bal > Decimal("0.00"):
                open_bills.append({
                    "target_type": "BILL",
                    "target_id": bid,
                    "sort_date": b["due_date"],
                    "balance": bal,
                })
        open_bills.sort(key=lambda item: (item["sort_date"], item["target_id"]))

        latest_pen = _latest_penalties_map(penalties, as_of=as_of)
        open_pens: list[dict[str, Any]] = []
        for bid, pen in latest_pen.items():
            if pen["student_id"] != sid:
                continue
            bal = money(max(Decimal("0.00"), money(pen["amount"]) - pen_paid.get(bid, Decimal("0.00"))))
            if bal > Decimal("0.00"):
                open_pens.append({
                    "target_type": "PENALTY",
                    "target_id": bid,
                    "sort_date": pen["assessed_date"],
                    "balance": bal,
                })
        open_pens.sort(key=lambda item: (item["sort_date"], item["target_id"]))

        return open_bills + open_pens

    def get_student_dues_as_of(self, student_id: str, as_of_date: str | date) -> dict[str, Any]:
        sid = require_non_empty(student_id, "student_id")
        all_dues = self.compute_dues_as_of(as_of_date)
        return all_dues.get(
            sid,
            {
                "student_id": sid,
                "unpaid_bills": "0.00",
                "penalties": "0.00",
                "current_dues": "0.00",
                "monthly_snapshots": [],
                "hold_status": "NONE",
            },
        )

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
