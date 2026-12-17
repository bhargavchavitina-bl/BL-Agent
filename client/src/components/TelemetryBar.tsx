import { useEffect, useState, type FormEvent } from "react";
import type { AgentStoreState } from "../state/agentStore";

interface TelemetryBarProps {
  state: AgentStoreState;
  onSaveApiKey: (apiKey: string) => void;
  onPairLaptop: (pairCode: string) => void;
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
  onPairLaptop,
  onOpenLocalSetup,
}: TelemetryBarProps) {
  const [editingKey, setEditingKey] = useState(false);
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [pairInput, setPairInput] = useState(state.pairCode);

  useEffect(() => {
    if (state.pairCode && !pairInput) {
      setPairInput(state.pairCode);
    }
  }, [state.pairCode, pairInput]);

  const geminiTone =
    state.telemetry.geminiLive === "connected"
      ? "green"
      : state.telemetry.geminiLive === "error"
        ? "red"
        : state.telemetry.geminiLive === "offline_no_key"
          ? "amber"
          : "slate";

  const bridgeState = state.telemetry.osBridge;
  const bridgeOnline = bridgeState === "connected" || bridgeState === "ready";
  const bridgeTone = bridgeOnline
    ? "green"
    : bridgeState === "offline" || bridgeState === "disconnected"
      ? "red"
      : "amber";

  const bridgeLabel = bridgeOnline
    ? state.pairCode
      ? `${state.pairCode} online (${state.telemetry.indexedApps} apps)`
      : `ready (${state.telemetry.indexedApps} apps)`
    : state.pairCode
      ? `${state.pairCode} (${bridgeState})`
      : bridgeState;

  const handleSubmitKey = (e: FormEvent) => {
    e.preventDefault();
    const cleaned = apiKeyInput.trim();
    if (!cleaned) return;
    onSaveApiKey(cleaned);
    setApiKeyInput("");
    setEditingKey(false);
  };

  const handleSubmitPair = (e: FormEvent) => {
    e.preventDefault();
    const cleaned = pairInput.trim().toUpperCase();
    if (!cleaned) return;
    setPairInput(cleaned);
    onPairLaptop(cleaned);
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
          <span style={{ fontSize: 11, color: "#64748b" }}>Multi-User Paired Bridge</span>
        </div>

        {/* Compact Pair Laptop Control */}
        <form
          onSubmit={handleSubmitPair}
          style={{ display: "flex", alignItems: "center", gap: 6 }}
        >
          <label
            htmlFor="pair-code-input"
            style={{ fontSize: 11, color: "#94a3b8", fontWeight: 600 }}
          >
            Pair Laptop:
          </label>
          <input
            id="pair-code-input"
            type="text"
            value={pairInput}
            onChange={(e) => setPairInput(e.target.value.toUpperCase())}
            placeholder="A7X-92K"
            maxLength={10}
            style={{
              width: 88,
              padding: "5px 8px",
              borderRadius: 8,
              border: "1px solid rgba(148,163,184,0.28)",
              background: "rgba(30, 41, 59, 0.85)",
              color: "#f8fafc",
              fontSize: 12,
              fontFamily: "monospace",
              letterSpacing: 0.6,
              textAlign: "center",
            }}
          />
          <button
            type="submit"
            disabled={!pairInput.trim() || !state.connected}
            style={{
              padding: "5px 11px",
              borderRadius: 8,
              border: "none",
              cursor: pairInput.trim() && state.connected ? "pointer" : "not-allowed",
              fontWeight: 600,
              fontSize: 12,
              background: "#2563eb",
              color: "#ffffff",
              opacity: pairInput.trim() && state.connected ? 1 : 0.5,
            }}
          >
            Connect
          </button>
        </form>

        <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <StatusChip
            label="WS"
            value={state.connected ? "Connected" : "Offline"}
            tone={state.connected ? "green" : "red"}
          />
          <StatusChip
            label="Gemini Live"
            value={state.telemetry.geminiLive}
            tone={geminiTone}
            onClick={() => setEditingKey((v) => !v)}
            title="Click to configure or update your Gemini API key"
          />
          <StatusChip
            label="Mic"
            value={state.micActive ? "Streaming 16kHz" : "Muted"}
            tone={state.micActive ? "green" : "slate"}
          />
          <StatusChip
            label="OS Bridge"
            value={bridgeLabel}
            tone={bridgeTone}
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
