import type { PermissionRequest } from "../types/events";

interface PermissionModalProps {
  request: PermissionRequest | null;
  onRespond: (
    requestId: string,
    approved: boolean,
    allowForSession?: boolean
  ) => void;
}

export function PermissionModal({ request, onRespond }: PermissionModalProps) {
  if (!request) {
    return null;
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="permission-modal-title"
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(2, 6, 23, 0.78)",
        backdropFilter: "blur(6px)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 16,
        zIndex: 1000,
      }}
    >
      <div
        style={{
          width: "100%",
          maxWidth: 540,
          borderRadius: 18,
          background: "#0f172a",
          border: "1px solid rgba(245, 158, 11, 0.55)",
          boxShadow: "0 24px 60px rgba(0,0,0,0.65)",
          padding: 22,
          display: "flex",
          flexDirection: "column",
          gap: 14,
        }}
      >
        <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <span
              style={{
                fontSize: 11,
                fontWeight: 700,
                textTransform: "uppercase",
                padding: "4px 10px",
                borderRadius: 999,
                background: "rgba(245, 158, 11, 0.2)",
                color: "#fcd34d",
              }}
            >
              {request.category}
            </span>
            {request.actionClass && (
              <span
                style={{
                  fontSize: 11,
                  fontWeight: 700,
                  padding: "4px 10px",
                  borderRadius: 999,
                  background: "rgba(168, 85, 247, 0.2)",
                  color: "#d8b4fe",
                }}
              >
                {request.actionClass}
              </span>
            )}
            <span
              style={{
                fontSize: 11,
                fontWeight: 700,
                padding: "4px 10px",
                borderRadius: 999,
                background: "rgba(59, 130, 246, 0.2)",
                color: "#93c5fd",
              }}
            >
              Step {request.stepIndex} of {request.totalSteps}
            </span>
          </div>
          <span style={{ fontSize: 11, color: "#64748b" }}>App: {request.appName}</span>
        </div>

        <h3 id="permission-modal-title" style={{ margin: 0, fontSize: 18, color: "#f8fafc" }}>
          Permission Required: {request.actionPreview}
        </h3>

        <p style={{ margin: 0, fontSize: 13, color: "#cbd5e1", lineHeight: 1.5 }}>
          {request.riskSummary ?? request.reason}
        </p>

        {request.scriptPreview ? (
          <div
            style={{
              padding: 10,
              borderRadius: 10,
              background: "#020617",
              border: "1px solid rgba(56,189,248,0.28)",
              fontSize: 12,
            }}
          >
            <div style={{ fontSize: 11, fontWeight: 700, color: "#38bdf8", marginBottom: 6 }}>
              Generated Script Preview
            </div>
            <pre
              style={{
                margin: 0,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                color: "#e2e8f0",
                fontSize: 11,
                maxHeight: 160,
                overflowY: "auto",
              }}
            >
              {request.scriptPreview}
            </pre>
          </div>
        ) : (
          <div
            style={{
              padding: 10,
              borderRadius: 10,
              background: "rgba(30, 41, 59, 0.85)",
              border: "1px solid rgba(148,163,184,0.18)",
              fontSize: 12,
              color: "#e2e8f0",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <span>
                <strong>Target App:</strong> {request.appName}
              </span>
              <span>
                <strong>Tool:</strong> <code>{request.toolName}</code>
              </span>
            </div>
            <pre
              style={{
                margin: "6px 0 0",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                color: "#94a3b8",
                fontSize: 11,
                maxHeight: 120,
                overflowY: "auto",
              }}
            >
              {JSON.stringify(request.args, null, 2)}
            </pre>
          </div>
        )}

        <div style={{ fontSize: 12, color: "#93c5fd" }}>
          Voice confirmation: say <strong>“Approve”</strong> to continue or{" "}
          <strong>“Deny”</strong> to cancel.
        </div>

        <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
          <button
            type="button"
            onClick={() => onRespond(request.requestId, false, false)}
            style={{
              padding: "9px 14px",
              borderRadius: 10,
              border: "1px solid rgba(239,68,68,0.45)",
              background: "rgba(239,68,68,0.16)",
              color: "#fecaca",
              fontWeight: 700,
              fontSize: 12,
              cursor: "pointer",
            }}
          >
            Deny &amp; Stop Workflow
          </button>
          <button
            type="button"
            onClick={() => onRespond(request.requestId, true, true)}
            style={{
              padding: "9px 14px",
              borderRadius: 10,
              border: "1px solid rgba(59,130,246,0.45)",
              background: "rgba(59,130,246,0.18)",
              color: "#bfdbfe",
              fontWeight: 700,
              fontSize: 12,
              cursor: "pointer",
            }}
          >
            Approve for This Task / Session
          </button>
          <button
            type="button"
            onClick={() => onRespond(request.requestId, true, false)}
            style={{
              padding: "9px 18px",
              borderRadius: 10,
              border: "none",
              background: "#16a34a",
              color: "#ffffff",
              fontWeight: 700,
              fontSize: 12,
              cursor: "pointer",
            }}
          >
            Approve Once
          </button>
        </div>
      </div>
    </div>
  );
}
