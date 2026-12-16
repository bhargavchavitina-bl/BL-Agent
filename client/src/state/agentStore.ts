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
  vadSpeaking: boolean;
  audioLevel: number;
  lastAction: string;
  lastStopLatencyMs: number | null;
  error: string | null;
  pairCode: string;
  telemetry: TelemetryState;
  transcripts: TranscriptEntry[];
  workflows: WorkflowGroup[];
  guardrailRules: GuardrailRule[];
  pendingPermission: PermissionRequest | null;
}

function readStoredPairCode(): string {
  try {
    return (typeof localStorage !== "undefined" ? localStorage.getItem("voiceos_pair_code") : "") ?? "";
  } catch {
    return "";
  }
}

const initialState: AgentStoreState = {
  mode: "IDLE",
  connected: false,
  micActive: false,
  vadSpeaking: false,
  audioLevel: 0,
  lastAction: "Ready",
  lastStopLatencyMs: null,
  error: null,
  pairCode: readStoredPairCode(),
  telemetry: {
    geminiLive: "standby",
    indexedApps: 0,
    osBridge: "connecting",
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
    const next = [...this.state.transcripts.slice(-49), { ...entry, id }];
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
