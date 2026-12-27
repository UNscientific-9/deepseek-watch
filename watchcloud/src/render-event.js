// 事件展示：标题/摘要/级别的对外口径、版本号清洗、diff、详情页与对比页。
import { SITE_NAME, sourceLabel } from "./constants.js";
import {
  arrayOr, attr, detailLevelBlock, esc, eventQuality, formatDate, formatNumber,
  formatReleaseDay, headingText, isoTimestamp, layout, objectOr,
  recordOrNull, renderLevelDecision, reviewNotice, sectionHead, svg, text,
} from "./render-common.js";
import { safeHttpUrl } from "./url.js";

const orText = (value) => String(value || "").trim();

// 「内部调整」只表示本轮没抓到可读变化，可能是内部调整，也可能是证据覆盖不足；对读者统一改成「未捕获到」。
const INTERNAL_ADJUSTMENT_TITLE = "本次为内部调整，未发现界面变化";

export function isUncapturedChange(event) {
  const quality = text(event?.quality);
  const title = text(event?.title);
  return quality === "internal" || title === INTERNAL_ADJUSTMENT_TITLE || title.startsWith("未捕获到用户可见变化");
}

// 证据包里已经有具体资源/文件变化时，「internal」不等于「什么都没抓到」。
function technicalChangeDetail(event) {
  const frontend = recordOrNull(event?.payload?.frontend);
  if (!frontend) return null;
  const totals = objectOr(frontend.totals);
  const changed = Number(totals.changed || 0);
  const added = Number(totals.added || 0);
  const removed = Number(totals.removed || 0);
  const files = arrayOr(frontend.changed_files);
  const diffs = arrayOr(frontend.file_diffs);
  if (!changed && !added && !removed && !files.length && !diffs.length) return null;
  return { frontend, totals, files };
}

// 历史事件标题仍是「未捕获」，但 payload.frontend 已有字节变化；只有证据完整的 internal 才补技术标题。
function technicalTitleFromEvidence(event) {
  if (eventQuality(event) !== "internal") return "";
  const detail = technicalChangeDetail(event);
  if (!detail) return "";
  const { frontend, totals, files } = detail;
  const js = objectOr(frontend.main_js), css = objectOr(frontend.main_css);
  const oldJs = Number(js.old_size || 0);
  const newJs = Number(js.new_size || 0);
  if ((oldJs || newJs) && oldJs !== newJs) return `仅有技术变化：main.js ${formatNumber(oldJs)} → ${formatNumber(newJs)} 字节`;
  const oldCss = Number(css.old_size || 0);
  const newCss = Number(css.new_size || 0);
  if ((oldCss || newCss) && oldCss !== newCss) return `仅有技术变化：main.css ${formatNumber(oldCss)} → ${formatNumber(newCss)} 字节`;
  const names = files.map((item) => orText(item?.name)).filter(Boolean);
  if (names.length) return `仅有技术变化：${names.slice(0, 3).join("、")} 有内容变化`;
  const changed = Number(totals.changed || 0);
  const added = Number(totals.added || 0);
  const removed = Number(totals.removed || 0);
  if (changed || added || removed) {
    const parts = [changed && `内容变化 ${formatNumber(changed)}`, added && `新增 ${formatNumber(added)}`, removed && `移除 ${formatNumber(removed)}`].filter(Boolean);
    return `仅有技术变化：资源清单 ${formatNumber(totals.manifest)} 个中有 ${parts.join("、")}`;
  }
  return "";
}

export function displayEventTitle(event) {
  if (!isUncapturedChange(event)) return event?.title;
  const title = text(event?.title);
  if (title.startsWith("仅有技术变化")) return title;
  return technicalTitleFromEvidence(event) || "未捕获到用户可见变化（可能为内部调整）";
}

const VERSION_PAIR_RE = /(?:(?:版本号|应用版本号|应用版本|版本)\s*(?:从|由)?\s*[vV]?\d+(?:\.\d+){1,3}\s*(?:→|->|变成|更新为|改为|变为)\s*[vV]?\d+(?:\.\d+){1,3})|(?:\b\d+\.\d+\.\d+\s*(?:→|->|变成|更新为|改为|变为)\s*\d+\.\d+\.\d+\b)/;
const VERSION_SENTENCE_SPLIT_RE = /[^。！？；\n]+[。！？；]?/g;
const VERSION_SECTION_TITLE_RE = /^版本(?:号|信息)?|版本号等|版本信息/;

function hasVersionPair(value) { return VERSION_PAIR_RE.test(String(value ?? "")); }

function stripVersionSentences(value) {
  const valueText = String(value ?? "").trim();
  if (!valueText || !hasVersionPair(valueText)) return valueText;
  return (valueText.match(VERSION_SENTENCE_SPLIT_RE) || [valueText])
    .map((part) => part.trim())
    .filter((part) => part && !hasVersionPair(part))
    .join("")
    .trim();
}

function versionLinesFromEvent(event) {
  const front = objectOr(event?.payload?.frontend);
  const oldBuild = objectOr(front.old_build), newBuild = objectOr(front.new_build);
  const oldVersion = orText(oldBuild.appVersion || oldBuild.clientVersion);
  const newVersion = orText(newBuild.appVersion || newBuild.clientVersion);
  const lines = [];
  if (oldVersion && newVersion && oldVersion !== newVersion) lines.push(`应用版本：${oldVersion} → ${newVersion}`);
  const analysis = objectOr(event?.payload?.analysis);
  // 结论 / 影响也参与版本号识别：模板改版后版本号可能只出现在这两处。
  const texts = [
    event?.summary, event?.payload?.what_changed, analysis.tldr, analysis.overview,
    analysis.conclusion,
    ...arrayOr(analysis.tldr_points), ...arrayOr(analysis.visible_changes),
    ...arrayOr(analysis.impacts),
    ...(Array.isArray(analysis.sections) ? analysis.sections.flatMap((section) => arrayOr(section?.paragraphs)) : []),
  ];
  const pairs = [];
  for (const value of texts) {
    const match = String(value ?? "").match(VERSION_PAIR_RE);
    if (match && match[0]) pairs.push(match[0]);
  }
  if (!lines.length && pairs.length) lines.push(`版本号：${pairs[0].replace(/^(?:版本号|应用版本|版本)\s*/, "")}`);
  return [...new Set(lines)];
}

function sanitizeVersionDisplay(event) {
  const versionLines = versionLinesFromEvent(event);
  const originalEvidence = Array.isArray(event?.evidence) ? event.evidence.slice() : [];
  if (!versionLines.length) return { event, evidence: originalEvidence };
  const clone = { ...event, payload: { ...objectOr(event?.payload) } };
  for (const key of ["summary", "impact", "action"]) clone[key] = stripVersionSentences(clone[key]);
  clone.payload.what_changed = stripVersionSentences(clone.payload.what_changed);
  const rawAnalysis = clone.payload.analysis;
  const analysis = rawAnalysis && typeof rawAnalysis === "object" ? { ...rawAnalysis } : null;
  if (analysis) {
    // 结论 / 影响也要清：版本号只留在证据区（与省流同一口径）。
    for (const key of ["tldr", "overview", "conclusion"]) {
      if (typeof analysis[key] === "string") analysis[key] = stripVersionSentences(analysis[key]);
    }
    for (const key of ["tldr_points", "visible_changes", "impacts"]) {
      if (Array.isArray(analysis[key])) analysis[key] = analysis[key].map((item) => stripVersionSentences(item)).filter(Boolean);
    }
    if (Array.isArray(analysis.sections)) {
      analysis.sections = analysis.sections
        .map((section) => ({ ...section, paragraphs: arrayOr(section?.paragraphs).map((item) => stripVersionSentences(item)).filter(Boolean) }))
        .filter((section) => section.paragraphs.length && !VERSION_SECTION_TITLE_RE.test(orText(section.title)));
    }
    clone.payload.analysis = analysis;
  }
  const evidence = originalEvidence.slice();
  for (const line of versionLines) if (!evidence.some((item) => String(item).includes(line))) evidence.push(line);
  return { event: clone, evidence };
}

export function displayEventSummary(event) {
  if (!isUncapturedChange(event)) return stripVersionSentences(event?.summary);
  const summary = text(event?.summary);
  if (summary && (summary.startsWith("仅有技术变化") || summary.includes("仅检测到技术变化"))) return summary;
  const derived = technicalTitleFromEvidence(event);
  if (derived) return `仅检测到技术变化：${derived.replace(/^仅有技术变化：/, "")}；未提取到用户可见文案。`;
  return "本轮没有抓到可读的界面变化；可能是内部调整，也可能是抓取覆盖不足。";
}

// 旧口径的 3 级（DSH 补录、只有版本号变化、无可见变化）只在展示层修正，数据库不改。
export function displayEventLevel(event) {
  const level = Number(event?.level ?? 0);
  const quality = text(event?.quality);
  const title = text(event?.title);
  const summary = text(event?.summary);
  const action = text(event?.action);
  // 新流水线显式标 quality=ok：级别已过规则 + AI 终审，不再按标题子串改写（第 13 条）。
  if (quality === "ok") return Number.isFinite(level) ? level : 0;
  if (isUncapturedChange(event)) return 1;
  if (action.includes("历史版本补录")) return 1;
  if (title.includes("前端版本更新") && (!quality || quality === "unknown")) return 1;
  if (title.includes("图片预览与图表显示相关部分有调整")) return 2;
  if (title.includes("界面变化无法确认")) return 2;
  if ((!quality || quality === "unknown") && summary.includes("语言包未核对")) return 2;
  return Number.isFinite(level) ? level : 0;
}

const KIND_LABELS = {
  page_change: "页面变化", page_text: "正文变化", html: "页面结构变化", text: "文字变化",
  new_page: "新增页面", docwatch: "文档监控", update: "内容更新", commit: "仓库提交",
  assets: "前端资源", catalog: "模型目录", platform_banner: "平台公告", model_version: "模型版本",
  fingerprint: "指纹变化", dsh_release: "DSH 发版", dsh_commit: "DSH 提交",
  app_release: "App 更新", archive_entry: "存档条目",
};

export function kindLabel(kind) {
  const key = text(kind);
  if (!key) return "信号";
  return KIND_LABELS[key] || "其它变化";
}

// diff：把 unified diff 转成左右两列；连续删除/新增按相似度配对，配不上就单列。
// 只渲染真正的 + / - 行：上下文行是 unified diff 为了定位补的，读者要的是「改了什么」，
// 满屏未改动的行会把改动本身淹掉。位置信息由 @@ 头保留，不需要靠上下文行体现。

function normalizeLegacyDiff(raw) {
  const source = String(raw ?? "");
  const trimmed = source.trim();
  if (!trimmed.startsWith("[") || !trimmed.endsWith("]") || !/['"]/.test(trimmed)) return source;
  const body = trimmed.slice(1, -1).trim();
  if (!body) return "";
  const items = [];
  let current = "";
  let quote = "";
  let escaped = false;
  for (const ch of body) {
    if (escaped) { current += ch === "n" ? "\n" : ch === "t" ? "\t" : ch; escaped = false; continue; }
    if (ch === "\\") { escaped = true; continue; }
    if (quote) {
      if (ch === quote) { quote = ""; items.push(current); current = ""; }
      else current += ch;
      continue;
    }
    if (ch === "'" || ch === '"') quote = ch;
  }
  if (quote && current) items.push(current);
  return items.length ? items.join("\n") : source;
}

function formatBytes(bytes) {
  const size = Number(bytes) || 0;
  return size < 1024 ? `${size} B` : `${(size / 1024).toFixed(1)} KB`;
}

function isRemovedLine(line) { return (line.startsWith("-") || line.startsWith("－")) && !line.startsWith("---"); }
function isAddedLine(line) { return (line.startsWith("+") || line.startsWith("＋")) && !line.startsWith("+++"); }

// hunk 内的行数由 `@@ -a,b +c,d @@` 决定：b 是旧侧行数、d 是新侧行数，上下文行同时计入两侧。
// 只按前缀判断会把正文里以 `--` / `++` 开头、diff 后变成 `---` / `+++` 的
// 删除/新增行当成文件头丢掉；hunk 边界是唯一可靠的区分依据。
function hunkLineCounts(line) {
  const match = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/.exec(line);
  if (!match) return { old: 0, new: 0 };
  return {
    old: match[1] === undefined ? 1 : Number(match[1]),
    new: match[2] === undefined ? 1 : Number(match[2]),
  };
}

// 逐行判断是 hunk 头、正文增删还是上下文；两侧计数分别消耗，避免上下文行被双算。
function* walkDiffLines(normalized) {
  let oldRemaining = 0;
  let newRemaining = 0;
  for (const line of normalized.split("\n")) {
    if (!line) {
      if (oldRemaining > 0) oldRemaining -= 1;
      if (newRemaining > 0) newRemaining -= 1;
      continue;
    }
    if (line.startsWith("@@")) {
      const counts = hunkLineCounts(line);
      oldRemaining = counts.old;
      newRemaining = counts.new;
      yield { line, type: "hunk" };
      continue;
    }
    if (line.startsWith("\\")) continue;
    const inHunk = oldRemaining > 0 || newRemaining > 0;
    let type;
    if (inHunk) {
      if (line.startsWith("-")) type = "del";
      else if (line.startsWith("+")) type = "add";
      else type = "context";
    } else if (isRemovedLine(line)) type = "del";
    else if (isAddedLine(line)) type = "add";
    else type = "context";
    if (inHunk) {
      if (type === "del") oldRemaining = Math.max(0, oldRemaining - 1);
      else if (type === "add") newRemaining = Math.max(0, newRemaining - 1);
      else {
        oldRemaining = Math.max(0, oldRemaining - 1);
        newRemaining = Math.max(0, newRemaining - 1);
      }
    }
    yield { line, type };
  }
}

// 增删行数：用于折叠状态下直接显示「+N / -N」，不用展开就能看清改动规模。
function diffStats(normalized) {
  let add = 0;
  let del = 0;
  for (const { type } of walkDiffLines(normalized)) {
    if (type === "add") add += 1;
    else if (type === "del") del += 1;
  }
  return { add, del };
}

// 两段文本像不像：相邻字符对（bigram）的 Jaccard 系数，对中英文都有效。
function textGrams(value) {
  const set = new Set();
  const compact = String(value ?? "").replace(/\s+/g, "");
  for (let i = 0; i < compact.length - 1; i += 1) set.add(compact.slice(i, i + 2));
  if (!set.size && compact) set.add(compact);
  return set;
}

function jaccard(leftSet, rightSet) {
  if (!leftSet.size || !rightSet.size) return 0;
  let shared = 0;
  for (const gram of leftSet) if (rightSet.has(gram)) shared += 1;
  return shared / (leftSet.size + rightSet.size - shared);
}

// 相似度低于这个值就不配对：宁可两边各占一行，也不硬凑成「这行改成了那行」。
const PAIR_THRESHOLD = 0.34;
// 贪心配对是 O(删除行×新增行)。200×200 已经是 4 万次比较，超过就直接整块展示。
const PAIR_BUDGET = 40_000;

function unpairedRows(removed, added) {
  return [
    { note: "改写幅度较大，未做逐行配对：左侧为原内容，右侧为新内容。" },
    ...removed.map((cell) => ({ left: cell, right: null })),
    ...added.map((cell) => ({ left: null, right: cell })),
  ];
}

// 配对规则：单侧留空；数量相等按位置配；不等按相似度贪心配；配不上先列删除再列新增。
function pairDiffBlock(removed, added) {
  if (!removed.length || !added.length) {
    return [...removed.map((cell) => ({ left: cell, right: null })), ...added.map((cell) => ({ left: null, right: cell }))];
  }
  if (removed.length === added.length) return removed.map((cell, index) => ({ left: cell, right: added[index] }));
  if (removed.length * added.length > PAIR_BUDGET) return unpairedRows(removed, added);
  const usedAdded = new Array(added.length).fill(false);
  const addedGrams = added.map((cell) => textGrams(cell.text));
  const rows = [];
  let paired = 0;
  for (const cell of removed) {
    const cellGrams = textGrams(cell.text);
    let bestIndex = -1;
    let bestScore = 0;
    added.forEach((candidate, index) => {
      if (usedAdded[index]) return;
      const score = jaccard(cellGrams, addedGrams[index]);
      if (score > bestScore) { bestScore = score; bestIndex = index; }
    });
    if (bestIndex >= 0 && bestScore >= PAIR_THRESHOLD) {
      usedAdded[bestIndex] = true;
      paired += 1;
      rows.push({ left: cell, right: added[bestIndex] });
    } else rows.push({ left: cell, right: null });
  }
  added.forEach((cell, index) => { if (!usedAdded[index]) rows.push({ left: null, right: cell }); });
  return paired === 0 ? unpairedRows(removed, added) : rows;
}

function splitDiffRows(normalized) {
  const rows = [];
  let pendingDel = [], pendingAdd = [];
  const flush = () => {
    if (!pendingDel.length && !pendingAdd.length) return;
    for (const row of pairDiffBlock(pendingDel, pendingAdd)) {
      rows.push(row.note ? { type: "note", text: row.note } : { type: "row", ...row });
    }
    pendingDel = [];
    pendingAdd = [];
  };
  for (const { line, type } of walkDiffLines(normalized)) {
    if (type === "hunk") {
      flush();
      rows.push({ type: "hunk", text: line });
      continue;
    }
    if (type === "del") { pendingDel.push({ text: line.slice(1), kind: "del" }); continue; }
    if (type === "add") { pendingAdd.push({ text: line.slice(1), kind: "add" }); continue; }
    // 上下文行（以及文件头、「\ 文件末尾无换行」）到此为止：先把上面那段增删配完，
    // 免得把上下两处改动配成「这行改成了那行」；行本身不渲染。
    flush();
  }
  flush();
  // 只有 hunk 头的 diff（老数据里可能存在）没有任何可看的增删，当空 diff 处理。
  return rows.some((row) => row.type !== "hunk") ? rows : [];
}

// 只把「真正变了的那一小段」包起来，整行仍然是原先的红/绿底色。
function highlightChanged(value, counterpart) {
  const source = String(value ?? "");
  const other = String(counterpart ?? "");
  if (!source || !other || source === other) return esc(source);
  const limit = Math.min(source.length, other.length);
  let prefix = 0;
  while (prefix < limit && source[prefix] === other[prefix]) prefix += 1;
  let suffix = 0;
  while (suffix < limit - prefix && source[source.length - 1 - suffix] === other[other.length - 1 - suffix]) suffix += 1;
  const head = source.slice(0, prefix);
  const middle = source.slice(prefix, source.length - suffix);
  const tail = suffix ? source.slice(source.length - suffix) : "";
  // 整行基本都变了就不叠高亮：底色已经说明问题，再压一层黄底会发脏。
  if (!middle || middle.length / source.length > 0.7) return esc(source);
  return `${esc(head)}<mark class="diff-mark">${esc(middle)}</mark>${esc(tail)}`;
}

function renderSplitDiff(normalized) {
  const rows = splitDiffRows(normalized);
  if (!rows.length) return "";
  const cells = rows.map((row) => {
    if (row.type === "hunk") return `<div class="diff-hunk mono">${esc(row.text)}</div>`;
    if (row.type === "note") return `<div class="diff-note">${esc(row.text)}</div>`;
    const cell = (side, otherSide) => {
      if (!side) return `<div class="diff-cell diff-empty" aria-hidden="true"></div>`;
      const kind = side.kind === "add" ? "is-add" : side.kind === "del" ? "is-del" : "";
      const deep = side.kind === "add" || side.kind === "del";
      const body = deep && otherSide ? highlightChanged(side.text, otherSide.text) : esc(side.text);
      return `<div class="diff-cell${kind ? ` ${kind}` : ""}">${body || "&nbsp;"}</div>`;
    };
    return `<div class="diff-row">${cell(row.left, row.right)}${cell(row.right, row.left)}</div>`;
  }).join("");
  return `<div class="diff-split mono" role="table" aria-label="左右对照的改动详情">${cells}</div>`;
}

function diffStatBadge(normalized) {
  const { add, del } = diffStats(normalized);
  if (!add && !del) return "";
  const parts = [];
  if (add) parts.push(`<b class="diff-stat-add">+${add}</b>`);
  if (del) parts.push(`<b class="diff-stat-del">-${del}</b>`);
  return `<span class="diff-stat">${parts.join(" ")}</span>`;
}

function changeTags(change) {
  const tags = [];
  if (change.has_diff || change.hasDiff) tags.push("有对比");
  if (change.noise) tags.push("噪音");
  if (change.is_asset || change.isAsset) tags.push("资源");
  if (change.is_error || change.isError) tags.push("抓取错误");
  return tags.map((tag) => `<span class="change-kind${tag === "抓取错误" ? " is-error" : ""}">${esc(tag)}</span>`).join("");
}

// 详情页只渲染「目录」：每组一行（页面 + 首条 bullet + 标记），diff 正文统一进 /changes 页。
const TECHNICAL_CHANGE_PAGES = new Set(["版本与构建", "语言包", "资源核对", "前端版本", "脚本资源"]);

function isTechnicalChange(change) {
  if (!change || typeof change !== "object") return false;
  if (change.is_asset || change.isAsset) return true;
  if (TECHNICAL_CHANGE_PAGES.has(text(change.page))) return true;
  return text(change.kind) === "commit" || text(change.kind) === "assets";
}

function renderChangeIndex(payload, slug, detailChanges = null) {
  const detailed = Array.isArray(detailChanges)
    ? detailChanges.filter((change) => Array.isArray(change?.bullets) && change.bullets.some((bullet) => orText(bullet)))
    : [];
  const changes = detailed.length ? detailed : arrayOr(payload?.changes);
  if (!changes.length) return "";
  // 没有 event_changes 行时（旧事件 / html-only）目录只是信息摘要，不做死链。
  const linkable = detailed.length > 0;
  return `<details class="detail-section">
    ${sectionHead("CHANGES / 变化摘要", `${changes.length} 条摘要`, "summary")}
    <div class="change-index">
      ${changes.map((change) => {
        const technical = isTechnicalChange(change);
        const firstBullet = technical ? "" : arrayOr(change.bullets).find((bullet) => orText(bullet)) || orText(change.preview);
        // webwatch 的 payload.changes 用 kind 区分变化类型（commit / assets / text），没有 page。
        const label = change.page || (change.kind ? kindLabel(change.kind) : "未命名页面");
        const hasDiff = change.has_diff || change.hasDiff;
        const bytes = Number(change.diff_bytes || change.diffBytes || 0);
        const tag = linkable ? "a" : "div";
        const href = linkable ? ` href="${attr(`/e/${slug}/changes`)}"` : "";
        // 两边下标不保证一一对应，逐行带 #change-N 会跳到错组，所以统一进对比页。
        return `<${tag} class="change-index-row"${href}>
          <span class="change-page mono">${esc(label)}</span>
          ${firstBullet ? `<span class="change-index-bullet">${esc(firstBullet)}</span>` : technical ? `<span class="change-index-bullet is-muted">${linkable ? "技术核对细节，见完整变化明细" : "技术细节已从摘要中省略"}</span>` : `<span class="change-index-bullet is-muted">没有文字摘要</span>`}
          <span class="change-index-tags">${changeTags(change)}${!technical && hasDiff && bytes ? `<span class="change-size mono">${esc(formatBytes(bytes))}</span>` : ""}</span>
        </${tag}>`;
      }).join("")}
    </div>
  </details>`;
}

// 解读文本整理：省流 / 详细分析 / 证据。

function cleanTextList(value, limit, itemChars) {
  return arrayOr(value).map((item) => text(item)).filter(Boolean).slice(0, limit).map((item) => item.slice(0, itemChars));
}

function textSnippet(value, limit) {
  const source = text(value);
  // 按码点截断：直接 slice(0, limit) 会在 emoji 边界切出孤立代理，页面显示 �。
  const chars = Array.from(source);
  if (chars.length <= limit) return source;
  const head = chars.slice(0, limit).join("");
  const boundary = Math.max(head.lastIndexOf("。"), head.lastIndexOf("；"), head.lastIndexOf("，"), head.lastIndexOf(" "));
  const cut = boundary >= Math.floor(limit * 0.55) ? head.slice(0, boundary) : head;
  return `${cut.trimEnd()}…`;
}

const QUOTE_PAIRS = { "「": "」", "『": "』", "“": "”", "‘": "’", "（": "）", "(": ")" };

// 只在引号/括号外切句；中文里「完全支持。」这种引号内句号不能当断句（docwatch-625 的教训）。
function splitOutsideQuotes(value, isSeparator) {
  const source = text(value);
  if (!source) return [];
  const parts = [];
  const stack = [];
  let buffer = "";
  for (const ch of source) {
    const expected = QUOTE_PAIRS[ch];
    if (expected) { stack.push(expected); buffer += ch; continue; }
    if (stack.length && ch === stack[stack.length - 1]) { stack.pop(); buffer += ch; continue; }
    if (!stack.length && isSeparator(ch)) {
      // 句末标点保留在正文里；逗号/换行只负责切分，不进入结果。
      const keep = "。！？!?；;".includes(ch) ? ch : "";
      const part = `${buffer}${keep}`.trim();
      if (part) parts.push(part);
      buffer = "";
      continue;
    }
    buffer += ch;
  }
  const tail = buffer.trim();
  if (tail) parts.push(tail);
  return parts;
}

function cleanPart(part) {
  return text(part).replace(/^[，,、：:\s]+/, "").replace(/[，,、：:\s]+$/, "");
}

function splitBriefPoints(value, limit = 4, itemChars = 220) {
  const source = text(value);
  if (!source) return [];
  let parts = splitOutsideQuotes(source, (ch) => "。！？!?；;\n".includes(ch)).map(cleanPart).filter(Boolean);
  // 一句话很长时再按逗号拆开，避免省流第一条就占满整屏。
  if (parts.length <= 1 && source.length > 70) {
    parts = splitOutsideQuotes(source, (ch) => "，,".includes(ch)).map(cleanPart).filter(Boolean);
  }
  return parts.slice(0, limit).map((part) => textSnippet(part, itemChars));
}

function splitDetailParagraphs(value, limit = 10, itemChars = 900) {
  const source = text(value);
  if (!source) return [];
  const blocks = source.split(/\n{2,}/).map((block) => block.trim()).filter(Boolean);
  const parts = [];
  for (const block of blocks) {
    let sentences = splitOutsideQuotes(block, (ch) => "。！？!?；;".includes(ch)).map(cleanPart).filter(Boolean);
    // 单个超长句再按分号拆，让详细分析读起来是一颗颗要点而不是大段墙。
    if (sentences.length <= 1 && block.length > 260) {
      sentences = splitOutsideQuotes(block, (ch) => "；;".includes(ch)).map(cleanPart).filter(Boolean);
    }
    parts.push(...sentences);
  }
  return parts.slice(0, limit).map((part) => textSnippet(part, itemChars));
}

// 纯否定句（如「价格与接口未变」）放在省流里会制造语义噪音；只当它是唯一要点时保留。
const PURE_NEGATIVE_RE = /^[^。！？!?]{1,20}(?:未变|不变|没变|无变化|未受影响|不受影响|没有影响|无影响)[。！？!?]?$/;

function isPureNegativePoint(value) { return PURE_NEGATIVE_RE.test(text(value)); }

function normalizeForCompare(value) {
  return String(value ?? "").toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, "");
}

function dedupeBriefAndSections(points, sections) {
  const filteredPoints = points.filter((point) => {
    if (points.length > 1 && isPureNegativePoint(point)) return false;
    return Boolean(text(point));
  });
  const pointKeys = new Set(filteredPoints.map(normalizeForCompare).filter(Boolean));
  const cleanedSections = [];
  for (const section of sections) {
    const paragraphs = [];
    // 「影响」段落写「没有影响」是正常结论，不能当噪音删掉；只清理「变化内容」里的纯否定句。
    const isImpactSection = String(section.title || "").includes("影响");
    for (const paragraph of section.paragraphs) {
      const sentences = splitOutsideQuotes(paragraph, (ch) => "。！？!?；;".includes(ch)).map(cleanPart).filter(Boolean);
      if (sentences.length <= 1) {
        if (!isImpactSection && isPureNegativePoint(paragraph)) continue;
        if (!pointKeys.has(normalizeForCompare(paragraph))) paragraphs.push(paragraph);
        continue;
      }
      const kept = sentences.filter((sentence) => !pointKeys.has(normalizeForCompare(sentence)));
      if (kept.length) paragraphs.push(kept.join(""));
    }
    if (paragraphs.length) cleanedSections.push({ ...section, paragraphs });
  }
  return { points: filteredPoints, sections: cleanedSections };
}

function splitLongParagraphs(paragraphs, maxChars = 180) {
  const out = [];
  for (const paragraph of paragraphs) {
    const source = text(paragraph);
    if (!source) continue;
    if (source.length <= maxChars) { out.push(source); continue; }
    const sentences = splitOutsideQuotes(source, (ch) => "。！？!?；;".includes(ch)).map(cleanPart).filter(Boolean);
    if (sentences.length <= 1) { out.push(source); continue; }
    let buffer = "";
    for (const sentence of sentences) {
      if (buffer && buffer.length + sentence.length > maxChars) { out.push(buffer); buffer = sentence; }
      else buffer += sentence;
    }
    if (buffer) out.push(buffer);
  }
  return out;
}

function quotesBalanced(value) {
  const stack = [];
  for (const ch of String(value ?? "")) {
    const expected = QUOTE_PAIRS[ch];
    if (expected) { stack.push(expected); continue; }
    if (stack.length && ch === stack[stack.length - 1]) stack.pop();
  }
  return stack.length === 0;
}

// 上游断段可能落在引号中间（线上出现过「…确定关闭吗？」/「」；…」），先按引号平衡合并。
function mergeUnbalancedParagraphs(paragraphs) {
  const out = [];
  let buffer = "";
  for (const paragraph of paragraphs) {
    const source = text(paragraph);
    if (!source) continue;
    buffer = buffer ? `${buffer}${source}` : source;
    if (quotesBalanced(buffer)) { out.push(buffer); buffer = ""; }
  }
  if (buffer) out.push(buffer);
  return out;
}

// 只有上一段以句末标点收尾时才合并；否则「无标点短段 + 下一段」会粘成一句读不断的长串。
const endsWithSentenceMark = (value) => /[。！？!?；;：:…]$/.test(String(value ?? "").trim());

function mergeShortParagraphs(paragraphs, minChars = 40, maxChars = 220) {
  const out = [];
  let buffer = "";
  for (const paragraph of paragraphs) {
    if (!buffer) { buffer = paragraph; continue; }
    if (buffer.length < minChars && buffer.length + paragraph.length <= maxChars && endsWithSentenceMark(buffer)) { buffer += paragraph; continue; }
    out.push(buffer);
    buffer = paragraph;
  }
  if (buffer) out.push(buffer);
  return out;
}

// 段首残留标点：上一段的右引号 / 句号被切到了下一段开头（线上出现「」后接…」「」。与旧文案…」）。
// 引号平衡合并处理不了「上一段本身已平衡」的情况，这里兜底：有上一段就丢掉，不把标点搬到段末。
const LEADING_MARK_RE = /^[」』”）；;。！？，、]+/;

function trimLeadingMarks(paragraphs) {
  const out = [];
  for (const paragraph of paragraphs) {
    const match = paragraph.match(LEADING_MARK_RE);
    if (match && out.length) {
      const rest = paragraph.slice(match[0].length).trim();
      if (rest) out.push(rest);
      continue;
    }
    out.push(paragraph);
  }
  return out;
}

// 详细分析分段：先修引号断裂，再清段首残留标点、合并短段，最后才切超长段；不跨主题合并。
function reflowParagraphs(paragraphs) {
  const cleaned = paragraphs.map((paragraph) => text(paragraph)).filter(Boolean);
  return splitLongParagraphs(
    mergeShortParagraphs(trimLeadingMarks(mergeUnbalancedParagraphs(cleaned))),
    260,
  );
}

function briefPointsFor(event, analysis) {
  const structured = cleanTextList(analysis?.tldr_points, 30, 300);
  if (structured.length) return structured;
  const tldr = text(analysis?.tldr);
  if (tldr) return splitBriefPoints(tldr, 3, 200);
  const overview = text(analysis?.overview);
  if (overview) return splitBriefPoints(overview, 2, 120);
  const summary = text(event.summary);
  if (summary) return splitBriefPoints(summary, 2, 120);
  const changed = text(event.payload?.what_changed);
  return splitBriefPoints(changed, 2, 120);
}

function legacySectionsFor(event, analysis, { preferEventCopy = false } = {}) {
  const sections = [];
  const visible = cleanTextList(analysis?.visible_changes, 8, 900);
  const changed = preferEventCopy ? "" : text(event.payload?.what_changed);
  const whatChanged = visible.length ? visible : splitDetailParagraphs(changed || event.summary, 12, 900);
  if (whatChanged.length) sections.push({ title: "变化内容", paragraphs: whatChanged });
  const impactList = cleanTextList(analysis?.impact, 6, 900);
  const impact = impactList.length ? impactList : splitDetailParagraphs(event.impact, 6, 900);
  // 不用「为什么重要」：很多事件本身影响有限，这个标题会逼读者把「没影响」读成「很重要」。
  if (impact.length) sections.push({ title: "影响", paragraphs: impact });
  return sections;
}

function recheckRecord(event) { return recordOrNull(objectOr(event?.payload).recheck); }

// 两版解读模型：新结构化判读 → 旧 analysis → 事件字段兜底；复核改过摘要时优先用事件新字段。
function buildDetailBrief(event, analysis) {
  const applied = new Set(arrayOr(recheckRecord(event)?.applied).map((field) => orText(field)).filter(Boolean));
  const correctedCopy = ["summary", "impact", "action"].some((field) => applied.has(field));
  const sourceAnalysis = correctedCopy ? null : analysis;
  const structuredSections = arrayOr(sourceAnalysis?.sections)
    .map((section) => ({
      title: String(section?.title ?? "").trim().slice(0, 200),
      paragraphs: cleanTextList(section?.paragraphs, 12, 1000),
    }))
    .filter((section) => section.title && section.paragraphs.length)
    .slice(0, 100);
  const structuredPoints = cleanTextList(sourceAnalysis?.tldr_points, 30, 300);
  const overview = String(sourceAnalysis?.overview ?? "").trim().slice(0, 2000);
  // 判读模板改版后的两块：结论（一句话）与逐条影响（与省流一一对应）。
  // 老事件没有这两个字段，渲染时按空值跳过，页面不会多出空块。
  const conclusion = String(sourceAnalysis?.conclusion ?? "").trim().slice(0, 2000);
  const impacts = cleanTextList(sourceAnalysis?.impacts, 20, 300);
  // 有 tldr_points / overview 也算模型结构化字段：即使模型漏了 sections，也不要把有效省流丢掉。
  const hasModelFields = structuredSections.length > 0 || structuredPoints.length > 0
    || Boolean(overview) || Boolean(conclusion) || impacts.length > 0;
  const points = briefPointsFor(event, sourceAnalysis);
  const rawSections = structuredSections.length ? structuredSections : legacySectionsFor(event, sourceAnalysis, { preferEventCopy: correctedCopy });
  const deduped = dedupeBriefAndSections(points, rawSections);
  if (!deduped.points.length && !deduped.sections.length && !overview && !conclusion && !impacts.length) return null;
  return {
    source: correctedCopy ? "recheck" : structuredSections.length ? "model" : sourceAnalysis ? "legacy_analysis" : "legacy_event",
    tldr_points: deduped.points, overview: hasModelFields ? overview : "", sections: deduped.sections,
    conclusion: dedupeConclusion(conclusion, deduped.points),
    impacts,
    action: String(correctedCopy ? event.action : sourceAnalysis?.action || event.action || event.payload?.action || "").trim().slice(0, 800),
    degraded: Boolean(sourceAnalysis?.degraded ?? event.payload?.degraded),
  };
}

// 结论和省流逐字相同（单条省流时常见）就只留省流，别让读者把同一句话读两遍。
function dedupeConclusion(conclusion, points) {
  if (!conclusion) return "";
  const key = normalizeForCompare(conclusion);
  return key && points.some((point) => normalizeForCompare(point) === key) ? "" : conclusion;
}

// 发版详情：DSH 直接照搬官方更新日志；手机 App 只展示一个最早发布日期。

function renderDshReleaseNotes(event) {
  const payload = objectOr(event.payload);
  const note = objectOr(payload.release_note);
  let blocks = arrayOr(note.blocks).filter((block) => block && typeof block === "object" && text(block.text)).slice(0, 1000);
  if (!blocks.length) {
    // 升级前的旧事件只有 payload.notes（最多 20 条）；先按条目展示，等回填后自动变成完整日志。
    blocks = arrayOr(payload.notes).filter((item) => text(item)).slice(0, 1000).map((value) => ({ type: "bullet", text: String(value).trim() }));
  }
  const version = text(payload.version);
  const desktopChannels = arrayOr(payload.desktop_channels).map((item) => text(item)).filter(Boolean);
  const desktopDates = objectOr(payload.desktop_release_dates), desktopFiles = objectOr(payload.desktop_files);
  const desktopRows = desktopChannels.map((channel) => {
    const day = formatReleaseDay(desktopDates[channel] || "");
    const file = objectOr(desktopFiles[channel]);
    const size = Number(file.size) > 0 ? ` · ${formatBytes(Number(file.size))}` : "";
    const downloadUrl = safeHttpUrl(file.url);
    const link = downloadUrl ? ` · <a href="${attr(downloadUrl)}" target="_blank" rel="noopener noreferrer">下载安装包</a>` : "";
    const label = String(channel).startsWith("mac-arm64:")
      ? `Mac arm64 ${String(channel).split(":")[1] || ""}`
      : `Windows ${channel}`;
    return `<li><strong>${esc(label)}</strong> · ${esc(day)}${size}${link}</li>`;
  }).join("");
  const desktopHtml = desktopRows ? `<section class="detail-section detail-release-note">
    ${sectionHead("桌面端发布时间 / DESKTOP", `${desktopChannels.length} 个通道`)}
    <ul class="release-note-list">${desktopRows}</ul>
  </section>` : "";
  if (!blocks.length) {
    return `<section class="detail-section detail-release-note">
      ${sectionHead("发布状态 / RELEASE", "RELEASED")}
      <p class="detail-copy">DSH ${version ? `v${esc(version)} ` : ""}已发布。官方暂未提供更新说明，后续巡检会自动检查并补上。</p>
    </section>${desktopHtml}`;
  }
  const bulletCount = blocks.filter((block) => block.type === "bullet").length;
  const parts = [];
  let bullets = [];
  const flushBullets = () => {
    if (!bullets.length) return;
    parts.push(`<ul class="release-note-list">${bullets.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>`);
    bullets = [];
  };
  for (const block of blocks) {
    const type = String(block.type || "paragraph");
    const value = text(block.text);
    if (type === "bullet") bullets.push(value);
    else {
      flushBullets();
      parts.push(type === "heading" ? `<h3 class="release-note-heading">${esc(value)}</h3>` : `<p class="release-note-paragraph">${esc(value)}</p>`);
    }
  }
  flushBullets();
  return `<section class="detail-section detail-release-note">
    ${sectionHead("更新日志 / RELEASE NOTES", `${bulletCount} 条`)}
    <div class="release-note">${parts.join("")}</div>
  </section>${desktopHtml}`;
}

function renderAppReleaseDetail(event) {
  const payload = objectOr(event.payload);
  const platform = String(payload.platform ?? "").toLowerCase() === "android" ? "Android" : "iOS";
  const version = text(payload.version);
  const sources = arrayOr(payload.sources).filter((item) => item && typeof item === "object").slice(0, 10);
  const notes = arrayOr(payload.notes).map((item) => text(item)).filter(Boolean).slice(0, 200);
  const releaseDay = payload.released_at ? formatReleaseDay(payload.released_at) : formatDate(event.changedTs, false);
  const rows = sources.map((source) => {
    const label = String(source.label ?? "未知来源").trim(), sourceVersion = text(source.version), url = safeHttpUrl(source.url);
    const labelHtml = url ? `<a href="${attr(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>` : esc(label);
    return `<li><strong>${labelHtml}</strong>${sourceVersion ? `：v${esc(sourceVersion)}` : ""}</li>`;
  }).join("");
  return `<section class="detail-section detail-release-note">
    ${sectionHead("版本信息 / RELEASE", esc(platform))}
    <p class="detail-copy">DeepSeek App ${esc(platform)} v${esc(version)} 于 ${esc(releaseDay)} 发布（按各官方渠道的最早日期记录）。</p>
    ${rows ? `<ul class="release-note-list">${rows}</ul>` : ""}
  </section>
  ${notes.length ? `<section class="detail-section detail-release-note">
    ${sectionHead("更新说明 / RELEASE NOTES", `${notes.length} 条`)}
    <ul class="release-note-list">${notes.map((note) => `<li>${esc(note)}</li>`).join("")}</ul>
  </section>` : ""}`;
}

// 结构化两版解读：省流（小圆点）+ 详细分析（按主题分组）。
function renderBriefAndDetail(brief, { hideTldr = false } = {}) {
  // DSH 提交批次没有可读的人工摘要：直接展示提交明细，不生成「省流」。
  const points = hideTldr ? [] : cleanTextList(brief.tldr_points, 30, 300);
  const overview = String(brief.overview ?? "").trim().slice(0, 2000);
  // 结论 / 影响：详情页顺序是 省流 → 结论 → 影响 → 详细分析 → 变化明细 → 证据。
  // 结论沿用省流的卡片排版（同一套 detail-brief + tldr-list），影响是逐条列表。
  const conclusion = String(brief.conclusion ?? "").trim().slice(0, 2000);
  const impacts = cleanTextList(brief.impacts, 20, 300);
  const sections = arrayOr(brief.sections)
    .map((section) => ({
      title: String(section?.title ?? "").trim().slice(0, 200),
      paragraphs: reflowParagraphs(cleanTextList(section?.paragraphs, 12, 1000)),
    }))
    .filter((section) => section.title && section.paragraphs.length)
    .slice(0, 100);
  if (!points.length && !sections.length && !overview && !conclusion && !impacts.length) return "";
  const action = String(brief.action ?? "").trim().slice(0, 800);
  const isModel = brief.source === "model";
  const detailTitle = isModel ? "详细分析 / FULL ANALYSIS" : "变化明细 / DETAILS";
  const detailCount = sections.length ? `<span class="mono">${sections.length} ${isModel ? "个主题" : "组"}</span>` : "";
  const legacyNote = isModel ? "" : `<p class="detail-legacy-note">按原始记录整理，未做结构化解读。</p>`;
  // 结论 / 影响两块单独拼好：没有这两个字段时输出空串，详情页字节与改版前一致
  // （golden 基线逐字节比对，多一个换行都会红）。
  const conclusionHtml = conclusion ? `\n  <section class="detail-brief detail-conclusion">
    ${sectionHead("结论 / CONCLUSION", "")}
    <ul class="tldr-list"><li>${esc(conclusion)}</li></ul>
  </section>` : "";
  const impactsHtml = impacts.length ? `\n  <section class="detail-section detail-impact">
    ${sectionHead("影响 / IMPACT", `${impacts.length} 条`)}
    <ul class="brief-list">${impacts.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
  </section>` : "";
  return `${points.length ? `<section class="detail-brief">
    ${sectionHead("省流 / TL;DR", `${points.length} 条要点`)}
    <ul class="tldr-list">${points.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
    ${brief.degraded ? `<p class="brief-caveat">本条结论依据有限，建议对照原文核实。</p>` : ""}
  </section>` : ""}${conclusionHtml}${impactsHtml}
  ${sections.length || overview ? `<details class="detail-section detail-full" open>
    <summary class="section-head"><h2 class="eyebrow">${detailTitle}</h2>${detailCount}</summary>
    <div class="detail-full-inner">
      ${legacyNote}
      ${overview ? `<p class="detail-lead">${esc(overview)}</p>` : ""}
      ${sections.map((section) => `<section class="detail-group"><h3>${esc(section.title)}</h3>${section.paragraphs.map((paragraph) => `<p>${esc(paragraph)}</p>`).join("")}</section>`).join("")}
    </div>
  </details>` : ""}
  ${action ? `<section class="detail-section detail-action"><div class="section-head"><h2 class="eyebrow">建议 / ACTION</h2></div><p class="detail-copy">${esc(action)}</p></section>` : ""}`;
}

const evidenceList = (items) => `<ol class="evidence-list">${items.map((item) => `<li>${esc(item)}</li>`).join("")}</ol>`;

function renderAnalysisEvidence(payload, evidenceLines) {
  const groups = arrayOr(payload?.changes).map((group) => ({
    page: text(group?.page),
    bullets: arrayOr(group?.bullets).map((bullet) => orText(bullet)).filter(Boolean).slice(0, 8),
  })).filter((group) => group.bullets.length);
  const lines = Array.isArray(evidenceLines) ? evidenceLines.filter(Boolean) : [];
  if (!groups.length && !lines.length) return "";
  const count = groups.length ? `${groups.length} GROUPS` : `${lines.length} ITEMS`;
  return `<details class="detail-section">
    ${sectionHead("EVIDENCE / 依据", esc(count), "summary")}
    ${groups.length ? `<div class="brief-groups">${groups.map((group) => `<div class="brief-group">
      <h3 class="brief-group-title">${esc(group.page || "未命名页面")}</h3>
      <ul class="brief-list">${group.bullets.map((bullet) => `<li>${esc(bullet)}</li>`).join("")}</ul>
    </div>`).join("")}</div>` : ""}
    ${lines.length ? evidenceList(lines) : ""}
  </details>`;
}

function sizeText(value) {
  const size = Number(value);
  return Number.isFinite(size) && size > 0 ? formatBytes(size) : "（无）";
}

// 旧链路（webwatch 推上来的事件）没有 payload.meta，只能从 payload.frontend 反推对照行。
// 字段口径与原来的「技术核对」完全一致，只是把「a → b」拆成两列。
function frontendMetaRows(frontend) {
  const totals = objectOr(frontend.totals);
  const build = objectOr(frontend.new_build), oldBuild = objectOr(frontend.old_build);
  const rows = [];
  const push = (label, before, after) => { rows.push([label, before, after]); };
  if (frontend.old_commit || frontend.new_commit) {
    push("版本", frontend.old_commit, frontend.new_commit);
  }
  if (oldBuild.appVersion || build.appVersion) {
    push("应用版本", oldBuild.appVersion, build.appVersion);
  }
  if (oldBuild.commit_datetime || build.commit_datetime) {
    push("构建时间", oldBuild.commit_datetime, build.commit_datetime);
  }
  const js = objectOr(frontend.main_js);
  if (js.old_size || js.new_size) {
    push("主包大小", sizeText(js.old_size), sizeText(js.new_size));
  }
  const css = objectOr(frontend.main_css);
  if (css.old_size || css.new_size) {
    push("样式大小", sizeText(css.old_size), sizeText(css.new_size));
  }
  if (Number(totals.manifest) > 0) {
    // 资源清单没有「旧值」，把总数放变化前、增删构成放变化后，读者一眼能对上账。
    push("资源清单", `共 ${formatNumber(totals.manifest)} 个`,
      `新增 ${formatNumber(totals.added)}、移除 ${formatNumber(totals.removed)}、内容变化 ${formatNumber(totals.changed)}`);
  }
  return rows;
}

// 对照行：新流水线事件用 payload.meta（采集侧按信号算好），老事件从 payload.frontend 反推。
function technicalRows(payload) {
  const meta = arrayOr(payload?.meta)
    .filter((row) => row && typeof row === "object" && !Array.isArray(row))
    .map((row) => [text(row.label), text(row.before), text(row.after)])
    .filter(([label]) => label)
    .slice(0, 12);
  if (meta.length) return meta;
  const frontend = payload?.frontend;
  return frontend && typeof frontend === "object" ? frontendMetaRows(frontend) : [];
}

function renderTechnicalTable(payload) {
  const rows = technicalRows(payload);
  if (!rows.length) return "";
  // 默认展开：这张表就是「到底改了什么」的答案，折叠起来等于还要读者多点一次。
  return `<details class="detail-section detail-technical" open>
    ${sectionHead("TECHNICAL / 技术核对", esc(`${rows.length} ITEMS`), "summary")}
    <div class="meta-table-wrap"><table class="meta-table">
      <thead><tr><th>项目</th><th>变化前</th><th>变化后</th></tr></thead>
      <tbody>${rows.map(([label, before, after]) => `<tr><th scope="row">${esc(label)}</th><td class="mono">${metaCell(before)}</td><td class="mono">${metaCell(after)}</td></tr>`).join("")}</tbody>
    </table></div>
  </details>`;
}

// 单元格空值统一显示「（无）」，所有值都过 esc()。
const metaCell = (value) => esc(text(value) || "（无）");

function internalNotice(event) {
  if (!isUncapturedChange(event)) return "";
  if (eventQuality(event) === "internal" && technicalChangeDetail(event)) {
    return `<p class="internal-note">这条记录只检测到资源层面的技术变化，没有提取到用户可见文案；具体文件与字节变化见下方「变化摘要 / 技术核对」。</p>`;
  }
  return `<p class="internal-note">这条记录没有抓到可读的界面变化；可能是内部调整，也可能是本轮抓取覆盖不足。历史级别与结论仅供参考。</p>`;
}

export function renderDetail({ event, previous, next, siteUrl, changes = [] }) {
  const versionView = sanitizeVersionDisplay(event);
  event = versionView.event;
  const evidence = versionView.evidence;
  const titleText = displayEventTitle(event);
  const summaryText = displayEventSummary(event);
  const analysis = recordOrNull(event.payload?.analysis);
  // DSH 发版按用户口径直接照搬官方更新日志，不生成「省流」；其余来源继续走统一模板。
  const isDshRelease = event.kind === "dsh_release", isAppRelease = event.kind === "app_release";
  const isReleaseEvent = isDshRelease || isAppRelease;
  const detailBrief = isReleaseEvent ? null : buildDetailBrief(event, analysis);
  // 只有真正走结构化判读才隐藏旧 web 的 EVIDENCE / TECHNICAL；旧 analysis 仍保留它们。
  const structuredBrief = detailBrief?.source === "model";
  const recheckCorrected = detailBrief?.source === "recheck";
  const briefHtml = isDshRelease
    ? renderDshReleaseNotes(event)
    : isAppRelease
      ? renderAppReleaseDetail(event)
      : detailBrief
        ? renderBriefAndDetail(detailBrief, { hideTldr: event.kind === "dsh_commit" })
        : "";
  // 旧 web 判读还带依据分组 / 技术核对，保留在详情页下方；结构化 docs 用事件自带证据列表。
  const evidenceHtml = analysis && !structuredBrief && !recheckCorrected ? renderAnalysisEvidence(event.payload, evidence) : "";
  // 技术核对改成「项目 / 变化前 / 变化后」三列表格后，新流水线事件也要出（原来只给旧 web 判读出），
  // 所以不再看 structuredBrief；没有对照行（既无 meta 也无 frontend）时输出空串，历史页面逐字节不变。
  const technicalHtml = renderTechnicalTable(event.payload);
  const detailChanges = arrayOr(changes);
  const changesHtml = renderChangeIndex(event.payload, event.slug, detailChanges);
  const decisionHtml = renderLevelDecision(event.payload);
  // 只有 event_changes 真有内容时才给「完整对比 / 变化摘要」入口，避免空页面（P2-49）。
  const hasChangeRows = detailChanges.some(
    (change) =>
      (Array.isArray(change?.bullets) && change.bullets.some((bullet) => orText(bullet))) ||
      orText(change?.diff) ||
      Boolean(change?.hasDiff ?? change?.has_diff),
  );
  const hasDiffRows = detailChanges.some((change) => change?.hasDiff ?? change?.has_diff);
  const compareAction = detailChanges.some(change => change?.note?.includes("节选")) ? "查看变化对比" : "查看完整对比";
  const changesAction = hasChangeRows ? `<div class="detail-actions"><a class="button-primary" href="${attr(`/e/${event.slug}/changes`)}">${hasDiffRows ? compareAction : "查看全部变化摘要"} ${svg("arrow")}</a></div>` : "";
  const structureNote = event.kind === "html" && !hasChangeRows ? `<p class="muted detail-structure-note">本轮只检测到页面结构变化，没有可展示的文字对比。</p>` : "";
  // 省流句取 summary（新事件是 tldr）；详细解读优先用 payload.what_changed 全文。
  // 复核改过摘要时，旧 what_changed 可能已被证伪，必须让位给新摘要。
  const whatChanged = recheckCorrected ? orText(event.summary) || "没有额外说明。" : orText(event.payload?.what_changed) || event.summary || "没有额外说明。";
  const pageUrl = siteUrl ? `${siteUrl.replace(/\/$/, "")}/e/${event.slug}` : "";
  const eventPageUrl = safeHttpUrl(event.pageUrl);
  const eventArchiveUrl = safeHttpUrl(event.archiveUrl);
  const publishedTime = isoTimestamp(event.changedTs), modifiedTime = isoTimestamp(event.detectedTs || event.changedTs);
  const articleJsonLd = {
    "@context": "https://schema.org", "@type": "Article", headline: titleText, description: summaryText || titleText,
    datePublished: publishedTime || undefined, dateModified: modifiedTime || undefined, mainEntityOfPage: pageUrl || undefined,
    author: { "@type": "Organization", name: SITE_NAME }, publisher: { "@type": "Organization", name: SITE_NAME }, inLanguage: "zh-CN",
  };
  const body = `<main class="page-main detail-page detail-final">
    <nav class="breadcrumb" aria-label="面包屑">
      <a href="/">信号流</a><span>/</span><a href="/source/${attr(event.source)}">${esc(sourceLabel(event.source))}</a><span>/</span><span>${esc(formatDate(event.changedTs, false))}</span>
    </nav>
    <article class="detail">
      <header class="detail-head">
        <div class="detail-kicker">
          <span class="mono">${esc(sourceLabel(event.source))} / ${esc(kindLabel(event.kind))}</span>
          <span class="detail-kicker-meta"><span class="mono">${esc(formatDate(event.changedTs))}</span></span>
        </div>
        <div class="detail-title-row">
          <div>
            <h1>${esc(headingText(titleText))}</h1>
            ${internalNotice(event)}
            ${!isReleaseEvent && summaryText && !briefHtml ? `<p class="detail-tldr">${esc(summaryText)}</p>` : ""}
            ${reviewNotice(event)}
          </div>
          ${detailLevelBlock(displayEventLevel(event), isUncapturedChange(event) && !technicalChangeDetail(event))}
        </div>
      </header>
      <div class="detail-body-grid">
        <div class="detail-content">
          ${briefHtml || `<section class="detail-section">
            <div class="section-head"><h2 class="eyebrow">WHAT CHANGED / 发生了什么</h2><span class="mono">SIGNAL ${esc(String(event.signalCount).padStart(2, "0"))}</span></div>
            <p class="detail-copy">${esc(whatChanged)}</p>
          </section>
          <div class="detail-notes">
            ${event.impact ? `<section class="note-block">
              <h2 class="eyebrow">WHY IT MATTERS / 影响</h2>
              <p>${esc(event.impact)}</p>
            </section>` : ""}
            ${event.action ? `<section class="note-block">
              <h2 class="eyebrow">WHAT TO DO / 建议</h2>
              <p>${esc(event.action)}</p>
            </section>` : ""}
            ${!event.impact && !event.action ? `<section class="note-block"><p>本轮没有可读文案，技术变化见下方核对表。</p></section>` : ""}
          </div>`}
          ${decisionHtml}
          ${isReleaseEvent ? "" : changesHtml}
          ${structureNote}
          ${isReleaseEvent ? "" : (evidenceHtml || (evidence.length ? `<details class="detail-section">
            ${sectionHead("EVIDENCE / 证据", `${evidence.length} ITEMS`, "summary")}
            ${evidenceList(evidence)}
          </details>` : ""))}
          ${technicalHtml}
          ${isReleaseEvent ? "" : changesAction}
        </div>
        <aside class="detail-aside">
          <div class="aside-box">
            <h2 class="eyebrow">RECORD / 记录</h2>
            <dl>
              <div><dt>来源</dt><dd><a href="/source/${attr(event.source)}">${esc(sourceLabel(event.source))}</a></dd></div>
              <div><dt>记录时间</dt><dd>${esc(formatDate(event.changedTs))}</dd></div>
              <div><dt>发现时间</dt><dd>${esc(formatDate(event.detectedTs))}</dd></div>
              <div><dt>${event.kind === "dsh_release" ? "说明条数" : event.kind === "dsh_commit" ? "提交数" : event.kind === "app_release" ? "平台数" : "变化处"}</dt><dd>${formatNumber(event.signalCount)}</dd></div>
            </dl>
            ${eventPageUrl ? `<a class="button-primary full" href="${attr(eventPageUrl)}" target="_blank" rel="noopener noreferrer">打开原始页面 ${svg("arrow")}</a>` : ""}
            ${eventArchiveUrl ? `<a class="button-quiet full" href="${attr(eventArchiveUrl)}" target="_blank" rel="noopener noreferrer">查看归档快照</a>` : ""}
          </div>
          <div class="aside-box aside-note">
            <h2 class="eyebrow">READ THIS WAY</h2>
            <p>级别由规则决定，不由模型压低。重要变化会直接出现在 RSS 里。</p>
            <a class="text-link" href="/feed.xml">${svg("rss")} 订阅这个站</a>
          </div>
        </aside>
      </div>
      <nav class="prev-next" aria-label="相邻记录">
        ${previous ? `<a class="prev" href="/e/${attr(previous.slug)}"><span class="mono">← PREVIOUS</span><strong>${esc(previous.title)}</strong></a>` : "<span></span>"}
        ${next ? `<a class="next" href="/e/${attr(next.slug)}"><span class="mono">NEXT →</span><strong>${esc(next.title)}</strong></a>` : "<span></span>"}
      </nav>
    </article>
  </main>`;
  return layout({
    title: titleText, description: summaryText || titleText, path: `/e/${event.slug}`,
    body, activeNav: "home", siteUrl, type: "article", publishedTime, modifiedTime, jsonLd: articleJsonLd,
  });
}

function renderChangeGroup(change, index, open) {
  const bullets = arrayOr(change.bullets).filter(Boolean);
  const hasDiff = Boolean(change.hasDiff ?? change.has_diff);
  // normalizeLegacyDiff 是逐字符解析，只做一次，统计与渲染共用同一份归一化结果。
  const diffText = hasDiff ? normalizeLegacyDiff(change.diff || "") : "";
  const diffHtml = hasDiff ? renderSplitDiff(diffText) : "";
  const note = orText(change.note);
  const bytes = Number(change.diffBytes ?? change.diff_bytes ?? 0);
  const stat = hasDiff ? diffStatBadge(diffText) : "";
  const tags = `${changeTags(change)}${hasDiff && bytes ? `<span class="change-size mono">${esc(formatBytes(bytes))}</span>` : ""}`;
  return `<details class="change change-group" id="change-${index}"${open ? " open" : ""}>
    <summary class="change-head">
      <span class="change-page mono">${esc(change.page || "未命名页面")}</span>
      <span class="change-meta">${tags ? `<span class="change-tags">${tags}</span>` : ""}${stat}</span>
    </summary>
    ${bullets.length ? `<ul>${bullets.map((bullet) => `<li>${esc(bullet)}</li>`).join("")}</ul>` : ""}
    ${diffHtml}
    ${note ? `<p class="change-note">${esc(note)}</p>` : ""}
    ${!bullets.length && !diffHtml && !note ? `<p class="muted change-group-empty">这一组没有可展示的文本，请打开原始页面核对。</p>` : ""}
  </details>`;
}

// 附属对比页：详情页只留目录，完整 diff 统一放这里。noindex,follow 避免稀释事件页。
export function renderEventChanges({ event, changes, siteUrl, showAll = false }) {
  const pageTitle = headingText(displayEventTitle(event));
  const groups = arrayOr(changes);
  const withDiff = groups.filter((change) => (change.hasDiff ?? change.has_diff) && !change.noise).length;
  // 没有 diff 的 webwatch 事件不能自称「左右对照」：改成「变化摘要」，也不提供「展开全部」。
  const hasDiff = withDiff > 0;
  const modeLabel = !hasDiff ? "变化摘要" : groups.some(change => change?.note?.includes("节选")) ? "变化对比（含节选）" : "完整对比";
  const toolbar = groups.length
    ? `<div class="changes-toolbar">
        <span class="mono">${groups.length} 组${hasDiff ? ` · ${withDiff} 组有实质对比` : "变化摘要"}</span>
        ${hasDiff ? `<a class="text-link" href="${attr(`/e/${event.slug}/changes${showAll ? "" : "?all=1"}`)}">${esc(showAll ? "全部收起" : `展开全部 ${groups.length} 组`)}</a>` : ""}
      </div>`
    : "";
  const disclaimer = hasDiff
    ? `<p class="changes-disclaimer">改前改后由采集到的文本差异重建，不是官方截图；准确内容以原始页面为准。</p>`
    : "";
  const lead = !groups.length ? "该事件暂无对比明细。"
    : hasDiff
      ? `${modeLabel}：共 ${groups.length} 组变化，其中 ${withDiff} 组有实质改动。默认全部折叠，点开任意一组看左右对照的改动；也可以直接「展开全部」。`
      : `变化摘要：共 ${groups.length} 组变化，默认全部折叠，点开任意一组查看具体变化。`;
  const body = `<main class="page-main detail-page changes-page">
    <nav class="breadcrumb" aria-label="面包屑">
      <a href="/">信号流</a><span>/</span><a href="/e/${attr(event.slug)}">${esc(pageTitle)}</a><span>/</span><span>${esc(modeLabel)}</span>
    </nav>    <article class="detail">
      <header class="detail-head">
        <div class="detail-kicker">
          <span class="mono">${esc(sourceLabel(event.source))} / ${hasDiff ? "COMPARE" : "SUMMARY"}</span>
          <span class="mono">${esc(formatDate(event.changedTs))}</span>
        </div>
        <div class="detail-title-row">
          <div>
            <h1>${esc(pageTitle)}</h1>
            <p class="detail-lead">${esc(lead)}</p>
          </div>
          ${detailLevelBlock(displayEventLevel(event), isUncapturedChange(event) && !technicalChangeDetail(event))}
        </div>
      </header>
      ${toolbar}
      ${disclaimer}
      <div class="change-stack">
        ${groups.length
          ? groups.map((change, index) => renderChangeGroup(change, index, showAll)).join("")
          : `<div class="change-empty"><p>该事件暂无对比明细。</p><p class="muted">旧事件没有单独存储对比正文，可以返回事件页查看变化目录。</p></div>`}
      </div>
      <div class="changes-actions">
        <a class="button-primary" href="/e/${attr(event.slug)}">返回事件 ${svg("arrow")}</a>
      </div>
    </article>
  </main>`;
  return layout({
    title: `${pageTitle} · ${modeLabel}`, description: `查看「${pageTitle}」的${modeLabel}。`,
    path: `/e/${event.slug}/changes`, body, activeNav: "home", siteUrl, robots: "noindex,follow",
  });
}
