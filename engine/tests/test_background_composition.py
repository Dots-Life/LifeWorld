"""Opt-in package reads, independent stochastic streams and long-run stability."""

import math

import pytest

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope
from lifeworld.plugins.runtime import install_plugin
from lifeworld.simulation.processes import (
    ProcessSpec,
    ProcessContext,
    ProcessDefinitionError,
    evaluator_for,
)
from lifeworld.simulation.contracts import validate_parameters
from lifeworld.simulation.scientific_processes import (
    initial_state_for,
    validate_scientific_spec,
)
from worldengine_sdk import Plugin, PluginError


def macro(name, **config):
    return dict(
        process_id=name,
        kind="macro_signal",
        factor=name,
        interval_sec=60,
        baseline=1,
        min_value=0.1,
        max_value=3,
        noise_std=0.01,
        **config,
    )


def world_with(rows):
    world = register_canonical_systems(World(seed=73))
    world.get_system("simulation").configure(
        {"schema_id": "lifeworld.world-dynamics", "macro_drivers": rows}
    )
    return world


def test_independent_macros_do_not_perturb_existing_stream_and_restore_exactly():
    world = world_with([macro("demand")])
    other = world_with([macro("cost"), macro("demand")])
    world.settle_until(600)
    other.settle_until(600)
    assert (
        world.get_system("simulation").macro["demand"]
        == other.get_system("simulation").macro["demand"]
    )
    restored = world_with([macro("cost"), macro("demand")])
    restored.restore(other.snapshot())
    other.settle_until(1200)
    restored.settle_until(1200)
    assert (
        restored.get_system("simulation").snapshot()
        == other.get_system("simulation").snapshot()
    )


def test_packages_choose_effects_compose_signals_and_do_not_gain_global_access():
    world = world_with([macro("demand"), macro("cost"), macro("private-index")])
    plugin = Plugin()

    @plugin.query("quote.read")
    def quote(ctx, request):
        # Package-owned business policy; the engine has no knowledge of prices.
        weights = ctx.binding["weights"]
        price = 100.0
        for factor, weight in weights.items():
            observation = ctx.query("simulation.signal.read", {"factor": factor})
            if not observation["published"]:
                raise PluginError("background_unavailable", factor)
            price *= observation["value"] ** weight
        return {"price": price}

    @plugin.query("signal.read")
    def read(ctx, request):
        return ctx.query("simulation.signal.read", request.payload)

    @plugin.query("signal.forged-scope")
    def forged(ctx, request):
        return ctx.query(
            "simulation.signal.read",
            {"factor": "private-index"},
            resource_ref="macro:demand",
        )

    packages = [
        install_plugin(
            world,
            plugin,
            package_id=name,
            binding={
                "weights": weights,
                "resources": (
                    {"simulation.signal.read": ["macro:" + key for key in weights]}
                    if weights
                    else {}
                ),
            },
        )
        for name, weights in [
            ("combined", {"demand": 1, "cost": 1}),
            ("cost-only", {"cost": 1}),
            ("independent", {}),
        ]
    ]
    before = world.snapshot()
    for name, value in [("demand", 2), ("cost", 1.5)]:
        result = world.kernel.execute_batch(
            (
                CommandEnvelope(
                    "simulation.macro.set",
                    {"factor": name, "value": value},
                    source="system:simulation",
                ),
            )
        )
        assert result.ok
    assert [p.query("quote.read", {})["price"] for p in packages] == [300, 150, 100]
    with pytest.raises(PluginError):
        packages[0].query("signal.read", {"factor": "private-index"})
    with pytest.raises(PluginError):
        packages[0].query("signal.forged-scope", {})
    world.restore(before)
    assert [p.query("quote.read", {})["price"] for p in packages] == [100, 100, 100]
    row = packages[0].query("signal.read", {"factor": "demand"})
    assert set(row) == {"factor", "published", "value", "unit", "updated_at_sec"}


def test_missing_declared_dependency_fails_before_any_process_is_installed():
    world = world_with([])
    host = world.get_system("simulation")
    with pytest.raises(ProcessDefinitionError, match="unpublished macro"):
        host.configure(
            {
                "schema_id": "lifeworld.world-dynamics",
                "background_processes": [
                    dict(
                        process_id="market",
                        kind="market_network",
                        interval_sec=60,
                        macro_elasticities={"unknown": 1},
                        cost_elasticity=0,
                    )
                ],
            }
        )
    assert not host.specs


@pytest.mark.parametrize(
    "config",
    [
        dict(persistence=1),
        dict(period_sec=0),
        dict(noise_std=float("nan")),
        dict(volatility={"alpha": 0.3}),
        dict(initial=4),
        dict(min_value=2, max_value=1),
    ],
)
def test_invalid_parameters_are_rejected_instead_of_clipped(config):
    row = macro("bad")
    row.update(config)
    with pytest.raises(ProcessDefinitionError):
        world_with([row])


def test_market_garch_does_not_reinject_output_scale_or_explode_over_10000_ticks():
    def run(scale):
        spec = ProcessSpec.from_dict(
            dict(
                process_id="market",
                kind="market_network",
                interval_sec=3600,
                cost_elasticity=0,
                demand_shock_scale=scale,
                supply_shock_scale=scale,
                volatility=dict(omega=0.000004, alpha=0.08, beta=0.86),
            )
        )
        validate_parameters(spec)
        validate_scientific_spec(spec)
        view = {"market_cells": {"city": {"food": {"demand": 100, "supply": 100}}}}
        state, _ = initial_state_for(spec, view, {}, 0)
        variances = []
        for tick in range(10000):
            ctx = ProcessContext(
                spec, tick * 3600, tick, tick % 24, 0, 73, state, {}, {}
            )
            state = evaluator_for(spec.kind)(ctx).next_state
            cell = state["cells"]["city|food"]
            assert all(
                math.isfinite(cell[k]) and cell[k] > 0
                for k in ("demand", "supply", "demand_variance", "supply_variance")
            )
            variances.append(cell["demand_variance"])
        return variances

    low, high = run(0.01), run(0.08)
    assert low == high
    assert sum(low[1000:]) / 9000 == pytest.approx(
        0.000004 / (1 - 0.08 - 0.86), rel=0.15
    )
    assert max(high) < 0.003


def test_coupled_macro_rejects_explosive_cross_lags_and_nonunit_shocks():
    base = dict(
        process_id="coupled",
        kind="coupled_macro",
        interval_sec=60,
        factors=[
            dict(factor="a", persistence=0.8, cross_lag={"b": 0.3}),
            dict(factor="b", persistence=0.8, cross_lag={"a": 0.3}),
        ],
        initial_regime="normal",
        regimes={"normal": {}},
        transition_matrix={"normal": {"normal": 1}},
    )
    with pytest.raises(ProcessDefinitionError, match="contraction"):
        validate_scientific_spec(ProcessSpec.from_dict(base))
    base["factors"][0].update(cross_lag={}, loadings={"shared": 2})
    with pytest.raises(ProcessDefinitionError, match="loading power"):
        validate_scientific_spec(ProcessSpec.from_dict(base))
