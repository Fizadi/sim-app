# app/services/game_service.py
"""Service layer for Beer Game sessions, teams, decisions and scoring.

All database access goes through the shared SQLAlchemy session from
``app.core.database``. Every query is tenant-scoped with the contract::

    WHERE (TenantID = :tenant_id OR :tenant_id = 0)

Child rows inherit their parent row's ``TenantID``. IDs are string UUIDs
created with :func:`uuid.uuid4`.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from statistics import pvariance

from sqlalchemy import text

from app.core.date_helpers import (
    compute_scheduled_end_utc,
    datekey_to_datetime_start,
    local_date_key,
    local_datetime_to_utc_naive,
    now_utc,
    today_datekey,
)
from app.core.tz import (
    get_tenant_timezone,
    normalize_timezone,
    timezone_label,
)
from app.modules.beer_game import engine

logger = logging.getLogger(__name__)

DEFAULT_TENANT_ID = 1
SUPER_ADMIN_TENANT_ID = 0

# In-memory fallback for minimal schemas without t_GameSessions.ConfigJson.
_SESSION_CONFIG_FALLBACK = {}


# ---------------------------------------------------------------------------
# Small row / JSON / tenant helpers
# ---------------------------------------------------------------------------

def _row_to_dict(row):
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    mapping = getattr(row, '_mapping', None)
    if mapping is not None:
        return dict(mapping)
    if hasattr(row, 'keys'):
        try:
            return {key: row[key] for key in row.keys()}
        except Exception:
            return None
    return None


def _field(data, *names, default=None):
    """Case-insensitive lookup for the first present non-None alias."""
    if not data:
        return default
    lowered = {str(key).lower(): value for key, value in data.items()}
    for name in names:
        key = str(name).lower()
        if key in lowered and lowered[key] is not None:
            return lowered[key]
    return default


def _parse_json(value, default=None):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _dumps(value):
    return json.dumps(value, ensure_ascii=False)


def _coerce_utc_datetime(value):
    """Normalize DB datetime/ISO strings to naive UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            if raw.endswith('Z'):
                raw = raw[:-1] + '+00:00'
            dt = datetime.fromisoformat(raw)
        except ValueError:
            for fmt in (
                '%Y-%m-%d %H:%M:%S.%f',
                '%Y-%m-%d %H:%M:%S',
                '%Y-%m-%dT%H:%M:%S.%f',
                '%Y-%m-%dT%H:%M:%S',
                '%Y%m%d',
            ):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _datetime_to_iso_utc(value):
    dt = _coerce_utc_datetime(value)
    if dt is None:
        return None
    return dt.isoformat() + 'Z'


def _to_int(value, default=None):
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _parse_time_value(value, default=(9, 0)):
    """Return ``(hour, minute, normalized_hhmm)`` for a local start time."""
    if value is None or str(value).strip() == '':
        hour, minute = default
        return hour, minute, f'{hour:02d}:{minute:02d}'
    if isinstance(value, time):
        return value.hour, value.minute, f'{value.hour:02d}:{value.minute:02d}'
    if isinstance(value, datetime):
        return value.hour, value.minute, f'{value.hour:02d}:{value.minute:02d}'
    raw = str(value).strip()
    parts = raw.split(':')
    if len(parts) < 2 or len(parts) > 3:
        raise ValueError('invalid_start_time')
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
    except (TypeError, ValueError):
        raise ValueError('invalid_start_time')
    if hour < 0 or hour > 23 or minute < 0 or minute > 59 or second < 0 or second > 59:
        raise ValueError('invalid_start_time')
    return hour, minute, f'{hour:02d}:{minute:02d}'


def _normalize_date_key(value, tenant_timezone_name):
    if value is None or (isinstance(value, str) and not value.strip()):
        return today_datekey(tz_name=tenant_timezone_name)
    if isinstance(value, datetime):
        return value.year * 10000 + value.month * 100 + value.day
    if isinstance(value, date):
        return value.year * 10000 + value.month * 100 + value.day
    raw = str(value).strip()
    if 'T' in raw or ' ' in raw:
        raw = raw.split('T')[0].split(' ')[0]
    raw = raw.replace('-', '').replace('/', '')
    if len(raw) != 8 or not raw.isdigit():
        raise ValueError('invalid_session_date')
    date_key = int(raw)
    parsed = datekey_to_datetime_start(date_key)
    if parsed is None:
        raise ValueError('invalid_session_date')
    return date_key


def _validate_dimdate(db_session, date_key):
    """Validate that *date_key* exists in DimDate when the table exists."""
    try:
        _table_columns(db_session, 'DimDate')
    except Exception:
        # Minimal/legacy test schemas may not include DimDate.
        return
    row = db_session.execute(
        text("SELECT DateKey FROM DimDate WHERE DateKey = :dk"),
        {'dk': int(date_key)},
    ).first()
    if row is None:
        raise ValueError('invalid_session_date')


def _tenant_timezone_name(tenant_id):
    try:
        return normalize_timezone(get_tenant_timezone(tenant_id))
    except Exception:
        return 'Asia/Tehran'


def _session_timing_config(session_data):
    override = _session_config_override(session_data) or {}
    raw_start = override.get(
        'startTimeLocal', override.get('start_time_local')
    )
    try:
        _, _, start_hhmm = _parse_time_value(raw_start, default=(9, 0))
    except ValueError:
        start_hhmm = '09:00'
    duration = _to_int(
        override.get('durationMinutes', override.get('duration_minutes')),
        600,
    )
    if duration is None:
        duration = 600
    per_round = _to_int(
        override.get('perRoundSeconds', override.get('per_round_seconds')),
        0,
    )
    if per_round is None or per_round < 0:
        per_round = 0
    if duration < 0:
        duration = 0
    return start_hhmm, duration, per_round


def _session_per_round_seconds(session_data, config=None):
    if isinstance(config, dict):
        raw = config.get(
            'perRoundSeconds', config.get('per_round_seconds')
        )
        value = _to_int(raw, None)
        if value is not None:
            return max(0, value)
    return _session_timing_config(session_data)[2]


def _session_timing_fields(session_data, tenant_id=None):
    data = session_data or {}
    start_hhmm, duration_minutes, per_round_seconds = _session_timing_config(
        data
    )
    date_key = _to_int(
        _field(data, 'SessionDateKey', 'session_date_key'), None
    )
    raw_tz = _field(data, 'TimeZoneIANA', 'time_zone_iana')
    if raw_tz:
        tz_name = normalize_timezone(raw_tz)
    elif tenant_id is not None:
        tz_name = _tenant_timezone_name(tenant_id)
    else:
        tz_name = 'Asia/Tehran'
    scheduled_end = _coerce_utc_datetime(
        _field(data, 'ScheduledEndUtc', 'scheduled_end_utc')
    )
    return {
        'session_date_key': date_key,
        'start_time_local': start_hhmm,
        'duration_minutes': duration_minutes,
        'per_round_seconds': per_round_seconds,
        'scheduled_end_utc': _datetime_to_iso_utc(scheduled_end),
        'time_zone_iana': tz_name,
        'time_zone_label': timezone_label(tz_name),
        'server_now_utc': _datetime_to_iso_utc(now_utc()),
    }


def _log_session_event(
    db_session, session_id, tenant_id, event_type, payload=None, round_no=None
):
    """Best-effort insert into t_SessionEvents (skipped on legacy schemas)."""
    try:
        columns = _column_map(db_session, 't_SessionEvents')
    except Exception:
        return
    if not columns:
        return
    try:
        _insert_row(
            db_session,
            't_SessionEvents',
            [
                (('EventID', 'EventId', 'ID', 'Id'), str(uuid.uuid4())),
                (('TenantID', 'TenantId'), tenant_id),
                (('SessionID', 'SessionId'), str(session_id)),
                (('RoundNumber', 'RoundNo'), round_no),
                (('EventType', 'Type'), event_type),
                (('PayloadJson', 'PayloadJSON'), _dumps(payload or {})),
                (('CreatedAt',), now_utc()),
            ],
        )
    except Exception as exc:
        logger.debug("Session event log skipped: %s", exc)


def _maybe_expire_session(
    db_session, session_data, actual_tenant, commit=True
):
    """Lazily mark a Running session Expired once ScheduledEndUtc passes."""
    if not session_data:
        return session_data
    status_value = str(
        _field(session_data, 'Status', 'status', default='') or ''
    ).strip().lower()
    if status_value != 'running':
        return session_data
    scheduled_end = _coerce_utc_datetime(
        _field(session_data, 'ScheduledEndUtc', 'scheduled_end_utc')
    )
    if scheduled_end is None:
        return session_data
    now = now_utc()
    if now <= scheduled_end:
        return session_data
    session_id = _field(session_data, 'SessionID', 'SessionId', 'session_id')
    _update_row(
        db_session,
        't_GameSessions',
        [(('Status',), 'Expired')],
        "SessionID = :session_id "
        "AND (TenantID = :tenant_id OR :tenant_id = 0)",
        {'session_id': str(session_id), 'tenant_id': actual_tenant},
    )
    _log_session_event(
        db_session,
        session_id,
        actual_tenant,
        'SessionExpired',
        {
            'scheduled_end_utc': _datetime_to_iso_utc(scheduled_end),
            'expired_at_utc': _datetime_to_iso_utc(now),
        },
        round_no=_field(
            session_data, 'CurrentRound', 'CurrentRoundNo', default=0
        ),
    )
    if commit:
        db_session.commit()
    for key in list(session_data.keys()):
        if str(key).lower() == 'status':
            session_data[key] = 'Expired'
    return session_data


def _apply_round_timing(
    db_session,
    session_id,
    round_no,
    tenant_id,
    per_round_seconds,
    opened_at=None,
    computed_at=None,
    set_opened=False,
):
    """Write per-round timing columns on t_Rounds when available."""
    try:
        per_round = int(per_round_seconds or 0)
    except (TypeError, ValueError):
        per_round = 0
    if per_round < 0:
        per_round = 0
    opened = _coerce_utc_datetime(opened_at) if opened_at is not None else None
    computed = (
        _coerce_utc_datetime(computed_at)
        if computed_at is not None else None
    )
    deadline = (
        opened + timedelta(seconds=per_round)
        if opened is not None and per_round > 0
        else None
    )
    specs = [
        (('DurationSeconds', 'duration_seconds'), per_round),
    ]
    if opened is not None and set_opened:
        specs.extend([
            (('OpenedAt', 'opened_at'), opened),
            (('DeadlineUtc', 'deadline_utc'), deadline),
        ])
    if computed is not None:
        specs.append((('ComputedAt', 'computed_at'), computed))
    try:
        round_col = _round_number_column(db_session)
        if not round_col:
            return 0
        return _update_row(
            db_session,
            't_Rounds',
            specs,
            "SessionID = :session_id AND (TenantID = :tenant_id "
            f"OR :tenant_id = 0) AND [{round_col}] = :round_no",
            {
                'session_id': str(session_id),
                'tenant_id': tenant_id,
                'round_no': int(round_no),
            },
        )
    except Exception as exc:
        logger.debug("Round timing update skipped: %s", exc)
        return 0


def _normalize_scope(tenant_id):
    """Normalize a query tenant scope; ``0`` (Super Admin) is preserved."""
    if tenant_id is None:
        return SUPER_ADMIN_TENANT_ID
    if isinstance(tenant_id, bool):
        return DEFAULT_TENANT_ID
    try:
        value = int(tenant_id)
    except (TypeError, ValueError):
        return DEFAULT_TENANT_ID
    if value < 0:
        return DEFAULT_TENANT_ID
    return value


def _normalize_tenant(tenant_id):
    """Normalize an insert tenant; missing/invalid values fall back to 1."""
    if tenant_id is None:
        return DEFAULT_TENANT_ID
    if isinstance(tenant_id, bool):
        return DEFAULT_TENANT_ID
    try:
        value = int(tenant_id)
    except (TypeError, ValueError):
        return DEFAULT_TENANT_ID
    return value if value >= 0 else DEFAULT_TENANT_ID


def _resolve_scope(tenant_id=None):
    """Resolve the query tenant scope.

    An explicit tenant_id always wins. Otherwise, when a Flask request context
    exists, use ``session['tenant_id']`` (defaulting to 1). Direct service
    calls outside a request use Super Admin scope (0) so callers can operate on
    rows by their parent row's tenant.
    """
    if tenant_id is not None:
        return _normalize_scope(tenant_id)
    try:
        from flask import has_request_context, session
        if has_request_context():
            raw = session.get('tenant_id')
            if raw is None:
                return DEFAULT_TENANT_ID
            return _normalize_scope(raw)
    except Exception:
        pass
    return SUPER_ADMIN_TENANT_ID


def _rollback_quietly(db_session):
    try:
        db_session.rollback()
    except Exception:
        pass


def _table_columns(db_session, table):
    result = db_session.execute(text(f"SELECT * FROM {table} WHERE 1=0"))
    return [str(col) for col in result.keys()]


def _column_map(db_session, table):
    return {str(col).lower(): str(col) for col in _table_columns(db_session, table)}


def _first_column(columns_lower, candidates):
    for candidate in candidates:
        match = columns_lower.get(str(candidate).lower())
        if match is not None:
            return match
    return None


def _round_number_column(db_session):
    columns = _column_map(db_session, 't_Rounds')
    return _first_column(columns, ('RoundNo', 'RoundNumber'))


def _fetch_round_row(db_session, session_id, round_no, tenant_id):
    round_col = _round_number_column(db_session)
    if not round_col:
        raise RuntimeError('t_Rounds has no round number column')
    return db_session.execute(
        text(
            "SELECT * FROM t_Rounds "
            f"WHERE SessionID = :session_id AND [{round_col}] = :round_no "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {
            'session_id': str(session_id),
            'round_no': int(round_no),
            'tenant_id': tenant_id,
        },
    ).first()


def _fetch_round_child_rows(
    db_session,
    table,
    session_id,
    tenant_id,
    team_id=None,
    round_no=None,
    round_lt=None,
    order_desc=False,
    limit=None,
):
    """Fetch rows linked to a session's rounds on either schema layout.

    Legacy/test schemas store ``SessionID`` and ``RoundNo`` on child tables;
    the Sim_database schema stores only ``RoundID`` and joins to t_Rounds,
    whose round number column is ``RoundNumber``. Rows always expose a
    ``RoundNo`` alias so callers can use one extraction path.
    """
    columns = _column_map(db_session, table)
    tenant_col = _first_column(columns, ('TenantID', 'tenant_id')) or 'TenantID'
    session_col = _first_column(columns, ('SessionID', 'session_id'))
    round_id_col = _first_column(columns, ('RoundID', 'RoundId'))
    child_round_col = _first_column(
        columns, ('RoundNo', 'RoundNumber', 'round_no', 'round_number')
    )
    team_col = _first_column(columns, ('TeamID', 'TeamId', 'team_id'))

    params = {'session_id': str(session_id), 'tenant_id': tenant_id}
    if session_col and child_round_col:
        where = [
            f"[{session_col}] = :session_id",
            f"([{tenant_col}] = :tenant_id OR :tenant_id = 0)",
        ]
        if team_id is not None and team_col:
            where.append(f"[{team_col}] = :team_id")
            params['team_id'] = str(team_id)
        if round_no is not None:
            where.append(f"[{child_round_col}] = :round_no")
            params['round_no'] = int(round_no)
        if round_lt is not None:
            where.append(f"[{child_round_col}] < :round_lt")
            params['round_lt'] = int(round_lt)
        sql = (
            f"SELECT * FROM {table} WHERE {' AND '.join(where)}"
        )
        if order_desc:
            sql += f" ORDER BY [{child_round_col}] DESC"
        rows = db_session.execute(text(sql), params).fetchall()
        if limit is not None:
            rows = rows[:int(limit)]
        return rows

    if round_id_col:
        round_col = _round_number_column(db_session)
        if not round_col:
            raise RuntimeError('t_Rounds has no round number column')
        where = [
            "r.SessionID = :session_id",
            f"(c.[{tenant_col}] = :tenant_id OR :tenant_id = 0)",
        ]
        if team_id is not None and team_col:
            where.append(f"c.[{team_col}] = :team_id")
            params['team_id'] = str(team_id)
        if round_no is not None:
            where.append(f"r.[{round_col}] = :round_no")
            params['round_no'] = int(round_no)
        if round_lt is not None:
            where.append(f"r.[{round_col}] < :round_lt")
            params['round_lt'] = int(round_lt)
        sql = (
            f"SELECT c.*, r.[{round_col}] AS RoundNo "
            f"FROM {table} c "
            f"JOIN t_Rounds r ON r.[{round_id_col}] = c.[{round_id_col}] "
            "AND r.TenantID = c.TenantID "
            f"WHERE {' AND '.join(where)}"
        )
        if order_desc:
            sql += f" ORDER BY r.[{round_col}] DESC"
        rows = db_session.execute(text(sql), params).fetchall()
        if limit is not None:
            rows = rows[:int(limit)]
        return rows

    raise RuntimeError(f'Cannot resolve round linkage for {table}')


def _delete_round_child_rows(db_session, table, session_id, round_no, tenant_id):
    columns = _column_map(db_session, table)
    tenant_col = _first_column(columns, ('TenantID', 'tenant_id')) or 'TenantID'
    session_col = _first_column(columns, ('SessionID', 'session_id'))
    round_id_col = _first_column(columns, ('RoundID', 'RoundId'))
    child_round_col = _first_column(
        columns, ('RoundNo', 'RoundNumber', 'round_no', 'round_number')
    )
    if session_col and child_round_col:
        return db_session.execute(
            text(
                f"DELETE FROM {table} "
                f"WHERE [{session_col}] = :session_id "
                f"AND [{child_round_col}] = :round_no "
                f"AND ([{tenant_col}] = :tenant_id OR :tenant_id = 0)"
            ),
            {
                'session_id': str(session_id),
                'round_no': int(round_no),
                'tenant_id': tenant_id,
            },
        ).rowcount
    if round_id_col:
        round_row = _fetch_round_row(
            db_session, session_id, round_no, tenant_id
        )
        if round_row is None:
            return 0
        round_data = _row_to_dict(round_row) or {}
        round_id = _field(round_data, 'RoundID', 'RoundId')
        if round_id is None:
            return 0
        return db_session.execute(
            text(
                f"DELETE FROM {table} "
                f"WHERE [{round_id_col}] = :round_id "
                f"AND ([{tenant_col}] = :tenant_id OR :tenant_id = 0)"
            ),
            {'round_id': round_id, 'tenant_id': tenant_id},
        ).rowcount
    raise RuntimeError(f'Cannot resolve round linkage for {table}')


def _set_round_status(db_session, session_id, round_no, tenant_id, status):
    columns = _column_map(db_session, 't_Rounds')
    round_col = _first_column(columns, ('RoundNo', 'RoundNumber'))
    if not round_col:
        return 0
    return db_session.execute(
        text(
            "UPDATE t_Rounds SET Status = :status "
            f"WHERE SessionID = :session_id AND [{round_col}] = :round_no "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {
            'status': status,
            'session_id': str(session_id),
            'round_no': int(round_no),
            'tenant_id': tenant_id,
        },
    ).rowcount


def _mapped_column(mapped_values, candidates):
    """Return the actual column name used in an inserted values mapping."""
    if not mapped_values:
        return None
    return _first_column(
        {str(key).lower(): key for key in mapped_values}, candidates
    )


def _insert_row(db_session, table, specs):
    """Insert a row using only columns that actually exist in *table*.

    ``specs`` is a sequence of ``(candidate_column_names, value)`` pairs. The
    first matching real column is used; missing optional columns are skipped.
    This keeps the service compatible with minor schema naming differences.
    """
    columns = _table_columns(db_session, table)
    columns_lower = {col.lower(): col for col in columns}

    values = {}
    for candidates, value in specs:
        if value is None:
            continue
        column = _first_column(columns_lower, candidates)
        if column is not None and column not in values:
            values[column] = value

    if not values:
        raise RuntimeError(f'No insertable columns mapped for {table}')

    column_sql = ', '.join(
        '[' + column.replace(']', ']]') + ']' for column in values
    )
    param_sql = ', '.join(f':v{idx}' for idx in range(len(values)))
    params = {
        f'v{idx}': value for idx, value in enumerate(values.values())
    }
    db_session.execute(
        text(f"INSERT INTO {table} ({column_sql}) VALUES ({param_sql})"),
        params,
    )
    return values


def _update_row(db_session, table, set_specs, where_sql, params):
    """Update only columns that exist in *table*.

    ``set_specs`` entries are ``(candidate_column_names, value)`` or
    ``(candidate_column_names, sql_expression, True)``.
    """
    columns = _table_columns(db_session, table)
    columns_lower = {col.lower(): col for col in columns}

    assignments = []
    query_params = dict(params or {})
    param_idx = 0
    for spec in set_specs:
        candidates = spec[0]
        value = spec[1]
        is_expression = bool(spec[2]) if len(spec) > 2 else False
        column = _first_column(columns_lower, candidates)
        if column is None:
            continue
        quoted = '[' + column.replace(']', ']]') + ']'
        if is_expression:
            assignments.append(f"{quoted} = {value}")
        else:
            name = f'_set_{param_idx}'
            param_idx += 1
            assignments.append(f"{quoted} = :{name}")
            query_params[name] = value

    if not assignments:
        return 0
    sql = (
        f"UPDATE {table} SET {', '.join(assignments)} WHERE {where_sql}"
    )
    result = db_session.execute(text(sql), query_params)
    return result.rowcount


# ---------------------------------------------------------------------------
# Dict serializers
# ---------------------------------------------------------------------------

def _session_dict(row):
    data = _row_to_dict(row) or {}
    current_round = _field(data, 'CurrentRound', 'current_round', default=0)
    try:
        current_round = int(current_round or 0)
    except (TypeError, ValueError):
        current_round = 0
    session_id = _field(data, 'SessionID', 'session_id')
    timing = _session_timing_fields(
        data, _field(data, 'TenantID', 'tenant_id')
    )
    return {
        'session_id': str(session_id) if session_id is not None else None,
        'tenant_id': _field(data, 'TenantID', 'tenant_id'),
        'facilitator_id': _field(data, 'FacilitatorID', 'facilitator_id'),
        'game_def_id': _field(data, 'GameDefID', 'game_def_id'),
        'scenario_id': _field(data, 'ScenarioID', 'scenario_id'),
        'name_en': _field(data, 'NameEN', 'name_en', 'NameEn'),
        'name_fa': _field(data, 'NameFA', 'name_fa', 'NameFa'),
        'status': _field(data, 'Status', 'status'),
        'current_round': current_round,
        'started_at': _field(data, 'StartedAt', 'started_at'),
        **timing,
    }


def _team_dict(row):
    data = _row_to_dict(row) or {}
    team_id = _field(data, 'TeamID', 'team_id')
    session_id = _field(data, 'SessionID', 'session_id')
    return {
        'team_id': str(team_id) if team_id is not None else None,
        'session_id': str(session_id) if session_id is not None else None,
        'tenant_id': _field(data, 'TenantID', 'tenant_id'),
        'name': _field(data, 'Name', 'name'),
        'color_hex': _field(data, 'ColorHex', 'color_hex'),
    }


def _member_dict(row):
    data = _row_to_dict(row) or {}
    member_id = _field(
        data, 'TeamMemberID', 'TeamMemberId', 'MemberID', 'MemberId',
        'member_id', 'team_member_id',
    )
    team_id = _field(data, 'TeamID', 'team_id')
    return {
        'team_member_id': str(member_id) if member_id is not None else None,
        'member_id': str(member_id) if member_id is not None else None,
        'team_id': str(team_id) if team_id is not None else None,
        'tenant_id': _field(data, 'TenantID', 'tenant_id'),
        'user_id': _field(data, 'UserID', 'user_id'),
        'role_in_team': _field(data, 'RoleInTeam', 'role_in_team'),
    }


def _round_dict(row):
    data = _row_to_dict(row) or {}
    round_id = _field(data, 'RoundID', 'round_id')
    session_id = _field(data, 'SessionID', 'session_id')
    return {
        'round_id': str(round_id) if round_id is not None else None,
        'session_id': str(session_id) if session_id is not None else None,
        'tenant_id': _field(data, 'TenantID', 'tenant_id'),
        'round_no': _field(
            data, 'RoundNo', 'RoundNumber', 'round_no', 'round_number'
        ),
        'status': _field(data, 'Status', 'status'),
        'opened_at': _datetime_to_iso_utc(
            _field(data, 'OpenedAt', 'opened_at')
        ),
        'closed_at': _datetime_to_iso_utc(
            _field(data, 'ClosedAt', 'closed_at')
        ),
        'computed_at': _datetime_to_iso_utc(
            _field(data, 'ComputedAt', 'computed_at')
        ),
        'deadline_utc': _datetime_to_iso_utc(
            _field(data, 'DeadlineUtc', 'deadline_utc')
        ),
        'duration_seconds': _to_int(
            _field(data, 'DurationSeconds', 'duration_seconds'), 0
        ) or 0,
    }


def _decision_dict(row):
    data = _row_to_dict(row) or {}
    raw_payload = _field(data, 'PayloadJson', 'PayloadJSON', 'payload_json')
    payload = _parse_json(raw_payload, {}) or {}
    if not isinstance(payload, dict):
        payload = {}
    role = payload.get('role', _field(data, 'Role', 'role'))
    order_qty = payload.get(
        'order_qty', _field(data, 'OrderQty', 'order_qty')
    )
    if not payload and (role is not None or order_qty is not None):
        payload = {'order_qty': order_qty, 'role': role}
    decision_id = _field(data, 'DecisionID', 'DecisionId', 'decision_id')
    session_id = _field(data, 'SessionID', 'session_id')
    team_id = _field(data, 'TeamID', 'team_id')
    late = bool(payload.get('late') or payload.get('is_late'))
    return {
        'decision_id': str(decision_id) if decision_id is not None else None,
        'tenant_id': _field(data, 'TenantID', 'tenant_id'),
        'session_id': str(session_id) if session_id is not None else None,
        'round_no': _field(data, 'RoundNo', 'round_no'),
        'team_id': str(team_id) if team_id is not None else None,
        'member_id': _field(data, 'MemberID', 'MemberId', 'TeamMemberID'),
        'idempotency_key': _field(
            data, 'IdempotencyKey', 'idempotency_key'
        ),
        'payload': payload,
        'payload_json': raw_payload,
        'role': role,
        'order_qty': order_qty,
        'late': late,
        'is_late': late,
        'submitted_at': _datetime_to_iso_utc(
            _field(data, 'SubmittedAt', 'submitted_at')
        ),
    }


def _cost_breakdown_from_row(row):
    """Extract cost fields from a t_RoundCosts row, falling back to CostJson."""
    data = _row_to_dict(row) or {}
    cost_json = _parse_json(
        _field(data, 'CostJson', 'CostJSON', 'cost_json', 'PayloadJson'), {}
    )
    if not isinstance(cost_json, dict):
        cost_json = {}

    def _num(names, json_key, default=0.0):
        value = _field(data, *names)
        if value is None:
            value = cost_json.get(json_key)
        if value is None and json_key in ('holding_cost', 'backlog_cost'):
            value = None
        try:
            return float(value) if value is not None else default
        except (TypeError, ValueError):
            return default

    holding = _num(('HoldingCost', 'holding_cost'), 'holding_cost', 0.0)
    backlog = _num(('BacklogCost', 'backlog_cost'), 'backlog_cost', 0.0)
    total_raw = _field(data, 'TotalCost', 'total_cost')
    if total_raw is None:
        total_raw = cost_json.get('total_cost')
    try:
        total = float(total_raw) if total_raw is not None else holding + backlog
    except (TypeError, ValueError):
        total = holding + backlog

    service_raw = _field(data, 'ServiceLevel', 'service_level')
    if service_raw is None:
        service_raw = cost_json.get('service_level')
    try:
        service = float(service_raw) if service_raw is not None else 0.0
    except (TypeError, ValueError):
        service = 0.0

    return {
        'holding_cost': holding,
        'backlog_cost': backlog,
        'total_cost': total,
        'service_level': service,
    }


# ---------------------------------------------------------------------------
# Tenant-scoped lookup helpers
# ---------------------------------------------------------------------------

def _load_session_row(db_session, session_id, tenant_id=None):
    scope = _resolve_scope(tenant_id)
    row = db_session.execute(
        text(
            "SELECT * FROM t_GameSessions "
            "WHERE SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {'session_id': str(session_id), 'tenant_id': scope},
    ).first()
    if row is None:
        raise LookupError('session_not_found')
    data = _row_to_dict(row)
    return data, _session_actual_tenant(data)


def _session_actual_tenant(data):
    raw = _field(data, 'TenantID', 'tenant_id', default=DEFAULT_TENANT_ID)
    try:
        return _normalize_tenant(raw)
    except (TypeError, ValueError):
        return DEFAULT_TENANT_ID


def _deep_merge(base, override):
    result = dict(base or {})
    for key, value in (override or {}).items():
        if (
            isinstance(value, dict)
            and isinstance(result.get(key), dict)
        ):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _scenario_config_from_dict(data):
    raw = _field(
        data,
        'ConfigJson', 'ConfigJSON', 'config_json', 'Config',
        'ScenarioConfig', 'ScenarioJson',
    )
    if raw is None and data:
        for key, value in data.items():
            lowered = str(key).lower()
            if 'config' in lowered or lowered.endswith('json'):
                raw = value
                break
    config = _parse_json(raw, {})
    return config if isinstance(config, dict) else {}


def _session_config_override(session_data):
    raw = _field(
        session_data,
        'ConfigJson', 'ConfigJSON', 'config_json', 'Config',
    )
    config = _parse_json(raw, {})
    if isinstance(config, dict) and config:
        return config
    session_id = _field(session_data, 'SessionID', 'session_id')
    if session_id is not None:
        cached = _SESSION_CONFIG_FALLBACK.get(str(session_id))
        if isinstance(cached, dict):
            return cached
    return {}


def _load_scenario_config(db_session, session_data, tenant_id):
    scenario_id = _field(session_data, 'ScenarioID', 'scenario_id')
    rows = db_session.execute(
        text(
            "SELECT * FROM t_Scenarios "
            "WHERE ScenarioID = :scenario_id "
            "AND (TenantID = :tenant_id OR TenantID = 0)"
        ),
        {'scenario_id': scenario_id, 'tenant_id': tenant_id},
    ).fetchall()
    if not rows:
        raise LookupError('scenario_not_found')

    selected = None
    for row in rows:
        data = _row_to_dict(row)
        if _field(data, 'TenantID', 'tenant_id') == tenant_id:
            selected = data
            break
    if selected is None:
        selected = _row_to_dict(rows[0])
    config = _scenario_config_from_dict(selected)
    override = _session_config_override(session_data)
    if override:
        config = _deep_merge(config, override)
    return config


def _teams_for_session(db_session, session_id, tenant_id):
    rows = db_session.execute(
        text(
            "SELECT * FROM t_Teams "
            "WHERE SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {'session_id': str(session_id), 'tenant_id': tenant_id},
    ).fetchall()
    return [_team_dict(row) for row in rows]


def _ensure_round(db_session, session_id, tenant_id, round_no, status='Open'):
    existing = _fetch_round_row(
        db_session, session_id, round_no, tenant_id
    )
    if existing is not None:
        return _round_dict(existing)

    round_id = str(uuid.uuid4())
    _insert_row(
        db_session,
        't_Rounds',
        [
            (('RoundID', 'RoundId', 'ID', 'Id'), round_id),
            (('SessionID', 'SessionId'), str(session_id)),
            (('TenantID', 'TenantId'), tenant_id),
            (('RoundNo', 'RoundNumber'), int(round_no)),
            (('Status',), status),
        ],
    )
    return {
        'round_id': round_id,
        'session_id': str(session_id),
        'tenant_id': tenant_id,
        'round_no': int(round_no),
        'status': status,
    }


def _total_rounds(config):
    if not isinstance(config, dict):
        return 36
    raw = config.get('rounds', config.get('total_rounds'))
    if raw is None:
        raw = config.get('horizon', config.get('weeks'))
    if raw is None and isinstance(config.get('demand'), dict):
        raw = config['demand'].get('rounds', config['demand'].get('horizon'))
    try:
        rounds = int(raw) if raw is not None else 36
    except (TypeError, ValueError):
        rounds = 36
    return max(1, rounds)


def _flag(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text_value = str(value).strip().lower()
    if text_value in ('1', 'true', 'yes', 'on'):
        return True
    if text_value in ('0', 'false', 'no', 'off', ''):
        return False
    return default


def _canonical_role(role):
    if role is None:
        return None
    lookup = {item.lower(): item for item in engine.ROLES}
    return lookup.get(str(role).strip().lower())


def _session_member_rows(db_session, session_id, tenant_id):
    rows = db_session.execute(
        text(
            "SELECT tm.*, t.Name AS TeamName, t.ColorHex AS TeamColorHex, "
            "t.SessionID AS TeamSessionID "
            "FROM t_TeamMembers tm "
            "JOIN t_Teams t ON t.TeamID = tm.TeamID "
            "AND t.TenantID = tm.TenantID "
            "WHERE t.SessionID = :session_id "
            "AND (t.TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {'session_id': str(session_id), 'tenant_id': tenant_id},
    ).fetchall()
    return [_row_to_dict(row) or {} for row in rows]


def _round_decision_roles(db_session, session_id, round_no, tenant_id):
    rows = _fetch_round_child_rows(
        db_session,
        't_Decisions',
        session_id,
        tenant_id,
        round_no=round_no,
    )
    submissions = {}
    for row in rows:
        decision = _decision_dict(row)
        team_id = decision.get('team_id')
        role = _canonical_role(decision.get('role'))
        if team_id is None or role is None:
            continue
        if decision.get('order_qty') is None:
            continue
        submissions.setdefault(str(team_id), set()).add(role)
    return submissions


def _round_readiness(
    db_session, session_id, round_no, tenant_id, teams, config, members=None
):
    # Legacy scenarios without the key stay permissive (existing behaviour);
    # MIT-aligned scenarios such as classic_36 set requireAllTeams=true, while
    # the API force flag can always override the gate.
    require_all = _flag(
        config.get(
            'requireAllTeams',
            config.get('require_all_teams', False),
        ),
        default=False,
    )
    if members is None:
        members = _session_member_rows(db_session, session_id, tenant_id)
    submissions = _round_decision_roles(
        db_session, session_id, round_no, tenant_id
    )
    member_teams = {
        str(member.get('TeamID') or member.get('TeamId') or '')
        for member in members
        if member.get('TeamID') or member.get('TeamId')
    }
    missing = []
    for team in teams:
        team_id = str(team['team_id'])
        if team_id not in member_teams:
            continue
        submitted = submissions.get(team_id, set())
        missing_roles = [role for role in engine.ROLES if role not in submitted]
        if missing_roles:
            missing.append({
                'team_id': team_id,
                'team_name': team.get('name'),
                'missing_roles': missing_roles,
                'submitted_roles': sorted(submitted),
            })
    return {
        'session_id': str(session_id),
        'round_no': int(round_no),
        'require_all_teams': require_all,
        'ready': not missing,
        'missing': missing,
        'staffed_teams': sorted(member_teams),
        'submissions': {
            team_id: sorted(roles)
            for team_id, roles in submissions.items()
        },
    }


def _maybe_rotate_roles(
    db_session, session_id, tenant_id, teams, config, round_no, total_rounds
):
    rotation = config.get(
        'roleRotation', config.get('role_rotation', False)
    )
    if not _flag(rotation, default=False):
        return
    if round_no >= total_rounds:
        return
    every = 1
    if (
        isinstance(rotation, (int, float))
        and not isinstance(rotation, bool)
        and rotation > 1
    ):
        every = int(rotation)
    if round_no % every != 0:
        return

    members = _session_member_rows(db_session, session_id, tenant_id)
    by_team = {}
    for member in members:
        team_id = member.get('TeamID') or member.get('TeamId')
        if team_id is None:
            continue
        by_team.setdefault(str(team_id), []).append(member)
    for team_members in by_team.values():
        if len(team_members) < 2:
            continue
        team_members.sort(
            key=lambda item: str(
                item.get('UserID', item.get('UserId', '')) or ''
            )
        )
        current_roles = []
        for index, member in enumerate(team_members):
            role = _canonical_role(
                member.get('RoleInTeam') or member.get('Role')
            )
            if role is None:
                role = engine.ROLES[index % len(engine.ROLES)]
            current_roles.append(role)
        rotated = current_roles[1:] + current_roles[:1]
        for member, role in zip(team_members, rotated):
            team_id = member.get('TeamID') or member.get('TeamId')
            user_id = member.get('UserID', member.get('UserId'))
            if team_id is None or user_id is None:
                continue
            db_session.execute(
                text(
                    "UPDATE t_TeamMembers SET RoleInTeam = :role "
                    "WHERE TeamID = :team_id AND UserID = :user_id "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0)"
                ),
                {
                    'role': role,
                    'team_id': str(team_id),
                    'user_id': user_id,
                    'tenant_id': tenant_id,
                },
            )


def is_facilitator(session_data, tenant_id, user_id):
    """Return True for the session facilitator or a Super Admin (tenant 0)."""
    try:
        if int(tenant_id) == SUPER_ADMIN_TENANT_ID:
            return True
    except (TypeError, ValueError):
        pass
    facilitator_id = _field(
        session_data or {}, 'facilitator_id', 'FacilitatorID', 'FacilitatorId'
    )
    if facilitator_id is None or user_id is None:
        return False
    return str(facilitator_id) == str(user_id)


def get_team_membership(session_id, user_id, tenant_id=None):
    """Return the caller's team/role membership for a session, if any."""
    if user_id is None:
        return None
    from app.core import database
    db_session = database.get_db()
    try:
        scope = _resolve_scope(tenant_id)
        rows = db_session.execute(
            text(
                "SELECT tm.*, t.Name AS TeamName, t.ColorHex AS TeamColorHex "
                "FROM t_TeamMembers tm "
                "JOIN t_Teams t ON t.TeamID = tm.TeamID "
                "AND t.TenantID = tm.TenantID "
                "WHERE t.SessionID = :session_id AND tm.UserID = :user_id "
                "AND (t.TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {
                'session_id': str(session_id),
                'user_id': user_id,
                'tenant_id': scope,
            },
        ).fetchall()
        if not rows:
            return None
        data = _row_to_dict(rows[0]) or {}
        member_id = _field(
            data,
            'TeamMemberID', 'TeamMemberId', 'MemberID', 'MemberId',
            'member_id', default=user_id,
        )
        team_id = _field(data, 'TeamID', 'TeamId', 'team_id')
        return {
            'team_id': str(team_id) if team_id is not None else None,
            'member_id': member_id if member_id is not None else user_id,
            'role_in_team': _field(
                data, 'RoleInTeam', 'Role', 'role_in_team'
            ),
            'team_name': _field(
                data, 'TeamName', 'team_name', 'Name', 'name'
            ),
            'color_hex': _field(
                data, 'TeamColorHex', 'ColorHex', 'color_hex'
            ),
        }
    except Exception:
        _rollback_quietly(db_session)
        raise


def get_session_config(session_id, tenant_id=None):
    """Return the effective merged scenario config for a session."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        return _load_scenario_config(db_session, session_data, actual_tenant)
    except Exception:
        _rollback_quietly(db_session)
        raise


def get_round_readiness(session_id, round_no, tenant_id=None):
    """Return per-team submission readiness for a round."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        try:
            round_no = int(round_no)
        except (TypeError, ValueError):
            raise ValueError('invalid_round_no')
        config = _load_scenario_config(db_session, session_data, actual_tenant)
        teams = _teams_for_session(db_session, session_id, actual_tenant)
        return _round_readiness(
            db_session, session_id, round_no, actual_tenant, teams, config
        )
    except Exception:
        _rollback_quietly(db_session)
        raise


# ---------------------------------------------------------------------------
# Public service API
# ---------------------------------------------------------------------------

def create_session(
    tenant_id,
    facilitator_id,
    game_def_code,
    scenario_code,
    name_en,
    name_fa,
    session_date_key=None,
    start_time_local=None,
    duration_minutes=600,
    per_round_seconds=0,
):
    """Create a Draft game session for the given tenant.

    Loads a visible GameDefinition (tenant or global NULL) and Scenario
    (tenant or global 0), then inserts t_GameSessions with a UUID SessionID,
    status 'Draft' and CurrentRound 0.

    Optional timing fields: SessionDateKey (YYYYMMDD or date string),
    StartTimeLocal (HH:MM), DurationMinutes (0 = no deadline) and
    PerRoundSeconds (stored in ConfigJson).
    """
    tenant_id = _normalize_tenant(tenant_id)
    if not game_def_code or not scenario_code:
        raise ValueError('game_def_code_and_scenario_code_required')

    from app.core import database
    db_session = database.get_db()
    try:
        tenant_tz = _tenant_timezone_name(tenant_id)
        session_date_key = _normalize_date_key(session_date_key, tenant_tz)
        _validate_dimdate(db_session, session_date_key)
        _, _, start_hhmm = _parse_time_value(
            start_time_local, default=(9, 0)
        )
        duration_val = _to_int(duration_minutes, 600)
        if duration_val is None:
            duration_val = 600
        if duration_val < 0:
            raise ValueError('invalid_duration_minutes')
        per_round_val = _to_int(per_round_seconds, 0)
        if per_round_val is None:
            per_round_val = 0
        if per_round_val < 0:
            raise ValueError('invalid_per_round_seconds')
        scheduled_end = compute_scheduled_end_utc(
            session_date_key, start_hhmm, duration_val, tenant_tz
        ) if duration_val > 0 else None
        timing_config = {
            'startTimeLocal': start_hhmm,
            'durationMinutes': duration_val,
            'perRoundSeconds': per_round_val,
        }
        game_def_rows = db_session.execute(
            text(
                "SELECT * FROM t_GameDefinitions "
                "WHERE Code = :game_def_code "
                "AND (TenantID = :tenant_id OR TenantID IS NULL)"
            ),
            {'game_def_code': game_def_code, 'tenant_id': tenant_id},
        ).fetchall()
        if not game_def_rows:
            raise LookupError('game_definition_not_found')
        game_def_row = None
        for row in game_def_rows:
            data = _row_to_dict(row)
            if _field(data, 'TenantID', 'tenant_id') == tenant_id:
                game_def_row = data
                break
        if game_def_row is None:
            game_def_row = _row_to_dict(game_def_rows[0])
        game_def_id = _field(game_def_row, 'GameDefID', 'GameDefId', 'game_def_id')

        scenario_rows = db_session.execute(
            text(
                "SELECT * FROM t_Scenarios "
                "WHERE Code = :scenario_code "
                "AND (TenantID = :tenant_id OR TenantID = 0)"
            ),
            {'scenario_code': scenario_code, 'tenant_id': tenant_id},
        ).fetchall()
        if not scenario_rows:
            raise LookupError('scenario_not_found')
        scenario_row = None
        for row in scenario_rows:
            data = _row_to_dict(row)
            if _field(data, 'TenantID', 'tenant_id') == tenant_id:
                scenario_row = data
                break
        if scenario_row is None:
            scenario_row = _row_to_dict(scenario_rows[0])
        scenario_id = _field(scenario_row, 'ScenarioID', 'ScenarioId', 'scenario_id')

        session_id = str(uuid.uuid4())
        _insert_row(
            db_session,
            't_GameSessions',
            [
                (('SessionID', 'SessionId', 'ID', 'Id'), session_id),
                (('TenantID', 'TenantId'), tenant_id),
                (('FacilitatorID', 'FacilitatorId'), facilitator_id),
                (('GameDefID', 'GameDefId'), game_def_id),
                (('ScenarioID', 'ScenarioId'), scenario_id),
                (('NameEN', 'NameEn'), name_en or ''),
                (('NameFA', 'NameFa'), name_fa or ''),
                (('Status',), 'Draft'),
                (('CurrentRound', 'CurrentRoundNo'), 0),
                (('SessionDateKey',), session_date_key),
                (('ScheduledEndUtc',), scheduled_end),
                (('TimeZoneIANA',), tenant_tz),
                (('ConfigJson', 'ConfigJSON'), _dumps(timing_config)),
            ],
        )
        db_session.commit()
        row = db_session.execute(
            text(
                "SELECT * FROM t_GameSessions "
                "WHERE SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {'session_id': session_id, 'tenant_id': tenant_id},
        ).first()
        return _session_dict(row)
    except Exception:
        _rollback_quietly(db_session)
        raise


def add_team(session_id, name, color_hex, tenant_id=None):
    """Add a team to a session; TeamID is a UUID and TenantID is inherited."""
    if not name:
        raise ValueError('team_name_required')

    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        team_id = str(uuid.uuid4())
        inserted = _insert_row(
            db_session,
            't_Teams',
            [
                (('TeamID', 'TeamId', 'ID', 'Id'), team_id),
                (
                    ('SessionID', 'SessionId'),
                    str(_field(session_data, 'SessionID', 'session_id')),
                ),
                (('TenantID', 'TenantId'), actual_tenant),
                (('Name',), str(name)),
                (('ColorHex', 'Color'), color_hex or '#2c3e50'),
            ],
        )
        db_session.commit()
        id_column = _mapped_column(
            inserted, ('TeamID', 'TeamId', 'ID', 'Id')
        )
        row = None
        if id_column is not None:
            row = db_session.execute(
                text(
                    f"SELECT * FROM t_Teams WHERE [{id_column}] = :team_id "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0)"
                ),
                {'team_id': team_id, 'tenant_id': actual_tenant},
            ).first()
        return _team_dict(row)
    except Exception:
        _rollback_quietly(db_session)
        raise


def add_team_member(team_id, user_id, role_in_team, tenant_id=None):
    """Add a member to a team; TenantID is inherited from the team row."""
    from app.core import database
    db_session = database.get_db()
    try:
        scope = _resolve_scope(tenant_id)
        team_row = db_session.execute(
            text(
                "SELECT * FROM t_Teams "
                "WHERE TeamID = :team_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {'team_id': str(team_id), 'tenant_id': scope},
        ).first()
        if team_row is None:
            raise LookupError('team_not_found')
        team_data = _row_to_dict(team_row)
        actual_tenant = _session_actual_tenant(team_data)

        member_id = str(uuid.uuid4())
        inserted = _insert_row(
            db_session,
            't_TeamMembers',
            [
                (
                    (
                        'TeamMemberID', 'TeamMemberId', 'MemberID',
                        'MemberId', 'ID', 'Id',
                    ),
                    member_id,
                ),
                (('TeamID', 'TeamId'), str(team_id)),
                (('TenantID', 'TenantId'), actual_tenant),
                (('UserID', 'UserId'), user_id),
                (('RoleInTeam', 'Role'), role_in_team or ''),
            ],
        )
        db_session.commit()
        id_column = _mapped_column(
            inserted,
            (
                'TeamMemberID', 'TeamMemberId', 'MemberID', 'MemberId',
                'ID', 'Id',
            ),
        )
        row = None
        if id_column is not None:
            row = db_session.execute(
                text(
                    f"SELECT * FROM t_TeamMembers "
                    f"WHERE [{id_column}] = :member_id "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0)"
                ),
                {'member_id': member_id, 'tenant_id': actual_tenant},
            ).first()
        return _member_dict(row)
    except Exception:
        _rollback_quietly(db_session)
        raise


def start_session(session_id, tenant_id=None):
    """Start a Draft session: status Running, round 1 open, initial states."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        status = _field(session_data, 'Status', 'status', default='Draft')
        if status == 'Running':
            row = db_session.execute(
                text(
                    "SELECT * FROM t_GameSessions "
                    "WHERE SessionID = :session_id "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0)"
                ),
                {'session_id': str(session_id), 'tenant_id': actual_tenant},
            ).first()
            return _session_dict(row)
        if status not in ('Draft', 'draft', None):
            raise ValueError('session_cannot_be_started')

        config = _load_scenario_config(db_session, session_data, actual_tenant)
        initial_state = engine.init_state(config)
        per_round_seconds = _session_per_round_seconds(session_data, config)

        _update_row(
            db_session,
            't_GameSessions',
            [
                (('Status',), 'Running'),
                (('StartedAt', 'StartTime'), 'CURRENT_TIMESTAMP', True),
                (('CurrentRound', 'CurrentRoundNo'), 1),
            ],
            "SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)",
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        )
        round_one = _ensure_round(
            db_session, session_id, actual_tenant, 1, status='Open'
        )
        _apply_round_timing(
            db_session,
            session_id,
            1,
            actual_tenant,
            per_round_seconds,
            opened_at=now_utc(),
            set_opened=True,
        )
        state_columns = _column_map(db_session, 't_RoundStates')
        legacy_round_link = (
            'sessionid' in state_columns
            and (
                'roundno' in state_columns
                or 'roundnumber' in state_columns
            )
        )

        teams = _teams_for_session(db_session, session_id, actual_tenant)
        for team in teams:
            team_id = team['team_id']
            if legacy_round_link:
                existing = db_session.execute(
                    text(
                        "SELECT * FROM t_RoundStates "
                        "WHERE SessionID = :session_id AND TeamID = :team_id "
                        "AND RoundNo = 0 "
                        "AND (TenantID = :tenant_id OR :tenant_id = 0)"
                    ),
                    {
                        'session_id': str(session_id),
                        'team_id': team_id,
                        'tenant_id': actual_tenant,
                    },
                ).first()
                state_specs = [
                    (
                        (
                            'StateID', 'StateId', 'RoundStateID',
                            'RoundStateId', 'ID', 'Id',
                        ),
                        str(uuid.uuid4()),
                    ),
                    (('TenantID', 'TenantId'), actual_tenant),
                    (('SessionID', 'SessionId'), str(session_id)),
                    (('TeamID', 'TeamId'), team_id),
                    (('RoundNo', 'RoundNumber'), 0),
                    (
                        ('StateJson', 'StateJSON'),
                        _dumps(initial_state),
                    ),
                ]
            else:
                existing_rows = _fetch_round_child_rows(
                    db_session,
                    't_RoundStates',
                    session_id,
                    actual_tenant,
                    team_id=team_id,
                    round_no=1,
                    limit=1,
                )
                existing = existing_rows[0] if existing_rows else None
                state_specs = [
                    (
                        (
                            'StateID', 'StateId', 'RoundStateID',
                            'RoundStateId', 'ID', 'Id',
                        ),
                        str(uuid.uuid4()),
                    ),
                    (('TenantID', 'TenantId'), actual_tenant),
                    (('RoundID', 'RoundId'), round_one.get('round_id')),
                    (('TeamID', 'TeamId'), team_id),
                    (
                        ('StateJson', 'StateJSON'),
                        _dumps(initial_state),
                    ),
                ]
            if existing is None:
                _insert_row(db_session, 't_RoundStates', state_specs)

        db_session.commit()
        row = db_session.execute(
            text(
                "SELECT * FROM t_GameSessions "
                "WHERE SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        ).first()
        return _session_dict(row)
    except Exception:
        _rollback_quietly(db_session)
        raise


def submit_decision(
    session_id,
    round_no,
    team_id,
    role,
    order_qty,
    member_id,
    idempotency_key,
    tenant_id=None,
):
    """Submit/idempotently insert a team decision for a round.

    Dedupe key is ``(TenantID, IdempotencyKey)``. Replaying an existing key
    returns the existing decision row unchanged. PayloadJson stores
    ``{"order_qty": N, "role": role}``.
    """
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        _maybe_expire_session(db_session, session_data, actual_tenant)
        status_value = str(
            _field(session_data, 'Status', 'status', default='') or ''
        ).strip().lower()
        if status_value == 'paused':
            raise ValueError('session_paused')
        if status_value == 'completed':
            raise ValueError('session_completed')
        team_row = db_session.execute(
            text(
                "SELECT * FROM t_Teams "
                "WHERE TeamID = :team_id AND SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {
                'team_id': str(team_id),
                'session_id': str(session_id),
                'tenant_id': _resolve_scope(tenant_id),
            },
        ).first()
        if team_row is None:
            raise LookupError('team_not_found')

        if isinstance(order_qty, bool):
            raise ValueError('invalid_order_qty')
        try:
            order_qty = int(order_qty)
        except (TypeError, ValueError):
            raise ValueError('invalid_order_qty')
        if order_qty < 0:
            raise ValueError('invalid_order_qty')

        try:
            round_no = int(round_no)
        except (TypeError, ValueError):
            raise ValueError('invalid_round_no')
        if round_no < 1:
            raise ValueError('invalid_round_no')

        if not role or not str(role).strip():
            raise ValueError('role_required')
        role = str(role).strip()
        valid_roles = {item.lower(): item for item in engine.ROLES}
        if role.lower() not in valid_roles:
            raise ValueError('invalid_role')
        canonical_role = valid_roles[role.lower()]

        if idempotency_key is None or str(idempotency_key).strip() == '':
            idempotency_key = str(uuid.uuid4())
        idempotency_key = str(idempotency_key)

        existing = db_session.execute(
            text(
                "SELECT * FROM t_Decisions "
                "WHERE TenantID = :tenant_id "
                "AND IdempotencyKey = :idempotency_key"
            ),
            {
                'tenant_id': actual_tenant,
                'idempotency_key': idempotency_key,
            },
        ).first()
        if existing is not None:
            return _decision_dict(existing)

        round_row = _fetch_round_row(
            db_session, session_id, round_no, actual_tenant
        )
        if round_row is None:
            raise LookupError('round_not_found')
        round_data = _row_to_dict(round_row) or {}
        round_id = _field(round_data, 'RoundID', 'RoundId')
        submitted_at = now_utc()
        deadline = _coerce_utc_datetime(
            _field(round_data, 'DeadlineUtc', 'deadline_utc')
        )
        if deadline is None:
            deadline = _coerce_utc_datetime(
                _field(session_data, 'ScheduledEndUtc', 'scheduled_end_utc')
            )
        late = deadline is not None and submitted_at > deadline

        payload = {'order_qty': order_qty, 'role': canonical_role}
        if late:
            payload['late'] = True
        tz_name = _field(session_data, 'TimeZoneIANA', 'time_zone_iana') \
            or _tenant_timezone_name(actual_tenant)
        submitted_date_key = local_date_key(submitted_at, tz_name)
        decision_id = str(uuid.uuid4())
        inserted = _insert_row(
            db_session,
            't_Decisions',
            [
                (
                    ('DecisionID', 'DecisionId', 'ID', 'Id'),
                    decision_id,
                ),
                (('TenantID', 'TenantId'), actual_tenant),
                (('SessionID', 'SessionId'), str(session_id)),
                (('RoundID', 'RoundId'), round_id),
                (('RoundNo', 'RoundNumber'), round_no),
                (('TeamID', 'TeamId'), str(team_id)),
                (
                    ('MemberID', 'MemberId', 'TeamMemberID'),
                    member_id,
                ),
                (('ActionType',), 'Order'),
                (('IdempotencyKey',), idempotency_key),
                (('PayloadJson', 'PayloadJSON'), _dumps(payload)),
                (('Role',), canonical_role),
                (('OrderQty', 'Quantity'), order_qty),
                (('SubmittedAt', 'submitted_at'), submitted_at),
                (
                    ('SubmittedDateKey', 'submitted_date_key'),
                    submitted_date_key,
                ),
            ],
        )
        db_session.commit()
        id_column = _mapped_column(
            inserted, ('DecisionID', 'DecisionId', 'ID', 'Id')
        )
        row = None
        if id_column is not None:
            row = db_session.execute(
                text(
                    f"SELECT * FROM t_Decisions WHERE [{id_column}] = :id "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0)"
                ),
                {'id': decision_id, 'tenant_id': actual_tenant},
            ).first()
        if row is None:
            row = db_session.execute(
                text(
                    "SELECT * FROM t_Decisions "
                    "WHERE TenantID = :tenant_id "
                    "AND IdempotencyKey = :idempotency_key"
                ),
                {
                    'tenant_id': actual_tenant,
                    'idempotency_key': idempotency_key,
                },
            ).first()
        decision = _decision_dict(row)
        if decision.get('round_no') is None:
            decision['round_no'] = round_no
        if decision.get('session_id') is None:
            decision['session_id'] = str(session_id)
        if decision.get('team_id') is None:
            decision['team_id'] = str(team_id)
        return decision
    except Exception:
        _rollback_quietly(db_session)
        raise


def _apply_round_decisions(
    db_session, state, session_id, team_id, round_no, tenant_id
):
    rows = _fetch_round_child_rows(
        db_session,
        't_Decisions',
        session_id,
        tenant_id,
        team_id=team_id,
        round_no=round_no,
    )
    for row in rows:
        decision = _decision_dict(row)
        role = decision.get('role')
        order_qty = decision.get('order_qty')
        if role is None or order_qty is None:
            continue
        try:
            state = engine.apply_decision(state, role, int(order_qty))
        except (ValueError, TypeError):
            continue
    return state


def _cumulative_scores(db_session, session_id, tenant_id):
    """Aggregate cumulative costs and average service level per team."""
    rows = _fetch_round_child_rows(
        db_session, 't_RoundCosts', session_id, tenant_id
    )
    totals = {}
    service_levels = {}
    for row in rows:
        data = _row_to_dict(row) or {}
        team_id = _field(data, 'TeamID', 'TeamId', 'team_id')
        if team_id is None:
            continue
        team_key = str(team_id)
        cost = _cost_breakdown_from_row(row)
        totals[team_key] = totals.get(team_key, 0.0) + cost['total_cost']
        service_levels.setdefault(team_key, []).append(cost['service_level'])

    scores = {}
    for team_key, total in totals.items():
        levels = service_levels.get(team_key) or [0.0]
        scores[team_key] = {
            'total_cost': float(total),
            'service_level': float(sum(levels) / len(levels)),
        }
    return scores


def compute_round(session_id, round_no, tenant_id=None, force=False):
    """Compute one round for every team, persist states/costs and scores.

    When the scenario config has ``requireAllTeams`` enabled (as in the MIT
    aligned ``classic_36`` scenario), every team with assigned members must
    have submitted decisions for all four roles before the round can be
    computed. Passing ``force=True`` bypasses the readiness check. Teams
    without assigned members (for example facilitator demos) are not gated.

    Returns:
        List of per-team cost dicts (engine cost breakdown plus team metadata).
    """
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        try:
            round_no = int(round_no)
        except (TypeError, ValueError):
            raise ValueError('invalid_round_no')
        if round_no < 1:
            raise ValueError('invalid_round_no')

        _maybe_expire_session(db_session, session_data, actual_tenant)
        status_value = str(
            _field(session_data, 'Status', 'status', default='') or ''
        ).strip().lower()
        if status_value == 'paused':
            raise ValueError('session_paused')
        if status_value == 'completed':
            raise ValueError('session_completed')
        was_expired = status_value == 'expired'

        config = _load_scenario_config(db_session, session_data, actual_tenant)
        total_rounds = _total_rounds(config)
        per_round_seconds = _session_per_round_seconds(session_data, config)
        teams = _teams_for_session(db_session, session_id, actual_tenant)

        if not force:
            readiness = _round_readiness(
                db_session, session_id, round_no, actual_tenant, teams, config
            )
            if readiness['require_all_teams'] and not readiness['ready']:
                raise ValueError('not_all_teams_submitted')

        round_row = _fetch_round_row(
            db_session, session_id, round_no, actual_tenant
        )
        if round_row is None:
            round_row = _ensure_round(
                db_session, session_id, actual_tenant, round_no, status='Open'
            )
            round_data = round_row
        else:
            round_data = _row_to_dict(round_row) or {}
        round_id = _field(round_data, 'RoundID', 'RoundId', 'round_id')

        computed_at = now_utc()
        _apply_round_timing(
            db_session,
            session_id,
            round_no,
            actual_tenant,
            per_round_seconds,
            opened_at=computed_at,
            computed_at=computed_at,
            set_opened=True,
        )

        # Idempotent recompute: clear snapshots/costs for this round first.
        for table in ('t_RoundCosts', 't_RoundStates'):
            _delete_round_child_rows(
                db_session, table, session_id, round_no, actual_tenant
            )

        scenario_for_state = engine.normalize_scenario(config)
        per_team_costs = []
        for team in teams:
            team_id = team['team_id']
            state_rows = _fetch_round_child_rows(
                db_session,
                't_RoundStates',
                session_id,
                actual_tenant,
                team_id=team_id,
                round_lt=round_no,
                order_desc=True,
                limit=1,
            )
            state = None
            if state_rows:
                state_data = _row_to_dict(state_rows[0])
                state = _parse_json(
                    _field(state_data, 'StateJson', 'StateJSON', 'state_json'),
                    None,
                )
                if not isinstance(state, dict):
                    state = None
            if state is None:
                state = engine.init_state(config)
            else:
                # Keep scenario-driven settings (lead times, costs, shock)
                # in sync with the session scenario/overrides so facilitator
                # shock injections apply to in-progress games.
                current_scenario = state.get('scenario')
                if isinstance(current_scenario, dict):
                    migrated = dict(scenario_for_state)
                    # Preserve a legacy persisted scenario baseline if present
                    # but override shock config with the live config.
                    migrated['shock'] = scenario_for_state['shock']
                    migrated['base_demand'] = scenario_for_state['base_demand']
                    migrated['holding_cost'] = scenario_for_state['holding_cost']
                    migrated['backlog_cost'] = scenario_for_state['backlog_cost']
                    state['scenario'] = migrated
                else:
                    state['scenario'] = dict(scenario_for_state)

            state = _apply_round_decisions(
                db_session, state, session_id, team_id, round_no, actual_tenant
            )
            new_state, cost = engine.compute_round(state, round_no)

            _insert_row(
                db_session,
                't_RoundStates',
                [
                    (
                        (
                            'StateID', 'StateId', 'RoundStateID',
                            'RoundStateId', 'ID', 'Id',
                        ),
                        str(uuid.uuid4()),
                    ),
                    (('TenantID', 'TenantId'), actual_tenant),
                    (('SessionID', 'SessionId'), str(session_id)),
                    (('RoundID', 'RoundId'), round_id),
                    (('TeamID', 'TeamId'), team_id),
                    (('RoundNo', 'RoundNumber'), round_no),
                    (
                        ('StateJson', 'StateJSON'),
                        _dumps(new_state),
                    ),
                ],
            )
            _insert_row(
                db_session,
                't_RoundCosts',
                [
                    (
                        (
                            'RoundCostID', 'RoundCostId', 'CostID', 'CostId',
                            'ID', 'Id',
                        ),
                        str(uuid.uuid4()),
                    ),
                    (('TenantID', 'TenantId'), actual_tenant),
                    (('SessionID', 'SessionId'), str(session_id)),
                    (('RoundID', 'RoundId'), round_id),
                    (('TeamID', 'TeamId'), team_id),
                    (('RoundNo', 'RoundNumber'), round_no),
                    (
                        ('HoldingCost', 'holding_cost'),
                        float(cost['holding_cost']),
                    ),
                    (
                        ('BacklogCost', 'backlog_cost'),
                        float(cost['backlog_cost']),
                    ),
                    (('TotalCost', 'total_cost'), float(cost['total_cost'])),
                    (
                        ('ServiceLevel', 'service_level'),
                        float(cost['service_level']),
                    ),
                    (('CostJson', 'CostJSON'), _dumps(cost)),
                ],
            )
            entry = dict(cost)
            entry.update({
                'team_id': team_id,
                'team_name': team['name'],
                'round_no': round_no,
            })
            per_team_costs.append(entry)

        # Cumulative team scores from all stored round costs so far.
        scores_by_team = _cumulative_scores(
            db_session, session_id, actual_tenant
        )
        existing_scores = db_session.execute(
            text(
                "SELECT * FROM t_TeamScores "
                "WHERE SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        ).fetchall()
        existing_by_team = {}
        for row in existing_scores:
            data = _row_to_dict(row) or {}
            team_key = _field(data, 'TeamID', 'TeamId', 'team_id')
            if team_key is not None:
                existing_by_team[str(team_key)] = data

        ranked = sorted(
            teams,
            key=lambda team: (
                scores_by_team.get(team['team_id'], {}).get('total_cost', 0.0),
                -scores_by_team.get(team['team_id'], {}).get(
                    'service_level', 0.0
                ),
                str(team.get('name') or ''),
                team['team_id'],
            ),
        )
        ranks = {
            team['team_id']: index for index, team in enumerate(ranked, start=1)
        }

        for team in teams:
            tid = team['team_id']
            score = scores_by_team.get(
                tid, {'total_cost': 0.0, 'service_level': 0.0}
            )
            rank = ranks.get(tid, 0)
            if tid in existing_by_team:
                _update_row(
                    db_session,
                    't_TeamScores',
                    [
                        (
                            ('TotalCost', 'total_cost'),
                            float(score['total_cost']),
                        ),
                        (
                            ('ServiceLevel', 'service_level'),
                            float(score['service_level']),
                        ),
                        (('Rank',), int(rank)),
                        (('RoundID', 'RoundId'), round_id),
                        (('ScoreJson', 'ScoreJSON'), _dumps(score)),
                    ],
                    "SessionID = :session_id AND TeamID = :team_id "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0)",
                    {
                        'session_id': str(session_id),
                        'team_id': tid,
                        'tenant_id': actual_tenant,
                    },
                )
            else:
                _insert_row(
                    db_session,
                    't_TeamScores',
                    [
                        (
                            (
                                'TeamScoreID', 'TeamScoreId', 'ScoreID',
                                'ScoreId', 'ID', 'Id',
                            ),
                            str(uuid.uuid4()),
                        ),
                        (('TenantID', 'TenantId'), actual_tenant),
                        (('SessionID', 'SessionId'), str(session_id)),
                        (('TeamID', 'TeamId'), tid),
                        (('RoundID', 'RoundId'), round_id),
                        (
                            ('TotalCost', 'total_cost'),
                            float(score['total_cost']),
                        ),
                        (
                            ('ServiceLevel', 'service_level'),
                            float(score['service_level']),
                        ),
                        (('Rank',), int(rank)),
                        (('ScoreJson', 'ScoreJSON'), _dumps(score)),
                    ],
                )

        # Mark computed round complete and advance/open the next round.
        _set_round_status(
            db_session, session_id, round_no, actual_tenant, 'Completed'
        )

        if round_no < total_rounds:
            next_round = round_no + 1
            next_status = 'Expired' if was_expired else 'Running'
            _update_row(
                db_session,
                't_GameSessions',
                [
                    (('CurrentRound', 'CurrentRoundNo'), next_round),
                    (('Status',), next_status),
                ],
                "SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)",
                {'session_id': str(session_id), 'tenant_id': actual_tenant},
            )
            _ensure_round(
                db_session, session_id, actual_tenant, next_round, status='Open'
            )
            _apply_round_timing(
                db_session,
                session_id,
                next_round,
                actual_tenant,
                per_round_seconds,
                opened_at=now_utc(),
                set_opened=True,
            )
        else:
            _update_row(
                db_session,
                't_GameSessions',
                [
                    (('CurrentRound', 'CurrentRoundNo'), round_no),
                    (('Status',), 'Completed'),
                ],
                "SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)",
                {'session_id': str(session_id), 'tenant_id': actual_tenant},
            )

        _maybe_rotate_roles(
            db_session, session_id, actual_tenant, teams, config, round_no,
            total_rounds,
        )

        db_session.commit()
        return per_team_costs
    except Exception:
        _rollback_quietly(db_session)
        raise


def get_session(session_id, tenant_id=None):
    """Return session summary, current round info and teams."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        _maybe_expire_session(db_session, session_data, actual_tenant)
        summary = _session_dict(session_data)
        summary['time_zone_iana'] = (
            _field(session_data, 'TimeZoneIANA', 'time_zone_iana')
            or _tenant_timezone_name(actual_tenant)
        )
        summary['is_expired'] = (
            str(summary.get('status') or '').strip().lower() == 'expired'
        )
        summary['server_now_utc'] = _datetime_to_iso_utc(now_utc())
        round_row = _fetch_round_row(
            db_session, session_id, summary['current_round'], actual_tenant
        )
        summary['round'] = _round_dict(round_row) if round_row else None
        summary['teams'] = _teams_for_session(
            db_session, session_id, actual_tenant
        )
        try:
            config = _load_scenario_config(
                db_session, session_data, actual_tenant
            )
            summary['total_rounds'] = _total_rounds(config)
            summary['require_all_teams'] = _flag(
                config.get(
                    'requireAllTeams',
                    config.get('require_all_teams', False),
                ),
                default=False,
            )
            summary['role_rotation'] = config.get(
                'roleRotation', config.get('role_rotation', False)
            )
            normalized = engine.normalize_scenario(config)
            summary['shock'] = normalized.get('shock')
        except LookupError:
            summary['total_rounds'] = None
        return summary
    except Exception:
        _rollback_quietly(db_session)
        raise


def pause_session(session_id, tenant_id=None):
    """Pause a running session (facilitator control)."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        status_value = str(
            _field(session_data, 'Status', 'status', default='') or ''
        ).strip().lower()
        if status_value != 'running':
            raise ValueError('session_not_running')
        _update_row(
            db_session,
            't_GameSessions',
            [(('Status',), 'Paused')],
            "SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)",
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        )
        db_session.commit()
        return get_session(session_id, tenant_id=tenant_id)
    except Exception:
        _rollback_quietly(db_session)
        raise


def resume_session(session_id, tenant_id=None):
    """Resume a paused session (facilitator control)."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        status_value = str(
            _field(session_data, 'Status', 'status', default='') or ''
        ).strip().lower()
        if status_value != 'paused':
            raise ValueError('session_not_paused')
        _update_row(
            db_session,
            't_GameSessions',
            [(('Status',), 'Running')],
            "SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)",
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        )
        db_session.commit()
        return get_session(session_id, tenant_id=tenant_id)
    except Exception:
        _rollback_quietly(db_session)
        raise


def inject_shock(session_id, round_no, units, tenant_id=None):
    """Inject/override a demand shock at *round_no* for a session."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        status_value = str(
            _field(session_data, 'Status', 'status', default='') or ''
        ).strip().lower()
        if status_value == 'completed':
            raise ValueError('session_completed')
        if round_no is None:
            round_no = _field(
                session_data, 'CurrentRound', 'current_round', default=1
            )
        if isinstance(round_no, bool):
            raise ValueError('invalid_round_no')
        try:
            round_no = int(round_no)
        except (TypeError, ValueError):
            raise ValueError('invalid_round_no')
        if round_no < 1:
            raise ValueError('invalid_round_no')
        if isinstance(units, bool):
            raise ValueError('invalid_shock_units')
        try:
            numeric_units = float(units)
        except (TypeError, ValueError):
            raise ValueError('invalid_shock_units')
        if numeric_units < 0:
            raise ValueError('invalid_shock_units')
        if numeric_units.is_integer():
            numeric_units = int(numeric_units)

        override = dict(_session_config_override(session_data) or {})
        demand_override = dict(override.get('demand') or {})
        demand_override['shockRound'] = round_no
        demand_override['shockUnits'] = numeric_units
        override['demand'] = demand_override
        _SESSION_CONFIG_FALLBACK[str(session_id)] = override
        _update_row(
            db_session,
            't_GameSessions',
            [(('ConfigJson', 'ConfigJSON'), _dumps(override))],
            "SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)",
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        )
        db_session.commit()
        summary = get_session(session_id, tenant_id=tenant_id)
        summary['shock'] = {
            'round': round_no,
            'units': numeric_units,
        }
        return summary
    except Exception:
        _rollback_quietly(db_session)
        raise


def end_session(session_id, tenant_id=None):
    """End a running/paused session early."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        status_value = str(
            _field(session_data, 'Status', 'status', default='') or ''
        ).strip().lower()
        if status_value in ('draft', 'completed'):
            raise ValueError('session_not_running')
        _update_row(
            db_session,
            't_GameSessions',
            [
                (('Status',), 'Completed'),
                (
                    ('EndedAt', 'EndTime'),
                    'CURRENT_TIMESTAMP',
                    True,
                ),
            ],
            "SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)",
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        )
        db_session.commit()
        return get_session(session_id, tenant_id=tenant_id)
    except Exception:
        _rollback_quietly(db_session)
        raise


def extend_session(session_id, minutes=15, tenant_id=None):
    """Extend ScheduledEndUtc by *minutes* and revive an Expired session."""
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        if isinstance(minutes, bool):
            raise ValueError('invalid_extend_minutes')
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            raise ValueError('invalid_extend_minutes')
        if minutes <= 0:
            raise ValueError('invalid_extend_minutes')
        status_value = str(
            _field(session_data, 'Status', 'status', default='') or ''
        ).strip()
        if status_value.lower() == 'completed':
            raise ValueError('session_completed')
        now = now_utc()
        current_end = _coerce_utc_datetime(
            _field(session_data, 'ScheduledEndUtc', 'scheduled_end_utc')
        )
        new_end = (current_end or now) + timedelta(minutes=minutes)
        if status_value.lower() == 'expired' and new_end <= now:
            new_end = now + timedelta(minutes=minutes)
        update_specs = [
            (('ScheduledEndUtc', 'scheduled_end_utc'), new_end),
        ]
        new_status = status_value
        if status_value.lower() == 'expired' and new_end > now:
            new_status = 'Running'
            update_specs.append((('Status',), 'Running'))
        _update_row(
            db_session,
            't_GameSessions',
            update_specs,
            "SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)",
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        )
        _log_session_event(
            db_session,
            session_id,
            actual_tenant,
            'SessionExtended',
            {
                'minutes': minutes,
                'previous_status': status_value,
                'new_status': new_status,
                'previous_scheduled_end_utc': _datetime_to_iso_utc(
                    current_end
                ),
                'scheduled_end_utc': _datetime_to_iso_utc(new_end),
            },
            round_no=_field(
                session_data, 'CurrentRound', 'CurrentRoundNo', default=0
            ),
        )
        db_session.commit()
        return get_session(session_id, tenant_id=tenant_id)
    except Exception:
        _rollback_quietly(db_session)
        raise


def get_participant_state_and_history(
    session_id, team_id, role, tenant_id=None
):
    """Return one participant role's visible state and round history.

    Server-side visibility: only the caller's own role state is returned.
    The query is schema-tolerant (legacy SessionID/RoundNo or normalized
    RoundID join layout).
    """
    from app.core import database
    db_session = database.get_db()
    states_by_round = {}
    costs_by_round = {}
    try:
        _, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        state_rows = _fetch_round_child_rows(
            db_session,
            't_RoundStates',
            session_id,
            actual_tenant,
            team_id=str(team_id),
        )
        cost_rows = _fetch_round_child_rows(
            db_session,
            't_RoundCosts',
            session_id,
            actual_tenant,
            team_id=str(team_id),
        )
        for row in state_rows:
            data = _row_to_dict(row) or {}
            try:
                round_no = int(
                    _field(
                        data, 'RoundNo', 'RoundNumber', 'round_no',
                        default=0,
                    )
                    or 0
                )
            except (TypeError, ValueError):
                continue
            state = _parse_json(
                _field(data, 'StateJson', 'StateJSON', 'state_json'), None
            )
            if isinstance(state, dict):
                states_by_round[round_no] = state

        for row in cost_rows:
            data = _row_to_dict(row) or {}
            try:
                round_no = int(
                    _field(
                        data, 'RoundNo', 'RoundNumber', 'round_no',
                        default=0,
                    )
                    or 0
                )
            except (TypeError, ValueError):
                continue
            cost = _cost_breakdown_from_row(row)
            costs_by_round[round_no] = cost.get('total_cost', 0.0)

        def _role_state(state):
            roles = state.get('roles') if isinstance(state, dict) else None
            if not isinstance(roles, dict):
                return {}
            for key, value in roles.items():
                if str(key).lower() == str(role).lower():
                    return value if isinstance(value, dict) else {}
            return {}

        latest_state = {}
        if states_by_round:
            latest_round = max(states_by_round)
            latest_state = _role_state(states_by_round[latest_round])

        def _last(seq, default=0):
            if isinstance(seq, list) and seq:
                return seq[-1]
            return default

        history = []
        for round_no in sorted(states_by_round):
            if round_no < 1:
                continue
            state = states_by_round[round_no]
            role_state = _role_state(state)
            order = role_state.get('last_order')
            if order is None:
                order = _last(role_state.get('orders'), 0)
            inventory = _last(role_state.get('inventory_history'), 0)
            if not role_state.get('inventory_history'):
                inventory = _field(role_state, 'inventory', default=0)
            backlog = _last(role_state.get('backlog_history'), 0)
            if not role_state.get('backlog_history'):
                backlog = _field(role_state, 'backlog', default=0)

            cost = None
            cost_history = state.get('costs_by_round')
            if isinstance(cost_history, list):
                for entry in reversed(cost_history):
                    if not isinstance(entry, dict):
                        continue
                    entry_round = entry.get('round')
                    if entry_round is None or int(entry_round) == round_no:
                        by_role = entry.get('by_role')
                        if isinstance(by_role, dict):
                            role_cost = None
                            for key, value in by_role.items():
                                if str(key).lower() == str(role).lower():
                                    role_cost = value
                                    break
                            if isinstance(role_cost, dict):
                                cost = role_cost.get('total_cost')
                        if cost is None:
                            cost = entry.get('total_cost')
                        break
            if cost is None:
                cost = costs_by_round.get(round_no, 0.0)
            history.append({
                'round': round_no,
                'order': order if order is not None else 0,
                'inventory': inventory,
                'backlog': backlog,
                'cost': cost,
            })

        return {
            'inventory': _field(latest_state, 'inventory', default=0),
            'backlog': _field(latest_state, 'backlog', default=0),
            'last_inbound': _field(
                latest_state, 'inflow', 'last_inflow', default=0
            ),
            'history': history,
            'already_submitted': False,
            'submitted_qty': None,
        }
    except Exception:
        _rollback_quietly(db_session)
        raise


def get_participant_current_decision(
    session_id, team_id, role, round_no, tenant_id=None
):
    """Return ``(already_submitted, qty)`` for the caller's own role."""
    if not round_no or int(round_no) < 1:
        return False, None
    from app.core import database
    db_session = database.get_db()
    try:
        _, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        rows = _fetch_round_child_rows(
            db_session,
            't_Decisions',
            session_id,
            actual_tenant,
            team_id=str(team_id),
            round_no=int(round_no),
        )
        for row in rows:
            decision = _decision_dict(row)
            decision_role = decision.get('role')
            if (
                decision_role is not None
                and str(decision_role).lower() == str(role).lower()
            ):
                return True, decision.get('order_qty')
    except Exception:
        _rollback_quietly(db_session)
        raise
    return False, None


def get_leaderboard(session_id, tenant_id=None):
    """Return leaderboard rows ordered by cumulative TotalCost ASC."""
    from app.core import database
    db_session = database.get_db()
    try:
        _, actual_tenant = _load_session_row(db_session, session_id, tenant_id)
        teams = {
            team['team_id']: team
            for team in _teams_for_session(
                db_session, session_id, actual_tenant
            )
        }
        rows = db_session.execute(
            text(
                "SELECT * FROM t_TeamScores "
                "WHERE SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        ).fetchall()

        leaderboard = []
        for row in rows:
            data = _row_to_dict(row) or {}
            team_id = _field(data, 'TeamID', 'TeamId', 'team_id')
            if team_id is None:
                continue
            team_key = str(team_id)
            team = teams.get(team_key, {})
            team_name = (
                team.get('name')
                or _field(data, 'TeamName', 'team_name', 'Name', 'name')
            )
            total_raw = _field(data, 'TotalCost', 'total_cost', default=0)
            service_raw = _field(
                data, 'ServiceLevel', 'service_level', default=0
            )
            try:
                total_cost = float(total_raw or 0)
            except (TypeError, ValueError):
                total_cost = 0.0
            try:
                service_level = float(service_raw or 0)
            except (TypeError, ValueError):
                service_level = 0.0
            leaderboard.append({
                'rank': _field(data, 'Rank', 'rank'),
                'team_id': team_key,
                'team_name': team_name,
                'name': team_name,
                'color_hex': (
                    team.get('color_hex')
                    or _field(data, 'ColorHex', 'color_hex')
                ),
                'total_cost': total_cost,
                'service_level': service_level,
            })

        leaderboard.sort(
            key=lambda item: (
                item['total_cost'],
                -item['service_level'],
                str(item.get('team_name') or ''),
                item['team_id'],
            )
        )
        for index, item in enumerate(leaderboard, start=1):
            try:
                rank = int(item['rank']) if item.get('rank') else index
            except (TypeError, ValueError):
                rank = index
            item['rank'] = rank
        return leaderboard
    except Exception:
        _rollback_quietly(db_session)
        raise


def get_round_chart_data(session_id, tenant_id=None):
    """Return structured Chart.js series for round costs, service levels,
    order/demand history and bullwhip variance ratios.
    """
    from app.core import database
    db_session = database.get_db()
    try:
        session_data, actual_tenant = _load_session_row(
            db_session, session_id, tenant_id
        )
        teams = _teams_for_session(db_session, session_id, actual_tenant)
        try:
            scenario = engine.normalize_scenario(
                _load_scenario_config(db_session, session_data, actual_tenant)
            )
        except LookupError:
            scenario = engine.normalize_scenario({})
        cost_rows = _fetch_round_child_rows(
            db_session, 't_RoundCosts', session_id, actual_tenant
        )

        round_set = set()
        cost_map = {}
        for row in cost_rows:
            data = _row_to_dict(row) or {}
            team_id = _field(data, 'TeamID', 'TeamId', 'team_id')
            round_no = _field(data, 'RoundNo', 'RoundNumber', 'round_no')
            if team_id is None or round_no is None:
                continue
            try:
                round_no = int(round_no)
            except (TypeError, ValueError):
                continue
            round_set.add(round_no)
            cost_map[(str(team_id), round_no)] = _cost_breakdown_from_row(row)

        # Latest saved state per team gives orders vs demand history for the
        # bullwhip chart; all states feed the inventory/backlog series.
        latest_state_by_team = {}
        states_by_team_round = {}
        state_rows = _fetch_round_child_rows(
            db_session, 't_RoundStates', session_id, actual_tenant
        )
        for row in state_rows:
            data = _row_to_dict(row) or {}
            team_id = _field(data, 'TeamID', 'TeamId', 'team_id')
            if team_id is None:
                continue
            try:
                row_round_no = int(
                    _field(
                        data, 'RoundNo', 'RoundNumber', 'round_no',
                        default=0,
                    )
                    or 0
                )
            except (TypeError, ValueError):
                row_round_no = 0
            team_key = str(team_id)
            state = _parse_json(
                _field(data, 'StateJson', 'StateJSON', 'state_json'),
                None,
            )
            if not isinstance(state, dict):
                continue
            round_no = row_round_no
            if state.get('round') is not None:
                try:
                    round_no = int(state.get('round'))
                except (TypeError, ValueError):
                    round_no = row_round_no
            states_by_team_round.setdefault(team_key, {})[round_no] = state
            previous = latest_state_by_team.get(team_key)
            if previous is None or round_no >= previous[0]:
                latest_state_by_team[team_key] = (round_no, state)

        # Per-role order history from t_Decisions + t_Rounds.
        decision_rows = _fetch_round_child_rows(
            db_session, 't_Decisions', session_id, actual_tenant
        )
        decisions_by_team = {}
        for row in decision_rows:
            decision = _decision_dict(row)
            team_id = decision.get('team_id')
            role = _canonical_role(decision.get('role'))
            if team_id is None or role is None:
                continue
            try:
                round_no = int(decision.get('round_no') or 0)
            except (TypeError, ValueError):
                round_no = 0
            if round_no < 1:
                continue
            try:
                qty = float(decision.get('order_qty') or 0)
            except (TypeError, ValueError):
                qty = 0.0
            decisions_by_team.setdefault(str(team_id), {}).setdefault(
                round_no, {}
            )[role] = qty

        rounds = sorted(round_set)
        datasets = []
        order_demand = {}
        bullwhip_teams = {}
        for team in teams:
            team_id = team['team_id']
            holding = []
            backlog = []
            total = []
            service = []
            cumulative = []
            running = 0.0
            for round_no in rounds:
                values = cost_map.get((team_id, round_no), {
                    'holding_cost': 0.0,
                    'backlog_cost': 0.0,
                    'total_cost': 0.0,
                    'service_level': 0.0,
                })
                holding.append(values['holding_cost'])
                backlog.append(values['backlog_cost'])
                total.append(values['total_cost'])
                service.append(values['service_level'])
                running += values['total_cost']
                cumulative.append(running)

            state = latest_state_by_team.get(team_id, (0, None))[1]
            history = state.get('history') if isinstance(state, dict) else []
            if not isinstance(history, list):
                history = []
            od_rounds = []
            orders_total = []
            history_orders_by_role = {role: [] for role in engine.ROLES}
            history_demand = []
            for index, entry in enumerate(history, start=1):
                if not isinstance(entry, dict):
                    continue
                try:
                    entry_round = int(entry.get('round', index))
                except (TypeError, ValueError):
                    entry_round = index
                od_rounds.append(entry_round)
                orders_placed = entry.get('orders_placed') or {}
                if not isinstance(orders_placed, dict):
                    orders_placed = {}
                total_order = 0.0
                for role in engine.ROLES:
                    role_qty = orders_placed.get(role, 0) or 0
                    try:
                        role_qty = float(role_qty)
                    except (TypeError, ValueError):
                        role_qty = 0.0
                    history_orders_by_role[role].append(role_qty)
                    total_order += role_qty
                orders_total.append(total_order)
                try:
                    history_demand.append(
                        float(entry.get('customer_demand', 0) or 0)
                    )
                except (TypeError, ValueError):
                    history_demand.append(0.0)

            debrief_rounds = sorted(set(rounds) | set(od_rounds))
            if not debrief_rounds:
                debrief_rounds = list(range(1, len(od_rounds) + 1))
            team_decisions = decisions_by_team.get(str(team_id), {})
            has_decisions = bool(team_decisions)
            orders_by_role = {role: [] for role in engine.ROLES}
            demand_series = []
            inventory_series = []
            backlog_series = []
            team_states = states_by_team_round.get(str(team_id), {})
            for round_no in debrief_rounds:
                for role in engine.ROLES:
                    if has_decisions:
                        value = team_decisions.get(round_no, {}).get(role, 0.0)
                    else:
                        try:
                            idx = od_rounds.index(round_no)
                        except ValueError:
                            idx = round_no - 1
                        source = history_orders_by_role.get(role) or []
                        value = source[idx] if 0 <= idx < len(source) else 0.0
                    orders_by_role[role].append(float(value or 0.0))
                demand_value = engine._customer_demand(scenario, round_no)
                demand_series.append(float(demand_value or 0.0))
                state = team_states.get(round_no) or {}
                state_roles = (
                    state.get('roles') if isinstance(state, dict) else {}
                )
                inv_total = 0.0
                backlog_total = 0.0
                if isinstance(state_roles, dict):
                    for role in engine.ROLES:
                        role_state = {}
                        for key, value in state_roles.items():
                            if str(key).lower() == role.lower() and isinstance(
                                value, dict
                            ):
                                role_state = value
                                break
                        inv_hist = role_state.get('inventory_history')
                        if isinstance(inv_hist, list) and inv_hist:
                            inv_total += float(inv_hist[-1] or 0)
                        else:
                            inv_total += float(role_state.get('inventory') or 0)
                        backlog_hist = role_state.get('backlog_history')
                        if isinstance(backlog_hist, list) and backlog_hist:
                            backlog_total += float(backlog_hist[-1] or 0)
                        else:
                            backlog_total += float(
                                role_state.get('backlog') or 0
                            )
                inventory_series.append(inv_total)
                backlog_series.append(backlog_total)
            role_totals = [
                sum(orders_by_role[role][idx]
                    for role in engine.ROLES)
                for idx in range(len(debrief_rounds))
            ]

            demand_variance = (
                float(pvariance(demand_series))
                if len(demand_series) > 1 else 0.0
            )
            bullwhip_ratio = {}
            role_variances = {}
            for role in engine.ROLES:
                series = orders_by_role.get(role) or []
                role_var = (
                    float(pvariance(series)) if len(series) > 1 else 0.0
                )
                role_variances[role] = role_var
                bullwhip_ratio[role] = (
                    role_var / demand_variance
                    if demand_variance > 0 else 0.0
                )

            order_demand[team_id] = {
                'team_id': team_id,
                'team_name': team['name'],
                'color_hex': team.get('color_hex'),
                'rounds': debrief_rounds,
                'labels': [f'Round {r}' for r in debrief_rounds],
                'orders': role_totals,
                'demand': demand_series,
                'inventory': inventory_series,
                'backlog': backlog_series,
                'orders_by_role': orders_by_role,
                'bullwhip_ratio': bullwhip_ratio,
                'demand_variance': demand_variance,
            }
            bullwhip_teams[team_id] = {
                'team_id': team_id,
                'team_name': team['name'],
                'color_hex': team.get('color_hex'),
                'rounds': debrief_rounds,
                'orders_by_role': orders_by_role,
                'demand': demand_series,
                'ratios': bullwhip_ratio,
                'variances': role_variances,
                'demand_variance': demand_variance,
            }
            datasets.append({
                'label': team['name'],
                'team_id': team_id,
                'color_hex': team.get('color_hex'),
                'data': total,
                'total_cost': total,
                'holding_cost': holding,
                'backlog_cost': backlog,
                'service_level': service,
                'cumulative_cost': cumulative,
                'orders': role_totals,
                'demand': demand_series,
                'inventory': inventory_series,
                'backlog': backlog_series,
                'orders_by_role': orders_by_role,
                'bullwhip_ratio': bullwhip_ratio,
            })

        return {
            'session_id': str(session_id),
            'rounds': rounds,
            'labels': [f'Round {round_no}' for round_no in rounds],
            'datasets': datasets,
            'teams': teams,
            'order_demand': order_demand,
            'bullwhip': {
                'roles': list(engine.ROLES),
                'teams': bullwhip_teams,
            },
        }
    except Exception:
        _rollback_quietly(db_session)
        raise
