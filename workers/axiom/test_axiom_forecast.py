from collections import deque
import json
import numpy as np
import pytest

from axiom_forecast import Conformal, Drift, Model, Regime, _load_models, exit_reason, forecast_snapshots
from axiom_research import DAY, MINUTE


class Mean:
    def predict(self, rows, *, thread_count):
        return np.zeros(len(rows))


class Quantiles:
    def predict(self, rows, *, thread_count):
        return np.tile(np.linspace(.02, -.02, 7), (len(rows), 1))


def model():
    calibration = Conformal(deque([0.] * 200, maxlen=1000))
    return Model(Mean(), Quantiles(), ("realizedVol", "spread"), (5., 5., 3.), {
        "calm": Regime(calibration, Drift.frozen(np.ones((200, 2))), .1),
    })


def snapshots(end, *, stop=8, gap=None, reconnect=None):
    for i in range(stop):
        if gap == i:
            continue
        timestamp = end + i * MINUTE
        yield {
            "id": f"row-{i}", "run_id": "replacement" if reconnect is not None and i >= reconnect else "session",
            "symbol": "BTCUSDT", "end_ms": timestamp, "cutoff_ms": timestamp + 100,
            "features": {"mid": 100. if i < 5 else 120., "realizedVol": 1., "spread": 1.},
            "candidate": {"candidate": True, "reason": "STRUCTURAL_CANDIDATE"},
        }


def test_forecast_maturation_and_vetoes():
    end = 44 * DAY
    report, decisions = forecast_snapshots({5: model()}, snapshots(end), end, end + 9 * MINUTE)
    with_outcome = report["latest_forecasts"]
    assert with_outcome[0]["forecasts"][0]["quantiles"] == tuple(sorted(with_outcome[0]["forecasts"][0]["quantiles"]))
    assert with_outcome[0]["forecasts"][0]["crossing"]
    assert with_outcome[5]["forecasts"][0]["mature_forecasts"] == 0
    assert with_outcome[6]["forecasts"][0]["mature_forecasts"] == 1
    assert with_outcome[6]["forecasts"][0]["coverage"] == 0
    assert decisions[0].ts == end + 5000
    for decision in decisions:
        assert not decision.scenarios
        assert {"HOLDOUT", "APPROVAL", "NET_MEAN_LCB", "EFFECTIVE_TAIL"} <= set(decision.gates.vetoes())


@pytest.mark.parametrize("gap,reconnect", [(3, None), (None, 3)])
def test_forecast_discards_labels_across_gaps(gap, reconnect):
    end = 44 * DAY
    report, _ = forecast_snapshots({5: model()}, snapshots(end, gap=gap, reconnect=reconnect),
                                   end, end + 8 * MINUTE)
    assert "matured" not in report["counts"]


def test_incremental_forecast_filter_preserves_past_maturation():
    end = 44 * DAY
    cutoff = end + 8 * MINUTE
    report, decisions = forecast_snapshots({5: model()}, snapshots(end), end, cutoff,
                                           since=end + 6 * MINUTE)
    assert len(decisions) == 2
    assert report["latest_forecasts"][0]["forecasts"][0]["mature_forecasts"] == 1


def test_model_cannot_predict_before_artifact_was_trained(tmp_path):
    end = 44 * DAY
    (tmp_path / "manifest.json").write_text(json.dumps({
        "mode": "RESEARCH_ONLY", "paper_authorized": False, "start_ms": 0,
        "as_of_ms": end, "trained_at_ms": end + 100,
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="frozen research model"):
        _load_models(tmp_path, end + 99)


@pytest.mark.parametrize("flags,expected", [
    ({}, None), ({"risk_increased": True}, "RISK_INCREASED"),
    ({"hypothesis_invalid": True}, "HYPOTHESIS_INVALIDATED"),
    ({"net_hold_advantage": 0}, "NO_NET_HOLD_ADVANTAGE"),
    ({"net_hold_advantage": 1}, None),
])
def test_exit_only_uses_supported_evidence(flags, expected):
    assert exit_reason(100, 200, **flags) == expected
    assert exit_reason(200, 200, **flags) == "POSITION_DEADLINE"


def test_online_issue_restarts_without_recreating_missed_forecasts(monkeypatch, tmp_path):
    import axiom_forecast
    import axiom_snapshots
    from axiom_science import Science

    end = 44 * DAY
    monkeypatch.setattr(axiom_forecast, "_load_models", lambda *_: ("model", end - 1, {5: model()}))
    monkeypatch.setattr(axiom_snapshots, "iter_snapshots", lambda state, after, cutoff: (
        row for row in snapshots(end) if row["end_ms"] > after and row["cutoff_ms"] <= cutoff
    ))
    store = Science(tmp_path / "state.sqlite")
    try:
        def run(ts):
            return axiom_forecast.issue_online(store, tmp_path, tmp_path, ts, clock=lambda: ts)
        assert run(end + 20_000)["status"] == "AWAITING_LIVE_SNAPSHOT"
        assert not store.db.execute("SELECT 1 FROM forecast_issues").fetchall()
        for minute in range(1, 8):
            now = end + minute * MINUTE + 6000
            assert run(now)["status"] == "ISSUED"
            assert run(now)["status"] == "AWAITING_LIVE_SNAPSHOT"
        issues = store.db.execute("SELECT issued_ms,minute_ms FROM forecast_issues ORDER BY issued_ms").fetchall()
        assert len(issues) == 7 and all(ts == minute + 6000 for ts, minute in issues)
        outcomes = store.db.execute("SELECT issue_ms,observed_ms FROM forecast_maturities").fetchall()
        assert len(outcomes) == 2 and all(issue < outcome for issue, outcome in outcomes)
    finally:
        store.close()
