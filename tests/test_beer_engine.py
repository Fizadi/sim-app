"""Tests for the pure-Python Beer Game engine."""

import copy
from statistics import pvariance

import pytest

from app.modules.beer_game.engine import (
    ROLES,
    apply_decision,
    compute_round,
    init_state,
    score_team,
)


def _run_round(state, round_no, orders):
    """Apply one order per role and compute the round."""
    for role in ROLES:
        state = apply_decision(state, role, orders.get(role, 0))
    return compute_round(state, round_no)


def test_normal_flow_deterministic_demand_without_shock():
    scenario = {
        "rounds": 6,
        "lead_time": 2,
        "base_demand": 4,
        "holding_cost": 0.5,
        "backlog_cost": 1.0,
        "initial_inventory": 12,
        "initial_pipeline": [4, 4],
    }
    state = init_state(scenario)
    costs = []

    for round_no in range(1, 7):
        state, cost = _run_round(
            state, round_no, {role: 4 for role in ROLES}
        )
        costs.append(cost)

        assert cost["customer_demand"] == 4
        assert cost["demand"]["Retailer"] == 4
        for role in ROLES:
            assert cost["inventory"][role] >= 0
            assert cost["backlog"][role] == 0
            assert cost["fulfilled"][role] == cost["requested"][role]

        expected_holding = 0.5 * sum(cost["inventory"].values())
        assert cost["holding_cost"] == pytest.approx(expected_holding)
        assert cost["backlog_cost"] == 0
        assert cost["total_cost"] == pytest.approx(
            cost["holding_cost"] + cost["backlog_cost"]
        )

    assert state["round"] == 6
    assert state["demand_history"] == [4] * 6
    assert state["order_history"]["Retailer"] == [4] * 6

    score = score_team(costs)
    assert score["total_cost"] == pytest.approx(
        sum(cost["total_cost"] for cost in costs)
    )
    assert score["service_level"] == pytest.approx(1.0)
    assert "rank_inputs" in score
    assert score["rank_inputs"]["rounds"] == 6


def test_shock_event_applies_only_on_configured_round():
    scenario = {
        "rounds": 5,
        "lead_time": 2,
        "base_demand": 4,
        "shock": {"round": 3, "amount": 20, "duration": 1},
        "holding_cost": 0.5,
        "backlog_cost": 1.0,
        "initial_inventory": 12,
        "initial_pipeline": [4, 4],
    }
    state = init_state(scenario)
    costs = []

    for round_no in range(1, 6):
        state, cost = _run_round(
            state, round_no, {role: 4 for role in ROLES}
        )
        costs.append(cost)

    assert [cost["customer_demand"] for cost in costs] == [4, 4, 24, 4, 4]
    assert costs[2]["demand"]["Retailer"] == 24
    assert costs[2]["backlog"]["Retailer"] > 0
    assert costs[2]["backlog_cost"] > 0
    assert costs[2]["by_role"]["Retailer"]["backlog"] > 0
    assert state["demand_history"] == [4, 4, 24, 4, 4]


def test_backlog_accumulates_when_orders_exceed_available_stock():
    scenario = {
        "rounds": 3,
        "lead_time": 2,
        "base_demand": 1,
        "holding_cost": 0.5,
        "backlog_cost": 1.0,
        "initial_inventory": 3,
        "initial_pipeline": [0, 0],
    }
    state = init_state(scenario)

    # Retailer orders 20 upstream; Wholesaler only has 3 in stock next round.
    state, _ = _run_round(
        state, 1, {"Retailer": 20, "Wholesaler": 0, "Distributor": 0, "Factory": 0}
    )
    assert state["roles"]["Retailer"]["backlog"] == 0

    state, cost2 = _run_round(
        state, 2, {"Retailer": 10, "Wholesaler": 0, "Distributor": 0, "Factory": 0}
    )
    # Wholesaler demand is Retailer's previous order of 20, stock is 3.
    assert cost2["demand"]["Wholesaler"] == 20
    assert cost2["inventory"]["Wholesaler"] == 0
    assert cost2["backlog"]["Wholesaler"] == 17
    assert cost2["by_role"]["Wholesaler"]["backlog_cost"] == pytest.approx(17.0)
    assert cost2["backlog_cost"] == pytest.approx(17.0)

    state, cost3 = _run_round(
        state, 3, {"Retailer": 0, "Wholesaler": 0, "Distributor": 0, "Factory": 0}
    )
    # Retailer's round-2 order of 10 arrives on top of the existing 17 backlog.
    assert cost3["demand"]["Wholesaler"] == 10
    assert state["roles"]["Wholesaler"]["inventory"] == 0
    assert state["roles"]["Wholesaler"]["backlog"] == 27
    assert cost3["backlog"]["Wholesaler"] == 27


def test_bullwhip_amplification_upstream_order_variance_exceeds_demand_variance():
    scenario = {
        "rounds": 16,
        "lead_time": 2,
        "base_demand": 4,
        "shock": {"round": 5, "amount": 20, "duration": 1},
        "holding_cost": 0.5,
        "backlog_cost": 1.0,
        "initial_inventory": 12,
        "initial_pipeline": [4, 4],
    }
    state = init_state(scenario)
    costs = []
    customer_demand = []
    orders_by_role = {role: [] for role in ROLES}

    for round_no in range(1, 17):
        decisions = {}
        for role in ROLES:
            if round_no == 1:
                qty = scenario["base_demand"]
            else:
                role_state = state["roles"][role]
                # Naive reactive policy: cover last demand plus backlog.
                qty = max(
                    0,
                    int(round(role_state["demand"] + role_state["backlog"])),
                )
            decisions[role] = qty

        state, cost = _run_round(state, round_no, decisions)
        costs.append(cost)
        customer_demand.append(cost["customer_demand"])
        for role in ROLES:
            orders_by_role[role].append(cost["orders_placed"][role])

    assert pvariance(orders_by_role["Factory"]) > pvariance(customer_demand)
    assert pvariance(orders_by_role["Distributor"]) > pvariance(orders_by_role["Retailer"])
    score = score_team(costs)
    assert score["total_cost"] > 0
    assert 0.0 <= score["service_level"] <= 1.0


def test_functions_are_pure_and_do_not_mutate_inputs():
    scenario = {
        "rounds": 2,
        "lead_time": 2,
        "base_demand": 4,
        "initial_inventory": 12,
        "initial_pipeline": [4, 4],
    }
    state = init_state(scenario)
    original = copy.deepcopy(state)

    decided = apply_decision(state, "Retailer", 8)
    assert state == original
    assert decided["decisions"]["Retailer"] == 8

    new_state, cost = compute_round(decided, 1)
    assert decided["decisions"]["Retailer"] == 8
    assert original == state
    assert new_state["round"] == 1
    assert new_state["decisions"] == {}
    assert cost["round"] == 1


def test_score_team_aggregates_costs_and_service_level():
    costs = [
        {
            "total_cost": 10.0,
            "total_fulfilled": 8.0,
            "total_requested": 10.0,
        },
        {
            "total_cost": 20.0,
            "total_fulfilled": 6.0,
            "total_requested": 10.0,
        },
    ]
    score = score_team(costs)
    assert score["total_cost"] == pytest.approx(30.0)
    assert score["service_level"] == pytest.approx(0.7)
    assert score["rank_inputs"]["total_cost"] == pytest.approx(30.0)
    assert score["rank_inputs"]["average_cost_per_round"] == pytest.approx(15.0)


def test_two_delay_lead_times_for_orders_and_shipments():
    scenario = {
        "rounds": 6,
        "orderLeadTime": 2,
        "shipLeadTime": 2,
        "base_demand": 4,
        "holdingCost": 0.5,
        "backlogCost": 1.0,
        "initial_inventory": 100,
        "initial_pipeline": [0, 0],
    }
    state = init_state(scenario)
    assert state["scenario"]["order_lead_time"] == 2
    assert state["scenario"]["ship_lead_time"] == 2
    assert state["scenario"]["lead_time"] == 2

    costs = []
    for round_no in range(1, 7):
        orders = {role: 0 for role in ROLES}
        if round_no == 1:
            orders["Retailer"] = 7
        state, cost = _run_round(state, round_no, orders)
        costs.append(cost)

    # Order placed by Retailer in round 1 arrives as Wholesaler demand in
    # round 1 + orderLeadTime = 3 (and not in round 2).
    assert costs[1]["demand"]["Wholesaler"] == 0
    assert costs[2]["demand"]["Wholesaler"] == 7
    # Wholesaler dispatches the 7 units in round 3; they arrive at Retailer
    # in round 3 + shipLeadTime = 5 (and not in round 4).
    assert costs[2]["fulfilled"]["Wholesaler"] == 7
    assert costs[3]["inflow"]["Retailer"] == 0
    assert costs[4]["inflow"]["Retailer"] == 7


def test_mit_camel_case_demand_step_config():
    scenario = {
        "rounds": 7,
        "roles": list(ROLES),
        "orderLeadTime": 2,
        "shipLeadTime": 2,
        "holdingCost": 0.5,
        "backlogCost": 1.0,
        "demand": {"base": 4, "shockRound": 5, "shockUnits": 8},
    }
    state = init_state(scenario)
    demands = []
    for round_no in range(1, 8):
        state, cost = _run_round(state, round_no, {role: 4 for role in ROLES})
        demands.append(cost["customer_demand"])
    assert demands == [4, 4, 4, 4, 8, 8, 8]
    assert state["scenario"]["holding_cost"] == pytest.approx(0.5)
    assert state["scenario"]["backlog_cost"] == pytest.approx(1.0)
