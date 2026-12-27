// 「元数据对照」表（payload.meta）的两端测试：
// 1) ingest.js 的 sanitizeMeta 裁剪 / 删键；2) render-event.js 的表格渲染、位置与不渲染条件；
// 3) 没有 payload.meta 的历史事件渲染结果必须逐字节不变（历史事件基线由 golden.test.js 另外钉住）。
import test from "node:test";
import assert from "node:assert/strict";

import { normalizeEventDetailed, sanitizeMeta } from "../src/ingest.js";
import { renderDetail } from "../src/render.js";
import { EVENTS } from "./_fixtures.js";

const SITE = "https://deepseek-watch.pages.dev";
const NOW = 1764500000;

function renderEvent(event) {
  return renderDetail({ event, previous: null, next: null, siteUrl: SITE, changes: [] });
}

// 基础详情页事件：payload 只有正文 + meta，判读走「发生了什么」兜底模板。
function metaEvent(meta, payloadExtras = {}) {
  const payload = { quality: "ok", what_changed: "脚本资源与主包大小有变化。", ...payloadExtras };
  if (meta !== undefined) payload.meta = meta;
  return {
    id: "web:chat:meta-table",
    slug: "web-chat-meta-table",
    source: "chat",
    kind: "page_change",
    level: 2,
    levelLabel: "值得看",
    quality: "ok",
    title: "Chat 前端资源更新",
    summary: "主包与脚本资源有更新。",
    impact: "页面加载行为可能有细微变化。",
    action: "打开页面确认。",
    signalCount: 2,
    changedTs: 1764075105,
    detectedTs: 1764075105,
    pageUrl: "https://chat.deepseek.com/",
    archiveUrl: "",
    evidence: ["脚本资源 main.b2127178f0.js → main.525bbccb8e.js"],
    payload,
  };
}

const SAMPLE_META = [
  { label: "版本", before: "7b015d67", after: "9c1e2ab0" },
  { label: "脚本资源", before: "main.b2127178f0.js", after: "main.525bbccb8e.js" },
  { label: "主包大小", before: "1,644,301 字节", after: "1,650,982 字节" },
];

// ---- 渲染：三列对照表（并入「TECHNICAL / 技术核对」） ----

test("meta renders a three-column table inside the technical section", () => {
  const html = renderEvent(metaEvent(SAMPLE_META));
  assert.match(html, /<details class="detail-section detail-technical" open>/);
  assert.match(html, /<h2 class="eyebrow">TECHNICAL \/ 技术核对<\/h2><span class="mono">3 ITEMS<\/span>/);
  assert.match(html, /<div class="meta-table-wrap"><table class="meta-table">/);
  assert.match(html, /<thead><tr><th>项目<\/th><th>变化前<\/th><th>变化后<\/th><\/tr><\/thead>/);
  assert.match(html, /<tbody><tr><th scope="row">版本<\/th><td class="mono">7b015d67<\/td><td class="mono">9c1e2ab0<\/td><\/tr>/);
  assert.equal((html.match(/<th scope="row">/g) || []).length, 3);
});

test("there is no separate metadata section anymore", () => {
  const html = renderEvent(metaEvent(SAMPLE_META));
  assert.doesNotMatch(html, /detail-meta|METADATA/);
});

test("structured brief events get the technical table too", () => {
  const structured = metaEvent(SAMPLE_META, {
    analysis: {
      tldr_points: ["脚本资源换了。", "主包略微变大。"],
      conclusion: "这轮只动了前端资源。",
      impacts: ["普通用户：无感。"],
      sections: [{ title: "资源变化", paragraphs: ["脚本文件名与主包体积都变了。"] }],
    },
  });
  const html = renderEvent(structured);
  const technicalAt = html.indexOf("TECHNICAL / 技术核对");
  const evidenceAt = html.indexOf("EVIDENCE / 证据");
  assert.ok(technicalAt >= 0, "结构化判读事件也要出技术核对表");
  assert.ok(evidenceAt >= 0, "结构化判读事件应该有证据区");
  assert.ok(evidenceAt < technicalAt, "技术核对排在证据区之后");
});

test("legacy events derive rows from payload.frontend", () => {
  const event = metaEvent(undefined, {
    frontend: {
      old_commit: "e584cc2c",
      new_commit: "a9b7ce77",
      totals: { manifest: 168, added: 3, removed: 3, changed: 0 },
      main_js: { old_size: 1_644_301, new_size: 1_650_982 },
      main_css: { old_size: 0, new_size: 0 },
    },
  });
  const html = renderEvent(event);
  assert.match(html, /<th scope="row">版本<\/th><td class="mono">e584cc2c<\/td><td class="mono">a9b7ce77<\/td>/);
  assert.match(html, /<th scope="row">资源清单<\/th><td class="mono">共 168 个<\/td>/);
  assert.match(html, /新增 3、移除 3、内容变化 0/);
  assert.match(html, /<th scope="row">主包大小<\/th>/);
});

test("payload.meta wins over payload.frontend", () => {
  const event = metaEvent(SAMPLE_META, {
    frontend: { old_commit: "aaaa", new_commit: "bbbb", totals: { manifest: 1 } },
  });
  const html = renderEvent(event);
  assert.match(html, /<th scope="row">版本<\/th><td class="mono">7b015d67<\/td>/);
  assert.doesNotMatch(html, /aaaa/);
});

test("meta renders for release-kind events too (it does not depend on the brief)", () => {
  const event = metaEvent(SAMPLE_META);
  event.kind = "app_release";
  event.payload = { ...event.payload, platform: "android", version: "2.1.0", sources: [], notes: [] };
  const html = renderEvent(event);
  assert.match(html, /TECHNICAL \/ 技术核对/);
  assert.match(html, /class="meta-table"/);
});

// ---- 渲染：空值 / 非法值 ----

test("empty before or after shows the placeholder instead of a blank cell", () => {
  const html = renderEvent(metaEvent([
    { label: "样式资源", before: "", after: "main.525bbccb8e.css" },
    { label: "接口", before: "/v1/chat", after: undefined },
    { label: "页面 HTML 哈希", before: null, after: "8ce8a678" },
  ]));
  assert.match(html, /<tr><th scope="row">样式资源<\/th><td class="mono">（无）<\/td><td class="mono">main\.525bbccb8e\.css<\/td><\/tr>/);
  assert.match(html, /<tr><th scope="row">接口<\/th><td class="mono">\/v1\/chat<\/td><td class="mono">（无）<\/td><\/tr>/);
  assert.match(html, /<tr><th scope="row">页面 HTML 哈希<\/th><td class="mono">（无）<\/td><td class="mono">8ce8a678<\/td><\/tr>/);
});

test("meta cells are escaped", () => {
  const html = renderEvent(metaEvent([
    { label: "<b>版本</b>", before: "a&b<c", after: "\"quoted\" & <script>alert(1)</script>" },
  ]));
  assert.doesNotMatch(html, /<b>版本<\/b>/);
  assert.doesNotMatch(html, /<script>alert\(1\)<\/script>/);
  assert.match(html, /<th scope="row">&lt;b&gt;版本&lt;\/b&gt;<\/th>/);
  assert.match(html, /<td class="mono">a&amp;b&lt;c<\/td>/);
});

test("missing, empty or malformed meta renders no table at all", () => {
  for (const meta of [undefined, [], "版本", 42, null, {}, [null, "x", {}], [{ label: "" }], [{ before: "a", after: "b" }], [[]]]) {
    const html = renderEvent(metaEvent(meta));
    assert.doesNotMatch(html, /class="meta-table"|detail-technical/, `meta=${JSON.stringify(meta)} 不应该出对照表`);
  }
});

// ---- 没有对照行时逐字节不变 ----

test("events without meta and without frontend keep byte-identical output", () => {
  const plain = renderEvent(metaEvent(undefined));
  for (const meta of [[], "版本", [{ label: "" }], [null]]) {
    assert.equal(renderEvent(metaEvent(meta)), plain, `meta=${JSON.stringify(meta)} 时输出必须与没有 meta 完全一致`);
  }
  // 黄金夹具里只有 golden:docs:internal 带 payload.frontend，其余事件不该出现对照表。
  for (const event of EVENTS) {
    if (event.payload?.frontend) continue;
    assert.doesNotMatch(renderEvent(event), /class="meta-table"|detail-technical/, `${event.id} 不应该出对照表`);
  }
});

// ---- ingest.js：sanitizeMeta ----

function storedPayload(payload) {
  const outcome = normalizeEventDetailed({
    id: "web:chat:meta",
    slug: "web-chat-meta",
    source: "chat",
    kind: "page_change",
    level: 2,
    title: "带元数据的事件",
    changed_ts: NOW,
    payload,
  }, NOW);
  assert.ok(outcome.event, `事件应入库：${outcome.reason}`);
  return JSON.parse(outcome.event.payloadJson);
}

test("sanitizeMeta drops the key when meta is not an array", () => {
  for (const meta of ["版本", 42, {}, true, null]) {
    const payload = sanitizeMeta({ what_changed: "正文", meta });
    assert.equal(Object.prototype.hasOwnProperty.call(payload, "meta"), false, `meta=${JSON.stringify(meta)} 应该删键`);
    assert.equal("meta" in storedPayload({ what_changed: "正文", meta }), false);
  }
});

test("sanitizeMeta deletes the key when nothing survives cleaning", () => {
  for (const meta of [[], [null, "x", {}, []], [{ label: "" }, { label: "   " }], [{ before: "a" }]]) {
    assert.equal("meta" in storedPayload({ what_changed: "正文", meta }), false, `meta=${JSON.stringify(meta)} 应该删键`);
  }
});

test("sanitizeMeta keeps at most 12 rows in order", () => {
  const meta = Array.from({ length: 15 }, (_, index) => ({ label: `项目${index}`, before: `旧${index}`, after: `新${index}` }));
  const stored = storedPayload({ what_changed: "正文", meta });
  assert.equal(stored.meta.length, 12);
  assert.deepEqual(stored.meta.map((row) => row.label), Array.from({ length: 12 }, (_, index) => `项目${index}`));
});

test("sanitizeMeta clips label to 24 chars and before/after to 120 chars", () => {
  const longLabel = "标".repeat(30);
  const longValue = "值".repeat(200);
  const stored = storedPayload({
    what_changed: "正文",
    meta: [
      { label: `  ${longLabel}  `, before: longValue, after: 12345 },
      { label: "接口", before: "", after: "" },
    ],
  });
  assert.equal(stored.meta.length, 2);
  assert.equal(stored.meta[0].label, "标".repeat(24), "label 裁剪到 24 字符并去首尾空白");
  assert.equal(stored.meta[0].before, "值".repeat(120), "before 裁剪到 120 字符");
  assert.equal(stored.meta[0].after, "12345", "after 转成字符串");
  assert.equal(stored.meta[1].before, "", "空串保持空串（页面显示「（无）」）");
  assert.equal(stored.meta[1].after, "");
});

test("sanitizeMeta leaves the rest of the payload and the caller object untouched", () => {
  const payload = { quality: "ok", what_changed: "正文", changes: [{ page: "价格页" }], meta: "非法" };
  const cleaned = sanitizeMeta(payload);
  assert.equal(payload.meta, "非法", "不能改动推送端对象");
  assert.equal(Object.prototype.hasOwnProperty.call(cleaned, "meta"), false);
  assert.equal(cleaned.what_changed, "正文");
  assert.deepEqual(cleaned.changes, [{ page: "价格页" }]);
  // 没有 meta 键时原样返回，不额外复制，其它字段归一化结果不变。
  const plain = { quality: "ok", what_changed: "正文" };
  assert.equal(sanitizeMeta(plain), plain);
  assert.deepEqual(storedPayload(plain), plain);
});

test("sanitizeMeta does not change the 60000-char payload ceiling", () => {
  const outcome = normalizeEventDetailed({
    id: "web:chat:meta-big",
    slug: "web-chat-meta-big",
    source: "chat",
    kind: "page_change",
    level: 2,
    title: "超大 payload",
    changed_ts: NOW,
    payload: { what_changed: "正文", blob: "a".repeat(70_000), meta: [{ label: "版本", before: "a", after: "b" }] },
  }, NOW);
  assert.equal(outcome.event, null);
  assert.equal(outcome.reason, "payload too large");
});
