"""Read-only Beer Game physical-board aggregation.

This module builds the MIT-style horizontal board from the existing
``t_RoundStates`` / ``t_Decisions`` / ``t_RoundCosts`` data. It never creates
or mutates database rows. Transit queues are derived in Python from the
pipelines saved in the latest round state (with a history-based fallback for
legacy snapshots).
"""

from __future__ import annotations

from app.modules.beer_game import engine
from app.services import game_service

BOARD_GAPS = (
    ('Retailer', 'Wholesaler'),
    ('Wholesaler', 'Distributor'),
    ('Distributor', 'Factory'),
)
BOARD_UPSTREAM = {
    'Retailer': 'Wholesaler',
    'Wholesaler': 'Distributor',
    'Distributor': 'Factory',
    'Factory': None,
}
BOARD_SUPPLIER = {
    'Retailer': 'Wholesaler',
    'Wholesaler': 'Distributor',
    'Distributor': 'Factory',
    'Factory': 'Factory',
}
ORDER_SOURCE = {
    'Wholesaler': 'Retailer',
    'Distributor': 'Wholesaler',
    'Factory': 'Distributor',
}


def _num(value, default=0):
    if value is None or isinstance(value, bool):
        return default
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return default
    return int(numeric) if numeric.is_integer() else numeric


def _pipeline(value, lead_time):
    try:
        lead = max(1, int(lead_time or 1))
    except (TypeError, ValueError):
        lead = 1
    raw = list(value) if isinstance(value, (list, tuple)) else []
    values = []
    for index in range(lead):
        qty = _num(raw[index], 0) if index < len(raw) else 0
        if qty < 0:
            qty = 0
        values.append(qty)
    return values


def _transit(pipeline, lead_time):
    arrivals = [
        {'rounds': index + 1, 'qty': qty}
        for index, qty in enumerate(pipeline)
    ]
    total = sum(item['qty'] for item in arrivals)
    eta = next(
        (item['rounds'] for item in arrivals if item['qty'] > 0),
        None,
    )
    return {
        'total': total,
        'arrivals': arrivals,
        'eta_rounds': eta,
        'lead_time': _pipeline([], lead_time).__len__(),
        'visible': True,
        'hidden': False,
    }


def _hidden_transit(lead_time):
    return {
        'total': None,
        'arrivals': [],
        'eta_rounds': None,
        'lead_time': _pipeline([], lead_time).__len__(),
        'visible': False,
        'hidden': True,
    }


def _role_state(roles, role):
    if not isinstance(roles, dict):
        return {}
    for key, value in roles.items():
        if str(key).lower() == str(role).lower():
            return value if isinstance(value, dict) else {}
    return {}


def _last_value(seq, default=0):
    if isinstance(seq, list) and seq:
        return _num(seq[-1], default)
    return default


def _state_round(state, fallback):
    if isinstance(state, dict) and state.get('round') is not None:
        try:
            return int(state.get('round'))
        except (TypeError, ValueError):
            pass
    try:
        return int(fallback or 0)
    except (TypeError, ValueError):
        return 0


def _cost_by_role(row):
    data = game_service._row_to_dict(row) or {}
    raw_json = game_service._field(
        data, 'CostJson', 'CostJSON', 'cost_json', 'PayloadJson'
    )
    parsed = game_service._parse_json(raw_json, {}) or {}
    if not isinstance(parsed, dict):
        return {}
    by_role = parsed.get('by_role')
    return by_role if isinstance(by_role, dict) else {}


def _reconstruct_shipping_pipeline(role, state, lead_time, latest_round):
    pipeline = [0] * lead_time
    history = state.get('history') if isinstance(state, dict) else []
    if not isinstance(history, list):
        return pipeline
    supplier = BOARD_SUPPLIER.get(role)
    for entry in history:
        if not isinstance(entry, dict):
            continue
        round_no = _num(entry.get('round'), 0)
        if round_no < 1:
            continue
        if role == 'Factory':
            orders = entry.get('orders_placed') or {}
            qty = _num(orders.get('Factory'), 0)
        else:
            fulfilled = entry.get('fulfilled') or {}
            qty = _num(fulfilled.get(supplier), 0)
        remaining = round_no + lead_time - latest_round
        if qty > 0 and 1 <= remaining <= lead_time:
            pipeline[remaining - 1] += qty
    return pipeline


def _reconstruct_order_pipeline(recipient, state, lead_time, latest_round):
    pipeline = [0] * lead_time
    source = ORDER_SOURCE.get(recipient)
    if not source:
        return pipeline
    history = state.get('history') if isinstance(state, dict) else []
    if not isinstance(history, list):
        return pipeline
    for entry in history:
        if not isinstance(entry, dict):
            continue
        round_no = _num(entry.get('round'), 0)
        if round_no < 1:
            continue
        orders = entry.get('orders_placed') or {}
        qty = _num(orders.get(source), 0)
        remaining = round_no + lead_time - latest_round
        if qty > 0 and 1 <= remaining <= lead_time:
            pipeline[remaining - 1] += qty
    return pipeline


def _build_role_history(states_by_round, costs_by_round):
    histories = {role: [] for role in engine.ROLES}
    cumulative = {role: 0.0 for role in engine.ROLES}
    for round_no in sorted(states_by_round):
        if round_no < 1:
            continue
        state = states_by_round[round_no]
        roles = state.get('roles') if isinstance(state, dict) else {}
        cost_history = (
            state.get('costs_by_round')
            if isinstance(state, dict) else []
        )
        cost_entry = None
        if isinstance(cost_history, list):
            for entry in reversed(cost_history):
                if not isinstance(entry, dict):
                    continue
                entry_round = entry.get('round')
                if entry_round is None or int(entry_round) == round_no:
                    cost_entry = entry
                    break
        row_cost = costs_by_round.get(round_no) or {}
        row_by_role = row_cost.get('by_role') or {}
        for role in engine.ROLES:
            role_state = _role_state(roles, role)
            order = role_state.get('last_order')
            if order is None:
                order = _last_value(role_state.get('orders'), 0)
            inventory = _last_value(role_state.get('inventory_history'), None)
            if inventory is None:
                inventory = _num(role_state.get('inventory'), 0)
            backlog = _last_value(role_state.get('backlog_history'), None)
            if backlog is None:
                backlog = _num(role_state.get('backlog'), 0)
            role_cost = None
            if isinstance(cost_entry, dict):
                entry_by_role = cost_entry.get('by_role') or {}
                if isinstance(entry_by_role, dict):
                    for key, value in entry_by_role.items():
                        if str(key).lower() == role.lower() and isinstance(
                            value, dict
                        ):
                            role_cost = value.get('total_cost')
                            break
            if role_cost is None:
                for key, value in row_by_role.items():
                    if str(key).lower() == role.lower() and isinstance(
                        value, dict
                    ):
                        role_cost = value.get('total_cost')
                        break
            if role_cost is None:
                role_cost = row_cost.get('total_cost', 0.0)
            role_cost = float(_num(role_cost, 0.0))
            histories[role].append({
                'round': round_no,
                'order': _num(order, 0),
                'inventory': _num(inventory, 0),
                'backlog': _num(backlog, 0),
                'cost': role_cost,
            })
            cumulative[role] += role_cost
    return histories, cumulative


def _build_team_board(
    team,
    scenario,
    states_by_round,
    costs_by_round,
    decisions_by_round,
    display_round,
):
    order_lt = int(scenario.get('order_lead_time', 1) or 1)
    ship_lt = int(
        scenario.get('ship_lead_time', scenario.get('lead_time', 2)) or 2
    )
    latest_round = max(states_by_round) if states_by_round else 0
    latest_state = states_by_round.get(latest_round) or {}
    roles_state = (
        latest_state.get('roles') if isinstance(latest_state, dict) else {}
    )
    order_pipeline_raw = (
        latest_state.get('order_pipeline')
        if isinstance(latest_state, dict) else {}
    )
    if not isinstance(order_pipeline_raw, dict):
        order_pipeline_raw = {}
    has_order_pipeline = bool(order_pipeline_raw)

    shipping_pipelines = {}
    order_pipelines = {}
    for role in engine.ROLES:
        role_state = _role_state(roles_state, role)
        if 'pipeline' in role_state:
            shipping_pipelines[role] = _pipeline(
                role_state.get('pipeline'), ship_lt
            )
        else:
            shipping_pipelines[role] = _reconstruct_shipping_pipeline(
                role, latest_state, ship_lt, latest_round
            )

    for recipient in ('Wholesaler', 'Distributor', 'Factory'):
        raw = None
        if has_order_pipeline:
            for key, value in order_pipeline_raw.items():
                if str(key).lower() == recipient.lower():
                    raw = value
                    break
        if raw is not None:
            order_pipelines[recipient] = _pipeline(raw, order_lt)
        else:
            order_pipelines[recipient] = _reconstruct_order_pipeline(
                recipient, latest_state, order_lt, latest_round
            )

    current_decisions = (
        decisions_by_round.get(display_round) or {}
    )
    histories, role_cumulative = _build_role_history(
        states_by_round, costs_by_round
    )
    roles = {}
    for role in engine.ROLES:
        role_state = _role_state(roles_state, role)
        inventory = role_state.get('inventory')
        if inventory is None:
            inventory = _last_value(
                role_state.get('inventory_history'), 0
            )
        backlog = role_state.get('backlog')
        if backlog is None:
            backlog = _last_value(role_state.get('backlog_history'), 0)
        last_order = role_state.get('last_order')
        if last_order is None:
            last_order = _last_value(role_state.get('orders'), 0)
        upstream = BOARD_UPSTREAM.get(role)
        if upstream is not None:
            outgoing_pipeline = order_pipelines.get(upstream, [0] * order_lt)
        else:
            outgoing_pipeline = [0] * order_lt
        submitted = role in current_decisions
        roles[role] = {
            'role': role,
            'inventory': _num(inventory, 0),
            'backlog': _num(backlog, 0),
            'last_order': _num(last_order, 0),
            'order': (
                _num(current_decisions.get(role), 0)
                if submitted else None
            ),
            'submitted': submitted,
            'is_own': False,
            'hidden': False,
            'inventory_known': True,
            'in_transit_to_next': _transit(outgoing_pipeline, order_lt),
            'in_transit_from_prev': _transit(
                shipping_pipelines.get(role, [0] * ship_lt), ship_lt
            ),
            'cumulative_cost': role_cumulative.get(role, 0.0),
        }

    pipes = []
    for left, right in BOARD_GAPS:
        pipes.append({
            'left': left,
            'right': right,
            'visible': True,
            'shipments': _transit(
                shipping_pipelines.get(left, [0] * ship_lt), ship_lt
            ),
            'orders': _transit(
                order_pipelines.get(right, [0] * order_lt), order_lt
            ),
        })

    total_cost = 0.0
    for round_values in costs_by_round.values():
        total_cost += float(_num(round_values.get('total_cost'), 0.0))
    factory_role = roles.get('Factory') or {}
    return {
        'team_id': str(team.get('team_id') or ''),
        'name': team.get('name') or '',
        'team_name': team.get('name') or '',
        'color_hex': team.get('color_hex'),
        'roles': roles,
        'pipes': pipes,
        'history': histories.get('Retailer', []),
        'histories_by_role': histories,
        'role_cumulative_costs': role_cumulative,
        'cumulative_cost': total_cost,
        'factory_production_per_round': _num(
            factory_role.get('last_order'), 0
        ),
        'latest_round': latest_round,
        'submitted_roles': sorted(current_decisions.keys()),
    }


def _sanitize_participant_team(team, own_role, order_lt, ship_lt):
    safe_roles = {}
    for role, data in (team.get('roles') or {}).items():
        entry = dict(data)
        entry['is_own'] = role == own_role
        if role != own_role:
            entry.update({
                'inventory': None,
                'backlog': None,
                'last_order': None,
                'order': None,
                'submitted': None,
                'hidden': True,
                'inventory_known': False,
                'cumulative_cost': None,
                'in_transit_to_next': _hidden_transit(order_lt),
                'in_transit_from_prev': _hidden_transit(ship_lt),
            })
        safe_roles[role] = entry

    safe_pipes = []
    for gap in team.get('pipes') or []:
        entry = dict(gap)
        adjacent = own_role in (entry.get('left'), entry.get('right'))
        entry['visible'] = adjacent
        if not adjacent:
            entry['shipments'] = _hidden_transit(ship_lt)
            entry['orders'] = _hidden_transit(order_lt)
        safe_pipes.append(entry)

    role_history = (
        (team.get('histories_by_role') or {}).get(own_role) or []
    )[-5:]
    role_cumulative = (
        team.get('role_cumulative_costs') or {}
    ).get(own_role, 0.0)
    factory_visible = own_role == 'Factory'
    return {
        'team_id': team.get('team_id'),
        'name': team.get('name'),
        'team_name': team.get('team_name'),
        'color_hex': team.get('color_hex'),
        'roles': safe_roles,
        'pipes': safe_pipes,
        'history': role_history,
        'cumulative_cost': float(role_cumulative or 0.0),
        'my_cumulative_cost': float(role_cumulative or 0.0),
        'my_role': own_role,
        'factory_production_per_round': (
            team.get('factory_production_per_round')
            if factory_visible else None
        ),
        'latest_round': team.get('latest_round'),
        'submitted_roles': (
            [own_role]
            if (safe_roles.get(own_role) or {}).get('submitted') else []
        ),
    }


def get_board_data(
    session_id,
    tenant_id=None,
    team_id=None,
    role=None,
    participant=False,
):
    """Return the full board, optionally redacted for one participant role.

    Participant redaction happens here, before the API serializes JSON:
    only the caller's team/role keeps inventory, backlog, orders and history;
    only transit pipes adjacent to the caller's role keep quantities.
    """
    from app.core import database

    db_session = database.get_db()
    try:
        session_data, actual_tenant = game_service._load_session_row(
            db_session, session_id, tenant_id
        )
        game_service._maybe_expire_session(
            db_session, session_data, actual_tenant
        )
        summary = game_service._session_dict(session_data)
        try:
            config = game_service._load_scenario_config(
                db_session, session_data, actual_tenant
            )
        except LookupError:
            config = {}
        scenario = engine.normalize_scenario(config)
        order_lt = int(scenario.get('order_lead_time', 1) or 1)
        ship_lt = int(
            scenario.get('ship_lead_time', scenario.get('lead_time', 2)) or 2
        )
        all_teams = game_service._teams_for_session(
            db_session, session_id, actual_tenant
        )
        selected_teams = all_teams
        if team_id is not None and str(team_id).strip() != '':
            selected_teams = [
                team for team in all_teams
                if str(team.get('team_id')) == str(team_id)
            ]
            if not selected_teams:
                raise LookupError('team_not_found')
        elif participant:
            selected_teams = all_teams[:1]

        state_rows = game_service._fetch_round_child_rows(
            db_session, 't_RoundStates', session_id, actual_tenant
        )
        cost_rows = game_service._fetch_round_child_rows(
            db_session, 't_RoundCosts', session_id, actual_tenant
        )
        decision_rows = game_service._fetch_round_child_rows(
            db_session, 't_Decisions', session_id, actual_tenant
        )

        states_by_team = {}
        for row in state_rows:
            data = game_service._row_to_dict(row) or {}
            team_key = game_service._field(
                data, 'TeamID', 'TeamId', 'team_id'
            )
            state = game_service._parse_json(
                game_service._field(
                    data, 'StateJson', 'StateJSON', 'state_json'
                ),
                None,
            )
            if team_key is None or not isinstance(state, dict):
                continue
            row_round = game_service._field(
                data, 'RoundNo', 'RoundNumber', 'round_no', default=0
            )
            round_no = _state_round(state, row_round)
            states_by_team.setdefault(str(team_key), {})[round_no] = state

        costs_by_team = {}
        for row in cost_rows:
            data = game_service._row_to_dict(row) or {}
            team_key = game_service._field(
                data, 'TeamID', 'TeamId', 'team_id'
            )
            if team_key is None:
                continue
            try:
                round_no = int(
                    game_service._field(
                        data, 'RoundNo', 'RoundNumber', 'round_no',
                        default=0,
                    ) or 0
                )
            except (TypeError, ValueError):
                continue
            breakdown = game_service._cost_breakdown_from_row(row)
            costs_by_team.setdefault(str(team_key), {})[round_no] = {
                'total_cost': breakdown.get('total_cost', 0.0),
                'by_role': _cost_by_role(row),
            }

        decisions_by_team = {}
        for row in decision_rows:
            decision = game_service._decision_dict(row)
            team_key = decision.get('team_id')
            role_name = game_service._canonical_role(decision.get('role'))
            if team_key is None or role_name is None:
                continue
            if decision.get('order_qty') is None:
                continue
            try:
                round_no = int(decision.get('round_no') or 0)
            except (TypeError, ValueError):
                continue
            if round_no < 1:
                continue
            decisions_by_team.setdefault(str(team_key), {}).setdefault(
                round_no, {}
            )[role_name] = _num(decision.get('order_qty'), 0)

        current_round = int(summary.get('current_round') or 0)
        display_round = current_round if current_round > 0 else 1
        shock = scenario.get('shock') or {}
        shock_round = shock.get('round')
        try:
            shock_round = int(shock_round) if shock_round is not None else None
        except (TypeError, ValueError):
            shock_round = None
        customer_demand = engine._customer_demand(scenario, display_round)
        is_shock_round = (
            shock_round is not None and shock_round == display_round
        )

        own_role = None
        if participant:
            own_role = game_service._canonical_role(role)
            if own_role is None:
                raise ValueError('role_required')

        built_teams = []
        latest_computed = 0
        for team in selected_teams:
            team_key = str(team.get('team_id') or '')
            team_states = states_by_team.get(team_key, {})
            team_board = _build_team_board(
                team,
                scenario,
                team_states,
                costs_by_team.get(team_key, {}),
                decisions_by_team.get(team_key, {}),
                display_round,
            )
            latest_computed = max(
                latest_computed, int(team_board.get('latest_round') or 0)
            )
            if participant:
                team_board = _sanitize_participant_team(
                    team_board, own_role, order_lt, ship_lt
                )
            else:
                team_board.pop('histories_by_role', None)
                team_board.pop('role_cumulative_costs', None)
                team_board['my_role'] = None
            built_teams.append(team_board)

        total_rounds = game_service._total_rounds(config)
        require_all = game_service._flag(
            config.get(
                'requireAllTeams',
                config.get('require_all_teams', False),
            ),
            default=False,
        )
        round_info = {}
        try:
            round_row = game_service._fetch_round_row(
                db_session, session_id, display_round, actual_tenant
            )
            if round_row is not None:
                round_info = game_service._round_dict(round_row)
        except Exception:
            round_info = {}

        board = {
            'session_id': str(summary.get('session_id') or session_id),
            'status': summary.get('status'),
            'current_round': current_round,
            'round_no': display_round,
            'last_computed_round': latest_computed,
            'total_rounds': total_rounds,
            'require_all_teams': require_all,
            'order_lead_time': order_lt,
            'ship_lead_time': ship_lt,
            'roles': list(engine.ROLES),
            'customer_demand': _num(customer_demand, 0),
            'is_shock_round': is_shock_round,
            'shock': {
                'round': shock_round,
                'amount': _num(shock.get('amount'), 0),
                'active': is_shock_round,
            },
            'viewer_role': own_role,
            'participant': bool(participant),
            'teams': built_teams,
            'session_date_key': summary.get('session_date_key'),
            'start_time_local': summary.get('start_time_local'),
            'per_round_seconds': summary.get('per_round_seconds'),
            'scheduled_end_utc': summary.get('scheduled_end_utc'),
            'server_now_utc': summary.get('server_now_utc'),
            'time_zone_iana': summary.get('time_zone_iana'),
            'time_zone_label': summary.get('time_zone_label'),
            'round_deadline_utc': round_info.get('deadline_utc'),
            'round_opened_at': round_info.get('opened_at'),
            'round_duration_seconds': round_info.get('duration_seconds'),
        }
        if not participant:
            board['readiness'] = game_service._round_readiness(
                db_session,
                session_id,
                display_round,
                actual_tenant,
                all_teams,
                config,
            )
        return board
    except Exception:
        game_service._rollback_quietly(db_session)
        raise
