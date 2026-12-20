import { useState, type FormEvent } from "react";
import type { AgentMode, AgentStoreState } from "../state/agentStore";

interface VoiceHudControllerProps {
  state: AgentStoreState;
  allowBargeIn: boolean;
  onToggleAllowBargeIn: (next: boolean) => void;
  onToggleMic: () => void;
  onStop: () => void;
  onSendCommand: (text: string) => void;
}

const MODE_COLORS: Record<AgentMode, string> = {
  IDLE: "#64748b",
  LISTENING: "#22c55e",
  EXECUTING: "#3b82f6",
  AWAITING_PERMISSION: "#f59e0b",
  DICTATING: "#a855f7",
  STOPPED: "#ef4444",
};

const BAR_FACTORS = [0.4, 0.75, 1.0, 0.65, 0.9, 0.55, 0.85, 0.5, 0.95, 0.7, 0.45, 0.8];

export function VoiceHudController({
  state,
  allowBargeIn,
  onToggleAllowBargeIn,
  onToggleMic,
  onStop,
  onSendCommand,
}: VoiceHudControllerProps) {
  const [commandInput, setCommandInput] = useState("");
  const dotColor = MODE_COLORS[state.mode];
  const bridgeOnline =
    state.telemetry.osBridge === "connected" ||
    state.telemetry.osBridge === "ready" ||
    state.telemetry.osBridge === "local_connected" ||
    state.localBridgeStatus === "connected";
  const placeholderText = bridgeOnline
    ? "Type or speak any desktop command (e.g., 'Open Calculator', 'Organize my Downloads')..."
    : "Ask a question or open a website (e.g., 'Open YouTube and search Python tutorials')...";

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    const trimmed = commandInput.trim();
    if (!trimmed) return;
    onSendCommand(trimmed);
    setCommandInput("");
  };

  return (
    <section
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 14,
        padding: "16px 18px",
        borderRadius: 16,
        background: "linear-gradient(135deg, rgba(15,23,42,0.96), rgba(30,41,59,0.85))",
        border: "1px solid rgba(148,163,184,0.22)",
        boxShadow: "0 12px 30px rgba(0,0,0,0.35)",
      }}
    >
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 14,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <span
            style={{
              width: 14,
              height: 14,
              borderRadius: "999px",
              background: dotColor,
              boxShadow: state.micActive ? `0 0 14px ${dotColor}` : "none",
            }}
          />
          <div>
            <div style={{ fontSize: 16, fontWeight: 700, color: "#f8fafc" }}>{state.mode}</div>
            <div style={{ fontSize: 12, color: "#94a3b8" }}>{state.lastAction}</div>
          </div>
        </div>

        {/* Live Waveform */}
        <div
          aria-label="Audio level waveform"
          style={{
            display: "flex",
            alignItems: "center",
            gap: 4,
            height: 30,
            padding: "0 12px",
            borderRadius: 999,
            background: "rgba(15,23,42,0.7)",
            border: "1px solid rgba(148,163,184,0.16)",
          }}
        >
          {BAR_FACTORS.map((factor, idx) => {
            // Unboosted laptop mics typically sit at RMS 0.005-0.06 during normal speech
            const visualGain = Math.min(1, Math.sqrt(Math.max(0, state.audioLevel)) * 3.5);
            const energy =
              state.micActive && !state.micMuted
                ? Math.max(0.14, Math.min(1, visualGain * (0.55 + 0.6 * factor)))
                : 0.14;
            return (
              <span
                key={idx}
                style={{
                  width: 3,
                  height: `${Math.round(energy * 24)}px`,
                  borderRadius: 2,
                  background: state.micActive && !state.micMuted ? dotColor : "#475569",
                  transition: "height 55ms ease-out",
                }}
              />
            );
          })}
        </div>

        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
          {state.lastStopLatencyMs !== null && (
            <span style={{ fontSize: 12, color: "#fca5a5" }}>
              Stop: {state.lastStopLatencyMs.toFixed(1)} ms
            </span>
          )}
          <label
            title="Keep OFF on speakers to prevent echo/self-interruption; enable only with headphones."
            style={{
              display: "flex",
              alignItems: "center",
              gap: 5,
              fontSize: 11,
              color: "#94a3b8",
              cursor: "pointer",
              userSelect: "none",
            }}
          >
            <input
              type="checkbox"
              checked={allowBargeIn}
              onChange={(e) => onToggleAllowBargeIn(e.target.checked)}
              style={{ cursor: "pointer", accentColor: "#3b82f6" }}
            />
            Allow barge-in (headphones)
          </label>
          <button
            type="button"
            onClick={onToggleMic}
            style={{
              padding: "9px 18px",
              borderRadius: 999,
              border: "none",
              cursor: "pointer",
              fontWeight: 600,
              fontSize: 13,
              background: state.micActive ? "#334155" : "#2563eb",
              color: "#ffffff",
            }}
          >
            {state.micActive ? "Stop Mic" : "Start Mic"}
          </button>
          <button
            type="button"
            onClick={onStop}
            style={{
              padding: "9px 20px",
              borderRadius: 999,
              border: "none",
              cursor: "pointer",
              fontWeight: 700,
              fontSize: 13,
              background: "#dc2626",
              color: "#ffffff",
            }}
          >
            STOP (Esc)
          </button>
        </div>
      </div>

      <form onSubmit={handleSubmit} style={{ display: "flex", gap: 8 }}>
        <input
          type="text"
          value={commandInput}
          onChange={(e) => setCommandInput(e.target.value)}
          placeholder={placeholderText}
          style={{
            flex: 1,
            padding: "9px 12px",
            borderRadius: 10,
            border: "1px solid rgba(148,163,184,0.25)",
            background: "rgba(15,23,42,0.85)",
            color: "#f8fafc",
            fontSize: 13,
            outline: "none",
          }}
        />
        <button
          type="submit"
          disabled={!state.connected || !commandInput.trim()}
          style={{
            padding: "9px 16px",
            borderRadius: 10,
            border: "none",
            cursor: state.connected && commandInput.trim() ? "pointer" : "not-allowed",
            fontWeight: 600,
            fontSize: 13,
            background: "#0ea5e9",
            color: "#ffffff",
            opacity: state.connected && commandInput.trim() ? 1 : 0.5,
          }}
        >
          Run
        </button>
      </form>

      {state.serverWakingMessage && !state.connected && (
        <div style={{ fontSize: 12, color: "#fcd34d" }}>
          {state.serverWakingMessage}
        </div>
      )}
      {state.micActive && state.micWarning && (
        <div style={{ fontSize: 12, color: "#fcd34d" }}>Mic Notice: {state.micWarning}</div>
      )}
      {state.error && (
        <div style={{ fontSize: 12, color: "#f87171" }}>Error: {state.error}</div>
      )}
    </section>
  );
}
