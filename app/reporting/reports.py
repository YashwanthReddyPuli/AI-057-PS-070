"""Five documented text-table reports (SDD Section 6 / Reporting)."""

from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal
from typing import Any

from app.dal.json_store import (
    BILLS_FILE,
    DEPOSITS_FILE,
    DUES_FILE,
    PAYMENTS_FILE,
    PENALTIES_FILE,
    SETTLEMENTS_FILE,
    JsonStore,
    money,
    parse_date,
    parse_datetime,
    validate_month,
)
from app.finance.penalties import HOLD_DUES_THRESHOLD, has_consecutive_hold
from app.integration.contracts import AllotmentRoomProvider


def _month_end_date(month: str) -> date:
    y, m = map(int, validate_month(month).split("-"))
    return date(y, m, calendar.monthrange(y, m)[1])


def _render_table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, val in enumerate(row):
            widths[i] = max(widths[i], len(val))
    sep = "-+-".join("-" * w for w in widths)
    lines = [" | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)), sep]
    for row in rows:
        lines.append(" | ".join(val.ljust(widths[i]) for i, val in enumerate(row)))
    return "\n".join(lines)


class ReportService:
    """Formats reports without duplicating teammates' business logic."""

    def __init__(
        self,
        store: JsonStore,
        allotment_room_provider: AllotmentRoomProvider | None = None,
    ) -> None:
        self.store = store
        self.allotment_room = allotment_room_provider

    def occupancy_report(self, *, hostel_id: str | None = None, as_of: str | None = None) -> str:
        """Occupancy summary per hostel (requires Prajwal's provider)."""
        if self.allotment_room is None:
            return "Occupancy report unavailable: AllotmentRoomProvider (Prajwal) is not attached."
        if as_of:
            parse_date(as_of)
        entries = self.allotment_room.get_occupancy(hostel_id=hostel_id, as_of=as_of)
        if not entries:
            return "No occupancy records found."
        rows = [
            [e.hostel_id, str(e.total_beds), str(e.occupied_beds), str(e.vacant_beds), str(e.reserved_beds)]
            for e in entries
        ]
        return _render_table(["Hostel", "Total", "Occupied", "Vacant", "Reserved"], rows)

    def allotment_report(self, *, hostel_id: str | None = None) -> str:
        """Allotment list enriched with Finance deposit status."""
        if self.allotment_room is None:
            return "Allotment report unavailable: AllotmentRoomProvider (Prajwal) is not attached."
        entries = self.allotment_room.list_allotments(hostel_id=hostel_id)
        if not entries:
            return "No allotments found."
        dep_status: dict[str, str] = {}
        for dep in self.store.load(DEPOSITS_FILE):
            dep_status[dep["student_id"]] = dep["status"]
        rows = [
            [
                e.student_id,
                e.hostel_id,
                e.room_id,
                e.room_type,
                ",".join(e.flags) if e.flags else "-",
                dep_status.get(e.student_id, "PENDING"),
            ]
            for e in entries
        ]
        return _render_table(["Student", "Hostel", "Room", "Type", "Flags", "Deposit Status"], rows)

    def monthly_bills_report(self, *, month: str | None = None, student_id: str | None = None) -> str:
        """Monthly bills and adjustments from bills.json."""
        period = validate_month(month) if month else None
        bills = self.store.load(BILLS_FILE)
        filtered = [
            b
            for b in bills
            if (period is None or b["month"] == period) and (student_id is None or b["student_id"] == student_id)
        ]
        if not filtered:
            return "No bills for period"
        rows = [
            [
                b["bill_id"],
                b.get("record_type", "BILL"),
                b["student_id"],
                b["rent"],
                b["mess"],
                b["rebate"],
                b["guest"],
                b["extras"],
                b["total"],
                b["paid"],
                b["status"],
            ]
            for b in filtered
        ]
        return _render_table(
            ["Bill ID", "Type", "Student", "Rent", "Mess", "Rebate", "Guest", "Extras", "Total", "Paid", "Status"],
            rows,
        )

    def _dues_rows_as_of(self, as_of_date: date, *, hold_only: bool) -> list[list[str]]:
        """Recompute unpaid bills, net penalties, and HOLD strictly from records <= as_of_date."""
        bills = self.store.load(BILLS_FILE)
        payments = self.store.load(PAYMENTS_FILE)
        penalties = self.store.load(PENALTIES_FILE)
        dues_records = self.store.load(DUES_FILE)
        snaps_by_student = {r["student_id"]: r.get("monthly_snapshots", []) for r in dues_records}

        totals: dict[str, Decimal] = {}
        bill_student: dict[str, str] = {}
        for b in bills:
            rec_type = b.get("record_type", "BILL")
            if rec_type == "BILL":
                eff_date = parse_date(b["created_at"]) if b.get("created_at") else _month_end_date(b["month"])
                if eff_date <= as_of_date:
                    bid = b["bill_id"]
                    bill_student[bid] = b["student_id"]
                    totals[bid] = totals.get(bid, Decimal("0.00")) + money(b["total"], allow_negative=True)
            else:
                eff_date = parse_date(b["created_at"]) if b.get("created_at") else _month_end_date(b["month"])
                oid = b["original_bill_id"]
                if eff_date <= as_of_date and oid in bill_student:
                    totals[oid] = totals.get(oid, Decimal("0.00")) + money(b["total"], allow_negative=True)

        bill_paid: dict[str, Decimal] = {}
        pen_paid: dict[str, Decimal] = {}
        for p in payments:
            if parse_datetime(p["timestamp"]).date() > as_of_date:
                continue
            amt = money(p["amount"], allow_negative=True)
            if p["target_type"] == "BILL":
                bill_paid[p["target_id"]] = bill_paid.get(p["target_id"], Decimal("0.00")) + amt
            elif p["target_type"] == "PENALTY":
                pen_paid[p["target_id"]] = pen_paid.get(p["target_id"], Decimal("0.00")) + amt

        unpaid_bills: dict[str, Decimal] = {}
        for bid, sid in bill_student.items():
            bal = money(max(Decimal("0.00"), totals.get(bid, Decimal("0.00")) - bill_paid.get(bid, Decimal("0.00"))))
            unpaid_bills[sid] = money(unpaid_bills.get(sid, Decimal("0.00")) + bal)

        latest_pen: dict[str, dict[str, Any]] = {}
        for p in penalties:
            if parse_date(p["assessed_date"]) > as_of_date:
                continue
            bid = p["bill_id"]
            if bid not in latest_pen or p["days_late"] >= latest_pen[bid]["days_late"]:
                latest_pen[bid] = p

        unpaid_pen: dict[str, Decimal] = {}
        for bid, p in latest_pen.items():
            sid = p["student_id"]
            net = money(max(Decimal("0.00"), money(p["amount"]) - pen_paid.get(bid, Decimal("0.00"))))
            unpaid_pen[sid] = money(unpaid_pen.get(sid, Decimal("0.00")) + net)

        rows: list[list[str]] = []
        for sid in sorted(set(unpaid_bills) | set(unpaid_pen) | set(snaps_by_student)):
            bill_due = unpaid_bills.get(sid, Decimal("0.00"))
            pen_due = unpaid_pen.get(sid, Decimal("0.00"))
            total_due = money(bill_due + pen_due)
            snaps = [s for s in snaps_by_student.get(sid, []) if _month_end_date(s["month"]) <= as_of_date]
            is_hold = total_due > HOLD_DUES_THRESHOLD and has_consecutive_hold(snaps)
            if hold_only and not is_hold:
                continue
            if not hold_only and total_due <= Decimal("0.00"):
                continue
            rows.append([sid, f"{bill_due:.2f}", f"{pen_due:.2f}", f"{total_due:.2f}", "ACTIVE" if is_hold else "NONE"])
        return rows

    def dues_report(self, *, as_of: str | None = None, hold_only: bool = False) -> str:
        """Outstanding dues and penalties; recomputes historically when as_of is supplied."""
        if as_of:
            rows = self._dues_rows_as_of(parse_date(as_of), hold_only=hold_only)
        else:
            rows = []
            for rec in self.store.load(DUES_FILE):
                total_due = money(rec["current_dues"])
                is_hold = rec["hold_status"] == "ACTIVE"
                if hold_only and not is_hold:
                    continue
                if not hold_only and total_due <= Decimal("0.00"):
                    continue
                rows.append([
                    rec["student_id"],
                    rec.get("unpaid_bills", "0.00"),
                    rec.get("penalties", "0.00"),
                    rec["current_dues"],
                    rec["hold_status"],
                ])
        if not rows:
            return "No outstanding dues found."
        return _render_table(["Student", "Unpaid Bills", "Penalties", "Total Dues", "HOLD"], rows)

    def settlements_report(self, *, as_of: str | None = None, status: str | None = None) -> str:
        """Permanent vacating settlements from settlements.json."""
        if as_of:
            parse_date(as_of)
        st_filter = status.strip().upper() if status else None
        records = self.store.load(SETTLEMENTS_FILE)
        filtered = [
            s
            for s in records
            if (as_of is None or s["vacate_date"] == as_of) and (st_filter is None or s["status"] == st_filter)
        ]
        if not filtered:
            return "No settlements found"
        rows = [
            [
                s["student_id"],
                s["vacate_date"],
                s["deposit"],
                s["forfeiture"],
                s["dues"],
                s["damages"],
                s["refund"],
                s["status"],
            ]
            for s in filtered
        ]
        return _render_table(
            ["Student", "Date", "Deposit", "Forfeiture", "Dues", "Damages", "Refund", "Status"],
            rows,
        )
