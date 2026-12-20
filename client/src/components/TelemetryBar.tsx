import { useState, type FormEvent } from "react";
import type { AgentStoreState } from "../state/agentStore";

interface TelemetryBarProps {
  state: AgentStoreState;
  onSaveApiKey: (apiKey: string) => void;
  onOpenLocalSetup: () => void;
}

function StatusChip({
  label,
  value,
  tone,
  onClick,
  title,
}: {
  label: string;
  value: string;
  tone: "green" | "blue" | "amber" | "red" | "slate";
  onClick?: () => void;
  title?: string;
}) {
  const colors = {
    green: { dot: "#22c55e", bg: "rgba(34,197,94,0.12)", text: "#86efac" },
    blue: { dot: "#3b82f6", bg: "rgba(59,130,246,0.12)", text: "#93c5fd" },
    amber: { dot: "#f59e0b", bg: "rgba(245,158,11,0.12)", text: "#fcd34d" },
    red: { dot: "#ef4444", bg: "rgba(239,68,68,0.12)", text: "#fca5a5" },
    slate: { dot: "#64748b", bg: "rgba(100,116,139,0.14)", text: "#cbd5e1" },
  }[tone];

  const baseStyle = {
    display: "flex",
    alignItems: "center",
    gap: 8,
    padding: "6px 12px",
    borderRadius: 999,
    background: colors.bg,
    border: "1px solid rgba(148,163,184,0.18)",
    fontSize: 12,
  };

  const inner = (
    <>
      <span
        style={{
          width: 8,
          height: 8,
          borderRadius: "999px",
          background: colors.dot,
        }}
      />
      <span style={{ color: "#94a3b8" }}>{label}:</span>
      <strong style={{ color: colors.text, fontWeight: 600 }}>{value}</strong>
    </>
  );

  if (onClick) {
    return (
      <button
        type="button"
        onClick={onClick}
        title={title}
        style={{
          ...baseStyle,
          cursor: "pointer",
          color: "inherit",
        }}
      >
        {inner}
      </button>
    );
  }

  return <div style={baseStyle}>{inner}</div>;
}

export function TelemetryBar({
  state,
  onSaveApiKey,
  onOpenLocalSetup,
}: TelemetryBarProps) {
  const [editingKey, setEditingKey] = useState(false);
  const [apiKeyInput, setApiKeyInput] = useState("");

  const geminiState = state.telemetry.geminiLive;
  const geminiReason = state.telemetry.geminiReason;
  const geminiTone: "green" | "blue" | "amber" | "red" | "slate" =
    geminiState === "connected"
      ? "green"
      : geminiState === "error"
        ? "red"
        : geminiState === "offline_no_key" || geminiState === "reconnecting"
          ? "amber"
          : "slate";
  const geminiDisplayValue =
    geminiState === "error" && geminiReason
      ? `error (${geminiReason})`
      : geminiState === "standby" || geminiState === "paused"
        ? `${geminiState}`
        : geminiState;
  const geminiTitle =
    geminiState === "standby" || geminiState === "paused"
      ? "Idle timeout (120s) — automatically reconnects on next voice or text command. Click to change API key."
      : geminiState === "error" && geminiReason
        ? `Gemini Live error (${geminiReason}). Click to update or verify your GEMINI_API_KEY.`
        : "Click to configure or update your Gemini API key";

  const bridgeState = state.telemetry.osBridge;
  const localConnected =
    bridgeState === "local_connected" || state.localBridgeStatus === "connected";
  const bridgeOnline =
    localConnected || bridgeState === "connected" || bridgeState === "ready";
  const bridgeTone: "green" | "blue" | "amber" | "red" | "slate" = bridgeOnline
    ? "green"
    : state.hasBridgeEverConnected
      ? "red"
      : "slate";

  const caps = state.telemetry.capabilities;
  const layerMap: Record<string, string> = {
    api: "API",
    ui_tree: caps?.os === "Windows" ? "UIA" : "UI Tree",
    browser_dom: "DOM",
    vision_gui: "Vision",
    script_runner: "Scripts",
  };
  const layerNames = (caps?.available_layers ?? []).map((id) => layerMap[id] ?? id);
  const capabilityText =
    bridgeOnline && caps?.os
      ? `${caps.os}${layerNames.length ? ` · ${layerNames.join(" + ")}` : ""}`
      : bridgeOnline
        ? "Desktop Active"
        : "Web Mode";

  const bridgeChipTitle = localConnected ? "OS Bridge" : "Desktop App";
  const bridgeLabel = localConnected
    ? "Local: Connected"
    : bridgeOnline
      ? state.pairCode
        ? `${state.pairCode} online (${state.telemetry.indexedApps} apps)`
        : `ready (${state.telemetry.indexedApps} apps)`
      : state.hasBridgeEverConnected
        ? "Disconnected"
        : "Not connected";

  const handleSubmitKey = (e: FormEvent) => {
    e.preventDefault();
    const cleaned = apiKeyInput.trim();
    if (!cleaned) return;
    onSaveApiKey(cleaned);
    setApiKeyInput("");
    setEditingKey(false);
  };

  return (
    <header
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 10,
        padding: "12px 16px",
        borderRadius: 14,
        background: "rgba(15, 23, 42, 0.9)",
        border: "1px solid rgba(148, 163, 184, 0.18)",
      }}
    >
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 10,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <span style={{ fontSize: 15, fontWeight: 700, letterSpacing: 0.3, color: "#f8fafc" }}>
            Voice Command Center
          </span>
          <span style={{ fontSize: 11, color: "#64748b" }}>Per-Visitor Paired Bridge</span>
        </div>

        <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <StatusChip
            label="WS"
            value={
              state.connected
                ? "Connected"
                : state.serverWakingMessage
                  ? "Waking server..."
                  : "Connecting..."
            }
            tone={state.connected ? "green" : "amber"}
          />
          <StatusChip
            label="Gemini Live"
            value={geminiDisplayValue}
            tone={geminiTone}
            onClick={() => setEditingKey((v) => !v)}
            title={geminiTitle}
          />
          <StatusChip
            label="Mic"
            value={
              !state.micActive
                ? "Muted"
                : state.micMuted
                  ? "Muted by OS"
                  : state.micStreaming
                    ? "Streaming 16kHz"
                    : "Waiting audio..."
            }
            tone={
              !state.micActive
                ? "slate"
                : state.micMuted || !state.micStreaming
                  ? "amber"
                  : "green"
            }
            title={state.micWarning ?? undefined}
          />
          <StatusChip
            label={bridgeChipTitle}
            value={bridgeLabel}
            tone={bridgeTone}
            title={
              localConnected
                ? `Connected directly on ws://127.0.0.1:8765 (${state.telemetry.indexedApps} apps indexed)`
                : undefined
            }
          />
          <StatusChip
            label="Execution"
            value={capabilityText}
            tone={bridgeOnline ? "blue" : "amber"}
          />
          <StatusChip
            label="Guardrails"
            value={`${state.guardrailRules.length} custom + 4 built-in`}
            tone="amber"
          />
          <button
            type="button"
            onClick={onOpenLocalSetup}
            style={{
              background: "#0f172a",
              color: "#38bdf8",
              border: "1px solid #0284c7",
              borderRadius: 9999,
              padding: "4px 12px",
              fontSize: 12,
              fontWeight: 600,
              cursor: "pointer",
            }}
          >
            Local Setup
          </button>
        </div>
      </div>

      {editingKey && (
        <form
          onSubmit={handleSubmitKey}
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: 8,
            paddingTop: 8,
            borderTop: "1px solid rgba(148, 163, 184, 0.16)",
          }}
        >
          <input
            type="password"
            value={apiKeyInput}
            onChange={(e) => setApiKeyInput(e.target.value)}
            placeholder="Paste your GEMINI_API_KEY (saved to .env & hot-reloaded)..."
            style={{
              flex: 1,
              minWidth: 260,
              padding: "7px 10px",
              borderRadius: 8,
              border: "1px solid rgba(148,163,184,0.28)",
              background: "rgba(30, 41, 59, 0.8)",
              color: "#f8fafc",
              fontSize: 12,
            }}
          />
          <button
            type="submit"
            disabled={!apiKeyInput.trim() || !state.connected}
            style={{
              padding: "7px 14px",
              borderRadius: 8,
              border: "none",
              cursor: apiKeyInput.trim() && state.connected ? "pointer" : "not-allowed",
              fontWeight: 600,
              fontSize: 12,
              background: "#16a34a",
              color: "#ffffff",
            }}
          >
            Save &amp; Connect
          </button>
          <button
            type="button"
            onClick={() => setEditingKey(false)}
            style={{
              padding: "7px 12px",
              borderRadius: 8,
              border: "1px solid rgba(148,163,184,0.25)",
              background: "transparent",
              color: "#cbd5e1",
              fontSize: 12,
              cursor: "pointer",
            }}
          >
            Cancel
          </button>
        </form>
      )}
    </header>
  );
}
