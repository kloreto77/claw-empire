from axiom_science import Science
from axiom_training import DAY, MINUTE, run_training, trained_models


def test_automatic_training_requires_complete_history_and_persists_candidate(tmp_path):
    store = Science(tmp_path / "science.sqlite")
    quality = {"first_minute": 0, "last_minute": 44 * DAY - MINUTE,
               "minute_days": 44, "symbols": [str(i) for i in range(12)]}
    calls = []
    def train(paths, start, cutoff, output, science, **kwargs):
        calls.append((start, cutoff))
        output.mkdir(parents=True)
        return {"paper_authorized": False, "data_sha256": "same"}
    assert run_training(store, [], 43 * DAY, tmp_path, quality, train)["status"] == "WAITING_DATA"
    result = run_training(store, [], 45 * DAY, tmp_path, quality, train)
    assert result["status"] == "DONE"
    assert calls == [(0, 44 * DAY), (0, 44 * DAY)]
    assert all(path.is_dir() for path in trained_models(store))
    assert run_training(store, [], 46 * DAY, tmp_path, quality, train)["status"] == "DONE"
    assert len(calls) == 2
    store.close()


def test_failed_attempt_waits_before_retry_and_never_marks_done(tmp_path):
    store = Science(tmp_path / "science.sqlite")
    quality = {"first_minute": 0, "last_minute": 44 * DAY - MINUTE,
               "minute_days": 44, "symbols": [str(i) for i in range(12)]}
    def fail(*args):
        raise ValueError("invalid history")
    assert run_training(store, [], 45 * DAY, tmp_path, quality, fail)["status"] == "FAILED"
    assert run_training(store, [], 45 * DAY + MINUTE, tmp_path, quality, fail)["status"] == "FAILED"
    assert trained_models(store) == (None, None)
    store.close()
