"""Atomic JSON storage and Decimal/date parsing helpers (DEC-002, DEC-008, FIN-BR-12)."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from app.exceptions import InvalidAmountError, StorageCorruptionError, ValidationError

TWO_PLACES = Decimal("0.01")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# Member 3's 6 JSON storage files (SDD Section 4)
DEPOSITS_FILE = "deposits.json"
BILLS_FILE = "bills.json"
PAYMENTS_FILE = "payments.json"
PENALTIES_FILE = "penalties.json"
DUES_FILE = "dues.json"
SETTLEMENTS_FILE = "settlements.json"

ALL_FINANCE_FILES = (
    DEPOSITS_FILE,
    BILLS_FILE,
    PAYMENTS_FILE,
    PENALTIES_FILE,
    DUES_FILE,
    SETTLEMENTS_FILE,
)


def money(value: Any, *, allow_negative: bool = False, allow_zero: bool = True) -> Decimal:
    """Parse and quantize a monetary value to Decimal('0.01') using ROUND_HALF_UP."""
    if isinstance(value, bool) or value is None:
        raise InvalidAmountError(f"Invalid monetary amount: {value!r}")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise InvalidAmountError(f"Invalid monetary amount: {value!r}") from exc
    if not dec.is_finite():
        raise InvalidAmountError(f"Non-finite monetary amount: {value!r}")
    quantized = dec.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    if not allow_negative and quantized < Decimal("0.00"):
        raise InvalidAmountError(f"Amount cannot be negative: {quantized}")
    if not allow_zero and quantized == Decimal("0.00"):
        raise InvalidAmountError("Amount must be greater than zero.")
    return quantized


def fmt_money(value: Decimal) -> str:
    """Serialize Decimal currency to a fixed 2-decimal string."""
    return f"{money(value, allow_negative=True):.2f}"


def parse_date(value: str | date) -> date:
    """Parse ISO YYYY-MM-DD date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValidationError(f"Invalid date: {value!r}")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValidationError(f"Invalid date (expected YYYY-MM-DD): {value!r}") from exc


def parse_datetime(value: str | datetime) -> datetime:
    """Parse ISO-8601 date or datetime into a naive local datetime for comparison."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        s = value.strip()
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValidationError(f"Invalid ISO datetime: {value!r}") from exc
    else:
        raise ValidationError(f"Invalid ISO datetime: {value!r}")
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def validate_month(month: str) -> str:
    """Validate YYYY-MM billing month string."""
    if not isinstance(month, str) or not MONTH_RE.match(month.strip()):
        raise ValidationError(f"Invalid billing month (expected YYYY-MM): {month!r}")
    return month.strip()


def month_diff(older: str, newer: str) -> int:
    """Return signed month delta (newer - older)."""
    y1, m1 = map(int, validate_month(older).split("-"))
    y2, m2 = map(int, validate_month(newer).split("-"))
    return (y2 - y1) * 12 + (m2 - m1)


def next_month_due_date(month: str) -> str:
    """Return the 10th of the month following `month` (PS-070 BR-10)."""
    y, m = map(int, validate_month(month).split("-"))
    if m == 12:
        return f"{y + 1:04d}-01-10"
    return f"{y:04d}-{m + 1:02d}-10"


def require_non_empty(value: str, field_name: str) -> str:
    """Validate a required identifier or text field."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field_name} must be a non-empty string.")
    return value.strip()


class JsonStore:
    """Atomic JSON list-based store for Member 3's owned data files."""

    def __init__(self, data_dir: str | Path = "data") -> None:
        self.data_dir = Path(data_dir)

    def path_for(self, filename: str) -> Path:
        return self.data_dir / filename

    def load(self, filename: str) -> list[dict[str, Any]]:
        """Read a JSON array file; return [] if the file does not exist yet."""
        path = self.path_for(filename)
        if not path.exists():
            return []
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StorageCorruptionError(f"Cannot read {path}: {exc}") from exc
        if not raw.strip():
            raise StorageCorruptionError(f"Malformed JSON file (empty): {path}")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StorageCorruptionError(f"Malformed JSON in {path}: {exc}") from exc
        if not isinstance(data, list):
            raise StorageCorruptionError(f"Expected JSON array in {path}, got {type(data).__name__}.")
        return data

    def save(self, filename: str, records: list[dict[str, Any]]) -> None:
        """Atomically persist records via temp file + os.replace."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.path_for(filename)
        fd, tmp_path = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(records, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
        except OSError as exc:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise StorageCorruptionError(f"Failed atomic write to {path}: {exc}") from exc
