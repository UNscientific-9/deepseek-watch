const MAX_URL_CHARS = 800;
const URL_WHITESPACE_OR_CONTROL = /[\s\u0000-\u001f\u007f]/;

export function normalizeHttpUrl(value) {
  if (value != null && typeof value !== "string") return null;
  const raw = (value ?? "").trim();
  if (!raw) return "";
  if (!/^https?:\/\/[^/]/i.test(raw) || raw.includes("\\") || URL_WHITESPACE_OR_CONTROL.test(raw)) return null;
  try {
    const parsed = new URL(raw);
    if (!parsed.hostname || parsed.username || parsed.password) return null;
    // 过长的链接留空，截断路径或签名会让下载指向错误地址。
    return raw.length > MAX_URL_CHARS && Array.from(raw).length > MAX_URL_CHARS ? "" : raw;
  } catch {
    return null;
  }
}

export function safeHttpUrl(value) {
  return normalizeHttpUrl(value) || "";
}
