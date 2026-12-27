# app/modules/beer_game/api.py
"""JSON API for the Beer Game (prefix /api/beer).

Every endpoint is authentication-gated and scoped to the tenant stored in
``session['tenant_id']`` (default 1). Super Admin scope (``0``) can read
across tenants via the ``(TenantID = :tenant_id OR :tenant_id = 0)`` rule.
"""

from functools import wraps

from flask import Blueprint, current_app, jsonify, request, session

from app.modules.auth import service as auth_service
from app.services import beer_board_service, game_service

beer_game_api_bp = Blueprint('beer_game_api', __name__)

DEFAULT_TENANT_ID = auth_service.DEFAULT_TENANT_ID


# ---------------------------------------------------------------------------
# Request helpers / decorators
# ---------------------------------------------------------------------------

def _error_response(error, status):
    return jsonify({'ok': False, 'error': error}), status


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


def _json_payload():
    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form.to_dict() if request.form else {}
    return payload if isinstance(payload, dict) else None


def _session_response(session_data, extra=None, status=200):
    body = {'ok': True, 'session': session_data}
    if isinstance(session_data, dict):
        for key in (
            'session_id',
            'tenant_id',
            'facilitator_id',
            'game_def_id',
            'scenario_id',
            'name_en',
            'name_fa',
            'status',
            'current_round',
            'started_at',
            'round',
            'teams',
            'total_rounds',
            'require_all_teams',
            'role_rotation',
            'shock',
            'participant',
            'session_date_key',
            'start_time_local',
            'duration_minutes',
            'per_round_seconds',
            'scheduled_end_utc',
            'time_zone_iana',
            'time_zone_label',
            'server_now_utc',
            'is_expired',
        ):
            if key in session_data:
                body[key] = session_data[key]
    if extra:
        body.update(extra)
    return jsonify(body), status


def _access_context(session_id, tenant_id):
    """Return ``(summary, is_facilitator, membership)`` for the caller."""
    summary = game_service.get_session(session_id, tenant_id=tenant_id)
    user_id = _current_user_id()
    is_fac = game_service.is_facilitator(summary, tenant_id, user_id)
    membership = None
    if not is_fac:
        membership = game_service.get_team_membership(
            session_id, user_id, tenant_id=tenant_id
        )
    return summary, is_fac, membership


def _facilitator_gate(session_id, tenant_id):
    summary = game_service.get_session(session_id, tenant_id=tenant_id)
    if not game_service.is_facilitator(
        summary, tenant_id, _current_user_id()
    ):
        return summary, _error_response('facilitator_only', 403)
    return summary, None


def _limited_participant_chart(chart_data, membership):
    """Filter chart data to the participant's own team and role."""
    if not membership:
        return {
            'session_id': chart_data.get('session_id'),
            'rounds': [],
            'labels': [],
            'datasets': [],
            'teams': [],
            'order_demand': {},
            'bullwhip': {'roles': [], 'teams': {}},
        }
    team_id = str(membership.get('team_id') or '')
    role_lookup = {
        role.lower(): role for role in ('Retailer', 'Wholesaler',
                                        'Distributor', 'Factory')
    }
    own_role = role_lookup.get(
        str(membership.get('role_in_team') or '').strip().lower()
    )

    def _limit_orders(entry):
        restricted = dict(entry or {})
        orders_by_role = entry.get('orders_by_role') or {}
        series = []
        if own_role:
            for key, value in orders_by_role.items():
                if str(key).lower() == own_role.lower():
                    series = list(value or [])
                    break
        restricted['orders_by_role'] = {own_role: series} if own_role else {}
        restricted['orders'] = series
        if 'bullwhip_ratio' in restricted:
            ratios = entry.get('bullwhip_ratio') or {}
            restricted['bullwhip_ratio'] = (
                {own_role: ratios.get(own_role, 0.0)}
                if own_role else {}
            )
        if 'ratios' in restricted:
            ratios = entry.get('ratios') or {}
            restricted['ratios'] = (
                {own_role: ratios.get(own_role, 0.0)}
                if own_role else {}
            )
        if 'variances' in restricted:
            variances = entry.get('variances') or {}
            restricted['variances'] = (
                {own_role: variances.get(own_role, 0.0)}
                if own_role else {}
            )
        return restricted

    datasets = [
        _limit_orders(dataset)
        for dataset in (chart_data.get('datasets') or [])
        if str(dataset.get('team_id')) == team_id
    ]
    teams = [
        team for team in (chart_data.get('teams') or [])
        if str(team.get('team_id')) == team_id
    ]
    order_demand_source = chart_data.get('order_demand') or {}
    order_demand = {}
    if team_id in order_demand_source:
        order_demand[team_id] = _limit_orders(
            order_demand_source[team_id]
        )
    else:
        for key, value in order_demand_source.items():
            if str(key) == team_id:
                order_demand[team_id] = _limit_orders(value)
    bullwhip_source = chart_data.get('bullwhip') or {}
    bullwhip_teams_source = bullwhip_source.get('teams') or {}
    own_bullwhip = None
    for key, value in bullwhip_teams_source.items():
        if str(key) == team_id:
            own_bullwhip = _limit_orders(value)
            break
    bullwhip = {
        'roles': [own_role] if own_role else [],
        'teams': {team_id: own_bullwhip} if own_bullwhip else {},
    }
    return {
        'session_id': chart_data.get('session_id'),
        'rounds': chart_data.get('rounds') or [],
        'labels': chart_data.get('labels') or [],
        'datasets': datasets,
        'teams': teams,
        'order_demand': order_demand,
        'bullwhip': bullwhip,
    }


def auth_required(view):
    """Gate an endpoint on an authenticated session (JSON 401 otherwise)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _is_authenticated():
            return _error_response('authentication_required', 401)
        return view(*args, **kwargs)
    return wrapped


def handle_service_errors(view):
    """Map service exceptions to the standard error envelope."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except LookupError as exc:
            message = str(exc).strip("'\"") or 'not_found'
            return _error_response(message, 404)
        except PermissionError as exc:
            message = str(exc).strip("'\"") or 'forbidden'
            return _error_response(message, 403)
        except ValueError as exc:
            message = str(exc).strip("'\"") or 'invalid_request'
            return _error_response(message, 400)
        except Exception as exc:
            current_app.logger.exception('Beer Game API error: %s', exc)
            return _error_response('internal_error', 500)
    return wrapped


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@beer_game_api_bp.route('/sessions', methods=['POST'])
@auth_required
@handle_service_errors
def create_session():
    payload = _json_payload()
    if payload is None:
        return _error_response('invalid_payload', 400)

    tenant_id = _current_tenant_id()
    facilitator_id = payload.get('facilitator_id')
    if facilitator_id is None:
        facilitator_id = _current_user_id()

    game_def_code = (
        payload.get('game_def_code')
        or payload.get('game_def')
        or payload.get('gameDefCode')
    )
    scenario_code = (
        payload.get('scenario_code')
        or payload.get('scenario')
        or payload.get('scenarioCode')
    )
    name_en = payload.get('name_en') or payload.get('nameEn') or ''
    name_fa = payload.get('name_fa') or payload.get('nameFa') or ''

    timing_payload = payload.get('timing')
    if not isinstance(timing_payload, dict):
        timing_payload = {}

    def _timing_value(candidates, default=None):
        for source in (payload, timing_payload):
            for candidate in candidates:
                if candidate in source and source[candidate] is not None \
                        and source[candidate] != '':
                    return source[candidate]
        return default

    session_date_key = _timing_value(
        ('session_date_key', 'SessionDateKey', 'sessionDateKey', 'date')
    )
    start_time_local = _timing_value(
        ('start_time_local', 'StartTimeLocal', 'startTimeLocal',
         'start_time')
    )
    duration_minutes = _timing_value(
        ('duration_minutes', 'DurationMinutes', 'durationMinutes',
         'duration'),
        600,
    )
    per_round_seconds = _timing_value(
        ('per_round_seconds', 'PerRoundSeconds', 'perRoundSeconds',
         'per_round'),
        0,
    )

    raw_teams = payload.get('teams')
    if raw_teams is None:
        raw_teams = payload.get('team_names', [])
    if not isinstance(raw_teams, list):
        return _error_response('invalid_teams', 400)

    normalized_teams = []
    for raw_team in raw_teams:
        if isinstance(raw_team, str):
            raw_team = {'name': raw_team}
        if not isinstance(raw_team, dict):
            return _error_response('invalid_teams', 400)
        team_name = raw_team.get('name') or raw_team.get('team_name')
        if not team_name:
            return _error_response('team_name_required', 400)
        color_hex = (
            raw_team.get('color_hex')
            or raw_team.get('colorHex')
            or raw_team.get('color')
        )
        members = raw_team.get('members') or []
        if not isinstance(members, list):
            return _error_response('invalid_teams', 400)
        normalized_teams.append((team_name, color_hex, members))

    session_data = game_service.create_session(
        tenant_id=tenant_id,
        facilitator_id=facilitator_id,
        game_def_code=game_def_code,
        scenario_code=scenario_code,
        name_en=name_en,
        name_fa=name_fa,
        session_date_key=session_date_key,
        start_time_local=start_time_local,
        duration_minutes=duration_minutes,
        per_round_seconds=per_round_seconds,
    )
    session_id = session_data['session_id']

    teams_created = []
    for team_name, color_hex, members in normalized_teams:
        team = game_service.add_team(
            session_id, team_name, color_hex, tenant_id=tenant_id
        )
        teams_created.append(team)
        for member in members:
            if not isinstance(member, dict):
                return _error_response('invalid_teams', 400)
            game_service.add_team_member(
                team['team_id'],
                member.get('user_id') if member.get('user_id') is not None
                else member.get('userId'),
                member.get('role_in_team') or member.get('role'),
                tenant_id=tenant_id,
            )

    return _session_response(
        session_data,
        extra={'teams': teams_created},
        status=201,
    )


@beer_game_api_bp.route('/sessions/<session_id>', methods=['GET'])
@auth_required
@handle_service_errors
def get_session(session_id):
    tenant_id = _current_tenant_id()
    summary, is_fac, membership = _access_context(session_id, tenant_id)
    if not is_fac:
        filtered = dict(summary)
        if membership:
            own_team_id = str(membership.get('team_id') or '')
            filtered['teams'] = [
                team for team in (summary.get('teams') or [])
                if str(team.get('team_id')) == own_team_id
            ]
            filtered['participant'] = {
                'team_id': own_team_id,
                'team_name': membership.get('team_name'),
                'role_in_team': membership.get('role_in_team'),
                'member_id': membership.get('member_id'),
            }
        else:
            filtered['teams'] = []
            filtered['participant'] = None
        summary = filtered
    return _session_response(summary)


@beer_game_api_bp.route('/sessions/<session_id>/start', methods=['POST'])
@auth_required
@handle_service_errors
def start_session(session_id):
    tenant_id = _current_tenant_id()
    session_data = game_service.start_session(session_id, tenant_id=tenant_id)
    return _session_response(session_data)


@beer_game_api_bp.route('/sessions/<session_id>/teams', methods=['POST'])
@auth_required
@handle_service_errors
def add_team(session_id):
    payload = _json_payload()
    if payload is None:
        return _error_response('invalid_payload', 400)

    tenant_id = _current_tenant_id()
    summary = game_service.get_session(session_id, tenant_id=tenant_id)
    facilitator_id = summary.get('facilitator_id')
    current_user_id = _current_user_id()
    if tenant_id != 0 and (
        facilitator_id is None
        or current_user_id is None
        or str(facilitator_id) != str(current_user_id)
    ):
        return _error_response('facilitator_only', 403)

    team_name = payload.get('name') or payload.get('team_name')
    if not team_name:
        return _error_response('team_name_required', 400)
    color_hex = (
        payload.get('color_hex')
        or payload.get('colorHex')
        or payload.get('color')
    )
    team = game_service.add_team(
        session_id, team_name, color_hex, tenant_id=tenant_id
    )
    members_created = []
    raw_members = payload.get('members') or []
    if isinstance(raw_members, list):
        for member in raw_members:
            if not isinstance(member, dict):
                continue
            member_user_id = member.get('user_id')
            if member_user_id is None:
                member_user_id = member.get('userId')
            if member_user_id is None:
                continue
            created = game_service.add_team_member(
                team['team_id'],
                member_user_id,
                member.get('role_in_team') or member.get('role'),
                tenant_id=tenant_id,
            )
            members_created.append(created)
    return jsonify({
        'ok': True,
        'team': team,
        'team_id': team.get('team_id'),
        'members': members_created,
    }), 201


@beer_game_api_bp.route(
    '/sessions/<session_id>/rounds/<int:round_no>/decisions',
    methods=['POST'],
)
@auth_required
@handle_service_errors
def submit_decision(session_id, round_no):
    idempotency_key = request.headers.get('Idempotency-Key')
    if idempotency_key is None or not str(idempotency_key).strip():
        return _error_response('idempotency_key_required', 400)

    payload = _json_payload()
    if payload is None:
        return _error_response('invalid_payload', 400)

    team_id = payload.get('team_id') or payload.get('teamId')
    tenant_id = _current_tenant_id()
    summary = game_service.get_session(session_id, tenant_id=tenant_id)
    is_fac = game_service.is_facilitator(
        summary, tenant_id, _current_user_id()
    )
    membership = None
    if not is_fac:
        membership = game_service.get_team_membership(
            session_id, _current_user_id(), tenant_id=tenant_id
        )
        if membership is None:
            return _error_response('participant_membership_required', 403)
        if not team_id:
            team_id = membership.get('team_id')
    if not team_id:
        return _error_response('team_id_required', 400)

    role = payload.get('role')
    if not role and membership is not None:
        role = membership.get('role_in_team')
    order_qty = payload.get(
        'order_qty', payload.get('orderQty', payload.get('quantity'))
    )
    member_id = payload.get('member_id')
    if member_id is None:
        member_id = payload.get('memberId')
    if member_id is None:
        member_id = _current_user_id()

    if membership is not None:
        if str(membership.get('team_id')) != str(team_id):
            return _error_response('team_mismatch', 403)
        own_role = str(membership.get('role_in_team') or '').strip().lower()
        requested_role = str(role or '').strip().lower()
        if own_role and requested_role != own_role:
            return _error_response('role_mismatch', 403)
        member_id = membership.get('member_id') or member_id

    decision = game_service.submit_decision(
        session_id=session_id,
        round_no=round_no,
        team_id=team_id,
        role=role,
        order_qty=order_qty,
        member_id=member_id,
        idempotency_key=str(idempotency_key).strip(),
        tenant_id=tenant_id,
    )
    body = {'ok': True, 'decision': decision}
    for key in (
        'decision_id',
        'session_id',
        'round_no',
        'team_id',
        'member_id',
        'idempotency_key',
        'role',
        'order_qty',
        'payload',
        'late',
        'is_late',
        'submitted_at',
    ):
        if key in decision:
            body[key] = decision[key]
    return jsonify(body), 200


@beer_game_api_bp.route(
    '/sessions/<session_id>/rounds/<int:round_no>/compute',
    methods=['POST'],
)
@auth_required
@handle_service_errors
def compute_round(session_id, round_no):
    tenant_id = _current_tenant_id()
    summary, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    payload = _json_payload() or {}
    force = bool(payload.get('force')) or str(
        request.args.get('force') or ''
    ).strip().lower() in ('1', 'true', 'yes')
    return _compute_round_payload(
        session_id, round_no, tenant_id, summary, force
    )


def _compute_round_payload(session_id, round_no, tenant_id, summary, force):
    if not force:
        readiness = game_service.get_round_readiness(
            session_id, round_no, tenant_id=tenant_id
        )
        if readiness['require_all_teams'] and not readiness['ready']:
            return jsonify({
                'ok': False,
                'error': 'not_all_teams_submitted',
                'readiness': readiness,
            }), 409
    per_team_costs = game_service.compute_round(
        session_id, round_no, tenant_id=tenant_id, force=force
    )
    updated = game_service.get_session(session_id, tenant_id=tenant_id)
    return jsonify({
        'ok': True,
        'session_id': str(session_id),
        'round_no': round_no,
        'costs': per_team_costs,
        'results': per_team_costs,
        'session': updated,
        'current_round': updated.get('current_round'),
        'status': updated.get('status'),
    }), 200


@beer_game_api_bp.route(
    '/sessions/<session_id>/compute-round', methods=['POST']
)
@auth_required
@handle_service_errors
def compute_current_round(session_id):
    """Facilitator endpoint: compute the current round (or body.round)."""
    tenant_id = _current_tenant_id()
    summary, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    payload = _json_payload() or {}
    round_no = payload.get('round') or payload.get('round_no')
    if round_no is None:
        round_no = summary.get('current_round') or 0
    try:
        round_no = int(round_no)
    except (TypeError, ValueError):
        return _error_response('invalid_round_no', 400)
    if round_no < 1:
        return _error_response('invalid_round_no', 400)
    force = bool(payload.get('force')) or str(
        request.args.get('force') or ''
    ).strip().lower() in ('1', 'true', 'yes')
    return _compute_round_payload(
        session_id, round_no, tenant_id, summary, force
    )


@beer_game_api_bp.route('/sessions/<session_id>/shock', methods=['POST'])
@auth_required
@handle_service_errors
def inject_shock(session_id):
    tenant_id = _current_tenant_id()
    _, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    payload = _json_payload()
    if payload is None:
        return _error_response('invalid_payload', 400)
    if 'units' not in payload or payload.get('units') is None:
        return _error_response('shock_units_required', 400)
    round_no = payload.get('round', payload.get('round_no'))
    summary = game_service.inject_shock(
        session_id,
        round_no=round_no,
        units=payload.get('units'),
        tenant_id=tenant_id,
    )
    return _session_response(
        summary,
        extra={'shock': summary.get('shock')},
    )


@beer_game_api_bp.route('/sessions/<session_id>/pause', methods=['POST'])
@auth_required
@handle_service_errors
def pause_session(session_id):
    tenant_id = _current_tenant_id()
    _, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    summary = game_service.pause_session(session_id, tenant_id=tenant_id)
    return _session_response(summary)


@beer_game_api_bp.route('/sessions/<session_id>/resume', methods=['POST'])
@auth_required
@handle_service_errors
def resume_session(session_id):
    tenant_id = _current_tenant_id()
    _, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    summary = game_service.resume_session(session_id, tenant_id=tenant_id)
    return _session_response(summary)


@beer_game_api_bp.route('/sessions/<session_id>/end', methods=['POST'])
@auth_required
@handle_service_errors
def end_session(session_id):
    tenant_id = _current_tenant_id()
    _, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    summary = game_service.end_session(session_id, tenant_id=tenant_id)
    return _session_response(summary)


@beer_game_api_bp.route('/sessions/<session_id>/extend', methods=['POST'])
@auth_required
@handle_service_errors
def extend_session(session_id):
    tenant_id = _current_tenant_id()
    _, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    payload = _json_payload() or {}
    minutes = payload.get('minutes', 15)
    if minutes is None or minutes == '':
        minutes = 15
    summary = game_service.extend_session(
        session_id, minutes=minutes, tenant_id=tenant_id
    )
    return _session_response(summary)


@beer_game_api_bp.route('/sessions/<session_id>/leaderboard', methods=['GET'])
@auth_required
@handle_service_errors
def get_leaderboard(session_id):
    tenant_id = _current_tenant_id()
    _, is_fac, membership = _access_context(session_id, tenant_id)
    leaderboard = game_service.get_leaderboard(
        session_id, tenant_id=tenant_id
    )
    if not is_fac:
        if membership:
            own_team = str(membership.get('team_id') or '')
            leaderboard = [
                row for row in leaderboard
                if str(row.get('team_id')) == own_team
            ]
        else:
            leaderboard = []
    return jsonify({'ok': True, 'leaderboard': leaderboard}), 200


@beer_game_api_bp.route('/sessions/<session_id>/chart-data', methods=['GET'])
@auth_required
@handle_service_errors
def get_chart_data(session_id):
    tenant_id = _current_tenant_id()
    _, is_fac, membership = _access_context(session_id, tenant_id)
    chart_data = game_service.get_round_chart_data(
        session_id, tenant_id=tenant_id
    )
    if not is_fac:
        chart_data = _limited_participant_chart(chart_data, membership)
    body = {'ok': True, **chart_data, 'chart_data': chart_data}
    return jsonify(body), 200


def _canonical_board_role(raw_role):
    if raw_role is None:
        return None
    lookup = {
        role.lower(): role for role in
        ('Retailer', 'Wholesaler', 'Distributor', 'Factory')
    }
    return lookup.get(str(raw_role).strip().lower())


@beer_game_api_bp.route('/sessions/<session_id>/board', methods=['GET'])
@auth_required
@handle_service_errors
def get_session_board(session_id):
    """Participant-visible board; visibility is enforced server-side."""
    tenant_id = _current_tenant_id()
    summary, is_fac, membership = _access_context(session_id, tenant_id)
    requested_role_raw = request.args.get('role')
    requested_team_id = (
        request.args.get('team_id') or request.args.get('teamId')
    )
    requested_role = _canonical_board_role(requested_role_raw)
    if requested_role_raw and requested_role is None:
        return _error_response('invalid_role', 400)

    if membership is not None:
        own_team_id = str(membership.get('team_id') or '')
        own_role = _canonical_board_role(
            membership.get('role_in_team')
        )
        if own_role is None:
            return _error_response('role_required', 400)
        if (
            requested_team_id
            and str(requested_team_id) != own_team_id
        ):
            return _error_response('team_mismatch', 403)
        if requested_role and requested_role != own_role:
            return _error_response('role_mismatch', 403)
        team_id = own_team_id
        role = own_role
    elif is_fac:
        teams = summary.get('teams') or []
        team_id = requested_team_id
        if not team_id and teams:
            team_id = teams[0].get('team_id')
        role = requested_role or 'Retailer'
    else:
        return _error_response('participant_membership_required', 403)

    board = beer_board_service.get_board_data(
        session_id,
        tenant_id=tenant_id,
        team_id=team_id,
        role=role,
        participant=True,
    )
    body = {'ok': True, **board, 'board': board}
    return jsonify(body), 200


@beer_game_api_bp.route(
    '/sessions/<session_id>/board/facilitator', methods=['GET']
)
@auth_required
@handle_service_errors
def get_facilitator_board(session_id):
    """Full unfiltered board for the session facilitator/super admin."""
    tenant_id = _current_tenant_id()
    _, error = _facilitator_gate(session_id, tenant_id)
    if error is not None:
        return error
    board = beer_board_service.get_board_data(
        session_id,
        tenant_id=tenant_id,
        participant=False,
    )
    body = {'ok': True, **board, 'board': board}
    return jsonify(body), 200
