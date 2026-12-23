import { useEffect, useState } from "react";
import { ApprovalCard, type HudPendingApproval } from "./ApprovalCard";
import { ArtifactDrawer, type HudArtifactItem } from "./ArtifactDrawer";
import {
  SystemStatusDrawer,
  type HudCapabilities,
  type HudScheduleItem,
  type HudTelemetrySummary,
} from "./SystemStatusDrawer";
import { TaskPlanDAG, type HudJobItem } from "./TaskPlanDAG";

interface HudStatePayload {
  jobs: HudJobItem[];
  pending_approvals: HudPendingApproval[];
  artifacts: HudArtifactItem[];
  schedules: HudScheduleItem[];
  capabilities: HudCapabilities | null;
  telemetry: HudTelemetrySummary | null;
}

function getSessionId(): string {
  try {
    return sessionStorage.getItem("voiceos_session_id") || "default";
  } catch {
    return "default";
  }
}

export function HudSupervisorPanels() {
  const [state, setState] = useState<HudStatePayload | null>(null);
  const [offline, setOffline] = useState(false);
  const sessionId = getSessionId();

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    let delayMs = 2500;

    async function poll() {
      if (!active || document.hidden) {
        timer = window.setTimeout(() => void poll(), 4000);
        return;
      }
      try {
        const res = await fetch(`${window.location.origin}/api/hud/state`, {
          headers: { "x-session-id": sessionId },
        });
        if (!active) return;
        if (res.status === 404 || res.status === 503 || !res.ok) {
          setOffline(true);
          delayMs = Math.min(30000, delayMs * 2);
        } else {
          const data = (await res.json()) as HudStatePayload;
          setState(data);
          setOffline(false);
          delayMs = 2500;
        }
      } catch {
        if (!active) return;
        setOffline(true);
        delayMs = Math.min(30000, delayMs * 2);
      }
      timer = window.setTimeout(() => void poll(), delayMs);
    }

    void poll();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [sessionId]);

  async function cancelJob(jobId: string) {
    try {
      await fetch(`${window.location.origin}/api/hud/jobs/${encodeURIComponent(jobId)}/cancel`, {
        method: "POST",
        headers: { "x-session-id": sessionId },
      });
    } catch {
      // Degrade silently
    }
  }

  async function decideApproval(id: string, decision: "approve" | "cancel"): Promise<string | null> {
    try {
      const res = await fetch(`${window.location.origin}/api/hud/approvals/${encodeURIComponent(id)}/decision`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "x-session-id": sessionId,
        },
        body: JSON.stringify({ decision }),
      });
      const data = await res.json();
      return String(data?.summary || data?.detail || data?.status || "Done");
    } catch {
      return "Request failed (offline).";
    }
  }

  async function scheduleAction(taskId: string, action: "pause" | "resume" | "cancel") {
    try {
      await fetch(`${window.location.origin}/api/hud/schedules/${encodeURIComponent(taskId)}/action`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "x-session-id": sessionId,
        },
        body: JSON.stringify({ action }),
      });
    } catch {
      // Degrade silently
    }
  }

  if (offline || !state) return null;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      {state.pending_approvals.map((item) => (
        <ApprovalCard key={item.id} item={item} onDecide={decideApproval} />
      ))}
      <TaskPlanDAG jobs={state.jobs} onCancelJob={(id) => void cancelJob(id)} />
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "flex-start" }}>
        <ArtifactDrawer artifacts={state.artifacts} sessionId={sessionId} />
        <SystemStatusDrawer
          capabilities={state.capabilities}
          schedules={state.schedules}
          telemetry={state.telemetry}
          onScheduleAction={(tid, act) => void scheduleAction(tid, act)}
        />
      </div>
    </div>
  );
}
