type AxiomStatus = { stage: string } | null;

/** Translate backend state without inventing activity when it cannot be observed. */
export function axiomOfficeStatus(status: AxiomStatus): {label: string; working: boolean} {
  if (!status) return {label: "Estado indisponível", working: false};
  const states: Record<string, {label: string; working: boolean}> = {
    STOPPED: {label: "Parado", working: false},
    CONNECTING: {label: "Conectando", working: false},
    SYNCING: {label: "Sincronizando livros", working: false},
    COLLECT_ONLY: {label: "Coletando dados", working: true},
    RECONNECTING: {label: "Reconectando", working: false},
    BLOCKED: {label: "Bloqueado", working: false},
    PAUSED: {label: "Pausado", working: false},
    PAPER_RUNNING: {label: "Operação simulada", working: true},
  };
  return states[status.stage] ?? {label: "Estado desconhecido", working: false};
}
