// 黄金基线测试共用的确定性假数据与假 D1。
//
// 约束：
// - 所有时间都从 FIXED_NOW 推导，禁止使用真实当前时间、随机数或进程环境；
// - 事件 id / slug / 时间戳全部写死，风格与线上事件保持一致；
// - 覆盖 0/1/2/3 四个级别、6 个来源、有/无变化明细、ok/warn/error/unknown 状态；
// - 假 D1 只实现站点会发出的那些查询，行为必须和 db.js 的列裁剪保持一致
//   （列表查询不带 payload_json，详情查询才带）。

import { SOURCE_ORDER, levelLabel } from "../src/constants.js";

export const SITE = "https://deepseek-watch.pages.dev";
// 2026-11-20 12:00 北京时间（UTC+8），固定为所有相对时间的基准。
export const FIXED_NOW = Date.parse("2026-11-20T12:00:00+08:00");
export const FIXED_NOW_SEC = Math.floor(FIXED_NOW / 1000);

// 夹具独立计算北京时间日期键，不从 render.js（待重写模块）导入 dayKey。
const DAY_FORMATTER = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

function beijingDayKey(ts) {
  const values = Object.fromEntries(
    DAY_FORMATTER.formatToParts(new Date(Number(ts) * 1000)).map((part) => [part.type, part.value]),
  );
  return `${values.year}-${values.month}-${values.day}`;
}

const ago = (seconds) => FIXED_NOW_SEC - seconds;
const iso = (ts) => new Date(Number(ts) * 1000).toISOString();
const bytes = (value) => new TextEncoder().encode(String(value ?? "")).length;
const jsonOrNull = (value) => (value === undefined || value === null ? null : JSON.stringify(value));

const PRICING_URL = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/";
const PRICING_DIFF = "-输出价：13.5 元 / 百万 tokens\n+输出价：15 元 / 百万 tokens";
const INTERNAL_TITLE = "本次为内部调整，未发现界面变化";

// 8 条事件覆盖：4 个级别、6 个来源、有/无 event_changes、ok/partial/unknown/internal 质量。
export const EVENTS = [
  {
    id: "golden:docs:pricing",
    slug: "golden-docs-pricing",
    source: "docs",
    kind: "docwatch",
    level: 3,
    quality: "ok",
    title: "价格调整：输出价 13.5 → 15 元 / 百万 tokens",
    summary: "输出价从 13.5 元上调到 15 元 / 百万 tokens。",
    impact: "按量调用成本上升约 11%。",
    action: "检查预算与调用量，必要时调整模型选择。",
    signalCount: 2,
    changedTs: ago(2 * 3600),
    detectedTs: ago(2 * 3600 - 90),
    pageUrl: PRICING_URL,
    archiveUrl: "https://archive.example.com/golden-docs-pricing",
    evidence: ["输出价：13.5 元 / 百万 tokens", "输出价：15 元 / 百万 tokens"],
    payload: {
      quality: "ok",
      what_changed: "官方价格页的输出价从 13.5 元 / 百万 tokens 调整为 15 元 / 百万 tokens。",
      analysis: {
        tldr_points: ["输出价由 13.5 元上调至 15 元", "输入价与缓存价保持不变"],
        sections: [
          {
            title: "价格变化",
            paragraphs: [
              "价格页显示输出价从 13.5 元 / 百万 tokens 调整为 15 元 / 百万 tokens。",
            ],
          },
        ],
        overview: "本次只调整输出价格，输入与缓存价格未变。",
      },
      changes: [
        { page: "价格页", bullets: ["输出价 13.5 → 15"], has_diff: true, diff_bytes: bytes(PRICING_DIFF) },
        { page: "价格页", bullets: ["输入价保持不变"] },
      ],
      level_decision: {
        final: 3,
        source: "rule",
        rule: 3,
        reason: "涉及价格调整，按规则判为 3 级。",
      },
    },
    changes: [
      {
        idx: 0,
        page: PRICING_URL,
        level: 3,
        is_asset: 0,
        is_error: 0,
        noise: 0,
        has_diff: 1,
        diff_bytes: bytes(PRICING_DIFF),
        bullets_json: JSON.stringify(["输出价 13.5 → 15"]),
        diff: PRICING_DIFF,
        note: "",
      },
      {
        idx: 1,
        page: PRICING_URL,
        level: 3,
        is_asset: 0,
        is_error: 0,
        noise: 0,
        has_diff: 0,
        diff_bytes: 0,
        bullets_json: JSON.stringify(["输入价保持不变"]),
        diff: "",
        note: "",
      },
    ],
    searchText: "价格 输出价 15 元 百万 tokens",
  },
  {
    id: "golden:chat:attachment",
    slug: "golden-chat-attachment",
    source: "chat",
    kind: "page_change",
    level: 2,
    quality: "ok",
    title: "Chat 输入框新增附件入口",
    summary: "输入框右侧出现附件按钮，支持上传图片与文档。",
    impact: "网页端可以更直接地上传文件。",
    action: "打开 Chat 页面确认入口是否可用。",
    signalCount: 1,
    changedTs: ago(5 * 3600),
    detectedTs: ago(5 * 3600 - 60),
    pageUrl: "https://chat.deepseek.com/",
    archiveUrl: "",
    evidence: ["附件按钮"],
    payload: {
      quality: "ok",
      what_changed: "Chat 输入框右侧新增附件按钮，点击后可以选择图片或文档。",
      changes: [{ page: "Chat 页面", bullets: ["新增附件按钮"], has_diff: false }],
    },
    changes: [
      {
        idx: 0,
        page: "Chat 页面",
        level: 2,
        is_asset: 0,
        is_error: 0,
        noise: 0,
        has_diff: 0,
        diff_bytes: 0,
        bullets_json: JSON.stringify(["新增附件按钮"]),
        diff: "",
        note: "",
      },
    ],
    searchText: "Chat 附件 上传",
  },
  {
    id: "golden:platform:banner",
    slug: "golden-platform-banner",
    source: "platform",
    kind: "platform_banner",
    level: 1,
    quality: "partial",
    title: "Platform 控制台公告文案更新",
    summary: "控制台顶部公告的措辞有调整。",
    impact: "不影响接口调用。",
    action: "无需操作。",
    signalCount: 1,
    changedTs: ago(26 * 3600),
    detectedTs: ago(26 * 3600 - 120),
    pageUrl: "https://platform.deepseek.com/",
    archiveUrl: "",
    evidence: [],
    payload: {
      quality: "partial",
      what_changed: "控制台顶部公告文案从「服务正常」改为「服务运行正常」。",
    },
    changes: [],
    searchText: "Platform 公告 文案",
  },
  {
    id: "golden:harness:commit",
    slug: "golden-harness-commit",
    source: "harness",
    kind: "dsh_commit",
    level: 1,
    quality: "ok",
    title: "DSH 仓库有新的提交",
    summary: "检测到 DSH 仓库有提交更新（按口径不报具体数量）。",
    impact: "可能包含尚未发版的改动。",
    action: "等待下一次发版说明。",
    signalCount: 1,
    changedTs: ago(30 * 3600),
    detectedTs: ago(30 * 3600 - 60),
    pageUrl: "https://github.com/deepseek-ai/DeepSeek-Harness",
    archiveUrl: "",
    evidence: ["commit"],
    payload: {
      quality: "ok",
      what_changed: "DSH 仓库 master 分支有新的提交。",
    },
    changes: [],
    searchText: "DSH commit 提交",
  },
  {
    id: "golden:harness:release",
    slug: "golden-harness-release",
    source: "harness",
    kind: "dsh_release",
    level: 2,
    quality: "ok",
    title: "DSH v0.2.3-alpha.1 发布",
    summary: "官方更新日志共 2 条。",
    impact: "桌面客户端可以升级。",
    action: "从官方下载页面更新。",
    signalCount: 2,
    changedTs: ago(6 * 3600),
    detectedTs: ago(6 * 3600 - 60),
    pageUrl: "https://github.com/deepseek-ai/DeepSeek-Harness/releases/tag/v0.2.3-alpha.1",
    archiveUrl: "",
    evidence: ["新增功能 A", "修复问题 B"],
    payload: {
      quality: "ok",
      version: "0.2.3-alpha.1",
      release_note: {
        blocks: [
          { type: "heading", text: "新增功能" },
          { type: "bullet", text: "新增功能 A" },
          { type: "bullet", text: "修复问题 B" },
        ],
      },
      desktop_channels: ["win-x64", "mac-arm64:15"],
      desktop_release_dates: { "win-x64": "2026-11-19", "mac-arm64:15": "2026-11-19" },
      desktop_files: {
        "win-x64": { url: "https://download.deepseek.com/harness/win-x64.exe", size: 12_345_678 },
        "mac-arm64:15": { url: "https://download.deepseek.com/harness/mac-arm64.dmg", size: 9_876_543 },
      },
    },
    changes: [],
    searchText: "DSH 发版 0.2.3 新增功能 修复问题",
  },
  {
    id: "golden:app:android",
    slug: "golden-app-android",
    source: "app",
    kind: "app_release",
    level: 1,
    quality: "ok",
    title: "DeepSeek App Android v2.1.0 发布",
    summary: "安卓端发布 2.1.0 版本。",
    impact: "建议在应用商店更新。",
    action: "打开应用宝更新。",
    signalCount: 1,
    changedTs: ago(3 * 86400),
    detectedTs: ago(3 * 86400 - 60),
    pageUrl: "https://sj.qq.com/appdetail/com.deepseek.app",
    archiveUrl: "",
    evidence: [],
    payload: {
      quality: "ok",
      platform: "android",
      version: "2.1.0",
      released_at: "2026-11-17",
      sources: [
        {
          label: "应用宝",
          version: "2.1.0",
          url: "https://sj.qq.com/appdetail/com.deepseek.app",
        },
      ],
      notes: ["修复若干问题", "优化启动速度"],
    },
    changes: [],
    searchText: "App 安卓 2.1.0",
  },
  {
    id: "golden:fingerprint:catalog",
    slug: "golden-fingerprint-catalog",
    source: "fingerprint",
    kind: "catalog",
    level: 2,
    quality: "ok",
    title: "模型目录新增 deepseek-v4-pro",
    summary: "官方 /models 新增 deepseek-v4-pro。",
    impact: "可能有新的模型可用。",
    action: "查看模型目录与价格页。",
    signalCount: 1,
    changedTs: ago(4 * 86400),
    detectedTs: ago(4 * 86400 - 60),
    pageUrl: "https://api.deepseek.com/models",
    archiveUrl: "",
    evidence: ["deepseek-v4-pro"],
    payload: {
      quality: "ok",
      what_changed: "官方 /models 返回的模型列表新增 deepseek-v4-pro。",
      changes: [{ page: "模型目录", bullets: ["新增 deepseek-v4-pro"] }],
    },
    changes: [
      {
        idx: 0,
        page: "模型目录",
        level: 2,
        is_asset: 0,
        is_error: 0,
        noise: 0,
        has_diff: 0,
        diff_bytes: 0,
        bullets_json: JSON.stringify(["新增 deepseek-v4-pro"]),
        diff: "",
        note: "",
      },
    ],
    searchText: "模型目录 deepseek-v4-pro",
  },
  {
    id: "golden:docs:build",
    slug: "golden-docs-build",
    source: "docs",
    kind: "page_change",
    level: 0,
    quality: "unknown",
    title: "构建产物哈希更新",
    summary: "仅有构建产物哈希变化，未提取到用户可见文案。",
    impact: "通常可以忽略。",
    action: "无需操作。",
    signalCount: 1,
    changedTs: ago(10 * 3600),
    detectedTs: ago(10 * 3600 - 60),
    pageUrl: "https://www.deepseek.com/",
    archiveUrl: "",
    evidence: [],
    payload: {
      quality: "unknown",
      what_changed: "页面构建产物哈希变化，未发现用户可见文案。",
    },
    changes: [],
    searchText: "构建产物 哈希",
  },
  {
    id: "golden:docs:internal",
    slug: "golden-docs-internal",
    source: "docs",
    kind: "html",
    level: 0,
    quality: "internal",
    title: INTERNAL_TITLE,
    summary: "",
    impact: "",
    action: "",
    signalCount: 1,
    changedTs: ago(8 * 3600),
    detectedTs: ago(8 * 3600 - 60),
    pageUrl: "https://www.deepseek.com/",
    archiveUrl: "",
    evidence: [],
    payload: {
      quality: "internal",
      frontend: {
        totals: { manifest: 12, added: 1, removed: 0, changed: 1 },
        main_js: { old_size: 1000, new_size: 1001 },
        main_css: { old_size: 500, new_size: 500 },
        changed_files: [{ name: "main.js" }],
        file_diffs: [],
      },
    },
    changes: [],
    searchText: "内部调整 main.js",
  },
];

const EVENTS_BY_ID = new Map(EVENTS.map((event) => [event.id, event]));

// 与 db.js 的 DISPLAY_LEVEL_SQL 保持一致：数据库读出的 level 是展示级别，
// 页面、RSS 和筛选都以它为准。
function displayLevelOf(event) {
  const quality = String(event.quality ?? "");
  const title = String(event.title ?? "");
  const summary = String(event.summary ?? "");
  const action = String(event.action ?? "");
  if (quality === "ok") return Number(event.level) || 0;
  if (quality === "internal") return 1;
  if (action.includes("历史版本补录")) return 1;
  if (title === INTERNAL_TITLE || title.startsWith("未捕获到用户可见变化")) return 1;
  if (title.includes("前端版本更新") && (quality === "" || quality === "unknown")) return 1;
  if (title.includes("图片预览与图表显示相关部分有调整")) return 2;
  if (title.includes("界面变化无法确认")) return 2;
  if ((quality === "" || quality === "unknown") && summary.includes("语言包未核对")) return 2;
  return Number(event.level) || 0;
}

function listRow(event) {
  const frontend = event.payload?.frontend && typeof event.payload.frontend === "object"
    ? event.payload.frontend
    : {};
  return {
    id: event.id,
    slug: event.slug,
    source: event.source,
    kind: event.kind,
    level: displayLevelOf(event),
    level_label: event.levelLabel || levelLabel(displayLevelOf(event)),
    quality: event.quality,
    title: event.title,
    summary: event.summary,
    impact: event.impact,
    action: event.action,
    signal_count: event.signalCount,
    changed_ts: event.changedTs,
    detected_ts: event.detectedTs,
    page_url: event.pageUrl,
    archive_url: event.archiveUrl,
    updated_ts: event.changedTs,
    recheck_state: event.recheckState ?? null,
    recheck_verdict: event.recheckVerdict ?? null,
    frontend_totals_json: jsonOrNull(frontend.totals),
    frontend_main_js_json: jsonOrNull(frontend.main_js),
    frontend_main_css_json: jsonOrNull(frontend.main_css),
  };
}

// 判断 SQL 的 SELECT 子句是否真的选了某个原始列。
// LIST_COLUMNS 里也有 `json_extract(payload_json, ...)`，不能简单用子串判断。
function selectsRawColumn(sql, column) {
  const end = sql.indexOf("FROM events");
  const select = end === -1 ? sql : sql.slice(0, end);
  const withoutExtracts = select.replace(/json_extract\(\s*[a-z_]+?\s*,[^)]*\)/gi, "");
  return new RegExp(`\\b${column}\\b`, "i").test(withoutExtracts);
}

function rowFor(event, sql) {
  const row = listRow(event);
  if (selectsRawColumn(sql, "evidence_json")) row.evidence_json = JSON.stringify(event.evidence || []);
  if (selectsRawColumn(sql, "payload_json")) row.payload_json = JSON.stringify(event.payload || {});
  if (selectsRawColumn(sql, "search_text")) row.search_text = event.searchText || "";
  return row;
}

export const STATUSES = [
  {
    source: "docs",
    label: "官方文档",
    last_checked_ts: ago(120),
    last_success_ts: ago(120),
    last_event_ts: ago(2 * 3600),
    status: "ok",
    detail: "",
    updated_ts: ago(120),
  },
  {
    source: "chat",
    label: "Chat 网页",
    last_checked_ts: ago(180),
    last_success_ts: ago(5 * 3600),
    last_event_ts: ago(5 * 3600),
    status: "warn",
    detail: "请求超时，已连续 2 次，稍后重试",
    updated_ts: ago(180),
  },
  {
    source: "platform",
    label: "Platform 控制台",
    last_checked_ts: ago(240),
    last_success_ts: ago(26 * 3600),
    last_event_ts: ago(26 * 3600),
    status: "error",
    detail: "返回 403，未能抓取页面",
    updated_ts: ago(240),
  },
  {
    source: "harness",
    label: "Harness",
    last_checked_ts: 0,
    last_success_ts: 0,
    last_event_ts: ago(30 * 3600),
    status: "unknown",
    detail: "",
    updated_ts: 0,
  },
  {
    source: "app",
    label: "手机 App",
    last_checked_ts: ago(300),
    last_success_ts: ago(300),
    last_event_ts: ago(3 * 86400),
    status: "ok",
    detail: "",
    updated_ts: ago(300),
  },
  {
    source: "fingerprint",
    label: "模型指纹",
    last_checked_ts: ago(600),
    last_success_ts: ago(600),
    last_event_ts: ago(4 * 86400),
    status: "ok",
    detail: "",
    updated_ts: ago(600),
  },
];

function historyEntries(pattern, startAgo = 300, step = 300) {
  return pattern.map((status, index) => ({
    status,
    checked_ts: ago(startAgo + index * step),
    detail: status === "error" ? "抓取失败" : status === "warn" ? "延迟" : "",
  }));
}

const OK14 = Array(14).fill("ok");

export const STATUS_HISTORY = {
  docs: historyEntries(OK14),
  chat: historyEntries(Array.from({ length: 14 }, (_, index) => (index % 4 === 0 ? "warn" : "ok"))),
  platform: historyEntries(["error", "error", "error", "warn", ...Array(10).fill("ok")]),
  harness: historyEntries(Array(14).fill("unknown")),
  app: historyEntries(Array(14).fill("ok")),
  fingerprint: historyEntries(Array(13).fill("ok").concat("warn")),
};

export const SOURCE_COUNTS = SOURCE_ORDER.reduce((counts, source) => {
  counts[source] = EVENTS.filter((event) => event.source === source).length;
  return counts;
}, {});

export const QUALITY_COUNTS = EVENTS.reduce((counts, event) => {
  const quality = String(event.quality || "unknown");
  counts[quality] = (counts[quality] || 0) + 1;
  return counts;
}, {});

const MODELS_SNAPSHOT = {
  checked_at: iso(ago(3600)),
  catalog_available: true,
  models: [
    {
      id: "deepseek-flash",
      version: "DeepSeek-V4.1-Flash-1017",
      fingerprint: "bc19ba97",
      fingerprint_checked_at: iso(ago(3600)),
      first_seen: iso(ago(30 * 86400)),
      in_catalog: true,
    },
    {
      id: "deepseek-v4-pro",
      version: "DeepSeek-V4.1-Pro-1105",
      fingerprint: "a1b2c3d4",
      fingerprint_checked_at: iso(ago(3600)),
      first_seen: iso(ago(2 * 86400)),
      in_catalog: true,
    },
  ],
  last_change: { at: iso(ago(2 * 86400)), added: ["deepseek-v4-pro"], removed: [] },
  catalog_fail_streak: 0,
  catalog_incomplete_streak: 0,
};

export const META = {
  last_ingest_at: String(ago(120)),
  last_push_ts: iso(ago(120)),
  event_count: String(EVENTS.length),
  new_event_count: "3",
  pushed_count: "3",
  rejected_count: "1",
  dead_letter_count: "0",
  backlog_count: "2",
  source_counts: JSON.stringify(SOURCE_COUNTS),
  collection_errors: JSON.stringify([
    { source: "webwatch", detail: "页面结构可能大改，本次正文抽取失败" },
  ]),
  quality_counts: JSON.stringify(QUALITY_COUNTS),
  models_snapshot: JSON.stringify(MODELS_SNAPSHOT),
};

const RSS_PATTERN = [13, 9, 15, 7, 11, 6, 10];

export const RSS_DAILY = [];
for (let index = 0; index < 7; index += 1) {
  const day = beijingDayKey(ago(index * 86400));
  RSS_DAILY.push({ day, source: "all", requests: RSS_PATTERN[index] });
  SOURCE_ORDER.forEach((source, sourceIndex) => {
    RSS_DAILY.push({ day, source, requests: 1 + index + sourceIndex });
  });
}

// /internal/ingest 的固定请求体：只做形状与返回值基线，不接触任何真实 D1。
export const INGEST_BODY = {
  events: [
    {
      id: "golden:ingest:fixed",
      slug: "golden-ingest-fixed",
      source: "docs",
      kind: "page_change",
      level: 2,
      title: "固定测试事件：文档页新增一行说明",
      summary: "这是一条只用于黄金基线测试的固定事件。",
      impact: "仅用于验证入库响应。",
      action: "无需操作。",
      signal_count: 1,
      changed_ts: ago(600),
      detected_ts: ago(590),
      page_url: "https://api-docs.deepseek.com/zh-cn/",
      archive_url: "",
      evidence: ["固定证据"],
      payload: { quality: "ok", what_changed: "固定测试正文。" },
    },
  ],
  statuses: [
    {
      source: "docs",
      label: "官方文档",
      last_checked_ts: ago(120),
      last_success_ts: ago(120),
      last_event_ts: ago(600),
      status: "ok",
      detail: "",
      updated_ts: ago(120),
    },
  ],
  meta: {
    last_push_ts: iso(ago(120)),
    event_count: EVENTS.length,
    source_counts: SOURCE_COUNTS,
    quality_counts: QUALITY_COUNTS,
    models_snapshot: MODELS_SNAPSHOT,
  },
};

function parseListFilters(sql, args) {
  const start = sql.indexOf("FROM events");
  const orderAt = sql.indexOf("ORDER BY");
  const where = sql.slice(start, orderAt === -1 ? sql.length : orderAt);
  let index = 0;
  const filters = { source: "", level: null, minLevel: null, q: "" };
  if (where.includes("source = ?")) filters.source = String(args[index++] ?? "");
  if (/END\) = \?/.test(where)) filters.level = Number(args[index++]);
  if (/END\) >= \?/.test(where)) filters.minLevel = Number(args[index++]);
  if (where.includes("instr(lower(search_text)")) filters.q = String(args[index++] ?? "");
  return { filters, rest: args.slice(index) };
}

function filterEvents(filters) {
  return EVENTS.filter((event) => {
    if (filters.source && event.source !== filters.source) return false;
    const level = displayLevelOf(event);
    if (filters.level !== null && level !== filters.level) return false;
    if (filters.minLevel !== null && level < filters.minLevel) return false;
    if (filters.q && !String(event.searchText || "").toLowerCase().includes(filters.q.toLowerCase())) {
      return false;
    }
    return true;
  });
}

// 按 SQL 的 ORDER BY 方向排序；同秒时按 id 同向排序（SQL 是 changed_ts DESC, id DESC）。
function orderDirection(sql) {
  const match = sql.match(/ORDER BY\s+changed_ts\s+(ASC|DESC)/i);
  return match && match[1].toUpperCase() === "ASC" ? "asc" : "desc";
}

function sortEvents(events, direction = "desc") {
  const ascending = direction === "asc";
  return events.slice().sort((left, right) => {
    if (left.changedTs !== right.changedTs) {
      return ascending ? left.changedTs - right.changedTs : right.changedTs - left.changedTs;
    }
    if (left.id === right.id) return 0;
    if (ascending) return left.id < right.id ? -1 : 1;
    return left.id < right.id ? 1 : -1;
  });
}

function countBetween(startTs, endTs) {
  return EVENTS.filter((event) => event.changedTs >= startTs && event.changedTs < endTs).length;
}

function eventDaily(sinceTs) {
  const counts = new Map();
  for (const event of EVENTS) {
    if (event.changedTs < sinceTs) continue;
    const day = beijingDayKey(event.changedTs);
    counts.set(day, (counts.get(day) || 0) + 1);
  }
  return [...counts.entries()]
    .sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0))
    .map(([day, count]) => ({ day, count }));
}

function adjacentEvent(sql, args) {
  const [changedTs, id] = args;
  const previous = /\(changed_ts,\s*id\)\s*<\s*\(\?,\s*\?\)/i.test(sql);
  const candidates = EVENTS.filter((event) => (
    previous
      ? event.changedTs < changedTs || (event.changedTs === changedTs && event.id < id)
      : event.changedTs > changedTs || (event.changedTs === changedTs && event.id > id)
  ));
  const [first] = sortEvents(candidates, orderDirection(sql));
  return first ? { slug: first.slug, title: first.title } : null;
}

function firstResult(sql, args) {
  if (/FROM meta/i.test(sql)) {
    const key = String(args[0] ?? "");
    if (Object.prototype.hasOwnProperty.call(META, key)) {
      return { value: META[key], updated_ts: 1 };
    }
    return null;
  }
  if (/COUNT\(\*\) AS total FROM events/i.test(sql)) {
    if (/changed_ts >= \? AND changed_ts < \?/i.test(sql)) {
      return { total: countBetween(Number(args[0]), Number(args[1])) };
    }
    const { filters } = parseListFilters(sql, args);
    return { total: filterEvents(filters).length };
  }
  if (/FROM events WHERE slug = \?/i.test(sql)) {
    const event = EVENTS.find((item) => item.slug === String(args[0] ?? ""));
    if (!event) return null;
    return rowFor(event, sql);
  }
  if (/\(changed_ts,\s*id\)\s*(?:<|>)\s*\(\?,\s*\?\)/i.test(sql)) {
    return adjacentEvent(sql, args);
  }
  return null;
}

function allResult(sql, args) {
  if (/FROM event_changes/i.test(sql)) {
    const event = EVENTS_BY_ID.get(String(args[0] ?? ""));
    const select = sql.slice(0, sql.search(/FROM event_changes/i));
    const wantsDiff = /(?<![_a-z])diff(?![_a-z])/i.test(select);
    return {
      results: (event?.changes || [])
        .slice()
        .sort((left, right) => left.idx - right.idx)
        .map((row) => (wantsDiff ? row : { ...row, diff: undefined })),
    };
  }
  if (/FROM source_status/i.test(sql)) {
    return { results: STATUSES };
  }
  if (/FROM status_history/i.test(sql)) {
    const entries = STATUS_HISTORY[String(args[0] ?? "")] || [];
    return { results: entries.slice(0, Number(args[1]) || 30) };
  }
  if (/FROM meta/i.test(sql) && /key IN/i.test(sql)) {
    return {
      results: args
        .map((key) => String(key))
        .filter((key) => Object.prototype.hasOwnProperty.call(META, key))
        .map((key) => ({ key, value: META[key], updated_ts: 1 })),
    };
  }
  if (/GROUP BY quality/i.test(sql)) {
    return {
      results: Object.entries(QUALITY_COUNTS).map(([quality, count]) => ({ quality, count })),
    };
  }
  if (/GROUP BY source/i.test(sql)) {
    return {
      results: Object.entries(SOURCE_COUNTS).map(([source, count]) => ({ source, count })),
    };
  }
  if (/strftime\(/i.test(sql)) {
    return { results: eventDaily(Number(args[0]) || 0) };
  }
  if (/SELECT slug, changed_ts FROM events/i.test(sql)) {
    const limit = Number(args[0]) || 5000;
    return {
      results: sortEvents(EVENTS, orderDirection(sql))
        .slice(0, limit)
        .map((event) => ({ slug: event.slug, changed_ts: event.changedTs })),
    };
  }
  if (/FROM events WHERE slug IN/i.test(sql)) {
    const slugs = new Set(args.map((slug) => String(slug)));
    return {
      results: EVENTS
        .filter((event) => slugs.has(event.slug))
        .map((event) => ({ id: event.id, slug: event.slug })),
    };
  }
  if (/FROM rss_daily/i.test(sql)) {
    const [firstDay, lastDay] = args;
    // 与 db.js 的 `ORDER BY day DESC, source ASC` 一致。
    const ordered = RSS_DAILY.slice().sort((left, right) => {
      if (left.day !== right.day) return left.day < right.day ? 1 : -1;
      if (left.source === right.source) return 0;
      return left.source < right.source ? -1 : 1;
    });
    return { results: ordered.filter(({ day }) => day >= firstDay && day <= lastDay) };
  }
  if (/FROM events/i.test(sql)) {
    const { filters, rest } = parseListFilters(sql, args);
    const limit = Number(rest[0]) || 20;
    const offset = Number(rest[1]) || 0;
    const rowForEvent = (event) => rowFor(event, sql);
    return {
      results: sortEvents(filterEvents(filters), orderDirection(sql))
        .slice(offset, offset + limit)
        .map(rowForEvent),
    };
  }
  return { results: [] };
}

function statement(sql, args) {
  return {
    first: async () => firstResult(sql, args),
    all: async () => allResult(sql, args),
    run: async () => ({ success: true }),
  };
}

// 最小假 D1：prepare/bind/first/all/run/batch 足够覆盖 src/app.js 的全部读路径
// 与 /internal/ingest 的写入调用。batch 不执行 SQL，只返回成功。
export function createFixtureDb() {
  const queries = [];
  return {
    queries,
    prepare(sql) {
      queries.push(sql);
      const bound = (args = []) => statement(sql, args);
      return { ...bound([]), bind: (...args) => bound(args) };
    },
    async batch(statements) {
      return statements.map(() => ({ success: true }));
    },
  };
}
