"""Schedule immutable, bounded model candidates from closed initial observations."""
from pathlib import Path
from time import time_ns

from axiom_science import canonical, digest

DAY = 86_400_000
MINUTE = 60_000
LEASE = 6 * 60 * MINUTE


def run_training(store, paths, cutoff, state, quality, train):
    first = quality.get("first_minute")
    start = None if first is None else ((first + DAY - 1) // DAY) * DAY
    end = None if start is None else start + 44 * DAY
    store.db.execute("""CREATE TABLE IF NOT EXISTS training_jobs(
        id TEXT PRIMARY KEY, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
        state TEXT NOT NULL, started_ms INTEGER NOT NULL, finished_ms INTEGER, detail TEXT)""")
    if (end is None or cutoff < end or quality.get("minute_days", 0) < 44
            or len(quality.get("symbols", ())) < 12
            or quality.get("last_minute") is None or quality["last_minute"] < end - MINUTE):
        return {"status": "WAITING_DATA"}
    identity = digest({"protocol": "initial-30-7-7", "start_ms": start, "end_ms": end})
    parent = Path(state) / "candidates"
    target = parent / identity
    with store.transaction():
        db = store.db
        row = db.execute("SELECT state,started_ms,detail FROM training_jobs WHERE id=?", (identity,)).fetchone()
        if row and row[0] == "DONE":
            import json
            return {"status": "DONE", "candidate_id": identity, "path": json.loads(row[2])["path"]}
        if row and (row[0] == "RUNNING" and cutoff - row[1] < LEASE or cutoff - row[1] < DAY):
            return {"status": row[0], "candidate_id": identity}
        if target.exists():
            # Preserve any interrupted output, then use a distinct immutable attempt.
            target = parent / (identity + "-" + str(cutoff))
        db.execute("""INSERT INTO training_jobs(id,start_ms,end_ms,state,started_ms,detail)
            VALUES(?,?,?,'RUNNING',?,?)
            ON CONFLICT(id) DO UPDATE SET state='RUNNING',started_ms=excluded.started_ms,
            finished_ms=NULL,detail=excluded.detail""",
            (identity, start, end, cutoff, canonical({"path": str(target)})))
    try:
        from axiom_experiments import SIMPLE
        baseline = train(paths, start, end, target / "baseline", store, features=SIMPLE)
        result = train(paths, start, end, target / "candidate", store)
        if baseline["data_sha256"] != result["data_sha256"]:
            raise ValueError("baseline and candidate datasets differ")
        state_name = "DONE"
        detail = {"path": str(target / "candidate"), "baseline_path": str(target / "baseline"),
                  "manifest": result}
    except Exception as error:
        state_name = "FAILED"
        detail = {"failure_type": type(error).__name__, "path": str(target)}
    finished = max(cutoff, time_ns() // 1_000_000)
    store.db.execute("UPDATE training_jobs SET state=?,finished_ms=?,detail=? WHERE id=? AND started_ms=?",
                     (state_name, finished, canonical(detail), identity, cutoff))
    return {"status": state_name, "candidate_id": identity, **detail}


def trained_models(store):
    import json
    store.db.execute("""CREATE TABLE IF NOT EXISTS training_jobs(
        id TEXT PRIMARY KEY, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
        state TEXT NOT NULL, started_ms INTEGER NOT NULL, finished_ms INTEGER, detail TEXT)""")
    row = store.db.execute(
        "SELECT detail FROM training_jobs WHERE state='DONE' ORDER BY finished_ms DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None, None
    detail = json.loads(row[0])
    return Path(detail["path"]), Path(detail["baseline_path"])
