"""Typed domain exceptions for Finance, Settlement, Integration, and Storage."""


class PS070Error(Exception):
    """Base exception for all application errors."""


class ValidationError(PS070Error):
    """Raised when input format or domain constraints are invalid."""


class InvalidAmountError(ValidationError):
    """Raised for negative, zero (where disallowed), NaN, or mismatched amounts."""


class RecordNotFoundError(PS070Error):
    """Raised when a requested local record does not exist."""


class RoomNotFoundError(RecordNotFoundError):
    """Raised when Nevita's module cannot locate a room."""


class StudentNotFoundError(RecordNotFoundError):
    """Raised when a student is not found."""


class MissingMessDataError(ValidationError):
    """Raised when required mess summary fields are missing or None."""


class DuplicateRecordError(PS070Error):
    """Base exception for idempotency / duplicate transaction violations."""


class DuplicateDepositError(DuplicateRecordError):
    """Raised when an active (PENDING or PAID) deposit already exists for a student."""


class DuplicateBillError(DuplicateRecordError):
    """Raised when a bill already exists for the same (student_id, month)."""


class DuplicatePaymentError(DuplicateRecordError):
    """Raised when a duplicate payment or double-reversal is attempted."""


class DuplicatePenaltyError(DuplicateRecordError):
    """Raised when a penalty is already assessed for the same (bill_id, assessed_date)."""


class AlreadySettledError(DuplicateRecordError):
    """Raised when permanent vacating settlement already exists for a student."""


class ProviderUnavailableError(PS070Error):
    """Raised when a teammate module contract provider is not wired."""


class StorageCorruptionError(PS070Error):
    """Raised when a JSON storage file is malformed or unreadable."""
