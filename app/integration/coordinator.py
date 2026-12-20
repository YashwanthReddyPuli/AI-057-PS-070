"""Integration coordinator routing CLI and cross-module calls (DEC-003, DEC-010)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.dal.json_store import JsonStore, require_bool
from app.exceptions import ProviderUnavailableError
from app.finance.billing import BillingService
from app.finance.deposits import DepositService
from app.finance.penalties import PenaltyAndDuesService
from app.finance.rent import calculate_monthly_rent
from app.integration.contracts import (
    AllotmentRoomProvider,
    ChangeEligibility,
    DepositExpiredEvent,
    HostelMessProvider,
    MessSummary,
)
from app.settlement.vacate_settlement import OPTION_A_PRE_DUES, SettlementService


class IntegrationCoordinator:
    """Thin coordination layer connecting CLI, Member 3 modules, and optional teammate providers."""

    def __init__(
        self,
        data_dir: str | Path = "data",
        *,
        hostel_mess_provider: HostelMessProvider | None = None,
        allotment_room_provider: AllotmentRoomProvider | None = None,
    ) -> None:
        self.store = JsonStore(data_dir)
        self.hostel_mess = hostel_mess_provider
        self.allotment_room = allotment_room_provider

        self.deposits = DepositService(self.store)
        self.billing = BillingService(self.store)
        self.dues = PenaltyAndDuesService(self.store)
        self.settlements = SettlementService(self.store, self.deposits, self.dues)

    def on_allotment(
        self,
        student_id: str,
        room_id: str,
        allotment_date: str | date,
        *,
        base_rent: Any | None = None,
        is_ac: bool | None = None,
        cycle_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a security deposit when Prajwal allots a room."""
        if base_rent is None or is_ac is None:
            if self.hostel_mess is None:
                raise ProviderUnavailableError(
                    "HostelMessProvider (Nevita) is not attached; supply --base-rent and --ac explicitly."
                )
            pricing = self.hostel_mess.get_room_pricing(room_id)
            base_rent = pricing.base_rent
            is_ac = require_bool(pricing.is_ac, "is_ac")
        else:
            is_ac = require_bool(is_ac, "is_ac")
        return self.deposits.create_deposit(
            student_id, room_id, allotment_date, base_rent, is_ac, cycle_id=cycle_id
        )

    def pay_deposit(
        self,
        student_id: str,
        amount: Any,
        paid_at: str | datetime,
        mode: str = "UNSPECIFIED",
        *,
        cycle_id: str | None = None,
    ) -> tuple[dict[str, Any], DepositExpiredEvent | None]:
        """Record deposit payment and notify Prajwal if expired past Day 7 23:59:59."""
        rec, event = self.deposits.record_deposit_payment(
            student_id, amount, paid_at, mode=mode, cycle_id=cycle_id
        )
        if event is not None and self.allotment_room is not None:
            self.allotment_room.on_deposit_expired(event)
        return rec, event

    def expire_deposits(self, as_of: str | datetime) -> list[DepositExpiredEvent]:
        """Expire overdue PENDING deposits and notify Prajwal when connected."""
        events = self.deposits.expire_overdue_deposits(as_of)
        if self.allotment_room is not None:
            for event in events:
                self.allotment_room.on_deposit_expired(event)
        return events

    def compute_rent(
        self,
        room_id: str | None,
        *,
        base_rent: Any | None = None,
        is_ac: bool = False,
        billing_month: str | None = None,
        join_date: str | date | None = None,
        vacate_date: str | date | None = None,
        new_base_rent: Any | None = None,
        new_is_ac: bool | None = None,
        temp_vacate_days: int | None = None,
    ) -> Decimal:
        """Calculate monthly rent using Nevita's room pricing if not supplied."""
        if base_rent is None:
            if self.hostel_mess is None or not room_id:
                raise ProviderUnavailableError("HostelMessProvider (Nevita) is not attached; supply rent explicitly.")
            pricing = self.hostel_mess.get_room_pricing(room_id)
            base_rent = pricing.base_rent
            is_ac = require_bool(pricing.is_ac, "is_ac")
        else:
            is_ac = require_bool(is_ac, "is_ac")
        return calculate_monthly_rent(
            base_rent,
            is_ac,
            billing_month=billing_month,
            join_date=join_date,
            vacate_date=vacate_date,
            new_base_rent=new_base_rent,
            new_is_ac=new_is_ac,
            temp_vacate_days=temp_vacate_days,
        )

    def generate_bill(
        self,
        student_id: str,
        month: str,
        rent_charge: Any,
        mess_summary: MessSummary | dict[str, Any] | None = None,
        *,
        due_date: str | None = None,
    ) -> dict[str, Any]:
        """Generate a monthly bill, fetching mess summary from Nevita if not passed."""
        summary = mess_summary
        if summary is None:
            if self.hostel_mess is None:
                raise ProviderUnavailableError(
                    "HostelMessProvider (Nevita) is not attached; supply mess summary fields explicitly."
                )
            summary = self.hostel_mess.get_mess_summary(student_id, month)
        bill = self.billing.generate_bill(student_id, month, rent_charge, summary, due_date=due_date)
        self.dues.recompute_dues()
        return bill

    def adjust_bill(
        self,
        original_bill_id: str,
        amount: Any,
        reason: str,
        *,
        record_type: str = "CREDIT_NOTE",
        created_at: str | date | datetime | None = None,
    ) -> dict[str, Any]:
        adj = self.billing.create_adjustment(
            original_bill_id, amount, reason, record_type=record_type, created_at=created_at
        )
        self.dues.recompute_dues()
        return adj

    def pay_bill(
        self,
        bill_id: str,
        amount: Any,
        paid_at: str | datetime,
        *,
        payment_id: str | None = None,
        mode: str = "UNSPECIFIED",
    ) -> dict[str, Any]:
        pay = self.billing.record_bill_payment(bill_id, amount, paid_at, payment_id=payment_id, mode=mode)
        self.dues.recompute_dues()
        return pay

    def pay_penalty(
        self,
        bill_id: str,
        amount: Any,
        paid_at: str | datetime,
        *,
        payment_id: str | None = None,
        mode: str = "UNSPECIFIED",
    ) -> dict[str, Any]:
        return self.dues.record_penalty_payment(bill_id, amount, paid_at, payment_id=payment_id, mode=mode)

    def reverse_payment(
        self, original_payment_id: str, reason: str, reversed_at: str | datetime
    ) -> dict[str, Any]:
        rev = self.billing.reverse_payment(original_payment_id, reason, reversed_at)
        self.dues.recompute_dues()
        return rev

    def apply_penalties(self, as_of_date: str | date) -> list[dict[str, Any]]:
        return self.dues.apply_penalties(as_of_date)

    def snapshot_dues(self, month: str) -> list[dict[str, Any]]:
        return self.dues.record_month_snapshot(month)

    def check_change_eligibility(self, student_id: str, *, require_known: bool = False) -> ChangeEligibility:
        return self.dues.check_change_eligibility(student_id, require_known=require_known)

    def on_permanent_vacate(
        self,
        student_id: str,
        vacate_date: str | date,
        notice_days: int,
        damage_charges: Any = "0.00",
        *,
        forfeiture_order: str = OPTION_A_PRE_DUES,
        cycle_id: str | None = None,
    ) -> dict[str, Any]:
        return self.settlements.settle_permanent_vacate(
            student_id,
            vacate_date,
            notice_days,
            damage_charges,
            forfeiture_order=forfeiture_order,
            cycle_id=cycle_id,
        )
