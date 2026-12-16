import type { StepStatus, WorkflowGroup } from "../types/events";

interface TaskTimelineProps {
  workflows: WorkflowGroup[];
}

const BADGE_STYLES: Record<StepStatus, { bg: string; color: string }> = {
  RUNNING: { bg: "rgba(59,130,246,0.22)", color: "#93c5fd" },
  AWAITING_PERMISSION: { bg: "rgba(245,158,11,0.25)", color: "#fcd34d" },
  SUCCESS: { bg: "rgba(34,197,94,0.2)", color: "#86efac" },
  BLOCKED: { bg: "rgba(239,68,68,0.2)", color: "#fca5a5" },
  ABORTED: { bg: "rgba(239,68,68,0.25)", color: "#fecaca" },
};

export function TaskTimeline({ workflows }: TaskTimelineProps) {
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
        maxHeight: 340,
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700, color: "#e2e8f0" }}>
          Task Execution Timeline
        </h2>
        <span style={{ fontSize: 11, color: "#64748b" }}>{workflows.length} workflows</span>
      </div>

      <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: 10 }}>
        {workflows.length === 0 ? (
          <div style={{ fontSize: 13, color: "#64748b", paddingTop: 12 }}>
            No workflows executed yet.
          </div>
        ) : (
          workflows.map((wf) => {
            const wfBadge = BADGE_STYLES[wf.status];
            const completedCount = wf.steps.filter((s) => s.status === "SUCCESS").length;
            const currentIndex = wf.steps.length > 0 ? wf.steps[wf.steps.length - 1].stepIndex : 0;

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

                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  {wf.steps.map((step) => {
                    const badge = BADGE_STYLES[step.status];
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
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                            <span style={{ fontSize: 11, color: "#64748b", fontWeight: 600 }}>
                              #{step.stepIndex}/{step.totalSteps}
                            </span>
                            {step.appName && (
                              <span style={{ fontSize: 11, color: "#93c5fd", fontWeight: 600 }}>
                                [{step.appName}]
                              </span>
                            )}
                            <code style={{ fontSize: 12, color: "#e2e8f0" }}>{step.toolName}</code>
                          </div>
                          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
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
