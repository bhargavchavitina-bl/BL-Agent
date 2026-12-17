import { useEffect } from "react";

export interface ToastNotice {
  id: number;
  title: string;
  subtitle?: string;
}

interface OpenNotificationToastProps {
  visible: boolean;
  connected: boolean;
  bridgeOnline: boolean;
  customNotice?: ToastNotice | null;
  onDismiss: () => void;
}

export function OpenNotificationToast({
  visible,
  connected,
  bridgeOnline,
  customNotice,
  onDismiss,
}: OpenNotificationToastProps) {
  useEffect(() => {
    if (!visible) {
      return;
    }
    const timer = window.setTimeout(() => {
      onDismiss();
    }, 6000);
    return () => window.clearTimeout(timer);
  }, [visible, customNotice?.id, onDismiss]);

  if (!visible) {
    return null;
  }

  return (
    <div
      role="status"
      aria-live="polite"
      onClick={onDismiss}
      style={{
        position: "fixed",
        top: 18,
        right: 18,
        zIndex: 110,
        maxWidth: 380,
        cursor: "pointer",
        background: "rgba(15, 23, 42, 0.96)",
        border: "1px solid rgba(56, 189, 248, 0.45)",
        borderRadius: 12,
        padding: "12px 14px",
        boxShadow: "0 14px 35px rgba(0, 0, 0, 0.45)",
        color: "#f8fafc",
      }}
    >
      <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 12 }}>
        <div>
          <div style={{ fontSize: 13, fontWeight: 700, color: "#38bdf8" }}>
            {customNotice ? customNotice.title : "Application Open — Voice Command Center is ready"}
          </div>
          {customNotice ? (
            customNotice.subtitle && (
              <div style={{ marginTop: 4, fontSize: 12, color: "#cbd5e1" }}>
                {customNotice.subtitle}
              </div>
            )
          ) : (
            <div style={{ marginTop: 4, fontSize: 12, color: "#cbd5e1", display: "flex", gap: 10, flexWrap: "wrap" }}>
              <span>
                WS:{" "}
                <strong style={{ color: connected ? "#4ade80" : "#f87171" }}>
                  {connected ? "Connected" : "Offline"}
                </strong>
              </span>
              <span>
                Desktop App:{" "}
                <strong style={{ color: bridgeOnline ? "#4ade80" : "#fbbf24" }}>
                  {bridgeOnline ? "Connected" : "Web Mode"}
                </strong>
              </span>
            </div>
          )}
        </div>
        <button
          type="button"
          aria-label="Dismiss notification"
          onClick={(e) => {
            e.stopPropagation();
            onDismiss();
          }}
          style={{
            background: "transparent",
            border: "none",
            color: "#94a3b8",
            fontSize: 15,
            lineHeight: 1,
            cursor: "pointer",
            padding: 2,
          }}
        >
          ×
        </button>
      </div>
    </div>
  );
}
