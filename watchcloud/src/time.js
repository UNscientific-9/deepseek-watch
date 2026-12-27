// 北京时间工具：切日固定按 Asia/Shanghai（中国当前无夏令时；用 Intl 保留历史口径）。
const DAY_FORMATTER = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
});

export function dayKey(ts) {
  const parts = Object.fromEntries(
    DAY_FORMATTER.formatToParts(new Date(Number(ts) * 1000)).map((part) => [part.type, part.value]),
  );
  return `${parts.year}-${parts.month}-${parts.day}`;
}

export function beijingHour(ts) {
  return new Date((Number(ts) + 8 * 3600) * 1000).getUTCHours();
}
