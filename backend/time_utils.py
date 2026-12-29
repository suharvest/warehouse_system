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
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Optional, Tuple, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_TZ_NAME_LEN = 128


def _utc_tz() -> tzinfo:
    """Return UTC timezone safely without failing at import if tzdata is absent."""
    try:
        return ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
        return timezone.utc


def parse_iana_timezone(raw: Optional[str]) -> ZoneInfo:
    """Strictly validate and parse an IANA timezone name; raises ``ValueError``."""
    if not raw or not isinstance(raw, str):
        raise ValueError("时区名不能为空")
    name = raw.strip().lstrip(":")
    if not name or len(name) > _MAX_TZ_NAME_LEN:
        raise ValueError(f"无效的 IANA 时区名: {raw!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError, OSError) as exc:
        raise ValueError(f"无效的 IANA 时区名: {raw!r}") from exc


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
            try:
                return value.astimezone(timezone.utc).replace(tzinfo=None)
            except OverflowError:
                return None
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
        try:
            return dt.astimezone(timezone.utc).replace(tzinfo=None)
        except OverflowError:
            return None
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
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}Z"
    )


def format_utc_iso_precise(value: Union[datetime, str, None]) -> Optional[str]:
    """Serialize a UTC timestamp preserving subsecond microseconds when non-zero."""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return ""
    dt = parse_utc_naive(value)
    if dt is None:
        return str(value)
    base = (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
    )
    if dt.microsecond:
        return f"{base}.{dt.microsecond:06d}Z"
    return f"{base}Z"


def resolve_timezone(
    tz_name: Optional[str] = None,
    *fallback_names: Optional[str],
) -> tzinfo:
    """Resolve an IANA ``ZoneInfo`` safely without ever raising on bad input.

    Resolution priority:
    1. Explicit ``tz_name`` (e.g. request query ``tz``)
    2. Optional ``fallback_names`` (e.g. ``X-Timezone`` header)
    3. ``APP_TIMEZONE`` environment variable
    4. ``TZ`` environment variable
    5. ``ZoneInfo("UTC")`` (falling back to ``datetime.timezone.utc``)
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
        if not name or len(name) > _MAX_TZ_NAME_LEN:
            continue
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
            continue
    return _utc_tz()


def is_date_only_str(value: Optional[str]) -> bool:
    """Return True if ``value`` is a strict ``YYYY-MM-DD`` calendar date string."""
    return bool(value and _DATE_ONLY_RE.match(value.strip()))


def local_day_utc_range(date_str: str, tz: tzinfo) -> Tuple[datetime, datetime]:
    """Convert a calendar day ``YYYY-MM-DD`` in ``tz`` to ``[start_utc, end_utc)``.

    Both endpoints are naive UTC ``datetime`` objects. Using ``next_day`` at
    local 00:00:00 (rather than adding 24h) handles DST transitions accurately.
    Raises ``ValueError`` for invalid calendar dates or dates near ``date.min``/``date.max``
    whose UTC conversion would overflow ``datetime``.
    """
    d = date.fromisoformat(date_str.strip())
    try:
        next_d = d + timedelta(days=1)
        start_local = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
        end_local = datetime(next_d.year, next_d.month, next_d.day, 0, 0, 0, tzinfo=tz)
        start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
        end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    except OverflowError as exc:
        raise ValueError(f"日期超出支持范围: {date_str}") from exc
    return start_utc, end_utc


def local_today_date(tz: tzinfo) -> date:
    """Return today's calendar ``date`` in ``tz``."""
    return datetime.now(timezone.utc).astimezone(tz).date()


def local_today_str(tz: tzinfo, fmt: str = "%Y-%m-%d") -> str:
    """Format current timestamp in ``tz`` (e.g. ``%Y-%m-%d``, ``%Y%m%d``)."""
    return datetime.now(timezone.utc).astimezone(tz).strftime(fmt)


def format_in_tz(
    value: Union[datetime, str, None],
    tz: tzinfo,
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
    try:
        return dt.replace(tzinfo=timezone.utc).astimezone(tz).strftime(fmt)
    except OverflowError:
        return dt.strftime(fmt)


def utc_naive_to_db_str(
    dt: datetime,
    include_microseconds: bool = False,
    always_microseconds: bool = False,
) -> str:
    """Format a naive UTC ``datetime`` with guaranteed 4-digit year for TEXT cols."""
    base = (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d} "
        f"{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
    )
    if always_microseconds or (include_microseconds and dt.microsecond):
        return f"{base}.{dt.microsecond:06d}"
    return base


def convert_to_utc_naive(
    value: Union[datetime, str, None],
    source_tz: Optional[tzinfo] = None,
) -> Optional[datetime]:
    """Parse ``value`` and normalize to naive UTC ``datetime``.

    - Aware timestamps (with ``Z`` or numeric offset) are always converted directly
      to UTC without applying ``source_tz`` (never double-shifted).
    - Naive timestamps are interpreted in ``source_tz`` when provided, or treated
      as already UTC when ``source_tz`` is ``None``.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    try:
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).replace(tzinfo=None)
        if source_tz is not None:
            return dt.replace(tzinfo=source_tz).astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except OverflowError:
        return None


def sqlite_ts_expr(column, dialect_name: Optional[str] = None):
    """Return a dialect-safe column expression for timestamp comparisons and ordering.

    On SQLite, legacy or imported rows may mix ``YYYY-MM-DD HH:MM:SS`` (19 chars),
    ``YYYY-MM-DD HH:MM:SS.ffffff`` (26 chars), variable-width fractional seconds
    (``.900``), and ISO ``T...Z`` strings. Normalizing to uniform 26-char
    ``YYYY-MM-DD HH:MM:SS.ffffff`` makes lexical ``>=``, ``<``, ``<=`` and
    ``ORDER BY`` exact across all representations while leaving MySQL
    ``DATETIME`` columns untouched for native index usage.
    """
    if dialect_name == "sqlite":
        from sqlalchemy import case as _sa_case, func as _sa_func

        normalized = _sa_func.rtrim(_sa_func.replace(column, "T", " "), "Z")
        return _sa_case(
            (
                _sa_func.instr(normalized, ".") > 0,
                _sa_func.substr(normalized.op("||")("000000"), 1, 26),
            ),
            else_=normalized.op("||")(".000000"),
        )
    return column


def datetime_bound(dt: datetime, dialect_name: Optional[str] = None):
    """Return a dialect-safe bound value paired with ``sqlite_ts_expr``.

    On SQLite, returns uniform 26-char ``YYYY-MM-DD HH:MM:SS.ffffff`` matching
    ``sqlite_ts_expr``; on MySQL, keeps native ``datetime`` binds.
    """
    if dialect_name == "sqlite":
        return utc_naive_to_db_str(dt, always_microseconds=True)
    return dt
