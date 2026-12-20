"""Permanent vacating financial settlement (PS-070 BR-12 / SET-BR-01, 02, 03; DEC-013)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.dal import json_store
from app.dal.json_store import (
    BILLS_FILE,
    DEPOSITS_FILE,
    DUES_FILE,
    PAYMENTS_FILE,
    PENALTIES_FILE,
    SETTLEMENTS_FILE,
    JsonStore,
    fmt_money,
    format_datetime,
    money,
    parse_date,
    parse_datetime,
    require_non_empty,
)
from app.exceptions import AlreadySettledError, DuplicateRecordError, RecordNotFoundError, ValidationError
from app.finance.deposits import DepositService, deposit_cycle_id, is_deposit_settled
from app.finance.penalties import PenaltyAndDuesService, bill_effective_date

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
        cycle_id: str | None = None,
    ) -> dict[str, Any]:
        sid = require_non_empty(student_id, "student_id")
        vdate = parse_date(vacate_date)
        if isinstance(notice_days, bool) or not isinstance(notice_days, int) or notice_days < 0:
            raise ValidationError(f"notice_days must be a non-negative integer, got {notice_days!r}.")
        order = forfeiture_order.strip().upper()
        if order not in VALID_ORDERS:
            raise ValidationError(f"forfeiture_order must be one of {VALID_ORDERS}, got {forfeiture_order!r}.")
        requested_cycle = require_non_empty(cycle_id, "cycle_id") if cycle_id is not None else None

        with self.store.transaction():
            settlements = self.store.load(SETTLEMENTS_FILE)
            deposits = self.store.load(DEPOSITS_FILE)
            bills = self.store.load(BILLS_FILE)
            payments = self.store.load(PAYMENTS_FILE)
            penalties = self.store.load(PENALTIES_FILE)
            existing_dues = self.store.load(DUES_FILE)

            active_deposit: dict[str, Any] | None = None
            if requested_cycle is not None:
                matched_dep = next(
                    (
                        d
                        for d in reversed(deposits)
                        if d["student_id"] == sid
                        and (deposit_cycle_id(d) == requested_cycle or d["deposit_id"] == requested_cycle)
                    ),
                    None,
                )
                if matched_dep is None:
                    raise RecordNotFoundError(f"No deposit found for student {sid} in cycle {requested_cycle}.")
                if is_deposit_settled(matched_dep, settlements):
                    raise AlreadySettledError(f"Settlement already completed for student {sid} cycle {requested_cycle}.")
                active_deposit = matched_dep
            else:
                unsettled = [
                    d for d in deposits if d["student_id"] == sid and not is_deposit_settled(d, settlements)
                ]
                if len(unsettled) > 1:
                    cycle_list = ", ".join(deposit_cycle_id(d) for d in unsettled)
                    raise ValidationError(
                        f"Multiple unsettled deposit cycles exist for student {sid} ({cycle_list}); "
                        "specify cycle_id explicitly."
                    )
                if len(unsettled) == 1:
                    active_deposit = unsettled[0]
                elif any(s["student_id"] == sid for s in settlements):
                    raise AlreadySettledError(f"Settlement already completed for student {sid}.")

            dep_status_at_settlement: str | None = None
            if active_deposit is not None:
                if vdate < parse_date(active_deposit["allotment_date"]):
                    raise ValidationError(
                        f"vacate_date ({vdate.isoformat()}) cannot precede allotment date "
                        f"({active_deposit['allotment_date']}) for cycle {deposit_cycle_id(active_deposit)}."
                    )
                dep_status_at_settlement = active_deposit["status"]
                if active_deposit["status"] == "PAID":
                    paid_at = active_deposit.get("paid_at")
                    if paid_at is None or parse_datetime(paid_at).date() <= vdate:
                        deposit = money(active_deposit["amount"])
                    else:
                        # Paid after vacate_date: do not treat as money received as of vacate_date.
                        deposit = Decimal("0.00")
                        dep_status_at_settlement = "PAID_AFTER_VACATE"
                else:
                    # PENDING or EXPIRED deposits are never treated as money received.
                    deposit = Decimal("0.00")
            else:
                deposit = Decimal("0.00")

            dues_as_of = self.dues_service.compute_dues_as_of(
                vdate,
                bills=bills,
                payments=payments,
                penalties=penalties,
                dues_records=existing_dues,
            )
            dues = money(dues_as_of.get(sid, {}).get("current_dues", "0.00"))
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

            base_set_id = f"SET-{vdate.isoformat()}-{sid}"
            existing_ids = {s["settlement_id"] for s in settlements}
            if base_set_id in existing_ids:
                seq = sum(1 for s in settlements if s["student_id"] == sid) + 1
                settlement_id = f"{base_set_id}-{seq}"
            else:
                settlement_id = base_set_id

            if any(p.get("record_type") == "SETTLEMENT_RECOVERY" and p.get("settlement_id") == settlement_id for p in payments):
                raise DuplicateRecordError(f"Settlement recovery already recorded for {settlement_id}.")

            # Policy (explicit, auditable): deposit applies to forfeiture and damages before dues,
            # leaving any unrecovered shortfall traceable to the underlying open bill/penalty items.
            available_for_dues = money(max(Decimal("0.00"), deposit - forfeiture - damages))
            target_recovery = money(min(dues, available_for_dues))

            recoveries_summary: list[dict[str, str]] = []
            recovered_total = Decimal("0.00")
            recovery_ts = format_datetime(vdate.isoformat())
            existing_payment_ids = {p["payment_id"] for p in payments}

            if target_recovery > Decimal("0.00"):
                open_items = self.dues_service.get_open_dues_items_as_of(
                    sid,
                    vdate,
                    bills=bills,
                    payments=payments,
                    penalties=penalties,
                )
                remaining_to_allocate = target_recovery
                for item in open_items:
                    if remaining_to_allocate <= Decimal("0.00"):
                        break
                    alloc = money(min(item["balance"], remaining_to_allocate))
                    if alloc <= Decimal("0.00"):
                        continue
                    rec_id = f"REC-{settlement_id}-{item['target_type']}-{item['target_id']}"
                    if rec_id in existing_payment_ids:
                        raise DuplicateRecordError(f"Duplicate settlement recovery ID: {rec_id}")
                    payments.append({
                        "payment_id": rec_id,
                        "student_id": sid,
                        "target_type": item["target_type"],
                        "target_id": item["target_id"],
                        "record_type": "SETTLEMENT_RECOVERY",
                        "amount": fmt_money(alloc),
                        "mode": "SETTLEMENT",
                        "timestamp": recovery_ts,
                        "original_record_id": settlement_id,
                        "settlement_id": settlement_id,
                        "reason": f"Recovered from deposit during settlement {settlement_id}",
                    })
                    existing_payment_ids.add(rec_id)
                    recoveries_summary.append({
                        "recovery_id": rec_id,
                        "target_type": item["target_type"],
                        "target_id": item["target_id"],
                        "amount": fmt_money(alloc),
                    })
                    recovered_total = money(recovered_total + alloc)
                    remaining_to_allocate = money(remaining_to_allocate - alloc)

            record = {
                "settlement_id": settlement_id,
                "student_id": sid,
                "deposit_id": active_deposit["deposit_id"] if active_deposit is not None else None,
                "cycle_id": deposit_cycle_id(active_deposit) if active_deposit is not None else None,
                "deposit_status_at_settlement": dep_status_at_settlement,
                "vacate_date": vdate.isoformat(),
                "notice_days": notice_days,
                "forfeiture_order": order,
                "deposit": fmt_money(deposit),
                "forfeiture": fmt_money(forfeiture),
                "dues": fmt_money(dues),
                "recovered_amount": fmt_money(recovered_total),
                "recoveries": recoveries_summary,
                "damages": fmt_money(damages),
                "refund": fmt_money(refund),
                "recoverable_balance": fmt_money(recoverable),
                "status": status,
            }
            settlements.append(record)

            updates: dict[str, list[dict[str, Any]]] = {SETTLEMENTS_FILE: settlements}
            if recovered_total > Decimal("0.00"):
                updates[PAYMENTS_FILE] = payments
                sync_cutoff = json_store.today_ist()
                # Refresh derived bill status cache as of today IST while leaving original bill totals untouched.
                net_by_bill: dict[str, Decimal] = {}
                total_by_bill: dict[str, Decimal] = {}
                for b in bills:
                    if bill_effective_date(b) > sync_cutoff:
                        continue
                    if b.get("record_type", "BILL") == "BILL":
                        total_by_bill[b["bill_id"]] = total_by_bill.get(b["bill_id"], Decimal("0.00")) + money(
                            b["total"], allow_negative=True
                        )
                    else:
                        oid = b["original_bill_id"]
                        total_by_bill[oid] = total_by_bill.get(oid, Decimal("0.00")) + money(
                            b["total"], allow_negative=True
                        )
                for p in payments:
                    if parse_datetime(p["timestamp"]).date() > sync_cutoff:
                        continue
                    if p["target_type"] == "BILL":
                        net_by_bill[p["target_id"]] = net_by_bill.get(p["target_id"], Decimal("0.00")) + money(
                            p["amount"], allow_negative=True
                        )
                touched_bills = {r["target_id"] for r in recoveries_summary if r["target_type"] == "BILL"}
                if touched_bills:
                    for b in bills:
                        if b.get("record_type", "BILL") == "BILL" and b["bill_id"] in touched_bills:
                            net_paid = net_by_bill.get(b["bill_id"], Decimal("0.00"))
                            bal = money(max(Decimal("0.00"), total_by_bill.get(b["bill_id"], Decimal("0.00")) - net_paid))
                            b["paid"] = fmt_money(max(Decimal("0.00"), net_paid))
                            b["status"] = "PAID" if bal == Decimal("0.00") else ("PARTIAL" if net_paid > Decimal("0.00") else "UNPAID")
                    updates[BILLS_FILE] = bills
                updates[DUES_FILE] = self.dues_service._compute_dues_records(
                    bills=bills,
                    payments=payments,
                    penalties=penalties,
                    existing_dues=existing_dues,
                )

            if active_deposit is not None:
                active_deposit["prior_status"] = active_deposit["status"]
                active_deposit["status"] = "SETTLED"
                active_deposit["settled_at"] = vdate.isoformat()
                active_deposit["settlement_id"] = settlement_id
                updates[DEPOSITS_FILE] = deposits

            self.store.save_many(updates)
            return record
