from copy import deepcopy
from datetime import date, timedelta

import numpy as np
import pytest

from axiom_science import Science
from axiom_validation import (
    CAPITAL, MATURITY_MS, NOMINAL, SCENARIOS, STRESS, ProspectiveValidation,
    _midnight, effective_days, holm_adjust,
)


START = date(2026, 1, 1)
END = START + timedelta(days=30)
HASH = "a" * 64
MODEL = "b" * 64
ALT = "c" * 64


@pytest.fixture
def science(tmp_path):
    store = Science(tmp_path / "science.sqlite")
    time = [_midnight(START) - 10_000]
    validator = ProspectiveValidation(store, clock=lambda: time[0])

    def register(challengers=None):
        return validator.register(
            _midnight(START) - 10_000, _midnight(START), _midnight(END),
            strategy_version="test-v1", baseline_hash=HASH,
            challengers=challengers or {"candidate": MODEL},
        )

    yield store, validator, time, register
    store.close()


def day_body(day, amounts, previous):
    result = {}
    for name, model in (("baseline", HASH), ("candidate", MODEL), ("weak", ALT)):
        if name not in amounts:
            continue
        scores = {"count": 10, "covered": 9, "interval_score_sum": 7.0, "fixed_interval_score_sum": 8.0}
        scenarios = {}
        for scenario in SCENARIOS:
            opened = previous.setdefault((scenario, name), CAPITAL)
            closed = opened + amounts[name]
            previous[scenario, name] = closed
            scenarios[scenario] = {
                "open_brl": opened, "close_brl": closed, "high_brl": max(opened, closed),
                "low_brl": min(opened, closed), "max_drawdown": max(0, 1 - closed / opened),
                "closed_trades": 4, "violations": 0, "unresolved_exposure": 0,
            }
        result[name] = {"model_hash": model, "scenarios": scenarios, "regimes": {
            "normal": {"eligible": scores, "selected": scores.copy()},
        }}
    return {"day": day.isoformat(), "sources": {"market": HASH, "forecasts": MODEL, "execution": ALT},
            "arms": result}


def test_freeze_and_observations_reject_backfill_and_mutation(science):
    store, validator, time, register = science
    holdout = register()
    day = day_body(START, {"baseline": 0, "candidate": 2}, {})
    observed = _midnight(START + timedelta(days=1)) + MATURITY_MS
    with pytest.raises(ValueError, match="future-dated"):
        validator.record_day(holdout, observed, day)
    time[0] = observed
    assert register() == holdout
    with pytest.raises(ValueError, match="registered prospectively"):
        register({"weak": ALT})
    validator.record_day(holdout, observed, day)
    validator.record_day(holdout, observed, day)
    day["sources"]["market"] = ALT
    with pytest.raises(ValueError, match="immutable"):
        validator.record_day(holdout, observed, day)
    skipped_day = START + timedelta(days=1)
    body = day_body(skipped_day, {"baseline": 0, "candidate": 3}, {})
    time[0] = _midnight(skipped_day + timedelta(days=2))
    with pytest.raises(ValueError, match="backfilled"):
        validator.record_day(holdout, _midnight(skipped_day + timedelta(days=1)) + MATURITY_MS, body)
    time[0] = _midnight(END + timedelta(days=1))
    assert validator.evaluate_due(_midnight(END)) == []
    evidence = validator.evaluate_due(time[0])
    assert evidence[0]["status"] == "INCONCLUSIVE"
    assert validator.evaluate_due(time[0]) == []
    assert store.context(time[0])[0]["body"]["reason"] == "MISSING_PROSPECTIVE_DAYS"


def test_complete_prospective_family_reports_holm_cost_and_risk(science):
    store, validator, time, register = science
    holdout = register({"candidate": MODEL, "weak": ALT})
    generator = np.random.default_rng(991)
    previous = {}
    for index in range(30):
        day = START + timedelta(days=index)
        baseline = -400 if index == 0 else int(generator.integers(-3, 11))
        delta = int(generator.integers(95, 106))
        amounts = {"baseline": baseline, "candidate": baseline + delta, "weak": baseline - 3}
        body = day_body(day, amounts, previous)
        time[0] = _midnight(day + timedelta(days=1)) + MATURITY_MS
        validator.record_day(holdout, time[0], body)
    time[0] = _midnight(END + timedelta(days=1))
    evidence = validator.evaluate_due(time[0])
    assert evidence[0]["status"] == "ELIGIBLE_FOR_HUMAN_REVIEW"
    report = store.context(time[0])[0]["body"]
    assert not report["promotion_authorized"] and not report["paper_authorized"]
    candidate, weak = report["arms"]["candidate"], report["arms"]["weak"]
    assert all(candidate["gates"].values())
    assert candidate["closed_trades"] == 120 and candidate["mature_forecasts"] == 300
    assert candidate["daily_ci95_lower"] > 0 and candidate["weekly_ci95_lower"] > 0
    assert candidate["cost_sensitivity"][STRESS]["candidate_pnl_brl"] > 0
    assert candidate["daily_holm_p"] <= .05 and candidate["weekly_holm_p"] <= .05
    assert not weak["eligible_for_human_review"]
    assert not weak["gates"]["paired_improvement"]


def test_incomplete_scenarios_and_unpaired_coverage_rejected(science):
    _, validator, time, register = science
    holdout = register()
    time[0] = _midnight(START + timedelta(days=1)) + MATURITY_MS
    original = day_body(START, {"baseline": 0, "candidate": 1}, {})
    body = deepcopy(original)
    body["arms"]["candidate"]["scenarios"].pop(NOMINAL)
    with pytest.raises(ValueError, match="missing scenario"):
        validator.record_day(holdout, time[0], body)
    body = deepcopy(original)
    body["arms"]["candidate"]["regimes"]["normal"]["eligible"]["count"] += 1
    with pytest.raises(ValueError, match="unpaired eligible"):
        validator.record_day(holdout, time[0], body)


def test_statistical_utilities_are_conservative_on_dependence():
    assert effective_days([1] * 30) == 0
    assert effective_days(list(range(30))) < 15
    assert holm_adjust({"first": .01, "second": .03, "third": .04}) == {
        "first": .03, "second": .06, "third": .06,
    }


def test_profit_cannot_override_stress_coverage_drawdown_or_overnight_exposure(science):
    store, validator, time, register = science
    holdout = register()
    previous = {}
    stress_equity = CAPITAL
    for index in range(30):
        day = START + timedelta(days=index)
        amounts = {"baseline": -100 if index == 0 else 0,
                   "candidate": -300 if index == 0 else 100 + index % 3}
        body = day_body(day, amounts, previous)
        candidate = body["arms"]["candidate"]
        candidate["scenarios"][STRESS].update(
            open_brl=stress_equity, high_brl=stress_equity, close_brl=stress_equity - 5,
            low_brl=stress_equity - 5, max_drawdown=5 / stress_equity,
            unresolved_exposure=int(index == 3),
        )
        stress_equity -= 5
        for row in candidate["regimes"]["normal"].values():
            row["covered"] = 8
        time[0] = _midnight(day + timedelta(days=1)) + MATURITY_MS
        validator.record_day(holdout, time[0], body)
    time[0] = _midnight(END + timedelta(days=1))
    assert validator.evaluate_due(time[0])[0]["status"] == "INCONCLUSIVE"
    result = store.context(time[0])[0]["body"]["arms"]["candidate"]
    assert result["candidate"]["pnl_brl"] > 0
    assert not result["eligible_for_human_review"]
    assert all(not result["gates"][key] for key in ("stress", "coverage", "drawdown", "accounting"))
