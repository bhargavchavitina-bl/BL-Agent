import { useState, type FormEvent } from "react";
import type { GuardrailPolicyTier, GuardrailRule } from "../types/events";

interface GuardrailPanelProps {
  rules: GuardrailRule[];
  onUpdateRules: (nextRules: GuardrailRule[]) => void;
}

const POLICY_LABELS: Record<GuardrailPolicyTier, string> = {
  ALWAYS_ASK: "Always Ask",
  ASK_ON_COMMIT: "Ask Before Sending/Paying/Deleting",
  AUTO_ALLOW: "Auto Allow",
};

const POLICY_COLORS: Record<GuardrailPolicyTier, { bg: string; border: string; text: string }> = {
  ALWAYS_ASK: {
    bg: "rgba(239, 68, 68, 0.16)",
    border: "rgba(239, 68, 68, 0.4)",
    text: "#fecaca",
  },
  ASK_ON_COMMIT: {
    bg: "rgba(245, 158, 11, 0.16)",
    border: "rgba(245, 158, 11, 0.4)",
    text: "#fde68a",
  },
  AUTO_ALLOW: {
    bg: "rgba(34, 197, 94, 0.16)",
    border: "rgba(34, 197, 94, 0.4)",
    text: "#bbf7d0",
  },
};

const BUILTIN_TIERS = [
  "Tier 1 (Always Ask): Google Pay, PhonePe, Paytm, PayPal, NetBanking, Bitwarden, regedit",
  "Tier 2 (Ask on Commit): Gmail, Outlook, WhatsApp, Slack, Amazon, Flipkart, VS Code, File Explorer",
  "Tier 3 (Auto Allow): Volume, Media, Window Snap, YouTube Search, Calculator, Notepad",
];

export function GuardrailPanel({ rules, onUpdateRules }: GuardrailPanelProps) {
  const [keyword, setKeyword] = useState("");
  const [policy, setPolicy] = useState<GuardrailPolicyTier>("ALWAYS_ASK");

  const handleAdd = (e: FormEvent) => {
    e.preventDefault();
    const cleaned = keyword.trim();
    if (!cleaned) return;
    const next = [
      ...rules.filter((r) => r.keyword.toLowerCase() !== cleaned.toLowerCase()),
      { keyword: cleaned, policy },
    ];
    onUpdateRules(next);
    setKeyword("");
  };

  const handleChangePolicy = (targetKeyword: string, nextPolicy: GuardrailPolicyTier) => {
    onUpdateRules(
      rules.map((r) =>
        r.keyword.toLowerCase() === targetKeyword.toLowerCase()
          ? { ...r, policy: nextPolicy }
          : r
      )
    );
  };

  const handleRemove = (targetKeyword: string) => {
    onUpdateRules(
      rules.filter((r) => r.keyword.toLowerCase() !== targetKeyword.toLowerCase())
    );
  };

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
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700, color: "#e2e8f0" }}>
          Security Guardrails &amp; Per-App Policy Matrix
        </h2>
        <span style={{ fontSize: 11, color: "#fcd34d" }}>3-Tier Active</span>
      </div>

      <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
        {BUILTIN_TIERS.map((tier) => (
          <span
            key={tier}
            style={{
              fontSize: 11,
              padding: "3px 8px",
              borderRadius: 6,
              background: "rgba(245, 158, 11, 0.1)",
              border: "1px solid rgba(245, 158, 11, 0.25)",
              color: "#fde68a",
            }}
          >
            {tier}
          </span>
        ))}
      </div>

      <form onSubmit={handleAdd} style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 4 }}>
        <input
          type="text"
          value={keyword}
          onChange={(e) => setKeyword(e.target.value)}
          placeholder="App or keyword (e.g., 'Binance', 'Slack', 'Discord')..."
          style={{
            flex: 1,
            minWidth: 200,
            padding: "7px 10px",
            borderRadius: 8,
            border: "1px solid rgba(148,163,184,0.22)",
            background: "rgba(30, 41, 59, 0.7)",
            color: "#f8fafc",
            fontSize: 12,
          }}
        />
        <select
          value={policy}
          onChange={(e) => setPolicy(e.target.value as GuardrailPolicyTier)}
          aria-label="Policy tier"
          style={{
            padding: "7px 10px",
            borderRadius: 8,
            border: "1px solid rgba(148,163,184,0.22)",
            background: "rgba(30, 41, 59, 0.9)",
            color: "#f8fafc",
            fontSize: 12,
          }}
        >
          <option value="ALWAYS_ASK">Always Ask</option>
          <option value="ASK_ON_COMMIT">Ask Before Sending/Paying/Deleting</option>
          <option value="AUTO_ALLOW">Auto Allow</option>
        </select>
        <button
          type="submit"
          style={{
            padding: "7px 14px",
            borderRadius: 8,
            border: "none",
            cursor: "pointer",
            fontWeight: 600,
            fontSize: 12,
            background: "#d97706",
            color: "#ffffff",
          }}
        >
          Set Policy
        </button>
      </form>

      <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        {rules.length === 0 ? (
          <span style={{ fontSize: 12, color: "#64748b" }}>
            No custom per-app overrides configured yet.
          </span>
        ) : (
          rules.map((rule) => {
            const c = POLICY_COLORS[rule.policy];
            return (
              <div
                key={rule.keyword}
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 6,
                  padding: "4px 10px",
                  borderRadius: 999,
                  background: c.bg,
                  border: `1px solid ${c.border}`,
                  color: c.text,
                  fontSize: 12,
                }}
              >
                <strong>{rule.keyword}</strong>
                <select
                  value={rule.policy}
                  onChange={(e) =>
                    handleChangePolicy(rule.keyword, e.target.value as GuardrailPolicyTier)
                  }
                  aria-label={`Policy for ${rule.keyword}`}
                  style={{
                    background: "rgba(15,23,42,0.7)",
                    color: c.text,
                    border: "none",
                    borderRadius: 6,
                    fontSize: 11,
                    padding: "2px 4px",
                  }}
                >
                  <option value="ALWAYS_ASK">{POLICY_LABELS.ALWAYS_ASK}</option>
                  <option value="ASK_ON_COMMIT">{POLICY_LABELS.ASK_ON_COMMIT}</option>
                  <option value="AUTO_ALLOW">{POLICY_LABELS.AUTO_ALLOW}</option>
                </select>
                <button
                  type="button"
                  onClick={() => handleRemove(rule.keyword)}
                  style={{
                    background: "transparent",
                    border: "none",
                    color: c.text,
                    cursor: "pointer",
                    fontWeight: 700,
                    padding: 0,
                  }}
                  aria-label={`Remove rule ${rule.keyword}`}
                >
                  ×
                </button>
              </div>
            );
          })
        )}
      </div>
    </section>
  );
}
