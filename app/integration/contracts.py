"""Proposed typed contracts between Member 3, Nevita, and Prajwal (DEC-007, DEC-010).

All teammate-facing Protocols below are PROPOSED pending sign-off from Nevita and Prajwal.
Member 3 does not implement or directly access teammates' internal JSON files.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable


# --- Data Transfer Objects (DTOs) ---


@dataclass(frozen=True)
class RoomPricing:
    """Returned by Nevita's Hostel/Room module for get_room_pricing()."""

    room_id: str
    base_rent: Decimal
    is_ac: bool
    room_type: str = ""
    hostel_id: str = ""


@dataclass(frozen=True)
class MessSummary:
    """Returned by Nevita's Mess module for get_mess_summary().

    All four monetary fields are required; missing data must raise MissingMessDataError.
    """

    student_id: str
    month: str
    mess_fee: Decimal
    rebate: Decimal
    guest: Decimal
    extras: Decimal
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class DepositExpiredEvent:
    """Emitted by Finance to Prajwal when a deposit passes Day 7 23:59:59 (FIN-BR-03).

    Member 3 does NOT release the physical bed; Prajwal's module consumes this event.
    """

    deposit_id: str
    student_id: str
    room_id: str
    deadline: str
    detected_at: str


@dataclass(frozen=True)
class ChangeEligibility:
    """Returned by Finance to Prajwal for check_change_eligibility()."""

    student_id: str
    allowed: bool
    reason: str
    current_dues: Decimal
    hold_status: str


@dataclass(frozen=True)
class OccupancySummary:
    """Returned by Nevita/Prajwal for Occupancy Report."""

    hostel_id: str
    total_beds: int
    occupied_beds: int
    vacant_beds: int
    reserved_beds: int


@dataclass(frozen=True)
class AllotmentEntry:
    """Returned by Prajwal for Allotment Report."""

    student_id: str
    hostel_id: str
    room_id: str
    room_type: str
    flags: tuple[str, ...] = ()


# --- Proposed Teammate Protocols (Pending Sign-off) ---


@runtime_checkable
class HostelMessProvider(Protocol):
    """Proposed interface owned by Nevita Sharon Y (Hostel/Student + Mess Management)."""

    def get_room_pricing(self, room_id: str) -> RoomPricing:
        """Return base rent and AC flag for a room. Raise RoomNotFoundError if missing."""
        ...

    def get_mess_summary(self, student_id: str, month: str) -> MessSummary:
        """Return monthly mess charges. Raise MissingMessDataError if unavailable."""
        ...

    def list_hostel_ids(self) -> list[str]:
        """Return registered hostel IDs for reporting."""
        ...


@runtime_checkable
class AllotmentRoomProvider(Protocol):
    """Proposed interface owned by Prajwal S Hangaragi (Allotment Engine + Room Ops)."""

    def get_occupancy(self, hostel_id: str | None = None, as_of: str | None = None) -> list[OccupancySummary]:
        """Return occupancy totals per hostel."""
        ...

    def list_allotments(self, hostel_id: str | None = None) -> list[AllotmentEntry]:
        """Return current allotment entries."""
        ...

    def on_deposit_expired(self, event: DepositExpiredEvent) -> None:
        """Handle bed release / waitlist promotion when a deposit expires."""
        ...
