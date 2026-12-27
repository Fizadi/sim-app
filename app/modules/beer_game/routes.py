# app/modules/beer_game/routes.py
"""HTML dashboard routes for the Beer Game (prefix /beer)."""

from __future__ import annotations

import json
from functools import wraps

from flask import (
    Blueprint,
    abort,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import text

from app.modules.beer_game import engine
from app.modules.beer_game.translations import BEER_TRANSLATIONS
from app.services import beer_board_service, game_service

beer_game_bp = Blueprint('beer_game', __name__)

DEFAULT_TENANT_ID = 1
SUPER_ADMIN_TENANT_ID = 0

TEAM_COLORS = [
    '#e74c3c',
    '#3498db',
    '#2ecc71',
    '#f1c40f',
    '#9b59b6',
]

ROLE_ORDER = {role.lower(): role for role in engine.ROLES}


# ---------------------------------------------------------------------------
# Translation context
# ---------------------------------------------------------------------------

@beer_game_bp.context_processor
def _inject_beer_context():
    from app.core.translation import inject_translations

    context = inject_translations()
    lang = session.get('lang') or 'fa'
    normalized_lang = 'fa' if str(lang).strip().lower().startswith('fa') else 'en'
    fallbacks = BEER_TRANSLATIONS.get(
        normalized_lang, BEER_TRANSLATIONS['en']
    )

    translations = dict(context.get('js_translations') or {})
    for key, value in fallbacks.items():
        if not translations.get(key):
            translations[key] = value
    context['js_translations'] = translations
    context['trans'] = translations
    context['beer_fallbacks'] = fallbacks
    context['lang'] = lang
    context['direction'] = 'rtl' if normalized_lang == 'fa' else 'ltr'
    return context


# ---------------------------------------------------------------------------
# Request helpers / auth decorators
# ---------------------------------------------------------------------------

def _is_authenticated():
    if session.get('user_id') is not None:
        return True
    if session.get('_user_id') is not None:
        return True
    try:
        from flask_login import current_user
        return bool(getattr(current_user, 'is_authenticated', False))
    except Exception:
        return False


def _current_user_id():
    value = session.get('user_id')
    if value is not None:
        return value
    try:
        from flask_login import current_user
        if getattr(current_user, 'is_authenticated', False):
            return getattr(current_user, 'id', None) or current_user.get_id()
    except Exception:
        pass
    return session.get('_user_id')


def _current_tenant_id():
    raw = session.get('tenant_id', DEFAULT_TENANT_ID)
    if raw is None or isinstance(raw, bool):
        return DEFAULT_TENANT_ID
    try:
        tenant_id = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TENANT_ID
    if tenant_id < 0:
        return DEFAULT_TENANT_ID
    return tenant_id


def login_required_html(view):
    """Redirect anonymous users to the login page (HTTP 302)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _is_authenticated():
            next_url = request.full_path if request.query_string else request.path
            return redirect(url_for('auth.login', next=next_url))
        return view(*args, **kwargs)
    return wrapped


def _can_facilitate(session_data, tenant_id, user_id):
    if tenant_id == SUPER_ADMIN_TENANT_ID:
        return True
    facilitator_id = (session_data or {}).get('facilitator_id')
    if facilitator_id is None or user_id is None:
        return False
    return str(facilitator_id) == str(user_id)


def _require_facilitator(session_data, tenant_id, user_id):
    if not _can_facilitate(session_data, tenant_id, user_id):
        abort(403)


# ---------------------------------------------------------------------------
# Row / query helpers (tolerant to minor schema naming differences)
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


def _rollback_quietly(db_session):
    try:
        db_session.rollback()
    except Exception:
        pass


def _page_translations(exclude_dashboard=False):
    """Return sim.beer.* strings for the current language for JS trans.*."""
    lang = session.get('lang') or 'fa'
    normalized = 'fa' if str(lang).strip().lower().startswith('fa') else 'en'
    result = dict(BEER_TRANSLATIONS.get(normalized, BEER_TRANSLATIONS['en']))
    try:
        from app.core.translation import load_translations
        for key, value in (load_translations() or {}).items():
            if str(key).startswith('sim.beer.') and value:
                result[str(key)] = str(value)
    except Exception:
        pass
    if exclude_dashboard:
        result = {
            key: value for key, value in result.items()
            if not key.startswith('sim.beer.dashboard')
        }
    return result


def _rounds_played(status, current_round):
    try:
        current = int(current_round or 0)
    except (TypeError, ValueError):
        current = 0
    status_lower = str(status or '').strip().lower()
    if status_lower in ('draft', '') or current <= 0:
        return 0
    if status_lower == 'completed':
        return current
    return max(current - 1, 0)


def _session_dict_from_row(row):
    data = _row_to_dict(row) or {}
    try:
        current_round = int(
            _field(data, 'CurrentRound', 'CurrentRoundNo', default=0) or 0
        )
    except (TypeError, ValueError):
        current_round = 0
    session_id = _field(data, 'SessionID', 'SessionId', 'session_id')
    try:
        timing = game_service._session_timing_fields(
            data, _field(data, 'TenantID', 'tenant_id')
        )
    except Exception:
        timing = {}
    return {
        'session_id': str(session_id) if session_id is not None else None,
        'tenant_id': _field(data, 'TenantID', 'tenant_id'),
        'facilitator_id': _field(data, 'FacilitatorID', 'facilitator_id'),
        'game_def_id': _field(data, 'GameDefID', 'game_def_id'),
        'scenario_id': _field(data, 'ScenarioID', 'scenario_id'),
        'name_en': _field(data, 'NameEN', 'NameEn', 'name_en'),
        'name_fa': _field(data, 'NameFA', 'NameFa', 'name_fa'),
        'status': _field(data, 'Status', 'status'),
        'current_round': current_round,
        'started_at': _field(data, 'StartedAt', 'started_at'),
        **timing,
    }


def _date_input_value(date_key):
    try:
        date_key = int(date_key)
    except (TypeError, ValueError):
        return str(date_key or '')
    year = date_key // 10000
    month = (date_key // 100) % 100
    day = date_key % 100
    if year < 1900 or month < 1 or month > 12 or day < 1 or day > 31:
        return str(date_key)
    return f'{year:04d}-{month:02d}-{day:02d}'


def _scenario_options(tenant_id):
    from app.core.database import get_db
    db_session = get_db()
    scenarios = []
    try:
        rows = db_session.execute(
            text(
                "SELECT * FROM t_Scenarios "
                "WHERE (TenantID = :tenant_id OR TenantID = 0)"
            ),
            {'tenant_id': tenant_id},
        ).fetchall()
        by_code = {}
        for row in rows:
            data = _row_to_dict(row) or {}
            code = _field(data, 'Code', 'ScenarioCode', 'code')
            if not code:
                continue
            code = str(code)
            scenario_tenant = _field(data, 'TenantID', 'tenant_id')
            name_en = _field(
                data, 'NameEN', 'NameEn', 'TitleEN', 'Title', 'Name', 'name'
            ) or code
            name_fa = _field(
                data, 'NameFA', 'NameFa', 'TitleFA', 'NameLocal'
            ) or name_en
            option = {
                'code': code,
                'name_en': str(name_en),
                'name_fa': str(name_fa),
                'tenant_id': scenario_tenant,
            }
            existing = by_code.get(code)
            if existing is None or (
                scenario_tenant == tenant_id
                and existing.get('tenant_id') != tenant_id
            ):
                by_code[code] = option
        scenarios = sorted(by_code.values(), key=lambda item: item['code'])
    except Exception:
        _rollback_quietly(db_session)
        scenarios = []
    return scenarios


def _default_game_def_code(tenant_id):
    from app.core.database import get_db
    db_session = get_db()
    try:
        rows = db_session.execute(
            text(
                "SELECT * FROM t_GameDefinitions "
                "WHERE (TenantID = :tenant_id OR TenantID IS NULL "
                "OR TenantID = 0)"
            ),
            {'tenant_id': tenant_id},
        ).fetchall()
        for row in rows:
            data = _row_to_dict(row) or {}
            if _field(data, 'TenantID', 'tenant_id') == tenant_id:
                code = _field(data, 'Code', 'GameDefCode', 'code')
                if code:
                    return str(code)
        for row in rows:
            data = _row_to_dict(row) or {}
            code = _field(data, 'Code', 'GameDefCode', 'code')
            if code:
                return str(code)
    except Exception:
        _rollback_quietly(db_session)
    return 'BEER'


def _list_tenant_sessions(tenant_id, user_id):
    from app.core.database import get_db
    db_session = get_db()
    try:
        if tenant_id == SUPER_ADMIN_TENANT_ID:
            rows = db_session.execute(
                text(
                    "SELECT * FROM t_GameSessions "
                    "WHERE (TenantID = :tenant_id OR :tenant_id = 0)"
                ),
                {'tenant_id': tenant_id},
            ).fetchall()
        else:
            rows = db_session.execute(
                text(
                    "SELECT * FROM t_GameSessions "
                    "WHERE (TenantID = :tenant_id OR :tenant_id = 0) "
                    "AND FacilitatorID = :user_id"
                ),
                {'tenant_id': tenant_id, 'user_id': user_id},
            ).fetchall()
    except Exception:
        _rollback_quietly(db_session)
        return []

    cards = []
    for row in rows:
        base = _session_dict_from_row(row)
        session_id = base.get('session_id')
        if not session_id:
            continue
        summary = base
        try:
            summary = game_service.get_session(session_id, tenant_id=tenant_id)
        except Exception:
            _rollback_quietly(db_session)
        teams = summary.get('teams') or []
        best_team = None
        try:
            leaderboard = game_service.get_leaderboard(
                session_id, tenant_id=tenant_id
            )
            if leaderboard:
                best_team = leaderboard[0].get('team_name')
        except Exception:
            _rollback_quietly(db_session)
        name = summary.get('name_fa') if (
            (session.get('lang') or 'fa') == 'fa'
        ) else summary.get('name_en')
        name = name or summary.get('name_en') or summary.get('name_fa')
        cards.append({
            'session': summary,
            'session_id': session_id,
            'name': name or session_id,
            'name_en': summary.get('name_en') or '',
            'name_fa': summary.get('name_fa') or '',
            'status': summary.get('status') or 'Draft',
            'teams_count': len(teams),
            'rounds_played': _rounds_played(
                summary.get('status'), summary.get('current_round')
            ),
            'best_team': best_team,
            'current_round': summary.get('current_round') or 0,
            'total_rounds': summary.get('total_rounds'),
        })
    cards.sort(key=lambda card: str(card['session_id']), reverse=True)
    return cards


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@beer_game_bp.route('/', strict_slashes=False, methods=['GET'])
@login_required_html
def sessions_list():
    tenant_id = _current_tenant_id()
    user_id = _current_user_id()
    sessions = _list_tenant_sessions(tenant_id, user_id)
    return render_template(
        'beer/sessions_list.html',
        sessions=sessions,
        tenant_id=tenant_id,
    )


@beer_game_bp.route('/sessions/new', methods=['GET', 'POST'])
@login_required_html
def session_new():
    tenant_id = _current_tenant_id()
    user_id = _current_user_id()
    scenarios = _scenario_options(tenant_id)
    default_game_def_code = _default_game_def_code(tenant_id)
    lang = session.get('lang') or 'fa'
    normalized_lang = 'fa' if str(lang).strip().lower().startswith('fa') else 'en'
    fallbacks = BEER_TRANSLATIONS.get(
        normalized_lang, BEER_TRANSLATIONS['en']
    )

    from app.core.date_helpers import today_datekey
    from app.core.tz import get_tenant_timezone

    tenant_tz = get_tenant_timezone(tenant_id)
    default_date_key = today_datekey(tz_name=tenant_tz)
    default_date_input = _date_input_value(default_date_key)
    form_data = {
        'scenario_code': request.form.get('scenario_code', ''),
        'teams_count': request.form.get('teams_count', '2'),
        'name_en': request.form.get('name_en', ''),
        'name_fa': request.form.get('name_fa', ''),
        'session_date_key': (
            request.form.get('session_date_key') or default_date_input
        ),
        'start_time_local': (
            request.form.get('start_time_local') or '09:00'
        ),
        'duration_minutes': (
            request.form.get('duration_minutes')
            if request.form.get('duration_minutes') is not None
            else '600'
        ),
        'per_round_seconds': (
            request.form.get('per_round_seconds')
            if request.form.get('per_round_seconds') is not None
            else '0'
        ),
    }
    error = None

    if request.method == 'POST':
        scenario_code = (form_data['scenario_code'] or '').strip()
        name_en = (form_data['name_en'] or '').strip()
        name_fa = (form_data['name_fa'] or '').strip()
        session_date_value = (
            form_data['session_date_key'] or ''
        ).strip() or default_date_input
        start_time_value = (
            form_data['start_time_local'] or ''
        ).strip() or '09:00'
        try:
            teams_count = int(form_data['teams_count'] or '2')
        except (TypeError, ValueError):
            teams_count = 2
        teams_count = max(1, min(5, teams_count))
        game_def_code = (
            request.form.get('game_def_code') or default_game_def_code
        ).strip() or 'BEER'

        if not scenario_code:
            error = 'scenario_required'
        else:
            try:
                created = game_service.create_session(
                    tenant_id=tenant_id,
                    facilitator_id=user_id,
                    game_def_code=game_def_code,
                    scenario_code=scenario_code,
                    name_en=name_en,
                    name_fa=name_fa,
                    session_date_key=session_date_value,
                    start_time_local=start_time_value,
                    duration_minutes=form_data['duration_minutes'],
                    per_round_seconds=form_data['per_round_seconds'],
                )
                team_pattern = fallbacks.get(
                    'sim.beer.default_team_name', 'Team {n}'
                )
                for index in range(teams_count):
                    team_name = team_pattern.replace(
                        '{n}', str(index + 1)
                    )
                    game_service.add_team(
                        created['session_id'],
                        team_name,
                        TEAM_COLORS[index % len(TEAM_COLORS)],
                        tenant_id=tenant_id,
                    )
                return redirect(
                    url_for(
                        'beer_game.session_dashboard',
                        session_id=created['session_id'],
                    )
                )
            except (LookupError, ValueError) as exc:
                error = str(exc).strip("'\"") or 'invalid_request'

    return render_template(
        'beer/session_new.html',
        scenarios=scenarios,
        default_game_def_code=default_game_def_code,
        form_data=form_data,
        error=error,
        tenant_id=tenant_id,
        tenant_timezone=tenant_tz,
        default_date_input=default_date_input,
    ), (400 if error and request.method == 'POST' else 200)


@beer_game_bp.route('/sessions/<session_id>', methods=['GET'])
@login_required_html
def session_dashboard(session_id):
    tenant_id = _current_tenant_id()
    user_id = _current_user_id()
    try:
        summary = game_service.get_session(session_id, tenant_id=tenant_id)
    except LookupError:
        abort(404)
    _require_facilitator(summary, tenant_id, user_id)

    leaderboard = game_service.get_leaderboard(
        session_id, tenant_id=tenant_id
    )
    chart_data = game_service.get_round_chart_data(
        session_id, tenant_id=tenant_id
    )
    board_data = beer_board_service.get_board_data(
        session_id, tenant_id=tenant_id, participant=False
    )
    readiness = board_data.get('readiness') or {}

    teams = summary.get('teams') or []
    teams_count = len(teams)
    chart_rounds = chart_data.get('rounds') or []
    rounds_played = (
        len(chart_rounds)
        if chart_rounds
        else _rounds_played(summary.get('status'), summary.get('current_round'))
    )

    costs = [
        float(row.get('total_cost') or 0) for row in leaderboard
    ]
    service_levels = [
        float(row.get('service_level') or 0) for row in leaderboard
    ]
    best_total_cost = min(costs) if costs else None
    average_service_level = (
        sum(service_levels) / len(service_levels)
        if service_levels
        else None
    )

    last_round_cost_by_team = {}
    for dataset in chart_data.get('datasets') or []:
        team_id = dataset.get('team_id')
        series = dataset.get('data') or []
        if team_id is not None and series:
            last_round_cost_by_team[str(team_id)] = series[-1]
        elif team_id is not None:
            last_round_cost_by_team[str(team_id)] = None

    current_round = summary.get('current_round') or 0
    status = summary.get('status') or 'Draft'
    total_rounds = summary.get('total_rounds')
    if total_rounds is None:
        total_rounds = chart_rounds[-1] if chart_rounds else current_round
    next_round_number = (
        current_round
        if str(status).lower() in ('running', 'expired')
        else None
    )

    return render_template(
        'beer/session_dashboard.html',
        session_data=summary,
        session_id=str(summary.get('session_id') or session_id),
        teams=teams,
        teams_count=teams_count,
        rounds_played=rounds_played,
        best_total_cost=best_total_cost,
        average_service_level=average_service_level,
        leaderboard=leaderboard,
        last_round_cost_by_team=last_round_cost_by_team,
        chart_data=chart_data,
        board_data=board_data,
        readiness=readiness,
        current_round=current_round,
        total_rounds=total_rounds,
        status=status,
        next_round_number=next_round_number,
        tenant_id=tenant_id,
    )


def _find_participant_membership(
    session_id, user_id, tenant_id, teams
):
    from app.core.database import get_db
    db_session = get_db()
    try:
        rows = db_session.execute(
            text(
                "SELECT tm.*, t.Name AS TeamName, t.ColorHex AS TeamColorHex "
                "FROM t_TeamMembers tm "
                "JOIN t_Teams t ON t.TeamID = tm.TeamID "
                "AND t.TenantID = tm.TenantID "
                "WHERE t.SessionID = :session_id "
                "AND tm.UserID = :user_id "
                "AND (t.TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {
                'session_id': str(session_id),
                'user_id': user_id,
                'tenant_id': tenant_id,
            },
        ).fetchall()
        if rows:
            data = _row_to_dict(rows[0]) or {}
            return {
                'team_id': str(
                    _field(data, 'TeamID', 'TeamId', 'team_id') or ''
                ),
                'member_id': _field(
                    data,
                    'TeamMemberID', 'TeamMemberId', 'MemberID',
                    'MemberId', 'member_id',
                ),
                'role_in_team': _field(
                    data, 'RoleInTeam', 'Role', 'role_in_team'
                ),
                'team_name': _field(
                    data, 'TeamName', 'team_name', 'Name'
                ),
                'color_hex': _field(
                    data, 'TeamColorHex', 'ColorHex', 'color_hex'
                ),
            }
    except Exception:
        _rollback_quietly(db_session)
    return None


def _participant_state_and_history(
    session_id, team_id, role, tenant_id
):
    from app.core.database import get_db
    db_session = get_db()
    state_rows = []
    cost_rows = []
    already_submitted = False
    submitted_qty = None

    try:
        state_rows = db_session.execute(
            text(
                "SELECT * FROM t_RoundStates "
                "WHERE SessionID = :session_id AND TeamID = :team_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {
                'session_id': str(session_id),
                'team_id': str(team_id),
                'tenant_id': tenant_id,
            },
        ).fetchall()
    except Exception:
        _rollback_quietly(db_session)

    try:
        cost_rows = db_session.execute(
            text(
                "SELECT * FROM t_RoundCosts "
                "WHERE SessionID = :session_id AND TeamID = :team_id "
                "AND (TenantID = :tenant_id OR :tenant_id = 0)"
            ),
            {
                'session_id': str(session_id),
                'team_id': str(team_id),
                'tenant_id': tenant_id,
            },
        ).fetchall()
    except Exception:
        _rollback_quietly(db_session)

    states_by_round = {}
    for row in state_rows:
        data = _row_to_dict(row) or {}
        try:
            round_no = int(
                _field(data, 'RoundNo', 'RoundNumber', 'round_no') or 0
            )
        except (TypeError, ValueError):
            continue
        state = _parse_json(
            _field(data, 'StateJson', 'StateJSON', 'state_json'), None
        )
        if isinstance(state, dict):
            states_by_round[round_no] = state

    costs_by_round = {}
    for row in cost_rows:
        data = _row_to_dict(row) or {}
        try:
            round_no = int(
                _field(data, 'RoundNo', 'RoundNumber', 'round_no') or 0
            )
        except (TypeError, ValueError):
            continue
        cost_json = _parse_json(
            _field(data, 'CostJson', 'CostJSON', 'cost_json'), {}
        ) or {}
        total_raw = _field(
            data, 'TotalCost', 'total_cost',
            default=cost_json.get('total_cost', 0),
        )
        try:
            costs_by_round[round_no] = float(total_raw or 0)
        except (TypeError, ValueError):
            costs_by_round[round_no] = 0.0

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
        order = _field(role_state, 'last_order', default=None)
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
        'already_submitted': already_submitted,
        'submitted_qty': submitted_qty,
    }


def _participant_current_decision(
    session_id, team_id, role, round_no, tenant_id
):
    if not round_no or round_no < 1:
        return False, None
    from app.core.database import get_db
    db_session = get_db()
    try:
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
            data = _row_to_dict(row) or {}
            payload = _parse_json(
                _field(
                    data, 'PayloadJson', 'PayloadJSON', 'payload_json'
                ),
                {},
            ) or {}
            if not isinstance(payload, dict):
                payload = {}
            decision_role = payload.get('role') or _field(
                data, 'Role', 'role'
            )
            if (
                decision_role is not None
                and str(decision_role).lower() == str(role).lower()
            ):
                qty = payload.get('order_qty')
                if qty is None:
                    qty = _field(data, 'OrderQty', 'order_qty')
                return True, qty
    except Exception:
        _rollback_quietly(db_session)
    return False, None


@beer_game_bp.route('/sessions/<session_id>/play', methods=['GET'])
@login_required_html
def session_play(session_id):
    tenant_id = _current_tenant_id()
    user_id = _current_user_id()
    try:
        summary = game_service.get_session(session_id, tenant_id=tenant_id)
    except LookupError:
        abort(404)

    teams = summary.get('teams') or []
    membership = _find_participant_membership(
        session_id, user_id, tenant_id, teams
    )

    if membership is None:
        # Facilitators and Super Admins may open a participant view for
        # inspection (optional ?team_id= / ?role=), regular users cannot.
        if _can_facilitate(summary, tenant_id, user_id) and teams:
            selected_team = None
            requested_team_id = request.args.get('team_id')
            for team in teams:
                if requested_team_id and str(team.get('team_id')) == str(
                    requested_team_id
                ):
                    selected_team = team
                    break
            if selected_team is None:
                selected_team = teams[0]
            requested_role = (request.args.get('role') or 'Retailer').strip()
            canonical_role = ROLE_ORDER.get(
                requested_role.lower()
            )
            if canonical_role is None:
                canonical_role = 'Retailer'
            membership = {
                'team_id': str(selected_team.get('team_id') or ''),
                'member_id': None,
                'role_in_team': canonical_role,
                'team_name': selected_team.get('name'),
                'color_hex': selected_team.get('color_hex'),
            }
        else:
            abort(403)

    team_id = membership['team_id']
    raw_role = membership.get('role_in_team') or 'Retailer'
    role = ROLE_ORDER.get(str(raw_role).strip().lower(), raw_role)
    team_name = membership.get('team_name')
    if not team_name:
        for team in teams:
            if str(team.get('team_id')) == str(team_id):
                team_name = team.get('name')
                break
    if not team_name:
        team_name = ''

    state_info = game_service.get_participant_state_and_history(
        session_id, team_id, role, tenant_id
    )
    current_round = summary.get('current_round') or 0
    already_submitted, submitted_qty = (
        game_service.get_participant_current_decision(
            session_id, team_id, role, current_round, tenant_id
        )
    )
    state_info['already_submitted'] = already_submitted
    state_info['submitted_qty'] = submitted_qty

    decision_round = current_round if current_round > 0 else 1
    board_data = beer_board_service.get_board_data(
        session_id,
        tenant_id=tenant_id,
        team_id=team_id,
        role=role,
        participant=True,
    )

    return render_template(
        'beer/session_play.html',
        session_data=summary,
        session_id=str(summary.get('session_id') or session_id),
        team_id=team_id,
        team_name=team_name,
        team_color=membership.get('color_hex') or '#2c3e50',
        member_id=membership.get('member_id'),
        role=role,
        role_key=str(role).lower(),
        current_round=current_round,
        total_rounds=summary.get('total_rounds'),
        status=summary.get('status') or 'Draft',
        inventory=state_info['inventory'],
        backlog=state_info['backlog'],
        last_inbound=state_info['last_inbound'],
        history=state_info['history'],
        board_data=board_data,
        already_submitted=already_submitted,
        submitted_qty=submitted_qty,
        decision_round=decision_round,
        play_trans=_page_translations(exclude_dashboard=True),
        tenant_id=tenant_id,
    )
