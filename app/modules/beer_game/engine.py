"""Pure-Python Beer Game simulation engine.

This module implements a simplified classic MIT Beer Game for one supply chain
team with four roles: Retailer, Wholesaler, Distributor, and Factory.

The module intentionally uses only the Python standard library. It has no
Flask, SQLAlchemy, pyodbc, or other framework/database imports, and all public
functions are pure: input dictionaries are never mutated.

Round timing
------------
Each call to :func:`compute_round` executes one round in this order:

1. Receive inflow: shipments already in each role's pipeline arrive.
2. Fulfil downstream demand: demand plus existing backlog is filled from stock;
   shipped units enter the downstream role's delivery pipeline.
3. Place upstream order: each role's staged decision is sent upstream. For the
   Factory, the order enters its own production pipeline.

Shipments take ``lead_time`` rounds to arrive (default 2). Orders placed in one
round become the upstream role's demand in the next round.

Scenario configuration
----------------------
``scenario_config`` is a plain dict. The canonical keys are::

    {
        "rounds": 36,
        "lead_time": 2,
        "base_demand": 4,
        "shock": {"round": 5, "amount": 20, "duration": 1},
        "holding_cost": 0.5,
        "backlog_cost": 1.0,
        "initial_inventory": 12,
        "initial_backlog": 0,
        "initial_pipeline": [4, 4]
    }

Common aliases (for example ``demand.base``, ``costs.holding_cost``,
``shock_round``/``shock_amount``, ``initial_supply_line``) are also accepted.
When ``initial_pipeline`` is omitted, the classic starting supply line of
``base_demand`` units per lead-time slot is used for every role.
"""

from __future__ import annotations

import copy
import numbers
from types import MappingProxyType
from typing import Any

ROLES = ("Retailer", "Wholesaler", "Distributor", "Factory")

_UPSTREAM = MappingProxyType({
    "Retailer": "Wholesaler",
    "Wholesaler": "Distributor",
    "Distributor": "Factory",
    "Factory": None,
})

_DOWNSTREAM = MappingProxyType({
    "Retailer": None,
    "Wholesaler": "Retailer",
    "Distributor": "Wholesaler",
    "Factory": "Distributor",
})

_ROLE_LOOKUP = MappingProxyType({role.lower(): role for role in ROLES})


def _pick(mapping: dict, keys: tuple[str, ...], default: Any = None) -> Any:
    """Return the first present, non-None value from *mapping* for *keys*."""
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _number(value: Any, default: float = 0.0) -> int | float:
    """Coerce a numeric config value, preserving integers as integers."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        numeric = float(value)
        return int(numeric) if numeric.is_integer() else numeric
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return default
    return int(numeric) if numeric.is_integer() else numeric


def _integer(value: Any, default: int) -> int:
    """Coerce a config value to an integer, falling back to *default*."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_scenario(scenario_config: dict | None) -> dict:
    """Normalize flexible scenario JSON into the engine's canonical config."""
    if scenario_config is None:
        scenario_config = {}
    if not isinstance(scenario_config, dict):
        raise TypeError("scenario_config must be a dict")

    demand_cfg = scenario_config.get("demand")
    if not isinstance(demand_cfg, dict):
        demand_cfg = {}
    costs_cfg = scenario_config.get("costs")
    if not isinstance(costs_cfg, dict):
        costs_cfg = {}
    initial_cfg = scenario_config.get("initial")
    if not isinstance(initial_cfg, dict):
        initial_cfg = {}
    supply_cfg = scenario_config.get("supply_chain")
    if not isinstance(supply_cfg, dict):
        supply_cfg = {}

    ship_lead_time = _integer(
        _pick(
            scenario_config,
            (
                "shipLeadTime",
                "ship_lead_time",
                "shipping_lead_time",
                "shipping_delay",
                "supply_lead_time",
                "lead_time",
                "lead_time_rounds",
            ),
            _pick(
                supply_cfg,
                (
                    "shipLeadTime",
                    "ship_lead_time",
                    "shipping_lead_time",
                    "shipping_delay",
                    "lead_time",
                    "lead_time_rounds",
                ),
                _pick(
                    demand_cfg,
                    ("shipLeadTime", "ship_lead_time", "lead_time"),
                    2,
                ),
            ),
        ),
        2,
    )
    if ship_lead_time < 1:
        ship_lead_time = 1

    # Legacy scenarios only define one ``lead_time`` (the shipping delay) and
    # keep the historic one-round order delay. MIT-style scenarios can set the
    # order and shipping delays independently via ``orderLeadTime`` /
    # ``shipLeadTime`` (or snake_case aliases).
    order_lead_time = _integer(
        _pick(
            scenario_config,
            (
                "orderLeadTime",
                "order_lead_time",
                "order_delay",
                "order_delay_rounds",
            ),
            _pick(
                supply_cfg,
                (
                    "orderLeadTime",
                    "order_lead_time",
                    "order_delay",
                    "order_delay_rounds",
                ),
                _pick(
                    demand_cfg,
                    ("orderLeadTime", "order_lead_time"),
                    1,
                ),
            ),
        ),
        1,
    )
    if order_lead_time < 1:
        order_lead_time = 1

    base_demand = _number(
        _pick(
            scenario_config,
            ("base_demand", "demand_base", "baseline_demand", "customer_demand"),
            _pick(
                demand_cfg,
                ("base", "base_demand", "baseline", "value", "amount"),
                4,
            ),
        ),
        4,
    )
    if base_demand < 0:
        base_demand = 0

    rounds = _integer(
        _pick(
            scenario_config,
            ("rounds", "total_rounds", "horizon", "weeks"),
            _pick(demand_cfg, ("rounds", "horizon"), 36),
        ),
        36,
    )
    if rounds < 1:
        rounds = 1

    # ---- Shock event (base + one shock) ----
    shock_cfg: Any = _pick(scenario_config, ("shock", "shock_event", "demand_shock"))
    if shock_cfg is None:
        shock_cfg = _pick(demand_cfg, ("shock", "shock_event"))
    if shock_cfg is None:
        events = _pick(scenario_config, ("events", "demand_events"))
        if isinstance(events, list) and events:
            shock_cfg = events[0]
    if isinstance(shock_cfg, list) and shock_cfg:
        shock_cfg = shock_cfg[0]

    shock_from_dict: dict = {}
    shock_flat_amount = None
    if isinstance(shock_cfg, dict):
        shock_from_dict = shock_cfg
    elif isinstance(shock_cfg, numbers.Real) and not isinstance(shock_cfg, bool):
        shock_flat_amount = shock_cfg

    shock_round_raw = _pick(
        shock_from_dict,
        (
            "round",
            "start_round",
            "shock_round",
            "shockRound",
            "round_no",
            "week",
            "at_round",
        ),
        _pick(
            scenario_config,
            (
                "shock_round",
                "shockRound",
                "shock_start_round",
                "demand_shock_round",
                "shock_at_round",
            ),
            _pick(
                demand_cfg,
                ("shock_round", "shockRound", "shock_start_round"),
                _pick(initial_cfg, ("shock_round",), None),
            ),
        ),
    )
    shock_round = None
    if shock_round_raw is not None:
        shock_round = _integer(shock_round_raw, 0)
        if shock_round < 1:
            shock_round = None

    shock_units_raw = _pick(
        shock_from_dict,
        ("shockUnits", "shock_units", "units", "level", "demand_level", "target"),
    )
    if shock_units_raw is None:
        shock_units_raw = _pick(scenario_config, ("shock_units", "shockUnits"))
    if shock_units_raw is None:
        shock_units_raw = _pick(demand_cfg, ("shock_units", "shockUnits"))

    amount_keys = (
        "amount",
        "increment",
        "extra",
        "bonus",
        "shock_amount",
        "demand",
        "quantity",
        "value",
    )
    shock_amount_raw = _pick(shock_from_dict, amount_keys)
    if shock_amount_raw is None:
        shock_amount_raw = shock_flat_amount
    if shock_amount_raw is None:
        shock_amount_raw = _pick(
            scenario_config,
            (
                "shock_amount",
                "shock_increment",
                "demand_shock_amount",
                "shock_demand",
                "shock_extra",
            ),
            _pick(
                demand_cfg,
                ("shock_amount", "shock_increment", "shock_demand"),
                0,
            ),
        )
    if shock_units_raw is not None:
        # Absolute demand level reached at the shock round (MIT style:
        # demand steps from base 4 to 8 at round 5).
        shock_units = _number(shock_units_raw, base_demand)
        shock_amount = max(0, shock_units - base_demand)
    else:
        shock_amount = _number(shock_amount_raw, 0)
    if shock_amount < 0:
        shock_amount = 0

    multiplier_raw = _pick(
        shock_from_dict,
        ("multiplier", "shock_multiplier"),
        _pick(
            scenario_config,
            ("shock_multiplier",),
            _pick(demand_cfg, ("shock_multiplier",), None),
        ),
    )
    if multiplier_raw is not None:
        shock_multiplier = _number(multiplier_raw, 1)
        if shock_multiplier > 1:
            shock_amount = max(shock_amount, base_demand * (shock_multiplier - 1))

    explicit_duration_raw = _pick(
        shock_from_dict,
        ("duration", "rounds", "length", "duration_rounds"),
    )
    if explicit_duration_raw is None:
        explicit_duration_raw = _pick(
            scenario_config,
            ("shock_duration", "shock_rounds"),
            _pick(demand_cfg, ("shock_duration",), None),
        )
    if explicit_duration_raw is not None:
        shock_duration = _integer(explicit_duration_raw, 1)
    elif shock_units_raw is not None and shock_round is not None:
        # An absolute demand step persists for the rest of the session.
        shock_duration = max(1, rounds - shock_round + 1)
    else:
        shock_duration = 1
    if shock_duration < 1:
        shock_duration = 1

    holding_cost = _number(
        _pick(
            scenario_config,
            ("holding_cost", "holdingCost", "holding", "unit_holding_cost"),
            _pick(
                costs_cfg,
                (
                    "holding_cost",
                    "holdingCost",
                    "holding",
                    "unit_holding_cost",
                    "per_unit",
                ),
                0.5,
            ),
        ),
        0.5,
    )
    if holding_cost < 0:
        holding_cost = 0

    backlog_cost = _number(
        _pick(
            scenario_config,
            (
                "backlog_cost",
                "backlogCost",
                "backorder_cost",
                "shortage_cost",
                "backlog",
            ),
            _pick(
                costs_cfg,
                (
                    "backlog_cost",
                    "backlogCost",
                    "backorder_cost",
                    "shortage_cost",
                    "backlog",
                    "unit_backlog_cost",
                ),
                1.0,
            ),
        ),
        1.0,
    )
    if backlog_cost < 0:
        backlog_cost = 0

    initial_inventory = _number(
        _pick(
            scenario_config,
            ("initial_inventory", "starting_inventory"),
            _pick(
                initial_cfg,
                ("inventory", "initial_inventory", "starting_inventory"),
                12,
            ),
        ),
        12,
    )
    if initial_inventory < 0:
        initial_inventory = 0

    initial_backlog = _number(
        _pick(
            scenario_config,
            ("initial_backlog", "starting_backlog", "initial_backorder"),
            _pick(
                initial_cfg,
                ("backlog", "initial_backlog", "starting_backlog", "backorder"),
                0,
            ),
        ),
        0,
    )
    if initial_backlog < 0:
        initial_backlog = 0

    initial_pipeline = _pick(
        scenario_config,
        (
            "initial_pipeline",
            "initial_supply_line",
            "initial_shipments",
            "supply_line",
            "pipeline",
        ),
        _pick(
            initial_cfg,
            ("pipeline", "supply_line", "shipments"),
            None,
        ),
    )

    return {
        "rounds": rounds,
        "lead_time": ship_lead_time,
        "order_lead_time": order_lead_time,
        "ship_lead_time": ship_lead_time,
        "base_demand": base_demand,
        "shock": {
            "round": shock_round,
            "amount": shock_amount,
            "duration": shock_duration,
        },
        "holding_cost": holding_cost,
        "backlog_cost": backlog_cost,
        "initial_inventory": initial_inventory,
        "initial_backlog": initial_backlog,
        "initial_pipeline": initial_pipeline,
    }


def normalize_scenario(scenario_config: dict | None) -> dict:
    """Public wrapper returning the canonical scenario configuration."""
    return _normalize_scenario(scenario_config)


def _pipeline_for_role(
    spec: Any,
    role: str,
    lead_time: int,
    default_slot: int | float,
) -> list[int | float]:
    """Build a role's initial arrival pipeline of length *lead_time*."""
    value = spec
    if isinstance(spec, dict):
        value = spec.get(role, spec.get(role.lower(), default_slot))

    if value is None:
        slots = [default_slot] * lead_time
    elif isinstance(value, (list, tuple)):
        slots = [_number(item, 0) for item in value[:lead_time]]
        slots.extend([0] * (lead_time - len(slots)))
    else:
        amount = _number(value, default_slot)
        slots = [amount] * lead_time

    return [slot if slot >= 0 else 0 for slot in slots]


def _normalize_role(role: str) -> str:
    """Return canonical role name or raise ValueError."""
    if not isinstance(role, str):
        raise ValueError(f"Unknown role: {role!r}")
    canonical = _ROLE_LOOKUP.get(role.strip().lower())
    if canonical is None:
        raise ValueError(
            f"Unknown role {role!r}; expected one of {', '.join(ROLES)}"
        )
    return canonical


def _normalize_order_qty(order_qty: int) -> int:
    """Validate and coerce an order quantity to a non-negative integer."""
    if isinstance(order_qty, bool):
        raise ValueError("order_qty must be a non-negative integer")
    if isinstance(order_qty, numbers.Integral):
        qty = int(order_qty)
    elif isinstance(order_qty, numbers.Real):
        if not float(order_qty).is_integer():
            raise ValueError("order_qty must be a whole number")
        qty = int(order_qty)
    else:
        raise ValueError("order_qty must be a non-negative integer")
    if qty < 0:
        raise ValueError("order_qty must be non-negative")
    return qty


def _customer_demand(scenario: dict, round_no: int) -> int | float:
    """Return customer demand for *round_no* (base + configured shock)."""
    demand = scenario["base_demand"]
    shock = scenario.get("shock") or {}
    shock_round = shock.get("round")
    if shock_round is not None:
        start = int(shock_round)
        duration = int(shock.get("duration", 1))
        if start <= round_no < start + max(1, duration):
            demand = demand + shock.get("amount", 0)
    return demand


def init_state(scenario_config: dict) -> dict:
    """Create a fresh simulation state from a scenario configuration dict.

    Args:
        scenario_config: Scenario JSON as a dict (see module docstring).

    Returns:
        A new state dict with all four roles initialised, empty histories, and
        no pending decisions. The input dict is not mutated.
    """
    scenario = _normalize_scenario(copy.deepcopy(scenario_config))
    ship_lead_time = scenario.get("ship_lead_time", scenario["lead_time"])
    order_lead_time = scenario.get("order_lead_time", 1)
    starting_pipeline = scenario["initial_pipeline"]
    default_slot = scenario["base_demand"]

    roles: dict[str, dict] = {}
    for role in ROLES:
        pipeline = _pipeline_for_role(
            starting_pipeline, role, ship_lead_time, default_slot
        )
        roles[role] = {
            "inventory": scenario["initial_inventory"],
            "backlog": scenario["initial_backlog"],
            "pipeline": pipeline,
            "inflow": 0,
            "demand": 0,
            "shipped": 0,
            "last_order": 0,
            "orders": [],
            "inventory_history": [],
            "backlog_history": [],
        }

    return {
        "scenario": scenario,
        "round": 0,
        "roles": roles,
        "decisions": {},
        "orders_placed": {role: 0 for role in ROLES},
        "order_history": {role: [] for role in ROLES},
        "order_pipeline": {
            role: [0] * order_lead_time for role in ROLES
        },
        "demand_history": [],
        "history": [],
        "costs_by_round": [],
    }


def apply_decision(state: dict, role: str, order_qty: int) -> dict:
    """Return a new state with *role*'s order quantity staged for the next round.

    The decision is consumed by :func:`compute_round`; the input state is not
    mutated. Role matching is case-insensitive.

    Args:
        state: Current simulation state.
        role: One of ``Retailer``, ``Wholesaler``, ``Distributor``, ``Factory``.
        order_qty: Non-negative integer order quantity to place upstream.

    Returns:
        A deep-copied state with ``state['decisions'][role]`` set.
    """
    if not isinstance(state, dict):
        raise TypeError("state must be a dict")
    canonical_role = _normalize_role(role)
    qty = _normalize_order_qty(order_qty)
    new_state = copy.deepcopy(state)
    decisions = dict(new_state.get("decisions") or {})
    decisions[canonical_role] = qty
    new_state["decisions"] = decisions
    return new_state


def compute_round(state: dict, round_no: int) -> tuple[dict, dict]:
    """Simulate one full Beer Game round and return ``(new_state, costs)``.

    Round order: receive inflow, fulfil downstream demand, then place upstream
    orders using staged decisions. End-of-round holding and backlog costs are
    calculated for every role.

    Args:
        state: Current state produced by :func:`init_state` or a prior
            :func:`compute_round`.
        round_no: 1-based round number (used for shock timing and history).

    Returns:
        Tuple ``(new_state, cost_breakdown)``. ``cost_breakdown`` contains
        total and per-role costs, inventories, backlogs, demand, fulfilled
        quantities and the round's service level. Input state is not mutated.
    """
    if not isinstance(state, dict):
        raise TypeError("state must be a dict")
    if isinstance(round_no, bool) or not isinstance(round_no, numbers.Integral):
        raise ValueError("round_no must be a positive integer")
    round_no = int(round_no)
    if round_no < 1:
        raise ValueError("round_no must be a positive integer")

    new_state = copy.deepcopy(state)
    scenario = new_state["scenario"]
    lead_time = int(scenario.get("ship_lead_time", scenario.get("lead_time", 2)))
    order_lead_time = int(scenario.get("order_lead_time", 1))
    roles_state = new_state["roles"]

    customer_demand = _customer_demand(scenario, round_no)
    previous_orders = dict(new_state.get("orders_placed") or {})

    # ---- 0. Advance orders in transit (order delay) ----
    order_pipeline_raw = new_state.get("order_pipeline")
    orders_due: dict[str, int | float] = {
        "Retailer": customer_demand,
        "Wholesaler": 0,
        "Distributor": 0,
        "Factory": 0,
    }
    advanced_order_pipeline: dict[str, list] = {}
    for recipient in ("Wholesaler", "Distributor", "Factory"):
        source = _DOWNSTREAM[recipient]
        if isinstance(order_pipeline_raw, dict):
            pipeline = list(order_pipeline_raw.get(recipient) or [])
            if len(pipeline) < order_lead_time:
                pipeline.extend([0] * (order_lead_time - len(pipeline)))
            elif len(pipeline) > order_lead_time:
                pipeline = pipeline[:order_lead_time]
            due = pipeline.pop(0) if pipeline else 0
            pipeline.append(0)
        else:
            # States saved before the two-delay extension only tracked the
            # previous round's orders (order delay = 1).
            due = previous_orders.get(source, 0)
            pipeline = [0] * order_lead_time
        orders_due[recipient] = due
        advanced_order_pipeline[recipient] = pipeline
    new_state["order_pipeline"] = advanced_order_pipeline

    # Downstream demand seen by each role this round.
    demands: dict[str, int | float] = dict(orders_due)

    # ---- 1. Receive inflow ----
    inflows: dict[str, int | float] = {}
    for role in ROLES:
        role_state = roles_state[role]
        pipeline = list(role_state.get("pipeline") or [])
        if len(pipeline) < lead_time:
            pipeline.extend([0] * (lead_time - len(pipeline)))
        elif len(pipeline) > lead_time:
            pipeline = pipeline[:lead_time]

        inflow = pipeline.pop(0) if pipeline else 0
        pipeline.append(0)
        role_state["pipeline"] = pipeline
        role_state["inventory"] = _number(role_state.get("inventory", 0)) + inflow
        role_state["inflow"] = inflow
        inflows[role] = inflow

    # ---- 2. Fulfil downstream demand ----
    requested: dict[str, int | float] = {}
    shipped: dict[str, int | float] = {}
    for role in ROLES:
        role_state = roles_state[role]
        available = _number(role_state.get("inventory", 0))
        if available < 0:
            available = 0
        backlog_before = _number(role_state.get("backlog", 0))
        if backlog_before < 0:
            backlog_before = 0
        total_requested = backlog_before + demands[role]
        shipped_qty = min(available, total_requested)
        if shipped_qty < 0:
            shipped_qty = 0

        role_state["inventory"] = available - shipped_qty
        role_state["backlog"] = total_requested - shipped_qty
        role_state["demand"] = demands[role]
        role_state["shipped"] = shipped_qty

        requested[role] = total_requested
        shipped[role] = shipped_qty

        downstream_role = _DOWNSTREAM[role]
        if downstream_role is not None:
            recipient_state = roles_state[downstream_role]
            recipient_pipeline = list(recipient_state.get("pipeline") or [])
            if len(recipient_pipeline) < lead_time:
                recipient_pipeline.extend(
                    [0] * (lead_time - len(recipient_pipeline))
                )
            recipient_pipeline[-1] += shipped_qty
            recipient_state["pipeline"] = recipient_pipeline

    # ---- 3. Place upstream orders ----
    decisions = dict(new_state.get("decisions") or {})
    orders_placed: dict[str, int] = {}
    updated_order_pipeline = {
        role: list(pipeline)
        for role, pipeline in (new_state.get("order_pipeline") or {}).items()
        if not str(role).startswith("__due__")
    }
    for role in ROLES:
        raw_qty = decisions.get(role, 0)
        order_qty = _normalize_order_qty(raw_qty)
        role_state = roles_state[role]
        role_state["last_order"] = order_qty
        role_state.setdefault("orders", []).append(order_qty)
        new_state.setdefault("order_history", {}).setdefault(role, []).append(
            order_qty
        )
        orders_placed[role] = order_qty

        upstream = _UPSTREAM[role]
        if upstream is not None:
            pipeline = list(updated_order_pipeline.get(upstream) or [])
            if len(pipeline) < order_lead_time:
                pipeline.extend([0] * (order_lead_time - len(pipeline)))
            elif len(pipeline) > order_lead_time:
                pipeline = pipeline[:order_lead_time]
            pipeline[-1] += order_qty
            updated_order_pipeline[upstream] = pipeline

        if role == "Factory":
            # Factory orders enter its own production pipeline (shipping delay).
            pipeline = list(role_state.get("pipeline") or [])
            if len(pipeline) < lead_time:
                pipeline.extend([0] * (lead_time - len(pipeline)))
            pipeline[-1] += order_qty
            role_state["pipeline"] = pipeline

    new_state["order_pipeline"] = updated_order_pipeline
    new_state["orders_placed"] = orders_placed
    new_state["decisions"] = {}
    new_state["round"] = round_no
    new_state.setdefault("demand_history", []).append(customer_demand)

    # Per-role histories
    for role in ROLES:
        role_state = roles_state[role]
        role_state.setdefault("inventory_history", []).append(
            role_state["inventory"]
        )
        role_state.setdefault("backlog_history", []).append(role_state["backlog"])

    # ---- Costs: end-of-round inventory + backlog ----
    holding_cost_rate = _number(scenario["holding_cost"], 0)
    backlog_cost_rate = _number(scenario["backlog_cost"], 0)

    by_role: dict[str, dict] = {}
    total_holding = 0.0
    total_backlog = 0.0
    for role in ROLES:
        role_state = roles_state[role]
        end_inventory = role_state["inventory"]
        end_backlog = role_state["backlog"]
        holding = holding_cost_rate * end_inventory
        backlog = backlog_cost_rate * end_backlog
        role_total = holding + backlog
        total_holding += holding
        total_backlog += backlog
        by_role[role] = {
            "holding_cost": holding,
            "backlog_cost": backlog,
            "total_cost": role_total,
            "inventory": end_inventory,
            "backlog": end_backlog,
            "demand": demands[role],
            "requested": requested[role],
            "fulfilled": shipped[role],
        }

    total_cost = total_holding + total_backlog
    total_fulfilled = sum(shipped.values())
    total_requested = sum(requested.values())
    service_level = (
        total_fulfilled / total_requested if total_requested > 0 else 1.0
    )

    cost_breakdown = {
        "round": round_no,
        "holding_cost": total_holding,
        "backlog_cost": total_backlog,
        "total_cost": total_cost,
        "by_role": by_role,
        "inventory": {
            role: roles_state[role]["inventory"] for role in ROLES
        },
        "backlog": {
            role: roles_state[role]["backlog"] for role in ROLES
        },
        "demand": dict(demands),
        "requested": dict(requested),
        "fulfilled": dict(shipped),
        "inflow": dict(inflows),
        "orders_placed": dict(orders_placed),
        "customer_demand": customer_demand,
        "total_demand": sum(demands.values()),
        "total_requested": total_requested,
        "total_fulfilled": total_fulfilled,
        "service_level": service_level,
    }

    new_state.setdefault("history", []).append({
        "round": round_no,
        "customer_demand": customer_demand,
        "demand": dict(demands),
        "requested": dict(requested),
        "fulfilled": dict(shipped),
        "inflow": dict(inflows),
        "orders_placed": dict(orders_placed),
        "inventory": {
            role: roles_state[role]["inventory"] for role in ROLES
        },
        "backlog": {
            role: roles_state[role]["backlog"] for role in ROLES
        },
        "total_cost": total_cost,
    })
    new_state.setdefault("costs_by_round", []).append(copy.deepcopy(cost_breakdown))

    return new_state, cost_breakdown


def score_team(costs_by_round: list[dict]) -> dict:
    """Aggregate per-round cost breakdowns into team score and ranking inputs.

    Args:
        costs_by_round: List of cost breakdown dicts returned by
            :func:`compute_round`.

    Returns:
        Dict with ``total_cost`` (float), ``service_level`` (0..1 fill rate),
        and ``rank_inputs`` containing cost, service level, rounds and average
        cost per round.
    """
    if not costs_by_round:
        return {
            "total_cost": 0.0,
            "service_level": 1.0,
            "rank_inputs": {
                "total_cost": 0.0,
                "service_level": 1.0,
                "rounds": 0,
                "average_cost_per_round": 0.0,
            },
        }

    total_cost = 0.0
    total_fulfilled = 0.0
    total_requested = 0.0
    fallback_service_levels: list[float] = []
    rounds_counted = 0

    for entry in costs_by_round:
        if not isinstance(entry, dict):
            continue
        rounds_counted += 1
        if "total_cost" in entry and entry["total_cost"] is not None:
            total_cost += float(entry["total_cost"])
        else:
            total_cost += float(entry.get("holding_cost", 0) or 0) + float(
                entry.get("backlog_cost", 0) or 0
            )

        if (
            entry.get("total_fulfilled") is not None
            and entry.get("total_requested") is not None
        ):
            total_fulfilled += float(entry["total_fulfilled"])
            total_requested += float(entry["total_requested"])
        elif isinstance(entry.get("fulfilled"), (int, float)) and isinstance(
            entry.get("demand"), (int, float)
        ):
            total_fulfilled += float(entry["fulfilled"])
            total_requested += float(entry["demand"])
        elif entry.get("service_level") is not None:
            fallback_service_levels.append(float(entry["service_level"]))

    if total_requested > 0:
        service_level = total_fulfilled / total_requested
    elif fallback_service_levels:
        service_level = sum(fallback_service_levels) / len(fallback_service_levels)
    else:
        service_level = 1.0
    service_level = max(0.0, min(1.0, service_level))

    average_cost = total_cost / rounds_counted if rounds_counted else 0.0
    total_cost = float(total_cost)
    service_level = float(service_level)

    return {
        "total_cost": total_cost,
        "service_level": service_level,
        "rank_inputs": {
            "total_cost": total_cost,
            "service_level": service_level,
            "rounds": rounds_counted,
            "average_cost_per_round": average_cost,
        },
    }
