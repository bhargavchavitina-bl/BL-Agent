import type { PermissionRequest, StepStatus, WorkflowGroup } from "../types/events";
import { HudSupervisorPanels } from "./HudSupervisorPanels";

export interface PlanStepView {
  index: number;
  title: string;
  status: "pending" | "running" | "waiting_for_user" | "done" | "blocked" | "skipped";
  detail?: string;
}

export interface AgentOptionItem {
  title?: string;
  price?: string;
  rating?: string;
  detail?: string;
}

interface TaskTimelineProps {
  workflows: WorkflowGroup[];
  pendingPermission?: PermissionRequest | null;
  onPermissionRespond?: (requestId: string, approved: boolean, allowForSession?: boolean) => void;
  activePlan?: PlanStepView[];
  pinnedTargetLabel?: string;
  extractedOptions?: AgentOptionItem[];
  awaitingLabel?: string;
  onOptionPick?: (index: number) => void;
}

const BADGE_STYLES: Record<StepStatus, { bg: string; color: string }> = {
  RUNNING: { bg: "rgba(59,130,246,0.22)", color: "#93c5fd" },
  AWAITING_PERMISSION: { bg: "rgba(245,158,11,0.25)", color: "#fcd34d" },
  SUCCESS: { bg: "rgba(34,197,94,0.2)", color: "#86efac" },
  BLOCKED: { bg: "rgba(239,68,68,0.2)", color: "#fca5a5" },
  ABORTED: { bg: "rgba(239,68,68,0.25)", color: "#fecaca" },
};

const LAYER_STYLES: Record<string, { bg: string; color: string }> = {
  API: { bg: "rgba(14,165,233,0.18)", color: "#7dd3fc" },
  "UI Tree": { bg: "rgba(168,85,247,0.18)", color: "#d8b4fe" },
  "Browser DOM": { bg: "rgba(59,130,246,0.18)", color: "#93c5fd" },
  Vision: { bg: "rgba(236,72,153,0.18)", color: "#f9a8d4" },
  Script: { bg: "rgba(245,158,11,0.2)", color: "#fde68a" },
};

function InlineApprovalCard({
  request,
  onRespond,
}: {
  request: PermissionRequest;
  onRespond: (requestId: string, approved: boolean, allowForSession?: boolean) => void;
}) {
  return (
    <div
      style={{
        padding: 12,
        borderRadius: 10,
        background: "rgba(120, 53, 15, 0.25)",
        border: "1px solid rgba(245, 158, 11, 0.55)",
        display: "flex",
        flexDirection: "column",
        gap: 8,
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <span style={{ fontSize: 12, fontWeight: 700, color: "#fcd34d" }}>
          Approval Required ({request.actionClass ?? request.category}): {request.actionPreview}
        </span>
        <span style={{ fontSize: 11, color: "#cbd5e1" }}>
          {request.appName} · Step {request.stepIndex}/{request.totalSteps}
        </span>
      </div>
      <div style={{ fontSize: 12, color: "#e2e8f0" }}>
        {request.riskSummary ?? request.reason}
      </div>
      {request.scriptPreview && (
        <pre
          style={{
            margin: 0,
            padding: 8,
            borderRadius: 8,
            background: "#020617",
            border: "1px solid #334155",
            color: "#7dd3fc",
            fontSize: 11,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            maxHeight: 140,
            overflowY: "auto",
          }}
        >
          {request.scriptPreview}
        </pre>
      )}
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
        <button
          type="button"
          onClick={() => onRespond(request.requestId, true, false)}
          style={{
            padding: "5px 11px",
            borderRadius: 7,
            border: "none",
            background: "#16a34a",
            color: "#ffffff",
            fontSize: 11.5,
            fontWeight: 700,
            cursor: "pointer",
          }}
        >
          Approve Once
        </button>
        <button
          type="button"
          onClick={() => onRespond(request.requestId, true, true)}
          style={{
            padding: "5px 11px",
            borderRadius: 7,
            border: "1px solid rgba(59,130,246,0.5)",
            background: "rgba(37,99,235,0.25)",
            color: "#bfdbfe",
            fontSize: 11.5,
            fontWeight: 700,
            cursor: "pointer",
          }}
        >
          Approve for This Task
        </button>
        <button
          type="button"
          onClick={() => onRespond(request.requestId, false, false)}
          style={{
            padding: "5px 11px",
            borderRadius: 7,
            border: "1px solid rgba(239,68,68,0.5)",
            background: "rgba(239,68,68,0.18)",
            color: "#fecaca",
            fontSize: 11.5,
            fontWeight: 700,
            cursor: "pointer",
          }}
        >
          Deny
        </button>
      </div>
    </div>
  );
}

export function TaskTimeline({
  workflows,
  pendingPermission,
  onPermissionRespond,
  activePlan,
  pinnedTargetLabel,
  extractedOptions,
  awaitingLabel,
  onOptionPick,
}: TaskTimelineProps) {
  const attachedWorkflowIds = new Set(workflows.map((w) => w.workflowId));
  const orphanPending =
    pendingPermission &&
    (!pendingPermission.workflowId || !attachedWorkflowIds.has(pendingPermission.workflowId));
  const planBadgeColor = (st: PlanStepView["status"]) => {
    if (st === "done") return "#86efac";
    if (st === "running") return "#93c5fd";
    if (st === "waiting_for_user") return "#fcd34d";
    if (st === "blocked") return "#fca5a5";
    return "#94a3b8";
  };

  return (
    <section
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 10,
        padding: 16,
        borderRadius: 14,
        background: "rgba(15, 23, 42, 0.9)",
        border: "1px solid rgba(148, 163, 184, 0.18)",
        minHeight: 240,
        maxHeight: 380,
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700, color: "#e2e8f0" }}>
            Task Execution Timeline
          </h2>
          {pinnedTargetLabel && (
            <span
              style={{
                fontSize: 10.5,
                padding: "2px 7px",
                borderRadius: 999,
                background: "rgba(59,130,246,0.16)",
                color: "#93c5fd",
              }}
            >
              Pinned: {pinnedTargetLabel}
            </span>
          )}
        </div>
        <span style={{ fontSize: 11, color: "#64748b" }}>{workflows.length} workflows</span>
      </div>

      {activePlan && activePlan.length > 0 && (
        <div
          style={{
            padding: 10,
            borderRadius: 10,
            background: "rgba(30, 41, 59, 0.55)",
            border: "1px solid rgba(148, 163, 184, 0.16)",
            display: "flex",
            flexDirection: "column",
            gap: 4,
          }}
        >
          <div style={{ fontSize: 11, fontWeight: 700, color: "#cbd5e1" }}>
            Active Task Plan{awaitingLabel ? ` · ${awaitingLabel}` : ""}
          </div>
          {activePlan.map((ps) => (
            <div key={ps.index} style={{ display: "flex", justifyContent: "space-between", gap: 8, fontSize: 11.5 }}>
              <span style={{ color: "#e2e8f0" }}>
                {ps.index}. {ps.title}
              </span>
              <span style={{ color: planBadgeColor(ps.status), fontWeight: 600, textTransform: "uppercase", fontSize: 10 }}>
                {ps.status.replace(/_/g, " ")}
              </span>
            </div>
          ))}
        </div>
      )}

      {extractedOptions && extractedOptions.length > 0 && (
        <div
          style={{
            padding: 10,
            borderRadius: 10,
            background: "rgba(30, 58, 138, 0.22)",
            border: "1px solid rgba(96, 165, 250, 0.35)",
            display: "flex",
            flexDirection: "column",
            gap: 6,
          }}
        >
          <div style={{ fontSize: 11, fontWeight: 700, color: "#93c5fd" }}>
            Options Found — Pick One to Continue
          </div>
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
            {extractedOptions.map((opt, idx) => (
              <button
                key={idx}
                type="button"
                onClick={() => onOptionPick?.(idx)}
                style={{
                  padding: "5px 9px",
                  borderRadius: 7,
                  border: "1px solid rgba(147,197,253,0.4)",
                  background: "rgba(15,23,42,0.75)",
                  color: "#f1f5f9",
                  fontSize: 11,
                  cursor: "pointer",
                }}
              >
                {idx + 1}. {opt.title ?? "Option"} {opt.price ? `(${opt.price})` : ""}
              </button>
            ))}
          </div>
        </div>
      )}

      <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: 10 }}>
        <HudSupervisorPanels />
        {orphanPending && pendingPermission && onPermissionRespond && (
          <InlineApprovalCard request={pendingPermission} onRespond={onPermissionRespond} />
        )}

        {workflows.length === 0 && !orphanPending ? (
          <div style={{ fontSize: 13, color: "#64748b", paddingTop: 12 }}>
            No workflows executed yet.
          </div>
        ) : (
          workflows.map((wf) => {
            const wfBadge = BADGE_STYLES[wf.status];
            const completedCount = wf.steps.filter((s) => s.status === "SUCCESS").length;
            const currentIndex = wf.steps.length > 0 ? wf.steps[wf.steps.length - 1].stepIndex : 0;
            const wfPending =
              pendingPermission && pendingPermission.workflowId === wf.workflowId
                ? pendingPermission
                : null;

            return (
              <div
                key={wf.workflowId}
                style={{
                  display: "flex",
                  flexDirection: "column",
                  gap: 8,
                  padding: 10,
                  borderRadius: 12,
                  background: "rgba(30, 41, 59, 0.72)",
                  border: "1px solid rgba(148, 163, 184, 0.18)",
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                  <div style={{ fontSize: 13, fontWeight: 700, color: "#f8fafc" }}>
                    {wf.goal}
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    <span style={{ fontSize: 11, color: "#94a3b8" }}>
                      Step {Math.max(completedCount, currentIndex)} of {wf.totalSteps}
                    </span>
                    <span
                      style={{
                        fontSize: 10,
                        fontWeight: 700,
                        padding: "2px 8px",
                        borderRadius: 999,
                        background: wfBadge.bg,
                        color: wfBadge.color,
                      }}
                    >
                      {wf.status}
                    </span>
                  </div>
                </div>

                {wfPending && onPermissionRespond && (
                  <InlineApprovalCard request={wfPending} onRespond={onPermissionRespond} />
                )}

                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  {wf.steps.map((step) => {
                    const badge = BADGE_STYLES[step.status];
                    const layerStyle = step.layer ? LAYER_STYLES[step.layer] : undefined;
                    return (
                      <div
                        key={step.id}
                        style={{
                          display: "flex",
                          flexDirection: "column",
                          gap: 3,
                          padding: "6px 9px",
                          borderRadius: 8,
                          background: "rgba(15, 23, 42, 0.72)",
                          border: "1px solid rgba(148, 163, 184, 0.12)",
                        }}
                      >
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                          <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                            <span style={{ fontSize: 11, color: "#64748b", fontWeight: 600 }}>
                              #{step.stepIndex}/{step.totalSteps}
                            </span>
                            {step.layer && (
                              <span
                                style={{
                                  fontSize: 10,
                                  fontWeight: 700,
                                  padding: "1px 6px",
                                  borderRadius: 999,
                                  background: layerStyle?.bg ?? "rgba(148,163,184,0.16)",
                                  color: layerStyle?.color ?? "#cbd5e1",
                                }}
                              >
                                {step.layer}
                              </span>
                            )}
                            {step.appName && (
                              <span style={{ fontSize: 11, color: "#93c5fd", fontWeight: 600 }}>
                                [{step.appName}]
                              </span>
                            )}
                            <code style={{ fontSize: 12, color: "#e2e8f0" }}>{step.toolName}</code>
                          </div>
                          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                            {step.verified !== undefined && (
                              <span
                                style={{
                                  fontSize: 10,
                                  fontWeight: 600,
                                  color: step.verified ? "#86efac" : "#fca5a5",
                                }}
                              >
                                {step.verified ? "Verified" : "Unverified"}
                              </span>
                            )}
                            {step.latencyMs !== undefined && (
                              <span style={{ fontSize: 11, color: "#94a3b8" }}>
                                {step.latencyMs.toFixed(1)} ms
                              </span>
                            )}
                            <span
                              style={{
                                fontSize: 10,
                                fontWeight: 700,
                                padding: "2px 7px",
                                borderRadius: 999,
                                background: badge.bg,
                                color: badge.color,
                              }}
                            >
                              {step.status}
                            </span>
                          </div>
                        </div>
                        <div style={{ fontSize: 11.5, color: "#94a3b8", wordBreak: "break-word" }}>
                          {step.detail}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            );
          })
        )}
      </div>
    </section>
  );
}
