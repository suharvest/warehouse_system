"""Unified UTC storage and request-timezone boundary helpers.

Design contract:
- All database timestamps are stored as UTC (naive ``datetime`` for SQLAlchemy
  ``DateTime`` columns, matching SQLite ``CURRENT_TIMESTAMP`` and MySQL
  ``DATETIME``; ``YYYY-MM-DD HH:MM:SS`` or ISO-UTC strings for ``TEXT`` columns).
- All JSON API timestamps are serialized as RFC 3339 / ISO 8601 UTC with a
  trailing ``Z`` (``YYYY-MM-DDTHH:MM:SSZ``).
- Natural-day filters, "today/yesterday/last 7 days" aggregations, Excel export
  cells/filenames, and batch-number date prefixes convert using the resolved
  IANA business timezone:
      request ``tz`` query -> ``X-Timezone`` header -> ``APP_TIMEZONE`` env
      -> ``TZ`` env -> ``UTC``.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UTC = ZoneInfo("UTC")


def utc_now() -> datetime:
    """Return current UTC time as a naive ``datetime``.

    Naive UTC matches SQLite ``CURRENT_TIMESTAMP`` and SQLAlchemy/MySQL
    ``DateTime`` columns without timezone info, avoiding naive/aware
    comparison ``TypeError``.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_utc_naive(value: Union[datetime, str, None]) -> Optional[datetime]:
    """Parse a ``datetime`` or timestamp string into a naive UTC ``datetime``.

    - Aware ``datetime`` / ISO strings with offset or ``Z`` are converted to UTC
      and stripped of ``tzinfo``.
    - Naive ``datetime`` / bare DB strings (``YYYY-MM-DD HH:MM:SS[.ffffff]`` or
      ``YYYY-MM-DDTHH:MM:SS[.ffffff]``) are treated as UTC.
    - Returns ``None`` for ``None``, empty strings, or unparseable values.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def format_utc_iso(value: Union[datetime, str, None]) -> Optional[str]:
    """Serialize a UTC timestamp to ``YYYY-MM-DDTHH:MM:SSZ``.

    - ``None`` passes through as ``None``; empty string passes through as ``""``.
    - Aware inputs are converted to UTC first.
    - Unparseable non-empty strings pass through unchanged rather than raising.
    """
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return ""
    dt = parse_utc_naive(value)
    if dt is None:
        return str(value)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_timezone(
    tz_name: Optional[str] = None,
    *fallback_names: Optional[str],
) -> ZoneInfo:
    """Resolve an IANA ``ZoneInfo`` safely without ever raising on bad input.

    Resolution priority:
    1. Explicit ``tz_name`` (e.g. request query ``tz``)
    2. Optional ``fallback_names`` (e.g. ``X-Timezone`` header)
    3. ``APP_TIMEZONE`` environment variable
    4. ``TZ`` environment variable
    5. ``ZoneInfo("UTC")``
    """
    candidates = [
        tz_name,
        *fallback_names,
        os.environ.get("APP_TIMEZONE"),
        os.environ.get("TZ"),
    ]
    for raw in candidates:
        if not raw or not isinstance(raw, str):
            continue
        name = raw.strip().lstrip(":")
        if not name:
            continue
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            continue
    return _UTC


def is_date_only_str(value: Optional[str]) -> bool:
    """Return True if ``value`` is a strict ``YYYY-MM-DD`` calendar date string."""
    return bool(value and _DATE_ONLY_RE.match(value.strip()))


def local_day_utc_range(date_str: str, tz: ZoneInfo) -> Tuple[datetime, datetime]:
    """Convert a calendar day ``YYYY-MM-DD`` in ``tz`` to ``[start_utc, end_utc)``.

    Both endpoints are naive UTC ``datetime`` objects. Using ``next_day`` at
    local 00:00:00 (rather than adding 24h) handles DST transitions accurately.
    """
    d = date.fromisoformat(date_str.strip())
    next_d = d + timedelta(days=1)
    start_local = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    end_local = datetime(next_d.year, next_d.month, next_d.day, 0, 0, 0, tzinfo=tz)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


def local_today_date(tz: ZoneInfo) -> date:
    """Return today's calendar ``date`` in ``tz``."""
    return datetime.now(timezone.utc).astimezone(tz).date()


def local_today_str(tz: ZoneInfo, fmt: str = "%Y-%m-%d") -> str:
    """Format current timestamp in ``tz`` (e.g. ``%Y-%m-%d``, ``%Y%m%d``)."""
    return datetime.now(timezone.utc).astimezone(tz).strftime(fmt)


def format_in_tz(
    value: Union[datetime, str, None],
    tz: ZoneInfo,
    fmt: str = "%Y-%m-%d %H:%M:%S",
) -> str:
    """Format a UTC ``datetime`` or timestamp string in ``tz``."""
    if value is None:
        return ""
    if isinstance(value, str) and not value.strip():
        return ""
    dt = parse_utc_naive(value)
    if dt is None:
        return str(value)
    return dt.replace(tzinfo=timezone.utc).astimezone(tz).strftime(fmt)


def utc_naive_to_db_str(dt: datetime) -> str:
    """Format a naive UTC ``datetime`` as ``YYYY-MM-DD HH:MM:SS`` for TEXT cols."""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def datetime_bound(dt: datetime, dialect_name: Optional[str] = None):
    """Return a dialect-safe bound value for comparing against ``DateTime`` cols.

    SQLAlchemy's SQLite ``DateTime`` processor formats a naive ``datetime`` with
    ``.000000`` microseconds (26 chars), which mis-compares lexicographically
    against 19-char ``CURRENT_TIMESTAMP`` strings at exact midnight boundaries
    (``'2026-12-28 16:00:00' < '2026-12-28 16:00:00.000000'``). Passing the
    19-char UTC string on SQLite matches both 19-char and 26-char rows cleanly
    at every boundary while keeping native ``datetime`` binds on MySQL.
    """
    if dialect_name == "sqlite":
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return dt
