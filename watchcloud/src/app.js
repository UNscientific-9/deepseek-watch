import { SOURCES, SOURCE_ORDER, STATUS_TREND_DAYS, isLevel, isSource, sourceLabel } from "./constants.js";
import {
  getAdjacentEvents,
  getEventBySlug,
  getEventChangeDirectory,
  getEventChanges,
  getMeta,
  getMetaMany,
  getQualityCounts,
  getRssDaily,
  getSourceCounts,
  getStatuses,
  getStatusHistory,
  getTotalEventCount,
  incrementRssDaily,
  listEvents,
  listSitemapEvents,
  countEventsBetween,
  getEventDailyCounts,
} from "./db.js";
import { handleIngest } from "./ingest.js";
import { rateLimit } from "./rate-limit.js";
import {
  dayKey,
  layout,
  renderAbout,
  renderDetail,
  renderEventChanges,
  renderHome,
  renderLlms,
  renderNotFound,
  renderRobots,
  renderSitemap,
  renderSource,
  renderStatus,
  renderSubscribe,
} from "./render.js";
import { renderFeed, renderPausedFeed } from "./rss.js";

const SECURITY_HEADERS = {
  "content-security-policy":
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'",
  "referrer-policy": "no-referrer",
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "permissions-policy": "camera=(), microphone=(), geolocation=()",
  "cross-origin-opener-policy": "same-origin",
  "strict-transport-security": "max-age=31536000; includeSubDomains",
};

function secure(response) {
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(SECURITY_HEADERS)) {
    if (!headers.has(name)) headers.set(name, value);
  }
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

// 所有响应都走这里：统一加安全头，避免每处自己 new Response 漏掉。
function respond(body, status, headers) {
  return secure(new Response(body, { status, headers }));
}

// 页面（200）缓存策略：浏览器端缓存 60 秒、过期后 300 秒内可先给旧页。
// 边缘缓存副本（withEdgeTtl）在这两个数字上再加 s-maxage，所以数字只写这一处。
const PAGE_CACHE_MAX_AGE = 60;
const PAGE_CACHE_STALE = 300;
const PAGE_CACHE_CONTROL = `public, max-age=${PAGE_CACHE_MAX_AGE}, stale-while-revalidate=${PAGE_CACHE_STALE}`;

function html(body, status = 200) {
  return respond(body, status, {
    "content-type": "text/html; charset=utf-8",
    // 200 页面缓存 60 秒；404 不缓存，避免刚出现的事件链接被旧 404 挡住；
    // 5xx 一律 no-store，D1 瞬断恢复后用户 / 爬虫不能继续看到缓存的错误页（P2-18）。
    "cache-control": status === 200 ? PAGE_CACHE_CONTROL : "no-store",
    ...(status === 503 ? { "retry-after": "60" } : {}),
  });
}

function text(body, contentType, status = 200, cacheControl = "no-store", extraHeaders = {}) {
  return respond(body, status, {
    "content-type": contentType,
    "cache-control": cacheControl,
    ...extraHeaders,
  });
}

// 纯文本响应（405 / 429 / 依赖 D1 的接口 503）统一 content-type 与 no-store；
// retryAfter 只在需要时带，提示调用方 / 爬虫稍后重试，别把错误当成正常结果。
function plain(message, status, retryAfter, extraHeaders = {}) {
  return text(
    message,
    "text/plain; charset=utf-8",
    status,
    "no-store",
    {
      ...(retryAfter === undefined ? {} : { "retry-after": String(retryAfter) }),
      ...extraHeaders,
    },
  );
}

function hashString(value) {
  let hash = 5381;
  const raw = String(value || "");
  for (let index = 0; index < raw.length; index += 1) {
    hash = ((hash * 33) ^ raw.charCodeAt(index)) >>> 0;
  }
  return hash.toString(36);
}

function siteUrl(request, env) {
  const configured = String(env.SITE_URL || "").trim();
  if (configured) return configured.replace(/\/$/, "");
  return new URL(request.url).origin;
}

// 状态数据读取失败时，返回显式的 error 标记和一份“全部来源异常”的占位状态。
// 不能悄悄退化成空数组：空数组在状态条上显示成 WAIT（待采集），看起来像“还没开始”，
// 实际是数据库读失败，会掩盖整条监控链路已经断掉。
function errorStatuses() {
  return SOURCE_ORDER.map((source) => ({
    source,
    label: sourceLabel(source),
    lastCheckedTs: 0,
    lastSuccessTs: 0,
    lastEventTs: 0,
    status: "error",
    detail: "状态数据读取失败（D1）",
    updatedTs: 0,
  }));
}

async function commonData(env) {
  try {
    const [statuses, counts] = await Promise.all([getStatuses(env.DB), getSourceCounts(env.DB)]);
    return { statuses, counts, error: false };
  } catch (error) {
    console.error("common data failed", error);
    return { statuses: errorStatuses(), counts: {}, error: true };
  }
}

function totalFromCounts(counts) {
  return Object.values(counts || {}).reduce((sum, value) => sum + Number(value || 0), 0);
}

function parsePage(url) {
  const page = Math.max(1, Math.min(9999, Number.parseInt(url.searchParams.get("page") || "1", 10) || 1));
  return page;
}

// 页码越界时回到最后一页，避免用户停在「还没有信号」的空页和 page=9998 的上一页链接上。
function clampPage(url, page, total, limit) {
  const maxPage = Math.max(1, Math.ceil(Number(total || 0) / limit));
  if (page <= maxPage) return null;
  const target = new URL(url);
  if (maxPage > 1) target.searchParams.set("page", String(maxPage));
  else target.searchParams.delete("page");
  return respond(null, 302, { location: target.toString(), "cache-control": "no-store" });
}

function qValue(url) {
  return (url.searchParams.get("q") || "").trim().slice(0, 80);
}

// 首页默认只看「重要 + 值得看」（2 级及以上）：没有 level 参数时才套默认值。
// ?level=high 是同一份内容的显式写法，?level=all 才是全部，?level=3 是只看重要。
// 来源页保持原来的「默认全部」，避免读者点进某个来源后突然少一大半记录。
const DEFAULT_HOME_MIN_LEVEL = 2;

function levelFilter(url, fallbackMinLevel = null) {
  const raw = url.searchParams.get("level");
  if (raw === "high") return { level: null, minLevel: 2, activeLevel: "high" };
  if (isLevel(raw)) return { level: raw, minLevel: null, activeLevel: raw };
  if (raw === null && fallbackMinLevel !== null) {
    return { level: null, minLevel: fallbackMinLevel, activeLevel: "high" };
  }
  // 其余（all / 空值 / 坏值）都按「全部级别」。
  return { level: null, minLevel: null, activeLevel: "" };
}

// 推送端 meta 里的时间可能是 ISO 字符串或 epoch 秒；统一转成秒，坏值返回 null。
function parseTimestamp(value) {
  const raw = String(value ?? "").trim();
  if (!raw) return null;
  const numeric = Number(raw);
  if (Number.isFinite(numeric) && numeric > 0) return Math.trunc(numeric);
  const millis = Date.parse(raw);
  return Number.isFinite(millis) ? Math.floor(millis / 1000) : null;
}

// meta 里的计数一律按「非负整数，坏值 null」归一化。
function nonNegativeInt(value) {
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? Math.trunc(number) : null;
}

// epoch 秒 -> ISO 字符串（healthz 对外统一用 ISO）。
function isoSeconds(ts) {
  return new Date(ts * 1000).toISOString();
}

function metaNumber(entry) {
  const raw = String(entry?.value ?? "").trim();
  return raw ? nonNegativeInt(raw) : null;
}

function metaJson(entry, expected) {
  const raw = String(entry?.value ?? "").trim();
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    if (expected === "array") return Array.isArray(parsed) ? parsed : null;
    if (expected === "object") {
      return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
    }
    return null;
  } catch {
    return null;
  }
}

// meta 里的 JSON 计数表：解析失败或空对象都当作「没有」，交给模板显示「暂无」。
function metaCounts(entry) {
  const parsed = metaJson(entry, "object");
  return parsed && Object.keys(parsed).length ? parsed : null;
}

// 状态页「采集与推送」面板的数据都来自 meta；任何一项读不到都返回 null，由模板显示「暂无」。
function pushPanelData(metaValues, qualityByDb) {
  const meta = metaValues || {};
  const qualityFromDb = qualityByDb && Object.keys(qualityByDb).length ? qualityByDb : null;
  return {
    lastPushTs: parseTimestamp(meta.last_push_ts?.value) ?? parseTimestamp(meta.last_ingest_at?.value),
    eventCount: metaNumber(meta.event_count),
    newEventCount: metaNumber(meta.new_event_count),
    pushedCount: metaNumber(meta.pushed_count),
    rejectedCount: metaNumber(meta.rejected_count),
    deadLetterCount: metaNumber(meta.dead_letter_count),
    backlogCount: metaNumber(meta.backlog_count),
    sourceCounts: metaCounts(meta.source_counts),
    collectionErrors: metaJson(meta.collection_errors, "array"),
    qualityCounts: qualityFromDb || metaCounts(meta.quality_counts),
  };
}

async function home(request, env, url) {
  const q = qValue(url);
  const filter = levelFilter(url, DEFAULT_HOME_MIN_LEVEL);
  const activeLevel = filter.activeLevel;
  const page = parsePage(url);
  const limit = 20;
  const offset = (page - 1) * limit;
  const nowTs = Math.floor(Date.now() / 1000);
  const [{ items, total }, common, recentCount] = await Promise.all([
    listEvents(env.DB, { q, level: filter.level, minLevel: filter.minLevel, limit, offset }),
    commonData(env),
    countEventsBetween(env.DB, nowTs - 86400, nowTs + 1).catch(() => 0),
  ]);
  const totalAll = totalFromCounts(common.counts);
  const redirected = clampPage(url, page, total, limit);
  if (redirected) return redirected;
  return html(
    renderHome({
      events: items,
      total,
      totalAll,
      recentCount,
      nowTs,
      limit,
      offset,
      q,
      activeSource: "",
      activeLevel,
      statuses: common.statuses,
      counts: common.counts,
      siteUrl: siteUrl(request, env),
    }),
  );
}

async function sourcePage(request, env, url, source) {
  const filter = levelFilter(url);
  const activeLevel = filter.activeLevel;
  const q = qValue(url);
  const page = parsePage(url);
  const limit = 20;
  const offset = (page - 1) * limit;
  const [{ items, total }, counts, modelsMeta] = await Promise.all([
    listEvents(env.DB, { source, q, level: filter.level, minLevel: filter.minLevel, limit, offset }),
    getSourceCounts(env.DB).catch(() => ({})),
    SOURCES[source]?.catalog
      ? getMeta(env.DB, "models_snapshot").catch(() => null)
      : Promise.resolve(null),
  ]);
  const redirected = clampPage(url, page, total, limit);
  if (redirected) return redirected;
  // 快照损坏时页面仍然要能打开；下面会显示“暂时没有快照”。
  const modelsSnapshot = metaJson(modelsMeta, "object");
  return html(
    renderSource({
      source,
      events: items,
      total,
      limit,
      offset,
      activeLevel,
      q,
      counts,
      siteUrl: siteUrl(request, env),
      modelsSnapshot,
      nowTs: Math.floor(Date.now() / 1000),
    }),
  );
}

async function detailPage(request, env, url, slug) {
  const event = await getEventBySlug(env.DB, slug);
  if (!event) return notFound(request, env);
  // 详情页不再读 source_status / source_counts：模板用不到（S-A1，每请求少两次 D1 查询）。
  const [{ previous, next }, changes] = await Promise.all([
    getAdjacentEvents(env.DB, event),
    getEventChangeDirectory(env.DB, event.id),
  ]);
  return html(
    renderDetail({
      event,
      previous,
      next,
      changes,
      siteUrl: siteUrl(request, env),
    }),
  );
}

async function changesPage(request, env, url, slug) {
  const event = await getEventBySlug(env.DB, slug, { includeEvidence: false });
  if (!event) return notFound(request, env);
  const changes = await getEventChanges(env.DB, event.id);
  return html(
    renderEventChanges({
      event,
      changes,
      siteUrl: siteUrl(request, env),
      showAll: url.searchParams.get("all") === "1",
    }),
  );
}

async function statusPage(request, env) {
  const nowTs = Math.floor(Date.now() / 1000);
  const todayStart = nowTs - ((nowTs + 8 * 3600) % 86400);
  const weekStart = todayStart - (STATUS_TREND_DAYS - 1) * 86400;
  const [common, daily, eventDaily, metaValues, qualityByDb, todayEvents, statusHistory] = await Promise.all([
    commonData(env),
    getRssDaily(env.DB, dayKey(weekStart), dayKey(todayStart)).catch(() => []),
    getEventDailyCounts(env.DB, weekStart).catch(() => []),
    getMetaMany(env.DB, [
      "last_ingest_at",
      "last_push_ts",
      "event_count",
      "new_event_count",
      "pushed_count",
      "rejected_count",
      "dead_letter_count",
      "backlog_count",
      "source_counts",
      "collection_errors",
      "quality_counts",
    ]).catch(() => ({})),
    getQualityCounts(env.DB).catch(() => ({})),
    countEventsBetween(env.DB, todayStart, todayStart + 86400).catch(() => 0),
    getStatusHistory(env.DB).catch(() => ({})),
  ]);
  // 状态页的全部内容都来自 D1；读不到时不能伪装成「正常但没数据」的 200。
  if (common.error) return plain("状态数据暂时不可用，请稍后重试。", 503, 60);
  const totalEvents = totalFromCounts(common.counts);
  const lastIngest = parseTimestamp(metaValues.last_ingest_at?.value);
  return html(
    renderStatus({
      statuses: common.statuses,
      statusHistory,
      daily,
      eventDaily,
      totalEvents,
      counts: common.counts,
      lastIngest: lastIngest || 0,
      pushMeta: pushPanelData(metaValues, qualityByDb),
      todayEvents,
      nowTs,
      siteUrl: siteUrl(request, env),
    }),
  );
}

async function aboutPage(request, env) {
  return html(renderAbout({ siteUrl: siteUrl(request, env) }));
}

const RSS_RECORDED = new Set();

async function feed(request, env, context, source = "") {
  const base = siteUrl(request, env);
  // 维护开关：D1 meta.rss_paused=1 时所有 RSS 只返回一条简单公告，不再输出事件。
  // 读取失败按未暂停处理：D1 真不可用时下面的 listEvents 会照常返回 503，不能误报「正常」。
  const paused = await getMeta(env.DB, "rss_paused").catch(() => null);
  if (paused && String(paused.value ?? "").trim() === "1") {
    return text(
      renderPausedFeed({ siteUrl: base }),
      "application/rss+xml; charset=utf-8",
      200,
      "no-store",
    );
  }
  // RSS 要带 DSH 发版的完整 release note，必须把 payload 一起取回；
  // 列表页仍走轻量字段，不受影响。
  const { items } = await listEvents(env.DB, {
    source,
    minLevel: 1,
    limit: 100,
    offset: 0,
    includePayload: true,
  });
  const nowTs = Math.floor(Date.now() / 1000);
  // 每个 isolate、每天、每个 feed 只记一次，避免每个 RSS 请求都写 D1（写放大/刷库）。
  const rssKey = `${dayKey(nowTs)}:${source || "all"}`;
  if (!RSS_RECORDED.has(rssKey)) {
    RSS_RECORDED.add(rssKey);
    const record = incrementRssDaily(env.DB, dayKey(nowTs), source || "all", nowTs).catch((error) => {
      console.error("rss stats failed", error);
    });
    // wrangler pages dev 在响应结束后会立即回收 isolate，waitUntil 里的 D1 写入不稳定；
    // 本地开发（CF_PAGES_BRANCH=local）直接 await，生产环境仍用 waitUntil，不阻塞阅读器。
    const localDev = String(env.CF_PAGES_BRANCH || "") === "local";
    if (context && typeof context.waitUntil === "function" && !localDev) {
      context.waitUntil(record);
    } else {
      await record;
    }
  }
  const body = renderFeed({ events: items, source, siteUrl: base });
  const etag = `W/"${hashString(body)}"`;
  // 60 秒浏览器/边缘缓存：阅读器轮询大多在分钟级，省掉重复的 220KB 正文生成与传输；
  // 304 仍按 ETag 走，最长只会让读者晚 60 秒看到新条目。
  const cacheControl = "public, max-age=60";
  if (request.headers.get("if-none-match") === etag) {
    return respond(null, 304, { "cache-control": cacheControl, etag });
  }
  return text(
    body,
    "application/rss+xml; charset=utf-8",
    200,
    cacheControl,
    { etag },
  );
}

// /llms.txt（D-01 最小版）：只读纯文本索引，给 LLM / 脚本一条稳定入口。
// 读库失败返回 503 而不是空文件：空文件会被当成「站点没有内容」缓存下来。
async function llms(request, env) {
  const base = siteUrl(request, env);
  let items;
  try {
    ({ items } = await listEvents(env.DB, { limit: 50, offset: 0 }));
  } catch (error) {
    console.error("llms failed", error);
    return plain("llms.txt temporarily unavailable", 503, 300);
  }
  return text(renderLlms(items, base), "text/plain; charset=utf-8", 200, "public, max-age=300");
}

async function sitemap(request, env) {
  const base = siteUrl(request, env);
  let items;
  try {
    // 轻量查询只取 slug / changed_ts；5000 条约几百 KB，不会把 payload 全读回来。
    items = await listSitemapEvents(env.DB, 5000);
  } catch (error) {
    // 读失败时不能返回只含固定页面的 200 空图：爬虫 / IndexNow 会当成
    // 「站点没有内容」并缓存一小时。503 + no-store 让调用方稍后重试。
    console.error("sitemap failed", error);
    return plain("Sitemap temporarily unavailable", 503, 300);
  }
  return text(renderSitemap(items, base), "application/xml; charset=utf-8", 200, "public, max-age=3600");
}

const INGEST_STALE_SECONDS = 15 * 60;
// 指纹平时 10 分钟一轮（变化后 2 小时热窗 5 分钟）、Chat / Platform 页面 5 分钟一轮、Harness 页面 30 分钟一轮；90 分钟还没更新就算采集端停摆，
// 但推送器自己每 5 分钟仍会刷新 last_ingest_at，所以必须单独看 source_status。
const SOURCE_STALE_SECONDS = 90 * 60;
// 模型目录名义上每 5 分钟检查一次；超过 24 小时没刷新就认为站点展示的目录已经过期（P2-19）。
const CATALOG_STALE_SECONDS = 24 * 60 * 60;

async function health(env) {
  const now = Date.now();
  const nowTs = Math.floor(now / 1000);
  const tokenConfigured = Boolean(String(env.INGEST_TOKEN || "").trim());
  const problems = [];
  let eventCount = 0;
  let lastIngestTs = 0;
  let statuses = [];
  let catalogAgeSeconds = null;
  let catalogStale = false;
  let catalogCheckedAt = null;
  let catalogFailStreak = null;

  try {
    const [count, meta, catalogMeta, rows] = await Promise.all([
      getTotalEventCount(env.DB),
      getMeta(env.DB, "last_ingest_at"),
      getMeta(env.DB, "models_snapshot"),
      getStatuses(env.DB),
    ]);
    eventCount = count;
    lastIngestTs = Number.parseInt(String(meta?.value ?? ""), 10) || 0;
    statuses = Array.isArray(rows) ? rows : [];
    // 快照损坏按「暂无目录信息」处理，不额外制造 503。
    const snapshot = metaJson(catalogMeta, "object");
    const checkedTs = parseTimestamp(snapshot?.checked_at);
    if (checkedTs !== null) {
      catalogCheckedAt = isoSeconds(checkedTs);
      catalogAgeSeconds = Math.max(0, nowTs - checkedTs);
      catalogStale = catalogAgeSeconds > CATALOG_STALE_SECONDS;
    }
    catalogFailStreak = nonNegativeInt(snapshot?.catalog_fail_streak);
  } catch (error) {
    console.error("health check failed", error);
    problems.push("database_unavailable");
  }

  const ageSeconds = lastIngestTs > 0 ? Math.max(0, nowTs - lastIngestTs) : null;
  // 对外只报第一个问题（error 字段），problems 里保留完整列表；采集链路本身已经坏了，
  // 就不再叠加采集端 / 目录类问题，避免噪音盖住根因。
  const firstProblem = (name) => {
    if (!problems.length) problems.push(name);
  };
  if (!lastIngestTs) firstProblem("ingest_missing");
  else if (ageSeconds > INGEST_STALE_SECONDS) firstProblem("ingest_stale");

  // 采集端全挂时 watchsite 仍会推送空事件 + error 状态并刷新 last_ingest_at。
  // 至少一个来源要在最近 90 分钟内检查成功，过期的成功记录不能掩盖当前故障。
  const checkedTsOf = (item) => {
    const ts = Number(item.lastCheckedTs);
    return Number.isSafeInteger(ts) && ts > 0 && ts <= nowTs + 300 ? ts : 0;
  };
  const newestSourceTs = Math.max(0, ...statuses.map(checkedTsOf));
  if (!statuses.length) firstProblem("sources_missing");
  else if (!newestSourceTs) firstProblem("sources_never_checked");
  else if (statuses.every((item) => item.status === "error")) firstProblem("sources_all_error");
  else if (nowTs - newestSourceTs > SOURCE_STALE_SECONDS) firstProblem("sources_stale");
  else if (!statuses.some((item) => item.status === "ok" && nowTs - checkedTsOf(item) <= SOURCE_STALE_SECONDS)) {
    firstProblem("sources_degraded");
  }
  const sourcesReport = statuses.map((item) => {
    const itemCheckedTs = checkedTsOf(item);
    return {
      source: item.source,
      status: item.status,
      lastCheckedAt: itemCheckedTs > 0 ? isoSeconds(itemCheckedTs) : null,
      lastCheckedTs: itemCheckedTs,
      detail: item.detail,
    };
  });
  // 目录陈旧单独报：推送链路可能正常，但站点展示的模型目录已经是旧快照（P2-19）。
  if (catalogStale) firstProblem("catalog_stale");
  // 连续多次检查失败也要进健康检查，避免「上次成功还新鲜」掩盖目录接口已经挂掉（P2-19）。
  if (catalogFailStreak >= 3) firstProblem("catalog_failing");
  if (!tokenConfigured) problems.push("ingest_token_missing");

  return respond(
    JSON.stringify({
      ok: problems.length === 0,
      service: "deepseek-watch",
      time: new Date(now).toISOString(),
      // 推送端每次成功 ingest 都会写 meta.last_ingest_at（epoch 秒），这里转成 ISO 便于告警系统直接读取。
      lastIngestAt: lastIngestTs > 0 ? isoSeconds(lastIngestTs) : null,
      ageSeconds,
      eventCount,
      catalogCheckedAt,
      catalogAgeSeconds,
      catalogStale,
      catalogFailStreak,
      sources: sourcesReport,
      ...(problems.length ? { error: problems[0], problems } : {}),
    }),
    problems.length ? 503 : 200,
    { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  );
}

function methodNotAllowed(allow) {
  return plain("Method Not Allowed", 405, undefined, { allow });
}

// 限流分桶：ingest 用更严格的桶；健康检查、RSS 与普通页面各一个。
const RATE_KINDS = { "/internal/ingest": "ingest", "/healthz": "health" };
const rateLimitKind = (path) =>
  RATE_KINDS[path] || (path.startsWith("/feed") ? "feed" : "page");

// 精确路径 -> 处理函数；参数统一成同一个 route 上下文。
const EXACT_ROUTES = new Map([
  ["/healthz", ({ env }) => health(env)],
  ["/", ({ request, env, url }) => home(request, env, url)],
  ["/about", ({ request, env }) => aboutPage(request, env)],
  ["/subscribe", ({ request, env }) => html(renderSubscribe({ siteUrl: siteUrl(request, env) }))],
  ["/status", ({ request, env }) => statusPage(request, env)],
  ["/feed.xml", ({ request, env, context }) => feed(request, env, context)],
  ["/robots.txt", ({ request, env }) => text(renderRobots(siteUrl(request, env)), "text/plain; charset=utf-8", 200, "public, max-age=3600")],
  ["/llms.txt", ({ request, env }) => llms(request, env)],
  ["/sitemap.xml", ({ request, env }) => sitemap(request, env)],
]);

// 带参数的路由：顺序即优先级，来源名先校验再进页面。
const PATTERN_ROUTES = [
  [/^\/feed\/([a-z-]+)\.xml$/, ({ request, env, context }, id) =>
    isSource(id) ? feed(request, env, context, id) : notFound(request, env)],
  [/^\/source\/([a-z-]+)$/, ({ request, env, url }, id) =>
    isSource(id) ? sourcePage(request, env, url, id) : notFound(request, env)],
  [/^\/e\/([a-z0-9-]+)\/changes$/, ({ request, env, url }, slug) => changesPage(request, env, url, slug)],
  [/^\/e\/([a-z0-9-]+)$/, ({ request, env, url }, slug) => detailPage(request, env, url, slug)],
];

// ---- 边缘缓存 --------------------------------------------------------------
// 把渲染好的 HTML 页面在 Cloudflare 边缘缓存一小段时间，避免每个访客都触发一次
// D1 查询 + 页面拼装（实测首页 TTFB 里约 0.3 秒花在这里）。只缓存 GET 的 200 HTML
// 页面：接口 / 推送 / RSS / sitemap / 健康检查 / 错误页都不进缓存。数据每 5 分钟才更新
// 一次，缓存 2 分钟不影响新鲜度。设置 EDGE_CACHE_SECONDS=0 可整体关闭。
const EDGE_CACHE_TTL = 120;

function edgeCacheTtl(env) {
  const raw = env && env.EDGE_CACHE_SECONDS;
  if (raw !== undefined && raw !== null && String(raw).trim() !== "") {
    const n = Number.parseInt(String(raw), 10);
    if (Number.isFinite(n) && n >= 0) return n;
  }
  return EDGE_CACHE_TTL;
}

// 本地单测（Node，没有 caches 全局）返回 null，等价于不缓存，行为与改动前一致。
function edgeCacheStore() {
  try {
    return typeof caches !== "undefined" && caches && caches.default ? caches.default : null;
  } catch {
    return null;
  }
}

function isCacheablePage(response) {
  return (
    Boolean(response) &&
    response.status === 200 &&
    !response.headers.has("set-cookie") &&
    String(response.headers.get("content-type") || "").toLowerCase().startsWith("text/html")
  );
}

// 给"存进边缘缓存"的那份响应加 s-maxage（只管边缘存活时间），浏览器端仍是 max-age=60。
function withEdgeTtl(response, ttl) {
  const headers = new Headers(response.headers);
  headers.set(
    "cache-control",
    `public, max-age=${PAGE_CACHE_MAX_AGE}, s-maxage=${ttl}, stale-while-revalidate=${PAGE_CACHE_STALE}`,
  );
  return new Response(response.body, { status: response.status, headers });
}

export async function onRequest(context) {
  const { request, env } = context;
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, "") || "/";
  const method = request.method.toUpperCase();

  try {
    // 先做应用层限流，恶意请求不进入 D1；ingest 单独用更严格的桶。
    const limit = rateLimit(request, rateLimitKind(path));
    if (limit.limited) {
      return plain("Too Many Requests", 429, limit.retryAfter);
    }

    if (path === "/internal/ingest") {
      if (method !== "POST") return methodNotAllowed("POST");
      return secure(await handleIngest(request, env));
    }
    if (method !== "GET" && method !== "HEAD") return methodNotAllowed("GET, HEAD");

    // 边缘缓存只对 GET 生效；命中直接返回，省掉本轮 D1 查询与渲染。
    const ttl = method === "GET" ? edgeCacheTtl(env) : 0;
    const cache = ttl > 0 ? edgeCacheStore() : null;
    if (cache) {
      const hit = await cache.match(request);
      if (hit) return hit;
    }

    const route = { request, env, url, context };
    let response = null;
    const exact = EXACT_ROUTES.get(path);
    if (exact) {
      response = await exact(route);
    } else {
      for (const [pattern, handler] of PATTERN_ROUTES) {
        const match = path.match(pattern);
        if (match) {
          response = await handler(route, match[1]);
          break;
        }
      }
      if (!response) response = await notFound(request, env);
    }

    // 只把"干净的 200 HTML 页面"存进边缘缓存；失败 / 无 waitUntil 时跳过，不影响正常返回。
    if (
      cache &&
      isCacheablePage(response) &&
      context &&
      typeof context.waitUntil === "function"
    ) {
      context.waitUntil(cache.put(request, withEdgeTtl(response.clone(), ttl)).catch(() => {}));
    }
    return response;
  } catch (error) {
    console.error("request failed", error);
    return servicePaused(request, env, path);
  }
}

// 兜底 503：任何未捕获异常都落到这里。错误页不需要状态数据（layout 已不接收 statuses，
// 避免故障时再打两次 D1），也不能返回 200 或被公开缓存。
function servicePaused(request, env, path) {
  return html(
    layout({
      title: "暂时不可用",
      description: "站点暂时不可用。",
      path,
      body: `<main class="not-found"><p class="eyebrow">503 / SERVICE PAUSED</p><h1>这条观测线<br>暂时安静。</h1><p>后端没有正常响应。请稍后再试。</p><a class="button-primary" href="/">重新连接</a></main>`,
      activeNav: "",
      siteUrl: siteUrl(request, env),
      noIndex: true,
    }),
    503,
  );
}

async function notFound(request, env) {
  return html(renderNotFound({ siteUrl: siteUrl(request, env) }), 404);
}
