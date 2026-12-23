/**
 * Honest TaskEnvelope status badge helper.
 * Always prioritizes explicit `status` over boolean `ok`, and never renders
 * `verified === false` as green SUCCESS.
 */

export type NormalizedTaskStatus =
  | "success"
  | "awaiting_approval"
  | "awaiting_user"
  | "running"
  | "partial"
  | "blocked"
  | "failed"
  | "cancelled"
  | "not_found"
  | "not_implemented";

export interface StatusStyle {
  label: string;
  bg: string;
  color: string;
  border: string;
  pulse?: boolean;
}

export const TASK_STATUS_STYLES: Record<NormalizedTaskStatus, StatusStyle> = {
  success: {
    label: "SUCCESS",
    bg: "rgba(34,197,94,0.2)",
    color: "#86efac",
    border: "rgba(34,197,94,0.4)",
  },
  awaiting_approval: {
    label: "AWAITING APPROVAL",
    bg: "rgba(245,158,11,0.22)",
    color: "#fcd34d",
    border: "rgba(245,158,11,0.5)",
  },
  awaiting_user: {
    label: "AWAITING USER",
    bg: "rgba(6,182,212,0.2)",
    color: "#67e8f9",
    border: "rgba(6,182,212,0.45)",
  },
  running: {
    label: "RUNNING",
    bg: "rgba(59,130,246,0.22)",
    color: "#93c5fd",
    border: "rgba(59,130,246,0.5)",
    pulse: true,
  },
  partial: {
    label: "PARTIAL",
    bg: "rgba(249,115,22,0.2)",
    color: "#fdba74",
    border: "rgba(249,115,22,0.45)",
  },
  blocked: {
    label: "BLOCKED",
    bg: "rgba(239,68,68,0.2)",
    color: "#fca5a5",
    border: "rgba(239,68,68,0.45)",
  },
  failed: {
    label: "FAILED",
    bg: "rgba(185,28,28,0.28)",
    color: "#fecaca",
    border: "rgba(185,28,28,0.55)",
  },
  cancelled: {
    label: "CANCELLED",
    bg: "rgba(100,116,139,0.25)",
    color: "#cbd5e1",
    border: "rgba(100,116,139,0.4)",
  },
  not_found: {
    label: "NOT FOUND",
    bg: "rgba(100,116,139,0.18)",
    color: "#94a3b8",
    border: "rgba(100,116,139,0.35)",
  },
  not_implemented: {
    label: "NOT BUILT",
    bg: "rgba(100,116,139,0.18)",
    color: "#94a3b8",
    border: "rgba(100,116,139,0.35)",
  },
};

export function resolveTaskStatus(input: {
  status?: string | null;
  ok?: boolean | null;
  verified?: boolean | null;
}): NormalizedTaskStatus {
  const raw = String(input.status ?? "").trim().toLowerCase();
  if (raw === "awaiting_confirmation" || raw === "awaiting_permission" || raw === "awaiting_approval") {
    return "awaiting_approval";
  }
  if (raw === "awaiting_user" || raw === "waiting_for_user") return "awaiting_user";
  if (raw === "running" || raw === "queued") return "running";
  if (raw === "partial" || raw === "unverified") return "partial";
  if (raw === "blocked" || raw === "denied") return "blocked";
  if (raw === "failed" || raw === "error") return "failed";
  if (raw === "cancelled" || raw === "aborted") return "cancelled";
  if (raw === "not_found") return "not_found";
  if (raw === "not_implemented") return "not_implemented";
  if (raw === "success" || raw === "done") {
    return input.verified === false ? "partial" : "success";
  }
  if (input.ok === false) return "failed";
  return input.verified === false ? "partial" : "success";
}

export function getStatusStyle(input: {
  status?: string | null;
  ok?: boolean | null;
  verified?: boolean | null;
}): StatusStyle {
  return TASK_STATUS_STYLES[resolveTaskStatus(input)];
}
