import { SITE_NAME, levelLabel, sourceLabel } from "./constants.js";
import { displayEventLevel, displayEventSummary, displayEventTitle } from "./render.js";

function rfc822(ts) {
  const date = new Date(Number(ts) * 1000);
  if (Number.isNaN(date.getTime())) return new Date().toUTCString();
  return date.toUTCString();
}

function clean(value) {
  // XML 1.0 不允许大部分控制字符；外部来源的摘要里偶尔会混进来。
  return String(value ?? "").replace(
    /[\u0000-\u0008\u000B\u000C\u000E-\u001F\uFFFE\uFFFF]/g,
    "",
  );
}

function xml(value) {
  return clean(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&apos;");
}

// 两个 feed 的 channel 头只有 docs / generator 两行不同，其余逐字相同。
function rssChannel({ title, link, self, description, lastBuild, extraLines = "" }) {
  return `<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>${xml(title)}</title>
    <link>${xml(link)}</link>
    <atom:link href="${xml(self)}" rel="self" type="application/rss+xml" />
    <description>${xml(description)}</description>
    <language>zh-cn</language>
    <lastBuildDate>${lastBuild}</lastBuildDate>
    <ttl>60</ttl>${extraLines}`;
}

function dshReleaseNoteText(event) {
  if (event.kind !== "dsh_release") return "";
  const blocks = Array.isArray(event.payload?.release_note?.blocks)
    ? event.payload.release_note.blocks
    : [];
  const lines = [];
  for (const block of blocks.slice(0, 1000)) {
    const type = String(block?.type || "");
    const text = String(block?.text ?? "").trim();
    if (!text) continue;
    // RSS description 按纯文本处理：不把 Markdown 的 ## / - 原样丢给阅读器。
    if (type === "heading") lines.push(`【${text}】`);
    else if (type === "bullet") lines.push(`・${text}`);
    else lines.push(text);
  }
  return lines.join("\n");
}

function analysisOf(event) {
  const analysis = event?.payload?.analysis;
  return analysis && typeof analysis === "object" ? analysis : {};
}

function textList(value, limit) {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) => String(item ?? "").trim())
    .filter(Boolean)
    .slice(0, limit);
}

// 结论与省流逐字相同（单条省流时常见）就只留省流，别让读者把同一句话读两遍。
function conclusionText(event, summaryText) {
  const conclusion = String(analysisOf(event).conclusion ?? "").trim();
  if (!conclusion) return "";
  const key = conclusion.replace(/\s+/g, "");
  const summaryKey = String(summaryText || "").replace(/\s+/g, "");
  return key && summaryKey.includes(key) ? "" : conclusion;
}

// RSS 维护公告：整站 / 分来源订阅统一返回这一份**只有一条**的简单 RSS。
// 用途：后台稳定性修复期间暂停外部订阅更新，同时让订阅者看到「误发事件已撤回」的说明。
// 由 D1 meta 键 rss_paused=1 控制（见 app.js feed）；恢复时删掉该键即可，不需要再改代码。
export function renderPausedFeed({ siteUrl, siteName = SITE_NAME }) {
  const base = siteUrl.replace(/\/$/, "");
  const now = new Date().toUTCString();
  const notice =
    "此前误发的一条「DeepSeek API 中文价格页更新」3 级事件，经核查是本站后台稳定性问题导致的误报，并非 DeepSeek 官方页面发生变化；该条记录已从站点与 RSS 撤回，特此致歉。" +
    "因后台仍在修复稳定性问题，RSS 暂停更新；修复完成后会恢复，并另行通知。";
  return `${rssChannel({
    title: `${siteName} · 服务公告`,
    link: base,
    self: `${base}/feed.xml`,
    description: `${siteName}：RSS 暂停更新公告`,
    lastBuild: now,
  })}
    <item>
      <title>${xml("[公告] RSS 暂停更新：后台稳定性修复中")}</title>
      <link>${xml(base)}</link>
      <guid isPermaLink="false">site:rss-paused:20261210</guid>
      <pubDate>${now}</pubDate>
      <category>站点公告</category>
      <description>${xml(notice)}</description>
    </item>
  </channel>
</rss>`;
}

export function renderFeed({ events, source = "", siteUrl, siteName = SITE_NAME }) {
  const base = siteUrl.replace(/\/$/, "");
  const isSourceFeed = Boolean(source);
  const title = isSourceFeed ? `${siteName} · ${sourceLabel(source)}` : `${siteName} · 全部信号`;
  const link = isSourceFeed ? `${base}/source/${source}` : base;
  const self = isSourceFeed ? `${base}/feed/${source}.xml` : `${base}/feed.xml`;
  const description = isSourceFeed
    ? `DeepSeek 观测站：${sourceLabel(source)}的公开变化记录。`
    : "DeepSeek 观测站：DeepSeek 公开页面、文档、手机 App 与模型指纹的可读变化记录。";
  const lastBuild = events.length ? rfc822(events[0].changedTs) : new Date().toUTCString();
  const items = events.map((event) => {
    const url = `${base}/e/${encodeURIComponent(event.slug)}`;
    const title = displayEventTitle(event) || event.title;
    // DSH 发版不做省流：RSS 也直接带完整更新日志，读者不必为了看说明再点开。
    // 有完整日志时不再追加「官方更新日志共 N 条」这句重复计数。
    const noteText = dshReleaseNoteText(event);
    const summaryText = displayEventSummary(event);
    // 结论与逐条影响是判读里最值钱的两块：RSS 只给省流，订阅者还得点开才知道
    // 这事到底说明了什么。老事件没有这两个字段时按空值跳过，正文与改版前一致。
    const conclusion = conclusionText(event, summaryText);
    const impacts = textList(analysisOf(event).impacts, 6);
    const impactText = impacts.length
      ? `影响：\n${impacts.map((line) => `· ${line}`).join("\n")}`
      : event.impact
        ? `影响：${event.impact}`
        : "";
    const actionText = event.action ? `建议：${event.action}` : "";
    // 发版日志本身就是正文，省流压在它后面没有意义；普通事件按「结论 → 影响 → 省流 → 建议」。
    const body = noteText
      ? [noteText, impactText, actionText].filter(Boolean).join("\n\n")
      : [
          conclusion ? `结论：${conclusion}` : "",
          impactText,
          summaryText ? `省流：${summaryText}` : "",
          actionText,
        ]
          .filter(Boolean)
          .join("\n\n");
    // 正文末尾给一个回站入口：多数阅读器只渲染 description，不展示 <link>，
    // 读者看完内容需要一条能回到站点的路。
    const summary = (body || title) + `\n\n——\n${siteName}：${base}`;
    return `    <item>
      <title>${xml(`[${levelLabel(displayEventLevel(event))}] ${title}`)}</title>
      <link>${xml(url)}</link>
      <guid isPermaLink="false">${xml(event.id)}</guid>
      <pubDate>${rfc822(event.changedTs)}</pubDate>
      <category>${xml(sourceLabel(event.source))}</category>
      <description>${xml(summary)}</description>
    </item>`;
  }).join("\n");
  return `${rssChannel({
    title,
    link,
    self,
    description,
    lastBuild,
    extraLines: `
    <docs>https://www.rssboard.org/rss-specification</docs>
    <generator>DeepSeek Signal</generator>`,
  })}
${items}
  </channel>
</rss>
`;
}
