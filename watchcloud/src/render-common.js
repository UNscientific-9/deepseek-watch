// 站点渲染的公共底座：转义、时间格式、布局骨架、徽标与通用组件。
import {
  LEVELS, REPO_URL, SITE_NAME, SITE_NAME_EN, SITE_TAGLINE,
  SOURCE_ORDER, STATUS_LABELS, sourceLabel,
} from "./constants.js";
import { ASSET_VERSION } from "./version.js";

const BEIJING = "Asia/Shanghai";
export const QQ_GROUP_NUMBER = "721260245"; // 项目公开交流群；如需隐藏，改为空字符串

// Intl 格式器只构造一次：列表/详情页每次请求要格式化几十到几百个时间戳。
const DATE_TIME_FORMATTER = new Intl.DateTimeFormat("zh-CN", {
  timeZone: BEIJING, year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hour12: false,
});
const DAY_FORMATTER = new Intl.DateTimeFormat("en-CA", {
  timeZone: BEIJING, year: "numeric", month: "2-digit", day: "2-digit",
});
const NUMBER_FORMATTER = new Intl.NumberFormat("zh-CN");

export const objectOr = (value) => (value && typeof value === "object" ? value : {});
export const recordOrNull = (value) => (value && typeof value === "object" && !Array.isArray(value) ? value : null);
export const arrayOr = (value) => (Array.isArray(value) ? value : []);
export const text = (value) => String(value ?? "").trim();
export const nowSeconds = () => Math.floor(Date.now() / 1000);

export function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

export function attr(value) { return esc(value); }

export function headingText(value) {
  return String(value ?? "").trim().replace(/[，。]+$/u, "");
}

function dateParts(formatter, date) {
  return Object.fromEntries(formatter.formatToParts(date).map((part) => [part.type, part.value]));
}

export function formatDate(ts, withTime = true) {
  if (!ts) return "—";
  const date = new Date(Number(ts) * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  const { year, month, day, hour, minute } = dateParts(DATE_TIME_FORMATTER, date);
  // 全站统一北京时间（UTC+8）的机器可读格式，不再混用点号 / ISO Z。
  return withTime ? `${year}-${month}-${day} ${hour}:${minute}` : `${year}-${month}-${day}`;
}

// App Store / 应用宝 / 小米给的是日期或 ISO 时间，统一按北京时间显示成 YYYY-MM-DD。
export function formatReleaseDay(value) {
  const valueText = text(value);
  if (!valueText) return "—";
  const parsed = Date.parse(valueText.length === 10 ? `${valueText}T00:00:00+08:00` : valueText);
  return Number.isNaN(parsed) ? valueText : DAY_FORMATTER.format(new Date(parsed));
}

export function formatDay(ts) { return formatDate(ts, false); }
export function formatNumber(value) { return NUMBER_FORMATTER.format(Number(value) || 0); }

export function dayKey(ts) {
  const { year, month, day } = dateParts(DAY_FORMATTER, new Date(Number(ts) * 1000));
  return `${year}-${month}-${day}`;
}

// 12 小时内用相对时间；再往前改用绝对时间（今天 / 昨天 / MM-DD HH:mm）。
export function formatRelativeTime(ts, nowTs = nowSeconds()) {
  const value = Number(ts) || 0;
  if (!value) return "—";
  const now = Number(nowTs) || nowSeconds();
  const diff = Math.max(0, now - value);
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 12 * 3600) return `${Math.floor(diff / 3600)} 小时前`;
  const day = dayKey(value);
  const full = formatDate(value);
  const time = full.slice(11);
  if (day === dayKey(now)) return `今天 ${time}`;
  if (day === dayKey(now - 86400)) return `昨天 ${time}`;
  return `${full.slice(5, 10)} ${time}`;
}

function dayHeading(ts, nowTs) {
  const day = dayKey(ts);
  const short = formatDate(ts, false).slice(5);
  if (day === dayKey(nowTs)) return `今天 · ${short}`;
  if (day === dayKey(nowTs - 86400)) return `昨天 · ${short}`;
  return short;
}

// 按北京时间切天分组：让读者一眼知道「今天有没有更新」，不用自己比对日期。
export function groupEventsByDay(events, nowTs) {
  const groups = new Map();
  for (const event of events) {
    const key = dayKey(event.changedTs);
    let group = groups.get(key);
    if (!group) { group = { key, label: dayHeading(event.changedTs, nowTs), events: [] }; groups.set(key, group); }
    group.events.push(event);
  }
  return [...groups.values()];
}

const ICONS = {
  arrow: '<path d="M4 12h15M13 5l7 7-7 7" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="square"/>',
  rss: '<path d="M5 5a14 14 0 0 1 14 14M5 12a7 7 0 0 1 7 7" fill="none" stroke="currentColor" stroke-width="1.8"/><circle cx="5.5" cy="18.5" r="2" fill="currentColor"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="m16 16 5 5" fill="none" stroke="currentColor" stroke-width="1.6"/>',
  chat: '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3h11A2.5 2.5 0 0 1 20 5.5v7a2.5 2.5 0 0 1-2.5 2.5H9l-5 4v-4.6A2.5 2.5 0 0 1 4 12.5Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><circle cx="8.5" cy="9" r="1" fill="currentColor"/><circle cx="12" cy="9" r="1" fill="currentColor"/><circle cx="15.5" cy="9" r="1" fill="currentColor"/>',
  moon: '<path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z" fill="none" stroke="currentColor" stroke-width="1.5"/>',
  sun: '<circle cx="12" cy="12" r="4" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
  up: '<path d="M12 19V5M5 12l7-7 7 7" fill="none" stroke="currentColor" stroke-width="1.6"/>',
};

export function svg(name, className = "") {
  return `<svg class="${className}" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name] || ""}</svg>`;
}

function navLink(href, label, active) {
  return `<a class="nav-link${active ? " is-active" : ""}" href="${attr(href)}"${active ? ' aria-current="page"' : ""}>${esc(label)}</a>`;
}

export function statusDot(status) {
  return `<span class="status-dot status-${attr(status)}" aria-hidden="true"></span>`;
}

const DATA_STALE_SECONDS = 35 * 60;

export function dataFreshness(statuses, nowTs = nowSeconds()) {
  const newestTs = (statuses || []).reduce((max, item) => Math.max(max, Number(item.lastCheckedTs) || 0), 0);
  if (!newestTs) return { stale: false, newestTs: 0, ageMinutes: 0 };
  const ageSeconds = Math.max(0, Number(nowTs) - newestTs);
  return { stale: ageSeconds > DATA_STALE_SECONDS, newestTs, ageMinutes: Math.floor(ageSeconds / 60) };
}

export function statusStrip(statuses, freshness = dataFreshness(statuses)) {
  const map = new Map((statuses || []).map((item) => [item.source, item]));
  const stale = Boolean(freshness && freshness.stale);
  const overall = stale ? "error"
    : statuses.some((status) => status.status === "error") ? "error"
      : statuses.some((status) => status.status === "warn") ? "warn"
        : statuses.length ? "ok" : "unknown";
  const overallLabel = stale ? "STALE" : { ok: "LIVE", warn: "DELAY", error: "ERROR", unknown: "WAIT" }[overall];
  const label = stale ? `监控状态：数据已停更 ${freshness.ageMinutes} 分钟` : "监控状态";
  return `<div class="status-strip${stale ? " is-stale" : ""}" aria-label="${attr(label)}">
    <span class="live-mark"${stale ? ` title="已经 ${attr(freshness.ageMinutes)} 分钟没有收到新数据"` : ""}>${statusDot(overall)} ${overallLabel}</span>
    ${SOURCE_ORDER.map((source) => {
      const status = map.get(source) || { status: "unknown", lastCheckedTs: 0 };
      return `<a class="status-chip" href="/source/${source}" title="${attr(status.detail || "")}">
        ${statusDot(status.status)}
        <span>${esc(sourceLabel(source))}</span>
        <b>${esc(STATUS_LABELS[status.status] || "待采集")}</b>
      </a>`;
    }).join("")}
  </div>`;
}

export function levelBadge(level) {
  const info = LEVELS[Number(level)] || LEVELS[0];
  return `<span class="level level-${Number(level)}"><span class="level-num">${Number(level)}</span>${esc(info.label)}</span>`;
}

// 质量闸门状态：只在列表 / 详情显示需要读者留意的状态；unknown / ok 不打扰读者。
const QUALITY_LABELS = { partial: "待核实", repaired: "已按证据修正", internal: "仅技术变化", contradiction: "结论矛盾", missing: "证据缺失" };
// 状态页质量分布需要覆盖全部取值，用更短的中文标签，避免一排徽标挤爆一行。
export const QUALITY_DISTRIBUTION_LABELS = {
  ok: "可信", partial: "待核实", repaired: "已修正", internal: "仅技术",
  contradiction: "结论矛盾", missing: "证据缺失", unknown: "未标注",
};
export const QUALITY_DISTRIBUTION_ORDER = ["ok", "partial", "repaired", "internal", "contradiction", "missing", "unknown"];
const QUALITY_VALUES = new Set(["ok", "internal", "partial", "contradiction", "missing", "repaired", "unknown"]);

export function eventQuality(event) {
  const stored = String(event?.quality || "").trim();
  // 旧事件的列是 unknown，但 payload 里可能仍有质量结果；优先用白名单列值。
  const raw = QUALITY_VALUES.has(stored) && stored !== "unknown" ? stored : String(event?.payload?.quality || "").trim();
  return QUALITY_VALUES.has(raw) ? raw : "unknown";
}

function qualityBadge(quality) {
  const key = String(quality || "");
  const label = QUALITY_LABELS[key];
  return label ? `<span class="quality-badge quality-${key}">${esc(label)}</span>` : "";
}

function historyRewriteRecord(event) {
  return recordOrNull(objectOr(event?.payload).history_rewrite);
}

// 只有复核明确修正为 ok/repaired 才隐藏旧标记；partial 必须保留，history_rewrite 之后也不能掩盖。
export function qualityBadgeForEvent(event) {
  const quality = eventQuality(event);
  const recheck = recordOrNull(event?.payload?.recheck);
  const state = String(recheck?.state || event?.recheckState || "").trim().toLowerCase();
  const verdict = String(recheck?.verdict || event?.recheckVerdict || "").trim().toLowerCase();
  const confirmedDone = !historyRewriteRecord(event) && state === "done" && verdict === "confirmed";
  if (confirmedDone && (quality === "ok" || quality === "repaired")) return "";
  return qualityBadge(quality);
}

// 复核标记只用于已经做过「重评 / 自动复核」的事件；普通事件不打扰读者。
function formatReviewDate(value) {
  const raw = String(value || "").trim();
  if (!raw) return "";
  if (/^\d+(?:\.\d+)?$/.test(raw)) return formatDate(Number(raw), true);
  const date = raw.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (date) return `${date[1]}-${date[2]}-${date[3]}`;
  const parsed = new Date(raw);
  if (!Number.isNaN(parsed.getTime())) {
    const { year, month, day } = dateParts(DATE_TIME_FORMATTER, parsed);
    return `${year}-${month}-${day}`;
  }
  return raw.slice(0, 20);
}

// 复核/重评依据里的内部口径（signals、docwatch 规则、级别维持 3）统一改成读者能懂的说法。
export function plainReviewText(value) {
  return String(value ?? "")
    .replace(/signals/gi, "信号")
    .replace(/docwatch\s*规则/gi, "监控规则")
    .replace(/级别维持\s*(\d+)/g, "级别维持 $1 级")
    .replace(/页面\s*HTML\s*变化/gi, "页面正文变化")
    .trim();
}

export function reviewNotice(event) {
  const payload = objectOr(event?.payload);
  const recheck = recordOrNull(payload.recheck);
  const regrade = recordOrNull(payload.regrade);
  const historyRewrite = historyRewriteRecord(event);
  const hasRecheck = Boolean(recheck && Object.keys(recheck).length);
  const hasRegrade = Boolean(regrade && Object.keys(regrade).length);
  const hasHistoryRewrite = Boolean(historyRewrite && Object.keys(historyRewrite).length);
  if (!hasRecheck && !hasRegrade && !hasHistoryRewrite) return "";

  const state = String(recheck?.state || "").trim().toLowerCase();
  let label;
  if (hasHistoryRewrite) {
    label = "历史重写·待重新复核";
  } else {
    label = hasRegrade && hasRecheck ? "已重评 · 已复核" : hasRegrade ? "已重评" : "已复核";
    if (!hasRegrade && ["pending", "queued", "running"].includes(state)) label = "复核中";
    if (!hasRegrade && state === "failed") label = "复核未完成";
  }

  const at = formatReviewDate(historyRewrite?.at || recheck?.at || regrade?.at || "");
  const details = [];
  if (hasHistoryRewrite) {
    const note = plainReviewText(String(historyRewrite.note || "").trim());
    if (note) details.push(note);
  }
  if (hasRegrade) {
    const fromLevel = Number(regrade.from_level);
    const toLevel = Number(regrade.to_level);
    if (Number.isFinite(fromLevel) && Number.isFinite(toLevel) && fromLevel !== toLevel) details.push(`原 ${fromLevel} 级 → ${toLevel} 级`);
    const fromQuality = String(regrade.from_quality || "");
    const toQuality = String(regrade.to_quality || "");
    if (fromQuality && toQuality && fromQuality !== toQuality) {
      details.push(`可信度 ${QUALITY_DISTRIBUTION_LABELS[fromQuality] || fromQuality} → ${QUALITY_DISTRIBUTION_LABELS[toQuality] || toQuality}`);
    }
  }
  if (!hasHistoryRewrite && hasRecheck && recheck?.level_applied) {
    const fromLevel = Number(recheck.from_level);
    const toLevel = Number(recheck.to_level);
    if (Number.isFinite(fromLevel) && Number.isFinite(toLevel) && fromLevel !== toLevel) details.push(`复核后 ${fromLevel} 级 → ${toLevel} 级`);
  }
  if (!hasHistoryRewrite && recheck?.verdict === "uncertain") details.push("维持待核实");
  if (!hasHistoryRewrite && recheck?.verdict === "contradicted") details.push("已按证据修正");
  // 只展示复核/重评记录自己写的依据；没有就不硬回退到 level_decision.reason。
  const basisText = plainReviewText(String(recheck?.basis || regrade?.basis || "").trim());
  const basisLabel = hasHistoryRewrite ? "原复核依据" : "依据";
  const basis = basisText ? `${basisLabel}：${basisText.length > 120 ? `${basisText.slice(0, 120)}…` : basisText}` : "";
  const parts = [`<span class="recheck-label">${esc(label)}</span>`];
  if (at) parts.push(`<span class="mono">${esc(at)}</span>`);
  if (details.length) parts.push(`<span>${esc(details.join(" · "))}</span>`);
  if (basis) parts.push(`<span class="recheck-basis">${esc(basis)}</span>`);
  return `<p class="recheck-note">${parts.join(' <span class="recheck-sep" aria-hidden="true">·</span> ')}</p>`;
}

function formatLevelDecisionSource(source) {
  return { rule: "规则", ai: "模型建议", guard: "质量闸门", gate: "质量闸门", recheck: "发布后复核" }[String(source || "")] || "未注明";
}

// 判级依据：只展示最终级别、规则原始级别、判级来源和一句人话理由。
export function renderLevelDecision(payload) {
  const decision = recordOrNull(payload?.level_decision);
  const recheck = recordOrNull(payload?.recheck);
  const recheckLevelValue = recheck?.level_applied ? Number(recheck?.to_level) : NaN;
  const recheckLevel = Number.isFinite(recheckLevelValue) ? recheckLevelValue : null;
  if (!decision && recheckLevel === null) return "";
  const finalValue = recheckLevel ?? decision?.final;
  const ruleValue = decision?.rule;
  const hasFinal = finalValue !== null && finalValue !== undefined && Number.isFinite(Number(finalValue));
  const hasRule = ruleValue !== null && ruleValue !== undefined && Number.isFinite(Number(ruleValue));
  const reason = plainReviewText(recheckLevel !== null ? recheck?.level_suggestion?.reason || recheck?.reason : decision?.reason);
  if (!hasFinal && !hasRule && !reason) return "";
  const rows = [];
  if (hasFinal) rows.push(`<div><dt>最终级别</dt><dd>${levelBadge(Number(finalValue))}</dd></div>`);
  if (hasRule) rows.push(`<div><dt>规则原始级别</dt><dd>${Number(ruleValue)} 级</dd></div>`);
  rows.push(`<div><dt>判级来源</dt><dd>${esc(formatLevelDecisionSource(recheckLevel !== null ? "recheck" : decision?.source))}</dd></div>`);
  return `<details class="detail-section level-decision">
    <summary class="section-head"><h2 class="eyebrow">LEVEL DECISION / 判级依据</h2><span class="mono">WHY THIS LEVEL</span></summary>
    <dl class="brief-facts">${rows.join("")}</dl>
    ${reason ? `<p class="detail-copy">${esc(reason)}</p>` : ""}
  </details>`;
}

export function detailLevelBlock(level, internal = false) {
  if (internal) {
    return `<div class="detail-level-block" title="这条记录没有抓到可读的界面变化，历史级别仅供参考">
            <span class="detail-level-num level-text-0">--</span>
            <span class="level level-internal">未定级</span>
            <span class="mono">UNRATED</span>
            <span class="detail-level-note">历史级别仅供参考</span>
          </div>`;
  }
  return `<div class="detail-level-block" title="级别由监控规则判定，用于决定是否推送，不等同于影响大小">
            <span class="detail-level-num level-text-${level}">${String(level).padStart(2, "0")}</span>
            ${levelBadge(level)}
            <span class="mono">${esc(LEVELS[level]?.short || "SIGNAL")}</span>
            <span class="detail-level-note">规则判定</span>
          </div>`;
}

export function isoTimestamp(ts) {
  if (!ts) return "";
  const date = new Date(Number(ts) * 1000);
  return Number.isNaN(date.getTime()) ? "" : date.toISOString();
}

export function sitemapLastmod(ts) {
  const iso = isoTimestamp(ts);
  return iso ? iso.slice(0, 10) : "";
}

function jsonLdScript(data) { return JSON.stringify(data).replaceAll("<", "\\u003c"); }

function websiteJsonLd(siteUrl) {
  const data = { "@context": "https://schema.org", "@type": "WebSite", name: SITE_NAME, description: SITE_TAGLINE, inLanguage: "zh-CN" };
  if (siteUrl) data.url = siteUrl.replace(/\/$/, "");
  return data;
}

export function layout({
  title, description, path = "/", body, activeNav = "", siteUrl = "", noIndex = false,
  robots = "", type = "website", publishedTime = "", modifiedTime = "", jsonLd = null,
}) {
  const fullTitle = title ? `${title} · ${SITE_NAME}` : `${SITE_NAME} · ${SITE_TAGLINE}`;
  const canonical = siteUrl ? `${siteUrl.replace(/\/$/, "")}${path}` : "";
  const ogImage = siteUrl ? `${siteUrl.replace(/\/$/, "")}/og-image.png` : "";
  const metaDescription = description || SITE_TAGLINE;
  const structuredData = [websiteJsonLd(siteUrl), ...(Array.isArray(jsonLd) ? jsonLd : jsonLd ? [jsonLd] : [])].filter(Boolean);
  return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${esc(fullTitle)}</title>
  <meta name="description" content="${attr(metaDescription)}">
  <meta name="robots" content="${attr(robots || (noIndex ? "noindex,nofollow" : "index,follow,max-image-preview:large"))}">
  ${canonical ? `<link rel="canonical" href="${attr(canonical)}">` : ""}
  <link rel="sitemap" type="application/xml" title="Sitemap" href="/sitemap.xml">
  <meta name="theme-color" content="#F4F1E9">
  <meta name="color-scheme" content="light dark">
  <meta property="og:type" content="${attr(type)}">
  <meta property="og:site_name" content="${attr(SITE_NAME)}">
  <meta property="og:locale" content="zh_CN">
  <meta property="og:title" content="${attr(fullTitle)}">
  <meta property="og:description" content="${attr(metaDescription)}">
  ${canonical ? `<meta property="og:url" content="${attr(canonical)}">` : ""}
  ${ogImage ? `<meta property="og:image" content="${attr(ogImage)}">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt" content="DeepSeek 观测站：把每一次变化，变成可读的信号">` : ""}
  ${publishedTime ? `<meta property="article:published_time" content="${attr(publishedTime)}">` : ""}
  ${modifiedTime ? `<meta property="article:modified_time" content="${attr(modifiedTime)}">` : ""}
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="${attr(fullTitle)}">
  <meta name="twitter:description" content="${attr(metaDescription)}">
  ${ogImage ? `<meta name="twitter:image" content="${attr(ogImage)}">` : ""}
  <script src="/theme.js?v=${ASSET_VERSION}"></script>
  <link rel="icon" href="/favicon.svg?v=${ASSET_VERSION}" type="image/svg+xml">
  <link rel="alternate" type="application/rss+xml" title="${attr(SITE_NAME)} RSS" href="/feed.xml">
  <link rel="stylesheet" href="/site.css?v=${ASSET_VERSION}">
  <script src="/app.js?v=${ASSET_VERSION}" defer></script>
  ${structuredData.map((data) => `<script type="application/ld+json">${jsonLdScript(data)}</script>`).join("\n  ")}
</head>
<body>
  <a class="skip-link" href="#main">跳到正文</a>
  <header class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="/" aria-label="${attr(SITE_NAME)} 首页">
        <span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span>
        <span class="brand-name">${esc(SITE_NAME)}</span>
        <span class="brand-en">${esc(SITE_NAME_EN)}</span>
      </a>
      <nav class="main-nav" aria-label="主导航">
        ${navLink("/", "信号流", activeNav === "home")}
        ${navLink("/status", "监控状态", activeNav === "status")}
        ${navLink("/about", "关于", activeNav === "about")}
      </nav>
      <div class="top-actions">
        <button class="theme-toggle" type="button" data-theme-toggle aria-label="切换深色/浅色主题" title="切换深色/浅色主题">${svg("moon")}${svg("sun")}</button>
        ${QQ_GROUP_NUMBER ? `<button class="qq-button" type="button" data-copy="${attr(QQ_GROUP_NUMBER)}" data-copy-name="QQ群号" aria-label="QQ 群聊：复制群号 ${attr(QQ_GROUP_NUMBER)}">${svg("chat")}<span class="qq-tip" data-copy-tip>QQ 群聊 · 复制群号</span></button>` : ""}
        <a class="rss-button" href="/feed.xml" title="订阅全部信号">${svg("rss")}<span>RSS</span></a>
      </div>
    </div>
  </header>
  <div id="main" tabindex="-1">${body}</div>
  <footer class="footer">
    <div class="footer-inner">
      <div class="footer-brand">
        <span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span>
        <div>
          <strong>${esc(SITE_NAME)}</strong>
          <p>${esc(SITE_TAGLINE)}</p>
        </div>
      </div>
      <div class="footer-meta">
        <p><span class="mono">NO ACCOUNTS · NO COOKIES · NO TRACKERS</span></p>
        <p>只保存公开页面的变化与 RSS 拉取次数，不保存访问者身份。</p>
        <p>非官方项目，与 DeepSeek 及其关联公司无隶属或授权关系。</p>
        <p><a href="/subscribe">订阅方式</a> <span class="sep">/</span> <a href="/about">关于本站</a>${QQ_GROUP_NUMBER ? ` <span class="sep">/</span> <a href="/about#qq">QQ 交流群</a>` : ""} <span class="sep">/</span> <a href="${attr(REPO_URL)}" target="_blank" rel="noopener">GitHub 源码</a> <span class="sep">/</span> <a href="/status">监控状态</a></p>
      </div>
    </div>
  </footer>
  <div id="copy-status" class="sr-only" role="status" aria-live="polite"></div>
</body>
</html>`;
}

export function sidebar({ counts = {}, activeSource = "", activeLevel = "", q = "", basePath = "/" }) {
  const total = Object.values(counts).reduce((sum, value) => sum + Number(value || 0), 0);
  // 来源 / 级别 / 搜索词是同一组筛选条件：切换来源或级别时保留另外两个条件。
  // 每个条件的保留规则与旧实现一致：q 按真值，level 只排除空字符串。
  const withQuery = (path, pairs) => {
    const params = new URLSearchParams();
    for (const [key, value, keep] of pairs) if (keep) params.set(key, value);
    return urlWithQuery(path, params);
  };
  const sourceUrl = (source) => withQuery(source ? `/source/${source}` : "/", [
    ["q", q, q],
    ["level", activeLevel, activeLevel !== ""],
  ]);
  const filterUrl = (level) => withQuery(basePath, [
    ["q", q, q],
    ["level", level, level !== ""],
  ]);
  return `<aside class="ledger" aria-label="筛选与来源">
    <div class="ledger-block">
      <p class="eyebrow">来源</p>
      <nav class="source-nav">
        <a class="${!activeSource ? "is-active" : ""}" href="${attr(sourceUrl(""))}"${!activeSource ? ' aria-current="page"' : ""}>全部信号 <b>${formatNumber(total)}</b></a>
        ${SOURCE_ORDER.map((source) => `<a class="${activeSource === source ? "is-active" : ""}" href="${attr(sourceUrl(source))}"${activeSource === source ? ' aria-current="page"' : ""}>
          <span>${esc(sourceLabel(source))}</span><b>${formatNumber(counts[source] || 0)}</b>
        </a>`).join("")}
      </nav>
    </div>
    <div class="ledger-block">
      <p class="eyebrow">级别</p>
      <nav class="level-nav">
        <a class="${activeLevel === "" ? "is-active" : ""}" href="${attr(filterUrl(""))}"${activeLevel === "" ? ' aria-current="true"' : ""}>所有级别 <b>${formatNumber(total)}</b></a>
        ${[3, 2, 1, 0].map((level) => `<a class="${String(activeLevel) === String(level) ? "is-active" : ""}" href="${attr(filterUrl(String(level)))}"${String(activeLevel) === String(level) ? ' aria-current="true"' : ""}>
          ${levelBadge(level)} <b>${LEVELS[level].hint}</b>
        </a>`).join("")}
      </nav>
    </div>
    <div class="ledger-block">
      <p class="eyebrow">搜索</p>
      <form class="search-form" action="${attr(basePath)}" method="get">
        ${activeLevel !== "" ? `<input type="hidden" name="level" value="${attr(activeLevel)}">` : ""}
        <label class="sr-only" for="q">搜索信号</label>
        <input id="q" name="q" type="search" value="${attr(q)}" placeholder="模型、页面、关键词…" autocomplete="off">
        <button type="submit" aria-label="搜索">${svg("search")}</button>
      </form>
    </div>
  </aside>`;
}

function urlWithQuery(basePath, params) {
  const query = new URLSearchParams(params).toString();
  return query ? `${basePath}?${query}` : basePath;
}

export function filterChipUrl(basePath, params, drop, dropSource = false) {
  const query = new URLSearchParams(params);
  query.delete(drop);
  if (dropSource) query.delete("source");
  return urlWithQuery(basePath, query);
}

export function pagination({ total, limit, offset, basePath, params }) {
  const pages = Math.max(1, Math.ceil(total / limit));
  const current = Math.floor(offset / limit) + 1;
  if (pages <= 1) return "";
  const linkFor = (page) => {
    const query = new URLSearchParams(params);
    if (page > 1) query.set("page", String(page));
    else query.delete("page");
    return urlWithQuery(basePath, query);
  };
  const numbers = [];
  for (let page = 1; page <= pages; page += 1) {
    if (page === 1 || page === pages || Math.abs(page - current) <= 2) {
      numbers.push(`<a class="${page === current ? "is-current" : ""}" href="${attr(linkFor(page))}" ${page === current ? 'aria-current="page"' : ""}>${page}</a>`);
    } else if (numbers[numbers.length - 1] !== '<span class="page-gap">…</span>') {
      numbers.push('<span class="page-gap">…</span>');
    }
  }
  return `<nav class="pagination" aria-label="分页">
    ${current > 1 ? `<a class="page-prev" href="${attr(linkFor(current - 1))}">← 上一页</a>` : `<span class="page-prev is-disabled">← 上一页</span>`}
    <span class="page-numbers">${numbers.join("")}</span>
    ${current < pages ? `<a class="page-next" href="${attr(linkFor(current + 1))}">下一页 →</a>` : `<span class="page-next is-disabled">下一页 →</span>`}
  </nav>`;
}

export function emptyState({ title = "还没有信号", text: textValue = "监控已就绪。第一次采集之后，这里会出现可读的变化记录。", action = true } = {}) {
  return `<div class="empty-state">
    <span class="empty-mark" aria-hidden="true">∅</span>
    <h3>${esc(title)}</h3>
    <p>${esc(textValue)}</p>
    ${action ? `<a class="text-link" href="/about">它如何工作 ${svg("arrow")}</a>` : ""}
  </div>`;
}

// 复用的 section 头部：与旧模板逐字节一致（标题 + 可选说明）。
export function sectionHead(eyebrow, meta, tag = "div") {
  return `<${tag} class="section-head"><h2 class="eyebrow">${eyebrow}</h2><span class="mono">${meta}</span></${tag}>`;
}

// 状态页 / 采集面板使用的主标题结构（div 包住 eyebrow + h2，右侧可选 mono 说明）。
export function panelHead(eyebrow, title, meta = "") {
  return `<div class="section-head"><div><p class="eyebrow">${eyebrow}</p><h2>${title}</h2></div>${meta ? `<span class="mono">${meta}</span>` : ""}</div>`;
}
