import { useState } from "react";
import { getStatusStyle } from "../utils/taskStatus";

export interface HudJobItem {
  job_id: string;
  capability: string;
  status: string;
  percent: number;
  message: string;
  error?: string | null;
}

interface TaskPlanDAGProps {
  jobs: HudJobItem[];
  onCancelJob: (jobId: string) => void;
}

export function TaskPlanDAG({ jobs, onCancelJob }: TaskPlanDAGProps) {
  const [expanded, setExpanded] = useState<string | null>(null);
  if (!jobs.length) return null;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <div style={{ fontSize: 11, fontWeight: 700, color: "#94a3b8", textTransform: "uppercase", letterSpacing: 0.4 }}>
        Background Jobs ({jobs.length})
      </div>
      {jobs.map((job) => {
        const badge = getStatusStyle({ status: job.status, verified: job.status === "success" });
        const isActive = job.status === "running" || job.status === "queued";
        const pct = Math.max(0, Math.min(100, Number(job.percent || 0)));
        return (
          <div
            key={job.job_id}
            style={{
              padding: "8px 10px",
              borderRadius: 8,
              background: "rgba(15, 23, 42, 0.78)",
              border: `1px solid ${badge.border}`,
              display: "flex",
              flexDirection: "column",
              gap: 6,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
              <code style={{ fontSize: 11.5, color: "#e2e8f0" }}>{job.capability}</code>
              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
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
                  {badge.label}
                </span>
                {isActive && (
                  <button
                    type="button"
                    onClick={() => onCancelJob(job.job_id)}
                    style={{
                      fontSize: 10,
                      padding: "2px 7px",
                      borderRadius: 6,
                      border: "1px solid rgba(239,68,68,0.45)",
                      background: "rgba(127,29,29,0.35)",
                      color: "#fecaca",
                      cursor: "pointer",
                    }}
                  >
                    Cancel
                  </button>
                )}
              </div>
            </div>
            {isActive && (
              <div style={{ height: 4, borderRadius: 999, background: "#1e293b", overflow: "hidden" }}>
                <div style={{ width: `${pct}%`, height: "100%", background: "#3b82f6", transition: "width 200ms ease" }} />
              </div>
            )}
            <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11, color: "#94a3b8" }}>
              <span>{job.message || "In progress"}</span>
              <button
                type="button"
                onClick={() => setExpanded(expanded === job.job_id ? null : job.job_id)}
                style={{ background: "none", border: "none", color: "#7dd3fc", fontSize: 10.5, cursor: "pointer", padding: 0 }}
              >
                {expanded === job.job_id ? "Hide details" : "Details"}
              </button>
            </div>
            {expanded === job.job_id && (
              <div style={{ fontSize: 10.5, color: "#cbd5e1", background: "#020617", padding: 6, borderRadius: 6 }}>
                <div>job_id: {job.job_id}</div>
                <div>progress: {pct.toFixed(0)}%</div>
                {job.error && <div style={{ color: "#fca5a5" }}>error: {job.error}</div>}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
