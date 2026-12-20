"""Comprehensive unittest suite for PS-070 Finance, Settlement, Integration, Reports, and CLI.

Covers SDD TC-01..TC-13 plus rounding, reversals, adjustments, non-consecutive HOLD,
malformed JSON, provider integration, and CLI batch command-file execution.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

from app.cli.main import build_parser, main as cli_main
from app.dal.json_store import (
    BILLS_FILE,
    DEPOSITS_FILE,
    INTERNAL_TIMEZONE,
    LOCK_FILE,
    PAYMENTS_FILE,
    PENALTIES_FILE,
    SETTLEMENTS_FILE,
    JsonStore,
    money,
    parse_datetime,
)
from app.exceptions import (
    AlreadySettledError,
    DuplicateBillError,
    DuplicateDepositError,
    DuplicatePaymentError,
    DuplicatePenaltyError,
    InvalidAmountError,
    MissingMessDataError,
    ProviderUnavailableError,
    RecordNotFoundError,
    StorageCorruptionError,
    ValidationError,
)
from app.finance.deposits import calculate_deposit
from app.finance.penalties import calculate_penalty_amount
from app.finance.rent import calculate_monthly_rent, effective_rent, room_change_rent, temp_vacate_rent
from app.integration.contracts import (
    AllotmentEntry,
    DepositExpiredEvent,
    MessSummary,
    OccupancySummary,
    RoomPricing,
)
from app.integration.coordinator import IntegrationCoordinator
from app.reporting.reports import ReportService
from app.settlement.vacate_settlement import OPTION_A_PRE_DUES, OPTION_B_POST_DUES


class FakeHostelMess:
    def get_room_pricing(self, room_id: str) -> RoomPricing:
        if room_id == "R-AC-101":
            return RoomPricing(room_id="R-AC-101", base_rent=Decimal("4000.00"), is_ac=True, room_type="DOUBLE", hostel_id="H1")
        return RoomPricing(room_id=room_id, base_rent=Decimal("3000.00"), is_ac=False, room_type="TRIPLE", hostel_id="H1")

    def get_mess_summary(self, student_id: str, month: str) -> MessSummary:
        return MessSummary(
            student_id=student_id,
            month=month,
            mess_fee=Decimal("4650.00"),
            rebate=Decimal("750.00"),
            guest=Decimal("160.00"),
            extras=Decimal("200.00"),
            flags=("NO_ATTENDANCE",) if student_id == "STU-NOATT" else (),
        )

    def list_hostel_ids(self) -> list[str]:
        return ["H1"]


class FakeAllotmentRoom:
    def __init__(self) -> None:
        self.expired_events: list[DepositExpiredEvent] = []

    def get_occupancy(self, hostel_id: str | None = None, as_of: str | None = None) -> list[OccupancySummary]:
        return [OccupancySummary(hostel_id="H1", total_beds=150, occupied_beds=120, vacant_beds=30, reserved_beds=22)]

    def list_allotments(self, hostel_id: str | None = None) -> list[AllotmentEntry]:
        return [AllotmentEntry(student_id="S1", hostel_id="H1", room_id="R-AC-101", room_type="DOUBLE")]

    def on_deposit_expired(self, event: DepositExpiredEvent) -> None:
        self.expired_events.append(event)


class TestPS070Member3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.coord = IntegrationCoordinator(self.data_dir)
        self.reports = ReportService(self.coord.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_tc01_ac_multiplier_and_deposit(self) -> None:
        self.assertEqual(effective_rent("4000", True), Decimal("6000.00"))
        dep = calculate_deposit("4000", True)
        self.assertEqual(dep["effective_rent"], Decimal("6000.00"))
        self.assertEqual(dep["room_deposit"], Decimal("12000.00"))
        self.assertEqual(dep["ac_deposit"], Decimal("5000.00"))
        self.assertEqual(dep["total_deposit"], Decimal("17000.00"))
        # Non-AC
        self.assertEqual(calculate_deposit("4000", False)["total_deposit"], Decimal("8000.00"))
        # Decimal precision (ROUND_HALF_UP)
        self.assertEqual(money("100.005"), Decimal("100.01"))

    def test_tc02_deposit_day7_vs_day8_and_provider_event(self) -> None:
        prajwal = FakeAllotmentRoom()
        nevita = FakeHostelMess()
        coord = IntegrationCoordinator(self.data_dir, hostel_mess_provider=nevita, allotment_room_provider=prajwal)

        # Day 7 23:59 -> PAID
        dep1 = coord.on_allotment("S1", "R-AC-101", "2026-08-01")
        self.assertEqual(dep1["deadline"], "2026-08-08T23:59:59")
        with self.assertRaises(DuplicateDepositError):
            coord.on_allotment("S1", "R-AC-101", "2026-08-01")
        paid, ev = coord.pay_deposit("S1", "17000.00", "2026-08-08T23:59:00", mode="UPI")
        self.assertEqual(paid["status"], "PAID")
        self.assertIsNone(ev)
        with self.assertRaises(DuplicatePaymentError):
            coord.pay_deposit("S1", "17000.00", "2026-08-08T23:59:30")

        # Day 8 -> EXPIRED + emits DepositExpiredEvent to Prajwal
        coord.on_allotment("S2", "R-AC-101", "2026-08-01")
        exp, ev2 = coord.pay_deposit("S2", "17000.00", "2026-08-09T00:00:00")
        self.assertEqual(exp["status"], "EXPIRED")
        self.assertIsNotNone(ev2)
        self.assertEqual(len(prajwal.expired_events), 1)
        self.assertEqual(prajwal.expired_events[0].student_id, "S2")

    def test_tc03_tc04_tc05_tc06_rent_scenarios(self) -> None:
        # TC-03: Join 15th vs 16th
        self.assertEqual(
            calculate_monthly_rent("6000", False, billing_month="2026-08", join_date="2026-08-15"),
            Decimal("3000.00"),
        )
        self.assertEqual(
            calculate_monthly_rent("6000", False, billing_month="2026-08", join_date="2026-08-16"),
            Decimal("6000.00"),
        )
        # TC-04: Vacate 15th vs 16th
        self.assertEqual(
            calculate_monthly_rent("6000", False, billing_month="2026-09", vacate_date="2026-09-15"),
            Decimal("3000.00"),
        )
        self.assertEqual(
            calculate_monthly_rent("6000", False, billing_month="2026-09", vacate_date="2026-09-16"),
            Decimal("6000.00"),
        )
        # TC-05: Mid-month room change takes higher rent
        self.assertEqual(room_change_rent("6000", "9000"), Decimal("9000.00"))
        self.assertEqual(room_change_rent("9000", "6000"), Decimal("9000.00"))
        # TC-06: Temporary vacate 30-90 days
        self.assertEqual(temp_vacate_rent("6000", 30), Decimal("3000.00"))
        self.assertEqual(temp_vacate_rent("6000", 90), Decimal("3000.00"))
        with self.assertRaises(ValidationError):
            temp_vacate_rent("6000", 29)
        with self.assertRaises(ValidationError):
            temp_vacate_rent("6000", 91)

    def test_tc07_billing_duplicates_missing_mess_adjustments_and_reversals(self) -> None:
        # Missing mess field must raise, never silently default to 0
        with self.assertRaises(MissingMessDataError):
            self.coord.generate_bill("S1", "2026-08", "6000", {"mess_fee": "4000", "guest": "0", "extras": "0"})

        # Normal bill: 6000 + 4650 - 750 + 160 + 200 = 10260.00
        bill = self.coord.generate_bill(
            "S1",
            "2026-08",
            "6000",
            {"mess_fee": "4650", "rebate": "750", "guest": "160", "extras": "200"},
        )
        self.assertEqual(bill["total"], "10260.00")
        self.assertEqual(bill["due_date"], "2026-09-10")

        # Duplicate bill rejected
        with self.assertRaises(DuplicateBillError):
            self.coord.generate_bill(
                "S1",
                "2026-08",
                "6000",
                {"mess_fee": "4650", "rebate": "750", "guest": "160", "extras": "200"},
            )

        # Credit note lowers balance without mutating original total
        adj = self.coord.adjust_bill(bill["bill_id"], "260.00", "Rebate correction", record_type="CREDIT_NOTE")
        self.assertEqual(adj["total"], "-260.00")
        self.assertEqual(self.coord.billing.get_bill_balance(bill["bill_id"]), Decimal("10000.00"))

        # Partial payment + duplicate check + overpayment check + reversal
        pay = self.coord.pay_bill(bill["bill_id"], "4000.00", "2026-09-05T10:00:00")
        self.assertEqual(self.coord.billing.get_bill_balance(bill["bill_id"]), Decimal("6000.00"))
        with self.assertRaises(DuplicatePaymentError):
            self.coord.pay_bill(bill["bill_id"], "4000.00", "2026-09-05T10:00:00")
        with self.assertRaises(InvalidAmountError):
            self.coord.pay_bill(bill["bill_id"], "7000.00", "2026-09-06T10:00:00")

        self.coord.reverse_payment(pay["payment_id"], "Bounced UPI", "2026-09-06T12:00:00")
        self.assertEqual(self.coord.billing.get_bill_balance(bill["bill_id"]), Decimal("10000.00"))
        with self.assertRaises(DuplicatePaymentError):
            self.coord.reverse_payment(pay["payment_id"], "Double reversal", "2026-09-06T13:00:00")

    def test_tc08_tc09_penalties_and_partial_payment(self) -> None:
        self.assertEqual(calculate_penalty_amount("2026-09-10", "2026-09-10"), (0, Decimal("0.00")))
        self.assertEqual(calculate_penalty_amount("2026-09-10", "2026-09-11"), (1, Decimal("10.00")))
        self.assertEqual(calculate_penalty_amount("2026-09-10", "2026-10-10"), (30, Decimal("300.00")))
        self.assertEqual(calculate_penalty_amount("2026-09-10", "2026-10-15"), (35, Decimal("300.00")))

        bill = self.coord.generate_bill(
            "S1", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        # Partial payment leaves 1000 unpaid -> penalty still accrues
        self.coord.pay_bill(bill["bill_id"], "2000", "2026-09-09T10:00:00")
        pen = self.coord.apply_penalties("2026-09-11")
        self.assertEqual(pen[0]["amount"], "10.00")
        with self.assertRaises(DuplicatePenaltyError):
            self.coord.apply_penalties("2026-09-11")

        # Re-assess on day 35 -> latest penalty replaces earlier in dues total (no double-count)
        self.coord.apply_penalties("2026-10-15")
        dues = self.coord.dues.get_student_dues("S1")
        self.assertEqual(dues["unpaid_bills"], "1000.00")
        self.assertEqual(dues["penalties"], "300.00")
        self.assertEqual(dues["current_dues"], "1300.00")

    def test_tc10_tc11_hold_consecutive_vs_nonconsecutive_and_exact_5000(self) -> None:
        # Exactly Rs 5,000 does NOT trigger HOLD
        self.coord.generate_bill("S_EXACT", "2026-08", "2500", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        self.coord.snapshot_dues("2026-08")
        self.coord.generate_bill("S_EXACT", "2026-09", "2500", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        self.coord.snapshot_dues("2026-09")
        self.assertEqual(self.coord.dues.get_student_dues("S_EXACT")["hold_status"], "NONE")
        self.assertFalse(self.coord.check_change_eligibility("S_EXACT").allowed)  # > 2000

        # Non-consecutive months > 5000 do NOT trigger HOLD
        self.coord.generate_bill("S_GAP", "2026-08", "5001", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        self.coord.snapshot_dues("2026-08")
        self.coord.snapshot_dues("2026-10")  # skips 2026-09
        self.assertEqual(self.coord.dues.get_student_dues("S_GAP")["hold_status"], "NONE")

        # 2 consecutive months > 5000 trigger HOLD
        self.coord.generate_bill("S_HOLD", "2026-08", "5001", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        self.coord.snapshot_dues("2026-08")
        self.assertEqual(self.coord.dues.get_student_dues("S_HOLD")["hold_status"], "NONE")
        self.coord.snapshot_dues("2026-09")
        self.assertEqual(self.coord.dues.get_student_dues("S_HOLD")["hold_status"], "ACTIVE")
        self.assertFalse(self.coord.check_change_eligibility("S_HOLD").allowed)

        # Room change dues > 2000 boundary (TC-11)
        self.coord.generate_bill("S_2000", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        self.assertTrue(self.coord.check_change_eligibility("S_2000").allowed)
        self.coord.generate_bill("S_2001", "2026-08", "2001", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        self.assertFalse(self.coord.check_change_eligibility("S_2001").allowed)

    def test_tc12_tc13_settlement_orders_and_duplicate(self) -> None:
        # Positive refund, notice = 7 days (0% forfeiture)
        self.coord.on_allotment("S_POS", "R1", "2026-08-01", base_rent="7500", is_ac=False)
        self.coord.pay_deposit("S_POS", "15000.00", "2026-08-02T10:00:00")
        self.coord.generate_bill("S_POS", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        s_pos = self.coord.on_permanent_vacate("S_POS", "2026-09-10", notice_days=7, damage_charges="500")
        self.assertEqual(s_pos["forfeiture"], "0.00")
        self.assertEqual(s_pos["refund"], "12500.00")
        self.assertEqual(s_pos["status"], "REFUNDABLE")
        with self.assertRaises(AlreadySettledError):
            self.coord.on_permanent_vacate("S_POS", "2026-09-10", notice_days=7)

        # Notice = 6 days: Option A (pre-dues) vs Option B (post-dues)
        self.coord.on_allotment("S_A", "R2", "2026-08-01", base_rent="5000", is_ac=False)
        self.coord.pay_deposit("S_A", "10000.00", "2026-08-02T10:00:00")
        self.coord.generate_bill("S_A", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        sa = self.coord.on_permanent_vacate("S_A", "2026-09-10", notice_days=6, forfeiture_order=OPTION_A_PRE_DUES)
        self.assertEqual(sa["forfeiture"], "2500.00")
        self.assertEqual(sa["refund"], "5500.00")

        self.coord.on_allotment("S_B", "R3", "2026-08-01", base_rent="5000", is_ac=False)
        self.coord.pay_deposit("S_B", "10000.00", "2026-08-02T10:00:00")
        self.coord.generate_bill("S_B", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        sb = self.coord.on_permanent_vacate("S_B", "2026-09-10", notice_days=6, forfeiture_order=OPTION_B_POST_DUES)
        self.assertEqual(sb["forfeiture"], "2000.00")
        self.assertEqual(sb["refund"], "6000.00")

        # Negative balance -> RECOVERABLE
        self.coord.on_allotment("S_NEG", "R4", "2026-08-01", base_rent="2500", is_ac=False)
        self.coord.pay_deposit("S_NEG", "5000.00", "2026-08-02T10:00:00")
        self.coord.generate_bill("S_NEG", "2026-08", "6000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"})
        sn = self.coord.on_permanent_vacate("S_NEG", "2026-09-10", notice_days=10, damage_charges="1000")
        self.assertEqual(sn["refund"], "-2000.00")
        self.assertEqual(sn["recoverable_balance"], "2000.00")
        self.assertEqual(sn["status"], "RECOVERABLE")

    def test_corrupted_json_and_unwired_provider(self) -> None:
        (self.data_dir / DEPOSITS_FILE).write_text("{not-json", encoding="utf-8")
        with self.assertRaises(StorageCorruptionError):
            self.coord.store.load(DEPOSITS_FILE)
        with self.assertRaises(ProviderUnavailableError):
            self.coord.on_allotment("S1", "R1", "2026-08-01")

    def test_reports_and_cli_run_file(self) -> None:
        cmd_file = self.data_dir / "commands.txt"
        cmd_file.write_text(
            "\n".join([
                "# Sample batch run",
                "register-allotment --student S1 --room R101 --date 2026-08-01 --base-rent 4000 --ac",
                "pay-deposit --student S1 --amount 17000 --date 2026-08-05T12:00:00 --mode UPI",
                "generate-bill --student S1 --month 2026-08 --rent 6000 --mess 4650 --rebate 750 --guest 160 --extras 200",
                "report --type bills --month 2026-08",
                "generate-bill --student S1 --month 2026-08 --rent 6000 --mess 4650 --rebate 750 --guest 160 --extras 200",
                "report --type settlements",
            ]),
            encoding="utf-8",
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main(["--data-dir", str(self.data_dir), "run-file", "--path", str(cmd_file)])
        self.assertEqual(code, 1)  # stopped on duplicate bill
        self.assertIn("DEPOSIT PAID", out.getvalue())
        self.assertIn("10260.00", out.getvalue())
        self.assertIn("already exists", err.getvalue())
        # Earlier committed commands persisted
        self.assertEqual(len(self.coord.store.load(BILLS_FILE)), 1)

        # --continue-on-error continues past duplicate bill to print settlements report
        out2, err2 = io.StringIO(), io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            code2 = cli_main(
                ["--data-dir", str(self.data_dir), "run-file", "--path", str(cmd_file), "--continue-on-error"]
            )
        self.assertEqual(code2, 1)
        self.assertIn("No settlements found", out2.getvalue())

        # Provider-backed reports and dues_report as_of filter
        rep = ReportService(self.coord.store, allotment_room_provider=FakeAllotmentRoom())
        self.assertIn("H1", rep.occupancy_report())
        self.assertIn("PAID", rep.allotment_report())
        self.assertIn("10260.00", rep.dues_report(as_of="2026-09-01"))

    def test_fix_a_penalty_payments_partial_duplicate_overpay_reversal_and_cli(self) -> None:
        bill = self.coord.generate_bill(
            "SP", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        # No penalty assessed yet
        with self.assertRaises(RecordNotFoundError):
            self.coord.pay_penalty(bill["bill_id"], "10.00", "2026-09-05T10:00:00")

        self.coord.apply_penalties("2026-10-15")  # capped at 300.00
        self.assertEqual(self.coord.dues.get_penalty_balance(bill["bill_id"]), Decimal("300.00"))

        # Partial penalty payment via CLI
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main([
                "--data-dir", str(self.data_dir),
                "pay-penalty", "--bill-id", bill["bill_id"], "--amount", "120.00",
                "--date", "2026-10-16T09:00:00", "--mode", "UPI",
            ])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("PENALTY PAYMENT RECORDED", out.getvalue())
        self.assertEqual(self.coord.dues.get_penalty_balance(bill["bill_id"]), Decimal("180.00"))
        dues = self.coord.dues.get_student_dues("SP")
        self.assertEqual(dues["penalties"], "180.00")
        self.assertEqual(dues["current_dues"], "3180.00")

        # Duplicate penalty payment rejected
        with self.assertRaises(DuplicatePaymentError):
            self.coord.pay_penalty(bill["bill_id"], "120.00", "2026-10-16T09:00:00")
        # Overpayment rejected
        with self.assertRaises(InvalidAmountError):
            self.coord.pay_penalty(bill["bill_id"], "180.01", "2026-10-17T09:00:00")
        # Zero / negative rejected
        with self.assertRaises(InvalidAmountError):
            self.coord.pay_penalty(bill["bill_id"], "0.00", "2026-10-17T09:00:00")

        # Remaining payment clears penalty
        p2 = self.coord.pay_penalty(bill["bill_id"], "180.00", "2026-10-17T09:00:00")
        self.assertEqual(self.coord.dues.get_penalty_balance(bill["bill_id"]), Decimal("0.00"))
        self.assertEqual(self.coord.dues.get_student_dues("SP")["penalties"], "0.00")

        # Reversing penalty payment restores unpaid penalty & prevents double-reversal
        self.coord.reverse_payment(p2["payment_id"], "Failed bank debit", "2026-10-18T10:00:00")
        self.assertEqual(self.coord.dues.get_penalty_balance(bill["bill_id"]), Decimal("180.00"))
        self.assertEqual(self.coord.dues.get_student_dues("SP")["current_dues"], "3180.00")
        with self.assertRaises(DuplicatePaymentError):
            self.coord.reverse_payment(p2["payment_id"], "Double reversal", "2026-10-18T11:00:00")

        # Settlement still sees exact remaining dues after partial penalty payment
        self.coord.on_allotment("SP", "R-SP", "2026-08-01", base_rent="2000", is_ac=False)
        self.coord.pay_deposit("SP", "4000.00", "2026-08-02T10:00:00")
        settled = self.coord.on_permanent_vacate("SP", "2026-10-20", notice_days=7)
        self.assertEqual(settled["dues"], "3180.00")
        self.assertEqual(settled["refund"], "820.00")

    def test_fix_b_room_change_requires_explicit_new_is_ac(self) -> None:
        # Missing new_is_ac when new_base_rent is set must fail
        with self.assertRaises(ValidationError):
            calculate_monthly_rent("4000", False, new_base_rent="5000")
        # Non-boolean new_is_ac must fail
        with self.assertRaises(ValidationError):
            calculate_monthly_rent("4000", False, new_base_rent="5000", new_is_ac="yes")  # type: ignore[arg-type]
        # new_is_ac without new_base_rent must fail
        with self.assertRaises(ValidationError):
            calculate_monthly_rent("4000", False, new_is_ac=True)

        # Valid explicit combinations
        self.assertEqual(
            calculate_monthly_rent("4000", False, new_base_rent="3000", new_is_ac=True),
            Decimal("4500.00"),  # max(4000, 3000 * 1.5)
        )
        self.assertEqual(
            calculate_monthly_rent("4000", True, new_base_rent="5000", new_is_ac=False),
            Decimal("6000.00"),  # max(4000 * 1.5, 5000)
        )

    def test_fix_c_historical_dues_report_isolates_future_payments_penalties_and_reversals(self) -> None:
        bill_aug = self.coord.generate_bill(
            "SH", "2026-08", "6000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.snapshot_dues("2026-08")
        self.coord.generate_bill(
            "SH", "2026-09", "4000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.snapshot_dues("2026-09")

        # Bill payment before & after 2026-09-12, plus reversal on 2026-09-20
        p_early = self.coord.pay_bill(bill_aug["bill_id"], "1000.00", "2026-09-05T10:00:00")
        self.coord.apply_penalties("2026-09-11")  # 10.00 on remaining 5000.00
        self.coord.pay_bill(bill_aug["bill_id"], "2000.00", "2026-09-15T10:00:00")
        self.coord.pay_penalty(bill_aug["bill_id"], "10.00", "2026-09-16T10:00:00")
        self.coord.reverse_payment(p_early["payment_id"], "NSF", "2026-09-20T10:00:00")
        self.coord.apply_penalties("2026-10-15")  # 300.00 cap on remaining 4000 + Sep bill 350? No, due Oct 10 -> 5 days = 50.00

        # As of 2026-09-01: only Aug bill (6000.00), no payments, no penalties, 1 snapshot -> HOLD NONE
        r1 = self.reports.dues_report(as_of="2026-09-01")
        self.assertIn("6000.00", r1)
        self.assertIn("0.00", r1)
        self.assertIn("NONE", r1)

        # As of 2026-09-12: Aug bill 6000 - 1000 early pay = 5000.00, penalty = 10.00, total = 5010.00
        r2 = self.reports.dues_report(as_of="2026-09-12")
        self.assertIn("5000.00", r2)
        self.assertIn("10.00", r2)
        self.assertIn("5010.00", r2)

        # As of 2026-09-18: both bill payments (3000) & penalty pay (10) applied, reversal NOT yet happened
        r3 = self.reports.dues_report(as_of="2026-09-18")
        self.assertIn("3000.00", r3)
        self.assertIn("0.00", r3)

        # Current report (no as_of): Aug remaining 4000 + Sep 4000 = 8000 bills; penalties 300-10 + 50 = 340
        r_now = self.reports.dues_report()
        self.assertIn("8000.00", r_now)
        self.assertIn("340.00", r_now)
        self.assertIn("8340.00", r_now)
        self.assertIn("ACTIVE", r_now)

        # Historical hold_only check: on 2026-09-12 only Aug snapshot exists -> no HOLD
        self.assertEqual(self.reports.dues_report(as_of="2026-09-12", hold_only=True), "No outstanding dues found.")
        self.assertIn("SH", self.reports.dues_report(hold_only=True))

    def test_hold_clears_when_dues_drop_to_5000(self) -> None:
        b1 = self.coord.generate_bill(
            "SC", "2026-08", "5100", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.snapshot_dues("2026-08")
        self.coord.snapshot_dues("2026-09")
        self.assertEqual(self.coord.dues.get_student_dues("SC")["hold_status"], "ACTIVE")

        # Paying Rs 100 reduces dues to exact Rs 5,000.00 -> HOLD clears
        self.coord.pay_bill(b1["bill_id"], "100.00", "2026-10-01T10:00:00")
        info = self.coord.dues.get_student_dues("SC")
        self.assertEqual(info["current_dues"], "5000.00")
        self.assertEqual(info["hold_status"], "NONE")

    # --- Part A: Late penalty assessment with dated events ---

    def test_part_a_full_payment_after_due_date_still_penalized(self) -> None:
        bill = self.coord.generate_bill(
            "SLATE", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        # Due 2026-09-10; paid in full on 2026-09-15 (5 days late); assessed on 2026-09-16.
        self.coord.pay_bill(bill["bill_id"], "3000.00", "2026-09-15T10:00:00")
        self.assertEqual(self.coord.billing.get_bill_balance(bill["bill_id"]), Decimal("0.00"))

        pen = self.coord.apply_penalties("2026-09-16")
        self.assertEqual(len(pen), 1)
        self.assertEqual(pen[0]["days_late"], 5)
        self.assertEqual(pen[0]["amount"], "50.00")

        dues = self.coord.dues.get_student_dues("SLATE")
        self.assertEqual(dues["unpaid_bills"], "0.00")
        self.assertEqual(dues["penalties"], "50.00")
        self.assertEqual(dues["current_dues"], "50.00")

        # Same-date re-assessment raises DuplicatePenaltyError; later date is idempotent (no new record).
        with self.assertRaises(DuplicatePenaltyError):
            self.coord.apply_penalties("2026-09-16")
        self.assertEqual(self.coord.apply_penalties("2026-09-20"), [])
        self.assertEqual(len(self.coord.store.load(PENALTIES_FILE)), 1)

    def test_part_a_on_time_partial_reversal_and_cap(self) -> None:
        # Payment on exact due date -> no penalty
        b_ontime = self.coord.generate_bill(
            "SON", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.pay_bill(b_ontime["bill_id"], "2000.00", "2026-09-10T23:59:59+05:30")

        # Partial payment before due date, final payment 1 day late -> 1 day = Rs 10
        b_part = self.coord.generate_bill(
            "SPART", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.pay_bill(b_part["bill_id"], "1500.00", "2026-09-08T10:00:00")
        self.coord.pay_bill(b_part["bill_id"], "500.00", "2026-09-11T09:00:00")

        # Paid on time (Sept 10), then reversed (Sept 12) -> event-based: Sept 11-12 covered, Sept 13-16 unpaid = 4 days
        b_rev = self.coord.generate_bill(
            "SREV", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        p_rev = self.coord.pay_bill(b_rev["bill_id"], "2000.00", "2026-09-10T10:00:00")
        self.coord.reverse_payment(p_rev["payment_id"], "Bounced", "2026-09-12T10:00:00")

        # Paid 40 days late -> capped at Rs 300.00
        b_cap = self.coord.generate_bill(
            "SCAP", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.pay_bill(b_cap["bill_id"], "2000.00", "2026-10-20T10:00:00")

        created = {p["bill_id"]: p for p in self.coord.apply_penalties("2026-09-16")}
        self.assertNotIn(b_ontime["bill_id"], created)
        self.assertEqual(created[b_part["bill_id"]]["amount"], "10.00")
        self.assertEqual(created[b_rev["bill_id"]]["days_late"], 4)
        self.assertEqual(created[b_rev["bill_id"]]["amount"], "40.00")
        self.assertEqual(created[b_cap["bill_id"]]["amount"], "60.00")

        # Assess on Oct 25 -> cap hits Rs 300.00; repeat on Oct 30 is idempotent
        created2 = {p["bill_id"]: p for p in self.coord.apply_penalties("2026-10-25")}
        self.assertEqual(created2[b_cap["bill_id"]]["amount"], "300.00")
        self.assertNotIn(b_part["bill_id"], created2)
        self.assertEqual(created2[b_rev["bill_id"]]["amount"], "300.00")
        self.assertEqual(self.coord.apply_penalties("2026-10-30"), [])

    def test_part_a_reversed_after_first_assessment_reassesses_higher(self) -> None:
        bill = self.coord.generate_bill(
            "SREV2", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        pay = self.coord.pay_bill(bill["bill_id"], "3000.00", "2026-09-15T10:00:00")
        p1 = self.coord.apply_penalties("2026-09-16")
        self.assertEqual(p1[0]["amount"], "50.00")

        # Reversal effective Sept 17: Sept 11-15 (5 days) + Sept 18 (1 day) = 6 days (Rs 60.00)
        self.coord.reverse_payment(pay["payment_id"], "Chargeback", "2026-09-17T10:00:00")
        p2 = self.coord.apply_penalties("2026-09-18")
        self.assertEqual(p2[0]["days_late"], 6)
        self.assertEqual(p2[0]["amount"], "60.00")
        self.assertEqual(self.coord.dues.get_student_dues("SREV2")["penalties"], "60.00")

    # --- Part B: Historical vacating settlement ---

    def test_part_b_settlement_excludes_all_future_events(self) -> None:
        self.coord.on_allotment("SVAC", "R1", "2026-08-01", base_rent="5000", is_ac=False)
        self.coord.pay_deposit("SVAC", "10000.00", "2026-08-02T10:00:00")

        b_aug = self.coord.generate_bill(
            "SVAC", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        p_pre = self.coord.pay_bill(b_aug["bill_id"], "1000.00", "2026-09-05T10:00:00")
        self.coord.apply_penalties("2026-09-11")  # Rs 10.00 on Sept 11 (<= vacate_date 2026-09-12)

        # Future events ALL after vacate_date 2026-09-12:
        self.coord.generate_bill(
            "SVAC", "2026-09", "4000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.pay_bill(b_aug["bill_id"], "1500.00", "2026-09-15T10:00:00")
        self.coord.apply_penalties("2026-09-25")
        self.coord.reverse_payment(p_pre["payment_id"], "Late bounce", "2026-09-20T10:00:00")
        self.coord.adjust_bill(
            b_aug["bill_id"], "500.00", "Future damage fee", record_type="ADJUSTMENT", created_at="2026-09-18"
        )

        # Expected as of 2026-09-12: bill 3000 - 1000 = 2000.00, penalty = 10.00 => dues = 2010.00.
        # Deposit 10000 - 2010 - 0 damages (notice 7 days => 0 forfeiture) => refund = 7990.00.
        settled = self.coord.on_permanent_vacate("SVAC", "2026-09-12", notice_days=7)
        self.assertEqual(settled["deposit"], "10000.00")
        self.assertEqual(settled["dues"], "2010.00")
        self.assertEqual(settled["refund"], "7990.00")
        self.assertEqual(settled["status"], "REFUNDABLE")

    # --- Part C: Re-allotment after vacating & cycle isolation ---

    def test_part_c_reallotment_cycles_and_legacy_compatibility(self) -> None:
        # Cycle 1
        d1 = self.coord.on_allotment("SRE", "R101", "2026-08-01", base_rent="4000", is_ac=False)
        with self.assertRaises(DuplicateDepositError):
            self.coord.on_allotment("SRE", "R102", "2026-08-02", base_rent="4000", is_ac=False)
        self.coord.pay_deposit("SRE", "8000.00", "2026-08-02T10:00:00")
        with self.assertRaises(DuplicateDepositError):
            self.coord.on_allotment("SRE", "R102", "2026-08-05", base_rent="4000", is_ac=False)

        s1 = self.coord.on_permanent_vacate("SRE", "2026-09-10", notice_days=7)
        self.assertEqual(s1["deposit"], "8000.00")
        self.assertEqual(s1["cycle_id"], d1["cycle_id"])
        with self.assertRaises(AlreadySettledError):
            self.coord.on_permanent_vacate("SRE", "2026-09-10", notice_days=7)
        with self.assertRaises(AlreadySettledError):
            self.coord.on_permanent_vacate("SRE", "2026-09-11", notice_days=7, cycle_id=d1["cycle_id"])

        # Cycle 2 (re-allotment after permanent settlement)
        d2 = self.coord.on_allotment("SRE", "R202", "2026-10-01", base_rent="5000", is_ac=False)
        self.assertNotEqual(d2["deposit_id"], d1["deposit_id"])
        self.assertNotEqual(d2["cycle_id"], d1["cycle_id"])
        self.coord.pay_deposit("SRE", "10000.00", "2026-10-02T10:00:00")
        self.assertEqual(self.coord.deposits.get_paid_deposit_total("SRE"), Decimal("10000.00"))

        s2 = self.coord.on_permanent_vacate("SRE", "2026-11-10", notice_days=7)
        self.assertEqual(s2["deposit"], "10000.00")
        self.assertEqual(s2["cycle_id"], d2["cycle_id"])
        self.assertNotEqual(s2["settlement_id"], s1["settlement_id"])

        # Both historical deposit & settlement records are preserved
        deposits = [d for d in self.coord.store.load(DEPOSITS_FILE) if d["student_id"] == "SRE"]
        settlements = [s for s in self.coord.store.load(SETTLEMENTS_FILE) if s["student_id"] == "SRE"]
        self.assertEqual(len(deposits), 2)
        self.assertEqual(deposits[0]["status"], "SETTLED")
        self.assertEqual(deposits[1]["status"], "SETTLED")
        self.assertEqual(len(settlements), 2)

        # Duplicate settlement in cycle 2 rejected
        with self.assertRaises(AlreadySettledError):
            self.coord.on_permanent_vacate("SRE", "2026-11-10", notice_days=7)

        # Legacy records without cycle_id / deposit_id remain compatible
        self.coord.store.save(
            DEPOSITS_FILE,
            self.coord.store.load(DEPOSITS_FILE)
            + [{
                "deposit_id": "DEP-LEGACY-1",
                "student_id": "SLEG",
                "room_id": "R1",
                "allotment_date": "2026-06-01",
                "is_ac": False,
                "room_deposit": "6000.00",
                "ac_deposit": "0.00",
                "amount": "6000.00",
                "deadline": "2026-06-08T23:59:59",
                "paid_at": "2026-06-02T10:00:00",
                "status": "PAID",
            }],
        )
        self.coord.store.save(
            SETTLEMENTS_FILE,
            self.coord.store.load(SETTLEMENTS_FILE)
            + [{
                "settlement_id": "SET-LEGACY-1",
                "student_id": "SLEG",
                "vacate_date": "2026-07-10",
                "notice_days": 7,
                "forfeiture_order": OPTION_A_PRE_DUES,
                "deposit": "6000.00",
                "forfeiture": "0.00",
                "dues": "0.00",
                "damages": "0.00",
                "refund": "6000.00",
                "recoverable_balance": "0.00",
                "status": "REFUNDABLE",
            }],
        )
        self.assertEqual(self.coord.deposits.get_paid_deposit_total("SLEG"), Decimal("0.00"))
        with self.assertRaises(AlreadySettledError):
            self.coord.on_permanent_vacate("SLEG", "2026-07-11", notice_days=7)
        d_leg2 = self.coord.on_allotment("SLEG", "R9", "2026-08-01", base_rent="4000", is_ac=False)
        self.assertEqual(d_leg2["status"], "PENDING")

    # --- Part D: Historical adjustment timestamps ---

    def test_part_d_adjustment_created_at_and_historical_reports(self) -> None:
        bill = self.coord.generate_bill(
            "SADJ", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        # Adjustment without explicit created_at must NOT inherit orig["due_date"] (2026-09-10)
        adj_now = self.coord.adjust_bill(bill["bill_id"], "100.00", "Late correction", record_type="ADJUSTMENT")
        self.assertNotEqual(adj_now["created_at"], bill["due_date"])
        self.assertIn("T", adj_now["created_at"])

        # Explicit timestamp after due date
        adj_exp = self.coord.adjust_bill(
            bill["bill_id"],
            "500.00",
            "Damages billed later",
            record_type="ADJUSTMENT",
            created_at="2026-09-20T18:30:00Z",  # 2026-09-21T00:00:00+05:30 IST
        )
        self.assertEqual(adj_exp["created_at"], "2026-09-21T00:00:00+05:30")

        # Historical report before 2026-09-21 excludes both adj_now and adj_exp
        r_before = self.reports.dues_report(as_of="2026-09-20")
        self.assertIn("3000.00", r_before)
        # Historical report on 2026-09-21 includes adj_exp (500.00) -> 3500.00
        r_after = self.reports.dues_report(as_of="2026-09-21")
        self.assertIn("3500.00", r_after)
        # Current dues include all valid adjustments (3000 + 100 + 500 = 3600.00)
        self.assertEqual(self.coord.dues.get_student_dues("SADJ")["current_dues"], "3600.00")

        # Legacy adjustment without created_at still works (falls back to month end)
        bills = self.coord.store.load(BILLS_FILE)
        bills.append({
            "bill_id": f"ADJ-LEGACY-{bill['bill_id']}",
            "record_type": "ADJUSTMENT",
            "original_bill_id": bill["bill_id"],
            "student_id": "SADJ",
            "month": "2026-08",
            "rent": "0.00",
            "mess": "0.00",
            "rebate": "0.00",
            "guest": "0.00",
            "extras": "0.00",
            "total": "250.00",
            "paid": "0.00",
            "due_date": "2026-09-10",
            "status": "APPLIED",
            "flags": [],
            "reason": "Legacy adjustment",
        })
        self.coord.store.save(BILLS_FILE, bills)
        self.assertIn("3250.00", self.reports.dues_report(as_of="2026-09-01"))
        self.assertEqual(self.coord.dues.get_student_dues("SADJ")["current_dues"], "3850.00")

    # --- Part E: Date and timezone normalization ---

    def test_part_e_timezone_normalization_and_deposit_boundaries(self) -> None:
        # Equivalent instants normalize to the same IST aware datetime
        t_ist = parse_datetime("2026-08-08T23:59:59+05:30")
        t_utc = parse_datetime("2026-08-08T18:29:59Z")
        t_ny = parse_datetime("2026-08-08T14:29:59-04:00")
        t_naive = parse_datetime("2026-08-08T23:59:59")
        self.assertEqual(t_ist.tzinfo, INTERNAL_TIMEZONE)
        self.assertEqual(t_ist, t_utc)
        self.assertEqual(t_ist, t_ny)
        self.assertEqual(t_ist, t_naive)

        # Deposit deadline Day 7 23:59:59 IST boundaries
        self.coord.on_allotment("STZ1", "R1", "2026-08-01", base_rent="4000", is_ac=False)
        dep_before, ev_before = self.coord.pay_deposit("STZ1", "8000.00", "2026-08-08T23:59:58+05:30")
        self.assertEqual(dep_before["status"], "PAID")
        self.assertIsNone(ev_before)

        self.coord.on_allotment("STZ2", "R1", "2026-08-01", base_rent="4000", is_ac=False)
        dep_exact, ev_exact = self.coord.pay_deposit("STZ2", "8000.00", "2026-08-08T18:29:59Z")  # exact 23:59:59 IST
        self.assertEqual(dep_exact["status"], "PAID")
        self.assertIsNone(ev_exact)

        # 1 second past deadline expressed in UTC (18:30:00Z == 2026-08-09T00:00:00+05:30) MUST expire!
        self.coord.on_allotment("STZ3", "R1", "2026-08-01", base_rent="4000", is_ac=False)
        dep_after, ev_after = self.coord.pay_deposit("STZ3", "8000.00", "2026-08-08T18:30:00Z")
        self.assertEqual(dep_after["status"], "EXPIRED")
        self.assertIsNotNone(ev_after)

        # Equivalent UTC timestamp duplicate bill payment rejected
        bill = self.coord.generate_bill(
            "STZ4", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.pay_bill(bill["bill_id"], "1000.00", "2026-09-05T10:00:00+05:30")
        with self.assertRaises(DuplicatePaymentError):
            self.coord.pay_bill(bill["bill_id"], "1000.00", "2026-09-05T04:30:00Z")

    # --- Part F: Settlement report date filter ---

    def test_part_f_settlements_report_as_of_cumulative(self) -> None:
        for sid, vdate in (("SS1", "2026-09-10"), ("SS2", "2026-09-15"), ("SS3", "2026-09-20")):
            self.coord.on_allotment(sid, "R1", "2026-08-01", base_rent="4000", is_ac=False)
            self.coord.pay_deposit(sid, "8000.00", "2026-08-02T10:00:00")
            self.coord.on_permanent_vacate(sid, vdate, notice_days=7)

        r_as_of = self.reports.settlements_report(as_of="2026-09-15")
        self.assertIn("SS1", r_as_of)
        self.assertIn("SS2", r_as_of)
        self.assertNotIn("SS3", r_as_of)

        r_all = self.reports.settlements_report()
        self.assertIn("SS1", r_all)
        self.assertIn("SS2", r_all)
        self.assertIn("SS3", r_all)

    # --- Part G: Strict boolean validation for is_ac ---

    def test_part_g_strict_bool_validation(self) -> None:
        class BadPricingProvider(FakeHostelMess):
            def get_room_pricing(self, room_id: str) -> RoomPricing:
                return RoomPricing(room_id=room_id, base_rent=Decimal("4000.00"), is_ac="false")  # type: ignore[arg-type]

        bad_coord = IntegrationCoordinator(self.data_dir, hostel_mess_provider=BadPricingProvider())
        for bad in ("true", "false", 0, 1, None):
            with self.assertRaises(ValidationError):
                effective_rent("4000", bad)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                calculate_deposit("4000", bad)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                self.coord.deposits.create_deposit("SB", "R1", "2026-08-01", "4000", bad)  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                self.coord.compute_rent(None, base_rent="4000", is_ac=bad)  # type: ignore[arg-type]
        for bad_non_none in ("true", "false", 0, 1):
            with self.assertRaises(ValidationError):
                self.coord.on_allotment("SB", "R1", "2026-08-01", base_rent="4000", is_ac=bad_non_none)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            bad_coord.on_allotment("SB2", "R1", "2026-08-01")
        with self.assertRaises(ValidationError):
            bad_coord.compute_rent("R1")

    # --- Part H: Multi-file save_many rollback ---

    def test_part_h_save_many_rollback_on_partial_failure(self) -> None:
        store = JsonStore(self.data_dir)
        store.save(DEPOSITS_FILE, [{"deposit_id": "D-ORIG"}])
        store.save(PAYMENTS_FILE, [{"payment_id": "P-ORIG"}])

        real_replace = os.replace
        calls = 0

        def failing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("Simulated disk failure on second file")
            real_replace(src, dst)

        with mock.patch("app.dal.json_store.os.replace", side_effect=failing_replace):
            with self.assertRaises(StorageCorruptionError):
                store.save_many({
                    DEPOSITS_FILE: [{"deposit_id": "D-NEW"}],
                    PAYMENTS_FILE: [{"payment_id": "P-NEW"}],
                })

        # First file must be rolled back to original content; second untouched
        self.assertEqual(store.load(DEPOSITS_FILE), [{"deposit_id": "D-ORIG"}])
        self.assertEqual(store.load(PAYMENTS_FILE), [{"payment_id": "P-ORIG"}])

        # New file rollback: neither file left behind if second replace fails
        fresh_dir = self.data_dir / "fresh"
        fresh_store = JsonStore(fresh_dir)
        calls = 0
        with mock.patch("app.dal.json_store.os.replace", side_effect=failing_replace):
            with self.assertRaises(StorageCorruptionError):
                fresh_store.save_many({
                    DEPOSITS_FILE: [{"deposit_id": "D1"}],
                    SETTLEMENTS_FILE: [{"settlement_id": "S1"}],
                })
        self.assertFalse((fresh_dir / DEPOSITS_FILE).exists())
        self.assertFalse((fresh_dir / SETTLEMENTS_FILE).exists())

    # --- Part I: CLI smoke check across required commands ---

    def test_part_i_cli_all_core_commands(self) -> None:
        def run_cli(*args: str) -> str:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli_main(["--data-dir", str(self.data_dir), *args])
            self.assertEqual(code, 0, f"CLI failed for {args}: {err.getvalue()}")
            return out.getvalue()

        run_cli("register-allotment", "--student", "SCLI", "--room", "R1", "--date", "2026-08-01", "--base-rent", "4000")
        run_cli("pay-deposit", "--student", "SCLI", "--amount", "8000", "--date", "2026-08-02T10:00:00")
        run_cli(
            "generate-bill", "--student", "SCLI", "--month", "2026-08", "--rent", "4000",
            "--mess", "0", "--rebate", "0", "--guest", "0", "--extras", "0",
        )
        pay_out = run_cli(
            "pay-bill", "--bill-id", "BILL-2026-08-SCLI", "--amount", "4000", "--date", "2026-09-15T10:00:00"
        )
        self.assertIn("PAYMENT RECORDED", pay_out)
        pen_out = run_cli("apply-penalties", "--date", "2026-09-16")
        self.assertIn("amount=50.00", pen_out)
        ppay_out = run_cli(
            "pay-penalty", "--bill-id", "BILL-2026-08-SCLI", "--amount", "20.00",
            "--date", "2026-09-17T10:00:00", "--payment-id", "PP-CLI-1",
        )
        self.assertIn("PENALTY PAYMENT RECORDED", ppay_out)
        rev_out = run_cli(
            "reverse-payment", "--payment-id", "PP-CLI-1", "--reason", "Test reversal", "--date", "2026-09-18T10:00:00"
        )
        self.assertIn("PAYMENT REVERSED", rev_out)
        dues_out = run_cli("report", "--type", "dues", "--date", "2026-09-19")
        self.assertIn("50.00", dues_out)
        set_out = run_cli("settle-vacate", "--student", "SCLI", "--date", "2026-09-20", "--notice-days", "7")
        self.assertIn("refund=7950.00", set_out)
        self.assertIn("recovered=50.00", set_out)
        srep_out = run_cli("report", "--type", "settlements", "--date", "2026-09-25")
        self.assertIn("SCLI", srep_out)
        self.assertIn("Recovered", srep_out)

    # --- Final Accounting Audit: Parts A-G ---

    def test_final_a_full_and_partial_recovery_across_cycles(self) -> None:
        # Full recovery in Cycle 1 must NOT be recovered again in Cycle 2
        self.coord.on_allotment("SREC", "R1", "2026-08-01", base_rent="5000", is_ac=False)
        self.coord.pay_deposit("SREC", "10000.00", "2026-08-02T10:00:00")
        b1 = self.coord.generate_bill(
            "SREC", "2026-08", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.apply_penalties("2026-09-12")  # Rs 20.00 penalty

        s1 = self.coord.on_permanent_vacate("SREC", "2026-09-12", notice_days=7)
        self.assertEqual(s1["dues"], "2020.00")
        self.assertEqual(s1["recovered_amount"], "2020.00")
        self.assertEqual(s1["refund"], "7980.00")
        self.assertEqual(len(s1["recoveries"]), 2)
        self.assertEqual(self.coord.billing.get_bill_balance(b1["bill_id"]), Decimal("0.00"))
        self.assertEqual(self.coord.dues.get_penalty_balance(b1["bill_id"]), Decimal("0.00"))

        # Original bill total preserved intact (never deleted or rewritten)
        orig_bill = next(b for b in self.coord.store.load(BILLS_FILE) if b["bill_id"] == b1["bill_id"])
        self.assertEqual(orig_bill["total"], "2000.00")

        # Historical dues report: before settlement shows 2020 unpaid; on/after settlement shows 0 unpaid
        r_before = self.reports.dues_report(as_of="2026-09-11")
        self.assertIn("2000.00", r_before)
        self.assertEqual(self.reports.dues_report(as_of="2026-09-12"), "No outstanding dues found.")

        # Recovery records cannot be reversed as normal payments or overpaid
        rec_id = s1["recoveries"][0]["recovery_id"]
        with self.assertRaises(RecordNotFoundError):
            self.coord.reverse_payment(rec_id, "Illegal reversal", "2026-09-13T10:00:00")
        with self.assertRaises(InvalidAmountError):
            self.coord.pay_bill(b1["bill_id"], "10.00", "2026-09-13T10:00:00")

        # Cycle 2: only new Oct bill (1000.00) is recovered
        self.coord.on_allotment("SREC", "R2", "2026-10-01", base_rent="4000", is_ac=False)
        self.coord.pay_deposit("SREC", "8000.00", "2026-10-02T10:00:00")
        self.coord.generate_bill(
            "SREC", "2026-10", "1000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        s2 = self.coord.on_permanent_vacate("SREC", "2026-11-10", notice_days=7)
        self.assertEqual(s2["dues"], "1000.00")
        self.assertEqual(s2["recovered_amount"], "1000.00")
        self.assertEqual(s2["refund"], "7000.00")

        # Partial recovery: deposit 5000, damages 1000, dues 6000 -> recovers 4000, leaves 2000 open
        self.coord.on_allotment("SPREC", "R3", "2026-08-01", base_rent="2500", is_ac=False)
        self.coord.pay_deposit("SPREC", "5000.00", "2026-08-02T10:00:00")
        b_p = self.coord.generate_bill(
            "SPREC", "2026-08", "6000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        sp = self.coord.on_permanent_vacate("SPREC", "2026-09-10", notice_days=7, damage_charges="1000")
        self.assertEqual(sp["recovered_amount"], "4000.00")
        self.assertEqual(sp["recoverable_balance"], "2000.00")
        self.assertEqual(self.coord.billing.get_bill_balance(b_p["bill_id"]), Decimal("2000.00"))
        dues_rep = self.reports.dues_report()
        self.assertIn("4000.00", dues_rep)
        self.assertIn("2000.00", dues_rep)

    def test_final_a_post_settlement_reversal_does_not_double_recover(self) -> None:
        self.coord.on_allotment("SPOST", "R1", "2026-08-01", base_rent="5000", is_ac=False)
        self.coord.pay_deposit("SPOST", "10000.00", "2026-08-02T10:00:00")
        bill = self.coord.generate_bill(
            "SPOST", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        pre_pay = self.coord.pay_bill(bill["bill_id"], "1000.00", "2026-09-05T10:00:00")
        s1 = self.coord.on_permanent_vacate("SPOST", "2026-09-10", notice_days=7)
        self.assertEqual(s1["recovered_amount"], "2000.00")  # remaining 2000 recovered

        # Later reversal of pre_pay re-opens ONLY 1000.00 (never the 2000.00 already recovered)
        self.coord.reverse_payment(pre_pay["payment_id"], "Late bank reversal", "2026-09-15T10:00:00")
        self.assertEqual(self.coord.billing.get_bill_balance(bill["bill_id"]), Decimal("1000.00"))
        dues = self.coord.dues.get_student_dues("SPOST")
        self.assertEqual(dues["current_dues"], "1000.00")
        self.assertEqual(dues["recovered"], "2000.00")

    def test_final_b_settle_pending_expired_future_paid_and_ambiguous_cycles(self) -> None:
        # Cycle 1 paid & settled
        self.coord.on_allotment("SCYC", "R1", "2026-07-01", base_rent="4000", is_ac=False, cycle_id="C1")
        self.coord.pay_deposit("SCYC", "8000.00", "2026-07-02T10:00:00", cycle_id="C1")
        self.coord.on_permanent_vacate("SCYC", "2026-07-31", notice_days=7, cycle_id="C1")

        # Cycle 2 PENDING -> must NOT be blocked by Cycle 1 settlement; deposit = 0.00
        self.coord.on_allotment("SCYC", "R2", "2026-08-01", base_rent="4000", is_ac=False, cycle_id="C2")
        s2 = self.coord.on_permanent_vacate("SCYC", "2026-08-05", notice_days=7)
        self.assertEqual(s2["cycle_id"], "C2")
        self.assertEqual(s2["deposit"], "0.00")
        self.assertEqual(s2["deposit_status_at_settlement"], "PENDING")
        with self.assertRaises(AlreadySettledError):
            self.coord.on_permanent_vacate("SCYC", "2026-08-06", notice_days=7, cycle_id="C2")

        # Cycle 3 EXPIRED -> deposit = 0.00
        self.coord.on_allotment("SCYC", "R3", "2026-09-01", base_rent="4000", is_ac=False, cycle_id="C3")
        self.coord.expire_deposits("2026-09-10T00:00:00")
        s3 = self.coord.on_permanent_vacate("SCYC", "2026-09-12", notice_days=7)
        self.assertEqual(s3["cycle_id"], "C3")
        self.assertEqual(s3["deposit"], "0.00")
        self.assertEqual(s3["deposit_status_at_settlement"], "EXPIRED")

        # Deposit paid AFTER vacate_date -> excluded (0.00)
        self.coord.on_allotment("SFUT", "R1", "2026-08-01", base_rent="4000", is_ac=False, cycle_id="CF1")
        self.coord.pay_deposit("SFUT", "8000.00", "2026-08-06T10:00:00", cycle_id="CF1")
        sf = self.coord.on_permanent_vacate("SFUT", "2026-08-05", notice_days=7)
        self.assertEqual(sf["deposit"], "0.00")
        self.assertEqual(sf["deposit_status_at_settlement"], "PAID_AFTER_VACATE")

        # Multiple unsettled cycles (injected legacy/multi-cycle state) -> ambiguous without cycle_id
        self.coord.on_allotment("SAMB", "R1", "2026-08-01", base_rent="4000", is_ac=False, cycle_id="A1")
        deps = self.coord.store.load(DEPOSITS_FILE)
        deps.append({
            "deposit_id": "DEP-AMB-2",
            "cycle_id": "A2",
            "student_id": "SAMB",
            "room_id": "R2",
            "allotment_date": "2026-09-01",
            "is_ac": False,
            "room_deposit": "8000.00",
            "ac_deposit": "0.00",
            "amount": "8000.00",
            "deadline": "2026-09-08T23:59:59",
            "paid_at": "2026-09-02T10:00:00",
            "status": "PAID",
        })
        self.coord.store.save(DEPOSITS_FILE, deps)
        with self.assertRaises(ValidationError):
            self.coord.on_permanent_vacate("SAMB", "2026-09-10", notice_days=7)
        sa2 = self.coord.on_permanent_vacate("SAMB", "2026-09-10", notice_days=7, cycle_id="A2")
        self.assertEqual(sa2["cycle_id"], "A2")
        self.assertEqual(sa2["deposit"], "8000.00")

    def test_final_c_event_based_reversals_and_chronology(self) -> None:
        bill = self.coord.generate_bill(
            "SC_REV", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        # Same-date payment & reversal -> net 0 effect on due date -> all 6 days late (Sept 11-16)
        p_same = self.coord.pay_bill(bill["bill_id"], "3000.00", "2026-09-10T09:00:00")
        with self.assertRaises(ValidationError):
            self.coord.reverse_payment(p_same["payment_id"], "Too early", "2026-09-10T08:59:59")
        self.coord.reverse_payment(p_same["payment_id"], "Same day bounce", "2026-09-10T11:00:00")
        pen = self.coord.apply_penalties("2026-09-16")
        self.assertEqual(pen[0]["days_late"], 6)
        self.assertEqual(pen[0]["amount"], "60.00")

        # Partial payment Sept 12 (1000), reversal Sept 14, second payment Sept 15 (3000)
        b2 = self.coord.generate_bill(
            "SC_MULT", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        pm1 = self.coord.pay_bill(b2["bill_id"], "1000.00", "2026-09-12T10:00:00")
        self.coord.reverse_payment(pm1["payment_id"], "Returned", "2026-09-14T10:00:00")
        self.coord.pay_bill(b2["bill_id"], "3000.00", "2026-09-15T10:00:00")
        created = {p["bill_id"]: p for p in self.coord.apply_penalties("2026-09-20")}
        self.assertEqual(created[b2["bill_id"]]["days_late"], 5)
        self.assertEqual(created[b2["bill_id"]]["amount"], "50.00")

    def test_final_d_penalty_payment_before_assessment_and_chronology(self) -> None:
        bill = self.coord.generate_bill(
            "SPEN", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        self.coord.apply_penalties("2026-09-11")  # Rs 10.00
        self.coord.apply_penalties("2026-09-20")  # Rs 100.00

        # Payment before earliest assessment rejected
        with self.assertRaises(ValidationError):
            self.coord.pay_penalty(bill["bill_id"], "10.00", "2026-09-10T23:59:59+05:30")

        # Overpaying the assessed balance as of 2026-09-15 (only 10.00 existed then) rejected
        with self.assertRaises(InvalidAmountError):
            self.coord.pay_penalty(bill["bill_id"], "50.00", "2026-09-15T10:00:00")

        # Payment on assessment date succeeds; reversal and re-payment succeed
        pp1 = self.coord.pay_penalty(bill["bill_id"], "10.00", "2026-09-11T12:00:00")
        with self.assertRaises(ValidationError):
            self.coord.reverse_payment(pp1["payment_id"], "Bad time", "2026-09-11T11:00:00")
        self.coord.reverse_payment(pp1["payment_id"], "Failed", "2026-09-12T12:00:00")
        self.coord.pay_penalty(bill["bill_id"], "40.00", "2026-09-20T12:00:00")

        self.assertIn("10.00", self.reports.dues_report(as_of="2026-09-12"))
        self.assertIn("60.00", self.reports.dues_report(as_of="2026-09-20"))

    def test_final_e_chronology_validations(self) -> None:
        # Deposit payment before allotment date rejected
        self.coord.on_allotment("SCHR", "R1", "2026-08-10", base_rent="4000", is_ac=False)
        with self.assertRaises(ValidationError):
            self.coord.pay_deposit("SCHR", "8000.00", "2026-08-09T23:59:59+05:30")

        # Vacate date before allotment date rejected
        with self.assertRaises(ValidationError):
            self.coord.on_permanent_vacate("SCHR", "2026-08-09", notice_days=7)

        # Bill due_date before billing month rejected
        with self.assertRaises(ValidationError):
            self.coord.generate_bill(
                "SCHR", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"},
                due_date="2026-07-31",
            )

    def test_final_f_staging_rollback_error_and_concurrency_lock(self) -> None:
        store = JsonStore(self.data_dir)
        store.save(DEPOSITS_FILE, [{"deposit_id": "KEEP"}])

        # Staging failure (non-serializable object) touches nothing and leaves no .tmp files
        with self.assertRaises(StorageCorruptionError):
            store.save_many({
                DEPOSITS_FILE: [{"deposit_id": "CHANGED"}],
                PAYMENTS_FILE: [{"bad": object()}],
            })
        self.assertEqual(store.load(DEPOSITS_FILE), [{"deposit_id": "KEEP"}])
        self.assertFalse((self.data_dir / PAYMENTS_FILE).exists())
        self.assertEqual(list(self.data_dir.glob("*.tmp")), [])

        # Rollback failure is explicitly reported
        real_replace = os.replace
        call_count = 0

        def fail_second_and_rollback(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                raise OSError("Simulated write+rollback error")
            real_replace(src, dst)

        with mock.patch("app.dal.json_store.os.replace", side_effect=fail_second_and_rollback):
            with self.assertRaises(StorageCorruptionError) as ctx:
                store.save_many({
                    DEPOSITS_FILE: [{"deposit_id": "NEW"}],
                    PAYMENTS_FILE: [{"payment_id": "NEW"}],
                })
        self.assertIn("rollback errors:", str(ctx.exception))
        self.assertEqual(list(self.data_dir.glob("*.tmp")), [])

        # Concurrent writes serialized by transaction() lose zero updates and clean up lockfile
        conc_dir = self.data_dir / "conc"
        conc_store = JsonStore(conc_dir)
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for j in range(10):
                    with conc_store.transaction():
                        recs = conc_store.load(PAYMENTS_FILE)
                        recs.append({"id": f"{idx}-{j}"})
                        conc_store.save(PAYMENTS_FILE, recs)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(conc_store.load(PAYMENTS_FILE)), 40)
        # OS-level lockfile intentionally remains on disk to prevent inode-unlink races;
        # verify the lock is released and immediately acquirable after all threads exit.
        with conc_store.transaction(timeout_seconds=0.5):
            pass

    def test_final_g_cli_cycle_id_and_reverse_help(self) -> None:
        parser = build_parser()
        buf = io.StringIO()
        with redirect_stdout(buf):
            try:
                parser.parse_args(["reverse-payment", "--help"])
            except SystemExit:
                pass
        help_text = buf.getvalue().lower()
        self.assertIn("bill", help_text)
        self.assertIn("penalty", help_text)

        def run_cli(*args: str) -> str:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli_main(["--data-dir", str(self.data_dir), *args])
            self.assertEqual(code, 0, f"CLI failed for {args}: {err.getvalue()}")
            return out.getvalue()

        r1 = run_cli(
            "register-allotment", "--student", "SGC", "--room", "R1", "--date", "2026-08-01",
            "--base-rent", "4000", "--cycle-id", "TERM-1",
        )
        self.assertIn("cycle=TERM-1", r1)
        run_cli("pay-deposit", "--student", "SGC", "--amount", "8000", "--date", "2026-08-02T10:00:00", "--cycle-id", "TERM-1")
        s1 = run_cli("settle-vacate", "--student", "SGC", "--date", "2026-08-31", "--notice-days", "7", "--cycle-id", "TERM-1")
        self.assertIn("refund=8000.00", s1)

    # --- Final Reliability Fix: Parts A, B, D ---

    def test_reliability_a_stale_lock_killed_process_and_exception_release(self) -> None:
        lock_dir = self.data_dir / "locktest"
        store = JsonStore(lock_dir)
        lock_dir.mkdir(parents=True, exist_ok=True)

        # 1. Leftover stale .ps070.lock file with a dead PID must NOT block acquisition
        (lock_dir / LOCK_FILE).write_text("99999999\n", encoding="utf-8")
        with store.transaction(timeout_seconds=0.5):
            store.save(DEPOSITS_FILE, [{"deposit_id": "D1"}])
        self.assertEqual(store.load(DEPOSITS_FILE), [{"deposit_id": "D1"}])

        # 2. Exception inside a transaction releases the lock cleanly
        with self.assertRaises(RuntimeError):
            with store.transaction(timeout_seconds=0.5):
                raise RuntimeError("boom inside tx")
        with store.transaction(timeout_seconds=0.5):
            pass

        # 3. Forcibly killing a live child process holding the lock releases it immediately via OS kernel
        repo_root = str(Path(__file__).resolve().parents[1])
        holder_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {repo_root!r})\n"
            "from app.dal.json_store import JsonStore\n"
            f"s = JsonStore({str(lock_dir)!r})\n"
            "with s.transaction(timeout_seconds=5.0):\n"
            "    print('LOCKED', flush=True)\n"
            "    time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = proc.stdout.readline().strip() if proc.stdout else ""
            self.assertEqual(ready, "LOCKED", proc.stderr.read() if (not ready and proc.stderr) else "")
            # While child holds the OS lock, parent must time out quickly
            with self.assertRaises(StorageCorruptionError):
                with store.transaction(timeout_seconds=0.25):
                    pass
        finally:
            proc.kill()
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        # Immediately after child termination, parent acquires the lock cleanly
        with store.transaction(timeout_seconds=1.0):
            store.save(DEPOSITS_FILE, [{"deposit_id": "AFTER-KILL"}])
        self.assertEqual(store.load(DEPOSITS_FILE), [{"deposit_id": "AFTER-KILL"}])

        # 4. Concurrent cross-process writes preserve every record
        writer_code = (
            "import sys\n"
            f"sys.path.insert(0, {repo_root!r})\n"
            "from app.dal.json_store import JsonStore, PAYMENTS_FILE\n"
            f"s = JsonStore({str(lock_dir)!r})\n"
            "wid = sys.argv[1]\n"
            "for i in range(5):\n"
            "    with s.transaction(timeout_seconds=5.0):\n"
            "        recs = s.load(PAYMENTS_FILE)\n"
            "        recs.append({'id': f'{wid}-{i}'})\n"
            "        s.save(PAYMENTS_FILE, recs)\n"
        )
        p1 = subprocess.Popen([sys.executable, "-c", writer_code, "P1"])
        p2 = subprocess.Popen([sys.executable, "-c", writer_code, "P2"])
        self.assertEqual(p1.wait(timeout=10), 0)
        self.assertEqual(p2.wait(timeout=10), 0)
        self.assertEqual(len(store.load(PAYMENTS_FILE)), 10)

    def test_reliability_b_bill_payment_chronology_and_advance_payments(self) -> None:
        # Standard bill (month=2026-08, effective at month-end 2026-08-31, due 2026-09-10)
        b_adv = self.coord.generate_bill(
            "SADV", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        # Advance payment during the month (before 2026-08-31 effective date)
        p_adv = self.coord.pay_bill(b_adv["bill_id"], "1000.00", "2026-08-20T10:00:00")
        # Payment on effective date
        self.coord.pay_bill(b_adv["bill_id"], "1000.00", "2026-08-31T10:00:00")
        # Payment after effective date
        self.coord.pay_bill(b_adv["bill_id"], "1000.00", "2026-09-05T10:00:00")

        # Before bill effective date: bill is NOT reported as due/paid/negative
        self.assertEqual(self.reports.dues_report(as_of="2026-08-25"), "No outstanding dues found.")
        # On effective date: 3000 - 1000 (adv) - 1000 (eff) = 1000.00 due
        self.assertIn("1000.00", self.reports.dues_report(as_of="2026-08-31"))
        # After final payment: 0.00 due, and no penalty after due date
        self.assertEqual(self.reports.dues_report(as_of="2026-09-05"), "No outstanding dues found.")
        self.assertEqual(self.coord.apply_penalties("2026-09-15"), [])

        # Reversal before original payment timestamp rejected; reversal after succeeds
        with self.assertRaises(ValidationError):
            self.coord.reverse_payment(p_adv["payment_id"], "Too early", "2026-08-20T09:59:59")
        self.coord.reverse_payment(p_adv["payment_id"], "Reversed later", "2026-09-12T10:00:00")
        self.assertEqual(self.coord.billing.get_bill_balance(b_adv["bill_id"]), Decimal("1000.00"))
        self.assertIn("1000.00", self.reports.dues_report(as_of="2026-09-12"))

        # Explicit created_at bill: payment before created_at does not show before created_at
        bills = self.coord.store.load(BILLS_FILE)
        bills.append({
            "bill_id": "BILL-2026-08-SEXP",
            "record_type": "BILL",
            "original_bill_id": None,
            "student_id": "SEXP",
            "month": "2026-08",
            "rent": "2000.00",
            "mess": "0.00",
            "rebate": "0.00",
            "guest": "0.00",
            "extras": "0.00",
            "total": "2000.00",
            "paid": "0.00",
            "due_date": "2026-09-10",
            "status": "UNPAID",
            "flags": [],
            "reason": None,
            "created_at": "2026-09-01",
        })
        self.coord.store.save(BILLS_FILE, bills)
        self.coord.pay_bill("BILL-2026-08-SEXP", "500.00", "2026-08-28T10:00:00")
        self.assertNotIn("SEXP", self.reports.dues_report(as_of="2026-08-31"))
        r_sexp = self.reports.dues_report(as_of="2026-09-01")
        self.assertIn("SEXP", r_sexp)
        self.assertIn("1500.00", r_sexp)

    def test_reliability_d_run_file_empty_quoted_line_and_nested_guard(self) -> None:
        cmd_file = self.data_dir / "edge_cmds.txt"
        cmd_file.write_text(
            "\n".join([
                '""',
                f'--data-dir "{self.data_dir.as_posix()}" run-file --path "{cmd_file.as_posix()}"',
            ]),
            encoding="utf-8",
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main(
                ["--data-dir", str(self.data_dir), "run-file", "--path", str(cmd_file), "--continue-on-error"]
            )
        self.assertEqual(code, 1)
        self.assertIn("Nested run-file commands are not allowed", err.getvalue())

    # --- Final Payment Chronology Audit: Parts A, B, C ---

    def test_audit_a_b_advance_flag_effective_date_and_future_payment(self) -> None:
        # Bill with explicit created_at earlier than effective_date
        bills = self.coord.store.load(BILLS_FILE)
        bills.append({
            "bill_id": "BILL-2026-11-SCHR",
            "record_type": "BILL",
            "original_bill_id": None,
            "student_id": "SCHR",
            "month": "2026-11",
            "rent": "4000.00",
            "mess": "0.00",
            "rebate": "0.00",
            "guest": "0.00",
            "extras": "0.00",
            "total": "4000.00",
            "paid": "0.00",
            "due_date": "2026-12-10",
            "status": "UNPAID",
            "flags": [],
            "reason": None,
            "created_at": "2026-11-25",
            "effective_date": "2026-11-30",
        })
        self.coord.store.save(BILLS_FILE, bills)
        bid = "BILL-2026-11-SCHR"

        # 1. Payment before created_at (advance payment)
        p1 = self.coord.pay_bill(bid, "500.00", "2026-11-20T10:00:00")
        self.assertTrue(p1.get("is_advance"))
        self.assertEqual(p1["reason"], "Advance bill payment")

        # 2. Payment between created_at and effective_date (still advance relative to effective_date)
        p2 = self.coord.pay_bill(bid, "500.00", "2026-11-28T10:00:00")
        self.assertTrue(p2.get("is_advance"))

        # 3. Payment on effective_date (regular payment)
        p3 = self.coord.pay_bill(bid, "1000.00", "2026-11-30T10:00:00")
        self.assertNotIn("is_advance", p3)
        self.assertEqual(p3["reason"], "Monthly bill payment")

        # 4. Payment after effective_date (regular payment)
        p4 = self.coord.pay_bill(bid, "500.00", "2026-12-05T10:00:00")
        self.assertNotIn("is_advance", p4)

        # 5. Future-dated payment (2026-12-25) relative to 2026-12-20 cutoff
        self.coord.pay_bill(bid, "1000.00", "2026-12-25T10:00:00")

        # Historical views at every event date
        self.assertEqual(self.coord.billing.get_bill_balance(bid, as_of_date="2026-11-29"), Decimal("0.00"))
        self.assertEqual(self.reports.dues_report(as_of="2026-11-29"), "No outstanding dues found.")
        self.assertEqual(self.coord.billing.get_bill_balance(bid, as_of_date="2026-11-30"), Decimal("2000.00"))
        self.assertIn("2000.00", self.reports.dues_report(as_of="2026-11-30"))
        self.assertEqual(self.coord.billing.get_bill_balance(bid, as_of_date="2026-12-05"), Decimal("1500.00"))
        # As of 2026-12-20, future payment dated 2026-12-25 has NOT reduced balance
        self.assertEqual(self.coord.billing.get_bill_balance(bid, as_of_date="2026-12-20"), Decimal("1500.00"))
        self.assertIn("1500.00", self.reports.dues_report(as_of="2026-12-20"))
        # On 2026-12-25, future payment takes effect
        self.assertEqual(self.coord.billing.get_bill_balance(bid, as_of_date="2026-12-25"), Decimal("500.00"))
        self.assertIn("500.00", self.reports.dues_report(as_of="2026-12-25"))
        # On 2026-12-20, future payment dated 2026-12-25 does NOT reduce current balance/dues
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 12, 20)):
            self.assertEqual(self.coord.billing.get_bill_balance(bid), Decimal("1500.00"))
            self.assertEqual(self.coord.dues.get_student_dues("SCHR")["current_dues"], "1500.00")
            self.assertIn("1500.00", self.reports.dues_report())
        # Once today reaches 2026-12-25, the payment takes effect in current balance/dues
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 12, 25)):
            self.assertEqual(self.coord.billing.get_bill_balance(bid), Decimal("500.00"))
            self.assertEqual(self.coord.dues.get_student_dues("SCHR")["current_dues"], "500.00")
            self.assertIn("500.00", self.reports.dues_report())

    def test_audit_c_backdated_reversal_after_zero_penalty_assessment(self) -> None:
        # 1. Bill due 2026-09-10 paid in full on time
        bill = self.coord.generate_bill(
            "SBACK", "2026-08", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
        )
        pay = self.coord.pay_bill(bill["bill_id"], "3000.00", "2026-09-10T10:00:00")

        # 2. Assess penalties on 2026-09-16 -> none created
        self.assertEqual(self.coord.apply_penalties("2026-09-16"), [])
        self.assertEqual(self.coord.store.load(PENALTIES_FILE), [])

        # 3. Valid backdated reversal on 2026-09-12 (>= payment date 2026-09-10)
        rev = self.coord.reverse_payment(pay["payment_id"], "Cheque returned", "2026-09-12T10:00:00")

        # 4. Re-assess on 2026-09-16 -> Sept 13..16 unpaid = 4 days = Rs 40.00
        created = self.coord.apply_penalties("2026-09-16")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["days_late"], 4)
        self.assertEqual(created[0]["amount"], "40.00")

        # 5. Append-only history intact; dues = 3000 + 40 = 3040.00
        pay_ids = {p["payment_id"] for p in self.coord.store.load(PAYMENTS_FILE)}
        self.assertIn(pay["payment_id"], pay_ids)
        self.assertIn(rev["payment_id"], pay_ids)
        dues = self.coord.dues.get_student_dues("SBACK")
        self.assertEqual(dues["unpaid_bills"], "3000.00")
        self.assertEqual(dues["penalties"], "40.00")
        self.assertEqual(dues["current_dues"], "3040.00")

        # Same-date re-assessment still enforces append-only uniqueness; next date appends updated record
        with self.assertRaises(DuplicatePenaltyError):
            self.coord.apply_penalties("2026-09-16")
        created_next = self.coord.apply_penalties("2026-09-17")
        self.assertEqual(created_next[0]["days_late"], 5)
        self.assertEqual(created_next[0]["amount"], "50.00")

    # --- Final Current-Balance & Advance-Payment Correction: Part C ---

    def test_future_dated_bill_penalty_reversal_and_hold_isolation(self) -> None:
        today = date(2026, 12, 20)
        future_day = date(2026, 12, 25)

        with mock.patch("app.dal.json_store.today_ist", return_value=today):
            # Bill > 5000 with 2 consecutive snapshots -> HOLD ACTIVE
            bill = self.coord.generate_bill(
                "SFUT_NOW", "2026-10", "6000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
            )
            self.coord.snapshot_dues("2026-10")
            self.coord.snapshot_dues("2026-11")
            self.assertEqual(self.coord.dues.get_student_dues("SFUT_NOW")["hold_status"], "ACTIVE")

            # Future-dated full bill payment on 2026-12-25
            self.coord.pay_bill(bill["bill_id"], "6000.00", "2026-12-25T10:00:00")
            # 1, 2, 3: Does NOT reduce today's balance, dues, clear HOLD, or mark bill PAID
            self.assertEqual(self.coord.billing.get_bill_balance(bill["bill_id"]), Decimal("6000.00"))
            dues_now = self.coord.dues.get_student_dues("SFUT_NOW")
            self.assertEqual(dues_now["current_dues"], "6000.00")
            self.assertEqual(dues_now["hold_status"], "ACTIVE")
            bill_rec = next(b for b in self.coord.store.load(BILLS_FILE) if b["bill_id"] == bill["bill_id"])
            self.assertEqual(bill_rec["paid"], "0.00")
            self.assertEqual(bill_rec["status"], "UNPAID")
            # Double-collection rejected (committed balance already 0.00)
            with self.assertRaises(InvalidAmountError):
                self.coord.pay_bill(bill["bill_id"], "100.00", "2026-12-20T12:00:00")

            # 5: Future-dated penalty payment does NOT reduce today's penalty balance
            pen = self.coord.apply_penalties("2026-12-20")
            self.assertEqual(pen[0]["amount"], "300.00")
            self.coord.pay_penalty(bill["bill_id"], "300.00", "2026-12-25T10:00:00")
            self.assertEqual(self.coord.dues.get_penalty_balance(bill["bill_id"]), Decimal("300.00"))
            self.assertEqual(self.coord.dues.get_student_dues("SFUT_NOW")["penalties"], "300.00")

            # 6: Future-dated reversal of a past payment does NOT alter today's balance before its date
            b_rev = self.coord.generate_bill(
                "SFREV", "2026-10", "2000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
            )
            p_past = self.coord.pay_bill(b_rev["bill_id"], "2000.00", "2026-12-10T10:00:00")
            self.coord.reverse_payment(p_past["payment_id"], "Scheduled bounce", "2026-12-25T10:00:00")
            self.assertEqual(self.coord.billing.get_bill_balance(b_rev["bill_id"]), Decimal("0.00"))
            b_rev_rec = next(b for b in self.coord.store.load(BILLS_FILE) if b["bill_id"] == b_rev["bill_id"])
            self.assertEqual(b_rev_rec["status"], "PAID")

            # 7 & 8: Historical reports and settlement exclude all future events
            self.assertIn("6300.00", self.reports.dues_report())
            self.assertNotIn("SFREV", self.reports.dues_report(as_of="2026-12-20"))
            self.coord.on_allotment("SFUT_NOW", "R1", "2026-10-01", base_rent="4000", is_ac=False)
            self.coord.pay_deposit("SFUT_NOW", "8000.00", "2026-10-02T10:00:00")
            settled = self.coord.on_permanent_vacate("SFUT_NOW", "2026-12-20", notice_days=7)
            self.assertEqual(settled["dues"], "6300.00")
            self.assertEqual(settled["refund"], "1700.00")

        # 4: On 2026-12-25, future reversal takes effect and restores SFREV balance to 2000.00
        with mock.patch("app.dal.json_store.today_ist", return_value=future_day):
            self.assertEqual(self.coord.billing.get_bill_balance(b_rev["bill_id"]), Decimal("2000.00"))
            self.assertIn("SFREV", self.reports.dues_report())
            self.assertIn("2000.00", self.reports.dues_report(as_of="2026-12-25"))
            # Penalty on bill was settled by 2026-12-20 recovery and future penalty pay -> 0.00
            self.assertEqual(self.coord.dues.get_penalty_balance(bill["bill_id"]), Decimal("0.00"))

    # --- Final Bill Status & Advance Payment Correction: Part D ---

    def test_bill_status_sync_future_payment_and_reversal_without_new_tx(self) -> None:
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 12, 20)):
            bill = self.coord.generate_bill(
                "SLIVE", "2026-10", "3000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
            )
            pay = self.coord.pay_bill(bill["bill_id"], "3000.00", "2026-12-25T10:00:00")
            rep_20 = self.reports.monthly_bills_report(month="2026-10", student_id="SLIVE")
            self.assertIn("0.00", rep_20)
            self.assertIn("UNPAID", rep_20)
            self.assertNotIn("PAID", rep_20.replace("UNPAID", ""))

        # Calendar advances to 2026-12-25 with NO new transaction -> report reflects PAID
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 12, 25)):
            rep_25 = self.reports.monthly_bills_report(month="2026-10", student_id="SLIVE")
            self.assertIn("3000.00", rep_25)
            self.assertIn("PAID", rep_25)
            self.assertNotIn("UNPAID", rep_25)
            # Record a future reversal for 2026-12-28 -> still PAID on 2026-12-25
            self.coord.reverse_payment(pay["payment_id"], "Future return", "2026-12-28T10:00:00")
            rep_25_after = self.reports.monthly_bills_report(month="2026-10", student_id="SLIVE")
            self.assertIn("3000.00", rep_25_after)
            self.assertIn("PAID", rep_25_after)

        # Calendar advances to 2026-12-28 with NO new transaction -> report restores UNPAID
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 12, 28)):
            rep_28 = self.reports.monthly_bills_report(month="2026-10", student_id="SLIVE")
            self.assertIn("UNPAID", rep_28)
            self.assertNotIn("PAID", rep_28.replace("UNPAID", ""))

    def test_advance_payment_never_marks_ineffective_bill_paid(self) -> None:
        bills = self.coord.store.load(BILLS_FILE)
        bills.append({
            "bill_id": "BILL-2026-11-SADVF",
            "record_type": "BILL",
            "original_bill_id": None,
            "student_id": "SADVF",
            "month": "2026-11",
            "rent": "4000.00",
            "mess": "0.00",
            "rebate": "0.00",
            "guest": "0.00",
            "extras": "0.00",
            "total": "4000.00",
            "paid": "0.00",
            "due_date": "2026-12-10",
            "status": "PENDING",
            "flags": [],
            "reason": None,
            "created_at": "2026-11-25",
            "effective_date": "2026-11-30",
        })
        bills.append({
            "bill_id": "BILL-2026-11-SADVP",
            "record_type": "BILL",
            "original_bill_id": None,
            "student_id": "SADVP",
            "month": "2026-11",
            "rent": "4000.00",
            "mess": "0.00",
            "rebate": "0.00",
            "guest": "0.00",
            "extras": "0.00",
            "total": "4000.00",
            "paid": "0.00",
            "due_date": "2026-12-10",
            "status": "PENDING",
            "flags": [],
            "reason": None,
            "created_at": "2026-11-25",
            "effective_date": "2026-11-30",
        })
        self.coord.store.save(BILLS_FILE, bills)

        # Before created_at (2026-11-20): advance payment of 2000 on SADVF
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 11, 20)):
            p1 = self.coord.pay_bill("BILL-2026-11-SADVF", "2000.00", "2026-11-20T10:00:00")
            self.assertTrue(p1.get("is_advance"))
            rep = self.reports.monthly_bills_report(month="2026-11", student_id="SADVF")
            self.assertIn("2000.00", rep)
            self.assertIn("PENDING", rep)
            self.assertNotIn("PAID", rep)

        # Between created_at and effective_date (2026-11-28): remaining 2000 on SADVF & 1500 on SADVP
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 11, 28)):
            p2 = self.coord.pay_bill("BILL-2026-11-SADVF", "2000.00", "2026-11-28T10:00:00")
            self.assertTrue(p2.get("is_advance"))
            p3 = self.coord.pay_bill("BILL-2026-11-SADVP", "1500.00", "2026-11-28T10:00:00")
            self.assertTrue(p3.get("is_advance"))
            # Full 4000 paid before effective_date MUST still show PENDING, never PAID
            sadvf_rec = next(b for b in self.coord.store.load(BILLS_FILE) if b["bill_id"] == "BILL-2026-11-SADVF")
            self.assertEqual(sadvf_rec["paid"], "4000.00")
            self.assertEqual(sadvf_rec["status"], "PENDING")
            self.assertIn("PENDING", self.reports.monthly_bills_report(month="2026-11", student_id="SADVF"))

        # On effective_date (2026-11-30): SADVF becomes PAID, SADVP becomes PARTIAL (2500 balance)
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 11, 30)):
            rep_f = self.reports.monthly_bills_report(month="2026-11", student_id="SADVF")
            self.assertIn("4000.00", rep_f)
            self.assertIn("PAID", rep_f)
            rep_p = self.reports.monthly_bills_report(month="2026-11", student_id="SADVP")
            self.assertIn("1500.00", rep_p)
            self.assertIn("PARTIAL", rep_p)
            self.assertEqual(self.coord.billing.get_bill_balance("BILL-2026-11-SADVP"), Decimal("2500.00"))

        # After effective_date (2026-12-05): regular payment clears SADVP
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 12, 5)):
            p4 = self.coord.pay_bill("BILL-2026-11-SADVP", "2500.00", "2026-12-05T10:00:00")
            self.assertNotIn("is_advance", p4)
            self.assertIn("PAID", self.reports.monthly_bills_report(month="2026-11", student_id="SADVP"))

    def test_future_dated_adjustment_does_not_alter_collectible_today(self) -> None:
        with mock.patch("app.dal.json_store.today_ist", return_value=date(2026, 12, 20)):
            # Future CREDIT_NOTE (-1500 on 2026-12-25) must NOT reduce collectible balance today
            b_cr = self.coord.generate_bill(
                "SFCR", "2026-10", "4000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
            )
            self.coord.adjust_bill(
                b_cr["bill_id"], "1500.00", "Future credit", record_type="CREDIT_NOTE", created_at="2026-12-25"
            )
            self.assertEqual(self.coord.billing.get_bill_balance(b_cr["bill_id"]), Decimal("4000.00"))
            self.coord.pay_bill(b_cr["bill_id"], "4000.00", "2026-12-20T12:00:00")

            # Future debit ADJUSTMENT (+500 on 2026-12-25) must NOT inflate collectible balance today
            b_adj = self.coord.generate_bill(
                "SFAD", "2026-10", "4000", {"mess_fee": "0", "rebate": "0", "guest": "0", "extras": "0"}
            )
            self.coord.adjust_bill(
                b_adj["bill_id"], "500.00", "Future fee", record_type="ADJUSTMENT", created_at="2026-12-25"
            )
            with self.assertRaises(InvalidAmountError):
                self.coord.pay_bill(b_adj["bill_id"], "4200.00", "2026-12-20T12:00:00")
            # Double-collection from committed future payment is still blocked
            self.coord.pay_bill(b_adj["bill_id"], "1000.00", "2026-12-25T10:00:00")
            with self.assertRaises(InvalidAmountError):
                self.coord.pay_bill(b_adj["bill_id"], "3500.00", "2026-12-20T13:00:00")
            # Paying exact remaining balance as of 2026-12-25 (4500 - 1000 = 3500) succeeds
            self.coord.pay_bill(b_adj["bill_id"], "3500.00", "2026-12-25T11:00:00")


if __name__ == "__main__":
    unittest.main()
