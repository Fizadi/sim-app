# app/core/date_helpers.py
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from flask import session, current_app
from sqlalchemy.sql import text

DEFAULT_TIMEZONE = 'Asia/Tehran'


def get_engine():
    return current_app.extensions['sqlalchemy'].engine

def get_current_language():
    return session.get('lang', 'en')

def get_current_calendar():
    return session.get('calendar', 'gregorian')

# ---------- Timezone-aware helpers ----------

def _safe_zoneinfo(tz_name=None):
    try:
        from app.core.tz import safe_zoneinfo
        return safe_zoneinfo(tz_name)
    except Exception:
        candidate = str(tz_name).strip() if tz_name else ''
        if candidate:
            try:
                return ZoneInfo(candidate)
            except Exception:
                pass
        return ZoneInfo(DEFAULT_TIMEZONE)


def _current_tenant_id():
    try:
        from flask import has_request_context
        if has_request_context():
            return session.get('tenant_id', 1)
    except Exception:
        pass
    return 1


def _current_timezone_name(tenant_id=None):
    try:
        from app.core.tz import get_tenant_timezone
        return get_tenant_timezone(
            tenant_id if tenant_id is not None else _current_tenant_id()
        )
    except Exception:
        return DEFAULT_TIMEZONE


def now_utc():
    """Return the current UTC time as a naive datetime.

    Database columns (SQL Server datetime2) store UTC without a tzinfo, so all
    comparisons in the service layer use naive UTC datetimes.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def local_date_key(utc_dt, tz_name):
    """Convert a UTC datetime to the local YYYYMMDD DateKey in *tz_name*."""
    if utc_dt is None:
        return None
    if isinstance(utc_dt, str):
        try:
            value = utc_dt.strip()
            if value.endswith('Z'):
                value = value[:-1] + '+00:00'
            utc_dt = datetime.fromisoformat(value)
        except Exception:
            return None
    if not isinstance(utc_dt, datetime):
        return None
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    else:
        utc_dt = utc_dt.astimezone(timezone.utc)
    zone = _safe_zoneinfo(tz_name)
    local_dt = utc_dt.astimezone(zone)
    return local_dt.year * 10000 + local_dt.month * 100 + local_dt.day


def today_datekey(tz_name=None, tenant_id=None):
    """Return today's DateKey in the tenant's local timezone."""
    if not tz_name:
        tz_name = _current_timezone_name(tenant_id)
    return local_date_key(now_utc(), tz_name)


def datekey_to_datetime_start(date_key):
    """Convert a YYYYMMDD DateKey to a naive datetime at 00:00:00."""
    try:
        date_key = int(date_key)
    except (TypeError, ValueError):
        return None
    year = date_key // 10000
    month = (date_key // 100) % 100
    day = date_key % 100
    try:
        return datetime(year, month, day)
    except ValueError:
        return None


def local_datetime_to_utc_naive(date_key, time_value, tz_name=None):
    """Local date + ``HH:MM`` in *tz_name* converted to naive UTC datetime."""
    base = datekey_to_datetime_start(date_key)
    if base is None:
        return None
    if isinstance(time_value, str):
        parts = [part for part in time_value.strip().split(':') if part != '']
        try:
            hour = int(parts[0]) if len(parts) > 0 else 0
            minute = int(parts[1]) if len(parts) > 1 else 0
            second = int(parts[2]) if len(parts) > 2 else 0
        except (TypeError, ValueError):
            hour, minute, second = 0, 0, 0
    elif isinstance(time_value, datetime):
        hour, minute, second = time_value.hour, time_value.minute, time_value.second
    else:
        hour, minute, second = 0, 0, 0
    local_naive = base.replace(hour=hour, minute=minute, second=second)
    zone = _safe_zoneinfo(tz_name or _current_timezone_name())
    aware = local_naive.replace(tzinfo=zone)
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def compute_scheduled_end_utc(
    date_key, start_time_local, duration_minutes, tz_name=None
):
    """Compute ScheduledEndUtc from local session date/start/duration."""
    try:
        duration_minutes = int(duration_minutes)
    except (TypeError, ValueError):
        duration_minutes = 600
    if duration_minutes <= 0:
        return None
    start_utc = local_datetime_to_utc_naive(
        date_key, start_time_local, tz_name
    )
    if start_utc is None:
        return None
    return start_utc + timedelta(minutes=duration_minutes)


# ---------- DimDate lookup ----------
_dimdate_cache = {}

def clear_dimdate_cache():
    _dimdate_cache.clear()


def get_dimdate_row(date_key):
    if not date_key:
        return None
    try:
        date_key = int(date_key)
    except (ValueError, TypeError):
        return None
    if date_key in _dimdate_cache:
        return _dimdate_cache[date_key]
    try:
        engine = get_engine()
        with engine.connect() as conn:
            row = conn.execute(text(
                "SELECT * FROM DimDate WHERE DateKey = :dk"
            ), {'dk': date_key}).mappings().first()
            result = dict(row) if row else None
            if result is not None:
                _dimdate_cache[date_key] = result
            return result
    except Exception as e:
        print(f"[date_helpers] DimDate lookup failed for {date_key}: {e}")
        return None


def _jalali_from_gregorian(date_key):
    year = date_key // 10000
    month = (date_key // 100) % 100
    day = date_key % 100
    try:
        import jdatetime
        try:
            converted = jdatetime.date.fromgregorian(
                year=year, month=month, day=day
            )
        except Exception:
            converted = jdatetime.date.fromgregorian(
                date=datetime(year, month, day).date()
            )
        return converted.strftime('%Y/%m/%d')
    except Exception:
        return ''


# ---------- Formatting ----------
def format_datekey(date_key, lang=None):
    """Format a DateKey for the given language.

    ``en`` always returns Gregorian ``YYYY-MM-DD``. ``fa`` uses the populated
    Jalali columns in DimDate when available, falling back to jdatetime.
    """
    if not date_key:
        return ''
    try:
        date_key = int(date_key)
    except (ValueError, TypeError):
        return ''
    year = date_key // 10000
    month = (date_key // 100) % 100
    day = date_key % 100
    if month < 1 or month > 12 or day < 1 or day > 31:
        return ''

    language = str(lang or get_current_language() or 'en').strip().lower()
    if language.startswith('fa'):
        row = get_dimdate_row(date_key)
        if row:
            keys_lower = {str(k).lower(): k for k in row.keys()}
            for candidate in ('jalalidatestr', 'jalalidate', 'persianstr'):
                key = keys_lower.get(candidate)
                if key is not None:
                    value = row.get(key)
                    if value is not None and str(value).strip():
                        return str(value).strip()
            jy = row.get(keys_lower.get('jalaliyear')) if 'jalaliyear' in keys_lower else None
            jm = row.get(keys_lower.get('jalalimonth')) if 'jalalimonth' in keys_lower else None
            jd = row.get(keys_lower.get('jalaliday')) if 'jalaliday' in keys_lower else None
            try:
                if jy and int(jy) > 0 and jm and jd:
                    return f"{int(jy):04d}/{int(jm):02d}/{int(jd):02d}"
            except (TypeError, ValueError):
                pass
        jalali = _jalali_from_gregorian(date_key)
        if jalali:
            return jalali
        return f"{year:04d}/{month:02d}/{day:02d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


def format_date(date_key, calendar=None):
    """
    Presentation-only. Gregorian output from the key; Persian from DimDate.
    """
    if not date_key:
        return ''
    try:
        date_key = int(date_key)
    except (ValueError, TypeError):
        return ''

    calendar = calendar or get_current_calendar()

    # Gregorian
    if calendar == 'gregorian':
        y = date_key // 10000
        m = (date_key // 100) % 100
        d = date_key % 100
        return f"{y:04d}-{m:02d}-{d:02d}"

    # Persian — from DimDate
    row = get_dimdate_row(date_key)
    if not row:
        # Graceful fallback
        lang = get_current_language()
        if str(lang).strip().lower().startswith('fa'):
            jalali = _jalali_from_gregorian(date_key)
            if jalali:
                return jalali
        y = date_key // 10000
        m = (date_key // 100) % 100
        d = date_key % 100
        return f"{y:04d}-{m:02d}-{d:02d}"

    # Try pre-formatted column first
    keys_lower = {k.lower(): k for k in row.keys()}
    for candidate in (
        'jalalidatestr', 'persianstr', 'persiandate', 'jalalidate',
        'shamsidate',
    ):
        if candidate in keys_lower:
            val = row[keys_lower[candidate]]
            if val and str(val).strip():
                return str(val).strip()

    # JalaliYear / JalaliMonth / JalaliDay
    jy = row.get(keys_lower.get('jalaliyear')) if 'jalaliyear' in keys_lower else None
    jm = row.get(keys_lower.get('jalalimonth')) if 'jalalimonth' in keys_lower else None
    jd = row.get(keys_lower.get('jalaliday')) if 'jalaliday' in keys_lower else None
    if jy and jm and jd:
        return f"{int(jy):04d}/{int(jm):02d}/{int(jd):02d}"

    # Otherwise build from PersianInt (e.g., 13881022)
    for candidate in ('persianint',):
        if candidate in keys_lower:
            val = row[keys_lower[candidate]]
            if val:
                s = str(int(val))
                return f"{s[:4]}/{s[4:6]}/{s[6:8]}"

    # Or from PersianYearInt / PersianMonthNo / PersianDayInMonth
    py = row.get(keys_lower.get('persianyearint')) if 'persianyearint' in keys_lower else None
    pm = row.get(keys_lower.get('persianmonthno')) if 'persianmonthno' in keys_lower else None
    pd = row.get(keys_lower.get('persiandayinmonth')) if 'persiandayinmonth' in keys_lower else None
    if py and pm and pd:
        return f"{int(py):04d}/{int(pm):02d}/{int(pd):02d}"

    # Last resort
    return f"{date_key // 10000:04d}-{(date_key // 100) % 100:02d}-{date_key % 100:02d}"


def display_date(date_key):
    """Template helper: {{ display_date(date_key) }}"""
    return format_date(date_key)

def date_to_key(date_str):
    if not date_str:
        return None
    return int(str(date_str).replace('-', '').replace('/', ''))
