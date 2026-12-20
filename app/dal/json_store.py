"""Atomic JSON storage and Decimal/date parsing helpers (DEC-002, DEC-008, FIN-BR-12)."""

from __future__ import annotations

import calendar
import contextlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from app.exceptions import InvalidAmountError, StorageCorruptionError, ValidationError

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover
    import fcntl

_LOCK_REGISTRY_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCK_DEPTH: dict[tuple[int, Path], int] = {}
LOCK_FILE = ".ps070.lock"
LOCK_TIMEOUT_SECONDS = 5.0


def _try_acquire_os_lock(fd: int) -> bool:
    """Attempt a non-blocking OS-level exclusive lock on fd.

    OS-level locks are released automatically by the kernel if a process crashes
    or is forcibly terminated, preventing permanent stale locks without deleting
    the lockfile (which avoids inode-unlink races across processes).
    """
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:  # pragma: no cover
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:  # pragma: no cover
        return False


def _release_os_lock(fd: int) -> None:
    """Release an OS-level lock previously acquired on fd."""
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:  # pragma: no cover
        fcntl.flock(fd, fcntl.LOCK_UN)


def _get_path_lock(resolved_dir: Path) -> threading.RLock:
    with _LOCK_REGISTRY_GUARD:
        lock = _PATH_LOCKS.get(resolved_dir)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[resolved_dir] = lock
        return lock

TWO_PLACES = Decimal("0.01")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
# Consistent internal timezone policy (India Standard Time, UTC+05:30; fixed offset avoids tzdata dependency).
INTERNAL_TIMEZONE = timezone(timedelta(hours=5, minutes=30), name="IST")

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


def now_iso() -> str:
    """Return current timestamp in INTERNAL_TIMEZONE formatted as ISO-8601 seconds."""
    return datetime.now(INTERNAL_TIMEZONE).isoformat(timespec="seconds")


def today_ist() -> date:
    """Return the current calendar date in INTERNAL_TIMEZONE (IST)."""
    return datetime.now(INTERNAL_TIMEZONE).date()


def parse_date(value: str | date) -> date:
    """Parse ISO YYYY-MM-DD date; normalize aware datetimes to INTERNAL_TIMEZONE first."""
    if isinstance(value, datetime):
        return parse_datetime(value).date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValidationError(f"Invalid date: {value!r}")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValidationError(f"Invalid date (expected YYYY-MM-DD): {value!r}") from exc


def parse_datetime(value: str | datetime) -> datetime:
    """Parse ISO-8601 date or datetime into a timezone-aware INTERNAL_TIMEZONE datetime.

    Timezone-aware inputs are converted to INTERNAL_TIMEZONE rather than having their
    offset discarded. Naive inputs (including legacy records) are interpreted as
    INTERNAL_TIMEZONE.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValidationError(f"Invalid ISO datetime: {value!r}")
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError as exc:
            raise ValidationError(f"Invalid ISO datetime: {value!r}") from exc
    else:
        raise ValidationError(f"Invalid ISO datetime: {value!r}")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=INTERNAL_TIMEZONE)
    return dt.astimezone(INTERNAL_TIMEZONE)


def format_datetime(value: str | datetime) -> str:
    """Normalize a date/datetime to INTERNAL_TIMEZONE ISO-8601 string (seconds precision)."""
    return parse_datetime(value).isoformat(timespec="seconds")


def parse_event_date(value: str | date | datetime) -> date:
    """Parse a date or ISO datetime into its calendar date in INTERNAL_TIMEZONE."""
    if isinstance(value, datetime):
        return parse_datetime(value).date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValidationError(f"Invalid date/datetime: {value!r}")
    s = value.strip()
    if "T" in s or "t" in s or " " in s:
        return parse_datetime(s).date()
    return parse_date(s)


def month_end_date(month: str) -> date:
    """Return the last calendar day of a YYYY-MM billing month."""
    y, m = map(int, validate_month(month).split("-"))
    return date(y, m, calendar.monthrange(y, m)[1])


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


def require_bool(value: Any, field_name: str = "is_ac") -> bool:
    """Strictly require an actual bool (True or False); reject strings and integers."""
    if type(value) is not bool:
        raise ValidationError(f"{field_name} must be a boolean (True or False), got {value!r}.")
    return value


class JsonStore:
    """Atomic JSON list-based store for Member 3's owned data files."""

    def __init__(self, data_dir: str | Path = "data") -> None:
        self.data_dir = Path(data_dir)

    def path_for(self, filename: str) -> Path:
        return self.data_dir / filename

    @contextlib.contextmanager
    def transaction(self, *, timeout_seconds: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Serialize read-modify-write operations across threads and processes.

        Uses a per-directory re-entrant thread lock plus an OS-level advisory file
        lock (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX). Because the OS
        releases advisory locks automatically when a process exits or crashes, a
        leftover `.ps070.lock` file never permanently blocks subsequent runs.
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        resolved = self.data_dir.resolve()
        thread_key = (threading.get_ident(), resolved)
        path_lock = _get_path_lock(resolved)

        with path_lock:
            depth = _THREAD_LOCK_DEPTH.get(thread_key, 0)
            if depth > 0:
                _THREAD_LOCK_DEPTH[thread_key] = depth + 1
                try:
                    yield
                finally:
                    _THREAD_LOCK_DEPTH[thread_key] = depth
                return

            lock_path = self.data_dir / LOCK_FILE
            deadline = time.monotonic() + timeout_seconds
            fd: int | None = None
            locked = False
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
            except OSError as exc:
                raise StorageCorruptionError(f"Failed opening storage lock {lock_path}: {exc}") from exc

            try:
                while True:
                    if _try_acquire_os_lock(fd):
                        locked = True
                        break
                    if time.monotonic() >= deadline:
                        raise StorageCorruptionError(
                            f"Timed out waiting for storage lock {lock_path}."
                        )
                    time.sleep(0.01)

                # Store owning PID for diagnostics only; lock ownership is enforced by the OS kernel.
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                except OSError:
                    pass

                _THREAD_LOCK_DEPTH[thread_key] = 1
                yield
            finally:
                _THREAD_LOCK_DEPTH.pop(thread_key, None)
                if locked:
                    try:
                        _release_os_lock(fd)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass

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
        self.save_many({filename: records})

    def save_many(self, updates: dict[str, list[dict[str, Any]]]) -> None:
        """Persist multiple JSON files with staging and best-effort rollback on failure.

        All payloads are serialized to fsync'd temp files before any target file is
        replaced. If replacing any file fails, already-replaced files are restored
        to their prior bytes (or removed if newly created). Note: this prevents
        partial in-process failures, not hard OS/power-loss crashes across files.
        """
        if not updates:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        originals: dict[str, bytes | None] = {}
        staged: dict[str, str] = {}
        try:
            for filename, records in updates.items():
                path = self.path_for(filename)
                if path.exists():
                    originals[filename] = path.read_bytes()
                else:
                    originals[filename] = None
                payload = json.dumps(records, indent=2, ensure_ascii=False)
                fd, tmp_path = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(self.data_dir))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(payload)
                        fh.flush()
                        os.fsync(fh.fileno())
                except Exception:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                    raise
                staged[filename] = tmp_path
        except (OSError, TypeError, ValueError) as exc:
            for tmp_path in staged.values():
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            raise StorageCorruptionError(f"Failed staging atomic write for {list(updates)}: {exc}") from exc

        replaced: list[str] = []
        try:
            for filename, tmp_path in staged.items():
                os.replace(tmp_path, self.path_for(filename))
                replaced.append(filename)
        except OSError as exc:
            rollback_errors: list[str] = []
            for filename in reversed(replaced):
                target = self.path_for(filename)
                orig_bytes = originals[filename]
                try:
                    if orig_bytes is None:
                        if target.exists():
                            target.unlink()
                    else:
                        rb_tmp: str | None = None
                        try:
                            fd, rb_tmp = tempfile.mkstemp(
                                prefix=f".{filename}.rb.", suffix=".tmp", dir=str(self.data_dir)
                            )
                            with os.fdopen(fd, "wb") as fh:
                                fh.write(orig_bytes)
                                fh.flush()
                                os.fsync(fh.fileno())
                            os.replace(rb_tmp, target)
                            rb_tmp = None
                        finally:
                            if rb_tmp and os.path.exists(rb_tmp):
                                try:
                                    os.unlink(rb_tmp)
                                except OSError:
                                    pass
                except OSError as rb_exc:
                    rollback_errors.append(f"{filename}: {rb_exc}")
            for filename in staged:
                if filename not in replaced and os.path.exists(staged[filename]):
                    try:
                        os.unlink(staged[filename])
                    except OSError:
                        pass
            detail = f"Failed atomic multi-file write ({list(updates)}): {exc}"
            if rollback_errors:
                detail += f"; rollback errors: {'; '.join(rollback_errors)}"
            raise StorageCorruptionError(detail) from exc
