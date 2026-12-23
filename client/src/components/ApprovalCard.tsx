import { useState } from "react";

export interface HudPendingApproval {
  id: string;
  source: "draft" | "scheduler";
  channel: string;
  recipient_verified: string;
  subject: string;
  body_preview: string;
  attachments: Array<{ filename: string; size_bytes: number }>;
  expires_at?: number | null;
}

interface ApprovalCardProps {
  item: HudPendingApproval;
  onDecide: (id: string, decision: "approve" | "cancel") => Promise<string | null>;
}

export function ApprovalCard({ item, onDecide }: ApprovalCardProps) {
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);

  async function handle(decision: "approve" | "cancel") {
    setBusy(true);
    setFeedback(null);
    const msg = await onDecide(item.id, decision);
    setFeedback(msg);
    setBusy(false);
  }

  return (
    <div
      style={{
        padding: 12,
        borderRadius: 10,
        background: "rgba(120, 53, 15, 0.25)",
        border: "1px solid rgba(245, 158, 11, 0.55)",
        display: "flex",
        flexDirection: "column",
        gap: 6,
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
        <span style={{ fontSize: 12, fontWeight: 700, color: "#fcd34d" }}>
          Awaiting Approval · {item.channel.toUpperCase()}
        </span>
        <span style={{ fontSize: 11, color: "#cbd5e1" }}>{item.recipient_verified}</span>
      </div>
      {item.subject && (
        <div style={{ fontSize: 11.5, fontWeight: 600, color: "#f8fafc" }}>{item.subject}</div>
      )}
      <div style={{ fontSize: 12, color: "#e2e8f0", whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
        {item.body_preview}
      </div>
      {item.attachments.length > 0 && (
        <div style={{ fontSize: 11, color: "#93c5fd" }}>
          Attachments: {item.attachments.map((a) => `${a.filename} (${a.size_bytes} B)`).join(", ")}
        </div>
      )}
      {feedback && (
        <div style={{ fontSize: 11, color: "#cbd5e1" }}>{feedback}</div>
      )}
      <div style={{ display: "flex", gap: 8, marginTop: 2 }}>
        <button
          type="button"
          disabled={busy}
          onClick={() => void handle("approve")}
          style={{
            padding: "5px 11px",
            borderRadius: 7,
            border: "none",
            background: "#16a34a",
            color: "#ffffff",
            fontSize: 11.5,
            fontWeight: 700,
            cursor: busy ? "wait" : "pointer",
          }}
        >
          Approve &amp; Send
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void handle("cancel")}
          style={{
            padding: "5px 11px",
            borderRadius: 7,
            border: "1px solid rgba(239,68,68,0.45)",
            background: "rgba(127,29,29,0.35)",
            color: "#fecaca",
            fontSize: 11.5,
            fontWeight: 700,
            cursor: busy ? "wait" : "pointer",
          }}
        >
          Cancel
        </button>
      </div>
    </div>
  );
}
