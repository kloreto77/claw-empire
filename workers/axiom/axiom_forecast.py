"""Verified research forecasts and uncertainty on persisted causal snapshots."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from hashlib import file_digest
from itertools import groupby
import json
from math import ceil, isfinite
from pathlib import Path
import os
from tempfile import NamedTemporaryFile
from time import time_ns
import zlib

import numpy as np
import pandas as pd

from axiom_policy import Gates
from axiom_replay import ReplayDecision
from axiom_research import DAY, FEATURES, HORIZONS, MINUTE, QUANTILES, labeled, load_minutes, split
from axiom_science import canonical, digest

NO_ECONOMIC_CERTIFICATION = ("COST_MODEL", "JOINT_SCENARIOS", "NET_EXPECTATION", "EFFECTIVE_TAIL",
                             "PROSPECTIVE_HOLDOUT", "HUMAN_APPROVAL")
MIN_SCORES = 200


def _hash(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _float(value):
    if type(value) not in (float, int) or not isfinite(value):
        raise ValueError("nonfinite market feature")
    return float(value)


def _regime(volatility, spread, thresholds):
    vol90, spread90, vol70 = thresholds
    if volatility > vol90 or spread > spread90:
        return "stress"
    return "volatile" if volatility > vol70 else "calm"


def _interval(low, high, scores, alpha):
    count = len(scores)
    index = ceil((count + 1) * (1 - alpha))
    if count < MIN_SCORES or index > count:
        return None
    expansion = sorted(scores)[index - 1]
    return low - expansion, high + expansion


@dataclass
class Conformal:
    scores: deque = field(default_factory=lambda: deque(maxlen=1000))
    errors: deque = field(default_factory=lambda: deque(maxlen=200))
    alpha: float = .10

    def evaluate(self, quantiles):
        return _interval(quantiles[0], quantiles[-1], self.scores, self.alpha)

    def mature(self, quantiles, interval, actual):
        self.scores.append(max(quantiles[0] - actual, actual - quantiles[-1], 0.))
        if interval is not None:
            missed = int(not interval[0] <= actual <= interval[1])
            self.errors.append(missed)
            self.alpha = max(.01, min(.30, self.alpha + .005 * (.10 - missed)))

    def coverage(self):
        return None if not self.errors else 1 - sum(self.errors) / len(self.errors)


@dataclass
class Drift:
    reference: tuple
    rows: deque = field(default_factory=lambda: deque(maxlen=1000))

    @classmethod
    def frozen(cls, data):
        reference = []
        for col in data.T:
            edges = np.unique(np.quantile(col, np.linspace(0, 1, 11)))[1:-1]
            bins = np.searchsorted(edges, col)
            denominator = len(col) + len(edges) + 1
            expected = (np.bincount(bins, minlength=len(edges) + 1) + 1) / denominator
            reference.append((float(col.min()), float(col.max()), edges, expected))
        return cls(tuple(reference))

    def observe(self, row):
        if not self.reference:
            return None
        bins = []
        for value, (_, _, edges, _) in zip(row, self.reference, strict=True):
            bins.append(int(np.searchsorted(edges, value)))
        self.rows.append(bins)
        if len(self.rows) < MIN_SCORES:
            return None
        samples = np.asarray(self.rows)
        scores = []
        for observed, (_, _, _, expected) in zip(samples.T, self.reference, strict=True):
            current = (np.bincount(observed, minlength=len(expected)) + 1) / (len(observed) + len(expected))
            scores.append(float(np.sum((current - expected) * np.log(current / expected))))
        return max(scores)


@dataclass
class Regime:
    conformal: Conformal
    drift: Drift
    width_limit: float | None
    fixed_expansion: float | None = None

    def status(self, x, quantiles):
        interval = self.conformal.evaluate(quantiles)
        psi = self.drift.observe(x)
        in_support = bool(self.drift.reference) and all(
            lower <= value <= upper
            for value, (lower, upper, _, _) in zip(x, self.drift.reference, strict=True)
        )
        return {
            "interval": interval, "coverage": self.conformal.coverage(),
            "mature_forecasts": len(self.conformal.errors),
            "alpha": self.conformal.alpha, "width_limit": self.width_limit,
            "psi": psi, "drift_ok": in_support and psi is not None and psi <= .25,
            "fixed_interval": None if self.fixed_expansion is None else (
                quantiles[0] - self.fixed_expansion, quantiles[-1] + self.fixed_expansion,
            ),
        }


@dataclass
class Model:
    mean: object
    quantiles: object
    columns: tuple
    thresholds: tuple
    regimes: dict

    def raw(self, data):
        means = np.asarray(self.mean.predict(data, thread_count=2), dtype=float)
        raw = np.asarray(self.quantiles.predict(data, thread_count=2), dtype=float)
        if raw.shape != (len(data), len(QUANTILES)) or not np.isfinite(raw).all() or not np.isfinite(means).all():
            raise ValueError("invalid model prediction")
        return means, np.sort(raw, axis=1), np.any(np.diff(raw, axis=1) < 0, axis=1)

    def regime(self, features):
        key = _regime(features["realizedVol"], features["spread"], self.thresholds)
        return key, self.regimes.setdefault(key, Regime(Conformal(), Drift(()), None))


def _seed_model(loaded, columns, frame, start, horizon):
    train, calibration, _ = split(labeled(frame, horizon), start)
    thresholds = tuple(map(float, (train.realizedVol.quantile(.9), train.spread.quantile(.9),
                                   train.realizedVol.quantile(.7))))
    model = Model(*loaded, columns, thresholds, {})
    calibration = calibration.sort_values(["mature_at", "end", "symbol"])
    _, ordered, _ = model.raw(calibration[list(columns)])
    actual = calibration.y.to_numpy()
    groups = np.asarray([_regime(vol, spread, thresholds)
                         for vol, spread in zip(calibration.realizedVol, calibration.spread)])
    values = calibration[list(columns)].to_numpy()
    for key in sorted(set(groups)):
        indexes = np.flatnonzero(groups == key)
        intervals = ordered[indexes]
        scores = np.maximum.reduce([intervals[:, 0] - actual[indexes], actual[indexes] - intervals[:, -1],
                                    np.zeros(len(indexes))])
        state = Conformal(deque(map(float, scores), maxlen=1000))
        expansion = _interval(0, 0, state.scores, .10)
        width_limit = None if expansion is None else float(np.quantile(
            intervals[:, -1] - intervals[:, 0] + 2 * expansion[1], .9,
        ))
        model.regimes[str(key)] = Regime(state, Drift.frozen(values[indexes]), width_limit,
                                        None if expansion is None else expansion[1])
    return model


def _seed_data(model):
    return {
        "thresholds": model.thresholds,
        "regimes": {
            key: {"scores": list(regime.conformal.scores), "reference": [
                    [lo, hi, edges.tolist(), expected.tolist()]
                    for lo, hi, edges, expected in regime.drift.reference
                  ], "width_limit": regime.width_limit, "fixed_expansion": regime.fixed_expansion}
            for key, regime in model.regimes.items()
        },
    }


def _from_seed(loaded, columns, state):
    regimes = {}
    for key, regime in state["regimes"].items():
        reference = tuple((_float(lo), _float(hi), np.asarray(edges), np.asarray(expected))
                          for lo, hi, edges, expected in regime["reference"])
        if len(reference) != len(columns):
            raise ValueError("bad calibration seed columns")
        regimes[key] = Regime(Conformal(deque(map(_float, regime["scores"]), maxlen=1000)),
                              Drift(reference), regime["width_limit"], regime["fixed_expansion"])
    return Model(*loaded, columns, tuple(map(_float, state["thresholds"])), regimes)


def _load_models(model_dir, cutoff, expected_features=FEATURES):
    from catboost import CatBoostRegressor

    root = Path(model_dir)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    frozen_at, trained_at, start = manifest["as_of_ms"], manifest.get("trained_at_ms"), manifest["start_ms"]
    if (any(type(ts) is not int for ts in (frozen_at, trained_at, start))
            or not start + 44 * DAY <= frozen_at <= trained_at <= cutoff
            or manifest["mode"] != "RESEARCH_ONLY" or manifest["paper_authorized"] is not False):
        raise ValueError("prospective forecasts require a frozen research model")
    source = root / "dataset" / "minutes.ndjson"
    info = source.stat()
    signature = [info.st_size, info.st_mtime_ns, info.st_ino]
    fingerprint = digest(manifest)
    cache = root / "conformal-seed-v1.json"
    seed = {}
    if cache.exists() and not cache.is_symlink():
        try:
            state = json.loads(cache.read_text(encoding="utf-8"))
            if (state.get("manifest") == fingerprint and state.get("snapshot_signature") == signature
                    and state.get("sha256") == digest(state.get("horizons"))):
                seed = state["horizons"]
        except (OSError, ValueError, AttributeError):
            pass
    frame = None
    models = {}
    if {m["horizon"] for m in manifest["horizons"]} != set(HORIZONS) or len(manifest["horizons"]) != len(HORIZONS):
        raise ValueError("incomplete horizon model set")
    for metadata in manifest["horizons"]:
        horizon = metadata["horizon"]
        columns = tuple(metadata["features"])
        if (metadata["start_utc_ms"] != start or columns != tuple(expected_features)
                or metadata["status"] != "RESEARCH_ONLY" or metadata["paper_authorized"] is not False):
            raise ValueError("incompatible horizon model")
        loaded = []
        for name in ("mean.cbm", "quantiles.cbm"):
            artifact = root / "models" / str(horizon) / name
            if _hash(artifact) != metadata["model_files"][name]:
                raise ValueError("model artifact hash mismatch")
            loaded.append(CatBoostRegressor().load_model(str(artifact)))
        key = str(horizon)
        if key not in seed:
            if frame is None:
                if _hash(source) != manifest["data_sha256"]:
                    raise ValueError("training snapshot hash mismatch")
                frame = load_minutes([source])
                if int(frame.decision_at.max()) > frozen_at:
                    raise ValueError("training snapshot exceeds its freeze time")
            model = _seed_model(loaded, columns, frame, start, horizon)
            seed[key] = _seed_data(model)
        else:
            model = _from_seed(loaded, columns, seed[key])
        models[horizon] = model
    if frame is not None:
        with NamedTemporaryFile(dir=root, encoding="utf-8", mode="w", delete=False) as stream:
            temporary = stream.name
            stream.write(canonical({"manifest": fingerprint, "snapshot_signature": signature,
                                    "sha256": digest(seed), "horizons": seed}))
        try:
            os.replace(temporary, cache)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return digest(manifest), trained_at, models


def _mature(state, snapshot, origins):
    """Mature only an observed contiguous same-run label and defer its consumption."""
    symbol, timestamp = snapshot["symbol"], snapshot["end_ms"]
    last = state.get(symbol)
    if last != (snapshot["run_id"], timestamp - MINUTE):
        origins[symbol].clear()
    state[symbol] = (snapshot["run_id"], timestamp)
    mid = _float(snapshot["features"]["mid"])
    if mid <= 0:
        raise ValueError("invalid label price")
    completed = []
    for end, origin, quantiles, interval, metadata in origins[symbol].pop(str(timestamp), ()):
        assert end < timestamp
        completed.append((quantiles, interval, mid / origin - 1., metadata))
    return mid, completed


def forecast_snapshots(models, snapshots, trained_at, cutoff, since=None, observer=None, on_mature=None,
                       *, progress=None, clock=None):
    """Generate shadow-only decisions. Every executable gate defaults to abstain."""
    progress = {} if progress is None else progress
    past = progress.setdefault("past", {})
    for symbol, previous in past.items():
        past[symbol] = tuple(previous)
    origins = defaultdict(lambda: defaultdict(list))
    for symbol, pending in progress.get("pending", {}).items():
        origins[symbol].update(pending)
    progress["pending"] = origins
    counters, latest, decisions = Counter(), deque(maxlen=30), []
    for received, group in groupby(snapshots, lambda row: row["cutoff_ms"]):
        if received <= trained_at:
            continue
        if received > cutoff:
            break
        # Labels first become available in this receive batch. Apply them only
        # after all forecasts based on this batch, making tied events reproducible.
        completed = []
        group_decisions = []
        for row in group:
            symbol, end = row["symbol"], row["end_ms"]
            decision_ts = max(received + 1, row.get("decision_ready_ms", end + 5000))
            if decision_ts > cutoff:
                continue
            progress["end"] = max(progress.get("end", -1), end)
            if not end <= received <= end + 3000:
                raise ValueError("noncausal snapshot")
            if row["candidate"].get("reason") in ("INVALID_MARKET", "CONFLICTING_INPUT", "OVERLAPPING_RUN"):
                past.pop(symbol, None)
                origins[symbol].clear()
                counters["integrity_rejections"] += 1
                continue
            features = row["features"]
            mid, matured = _mature(past, row, origins)
            completed.extend(matured)
            candidate = row["candidate"].get("candidate") is True
            if clock is not None and not decision_ts <= clock() <= end + 15_000:
                counters["missed_issue_window"] += 1
                continue
            forecasts = []
            issued_origins = []
            for horizon, model in sorted(models.items()):
                try:
                    x = [_float(features.get(name)) for name in model.columns]
                except ValueError:
                    counters["missing_features"] += 1
                    continue
                mean, ordered, crossing = model.raw(pd.DataFrame([x], columns=list(model.columns)))
                quantiles = tuple(map(float, ordered[0]))
                regime_key, regime = model.regime(features)
                status = regime.status(x, quantiles)
                interval = status["interval"]
                outcome_meta = {"ts": decision_ts, "symbol": symbol, "horizon": horizon,
                                "regime": regime_key, "snapshot_id": row["id"],
                                "interval": interval, "fixed_interval": status["fixed_interval"]}
                issued_origins.append((horizon, quantiles, interval, outcome_meta))
                forecasts.append({
                    "horizon": horizon, "regime": regime_key, "mean": float(mean[0]),
                    "quantiles": quantiles, "crossing": bool(crossing[0]), **status,
                })
            issued_ms = clock() if clock is not None else decision_ts
            if clock is not None and not decision_ts <= issued_ms <= end + 15_000:
                counters["missed_issue_window"] += 1
                continue
            for horizon, quantiles, interval, metadata in issued_origins:
                metadata["ts"] = issued_ms
                origins[symbol][str(end + horizon * MINUTE)].append((end, mid, quantiles, interval, metadata))
            if observer is not None and forecasts:
                observer({
                    "snapshot_id": row["id"], "symbol": symbol, "ts": issued_ms, "minute_ms": end, "ready_ms": decision_ts,
                    "candidate": candidate, "forecasts": forecasts,
                })
            if since is not None and decision_ts <= since:
                continue
            counters["snapshots"] += 1
            counters["candidates"] += candidate
            counters["forecasts"] += len(forecasts)
            if forecasts:
                latest.append({"snapshot_id": row["id"], "symbol": symbol, "ts": issued_ms,
                               "minute_ms": end, "candidate": candidate, "reason": row["candidate"].get("reason"),
                               "forecasts": forecasts})
            if not candidate:
                continue
            # Missing costs, joint position scenarios and prospective certification
            # are hard vetoes. Each horizon retains its own uncertainty values.
            complete = all(f["interval"] is not None and f["width_limit"] is not None for f in forecasts)
            at_all_horizons = complete and len(forecasts) == len(HORIZONS)
            gates = Gates(
                integrity=at_all_horizons, fx_fresh=False, book_fresh=False, version_valid=True,
                holdout_valid=False, human_approved=False, candidate=True,
                drift_ok=at_all_horizons and all(f["drift_ok"] for f in forecasts),
                coverage=min((f["coverage"] or 0 for f in forecasts), default=0),
                mature_forecasts=min((f["mature_forecasts"] for f in forecasts), default=0),
                width=max((f["interval"][1] - f["interval"][0] for f in forecasts if f["interval"]), default=0),
                width_p90=min((f["width_limit"] for f in forecasts if f["width_limit"] is not None), default=-1),
                net_mean_lcb=0, effective_tail=0,
            )
            group_decisions.append(ReplayDecision(decision_ts, symbol, gates, [], {}))
        decisions.extend(sorted(group_decisions, key=lambda x: x.symbol))
        for quantiles, interval, actual, metadata in completed:
            regime = models[metadata["horizon"]].regimes[metadata["regime"]].conformal
            regime.mature(quantiles, interval, actual)
            if on_mature is not None:
                on_mature({**metadata, "actual": actual, "observed_ms": received})
            counters["matured"] += 1
    return {"counts": dict(counters), "latest_forecasts": list(latest)}, sorted(
        decisions, key=lambda decision: (decision.ts, decision.symbol),
    )


def build_forecasts(model_dir, snapshot_state, cutoff, since=None, *, expected_features=FEATURES, observer=None, on_mature=None):
    from axiom_snapshots import iter_snapshots

    version, trained_at, models = _load_models(model_dir, cutoff, expected_features)
    snapshots = iter_snapshots(snapshot_state, trained_at // MINUTE * MINUTE - MINUTE, cutoff)
    report, decisions = forecast_snapshots(models, snapshots, trained_at, cutoff, since, observer, on_mature)
    report.update(mode="SHADOW_FORECAST", as_of_ms=cutoff, model_manifest_sha256=version,
                  trained_at_ms=trained_at, paper_authorized=False, blockers=NO_ECONOMIC_CERTIFICATION)
    return report, decisions


def _forecast_tables(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS forecast_checkpoints(
            model_hash TEXT PRIMARY KEY, body TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS forecast_issues(
            model_hash TEXT NOT NULL, snapshot_id TEXT NOT NULL, issued_ms INTEGER NOT NULL,
            minute_ms INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(model_hash,snapshot_id)
        );
        CREATE INDEX IF NOT EXISTS forecast_issue_time ON forecast_issues(model_hash,issued_ms);
        CREATE TABLE IF NOT EXISTS forecast_maturities(
            model_hash TEXT NOT NULL, snapshot_id TEXT NOT NULL, horizon INTEGER NOT NULL,
            issue_ms INTEGER NOT NULL, observed_ms INTEGER NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY(model_hash,snapshot_id,horizon)
        );
        CREATE INDEX IF NOT EXISTS forecast_maturity_time ON forecast_maturities(model_hash,issue_ms);
    """)


def _clock():
    return time_ns() // 1_000_000


def _restore_adaptive(models, states):
    for horizon, model in models.items():
        for key, adaptive in states.get(str(horizon), {}).items():
            group = model.regimes.setdefault(key, Regime(Conformal(), Drift(()), None))
            group.conformal = Conformal(deque(adaptive["scores"], maxlen=1000),
                                        deque(adaptive["errors"], maxlen=200), adaptive["alpha"])
            group.drift.rows = deque(adaptive["drift"], maxlen=1000)


def _adaptive_checkpoint(models):
    return {
        str(horizon): {
            key: {"scores": list(group.conformal.scores), "errors": list(group.conformal.errors),
                  "alpha": group.conformal.alpha, "drift": list(group.drift.rows)}
            for key, group in model.regimes.items()
        }
        for horizon, model in models.items()
    }


def issue_online(store, model_dir, state, cutoff, *, expected_features=FEATURES, clock=_clock):
    """Issue a bounded current-minute forecast batch and persist maturity checkpoints."""
    from axiom_snapshots import iter_snapshots

    _forecast_tables(store)
    model_hash, trained, models = _load_models(model_dir, cutoff, expected_features)
    original = store.db.execute("SELECT body FROM forecast_checkpoints WHERE model_hash=?", (model_hash,)).fetchone()
    checkpoint = json.loads(zlib.decompress(original[0]) if isinstance(original[0], bytes) else original[0]) if original else {}
    progress = checkpoint.get("progress", {})
    _restore_adaptive(models, checkpoint.get("adaptive", {}))
    # Old batches cannot produce new issues. A skipped minute breaks
    # contiguity, so its outcomes are not later represented as observed labels.
    earliest = cutoff // MINUTE * MINUTE - 2 * MINUTE
    after = max(progress.get("end", -1), earliest, trained // MINUTE * MINUTE - MINUTE)
    issues, maturities = [], []
    rows = iter_snapshots(state, after, cutoff)
    report, _ = forecast_snapshots(models, rows, trained, cutoff, observer=issues.append,
                                   on_mature=maturities.append, progress=progress, clock=clock)
    if issues or maturities or progress.get("end", -1) > after:
        saved = zlib.compress(canonical({"progress": progress, "adaptive": _adaptive_checkpoint(models)}).encode(), 1)
        with store.transaction():
            current = store.db.execute("SELECT body FROM forecast_checkpoints WHERE model_hash=?", (model_hash,)).fetchone()
            if current != original:
                return {"status": "CONCURRENT_ISSUE", "model_hash": model_hash, "paper_authorized": False}
            store.db.executemany("INSERT OR IGNORE INTO forecast_issues VALUES(?,?,?,?,?)", (
                (model_hash, issue["snapshot_id"], issue["ts"], issue["minute_ms"], canonical(issue))
                for issue in issues
            ))
            store.db.executemany("INSERT OR IGNORE INTO forecast_maturities VALUES(?,?,?,?,?,?)", (
                (model_hash, outcome["snapshot_id"], outcome["horizon"], outcome["ts"],
                 outcome["observed_ms"], canonical(outcome))
                for outcome in maturities
            ))
            store.db.execute("INSERT INTO forecast_checkpoints VALUES(?,?) ON CONFLICT(model_hash) DO UPDATE SET body=excluded.body",
                             (model_hash, saved))
    return {"status": "ISSUED" if issues else "AWAITING_LIVE_SNAPSHOT", "model_hash": model_hash,
            "counts": report["counts"], "latest_forecasts": report["latest_forecasts"],
            "paper_authorized": False}


def exit_reason(now, deadline, *, hypothesis_invalid=False, risk_increased=False, net_hold_advantage=None):
    """Use only observed invalidation or certified incremental net economics."""
    if now >= deadline:
        return "POSITION_DEADLINE"
    if hypothesis_invalid:
        return "HYPOTHESIS_INVALIDATED"
    if risk_increased:
        return "RISK_INCREASED"
    if net_hold_advantage is not None and _float(net_hold_advantage) <= 0:
        return "NO_NET_HOLD_ADVANTAGE"
    return None
