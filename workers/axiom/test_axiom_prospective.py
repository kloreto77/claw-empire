from datetime import date, timedelta

import axiom_prospective
from axiom_prospective import advance_prospective
from axiom_science import Science, canonical
from axiom_validation import MATURITY_MS, ProspectiveValidation, _midnight
from test_axiom_validation import day_body


def _install(directory, cutoff, features):
    directory.mkdir()
    (directory / "manifest.json").write_text(canonical({
        "version": "test-v1", "data_sha256": "a" * 64, "start_ms": cutoff - 44 * 86_400_000,
        "mode": "RESEARCH_ONLY", "paper_authorized": False, "as_of_ms": cutoff,
        "trained_at_ms": cutoff, "horizons": [{"features": features}],
    }), encoding="utf-8")
    return directory


def _ready(*_):
    return {"status": "READY"}


def test_enrolls_frozen_models_and_accepts_one_host_day(tmp_path, monkeypatch):
    start = date(2026, 4, 1)
    freeze = _midnight(start) - 600_000
    clock = [freeze]
    monkeypatch.setattr(axiom_prospective, "ProspectiveValidation",
                        lambda store: ProspectiveValidation(store, clock=lambda: clock[0]))
    store = Science(tmp_path / "science.sqlite")
    baseline = _install(tmp_path / "baseline", freeze, ["flow"])
    candidate = _install(tmp_path / "candidate", freeze, ["flow", "topology"])
    assert advance_prospective(store, [], freeze, tmp_path, candidate, baseline)["status"] == "WAITING_COST_PRODUCER"
    waiting = advance_prospective(store, [], freeze, tmp_path, candidate, baseline,
                                  prepare_holdout=lambda *_: {"status": "WAITING_COST_EVIDENCE"})
    assert waiting["status"] == "WAITING_CAUSAL_COST_REFERENCE"
    assert not store.db.execute("SELECT 1 FROM prospective_protocols").fetchone()
    registered = advance_prospective(store, [], freeze, tmp_path, candidate, baseline,
                                     prepare_holdout=_ready)
    assert registered["status"] == "REGISTERED"
    assert registered["start_ms"] == _midnight(start)
    clock[0] = freeze + 1
    assert advance_prospective(store, [], freeze + 1, tmp_path)["status"] == "SCHEDULED"
    clock[0] = _midnight(start + timedelta(days=1)) + MATURITY_MS
    assert advance_prospective(store, [], clock[0], tmp_path)["status"] == "WAITING_OBSERVATION_PRODUCER"
    calls = []

    def build(paths, state, day):
        assert state == tmp_path and paths == ["collector"]
        assert day.start_ms == registered["start_ms"] and day.day == start.isoformat()
        assert day.model_dirs == {"baseline": baseline, "candidate": candidate}
        body = day_body(start, {"baseline": 0, "candidate": 1}, {})
        for name, arm in body["arms"].items():
            arm["model_hash"] = day.model_hashes[name]
        calls.append(day.day)
        return body

    assert advance_prospective(store, ["collector"], clock[0], tmp_path, build_day=build)["status"] == "OBSERVATION_RECORDED"
    assert advance_prospective(store, ["collector"], clock[0], tmp_path, build_day=build)["status"] == "COLLECTING"
    assert calls == [start.isoformat()]
    store.close()


def test_manifest_mutation_blocks_observations(tmp_path, monkeypatch):
    start = date(2026, 4, 1)
    freeze = _midnight(start) - 600_000
    clock = [freeze]
    monkeypatch.setattr(axiom_prospective, "ProspectiveValidation",
                        lambda store: ProspectiveValidation(store, clock=lambda: clock[0]))
    store = Science(tmp_path / "science.sqlite")
    baseline = _install(tmp_path / "baseline", freeze, ["flow"])
    candidate = _install(tmp_path / "candidate", freeze, ["flow", "topology"])
    advance_prospective(store, [], freeze, tmp_path, candidate, baseline, prepare_holdout=_ready)
    (candidate / "manifest.json").write_text("{}", encoding="utf-8")
    clock[0] = _midnight(start + timedelta(days=1)) + MATURITY_MS
    result = advance_prospective(store, [], clock[0], tmp_path, build_day=lambda *_: 1/0)
    assert result["status"] == "MODEL_FINGERPRINT_MISMATCH"
    store.close()


def test_new_model_gets_untouched_window_after_inconclusive_holdout(tmp_path, monkeypatch):
    start = date(2026, 4, 1)
    freeze = _midnight(start) - 600_000
    clock = [freeze]
    monkeypatch.setattr(axiom_prospective, "ProspectiveValidation",
                        lambda store: ProspectiveValidation(store, clock=lambda: clock[0]))
    store = Science(tmp_path / "science.sqlite")
    baseline = _install(tmp_path / "baseline", freeze, ["flow"])
    candidate = _install(tmp_path / "candidate", freeze, ["flow", "topology"])
    original = advance_prospective(store, [], freeze, tmp_path, candidate, baseline, prepare_holdout=_ready)
    clock[0] = original["end_ms"] + 86_400_000

    same = advance_prospective(store, [], clock[0], tmp_path, candidate, baseline, prepare_holdout=_ready)
    assert same["status"] == "HOLDOUT_ALREADY_EVALUATED"
    assert same["sealed_reports"][0]["status"] == "INCONCLUSIVE"

    revised = _install(tmp_path / "revised", freeze, ["flow", "entropy"])
    successor = advance_prospective(store, [], clock[0], tmp_path, revised, baseline, prepare_holdout=_ready)
    assert successor["status"] == "REGISTERED"
    assert successor["holdout_id"] != original["holdout_id"]
    assert successor["start_ms"] > original["end_ms"]
    store.close()
