"""Monthly billing, adjustments, and append-only payments (FIN-BR-09, 12; DEC-008, DEC-009)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.dal import json_store
from app.dal.json_store import (
    BILLS_FILE,
    PAYMENTS_FILE,
    JsonStore,
    fmt_money,
    format_datetime,
    money,
    month_end_date,
    next_month_due_date,
    now_iso,
    parse_date,
    parse_datetime,
    parse_event_date,
    require_non_empty,
    validate_month,
)
from app.exceptions import (
    DuplicateBillError,
    DuplicatePaymentError,
    InvalidAmountError,
    MissingMessDataError,
    RecordNotFoundError,
    ValidationError,
)
from app.integration.contracts import MessSummary


class BillingService:
    """Manages bills.json and append-only bill payments/reversals in payments.json."""

    def __init__(self, store: JsonStore) -> None:
        self.store = store

    def generate_bill(
        self,
        student_id: str,
        month: str,
        rent_charge: Any,
        mess_summary: MessSummary | dict[str, Any] | None,
        *,
        due_date: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate rent + mess - rebate + guest + extras into a unique monthly bill."""
        sid = require_non_empty(student_id, "student_id")
        period = validate_month(month)
        rent = money(rent_charge)

        if mess_summary is None:
            raise MissingMessDataError(f"Mess summary missing for {sid} ({period}).")
        if isinstance(mess_summary, MessSummary):
            raw_mess = {
                "mess_fee": mess_summary.mess_fee,
                "rebate": mess_summary.rebate,
                "guest": mess_summary.guest,
                "extras": mess_summary.extras,
                "flags": list(mess_summary.flags),
            }
        elif isinstance(mess_summary, dict):
            raw_mess = mess_summary
        else:
            raise MissingMessDataError(f"Invalid mess summary type for {sid} ({period}).")

        # Never silently convert missing mess fields to zero (SDD Section 3.2).
        for field in ("mess_fee", "rebate", "guest", "extras"):
            if field not in raw_mess or raw_mess[field] is None:
                raise MissingMessDataError(f"Missing required mess field '{field}' for {sid} ({period}).")

        mess_fee = money(raw_mess["mess_fee"])
        rebate = money(raw_mess["rebate"])
        guest = money(raw_mess["guest"])
        extras = money(raw_mess["extras"])
        total = money(rent + mess_fee - rebate + guest + extras, allow_negative=True)
        if total < Decimal("0.00"):
            raise InvalidAmountError(f"Computed bill total cannot be negative ({fmt_money(total)}).")

        with self.store.transaction():
            bills = self.store.load(BILLS_FILE)
            bill_id = f"BILL-{period}-{sid}"
            if any(b["bill_id"] == bill_id for b in bills):
                raise DuplicateBillError(f"Bill {bill_id} already exists. Use an adjustment/credit note for corrections.")

            due_dt = parse_date(due_date) if due_date else parse_date(next_month_due_date(period))
            y, m = map(int, period.split("-"))
            if due_dt < date(y, m, 1):
                raise ValidationError(
                    f"Bill due_date ({due_dt.isoformat()}) cannot precede billing month {period}."
                )
            due_str = due_dt.isoformat()
            record = {
                "bill_id": bill_id,
                "record_type": "BILL",
                "original_bill_id": None,
                "student_id": sid,
                "month": period,
                "rent": fmt_money(rent),
                "mess": fmt_money(mess_fee),
                "rebate": fmt_money(rebate),
                "guest": fmt_money(guest),
                "extras": fmt_money(extras),
                "total": fmt_money(total),
                "paid": "0.00",
                "due_date": due_str,
                "status": "PAID" if total == Decimal("0.00") else "UNPAID",
                "flags": list(raw_mess.get("flags", [])),
                "reason": None,
            }
            bills.append(record)
            self.store.save(BILLS_FILE, bills)
            return record

    def create_adjustment(
        self,
        original_bill_id: str,
        amount: Any,
        reason: str,
        *,
        record_type: str = "CREDIT_NOTE",
        created_at: str | date | datetime | None = None,
    ) -> dict[str, Any]:
        """Append a CREDIT_NOTE or ADJUSTMENT linked to original_bill_id (DEC-009)."""
        orig_id = require_non_empty(original_bill_id, "original_bill_id")
        why = require_non_empty(reason, "reason")
        rtype = record_type.strip().upper()
        if rtype not in ("CREDIT_NOTE", "ADJUSTMENT"):
            raise ValidationError(f"record_type must be CREDIT_NOTE or ADJUSTMENT, got {record_type!r}.")

        with self.store.transaction():
            bills = self.store.load(BILLS_FILE)
            orig = next((b for b in bills if b["bill_id"] == orig_id and b.get("record_type", "BILL") == "BILL"), None)
            if orig is None:
                raise RecordNotFoundError(f"Original bill not found: {orig_id}")

            if rtype == "CREDIT_NOTE":
                signed_amt = -money(amount, allow_zero=False)
            else:
                signed_amt = money(amount, allow_negative=True, allow_zero=False)

            current_total = self._bill_adjusted_total(bills, orig_id)
            if current_total + signed_amt < Decimal("0.00"):
                raise InvalidAmountError(
                    f"{rtype} of {fmt_money(signed_amt)} would reduce bill {orig_id} total below 0.00."
                )

            if created_at is None:
                created_ts = now_iso()
            elif isinstance(created_at, datetime):
                created_ts = format_datetime(created_at)
            elif isinstance(created_at, date):
                created_ts = created_at.isoformat()
            elif isinstance(created_at, str) and ("T" in created_at or "t" in created_at or " " in created_at.strip()):
                created_ts = format_datetime(created_at)
            else:
                created_ts = parse_date(created_at).isoformat()

            seq = sum(1 for b in bills if b.get("original_bill_id") == orig_id) + 1
            adj = {
                "bill_id": f"{'CR' if rtype == 'CREDIT_NOTE' else 'ADJ'}-{orig_id}-{seq}",
                "record_type": rtype,
                "original_bill_id": orig_id,
                "student_id": orig["student_id"],
                "month": orig["month"],
                "rent": "0.00",
                "mess": "0.00",
                "rebate": "0.00",
                "guest": "0.00",
                "extras": "0.00",
                "total": fmt_money(signed_amt),
                "paid": "0.00",
                "due_date": orig["due_date"],
                "status": "APPLIED",
                "flags": [],
                "reason": why,
                "created_at": created_ts,
            }
            bills.append(adj)
            self._sync_bill_status(bills, self.store.load(PAYMENTS_FILE), orig_id)
            self.store.save(BILLS_FILE, bills)
            return adj

    def _bill_adjusted_total(self, bills: list[dict[str, Any]], bill_id: str) -> Decimal:
        total = Decimal("0.00")
        for b in bills:
            if b["bill_id"] == bill_id or b.get("original_bill_id") == bill_id:
                total += money(b["total"], allow_negative=True)
        return money(total, allow_negative=True)

    def _bill_effective_date(self, bill: dict[str, Any]) -> date:
        raw = bill.get("effective_date") or bill.get("created_at")
        return parse_event_date(raw) if raw else month_end_date(bill["month"])

    def _net_payments_for_bill(
        self,
        payments: list[dict[str, Any]],
        bill_id: str,
        *,
        as_of_date: str | date | None = None,
        include_future: bool = False,
    ) -> Decimal:
        """Sum signed BILL ledger entries effective <= cutoff (or all entries if include_future=True)."""
        cutoff = None if include_future else (
            parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()
        )
        paid = Decimal("0.00")
        for p in payments:
            if p["target_type"] != "BILL" or p["target_id"] != bill_id:
                continue
            if cutoff is not None and parse_datetime(p["timestamp"]).date() > cutoff:
                continue
            paid += money(p["amount"], allow_negative=True)
        return money(paid, allow_negative=True)

    def _effective_bill_total_for_collection(
        self,
        bills: list[dict[str, Any]],
        bill_id: str,
        cutoff: date,
    ) -> Decimal:
        """Compute bill total for payment collection: original bill + adjustments <= cutoff.

        Always includes the original bill total so legitimate advance payments against
        a not-yet-effective bill are permitted, while excluding future-dated credit or
        debit adjustments that have not taken effect by ``cutoff``.
        """
        total = Decimal("0.00")
        for b in bills:
            if b["bill_id"] == bill_id and b.get("record_type", "BILL") == "BILL":
                total += money(b["total"], allow_negative=True)
            elif b.get("original_bill_id") == bill_id and self._bill_effective_date(b) <= cutoff:
                total += money(b["total"], allow_negative=True)
        return money(total, allow_negative=True)

    def compute_bill_display_state(
        self,
        bills: list[dict[str, Any]],
        payments: list[dict[str, Any]],
        bill: dict[str, Any],
        *,
        as_of_date: str | date | None = None,
    ) -> tuple[Decimal, Decimal, str]:
        """Return (balance, effective_paid, status) for a BILL record as of cutoff.

        A bill whose effective date is strictly after ``cutoff`` is never reported
        as PAID; any payments recorded against it before its effective date are
        preserved and reported as paid with status ``PENDING``.
        """
        cutoff = parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()
        bill_id = bill["bill_id"]
        net_paid = self._net_payments_for_bill(payments, bill_id, as_of_date=cutoff)
        shown_paid = money(max(Decimal("0.00"), net_paid))

        if self._bill_effective_date(bill) > cutoff:
            return Decimal("0.00"), shown_paid, "PENDING"

        adj_total = Decimal("0.00")
        for b in bills:
            if (b["bill_id"] == bill_id or b.get("original_bill_id") == bill_id) and self._bill_effective_date(b) <= cutoff:
                adj_total += money(b["total"], allow_negative=True)
        adj_total = money(adj_total, allow_negative=True)
        balance = money(max(Decimal("0.00"), adj_total - net_paid))
        if balance == Decimal("0.00"):
            status = "PAID"
        elif net_paid > Decimal("0.00"):
            status = "PARTIAL"
        else:
            status = "UNPAID"
        return balance, shown_paid, status

    def _sync_bill_status(
        self,
        bills: list[dict[str, Any]],
        payments: list[dict[str, Any]],
        bill_id: str,
        *,
        as_of_date: str | date | None = None,
    ) -> Decimal:
        orig = next((b for b in bills if b["bill_id"] == bill_id), None)
        if orig is None:
            raise RecordNotFoundError(f"Bill not found: {bill_id}")
        balance, shown_paid, status = self.compute_bill_display_state(
            bills, payments, orig, as_of_date=as_of_date
        )
        orig["paid"] = fmt_money(shown_paid)
        orig["status"] = status
        return balance

    def get_bill_balance(self, bill_id: str, *, as_of_date: str | date | None = None) -> Decimal:
        bid = require_non_empty(bill_id, "bill_id")
        cutoff = parse_date(as_of_date) if as_of_date is not None else json_store.today_ist()
        bills = self.store.load(BILLS_FILE)
        orig = next((b for b in bills if b["bill_id"] == bid and b.get("record_type", "BILL") == "BILL"), None)
        if orig is None:
            raise RecordNotFoundError(f"Bill not found: {bid}")
        if self._bill_effective_date(orig) > cutoff:
            return Decimal("0.00")
        total = Decimal("0.00")
        for b in bills:
            if (b["bill_id"] == bid or b.get("original_bill_id") == bid) and self._bill_effective_date(b) <= cutoff:
                total += money(b["total"], allow_negative=True)
        payments = self.store.load(PAYMENTS_FILE)
        net_paid = self._net_payments_for_bill(payments, bid, as_of_date=cutoff)
        return money(max(Decimal("0.00"), total - net_paid))

    def record_bill_payment(
        self,
        bill_id: str,
        amount: Any,
        paid_at: str | datetime,
        *,
        payment_id: str | None = None,
        mode: str = "UNSPECIFIED",
    ) -> dict[str, Any]:
        """Record a full or partial bill payment (append-only, duplicate-checked).

        Advance payment policy: PS-070, SDD v1.4, and TDL v1.3 do not prohibit paying
        an existing generated bill before its effective date (created_at, or month-end
        for bills without created_at). Advance payments are therefore permitted, while
        historical dues and penalty reconstructions keep the bill excluded until its
        effective date so a bill never appears paid before it becomes effective.
        """
        bid = require_non_empty(bill_id, "bill_id")
        paid_amt = money(amount, allow_zero=False)
        pay_dt = parse_datetime(paid_at)
        ts = pay_dt.isoformat(timespec="seconds")

        with self.store.transaction():
            bills = self.store.load(BILLS_FILE)
            orig = next((b for b in bills if b["bill_id"] == bid and b.get("record_type", "BILL") == "BILL"), None)
            if orig is None:
                raise RecordNotFoundError(f"Bill not found: {bid}")

            payments = self.store.load(PAYMENTS_FILE)
            pid = (
                require_non_empty(payment_id, "payment_id")
                if payment_id is not None
                else f"PAY-{bid}-{sum(1 for p in payments if p['target_type'] == 'BILL' and p['target_id'] == bid) + 1}"
            )
            if any(p["payment_id"] == pid for p in payments):
                raise DuplicatePaymentError(f"Payment ID {pid} already exists.")

            reversed_ids = {p["original_record_id"] for p in payments if p.get("record_type") == "REVERSAL"}
            for p in payments:
                if (
                    p["target_type"] == "BILL"
                    and p["target_id"] == bid
                    and p.get("record_type") == "PAYMENT"
                    and p["payment_id"] not in reversed_ids
                    and money(p["amount"]) == paid_amt
                    and parse_datetime(p["timestamp"]) == pay_dt
                ):
                    raise DuplicatePaymentError(
                        f"Duplicate payment detected for {bid} ({fmt_money(paid_amt)} at {ts})."
                    )

            # Overpayment check excludes future-dated adjustments (effective > max(today, pay_date))
            # so a future credit note cannot reduce the amount collectible today, while still
            # netting all committed payments (including future-dated) to prevent double collection.
            collection_cutoff = max(json_store.today_ist(), pay_dt.date())
            collectible_total = self._effective_bill_total_for_collection(bills, bid, collection_cutoff)
            committed_balance = money(
                max(
                    Decimal("0.00"),
                    collectible_total - self._net_payments_for_bill(payments, bid, include_future=True),
                )
            )
            if paid_amt > committed_balance:
                raise InvalidAmountError(
                    f"Overpayment rejected for {bid}: payment {fmt_money(paid_amt)} exceeds balance {fmt_money(committed_balance)}."
                )

            bill_eff = self._bill_effective_date(orig)
            is_advance = pay_dt.date() < bill_eff
            rec = {
                "payment_id": pid,
                "student_id": orig["student_id"],
                "target_type": "BILL",
                "target_id": bid,
                "record_type": "PAYMENT",
                "amount": fmt_money(paid_amt),
                "mode": mode,
                "timestamp": ts,
                "original_record_id": None,
                "reason": "Advance bill payment" if is_advance else "Monthly bill payment",
            }
            if is_advance:
                rec["is_advance"] = True
            payments.append(rec)
            self._sync_bill_status(bills, payments, bid)
            self.store.save_many({PAYMENTS_FILE: payments, BILLS_FILE: bills})
            return rec

    def reverse_payment(
        self, original_payment_id: str, reason: str, reversed_at: str | datetime
    ) -> dict[str, Any]:
        """Append a compensating REVERSAL record without modifying the original (DEC-008)."""
        orig_pid = require_non_empty(original_payment_id, "original_payment_id")
        why = require_non_empty(reason, "reason")
        rev_dt = parse_datetime(reversed_at)
        ts = rev_dt.isoformat(timespec="seconds")

        with self.store.transaction():
            payments = self.store.load(PAYMENTS_FILE)
            orig = next((p for p in payments if p["payment_id"] == orig_pid and p.get("record_type") == "PAYMENT"), None)
            if orig is None:
                raise RecordNotFoundError(f"Original payment not found: {orig_pid}")
            if any(p.get("original_record_id") == orig_pid and p.get("record_type") == "REVERSAL" for p in payments):
                raise DuplicatePaymentError(f"Payment {orig_pid} has already been reversed.")
            if orig["target_type"] not in ("BILL", "PENALTY"):
                raise ValidationError("Only BILL and PENALTY payment reversals are supported by BillingService.")
            orig_dt = parse_datetime(orig["timestamp"])
            if rev_dt < orig_dt:
                raise ValidationError(
                    f"Reversal timestamp ({ts}) cannot precede original payment timestamp "
                    f"({orig_dt.isoformat(timespec='seconds')})."
                )

            rev = {
                "payment_id": f"REV-{orig_pid}",
                "student_id": orig["student_id"],
                "target_type": orig["target_type"],
                "target_id": orig["target_id"],
                "record_type": "REVERSAL",
                "amount": fmt_money(-money(orig["amount"])),
                "mode": orig.get("mode", "REVERSAL"),
                "timestamp": ts,
                "original_record_id": orig_pid,
                "reason": why,
            }
            payments.append(rev)
            if orig["target_type"] == "BILL":
                bills = self.store.load(BILLS_FILE)
                self._sync_bill_status(bills, payments, orig["target_id"])
                self.store.save_many({PAYMENTS_FILE: payments, BILLS_FILE: bills})
            else:
                self.store.save(PAYMENTS_FILE, payments)
            return rev
