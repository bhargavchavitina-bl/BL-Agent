export type AgentMode =
  | "IDLE"
  | "LISTENING"
  | "EXECUTING"
  | "AWAITING_PERMISSION"
  | "DICTATING"
  | "STOPPED";

export type GuardrailPolicyTier = "ALWAYS_ASK" | "ASK_ON_COMMIT" | "AUTO_ALLOW";

export interface GuardrailRule {
  keyword: string;
  policy: GuardrailPolicyTier;
}

export interface TranscriptEntry {
  id: string;
  speaker: "user" | "assistant" | "system";
  text: string;
  timestampMs: number;
  turnId?: number;
  actionType?: "connect_desktop" | "open_url";
  actionLabel?: string;
  actionUrl?: string;
}

export type StepStatus =
  | "RUNNING"
  | "AWAITING_PERMISSION"
  | "SUCCESS"
  | "BLOCKED"
  | "ABORTED";

export interface TimelineStep {
  id: string;
  workflowId: string;
  stepIndex: number;
  totalSteps: number;
  appName?: string;
  toolName: string;
  layer?: string;
  verified?: boolean;
  status: StepStatus;
  detail: string;
  latencyMs?: number;
  timestampMs: number;
}

export interface WorkflowGroup {
  workflowId: string;
  goal: string;
  totalSteps: number;
  status: StepStatus;
  steps: TimelineStep[];
  timestampMs: number;
}

export interface PermissionRequest {
  requestId: string;
  workflowId?: string;
  appName: string;
  stepIndex: number;
  totalSteps: number;
  category: string;
  reason: string;
  actionPreview: string;
  toolName: string;
  args: Record<string, unknown>;
  actionClass?: string;
  scriptPreview?: string;
  riskSummary?: string;
}

export interface CapabilitiesState {
  os?: string;
  arch?: string;
  display_server?: string;
  available_layers?: string[];
  missing_permissions?: string[];
  guidance?: string;
}

export interface TelemetryState {
  geminiLive: string;
  geminiReason?: string;
  indexedApps: number;
  osBridge: string;
  capabilities?: CapabilitiesState | null;
}

export interface ServerEnvelope {
  type: string;
  mode?: AgentMode;
  text?: string;
  speaker?: "user" | "assistant" | "system";
  is_final?: boolean;
  audio_b64?: string;
  sample_rate?: number;
  turn_id?: number;
  workflow_id?: string;
  goal?: string;
  step_index?: number;
  total_steps?: number;
  app_name?: string;
  action_preview?: string;
  tool_name?: string;
  tool_args?: Record<string, unknown>;
  args?: Record<string, unknown>;
  result?: {
    success?: boolean;
    denied?: boolean;
    aborted?: boolean;
    message?: string;
    data?: Record<string, unknown>;
  };
  latency_ms?: number;
  detail?: string;
  request_id?: string;
  category?: string;
  reason?: string;
  approved?: boolean;
  rules?: Array<GuardrailRule | string>;
  url?: string;
  layer?: string;
  verified?: boolean;
  action_class?: string;
  script_preview?: string;
  risk_summary?: string;
  telemetry?: {
    gemini_live?: string;
    gemini_status?: string;
    gemini_reason?: string;
    indexed_apps?: number;
    os_bridge?: string;
    pair_code?: string;
    capabilities?: CapabilitiesState | null;
  };
  action_type?: "connect_desktop" | "open_url";
  action_label?: string;
  action_url?: string;
  bridge_payload?: Record<string, unknown>;
  timestamp_ms?: number;
}
