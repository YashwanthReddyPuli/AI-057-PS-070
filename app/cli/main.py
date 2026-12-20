"""Command-line interface for PS-070 Finance, Settlement, Integration, and Reports.

Contains zero financial calculation logic; all commands delegate to IntegrationCoordinator
and ReportService.
"""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path
from typing import Sequence

from app.dal.json_store import fmt_money
from app.exceptions import PS070Error
from app.integration.coordinator import IntegrationCoordinator
from app.reporting.reports import ReportService
from app.settlement.vacate_settlement import OPTION_A_PRE_DUES, VALID_ORDERS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ps070", description="PS-070 Finance, Settlement, CLI & Reporting Engine")
    parser.add_argument("--data-dir", default="data", help="Directory containing JSON storage files (default: data)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run-file", help="Execute commands sequentially from a text file")
    p_run.add_argument("--path", required=True, help="Path to command file")
    p_run.add_argument(
        "--continue-on-error", action="store_true", help="Continue remaining commands after an error"
    )

    p_allot = sub.add_parser("register-allotment", help="Record an allotment and create its deposit")
    p_allot.add_argument("--student", required=True)
    p_allot.add_argument("--room", required=True)
    p_allot.add_argument("--date", required=True)
    p_allot.add_argument("--base-rent", default=None)
    p_allot.add_argument("--ac", action="store_true")
    p_allot.add_argument("--cycle-id", default=None)

    p_dep = sub.add_parser("pay-deposit", help="Record security deposit payment")
    p_dep.add_argument("--student", required=True)
    p_dep.add_argument("--amount", required=True)
    p_dep.add_argument("--date", required=True)
    p_dep.add_argument("--mode", default="UNSPECIFIED")
    p_dep.add_argument("--cycle-id", default=None)

    p_exp = sub.add_parser("expire-deposits", help="Expire PENDING deposits past Day 7 23:59:59")
    p_exp.add_argument("--date", required=True)

    p_bill = sub.add_parser("generate-bill", help="Generate monthly bill for a student")
    p_bill.add_argument("--student", required=True)
    p_bill.add_argument("--month", required=True)
    p_bill.add_argument("--rent", required=True)
    p_bill.add_argument("--mess", default=None)
    p_bill.add_argument("--rebate", default=None)
    p_bill.add_argument("--guest", default=None)
    p_bill.add_argument("--extras", default=None)
    p_bill.add_argument("--due-date", default=None)

    p_adj = sub.add_parser("adjust-bill", help="Append CREDIT_NOTE or ADJUSTMENT to an existing bill")
    p_adj.add_argument("--bill-id", required=True)
    p_adj.add_argument("--amount", required=True)
    p_adj.add_argument("--reason", required=True)
    p_adj.add_argument("--type", choices=("CREDIT_NOTE", "ADJUSTMENT"), default="CREDIT_NOTE")
    p_adj.add_argument("--date", default=None)

    p_pay = sub.add_parser("pay-bill", help="Record full or partial bill payment")
    p_pay.add_argument("--bill-id", required=True)
    p_pay.add_argument("--amount", required=True)
    p_pay.add_argument("--date", required=True)
    p_pay.add_argument("--payment-id", default=None)
    p_pay.add_argument("--mode", default="UNSPECIFIED")

    p_ppay = sub.add_parser("pay-penalty", help="Record full or partial late-penalty payment for a bill")
    p_ppay.add_argument("--bill-id", required=True)
    p_ppay.add_argument("--amount", required=True)
    p_ppay.add_argument("--date", required=True)
    p_ppay.add_argument("--payment-id", default=None)
    p_ppay.add_argument("--mode", default="UNSPECIFIED")

    p_rev = sub.add_parser(
        "reverse-payment",
        help="Append compensating reversal for a bill or penalty payment",
        description="Append compensating reversal for a bill or penalty payment",
    )
    p_rev.add_argument("--payment-id", required=True)
    p_rev.add_argument("--reason", required=True)
    p_rev.add_argument("--date", required=True)

    p_pen = sub.add_parser("apply-penalties", help="Assess late penalties and recompute dues")
    p_pen.add_argument("--date", required=True)

    p_snap = sub.add_parser("snapshot-dues", help="Close billing month and evaluate HOLD status")
    p_snap.add_argument("--month", required=True)

    p_elig = sub.add_parser("check-eligibility", help="Check room-change eligibility (dues/HOLD)")
    p_elig.add_argument("--student", required=True)

    p_set = sub.add_parser("settle-vacate", help="Execute permanent vacating financial settlement")
    p_set.add_argument("--student", required=True)
    p_set.add_argument("--date", required=True)
    p_set.add_argument("--notice-days", type=int, required=True)
    p_set.add_argument("--damages", default="0.00")
    p_set.add_argument("--forfeiture-order", choices=VALID_ORDERS, default=OPTION_A_PRE_DUES)
    p_set.add_argument("--cycle-id", default=None)

    p_rep = sub.add_parser("report", help="Print formatted report to stdout")
    p_rep.add_argument("--type", choices=("occupancy", "allotment", "bills", "dues", "settlements"), required=True)
    p_rep.add_argument("--hostel", default=None)
    p_rep.add_argument("--month", default=None)
    p_rep.add_argument("--student", default=None)
    p_rep.add_argument("--date", default=None)
    p_rep.add_argument("--hold-only", action="store_true")
    p_rep.add_argument("--status", default=None)

    return parser


def _dispatch(args: argparse.Namespace, coord: IntegrationCoordinator, reports: ReportService) -> str:
    cmd = args.command
    if cmd == "register-allotment":
        rec = coord.on_allotment(
            args.student,
            args.room,
            args.date,
            base_rent=args.base_rent,
            is_ac=args.ac if args.base_rent is not None else None,
            cycle_id=args.cycle_id,
        )
        return (
            f"DEPOSIT CREATED {rec['deposit_id']} cycle={rec['cycle_id']} "
            f"student={rec['student_id']} amount={rec['amount']} deadline={rec['deadline']}"
        )

    if cmd == "pay-deposit":
        rec, event = coord.pay_deposit(
            args.student, args.amount, args.date, mode=args.mode, cycle_id=args.cycle_id
        )
        if event is not None:
            return f"DEPOSIT EXPIRED {rec['deposit_id']} student={rec['student_id']} room={event.room_id} deadline={event.deadline}"
        return f"DEPOSIT PAID {rec['deposit_id']} student={rec['student_id']} amount={rec['amount']}"

    if cmd == "expire-deposits":
        events = coord.expire_deposits(args.date)
        if not events:
            return "No overdue deposits expired."
        return "\n".join(
            f"DEPOSIT EXPIRED {e.deposit_id} student={e.student_id} room={e.room_id} deadline={e.deadline}"
            for e in events
        )

    if cmd == "generate-bill":
        has_mess = any(v is not None for v in (args.mess, args.rebate, args.guest, args.extras))
        summary = (
            {
                "mess_fee": args.mess,
                "rebate": args.rebate,
                "guest": args.guest,
                "extras": args.extras,
            }
            if has_mess
            else None
        )
        bill = coord.generate_bill(args.student, args.month, args.rent, summary, due_date=args.due_date)
        return f"BILL GENERATED {bill['bill_id']} total={bill['total']} due={bill['due_date']} status={bill['status']}"

    if cmd == "adjust-bill":
        adj = coord.adjust_bill(
            args.bill_id, args.amount, args.reason, record_type=args.type, created_at=args.date
        )
        return f"ADJUSTMENT APPLIED {adj['bill_id']} orig={adj['original_bill_id']} total={adj['total']}"

    if cmd == "pay-bill":
        pay = coord.pay_bill(
            args.bill_id, args.amount, args.date, payment_id=args.payment_id, mode=args.mode
        )
        return f"PAYMENT RECORDED {pay['payment_id']} bill={pay['target_id']} amount={pay['amount']}"

    if cmd == "pay-penalty":
        pay = coord.pay_penalty(
            args.bill_id, args.amount, args.date, payment_id=args.payment_id, mode=args.mode
        )
        return f"PENALTY PAYMENT RECORDED {pay['payment_id']} bill={pay['target_id']} amount={pay['amount']}"

    if cmd == "reverse-payment":
        rev = coord.reverse_payment(args.payment_id, args.reason, args.date)
        return f"PAYMENT REVERSED {rev['payment_id']} orig={rev['original_record_id']} amount={rev['amount']}"

    if cmd == "apply-penalties":
        created = coord.apply_penalties(args.date)
        if not created:
            return "No new penalties assessed."
        return "\n".join(
            f"PENALTY {p['penalty_id']} bill={p['bill_id']} days={p['days_late']} amount={p['amount']}"
            for p in created
        )

    if cmd == "snapshot-dues":
        snaps = coord.snapshot_dues(args.month)
        holds = [s["student_id"] for s in snaps if s["hold_status"] == "ACTIVE"]
        return f"DUES SNAPSHOT {args.month} students={len(snaps)} holds={','.join(holds) if holds else 'NONE'}"

    if cmd == "check-eligibility":
        res = coord.check_change_eligibility(args.student)
        return (
            f"ELIGIBILITY student={res.student_id} allowed={res.allowed} "
            f"dues={fmt_money(res.current_dues)} hold={res.hold_status} reason={res.reason}"
        )

    if cmd == "settle-vacate":
        s = coord.on_permanent_vacate(
            args.student,
            args.date,
            args.notice_days,
            args.damages,
            forfeiture_order=args.forfeiture_order,
            cycle_id=args.cycle_id,
        )
        return (
            f"SETTLEMENT {s['settlement_id']} student={s['student_id']} date={s['vacate_date']} "
            f"deposit={s['deposit']} forfeiture={s['forfeiture']} dues={s['dues']} "
            f"recovered={s.get('recovered_amount', '0.00')} damages={s['damages']} "
            f"refund={s['refund']} status={s['status']}"
        )

    if cmd == "report":
        rtype = args.type
        if rtype == "occupancy":
            return reports.occupancy_report(hostel_id=args.hostel, as_of=args.date)
        if rtype == "allotment":
            return reports.allotment_report(hostel_id=args.hostel)
        if rtype == "bills":
            return reports.monthly_bills_report(month=args.month, student_id=args.student)
        if rtype == "dues":
            return reports.dues_report(as_of=args.date, hold_only=args.hold_only)
        if rtype == "settlements":
            return reports.settlements_report(as_of=args.date, status=args.status)

    raise PS070Error(f"Unsupported command: {cmd}")


def _run_file(
    path_str: str,
    coord: IntegrationCoordinator,
    reports: ReportService,
    *,
    stop_on_error: bool,
) -> int:
    path = Path(path_str)
    if not path.exists():
        print(f"ERROR: Command file not found: {path}", file=sys.stderr)
        return 1
    parser = build_parser()
    errors = 0
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line)
            if not tokens:
                continue
            sub_args = parser.parse_args(tokens)
            if sub_args.command == "run-file":
                raise PS070Error("Nested run-file commands are not allowed.")
            output = _dispatch(sub_args, coord, reports)
            print(output)
        except (PS070Error, SystemExit, ValueError) as exc:
            errors += 1
            msg = f"Invalid command syntax" if isinstance(exc, SystemExit) else str(exc)
            print(f"ERROR [line {lineno}]: {msg}", file=sys.stderr)
            if stop_on_error:
                return 1
    return 1 if errors else 0


def main(argv: Sequence[str] | None = None, *, coordinator: IntegrationCoordinator | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    coord = coordinator if coordinator is not None else IntegrationCoordinator(args.data_dir)
    reports = ReportService(coord.store, allotment_room_provider=coord.allotment_room)

    if args.command == "run-file":
        return _run_file(args.path, coord, reports, stop_on_error=not args.continue_on_error)

    try:
        print(_dispatch(args, coord, reports))
        return 0
    except PS070Error as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
