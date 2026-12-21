import { spawn, type ChildProcess } from "node:child_process";
import { existsSync, mkdirSync } from "node:fs";
import { constants, setPriority } from "node:os";
import { fileURLToPath } from "node:url";

type Job = { id: string; state: string };
type Experiment = { status?: string; jobs?: Job[] };
type Result = {
  as_of_ms: number;
  source_files: number;
  minute_days: number;
  symbols: string[];
  invalid_records: number;
  records: Record<string, number>;
  evidence_id: string;
  paper_authorized: false;
  supervisor_configured?: boolean;
  jobs?: Job[];
  retention?: Record<string, unknown>;
  experiment?: Experiment;
  cycle?: Record<string, unknown>;
  prospective?: Record<string, unknown>;
  training?: Record<string, unknown>;
};

export function createAxiomWorker(dataDir: string, stateDir: string, onComplete = () => {}) {
  const executable = fileURLToPath(new URL("../../axiom-worker/axiom-worker.exe", import.meta.url));
  const children = new Map<"maintenance" | "experiment" | "cycle", ChildProcess>();
  let last: Result | null = null;
  let experiment: Experiment | undefined;
  let cycle: Record<string, unknown> | undefined;
  let cycleError = "";
  let prospective: Record<string, unknown> | undefined;
  let training: Record<string, unknown> | undefined;
  let error = "", experimentError = "", started = 0, finished = 0, lastExperiment = 0;
  let closing = false;

  function status() {
    return {
      available: existsSync(executable), running: children.has("maintenance"),
      experimenting: children.has("experiment"), experimentError,
      cycling: children.has("cycle"), cycleError, cycle, prospective, training,
      last: last && { ...last, experiment: { ...experiment, ...last.experiment } },
      error, started, finished,
    };
  }

  function run(command: "scan" | "tick" | "experiment" | "cycle", request?: object) {
    const scientific = command === "experiment";
    const slot = scientific ? "experiment" : command === "cycle" ? "cycle" : "maintenance";
    if (closing || children.has(slot)) return status();
    if (!existsSync(executable)) {
      error = "Worker Python empacotado indisponível.";
      return status();
    }
    mkdirSync(stateDir, { recursive: true });
    if (scientific) {
      experimentError = "";
      lastExperiment = Date.now();
    } else if (command === "cycle") {
      cycleError = "";
    } else {
      error = "";
      started = Date.now();
    }

    const env: NodeJS.ProcessEnv = {};
    for (const key of ["SystemRoot", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "COMSPEC", "TZ"]) {
      if (process.env[key]) env[key] = process.env[key];
    }
    if (command === "tick" && process.env.OPENROUTER_API_KEY) env.OPENROUTER_API_KEY = process.env.OPENROUTER_API_KEY;
    env.PYTHONUTF8 = "1";
    env.OMP_NUM_THREADS = env.OPENBLAS_NUM_THREADS = scientific ? "1" : "2";

    const payload = command === "cycle" && request ? JSON.stringify(request) : undefined;
    if (payload && Buffer.byteLength(payload) > 4 * 1024 * 1024) {
      cycleError = "Snapshot operacional excede limite.";
      return status();
    }
    const child = spawn(executable, ["--data", dataDir, "--state", stateDir, command], {
      windowsHide: true, stdio: [command === "cycle" ? "pipe" : "ignore", "pipe", "pipe"], env,
    });
    child.stdin?.on("error", () => { /* Process exit reports failure. */ });
    child.stdin?.end(payload);
    children.set(slot, child);
    if (scientific && child.pid) {
      try { setPriority(child.pid, constants.priority.PRIORITY_BELOW_NORMAL); } catch { /* best effort */ }
    }
    let buffer = "", failure = "";
    child.stdout?.setEncoding("utf8");
    child.stdout?.on("data", (chunk: string) => {
      if (buffer.length + chunk.length > 1024 * 1024) {
        failure = "Resposta do worker excedeu limite.";
        child.kill();
      } else buffer += chunk;
    });
    child.stderr?.resume();
    child.on("error", () => { failure = "Não foi possível iniciar o worker."; });
    const deadline = setTimeout(() => {
      failure = "Tempo limite do worker excedido.";
      child.kill();
    }, scientific ? 5 * 60 * 60_000 : command === "tick" ? 15 * 60_000 : 180_000);
    deadline.unref();

    child.on("close", code => {
      clearTimeout(deadline);
      children.delete(slot);
      if (!scientific && command !== "cycle") {
        finished = Date.now();
        try { onComplete(); } catch { error = "Não foi possível atualizar o uso de disco."; }
      }
      if (closing) return;
      try {
        if (failure || code !== 0) throw new Error(failure || `Worker retornou código ${code}.`);
        const result = JSON.parse(buffer) as Result;
        if (result.paper_authorized !== false || !Number.isFinite(result.as_of_ms) ||
            !Array.isArray(result.symbols) || typeof result.evidence_id !== "string" ||
            !Number.isInteger(result.minute_days)) throw new Error("Resposta inválida do worker.");
        if (scientific) {
          prospective = result.prospective;
          training = result.training;
          experiment = result.experiment;
          if (last) last.experiment = result.experiment;
        } else if (command === "cycle") {
          cycle = result.cycle;
        } else {
          last = { ...last, ...result };
          if (command === "tick" && result.minute_days >= 44 && Date.now() - lastExperiment >= 60 * 60_000) {
            run("experiment");
          }
        }
      } catch (cause) {
        const message = cause instanceof SyntaxError ? "Resposta inválida do worker." : String((cause as Error).message);
        if (scientific) experimentError = message;
        else if (command === "cycle") cycleError = message;
        else error = message;
      }
    });
    return status();
  }

  function stop() {
    closing = true;
    for (const child of children.values()) child.kill();
  }
  return { status, scan: () => run("scan"), tick: () => run("tick"), cycle: (request?: object) => run("cycle", request), stop };
}
