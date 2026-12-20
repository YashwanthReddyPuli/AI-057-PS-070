"""Comprehensive unittest suite for PS-070 Finance, Settlement, Integration, Reports, and CLI.

Covers SDD TC-01..TC-13 plus rounding, reversals, adjustments, non-consecutive HOLD,
malformed JSON, provider integration, and CLI batch command-file execution.
"""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path

from app.cli.main import main as cli_main
from app.dal.json_store import BILLS_FILE, DEPOSITS_FILE, JsonStore, money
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


if __name__ == "__main__":
    unittest.main()
