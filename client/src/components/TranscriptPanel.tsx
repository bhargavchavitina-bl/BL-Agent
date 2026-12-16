import type { TranscriptEntry } from "../types/events";

interface TranscriptPanelProps {
  transcripts: TranscriptEntry[];
}

export function TranscriptPanel({ transcripts }: TranscriptPanelProps) {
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
        maxHeight: 320,
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700, color: "#e2e8f0" }}>
          Live Transcript
        </h2>
        <span style={{ fontSize: 11, color: "#64748b" }}>{transcripts.length} messages</span>
      </div>

      <div
        style={{
          flex: 1,
          overflowY: "auto",
          display: "flex",
          flexDirection: "column",
          gap: 8,
          paddingRight: 4,
        }}
      >
        {transcripts.length === 0 ? (
          <div style={{ fontSize: 13, color: "#64748b", paddingTop: 12 }}>
            Click Start Mic or trigger a command below to see live user and assistant speech.
          </div>
        ) : (
          transcripts.map((item) => {
            const isUser = item.speaker === "user";
            const isSystem = item.speaker === "system";
            return (
              <div
                key={item.id}
                style={{
                  alignSelf: isUser ? "flex-end" : "flex-start",
                  maxWidth: "85%",
                  padding: "8px 12px",
                  borderRadius: 12,
                  fontSize: 13,
                  background: isUser
                    ? "rgba(37, 99, 235, 0.25)"
                    : isSystem
                      ? "rgba(245, 158, 11, 0.18)"
                      : "rgba(51, 65, 85, 0.6)",
                  border: "1px solid rgba(148,163,184,0.16)",
                  color: "#f1f5f9",
                }}
              >
                <div style={{ fontSize: 10, color: "#94a3b8", marginBottom: 2, textTransform: "uppercase" }}>
                  {item.speaker}
                </div>
                <div>{item.text}</div>
              </div>
            );
          })
        )}
      </div>
    </section>
  );
}
