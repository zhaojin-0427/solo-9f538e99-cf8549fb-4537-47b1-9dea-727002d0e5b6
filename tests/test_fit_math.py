"""核心区间数学的单元测试。"""

from __future__ import annotations

import math

from app import fit


def _sample_gears(n: int = 7, cog_step: float = 5.2, pull_step: float = 2.6):
    return [
        fit.Gear(i + 1, (i * cog_step), i * pull_step)
        for i in range(n)
    ]


def _params(tol: float = 0.8, lo: float = -6.0, hi: float = 6.0, current: float = 0.0):
    return fit.Params(tolerance=tol, knob_min=lo, knob_max=hi, current_x=current)


def test_exact_ratio_gives_zero_required_shift_and_full_interval():
    gears = _sample_gears()
    ad = fit.Adapter(1, "AD-200", 2.0)
    r = fit.evaluate_adapter(ad, gears, _params())
    assert all(abs(e.required_x) < 1e-9 for e in r.gears)
    assert r.spread == 0.0
    assert r.raw_low == -0.8 and r.raw_high == 0.8
    assert r.feasible is True
    assert r.x_rec == 0.0
    assert r.worst_at_rec == 0.0


def test_ratio_too_low_spread_exceeds_two_tolerance():
    gears = _sample_gears()
    ad = fit.Adapter(2, "AD-185", 1.85)
    r = fit.evaluate_adapter(ad, gears, _params())
    # 每挡 q 发散 0.39mm，7 挡极差 2.34 > 2*0.8=1.6
    assert math.isclose(r.spread, 2.34, abs_tol=1e-9)
    assert r.raw_feasible is False
    assert r.feasible is False  # 旋钮只能整体平移，救不了倍率


def test_measured_value_replaces_estimate():
    gears = _sample_gears()
    ad = fit.Adapter(1, "AD-200", 2.0)
    r = fit.evaluate_adapter(ad, gears, _params(), measured={2: 5.35})
    g2 = r.gears[1]
    assert g2.model_baseline == 5.2
    assert g2.measured == 5.35
    assert g2.baseline == 5.35
    assert g2.source == "measured"
    assert math.isclose(g2.required_x, 5.2 - 5.35, abs_tol=1e-9)
    # 其余挡仍走倍率估算
    assert r.gears[0].source == "model"
    assert r.gears[5].source == "model"


def test_knob_range_clamps_interval_and_recommendation():
    # 所有挡零位基线整体比齿片小 9.5 -> 每挡都需要 x ≈ +9.5
    gears = _sample_gears()
    measured = {g.index: g.cog_pos - 9.5 for g in gears}
    ad = fit.Adapter(1, "AD-200", 2.0)

    narrow = fit.evaluate_adapter(ad, gears, _params(lo=-6, hi=6), measured)
    assert narrow.raw_feasible is True
    assert narrow.feasible is False
    assert narrow.x_rec is None

    wide = fit.evaluate_adapter(ad, gears, _params(lo=-6, hi=12), measured)
    assert wide.feasible is True
    assert math.isclose(wide.x_rec, 9.5, abs_tol=1e-9)
    assert wide.win_low <= 9.5 <= wide.win_high


def test_check_configuration_reports_each_violation():
    gears = _sample_gears()
    ad = fit.Adapter(1, "AD-200", 2.0)
    params = _params()
    ok, violations = fit.check_configuration(gears, ad, params, None, 0.0)
    assert ok is True and violations == []

    ok2, violations2 = fit.check_configuration(gears, ad, params, {4: 20.0}, 0.0)
    assert ok2 is False
    assert any(idx == 4 and math.isclose(err, 4.4, abs_tol=1e-9) for idx, err in violations2)

    ok3, _ = fit.check_configuration(gears, ad, params, None, 99.0)
    assert ok3 is False  # 旋钮本身越界


def test_plan_keeps_current_adapter_when_feasible_and_reports_before_after():
    gears = _sample_gears()
    reports = fit.evaluate_all(
        gears,
        [
            fit.Adapter(1, "AD-200", 2.0, is_current=True),
            fit.Adapter(2, "AD-185", 1.85),
        ],
        _params(current=1.5),
    )
    plan = fit.build_plan(reports, current_adapter_id=1, current_x=1.5, params=_params(current=1.5))
    assert plan.feasible is True
    assert plan.switch_adapter is False
    assert plan.chosen.adapter.id == 1
    assert plan.x_before == 1.5
    assert plan.x_after == 0.0
    assert math.isclose(plan.delta, -1.5, abs_tol=1e-9)


def test_plan_recommends_switch_when_current_infeasible():
    gears = _sample_gears()
    reports = fit.evaluate_all(
        gears,
        [
            fit.Adapter(1, "AD-185", 1.85, is_current=True),
            fit.Adapter(2, "AD-200", 2.0),
        ],
        _params(),
    )
    plan = fit.build_plan(reports, current_adapter_id=1, current_x=0.0, params=_params())
    assert plan.feasible is True
    assert plan.switch_adapter is True
    assert plan.chosen.adapter.id == 2


def test_knob_adjustment_fixes_systematic_zero_offset():
    """补测揭示零位整体偏移 +1.2mm：所有挡 q=-1.2，调旋钮到 -1.2 即可修正。"""
    gears = _sample_gears()
    ad = fit.Adapter(1, "AD-200", 2.0)
    measured = {g.index: 2.0 * g.pull + 1.2 for g in gears}
    params = _params()

    ok_at_zero, violations = fit.check_configuration(gears, ad, params, measured, 0.0)
    assert ok_at_zero is False
    assert all(math.isclose(err, 1.2, abs_tol=1e-9) for _, err in violations)

    report = fit.evaluate_adapter(ad, gears, params, measured)
    assert report.feasible is True
    assert math.isclose(report.x_rec, -1.2, abs_tol=1e-9)

    ok_after, _ = fit.check_configuration(gears, ad, params, measured, report.x_rec)
    assert ok_after is True


def test_replacement_adapter_fixes_after_bad_measurement():
    """旧 AD-200（标称 2.00）的零位实测斜率只有 1.80 -> 旧件不可行；
    换上倍率 2.00 的新转接器（无实测，走倍率模型）即与齿片精确对准。

    注意：补测只替换“被补测的那个转接器”的估值，不会迁移给其他转接器。
    """
    gears = _sample_gears()
    bad_measured = {g.index: 1.80 * g.pull for g in gears}

    old = fit.Adapter(1, "AD-200 旧件", 2.00, is_current=True)
    r_old = fit.evaluate_adapter(old, gears, _params(), bad_measured)
    assert r_old.feasible is False  # 极差 3.12 > 2*0.8

    new = fit.Adapter(4, "AD-200R 换新件", 2.00, is_current=False)
    r_new = fit.evaluate_adapter(new, gears, _params(), None)
    assert r_new.feasible is True
    assert r_new.x_rec == 0.0
    ok, _ = fit.check_configuration(gears, new, _params(), None, 0.0)
    assert ok is True

    plan = fit.build_plan([r_old, r_new], current_adapter_id=1, current_x=0.0, params=_params())
    assert plan.feasible is True
    assert plan.switch_adapter is True
    assert plan.chosen.adapter.id == 4


def test_no_feasible_plan_reason_mentions_spread():
    gears = _sample_gears()
    reports = fit.evaluate_all(gears, [fit.Adapter(1, "AD-185", 1.85)], _params())
    plan = fit.build_plan(reports, 1, 0.0, _params())
    assert plan.feasible is False
    assert "极差" in plan.reason
