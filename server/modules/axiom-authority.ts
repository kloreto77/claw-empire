import { createHash } from "node:crypto";
import { DatabaseSync } from "node:sqlite";

const day = 86_400_000;
const hash = /^[a-f0-9]{64}$/;
const requiredGates = ["sample", "paired_improvement", "stress", "drawdown", "coverage", "accounting"] as const;

type EvidenceRow = { id: string; ts: number; body: string };
export type AxiomProof = {
  evidenceId: string;
  strategyVersion: string;
  modelVersion: string;
  arm: string;
  days: number;
  closedTrades: number;
  matureForecasts: number;
};

function number(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function positiveInteger(value: unknown, minimum: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= minimum;
}

export function proofsFromEvidence(row: EvidenceRow, now: number): AxiomProof[] {
  if (!hash.test(row.id) || row.body.length > 1_048_576 || !positiveInteger(row.ts, 0) || row.ts > now) return [];
  // Science stores the Python-canonical body verbatim. Hash those actual bytes to
  // avoid depending on JS serialization of Python floating-point values.
  const digest = createHash("sha256")
    .update('{"body":').update(row.body).update(',"kind":"EXPERIMENT","ts":' + row.ts + "}")
    .digest("hex");
  if (digest !== row.id) return [];
  try {
    const body = JSON.parse(row.body);
    const { protocol, freeze_ms: freeze, start_ms: start, end_ms: end, strategy_version: strategy, arms } = body ?? {};
    if (
      protocol !== "AXIOM_PROSPECTIVE_V1" ||
      !positiveInteger(freeze, 0) || !positiveInteger(start, freeze) || !positiveInteger(end, start + 30 * day) ||
      end > row.ts || typeof strategy !== "string" || !/^[a-zA-Z0-9._-]{1,64}$/.test(strategy) ||
      !arms || typeof arms !== "object" || Array.isArray(arms)
    ) return [];
    return Object.entries(arms).flatMap(([name, value]) => {
      const arm = value as Record<string, unknown> | null;
      if (!arm || !/^[A-Za-z0-9_-]{1,64}$/.test(name) ||
          typeof arm.model_hash !== "string" || !hash.test(arm.model_hash) ||
          !positiveInteger(arm.closed_trades, 100) || !positiveInteger(arm.mature_forecasts, 200) ||
          !number(arm.effective_days) || arm.effective_days <= 0 ||
          !number(arm.daily_ci95_lower) || arm.daily_ci95_lower <= 0 ||
          !number(arm.weekly_ci95_lower) || arm.weekly_ci95_lower <= 0 ||
          arm.eligible_for_human_review !== true || !arm.gates ||
          !requiredGates.every(key => (arm.gates as Record<string, unknown>)[key] === true)) return [];
      return [{ evidenceId: row.id, strategyVersion: strategy, modelVersion: arm.model_hash, arm: name,
        days: Math.floor((end - start) / day), closedTrades: arm.closed_trades, matureForecasts: arm.mature_forecasts }];
    });
  } catch {
    return [];
  }
}

type Approval = { evidence_id: string; strategy_version: string; model_version: string; arm: string };
export function createAxiomAuthority(db: DatabaseSync, scienceFile: string) {
  db.exec(`CREATE TABLE IF NOT EXISTS axiom_paper_approvals (
    ts INTEGER PRIMARY KEY,
    evidence_id TEXT,
    strategy_version TEXT,
    model_version TEXT,
    arm TEXT
  )`);

  function evidence(now: number, evidenceId?: string) {
    let science: DatabaseSync | undefined;
    try {
      science = new DatabaseSync(scienceFile, { readOnly: true });
      const select = `SELECT e.id,e.ts,e.body FROM prospective_protocols p
        INNER JOIN evidence e ON e.id=p.evidence_id WHERE e.kind='EXPERIMENT' AND e.ts<=?`;
      const rows = evidenceId
        ? science.prepare(select + " AND e.id=?").all(now, evidenceId)
        : science.prepare(select + " ORDER BY e.ts DESC,e.id LIMIT 20").all(now);
      return (rows as EvidenceRow[]).flatMap(row => proofsFromEvidence(row, now));
    } catch {
      return [];
    } finally {
      science?.close();
    }
  }

  function approval(now: number) {
    const row = db.prepare("SELECT * FROM axiom_paper_approvals WHERE ts<=? ORDER BY ts DESC LIMIT 1")
      .get(now) as Approval | undefined;
    if (!row?.evidence_id) return null;
    return evidence(now, row.evidence_id).find(proof => proof.arm === row.arm &&
      proof.strategyVersion === row.strategy_version && proof.modelVersion === row.model_version) ?? null;
  }

  function record(now: number, proof?: AxiomProof) {
    const ts = db.prepare("SELECT MAX(ts) latest FROM axiom_paper_approvals").get()?.latest;
    if (typeof ts === "number" && ts >= now) throw Error("relógio do controle AXIOM retrocedeu");
    db.prepare("INSERT INTO axiom_paper_approvals VALUES(?,?,?,?,?)")
      .run(now, proof?.evidenceId ?? null, proof?.strategyVersion ?? null, proof?.modelVersion ?? null, proof?.arm ?? null);
  }

  function approve(evidenceId: string, arm: string, now: number) {
    const proof = evidence(now, evidenceId).find(item => item.arm === arm);
    if (!proof) throw Error("dossiê prospectivo indisponível");
    record(now, proof);
    return proof;
  }

  return { evidence, approval, approve, revoke: (now: number) => record(now) };
}
