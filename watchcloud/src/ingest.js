import { decodeUtf8, readBytesLimited } from "./body.js";
import { isSource, levelLabel, SOURCE_ORDER } from "./constants.js";
import { getSlugOwners } from "./db.js";
import { normalizeHttpUrl, safeHttpUrl } from "./url.js";

const MAX_EVENTS = 100;
const MAX_STATUSES = 20;
const MAX_BODY_BYTES = 4_000_000;
const MAX_EVIDENCE = 20;
const MAX_EVIDENCE_CHARS = 1000;
// 详情页「元数据对照表」（payload.meta）：行数 / 列宽与契约第 1 节一致。
const MAX_META_ROWS = 12;
const MAX_META_LABEL_CHARS = 24;
const MAX_META_VALUE_CHARS = 120;
const MAX_PAYLOAD_CHARS = 60_000;
const MAX_BATCH_STATEMENTS = 50;
// 单次请求的总 statement 上限：100 条事件 × 每组变化 1 条 INSERT 时，
// 最坏会到 4000+ 条，超过 D1/Worker 的查询数限制。这里在入口统一限流，
// 推送端会按同一个预算提前分块。
const MAX_TOTAL_STATEMENTS = 500;
const MAX_SLUG_ATTEMPTS = 20;
// 变化明细：单条 diff 上限 20,000 字符（D1 单语句 100KB 的安全余量），
// 每个事件最多 100 组（与采集端上限对齐，保证「完整对比」不被截断）。
const MAX_CHANGE_GROUPS = 100;
const MAX_DIFF_CHARS = 20_000;
const MAX_CHANGE_BULLETS = 8;
const MAX_CHANGE_BULLET_CHARS = 500;
const MAX_CHANGE_NOTE_CHARS = 1000;
// 质量闸门状态（webwatch/quality.py 写入 payload.quality）。白名单外一律 unknown，
// 保证旧事件、非前端来源和异常值都能正常入库，不因新字段被拒。
const QUALITY_VALUES = new Set([
  "ok",
  "internal",
  "partial",
  "contradiction",
  "missing",
  "repaired",
]);
// 模型目录快照是整块 JSON 存入 meta；限制长度，避免异常 payload 长期占库。
const MAX_MODELS_SNAPSHOT_CHARS = 60_000;
const MAX_MODELS_IN_SNAPSHOT = 50;
// 推送端运维 meta（P2-52）：meta 表是 key/value TEXT，单条限制 8000 字符。
// 只接收白名单键；字段缺失或类型不对时跳过，不影响同批事件入库。
const MAX_PUSH_META_CHARS = 8000;
const MAX_PUSH_META_ERRORS = 40;
const MAX_PUSH_META_ERROR_CHARS = 1000;
const MAX_SIGNAL_COUNT = 100_000;
const UTF8 = new TextEncoder();

function charLength(value) {
  return Array.from(String(value ?? "")).length;
}

function text(value, limit) {
  const raw = String(value ?? "").trim();
  if (raw.length <= limit) return raw;
  const chars = Array.from(raw);
  return chars.length <= limit ? raw : chars.slice(0, limit).join("");
}

function checkedText(value, limit) {
  const raw = String(value ?? "").trim();
  if (raw.length <= limit) return raw;
  return charLength(raw) > limit ? null : raw;
}

// 字符串数组的通用清洗：去掉空串 → 只留前 limit 条 → 逐条按码点限长。
function pickStrings(value, limit, maxChars) {
  if (!Array.isArray(value)) return [];
  return value
    .filter((item) => typeof item === "string" && item.trim())
    .slice(0, limit)
    .map((item) => text(item, maxChars));
}

function int(value, fallback = 0) {
  const number = Number(value);
  return Number.isFinite(number) ? Math.trunc(number) : fallback;
}

function byteLength(value) {
  return UTF8.encode(String(value ?? "")).length;
}

// 单条 diff 截到 MAX_DIFF_CHARS 码点，末尾注明原文大小；截断备注本身也计入上限。
function truncateDiff(value, limit = MAX_DIFF_CHARS) {
  const raw = String(value ?? "").trim();
  if (!raw) return "";
  const chars = Array.from(raw);
  if (chars.length <= limit) return raw;
  const marker = `\n…（已截断，原文 ${(byteLength(raw) / 1024).toFixed(1)} KB）`;
  const keep = Math.max(1, limit - Array.from(marker).length);
  return chars.slice(0, keep).join("") + marker;
}

function safeEqual(a, b) {
  const left = String(a || "");
  const right = String(b || "");
  let mismatch = left.length === right.length ? 0 : 1;
  const length = Math.max(left.length, right.length);
  for (let index = 0; index < length; index += 1) {
    mismatch |= (left.charCodeAt(index) || 0) ^ (right.charCodeAt(index) || 0);
  }
  return mismatch === 0;
}

function authOk(request, env) {
  const configured = String(env.INGEST_TOKEN ?? "").trim();
  if (!configured) return false;
  const header = request.headers.get("authorization") || "";
  const match = header.trim().match(/^Bearer\s+(.+)$/i);
  if (!match) return false;
  const token = match[1].trim();
  return Boolean(token) && safeEqual(token, configured);
}

function shortHash(value) {
  let hash = 5381;
  const raw = String(value || "");
  for (let index = 0; index < raw.length; index += 1) {
    hash = ((hash * 33) ^ raw.charCodeAt(index)) >>> 0;
  }
  return hash.toString(36).slice(0, 8);
}

// 明细里的布尔标记只认真正的布尔 true 或数字 1。旧代码用 Boolean(raw.*)，
// 字符串 "false"/"0"/"no" 都会被当成 true，导致资源/错误/噪音标记反转（P3-05）。
function booleanFlag(value) {
  return value === true || value === 1;
}

function normalizeChange(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const bullets = pickStrings(raw.bullets, MAX_CHANGE_BULLETS, MAX_CHANGE_BULLET_CHARS);
  const diff = truncateDiff(raw.diff);
  return {
    idx: 0,
    page: text(raw.page, 500),
    level: Math.max(0, Math.min(3, int(raw.level, 0))),
    isAsset: booleanFlag(raw.is_asset),
    isError: booleanFlag(raw.is_error),
    noise: booleanFlag(raw.noise),
    // has_diff / diff_bytes 由服务端从 diff 推导，不信任推送端自报。
    hasDiff: diff ? 1 : 0,
    diffBytes: byteLength(diff),
    bulletsJson: JSON.stringify(bullets),
    diff,
    note: text(raw.note, MAX_CHANGE_NOTE_CHARS),
  };
}

// 返回 null = 本次推送没带明细（保留库里旧记录）；返回数组 = 以本次为准（先删后插）。
function normalizeChangesDetail(raw) {
  if (!Array.isArray(raw)) return null;
  const changes = [];
  for (const item of raw) {
    if (changes.length >= MAX_CHANGE_GROUPS) break;
    const change = normalizeChange(item);
    if (!change) continue;
    change.idx = changes.length;
    changes.push(change);
  }
  return changes;
}

// payload.meta 是详情页的「元数据对照表」：不是数组就删键；逐行只留 label 非空的对象行，
// label / before / after 按契约裁剪（before/after 一律转字符串，空串由页面显示「（无）」），
// 最多 12 行；清洗后没有可用行也删键，历史事件序列化结果因此完全不变。
// 只做一层浅拷贝，不改调用方对象，也不改 60,000 字符总上限的判定逻辑。
export function sanitizeMeta(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return payload;
  if (!Object.prototype.hasOwnProperty.call(payload, "meta")) return payload;
  const rows = [];
  for (const item of Array.isArray(payload.meta) ? payload.meta : []) {
    if (rows.length >= MAX_META_ROWS) break;
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const label = text(item.label, MAX_META_LABEL_CHARS);
    if (!label) continue;
    rows.push({
      label,
      before: text(item.before, MAX_META_VALUE_CHARS),
      after: text(item.after, MAX_META_VALUE_CHARS),
    });
  }
  const cleaned = { ...payload };
  if (rows.length) cleaned.meta = rows;
  else delete cleaned.meta;
  return cleaned;
}

function cleanLink(item) {
  if (!item || typeof item !== "object" || Array.isArray(item) || !Object.hasOwn(item, "url")) return item;
  const url = safeHttpUrl(item.url);
  return url === item.url ? item : { ...item, url };
}

function cleanSources(item) {
  if (!Array.isArray(item?.sources)) return item;
  return { ...item, sources: item.sources.map(cleanLink) };
}

export function sanitizePayloadUrls(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return payload;
  let cleaned = cleanSources(payload);
  if (Array.isArray(payload.platforms)) {
    cleaned = { ...cleaned, platforms: payload.platforms.map(cleanSources) };
  }
  const files = payload.desktop_files;
  if (files && typeof files === "object" && !Array.isArray(files)) {
    const entries = Object.entries(files).map(([channel, file]) => [channel, cleanLink(file)]);
    cleaned = { ...cleaned, desktop_files: Object.fromEntries(entries) };
  }
  return cleaned;
}

export function normalizeEventDetailed(raw, nowTs = Math.floor(Date.now() / 1000)) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { event: null, reason: "event must be an object" };
  }
  const id = checkedText(raw.id, 220);
  if (!id) return { event: null, reason: "invalid id" };
  const source = checkedText(raw.source, 32);
  if (!source || !isSource(source)) return { event: null, reason: "invalid source" };

  const rawSlug = checkedText(raw.slug, 140);
  if (!rawSlug) return { event: null, reason: "invalid slug" };
  const slug = rawSlug.toLowerCase();
  if (!/^[a-z0-9-]+$/.test(slug)) return { event: null, reason: "invalid slug" };

  const level = int(raw.level, -1);
  if (level < 0 || level > 3) return { event: null, reason: "invalid level" };

  // 展示字段按码点计数并截断，避免超长时整条事件被拒（P1-8）。
  const title = text(raw.title, 300);
  if (!title) return { event: null, reason: "invalid title" };

  const summary = text(raw.summary, 4000);
  const impact = text(raw.impact, 2000);
  const action = text(raw.action, 2000);

  const changedTs = int(raw.changed_ts, 0);
  // 未来时间必须拒绝：否则一个带未来 changed_ts 的事件会永久阻止后续正常更新。
  if (changedTs < 946_684_800 || changedTs > nowTs + 300) {
    return { event: null, reason: "invalid changed_ts" };
  }
  const detectedTsRaw = int(raw.detected_ts, nowTs) || nowTs;
  const detectedTs = Math.max(946_684_800, Math.min(detectedTsRaw, nowTs + 86400));

  const pageUrl = normalizeHttpUrl(raw.page_url);
  const archiveUrl = normalizeHttpUrl(raw.archive_url);
  if (pageUrl === null) return { event: null, reason: "invalid page_url" };
  if (archiveUrl === null) return { event: null, reason: "invalid archive_url" };

  const evidence = pickStrings(raw.evidence, MAX_EVIDENCE, MAX_EVIDENCE_CHARS);

  if (!raw.payload || typeof raw.payload !== "object" || Array.isArray(raw.payload)) {
    return { event: null, reason: "invalid payload" };
  }
  const rawQuality = typeof raw.payload.quality === "string" ? raw.payload.quality.trim() : "";
  const quality = QUALITY_VALUES.has(rawQuality) ? rawQuality : "unknown";
  const payload = sanitizePayloadUrls(sanitizeMeta(raw.payload));
  let payloadJson = "{}";
  try {
    payloadJson = JSON.stringify(payload);
  } catch {
    return { event: null, reason: "invalid payload" };
  }
  if (payloadJson.length > MAX_PAYLOAD_CHARS && charLength(payloadJson) > MAX_PAYLOAD_CHARS) {
    return { event: null, reason: "payload too large" };
  }

  const searchText =
    text(raw.search_text, 20_000) ||
    text([title, summary, impact, action, evidence.join(" ")].join(" "), 20_000);
  const changesDetail = normalizeChangesDetail(raw.changes_detail);

  return {
    event: {
      id,
      slug,
      source,
      kind: text(raw.kind, 60) || "docwatch",
      level,
      levelLabel: text(raw.level_label, 20) || levelLabel(level),
      quality,
      title,
      summary,
      impact,
      action,
      signalCount: Math.min(MAX_SIGNAL_COUNT, Math.max(1, int(raw.signal_count, 1))),
      changedTs,
      detectedTs,
      pageUrl,
      archiveUrl,
      evidenceJson: JSON.stringify(evidence),
      payloadJson,
      searchText,
      changesDetail,
    },
    reason: "",
  };
}

export function normalizeEvent(raw, nowTs = Math.floor(Date.now() / 1000)) {
  return normalizeEventDetailed(raw, nowTs).event;
}

export function normalizeStatus(raw) {
  if (!raw || typeof raw !== "object") return null;
  const source = text(raw.source, 32);
  if (!isSource(source)) return null;
  const status = ["ok", "warn", "error", "unknown"].includes(String(raw.status))
    ? String(raw.status)
    : "unknown";
  return {
    source,
    label: text(raw.label, 40) || source,
    lastCheckedTs: int(raw.last_checked_ts, 0) || null,
    lastSuccessTs: int(raw.last_success_ts, 0) || null,
    lastEventTs: int(raw.last_event_ts, 0) || null,
    status,
    detail: text(raw.detail, 500),
    updatedTs: int(raw.updated_ts, 0),
  };
}

// 快照由自己的推送器生成，服务端只做形状/体积兜底；逐字段清洗由
// watchsite._models_snapshot 和 render 负责，避免三层重复维护字段表。
function normalizeModelsSnapshot(raw) {
  if (raw === undefined || raw === null) return null;
  if (typeof raw !== "object" || Array.isArray(raw)) return null;
  const checkedAt =
    text(raw.checked_at, 40) || text(raw.catalog_checked_at, 40);
  const models = Array.isArray(raw.models)
    ? raw.models.slice(0, MAX_MODELS_IN_SNAPSHOT)
    : [];
  // 空快照不能覆盖线上已有的完整目录。
  if (!checkedAt || !models.length) return null;
  const snapshot = {
    checked_at: checkedAt,
    catalog_available: Boolean(raw.catalog_available),
    models,
    last_change: raw.last_change === undefined ? null : raw.last_change,
  };
  // P2-19 / D2：模型目录失败信息要随快照一起上站，供状态页展示；
  // 老推送端没有这些字段时保持原样，不补默认值。
  const rawCatalogCheckedAt = text(raw.catalog_checked_at, 40);
  if (rawCatalogCheckedAt) snapshot.catalog_checked_at = rawCatalogCheckedAt;
  const rawCatalogError = raw.catalog_last_error;
  const catalogError =
    typeof rawCatalogError === "string" ? text(rawCatalogError, 500) : "";
  if (catalogError) snapshot.catalog_last_error = catalogError;
  const failStreak = int(raw.catalog_fail_streak, -1);
  if (failStreak >= 0) snapshot.catalog_fail_streak = failStreak;
  const incompleteStreak = int(raw.catalog_incomplete_streak, -1);
  if (incompleteStreak >= 0) snapshot.catalog_incomplete_streak = incompleteStreak;
  const value = JSON.stringify(snapshot);
  return charLength(value) <= MAX_MODELS_SNAPSHOT_CHARS ? value : null;
}

// 计数对象只保留白名单键，值必须是非负整数；整块无效时返回 null（不落库）。
function normalizeCounts(raw, allowed) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const counts = {};
  let hasValue = false;
  for (const key of allowed) {
    if (!Object.prototype.hasOwnProperty.call(raw, key)) continue;
    const value = int(raw[key], -1);
    if (value < 0) continue;
    counts[key] = value;
    hasValue = true;
  }
  return hasValue ? counts : null;
}

// 采集异常保留逐条完整说明（每条最多 1000 字符），列表过长时由 fitJsonMeta 从尾部裁掉。
function normalizeCollectionErrors(raw) {
  if (!Array.isArray(raw)) return null;
  const errors = [];
  for (const item of raw) {
    if (errors.length >= MAX_PUSH_META_ERRORS) break;
    if (typeof item === "string") {
      const detail = text(item, MAX_PUSH_META_ERROR_CHARS);
      if (detail) errors.push({ detail });
      continue;
    }
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const detail = text(item.detail ?? item.message ?? item.error, MAX_PUSH_META_ERROR_CHARS);
    if (!detail) continue;
    const source = text(item.source, 40);
    errors.push(source ? { source, detail } : { detail });
  }
  return errors;
}

// 把对象序列化成 meta 值；超过单条上限时，数组从尾部裁到能放下为止。
function fitJsonMeta(value, maxChars = MAX_PUSH_META_CHARS) {
  let json = JSON.stringify(value);
  if (charLength(json) <= maxChars) return json;
  if (!Array.isArray(value)) return null;
  const trimmed = value.slice();
  while (trimmed.length && charLength(JSON.stringify(trimmed)) > maxChars) trimmed.pop();
  json = JSON.stringify(trimmed);
  return charLength(json) <= maxChars ? json : null;
}

// 推送端运维 meta 白名单：值统一转成字符串/JSON 字符串，缺字段不报错。
function normalizePushMeta(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const values = {};
  const rawPushTs = raw.last_push_ts;
  const lastPush =
    typeof rawPushTs === "string" || typeof rawPushTs === "number" ? text(rawPushTs, 40) : "";
  if (lastPush) values.last_push_ts = lastPush;
  if (raw.event_count !== undefined && raw.event_count !== null) {
    const eventCount = int(raw.event_count, -1);
    if (eventCount >= 0) values.event_count = String(eventCount);
  }
  // 归一化 -> 限长 -> 落值，三处同一个套路；长度超限就整条不落库（不截半截 JSON）。
  const putJson = (key, normalized) => {
    const json = normalized ? fitJsonMeta(normalized) : null;
    if (json) values[key] = json;
  };
  putJson("source_counts", normalizeCounts(raw.source_counts, SOURCE_ORDER));
  putJson("collection_errors", normalizeCollectionErrors(raw.collection_errors));
  putJson("quality_counts", normalizeCounts(raw.quality_counts, [...QUALITY_VALUES, "unknown"]));
  // D2：本轮推送结果计数（成功/被拒/死信/积压）。非负整数才收，缺字段保持「暂无」。
  for (const key of [
    "new_event_count",
    "pushed_count",
    "rejected_count",
    "dead_letter_count",
    "backlog_count",
  ]) {
    if (raw[key] === undefined || raw[key] === null) continue;
    const count = int(raw[key], -1);
    if (count >= 0) values[key] = String(count);
  }
  return values;
}

function metaStatement(env, key, value, nowTs) {
  return env.DB.prepare(
    `INSERT INTO meta (key, value, updated_ts) VALUES ('${String(key)}', ?, ?)
     ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_ts = excluded.updated_ts`,
  ).bind(String(value), nowTs);
}

// 冲突时最多尝试 20 个带 hash 的候选；候选集一次批量查回，避免逐候选串行点查。
function slugSuffixCandidates(event) {
  const stem = event.slug.slice(0, 120);
  const candidates = [];
  for (let attempt = 1; attempt <= MAX_SLUG_ATTEMPTS; attempt += 1) {
    candidates.push(`${stem}-${shortHash(`${event.id}#${attempt}`)}`);
  }
  return candidates;
}

async function assignSlugs(env, events) {
  // 每请求一次（正常情况）批量查回原始 slug 的占用，而不是每个事件点查一次。
  const owners = await getSlugOwners(env.DB, events.map((event) => event.slug));
  const usedSlugs = new Map();
  const unresolved = [];
  for (const event of events) {
    const usedBy = usedSlugs.get(event.slug);
    const owner = owners.get(event.slug);
    if ((!usedBy || usedBy === event.id) && (!owner || owner === event.id)) {
      usedSlugs.set(event.slug, event.id);
    } else {
      unresolved.push(event);
    }
  }
  if (!unresolved.length) return;

  // 只有真正冲突的事件才生成候选（每个事件只算一次），并再一次批量查回候选占用。
  const candidatesByEvent = unresolved.map((event) => [event, slugSuffixCandidates(event)]);
  const candidateOwners = await getSlugOwners(
    env.DB,
    candidatesByEvent.flatMap(([, candidates]) => candidates),
  );
  for (const [event, candidates] of candidatesByEvent) {
    const chosen = candidates.find((candidate) => {
      const usedBy = usedSlugs.get(candidate);
      const owner = candidateOwners.get(candidate);
      return (!usedBy || usedBy === event.id) && (!owner || owner === event.id);
    });
    // 极端情况下 20 个候选全冲突：返回固定后缀，交给数据库唯一约束兜底。
    event.slug = chosen || `${event.slug.slice(0, 100)}-${shortHash(`${event.id}#fallback`)}`;
    usedSlugs.set(event.slug, event.id);
  }
}

function eventStatement(env, event, nowTs) {
  return env.DB.prepare(
    `INSERT INTO events (
       id, slug, source, kind, level, level_label, quality, title, summary, impact, action,
       signal_count, changed_ts, detected_ts, page_url, archive_url,
       evidence_json, payload_json, search_text, updated_ts
     ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(id) DO UPDATE SET
       source = excluded.source,
       kind = excluded.kind,
       level = excluded.level,
       level_label = excluded.level_label,
       quality = excluded.quality,
       title = excluded.title,
       summary = excluded.summary,
       impact = excluded.impact,
       action = excluded.action,
       signal_count = excluded.signal_count,
       changed_ts = excluded.changed_ts,
       -- 重推历史事件时保留首次发现时间；否则 sent_ids 丢失后的全量重放
       -- 会把所有旧事件的「发现时间」改成当天。
       detected_ts = MIN(events.detected_ts, excluded.detected_ts),
       page_url = excluded.page_url,
       archive_url = excluded.archive_url,
       evidence_json = excluded.evidence_json,
       payload_json = excluded.payload_json,
       search_text = excluded.search_text,
       updated_ts = excluded.updated_ts
     WHERE excluded.changed_ts >= events.changed_ts`,
  ).bind(
    event.id,
    event.slug,
    event.source,
    event.kind,
    event.level,
    event.levelLabel,
    event.quality,
    event.title,
    event.summary,
    event.impact,
    event.action,
    event.signalCount,
    event.changedTs,
    event.detectedTs,
    event.pageUrl,
    event.archiveUrl,
    event.evidenceJson,
    event.payloadJson,
    event.searchText,
    nowTs,
  );
}

// 按事件分组建语句：常规事件组整组落在同一个 batch，避免 50 条边界把事件组切开。
// 单组本身超过 50 条时按顺序拆成多批（P2-17 担心的「半组」由 changed_ts 版本守卫兜住：
// 重试会重新 DELETE + INSERT，不会用旧证据覆盖新明细）。
async function runStatements(env, eventGroups, statusStatements, metaStatements) {
  let batch = [];
  const flush = async () => {
    if (!batch.length) return;
    const current = batch;
    batch = [];
    await env.DB.batch(current);
  };
  for (const group of eventGroups) {
    if (group.length > MAX_BATCH_STATEMENTS) {
      // 单个事件的变化组本身就超过拼批预算（主行 1 + DELETE 1 + 最多 100 条明细）。
      // 不能 throw：那会让整批请求 500，同批其它事件一起失败，重试还是同样失败。
      // 也不能丢明细：按顺序切成多批发送——主行 + DELETE 永远在第一批，后续批失败时
      // 重试会重新执行 DELETE + INSERT（都带 changed_ts 版本守卫），最终一致。
      await flush();
      for (let offset = 0; offset < group.length; offset += MAX_BATCH_STATEMENTS) {
        await env.DB.batch(group.slice(offset, offset + MAX_BATCH_STATEMENTS));
      }
      continue;
    }
    if (batch.length + group.length > MAX_BATCH_STATEMENTS) await flush();
    batch.push(...group);
  }
  await flush();
  // statuses / meta 不参与事件组拼批，避免事件事务和状态更新互相牵连。
  if (statusStatements.length) await env.DB.batch(statusStatements);
  if (metaStatements.length) await env.DB.batch(metaStatements);
}

// 明细语句紧跟在主事件语句之后：先 DELETE 再逐条 INSERT，重复推送不叠加。
// DELETE / INSERT 都带与主行一致的版本守卫：只有主行当前 changed_ts 与本事件相同
// 时才动明细。旧 changed_ts 重推时主行 UPDATE 被 WHERE 挡掉，这里同样跳过，
// 不会用旧证据覆盖新明细（P2-16）。
function eventChangesStatements(env, event, nowTs) {
  if (!event.changesDetail) return [];
  const statements = [
    env.DB.prepare(
      `DELETE FROM event_changes
       WHERE event_id = ?
         AND EXISTS (SELECT 1 FROM events WHERE id = ? AND changed_ts = ?)`,
    ).bind(event.id, event.id, event.changedTs),
  ];
  for (const change of event.changesDetail) {
    statements.push(
      env.DB.prepare(
        `INSERT INTO event_changes
           (event_id, idx, page, level, is_asset, is_error, noise, has_diff, diff_bytes,
            bullets_json, diff, note, updated_ts)
         SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
         WHERE EXISTS (SELECT 1 FROM events WHERE id = ? AND changed_ts = ?)`,
      ).bind(
        event.id,
        change.idx,
        change.page,
        change.level,
        change.isAsset ? 1 : 0,
        change.isError ? 1 : 0,
        change.noise ? 1 : 0,
        change.hasDiff ? 1 : 0,
        change.diffBytes,
        change.bulletsJson,
        change.diff,
        change.note,
        nowTs,
        event.id,
        event.changedTs,
      ),
    );
  }
  return statements;
}

// 状态行先 upsert 快照，再按 lastCheckedTs 记一条历史（同一次巡检只记一条，重推不堆积）。
// 迟到的巡检只补历史。同一时刻重报允许更正，避免快照与历史显示不同状态。
function buildStatusStatements(env, statuses, nowTs) {
  const statements = [];
  const checks = new Map();
  for (const status of statuses) {
    const ts = status.lastCheckedTs;
    const checked = ts > 0 && ts <= nowTs + 300 ? ts : null;
    checks.set(`${status.source}:${checked}`, { ...status, lastCheckedTs: checked });
  }
  for (const status of checks.values()) {
    statements.push(
      env.DB.prepare(
          `INSERT INTO source_status
             (source, label, last_checked_ts, last_success_ts, last_event_ts, status, detail, updated_ts)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(source) DO UPDATE SET
             label = excluded.label,
             last_checked_ts = excluded.last_checked_ts,
             last_success_ts = excluded.last_success_ts,
             last_event_ts = excluded.last_event_ts,
             status = excluded.status,
             detail = excluded.detail,
             updated_ts = excluded.updated_ts
           WHERE source_status.last_checked_ts IS NULL
              OR source_status.last_checked_ts > ?
              OR excluded.last_checked_ts >= source_status.last_checked_ts`,
      ).bind(
        status.source,
        status.label,
        status.lastCheckedTs,
        status.lastSuccessTs,
        status.lastEventTs,
        status.status,
        status.detail,
        status.updatedTs || nowTs,
        nowTs + 300,
      ),
    );
    if (!status.lastCheckedTs) continue;
    statements.push(
      env.DB.prepare(
            `INSERT INTO status_history
               (source, status, checked_ts, detail, created_ts)
             VALUES (?, ?, ?, ?, ?)
             ON CONFLICT(source, checked_ts) DO UPDATE SET
               status = excluded.status, detail = excluded.detail
             WHERE status_history.status <> excluded.status OR status_history.detail <> excluded.detail`,
      ).bind(
        status.source,
        status.status,
        status.lastCheckedTs,
        status.detail,
        nowTs,
      ),
    );
  }
  return statements;
}

async function readBodyLimited(request, maxBytes) {
  // ingest 把「没有 body」当作空 JSON 处理（随后由 JSON.parse 报 400），而不是 413。
  if (!request.body) return "";
  const bytes = await readBytesLimited(request, maxBytes);
  return bytes === null ? null : decodeUtf8(bytes);
}

// 统一错误响应形状：{ ok: false, error, ...extra }，HTTP 状态由调用处给。
function reject(error, status, extra = {}) {
  return json({ ok: false, error, ...extra }, status);
}

export async function handleIngest(request, env) {
  if (!authOk(request, env)) {
    return reject("unauthorized", 401);
  }
  const contentType = request.headers.get("content-type") || "";
  if (!contentType.toLowerCase().includes("application/json")) {
    return reject("content-type must be application/json", 415);
  }
  const declaredLength = Number(request.headers.get("content-length") || 0);
  if (declaredLength > MAX_BODY_BYTES) {
    return reject("payload too large", 413);
  }

  const rawBody = await readBodyLimited(request, MAX_BODY_BYTES);
  if (rawBody === null) {
    return reject("payload too large", 413);
  }

  let body;
  try {
    body = JSON.parse(rawBody);
  } catch {
    return reject("invalid json", 400);
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return reject("invalid body", 400);
  }

  if (body.events !== undefined && !Array.isArray(body.events)) {
    return reject("events must be an array", 400);
  }
  if (body.statuses !== undefined && !Array.isArray(body.statuses)) {
    return reject("statuses must be an array", 400);
  }
  // 上面已挡掉「有值但不是数组」，所以这里缺省即空数组。
  const rawEvents = body.events ?? [];
  if (rawEvents.length > MAX_EVENTS) {
    return reject("too many events", 400);
  }
  const nowTs = Math.floor(Date.now() / 1000);
  const events = [];
  const rejected = [];
  rawEvents.forEach((item, index) => {
    const outcome = normalizeEventDetailed(item, nowTs);
    if (outcome.event) {
      events.push(outcome.event);
    } else {
      rejected.push({
        index,
        id: typeof item?.id === "string" ? text(item.id, 220) : "",
        reason: outcome.reason,
      });
    }
  });

  const rawStatuses = body.statuses ?? [];
  if (rawStatuses.length > MAX_STATUSES) {
    return reject("too many statuses", 400);
  }
  const statuses = rawStatuses.map(normalizeStatus);
  if (statuses.includes(null)) {
    return reject("invalid status", 400);
  }

  if (
    body.meta !== undefined &&
    (!body.meta || typeof body.meta !== "object" || Array.isArray(body.meta))
  ) {
    return reject("meta must be an object", 400);
  }
  const rawModelsSnapshot = body.meta?.models_snapshot;
  const modelsSnapshotJson = normalizeModelsSnapshot(rawModelsSnapshot);
  if (rawModelsSnapshot !== undefined && modelsSnapshotJson === null) {
    // 快照是辅助展示数据，坏了不能连累同批事件全部被拒；下一轮推送会再带。
    console.warn("ignored invalid models_snapshot");
  }

  await assignSlugs(env, events);

  // 分组的同时把语句数算出来：不需要先把所有组建好再 reduce 一遍。
  const eventGroups = [];
  let eventStatementCount = 0;
  for (const event of events) {
    const group = [eventStatement(env, event, nowTs), ...eventChangesStatements(env, event, nowTs)];
    eventGroups.push(group);
    eventStatementCount += group.length;
  }
  const statusStatements = buildStatusStatements(env, statuses, nowTs);
  const metaStatements = [];
  metaStatements.push(
    metaStatement(env, "last_ingest", JSON.stringify({ events: events.length, statuses: statuses.length }), nowTs),
  );
  metaStatements.push(metaStatement(env, "last_ingest_at", String(nowTs), nowTs));
  if (modelsSnapshotJson) {
    metaStatements.push(metaStatement(env, "models_snapshot", modelsSnapshotJson, nowTs));
  }
  const pushMeta = normalizePushMeta(body.meta);
  for (const [key, value] of Object.entries(pushMeta)) {
    metaStatements.push(metaStatement(env, key, value, nowTs));
  }

  const statementCount =
    eventStatementCount + statusStatements.length + metaStatements.length;
  if (statementCount > MAX_TOTAL_STATEMENTS) {
    return reject("too many statements", 400, {
      statement_count: statementCount,
      max_statements: MAX_TOTAL_STATEMENTS,
    });
  }

  try {
    await runStatements(env, eventGroups, statusStatements, metaStatements);
  } catch (error) {
    console.error("ingest failed", error);
    return reject("database error", 500);
  }
  return json({
    ok: true,
    event_count: events.length,
    rejected_count: rejected.length,
    rejected,
    status_count: statuses.length,
    events: events.length,
    statuses: statuses.length,
    models_snapshot: Boolean(modelsSnapshotJson),
    sources: SOURCE_ORDER.filter((source) => events.some((event) => event.source === source)),
  });
}

export function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      "x-content-type-options": "nosniff",
    },
  });
}
