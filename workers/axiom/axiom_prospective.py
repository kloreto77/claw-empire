"""Host-only enrollment and collection of naturally elapsed prospective days."""

from dataclasses import dataclass
from datetime import timedelta
import json
from pathlib import Path

from axiom_science import digest
from axiom_validation import BASELINE, MATURITY_MS, PROTOCOL, ProspectiveValidation, _day, _midnight

CANDIDATE = "candidate"
DAYS = 30


@dataclass(frozen=True)
class ObservedDay:
    day: str
    start_ms: int
    end_ms: int
    holdout_start_ms: int
    holdout_end_ms: int
    cutoff_ms: int
    model_dirs: dict
    model_hashes: dict


def _relative(state, directory):
    return Path(directory).resolve().relative_to(state).as_posix()


def _manifest(state, location):
    path = (state / location).resolve()
    path.relative_to(state)
    with (path / "manifest.json").open(encoding="utf-8") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("model manifest too large")
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise ValueError("invalid model manifest")
    return path, manifest


def _freeze_candidates(state, baseline_dir, candidate_dir, cutoff):
    locations = {BASELINE: _relative(state, baseline_dir), CANDIDATE: _relative(state, candidate_dir)}
    _, baseline = _manifest(state, locations[BASELINE])
    _, candidate = _manifest(state, locations[CANDIDATE])
    shared = ("version", "as_of_ms", "start_ms", "data_sha256")
    if any(baseline[key] != candidate[key] for key in shared):
        raise ValueError("models use different training windows")
    for model in (baseline, candidate):
        if (model["mode"] != "RESEARCH_ONLY" or model["paper_authorized"] is not False
                or not model["as_of_ms"] <= model["trained_at_ms"] <= cutoff
                or not model["horizons"]):
            raise ValueError("model must have completed before prospective registration")
    baseline_hash, candidate_hash = digest(baseline), digest(candidate)
    if baseline_hash == candidate_hash:
        raise ValueError("control and challenger must have distinct fingerprints")
    return locations, baseline, baseline_hash, candidate_hash


def advance_prospective(store, paths, cutoff, state, candidate_dir=None, baseline_dir=None,
                        build_day=None, prepare_holdout=None):
    """Enroll one frozen model pair and accept only the trusted host's real observations.

    build_day(paths, state, observed) returns the day body derived from market
    journals, shadow portfolios and model forecasts, or None while unavailable.
    prepare_holdout(paths, state, model_hashes, cutoff) warms the private cost
    registry and verifies a mature causal reference for both arms. These are
    internal callbacks which must use the host's observed data.
    """
    validation = ProspectiveValidation(store)
    reports = validation.evaluate_due(cutoff)
    status = {"status": "WAITING_MODELS", "sealed_reports": reports, "paper_authorized": False}
    db = store.db
    pending = db.execute("""
        SELECT id,start_ms,end_ms,manifest FROM prospective_protocols
        WHERE evidence_id IS NULL ORDER BY start_ms LIMIT 1
    """).fetchone()
    state = Path(state).resolve()
    if pending is None:
        if candidate_dir is None or baseline_dir is None:
            return status
        try:
            locations, baseline, baseline_hash, candidate_hash = _freeze_candidates(
                state, baseline_dir, candidate_dir, cutoff
            )
        except (OSError, KeyError, ValueError, TypeError):
            return {**status, "status": "INVALID_MODEL_ARTIFACTS"}
        manifests = db.execute("SELECT manifest FROM prospective_protocols").fetchall()
        for (raw,) in manifests:
            manifest = json.loads(raw)
            if (manifest["protocol"] == PROTOCOL and manifest["baseline_hash"] == baseline_hash
                    and manifest["challengers"] == {CANDIDATE: candidate_hash}):
                return {**status, "status": "HOLDOUT_ALREADY_EVALUATED"}
        if prepare_holdout is None:
            return {**status, "status": "WAITING_COST_PRODUCER"}
        model_hashes = {BASELINE: baseline_hash, CANDIDATE: candidate_hash}
        readiness = prepare_holdout(paths, state, model_hashes, cutoff)
        if readiness.get("status") != "READY":
            return {**status, "status": "WAITING_CAUSAL_COST_REFERENCE", "readiness": readiness}
        freeze = max(cutoff, validation.clock())
        start = _day(freeze) + timedelta(days=1)
        start_ms, end_ms = _midnight(start), _midnight(start + timedelta(days=DAYS))
        protocol = validation.register(
            freeze, start_ms, end_ms, strategy_version=baseline["version"],
            baseline_hash=baseline_hash, challengers={CANDIDATE: candidate_hash},
            model_locations=locations,
        )
        return {**status, "status": "REGISTERED", "holdout_id": protocol,
                "start_ms": start_ms, "end_ms": end_ms, "readiness": readiness}
    protocol, start_ms, end_ms, manifest_json = pending
    manifest = json.loads(manifest_json)
    status.update(holdout_id=protocol, start_ms=start_ms, end_ms=end_ms)
    day = _day(cutoff) - timedelta(days=1)
    day_start, day_end = _midnight(day), _midnight(day + timedelta(days=1))
    count = db.execute("SELECT count(*) FROM prospective_days WHERE protocol=?", (protocol,)).fetchone()[0]
    status["observed_days"] = count
    if cutoff < start_ms:
        return {**status, "status": "SCHEDULED"}
    if not start_ms <= day_start < end_ms or cutoff < day_end + MATURITY_MS:
        return {**status, "status": "AWAITING_MATURITY"}
    if db.execute("SELECT 1 FROM prospective_days WHERE protocol=? AND day=?",
                  (protocol, day.isoformat())).fetchone():
        return {**status, "status": "COLLECTING"}
    if build_day is None or "model_locations" not in manifest:
        return {**status, "status": "WAITING_OBSERVATION_PRODUCER"}
    model_hashes = {BASELINE: manifest["baseline_hash"], **manifest["challengers"]}
    model_dirs = {}
    for name, fingerprint in model_hashes.items():
        try:
            model_dir, model = _manifest(state, manifest["model_locations"][name])
        except (OSError, KeyError, ValueError, TypeError):
            return {**status, "status": "INVALID_MODEL_ARTIFACTS"}
        if digest(model) != fingerprint:
            return {**status, "status": "MODEL_FINGERPRINT_MISMATCH"}
        model_dirs[name] = model_dir
    observation = ObservedDay(day.isoformat(), day_start, day_end, start_ms, end_ms,
                              cutoff, model_dirs, model_hashes)
    body = build_day(paths, state, observation)
    if body is None:
        return {**status, "status": "WAITING_OBSERVED_DAY"}
    if body.get("day") != observation.day:
        raise ValueError("unexpected observation day")
    validation.record_day(protocol, cutoff, body)
    return {**status, "status": "OBSERVATION_RECORDED", "observed_days": count + 1}
