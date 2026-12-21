"""Prospectively frozen, reproducible shadow evaluation and immutable evidence."""

from datetime import date, datetime, time, timedelta, timezone
import json
from math import isfinite
from time import time_ns
from zoneinfo import ZoneInfo

import numpy as np

from axiom_science import canonical, digest

PROTOCOL = "AXIOM_PROSPECTIVE_V1"
ZONE = ZoneInfo("America/Sao_Paulo")
MATURITY_MS = 120 * 60_000
BASELINE = "baseline"
# Nominal, one-factor sensitivities from AXIOM V1 and their combined stress.
NOMINAL = "500ms_10bps_0bps"
STRESS = "2000ms_20bps_10bps"
SCENARIOS = (
    NOMINAL, "100ms_10bps_0bps", "2000ms_10bps_0bps",
    "500ms_5bps_0bps", "500ms_20bps_0bps",
    "500ms_10bps_5bps", "500ms_10bps_10bps", STRESS,
)
CAPITAL = 100_000
MIN_EFFECTIVE_DAYS = 15
MAX_FAMILY = 16
BOOTSTRAP_REPLICATES = 9_999


def _day(ts):
    return datetime.fromtimestamp(ts / 1000, timezone.utc).astimezone(ZONE).date()


def _midnight(day):
    return int(datetime.combine(day, time.min, tzinfo=ZONE).timestamp()) * 1000


def _clock_ms():
    return time_ns() // 1_000_000


def _timestamp(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid timestamp")
    return value


def _sha(value):
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("invalid sha256")
    return value


def _number(value):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise ValueError("invalid non-negative number")
    return value


def _name(value):
    return isinstance(value, str) and 0 < len(value) <= 64 and value.isascii() and value.replace("_", "").isalnum()


def effective_days(values):
    """Conservative initial positive autocorrelation ESS for paired daily returns."""
    values = np.asarray(values, dtype=float)
    if len(values) < 2:
        return 0.0
    centered = values - values.mean()
    scale = float(centered @ centered)
    if scale <= 0:
        return 0.0
    total = 0.0
    for lag in range(1, len(values) // 2 + 1, 2):
        correlations = sum(float(centered[:-k] @ centered[k:]) / scale
                           for k in (lag, lag + 1))
        if correlations <= 0:
            break
        total += correlations
    return float(len(values) / (1 + 2 * total))


def holm_adjust(p_values):
    running = 0.0
    adjusted = {}
    for rank, (name, p_value) in enumerate(sorted(p_values.items(), key=lambda row: row[1])):
        running = max(running, min(1.0, p_value * (len(p_values) - rank)))
        adjusted[name] = running
    return adjusted


def _paired_bootstrap(values, block, family_size):
    days = len(values)
    generator = np.random.default_rng(42)
    starts = generator.integers(0, days, size=(BOOTSTRAP_REPLICATES, (days + block - 1)//block))
    indices = ((starts[:, :, None] + np.arange(block)) % days).reshape(BOOTSTRAP_REPLICATES, -1)
    sample_means = np.asarray(values)[indices[:, :days]].mean(axis=1)
    observed = float(np.mean(values))
    # Center paired blocks under the zero-mean null. Finite simulation correction.
    p_value = (1 + int(np.count_nonzero(sample_means - observed >= observed))) / (BOOTSTRAP_REPLICATES + 1)
    # Simultaneous one-sided 95% confidence limit; also report Holm adjusted tests.
    lower = observed - float(np.quantile(sample_means - observed, 1 - .05 / family_size))
    return lower, p_value


def _check_equity(result):
    if not isinstance(result, dict) or set(result) != {
        "open_brl", "close_brl", "high_brl", "low_brl", "max_drawdown",
        "closed_trades", "violations", "unresolved_exposure",
    }:
        raise ValueError("invalid daily equity result")
    start, close, high, low, drawdown = (
        _number(result[key]) for key in ("open_brl", "close_brl", "high_brl", "low_brl", "max_drawdown")
    )
    for key in ("closed_trades", "violations", "unresolved_exposure"):
        _timestamp(result[key])
    minimum_dd = max(1 - low / start, 1 - close / high) if start and high else 1.0
    maximum_dd = 1 - low / high if high else 1.0
    if not (0 < low <= min(start, close) <= max(start, close) <= high
            and minimum_dd - 1e-10 <= drawdown <= maximum_dd + 1e-10):
        raise ValueError("inconsistent observed equity path")


def _check_interval(row):
    if not isinstance(row, dict) or set(row) != {
        "count", "covered", "interval_score_sum", "fixed_interval_score_sum",
    }:
        raise ValueError("invalid forecast metrics")
    count, covered = _timestamp(row["count"]), _timestamp(row["covered"])
    score = _number(row["interval_score_sum"])
    fixed = _number(row["fixed_interval_score_sum"])
    if covered > count or (not count and (score or fixed)):
        raise ValueError("inconsistent forecast metrics")


def _validate_day(body, manifest):
    if not isinstance(body, dict) or set(body) != {"day", "sources", "arms"}:
        raise ValueError("invalid day")
    if not isinstance(body["sources"], dict) or set(body["sources"]) != {"market", "forecasts", "execution"}:
        raise ValueError("reproducible input hashes required")
    for fingerprint in body["sources"].values():
        _sha(fingerprint)
    expected = {BASELINE: manifest["baseline_hash"], **manifest["challengers"]}
    if not isinstance(body["arms"], dict) or set(body["arms"]) != set(expected):
        raise ValueError("unpaired carryover")
    observations = {}
    for name, arm in body["arms"].items():
        if (not isinstance(arm, dict) or set(arm) != {"model_hash", "scenarios", "regimes"}
                or arm["model_hash"] != expected[name] or not isinstance(arm["scenarios"], dict)
                or set(arm["scenarios"]) != set(SCENARIOS)):
            raise ValueError("unfrozen arm or missing scenario")
        for result in arm["scenarios"].values():
            _check_equity(result)
        if not isinstance(arm["regimes"], dict) or len(arm["regimes"]) > 32:
            raise ValueError("invalid regime catalog")
        counts = {}
        for regime, metrics in arm["regimes"].items():
            if not _name(regime) or not isinstance(metrics, dict) or set(metrics) != {"eligible", "selected"}:
                raise ValueError("invalid regime metrics")
            eligible, selected = metrics["eligible"], metrics["selected"]
            _check_interval(eligible)
            _check_interval(selected)
            if any(selected[key] > eligible[key] for key in eligible):
                raise ValueError("selected forecasts must be a subset of eligible forecasts")
            counts[regime] = eligible["count"]
        observations[name] = counts
    if any(counts != observations[BASELINE] for counts in observations.values()):
        raise ValueError("unpaired eligible forecasts")


def _equity(rows):
    peak = CAPITAL
    drawdown = 0.0
    previous = CAPITAL
    daily_returns = []
    for row in rows:
        if abs(row["open_brl"] - previous) > .005:
            raise ValueError("non-contiguous daily equity")
        drawdown = max(drawdown, row["max_drawdown"], 1 - row["low_brl"] / peak)
        peak = max(peak, row["high_brl"])
        previous = row["close_brl"]
        # Same initial notional for paired arms and every cost scenario.
        daily_returns.append((row["close_brl"] - row["open_brl"]) / CAPITAL)
    return {"daily_returns": daily_returns, "drawdown": drawdown, "pnl_brl": previous - CAPITAL,
            "closed_trades": sum(row["closed_trades"] for row in rows),
            "violations": sum(row["violations"] for row in rows),
            "unresolved_exposure": sum(row["unresolved_exposure"] for row in rows)}


def _intervals(rows):
    totals = {}
    for row in rows:
        for regime, metrics in row.items():
            buckets = totals.setdefault(regime, {
                selection: dict.fromkeys(metrics[selection], 0) for selection in ("eligible", "selected")
            })
            for selection, values in metrics.items():
                for key, value in values.items():
                    buckets[selection][key] += value
    overall = {
        selection: {key: sum(row[selection][key] for row in totals.values())
                    for key in ("count", "covered", "interval_score_sum", "fixed_interval_score_sum")}
        for selection in ("eligible", "selected")
    }
    def summarize(bucket):
        count = bucket["count"]
        return {"count": count, "coverage": bucket["covered"] / count if count else None,
                "interval_score": bucket["interval_score_sum"] / count if count else None,
                "fixed_interval_score": bucket["fixed_interval_score_sum"] / count if count else None}
    return {
        "overall": {key: summarize(bucket) for key, bucket in overall.items()},
        "regimes": {name: {key: summarize(bucket) for key, bucket in buckets.items()}
                    for name, buckets in sorted(totals.items())},
    }


def _coverage_pass(row):
    return (row["count"] > 0 and .85 <= row["coverage"] <= .95
            and row["interval_score"] <= row["fixed_interval_score"])


def evaluate_holdout(manifest, entries):
    """Calculate preregistered family tests from strictly paired sealed days."""
    family = manifest["challengers"]
    by_arm = {}
    for name in (BASELINE, *family):
        arm_days = [entry["arms"][name] for entry in entries]
        by_arm[name] = {
            scenario: _equity([day["scenarios"][scenario] for day in arm_days]) for scenario in SCENARIOS
        }
    baseline = by_arm[BASELINE]
    reports, daily_p, weekly_p = {}, {}, {}
    for name, model_hash in family.items():
        arm = by_arm[name]
        paired = np.asarray(arm[NOMINAL]["daily_returns"]) - np.asarray(baseline[NOMINAL]["daily_returns"])
        daily_lower, daily_p[name] = _paired_bootstrap(paired, 1, len(family))
        weekly_lower, weekly_p[name] = _paired_bootstrap(paired, 7, len(family))
        forecasts = _intervals([entry["arms"][name]["regimes"] for entry in entries])
        mature = forecasts["overall"]["eligible"]["count"]
        selected = forecasts["overall"]["selected"]
        closed = arm[NOMINAL]["closed_trades"]
        ess = effective_days(paired)
        stressed = arm[STRESS]["pnl_brl"]
        baseline_stressed = baseline[STRESS]["pnl_brl"]
        candidates = [{key: stats[key] for key in stats if key != "daily_returns"}
                      for stats in (arm[NOMINAL], baseline[NOMINAL])]
        drawdown = arm[NOMINAL]["drawdown"]
        baseline_dd = baseline[NOMINAL]["drawdown"]
        gates = {
            "sample": closed >= 100 and mature >= 200 and ess >= MIN_EFFECTIVE_DAYS,
            "stress": stressed > 0 and stressed > baseline_stressed,
            "drawdown": drawdown <= 1.1 * baseline_dd,
            "coverage": _coverage_pass(forecasts["overall"]["eligible"]) and _coverage_pass(selected),
            "accounting": all(not stats["violations"] and not stats["unresolved_exposure"]
                              for arm_scenarios in (arm, baseline) for stats in arm_scenarios.values()),
        }
        reports[name] = {
            "model_hash": model_hash, "closed_trades": closed, "mature_forecasts": mature,
            "effective_days": ess, "daily_ci95_lower": daily_lower, "weekly_ci95_lower": weekly_lower,
            "net_mean_brl_per_day": float(paired.mean()) * CAPITAL,
            "candidate": candidates[0], "baseline": candidates[1], "forecast_intervals": forecasts,
            "cost_sensitivity": {scenario: {"candidate_pnl_brl": arm[scenario]["pnl_brl"],
                                            "baseline_pnl_brl": baseline[scenario]["pnl_brl"]}
                                 for scenario in SCENARIOS},
            "gates": gates,
        }
    daily_adjusted = holm_adjust(daily_p)
    weekly_adjusted = holm_adjust(weekly_p)
    for name, result in reports.items():
        result["daily_holm_p"] = daily_adjusted[name]
        result["weekly_holm_p"] = weekly_adjusted[name]
        result["gates"]["paired_improvement"] = (
            min(result["daily_ci95_lower"], result["weekly_ci95_lower"]) > 0
            and max(result["daily_holm_p"], result["weekly_holm_p"]) <= .05
        )
        result["eligible_for_human_review"] = all(result["gates"].values())
    return reports


class ProspectiveValidation:
    def __init__(self, store, *, clock=_clock_ms):
        self.store = store
        self.clock = clock
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS prospective_protocols(
                id TEXT PRIMARY KEY, freeze_ms INTEGER NOT NULL,
                start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
                manifest TEXT NOT NULL, evidence_id TEXT REFERENCES evidence(id)
            );
            CREATE TABLE IF NOT EXISTS prospective_days(
                protocol TEXT NOT NULL REFERENCES prospective_protocols(id),
                day TEXT NOT NULL, observed_at_ms INTEGER NOT NULL,
                body TEXT NOT NULL, PRIMARY KEY(protocol,day)
            );
        """)

    def register(self, freeze_ms, start_ms, end_ms, *, strategy_version, baseline_hash,
                 challengers, model_locations=None):
        """Freeze a complete, disjoint family before any holdout observation."""
        freeze_ms, start_ms, end_ms = map(_timestamp, (freeze_ms, start_ms, end_ms))
        start_day, end_day = _day(start_ms), _day(end_ms)
        if (not freeze_ms < start_ms or start_ms != _midnight(start_day) or end_ms != _midnight(end_day)
                or not 30 <= (end_day - start_day).days <= 366):
            raise ValueError("freeze must precede at least 30 complete local days")
        if not isinstance(strategy_version, str) or not strategy_version.strip() or len(strategy_version) > 100:
            raise ValueError("invalid strategy version")
        _sha(baseline_hash)
        if (not isinstance(challengers, dict) or not 1 <= len(challengers) <= MAX_FAMILY
                or any(not _name(name) or name == BASELINE for name in challengers)):
            raise ValueError("invalid frozen hypothesis family")
        hashes = [baseline_hash, *map(_sha, challengers.values())]
        if len(set(hashes)) != len(hashes):
            raise ValueError("duplicate model fingerprint")
        manifest = {
            "protocol": PROTOCOL, "strategy_version": strategy_version,
            "baseline_hash": baseline_hash, "challengers": challengers,
            "scenarios": SCENARIOS, "min_effective_days": MIN_EFFECTIVE_DAYS,
            "seed": 42, "bootstrap_replicates": BOOTSTRAP_REPLICATES,
        }
        if model_locations is not None:
            manifest["model_locations"] = model_locations
        identity = digest([manifest, freeze_ms, start_ms, end_ms])
        with self.store.transaction():
            db = self.store.db
            if db.execute("SELECT 1 FROM prospective_protocols WHERE id=?", (identity,)).fetchone():
                return identity
            if not freeze_ms <= self.clock() < start_ms:
                raise ValueError("holdout must be registered prospectively")
            serialized = canonical(manifest)
            overlapping = db.execute("""
                SELECT id,start_ms,end_ms,manifest FROM prospective_protocols
                WHERE start_ms<? AND end_ms>? LIMIT 1
            """, (end_ms, start_ms)).fetchone()
            if overlapping:
                if overlapping[1:] == (start_ms, end_ms, serialized):
                    return overlapping[0]
                raise ValueError("holdout periods must be disjoint")
            db.execute("INSERT INTO prospective_protocols VALUES(?,?,?,?,?,NULL)",
                       (identity, freeze_ms, start_ms, end_ms, serialized))
        return identity

    def record_day(self, identity, observed_at_ms, body):
        observed_at_ms = _timestamp(observed_at_ms)
        if not isinstance(body, dict) or not isinstance(body.get("day"), str):
            raise ValueError("missing observed day")
        day = date.fromisoformat(body["day"])
        if day.isoformat() != body["day"]:
            raise ValueError("non-canonical date")
        day_start = _midnight(day)
        next_day = _midnight(day + timedelta(days=1))
        # Seal live observations after maturation and before the next day closes.
        if not next_day + MATURITY_MS <= observed_at_ms < _midnight(day + timedelta(days=2)):
            raise ValueError("observations must be sealed during the next local day")
        with self.store.transaction():
            db = self.store.db
            protocol = db.execute("""
                SELECT start_ms,end_ms,manifest,evidence_id FROM prospective_protocols WHERE id=?
            """, (identity,)).fetchone()
            if not protocol:
                raise ValueError("unknown holdout")
            start_ms, end_ms, manifest, evidence_id = protocol
            if not start_ms <= day_start < end_ms:
                raise ValueError("day outside holdout")
            _validate_day(body, json.loads(manifest))
            raw = canonical(body)
            old = db.execute("SELECT observed_at_ms,body FROM prospective_days WHERE protocol=? AND day=?",
                             (identity, body["day"])).fetchone()
            if old:
                if old[1] != raw:
                    raise ValueError("immutable prospective observation")
                return
            if evidence_id is not None:
                raise ValueError("holdout already sealed")
            if not observed_at_ms <= self.clock() < _midnight(day + timedelta(days=2)):
                raise ValueError("observation cannot be backfilled or future-dated")
            db.execute("INSERT INTO prospective_days VALUES(?,?,?,?)",
                       (identity, body["day"], observed_at_ms, raw))

    def evaluate_due(self, cutoff):
        """Seal completed holdouts after the final observation deadline."""
        cutoff = _timestamp(cutoff)
        if cutoff > self.clock():
            raise ValueError("holdout cutoff is in the future")
        db = self.store.db
        pending = db.execute("""
            SELECT id,freeze_ms,start_ms,end_ms,manifest FROM prospective_protocols
            WHERE end_ms<=? AND evidence_id IS NULL ORDER BY end_ms
        """, (cutoff,)).fetchall()
        output = []
        for identity, freeze_ms, start_ms, end_ms, manifest in pending:
            start_day, end_day = _day(start_ms), _day(end_ms)
            if cutoff < _midnight(end_day + timedelta(days=1)):
                continue
            frozen = json.loads(manifest)
            raw = db.execute("""
                SELECT day,body FROM prospective_days WHERE protocol=? AND observed_at_ms<=? ORDER BY day
            """, (identity, cutoff)).fetchall()
            required = [(start_day + timedelta(days=offset)).isoformat()
                        for offset in range((end_day - start_day).days)]
            result = {
                "protocol": PROTOCOL, "holdout_id": identity,
                "strategy_version": frozen["strategy_version"], "freeze_ms": freeze_ms,
                "start_ms": start_ms, "end_ms": end_ms, "paper_authorized": False,
                "promotion_authorized": False, "arms": {}, "days": len(required),
                "observed_days": len(raw), "observations_sha256": digest(raw),
                "status": "INCONCLUSIVE", "eligible_for_human_review": False,
            }
            if [label for label, _ in raw] == required:
                try:
                    arms = evaluate_holdout(frozen, [json.loads(body) for _, body in raw])
                    eligible = any(arm["eligible_for_human_review"] for arm in arms.values())
                    result.update(arms=arms, eligible_for_human_review=eligible,
                                  status="ELIGIBLE_FOR_HUMAN_REVIEW" if eligible else "INCONCLUSIVE")
                except ValueError:
                    result["reason"] = "INCONSISTENT_EQUITY_PATH"
            else:
                result["reason"] = "MISSING_PROSPECTIVE_DAYS"
            with self.store.transaction():
                existing = db.execute("SELECT evidence_id FROM prospective_protocols WHERE id=?",
                                      (identity,)).fetchone()[0]
                if existing is not None:
                    continue
                evidence_id = self.store.evidence("EXPERIMENT", cutoff, result)
                db.execute("UPDATE prospective_protocols SET evidence_id=? WHERE id=?", (evidence_id, identity))
            output.append({"holdout_id": identity, "evidence_id": evidence_id, "status": result["status"]})
        return output
