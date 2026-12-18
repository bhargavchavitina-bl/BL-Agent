const RAW_VITE_APP_NAME =
  (import.meta as unknown as { env?: Record<string, string> }).env?.VITE_APP_NAME ?? "";

export const APP_NAME = RAW_VITE_APP_NAME.trim() || "Desktop Agent";
export const APP_SLUG = "bl-agent";
export const DESKTOP_SEEN_KEY = `${APP_SLUG}_desktop_seen`;
