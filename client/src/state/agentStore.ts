import { useSyncExternalStore } from "react";
import type {
  AgentMode,
  GuardrailRule,
  PermissionRequest,
  StepStatus,
  TelemetryState,
  TimelineStep,
  TranscriptEntry,
  WorkflowGroup,
} from "../types/events";

export type { AgentMode };

export interface AgentStoreState {
  mode: AgentMode;
  connected: boolean;
  micActive: boolean;
  micStreaming: boolean;
  micMuted: boolean;
  micWarning: string | null;
  assistantSpeaking: boolean;
  vadSpeaking: boolean;
  audioLevel: number;
  lastAction: string;
  lastStopLatencyMs: number | null;
  error: string | null;
  serverWakingMessage: string | null;
  hasBridgeEverConnected: boolean;
  localBridgeStatus: "idle" | "connecting" | "connected" | "denied" | "error";
  localBridgeError: string | null;
  blockedPopup: { label: string; url: string } | null;
  sessionId: string;
  pairCode: string;
  telemetry: TelemetryState;
  transcripts: TranscriptEntry[];
  workflows: WorkflowGroup[];
  guardrailRules: GuardrailRule[];
  pendingPermission: PermissionRequest | null;
}

const SESSION_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";

function generateSessionCode(): string {
  const bytes = new Uint8Array(6);
  if (typeof crypto !== "undefined" && crypto.getRandomValues) {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 6; i++) bytes[i] = Math.floor(Math.random() * 256);
  }
  const chars = Array.from(bytes, (b) => SESSION_ALPHABET[b % SESSION_ALPHABET.length]).join("");
  return `${chars.slice(0, 3)}-${chars.slice(3)}`;
}

function getOrCreateSessionId(): string {
  try {
    if (typeof sessionStorage !== "undefined") {
      const existing = sessionStorage.getItem("voiceos_session_id");
      if (existing && existing.trim()) return existing.trim().toUpperCase();
      const created = generateSessionCode();
      sessionStorage.setItem("voiceos_session_id", created);
      return created;
    }
  } catch {
    // Ignore storage errors
  }
  return generateSessionCode();
}

const initialSessionId = getOrCreateSessionId();

const initialState: AgentStoreState = {
  mode: "IDLE",
  connected: false,
  micActive: false,
  micStreaming: false,
  micMuted: false,
  micWarning: null,
  assistantSpeaking: false,
  vadSpeaking: false,
  audioLevel: 0,
  lastAction: "Ready",
  lastStopLatencyMs: null,
  error: null,
  serverWakingMessage: null,
  hasBridgeEverConnected: false,
  localBridgeStatus: "idle",
  localBridgeError: null,
  blockedPopup: null,
  sessionId: initialSessionId,
  pairCode: "",
  telemetry: {
    geminiLive: "standby",
    indexedApps: 0,
    osBridge: "unpaired",
    capabilities: null,
  },
  transcripts: [],
  workflows: [],
  guardrailRules: [],
  pendingPermission: null,
};

type Listener = () => void;

function deriveWorkflowStatus(steps: TimelineStep[], fallback: StepStatus): StepStatus {
  if (steps.some((s) => s.status === "AWAITING_PERMISSION")) return "AWAITING_PERMISSION";
  if (steps.some((s) => s.status === "RUNNING")) return "RUNNING";
  if (steps.some((s) => s.status === "ABORTED")) return "ABORTED";
  if (steps.some((s) => s.status === "BLOCKED")) return "BLOCKED";
  if (steps.some((s) => s.verified === false)) return "BLOCKED";
  if (steps.length > 0 && steps.every((s) => s.status === "SUCCESS")) return "SUCCESS";
  return fallback;
}

class AgentStore {
  private state: AgentStoreState = { ...initialState };
  private listeners = new Set<Listener>();

  getState = (): AgentStoreState => this.state;

  setState(partial: Partial<AgentStoreState>): void {
    this.state = { ...this.state, ...partial };
    for (const listener of this.listeners) {
      listener();
    }
  }

  appendTranscript(entry: Omit<TranscriptEntry, "id">): void {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    const isSessionSystemNotice =
      entry.speaker === "system" &&
      (entry.text.startsWith("Web Mode ready (session ") ||
        entry.text.startsWith("Connected to "));
    const baseList = isSessionSystemNotice
      ? this.state.transcripts.filter(
          (item) =>
            !(
              item.speaker === "system" &&
              (item.text.startsWith("Web Mode ready (session ") ||
                item.text.startsWith("Connected to "))
            )
        )
      : this.state.transcripts;

    // Merge consecutive streaming assistant fragments from the same turn_id into one bubble
    const last = baseList[baseList.length - 1];
    if (
      entry.speaker === "assistant" &&
      entry.turnId !== undefined &&
      last &&
      last.speaker === "assistant" &&
      last.turnId === entry.turnId
    ) {
      const incoming = entry.text.trim();
      if (!incoming) return;
      const existing = last.text.trimEnd();
      const needsSpace =
        existing.length > 0 &&
        !/^[,.;:!?\])]/.test(incoming) &&
        !/[\s(\["'-]$/.test(existing);
      const merged: TranscriptEntry = {
        ...last,
        text: existing.endsWith(incoming)
          ? existing
          : `${existing}${needsSpace ? " " : ""}${incoming}`,
        timestampMs: entry.timestampMs,
      };
      this.setState({ transcripts: [...baseList.slice(0, -1), merged] });
      return;
    }

    const next = [...baseList.slice(-49), { ...entry, id }];
    this.setState({ transcripts: next });
  }

  startWorkflow(workflowId: string, goal: string, totalSteps: number): void {
    const existing = this.state.workflows.find((w) => w.workflowId === workflowId);
    if (existing) return;
    const wf: WorkflowGroup = {
      workflowId,
      goal,
      totalSteps: Math.max(1, totalSteps),
      status: "RUNNING",
      steps: [],
      timestampMs: Date.now(),
    };
    this.setState({ workflows: [wf, ...this.state.workflows.slice(0, 14)] });
  }

  upsertWorkflowStep(step: Omit<TimelineStep, "id">): void {
    const workflows = [...this.state.workflows];
    let wfIdx = workflows.findIndex((w) => w.workflowId === step.workflowId);
    if (wfIdx === -1) {
      workflows.unshift({
        workflowId: step.workflowId,
        goal: step.toolName,
        totalSteps: Math.max(1, step.totalSteps),
        status: step.status,
        steps: [],
        timestampMs: step.timestampMs,
      });
      wfIdx = 0;
    }

    const wf = { ...workflows[wfIdx] };
    const steps = [...wf.steps];
    const stepIdx = steps.findIndex(
      (s) => s.stepIndex === step.stepIndex && s.toolName === step.toolName
    );
    if (stepIdx === -1) {
      steps.push({
        ...step,
        id: `${step.workflowId}-${step.stepIndex}-${Date.now()}`,
      });
    } else {
      steps[stepIdx] = { ...steps[stepIdx], ...step };
    }
    wf.steps = steps;
    wf.totalSteps = Math.max(wf.totalSteps, step.totalSteps);
    wf.status = deriveWorkflowStatus(steps, wf.status);
    workflows[wfIdx] = wf;
    this.setState({ workflows: workflows.slice(0, 15) });
  }

  completeWorkflow(workflowId: string): void {
    const workflows = this.state.workflows.map((wf) => {
      if (wf.workflowId !== workflowId) return wf;
      return {
        ...wf,
        status: deriveWorkflowStatus(wf.steps, wf.status),
      };
    });
    this.setState({ workflows });
  }

  markWorkflowAborted(detail: string, latencyMs?: number): void {
    const workflows = this.state.workflows.map((wf) => {
      if (wf.status !== "RUNNING" && wf.status !== "AWAITING_PERMISSION") {
        return wf;
      }
      const nextSteps = wf.steps.map((s) =>
        s.status === "RUNNING" || s.status === "AWAITING_PERMISSION"
          ? { ...s, status: "ABORTED" as const, detail }
          : s
      );
      return {
        ...wf,
        status: "ABORTED" as const,
        steps: nextSteps,
      };
    });

    const wfId = `abort-${Date.now()}`;
    const abortEntry: WorkflowGroup = {
      workflowId: wfId,
      goal: "Emergency Stop",
      totalSteps: 1,
      status: "ABORTED",
      timestampMs: Date.now(),
      steps: [
        {
          id: `${wfId}-1`,
          workflowId: wfId,
          stepIndex: 1,
          totalSteps: 1,
          appName: "InterruptBus",
          toolName: "interrupt_bus",
          status: "ABORTED",
          detail,
          latencyMs,
          timestampMs: Date.now(),
        },
      ],
    };

    this.setState({ workflows: [abortEntry, ...workflows.slice(0, 14)] });
  }

  subscribe = (listener: Listener): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };
}

export const agentStore = new AgentStore();

export function useAgentStore(): AgentStoreState {
  return useSyncExternalStore(agentStore.subscribe, agentStore.getState);
}
