export type VisitorOS = "windows" | "macos" | "linux";

export interface BootstrapSessionData {
  bootstrapId: string;
  pairCode: string;
  apiBaseUrl: string;
  expiresInSeconds: number;
  expiresAtMs: number;
}

export interface PlatformReleaseStatus {
  url: string;
  available: boolean;
}

export interface ReleaseStatusData {
  available: boolean;
  status?: string;
  reason?: string;
  windows: PlatformReleaseStatus;
  macos: PlatformReleaseStatus;
  linux: PlatformReleaseStatus;
}

const DEFAULT_RELEASE_BASE_URL =
  "https://github.com/bhargavchavitina-bl/BL-Agent/releases/latest/download";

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

export function resolveReleaseBaseUrl(): string {
  const env = (import.meta as unknown as { env?: Record<string, string> }).env ?? {};
  const custom = env.VITE_RELEASE_BASE_URL?.trim();
  return (custom || DEFAULT_RELEASE_BASE_URL).replace(/\/+$/, "");
}

export function detectVisitorOS(): VisitorOS {
  if (typeof navigator === "undefined") {
    return "windows";
  }
  const nav = navigator as Navigator & { userAgentData?: { platform?: string } };
  const raw = `${nav.userAgentData?.platform ?? ""} ${navigator.platform ?? ""} ${navigator.userAgent ?? ""}`.toLowerCase();
  if (raw.includes("mac") || raw.includes("darwin")) {
    return "macos";
  }
  if (raw.includes("linux") && !raw.includes("android")) {
    return "linux";
  }
  return "windows";
}
