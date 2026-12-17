export interface BootstrapCommands {
  windows_cmd_oneline: string;
  windows_cmd_direct: string;
  windows_cmd_reconnect: string;
  windows_powershell: string;
  windows_powershell_reconnect: string;
  unix_oneline: string;
  unix_direct: string;
  unix_reconnect: string;
  manual_cloned: string;
}

export interface BootstrapSessionData {
  bootstrapId: string;
  pairCode: string;
  apiBaseUrl: string;
  expiresInSeconds: number;
  expiresAtMs: number;
  commands: BootstrapCommands;
}

export function resolveApiBaseUrl(explicitWsUrl?: string): string {
  const env = (import.meta as unknown as { env?: Record<string, string> }).env ?? {};
  const explicitApi = env.VITE_API_BASE_URL?.trim();
  if (explicitApi) {
    return explicitApi.replace(/\/+$/, "");
  }

  const wsCandidate = env.VITE_WS_URL?.trim() || explicitWsUrl?.trim();
  if (wsCandidate) {
    try {
      const parsed = new URL(wsCandidate);
      const httpProtocol = parsed.protocol === "wss:" ? "https:" : "http:";
      const cleanedPath = parsed.pathname.replace(/\/ws(?:\/.*)?$/i, "").replace(/\/+$/, "");
      return `${httpProtocol}//${parsed.host}${cleanedPath}`;
    } catch {
      return wsCandidate
        .replace(/^wss:\/\//i, "https://")
        .replace(/^ws:\/\//i, "http://")
        .replace(/\/ws(?:\/.*)?$/i, "")
        .replace(/\/+$/, "");
    }
  }

  if (typeof window !== "undefined" && window.location?.origin) {
    return window.location.origin.replace(/\/+$/, "");
  }
  return "https://bl-agent.onrender.com";
}

export function deriveWsBridgeUrl(apiBaseUrl: string): string {
  const clean = apiBaseUrl.replace(/\/+$/, "");
  if (clean.startsWith("https://")) {
    return `wss://${clean.slice("https://".length)}/ws/bridge`;
  }
  if (clean.startsWith("http://")) {
    return `ws://${clean.slice("http://".length)}/ws/bridge`;
  }
  return `${clean}/ws/bridge`;
}

export async function copyTextToClipboard(text: string): Promise<void> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // Fallback below
    }
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  document.execCommand("copy");
  document.body.removeChild(textarea);
}
