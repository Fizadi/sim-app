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

from sqlalchemy import text

from app.modules.beer_game import engine

logger = logging.getLogger(__name__)

DEFAULT_TENANT_ID = 1
SUPER_ADMIN_TENANT_ID = 0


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


def _first_column(columns_lower, candidates):
    for candidate in candidates:
        match = columns_lower.get(str(candidate).lower())
        if match is not None:
            return match
    return None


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
        'round_no': _field(data, 'RoundNo', 'round_no'),
        'status': _field(data, 'Status', 'status'),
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
    return _scenario_config_from_dict(selected)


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
    existing = db_session.execute(
        text(
            "SELECT * FROM t_Rounds "
            "WHERE SessionID = :session_id AND RoundNo = :round_no "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {
            'session_id': str(session_id),
            'round_no': int(round_no),
            'tenant_id': tenant_id,
        },
    ).first()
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
):
    """Create a Draft game session for the given tenant.

    Loads a visible GameDefinition (tenant or global NULL) and Scenario
    (tenant or global 0), then inserts t_GameSessions with a UUID SessionID,
    status 'Draft' and CurrentRound 0.
    """
    tenant_id = _normalize_tenant(tenant_id)
    if not game_def_code or not scenario_code:
        raise ValueError('game_def_code_and_scenario_code_required')

    from app.core import database
    db_session = database.get_db()
    try:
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
        _ensure_round(db_session, session_id, actual_tenant, 1, status='Open')

        teams = _teams_for_session(db_session, session_id, actual_tenant)
        for team in teams:
            team_id = team['team_id']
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
            if existing is None:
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
                        (('TeamID', 'TeamId'), team_id),
                        (('RoundNo', 'RoundNumber'), 0),
                        (
                            ('StateJson', 'StateJSON'),
                            _dumps(initial_state),
                        ),
                    ],
                )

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

        payload = {'order_qty': order_qty, 'role': canonical_role}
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
                (('RoundNo', 'RoundNumber'), round_no),
                (('TeamID', 'TeamId'), str(team_id)),
                (
                    ('MemberID', 'MemberId', 'TeamMemberID'),
                    member_id,
                ),
                (('IdempotencyKey',), idempotency_key),
                (('PayloadJson', 'PayloadJSON'), _dumps(payload)),
                (('Role',), canonical_role),
                (('OrderQty', 'Quantity'), order_qty),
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
        return _decision_dict(row)
    except Exception:
        _rollback_quietly(db_session)
        raise


def _apply_round_decisions(
    db_session, state, session_id, team_id, round_no, tenant_id
):
    rows = db_session.execute(
        text(
            "SELECT * FROM t_Decisions "
            "WHERE SessionID = :session_id AND RoundNo = :round_no "
            "AND TeamID = :team_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {
            'session_id': str(session_id),
            'round_no': int(round_no),
            'team_id': str(team_id),
            'tenant_id': tenant_id,
        },
    ).fetchall()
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
    rows = db_session.execute(
        text(
            "SELECT * FROM t_RoundCosts "
            "WHERE SessionID = :session_id "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)"
        ),
        {'session_id': str(session_id), 'tenant_id': tenant_id},
    ).fetchall()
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


def compute_round(session_id, round_no, tenant_id=None):
    """Compute one round for every team, persist states/costs and scores.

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

        config = _load_scenario_config(db_session, session_data, actual_tenant)
        total_rounds = _total_rounds(config)
        teams = _teams_for_session(db_session, session_id, actual_tenant)

        # Idempotent recompute: clear snapshots/costs for this round first.
        for table in ('t_RoundCosts', 't_RoundStates'):
            db_session.execute(
                text(
                    f"DELETE FROM {table} "
                    "WHERE SessionID = :session_id AND RoundNo = :round_no "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0)"
                ),
                {
                    'session_id': str(session_id),
                    'round_no': round_no,
                    'tenant_id': actual_tenant,
                },
            )

        per_team_costs = []
        for team in teams:
            team_id = team['team_id']
            state_rows = db_session.execute(
                text(
                    "SELECT * FROM t_RoundStates "
                    "WHERE SessionID = :session_id AND TeamID = :team_id "
                    "AND RoundNo < :round_no "
                    "AND (TenantID = :tenant_id OR :tenant_id = 0) "
                    "ORDER BY RoundNo DESC"
                ),
                {
                    'session_id': str(session_id),
                    'team_id': team_id,
                    'round_no': round_no,
                    'tenant_id': actual_tenant,
                },
            ).fetchall()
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
                        (
                            ('TotalCost', 'total_cost'),
                            float(score['total_cost']),
                        ),
                        (
                            ('ServiceLevel', 'service_level'),
                            float(score['service_level']),
                        ),
                        (('Rank',), int(rank)),
                    ],
                )

        # Mark computed round complete and advance/open the next round.
        _update_row(
            db_session,
            't_Rounds',
            [(('Status',), 'Completed')],
            "SessionID = :session_id AND RoundNo = :round_no "
            "AND (TenantID = :tenant_id OR :tenant_id = 0)",
            {
                'session_id': str(session_id),
                'round_no': round_no,
                'tenant_id': actual_tenant,
            },
        )

        if round_no < total_rounds:
            next_round = round_no + 1
            _update_row(
                db_session,
                't_GameSessions',
                [
                    (('CurrentRound', 'CurrentRoundNo'), next_round),
                    (('Status',), 'Running'),
                ],
                "SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)",
                {'session_id': str(session_id), 'tenant_id': actual_tenant},
            )
            _ensure_round(
                db_session, session_id, actual_tenant, next_round, status='Open'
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
        summary = _session_dict(session_data)
        round_row = db_session.execute(
            text(
                "SELECT * FROM t_Rounds "
                "WHERE SessionID = :session_id AND RoundNo = :round_no "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {
                'session_id': str(session_id),
                'round_no': summary['current_round'],
                'tenant_id': actual_tenant,
            },
        ).first()
        summary['round'] = _round_dict(round_row) if round_row else None
        summary['teams'] = _teams_for_session(
            db_session, session_id, actual_tenant
        )
        try:
            config = _load_scenario_config(
                db_session, session_data, actual_tenant
            )
            summary['total_rounds'] = _total_rounds(config)
        except LookupError:
            summary['total_rounds'] = None
        return summary
    except Exception:
        _rollback_quietly(db_session)
        raise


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
    """Return structured Chart.js series for round costs and service levels."""
    from app.core import database
    db_session = database.get_db()
    try:
        _, actual_tenant = _load_session_row(db_session, session_id, tenant_id)
        teams = _teams_for_session(db_session, session_id, actual_tenant)
        cost_rows = db_session.execute(
            text(
                "SELECT * FROM t_RoundCosts "
                "WHERE SessionID = :session_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {'session_id': str(session_id), 'tenant_id': actual_tenant},
        ).fetchall()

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

        rounds = sorted(round_set)
        datasets = []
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
            })

        return {
            'session_id': str(session_id),
            'rounds': rounds,
            'labels': [f'Round {round_no}' for round_no in rounds],
            'datasets': datasets,
            'teams': teams,
        }
    except Exception:
        _rollback_quietly(db_session)
        raise
