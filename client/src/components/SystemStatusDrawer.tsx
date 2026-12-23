import { useState } from "react";

export interface HudCapabilities {
  platform?: string;
  default_browser?: string;
  cdp_detected?: boolean;
  has_playwright?: boolean;
  has_ffmpeg?: boolean;
  has_faster_whisper?: boolean;
  packs?: string[];
  mcp_server_count?: number;
}

export interface HudScheduleItem {
  task_id: string;
  label: string;
  capability: string;
  status: string;
  enabled: number;
}

export interface HudTelemetrySummary {
  total_calls: number;
  fallback_rate: number;
  avg_ms: number;
  p95_ms: number;
  packs: Record<
    string,
    { total: number; verified: number; blocked: number; failed: number; avg_ms: number; p95_ms: number; fallback_rate: number }
  >;
}

interface SystemStatusDrawerProps {
  capabilities: HudCapabilities | null;
  schedules: HudScheduleItem[];
  telemetry: HudTelemetrySummary | null;
  onScheduleAction: (taskId: string, action: "pause" | "resume" | "cancel") => void;
}

export function SystemStatusDrawer({
  capabilities,
  schedules,
  telemetry,
  onScheduleAction,
}: SystemStatusDrawerProps) {
  const [open, setOpen] = useState(false);
  if (!capabilities && !schedules.length && !telemetry) return null;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        style={{
          alignSelf: "flex-start",
          padding: "4px 10px",
          borderRadius: 7,
          border: "1px solid rgba(148,163,184,0.28)",
          background: "rgba(30,41,59,0.75)",
          color: "#cbd5e1",
          fontSize: 11,
          fontWeight: 600,
          cursor: "pointer",
        }}
      >
        {open ? "Hide" : "Show"} System Status
      </button>
      {open && (
        <div
          style={{
            padding: 10,
            borderRadius: 8,
            background: "rgba(15,23,42,0.85)",
            border: "1px solid rgba(148,163,184,0.18)",
            display: "flex",
            flexDirection: "column",
            gap: 8,
            fontSize: 11,
            color: "#cbd5e1",
          }}
        >
          {capabilities && (
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <span>OS: {capabilities.platform}</span>
              <span>Browser: {capabilities.default_browser}</span>
              <span>Playwright: {capabilities.has_playwright ? "on" : "off"}</span>
              <span>FFmpeg: {capabilities.has_ffmpeg ? "on" : "off"}</span>
              <span>Whisper: {capabilities.has_faster_whisper ? "on" : "off"}</span>
              <span>MCP: {capabilities.mcp_server_count ?? 0}</span>
            </div>
          )}
          {schedules.length > 0 && (
            <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
              <div style={{ fontWeight: 700, color: "#94a3b8" }}>Schedules ({schedules.length})</div>
              {schedules.map((s) => (
                <div key={s.task_id} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
                  <span>{s.label} ({s.status})</span>
                  <div style={{ display: "flex", gap: 4 }}>
                    <button type="button" onClick={() => onScheduleAction(s.task_id, s.enabled ? "pause" : "resume")} style={{ fontSize: 10, cursor: "pointer" }}>
                      {s.enabled ? "Pause" : "Resume"}
                    </button>
                    <button type="button" onClick={() => onScheduleAction(s.task_id, "cancel")} style={{ fontSize: 10, cursor: "pointer" }}>
                      Cancel
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
          {telemetry && (
            <div>
              <div style={{ fontWeight: 700, color: "#94a3b8", marginBottom: 4 }}>
                24h Telemetry ({telemetry.total_calls} calls · p95 {telemetry.p95_ms} ms)
              </div>
              {Object.entries(telemetry.packs).map(([pack, m]) => (
                <div key={pack} style={{ display: "flex", justifyContent: "space-between", fontSize: 10.5, color: "#94a3b8" }}>
                  <span>{pack}</span>
                  <span>{m.total} total · {m.verified} ok · {m.avg_ms} ms avg</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
