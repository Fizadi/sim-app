# app/core/tz.py
"""Tenant timezone helpers (IANA names via the standard library zoneinfo)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = 'Asia/Tehran'


def is_valid_timezone(tz_name):
    if not tz_name:
        return False
    try:
        ZoneInfo(str(tz_name).strip())
        return True
    except Exception:
        return False


def safe_zoneinfo(tz_name=None):
    """Return a ZoneInfo, falling back to Asia/Tehran for unknown names."""
    candidate = str(tz_name).strip() if tz_name else ''
    if candidate:
        try:
            return ZoneInfo(candidate)
        except Exception:
            pass
    return ZoneInfo(DEFAULT_TIMEZONE)


def normalize_timezone(tz_name):
    """Return a validated IANA name, or the default Asia/Tehran."""
    candidate = str(tz_name).strip() if tz_name else ''
    if candidate and is_valid_timezone(candidate):
        return candidate
    return DEFAULT_TIMEZONE


def get_tenant_timezone(tenant_id):
    """Return the tenant's IANA timezone, defaulting to ``Asia/Tehran``.

    The lookup tolerates missing tables/columns (older schemas or unit-test
    SQLite databases) and unknown/invalid timezone names.
    """
    try:
        tid = int(tenant_id)
    except (TypeError, ValueError):
        return DEFAULT_TIMEZONE
    try:
        from flask import current_app
        from sqlalchemy import text

        engine = current_app.extensions['sqlalchemy'].engine
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT TimeZoneIANA FROM t_Tenants "
                    "WHERE TenantID = :tid"
                ),
                {'tid': tid},
            ).first()
        if row is not None and row[0]:
            candidate = str(row[0]).strip()
            if candidate and is_valid_timezone(candidate):
                return candidate
    except Exception as exc:
        logger.debug(
            "Could not resolve timezone for tenant %s: %s", tenant_id, exc
        )
    return DEFAULT_TIMEZONE


def timezone_label(tz_name=None):
    """Human-readable label such as ``Asia/Tehran (+03:30)``."""
    name = normalize_timezone(tz_name)
    try:
        zone = ZoneInfo(name)
        offset = datetime.now(timezone.utc).astimezone(zone).strftime('%z')
        if len(offset) == 5:
            offset = offset[:3] + ':' + offset[3:]
        return f"{name} ({offset})" if offset else name
    except Exception:
        return name
