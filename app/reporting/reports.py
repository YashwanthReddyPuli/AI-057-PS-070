"""Five documented text-table reports (SDD Section 6 / Reporting)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.dal.json_store import (
    BILLS_FILE,
    DEPOSITS_FILE,
    DUES_FILE,
    SETTLEMENTS_FILE,
    JsonStore,
    money,
    parse_date,
    validate_month,
)
from app.finance.penalties import PenaltyAndDuesService
from app.integration.contracts import AllotmentRoomProvider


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
        """Recompute unpaid bills, net penalties, recovered debt, and HOLD strictly <= as_of_date."""
        dues_by_student = PenaltyAndDuesService(self.store).compute_dues_as_of(as_of_date)
        rows: list[list[str]] = []
        for sid, rec in dues_by_student.items():
            total_due = money(rec["current_dues"])
            is_hold = rec["hold_status"] == "ACTIVE"
            if hold_only and not is_hold:
                continue
            if not hold_only and total_due <= Decimal("0.00"):
                continue
            rows.append([
                sid,
                rec["unpaid_bills"],
                rec["penalties"],
                rec.get("recovered", "0.00"),
                rec["current_dues"],
                rec["hold_status"],
            ])
        return rows

    def dues_report(self, *, as_of: str | None = None, hold_only: bool = False) -> str:
        """Outstanding dues, penalties, and settlement recovery; recomputes when as_of is supplied."""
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
                    rec.get("recovered", "0.00"),
                    rec["current_dues"],
                    rec["hold_status"],
                ])
        if not rows:
            return "No outstanding dues found."
        return _render_table(["Student", "Unpaid Bills", "Penalties", "Recovered", "Total Dues", "HOLD"], rows)

    def settlements_report(self, *, as_of: str | None = None, status: str | None = None) -> str:
        """Permanent vacating settlements effective on or before as_of (when supplied)."""
        as_of_dt = parse_date(as_of) if as_of is not None else None
        st_filter = status.strip().upper() if status else None
        records = self.store.load(SETTLEMENTS_FILE)
        filtered = [
            s
            for s in records
            if (as_of_dt is None or parse_date(s["vacate_date"]) <= as_of_dt)
            and (st_filter is None or s["status"] == st_filter)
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
                s.get("recovered_amount", "0.00"),
                s["damages"],
                s["refund"],
                s["status"],
            ]
            for s in filtered
        ]
        return _render_table(
            ["Student", "Date", "Deposit", "Forfeiture", "Dues", "Recovered", "Damages", "Refund", "Status"],
            rows,
        )
