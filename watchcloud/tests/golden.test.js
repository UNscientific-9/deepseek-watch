// 站点「黄金基线」测试（第 4 批重写的安全绳）。
//
// 这套测试的目的：把当前 watchcloud 站点每条路由的响应状态码 + 响应体逐字节固化
// （ASSET_VERSION 是部署脚本生成的输入，单独占位，见下）。
// 以后重写 render.js / app.js / ingest.js 时，只要输出变了，这里就会红。
//
// 基线生成方式（本步之后的重写步骤严禁使用）：
//   UPDATE_GOLDEN=1 node --test tests/golden.test.js
//
// 注意：ASSET_VERSION 由部署脚本生成，基线里已替换成 __ASSET_VERSION__ 占位符；
// 版本号是否仍被正确拼进页面由 "asset version wiring" 用例单独保护。

import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import { after, test } from "node:test";
import assert from "node:assert/strict";

import { SOURCE_ORDER } from "../src/constants.js";
import { onRequest } from "../src/app.js";
import { ASSET_VERSION } from "../src/version.js";
import {
  EVENTS,
  FIXED_NOW,
  INGEST_BODY,
  SITE,
  STATUSES,
  createFixtureDb,
} from "./_fixtures.js";

const GOLDEN_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), "_golden");
const UPDATE_GOLDEN = process.env.UPDATE_GOLDEN === "1";
const REAL_DATE = Date;

// 页面里的「今天 / 昨天 / N 小时前」、状态页日期桶、healthz 时间、RSS 空 feed 的
// lastBuildDate 都必须可复现。替换 Date 构造器（无参时返回 FIXED_NOW），同时冻结
// Date.now()；只影响本测试进程，node --test 每个文件独立进程。
class FrozenDate extends REAL_DATE {
  constructor(...args) {
    if (args.length === 0) super(FIXED_NOW);
    else super(...args);
  }

  static now() {
    return FIXED_NOW;
  }
}

globalThis.Date = FrozenDate;
after(() => {
  globalThis.Date = REAL_DATE;
});

function slugOf(id) {
  const event = EVENTS.find((item) => item.id === id);
  assert.ok(event, `fixture event not found: ${id}`);
  return event.slug;
}

const PRICING_SLUG = slugOf("golden:docs:pricing");
const BANNER_SLUG = slugOf("golden:platform:banner");
const INTERNAL_SLUG = slugOf("golden:docs:internal");
const RELEASE_SLUG = slugOf("golden:harness:release");
const COMMIT_SLUG = slugOf("golden:harness:commit");
const APP_SLUG = slugOf("golden:app:android");

// 一条路由一个基线文件；name 同时是文件名（_golden/<name>.json）。
// 覆盖 app.js 注册的全部 GET 路由 + /internal/ingest 成功响应；未授权 / 方法错误 /
// 非法来源 404 由末尾的 routing guards 用例交叉断言，不额外占基线文件名额。
const ROUTES = [
  { name: "home", path: "/" },
  { name: "about", path: "/about" },
  { name: "subscribe", path: "/subscribe" },
  { name: "status", path: "/status" },
  { name: "healthz", path: "/healthz" },
  { name: "feed-all", path: "/feed.xml" },
  ...SOURCE_ORDER.map((source) => ({ name: `feed-${source}`, path: `/feed/${source}.xml` })),
  ...SOURCE_ORDER.map((source) => ({ name: `source-${source}`, path: `/source/${source}` })),
  { name: "event-detail-changes", path: `/e/${PRICING_SLUG}` },
  { name: "event-detail-no-changes", path: `/e/${BANNER_SLUG}` },
  { name: "event-detail-internal", path: `/e/${INTERNAL_SLUG}` },
  { name: "event-detail-dsh-release", path: `/e/${RELEASE_SLUG}` },
  { name: "event-detail-dsh-commit", path: `/e/${COMMIT_SLUG}` },
  { name: "event-detail-app-release", path: `/e/${APP_SLUG}` },
  { name: "event-changes-with-diff", path: `/e/${PRICING_SLUG}/changes` },
  { name: "event-changes-empty", path: `/e/${BANNER_SLUG}/changes` },
  { name: "sitemap", path: "/sitemap.xml" },
  { name: "robots", path: "/robots.txt" },
  { name: "not-found-path", path: "/no-such-page", expectStatus: 404 },
  {
    name: "ingest-accepted",
    path: "/internal/ingest",
    method: "POST",
    auth: true,
    body: JSON.stringify(INGEST_BODY),
  },
];

function buildRequest(route) {
  const method = route.method || "GET";
  const headers = { "cf-connecting-ip": `golden-${route.name}` };
  if (method === "POST") headers["content-type"] = "application/json";
  if (route.auth) headers.authorization = "Bearer golden-test-token";
  return new Request(`${SITE}${route.path}`, {
    method,
    headers,
    body: method === "POST" ? route.body : undefined,
  });
}

async function renderRoute(route) {
  const env = {
    DB: createFixtureDb(),
    INGEST_TOKEN: "golden-test-token",
    SITE_URL: SITE,
    // 让 feed 里的 D1 计数写入直接 await，不依赖 waitUntil 的异步回收。
    CF_PAGES_BRANCH: "local",
  };
  const response = await onRequest({
    request: buildRequest(route),
    env,
    waitUntil() {},
  });
  const bytes = Buffer.from(await response.arrayBuffer());
  const rawBody = new TextDecoder("utf-8", { ignoreBOM: true }).decode(bytes);
  // ASSET_VERSION 由 scripts/gen-version.mjs 在部署时生成，属于输入而不是渲染逻辑；
  // 基线里用占位符保存，避免一次合法部署就把所有 HTML 基线打红。版本号是否仍被
  // 正确拼进页面由下面的 "asset version wiring" 用例单独保护。
  const body = ASSET_VERSION ? rawBody.replaceAll(ASSET_VERSION, "__ASSET_VERSION__") : rawBody;
  return {
    name: route.name,
    path: route.path,
    method: route.method || "GET",
    status: response.status,
    contentType: response.headers.get("content-type"),
    body,
    bodySha256: createHash("sha256").update(body, "utf8").digest("hex"),
    rawBody,
  };
}

function bodyDiff(expected, actual) {
  const limit = Math.max(expected.length, actual.length);
  let index = 0;
  while (index < limit && expected[index] === actual[index]) index += 1;
  const start = Math.max(0, index - 200);
  return [
    `首个差异在字符 ${index}`,
    `期望上下文（前后各 200 字符）：${JSON.stringify(expected.slice(start, index + 200))}`,
    `实际上下文（前后各 200 字符）：${JSON.stringify(actual.slice(start, index + 200))}`,
  ].join("\n");
}

for (const route of ROUTES) {
  test(`golden: ${route.name}`, async () => {
    const actual = await renderRoute(route);
    const expectedStatus = route.expectStatus ?? 200;
    // 先确认路由本身没有落到 app.js 的 503 兜底：否则假 DB 一旦坏掉，
    // 基线会把错误页当成「正确输出」固化下来。
    assert.equal(
      actual.status,
      expectedStatus,
      `${route.name} 状态码异常（${actual.path} -> ${actual.status}）`,
    );

    const file = path.join(GOLDEN_DIR, `${route.name}.json`);
    if (UPDATE_GOLDEN) {
      fs.mkdirSync(GOLDEN_DIR, { recursive: true });
      const record = {
        name: actual.name,
        path: actual.path,
        method: actual.method,
        status: actual.status,
        contentType: actual.contentType,
        body: actual.body,
        bodySha256: actual.bodySha256,
      };
      fs.writeFileSync(file, `${JSON.stringify(record, null, 2)}\n`);
      return;
    }

    assert.ok(
      fs.existsSync(file),
      `缺少基线文件 ${path.relative(process.cwd(), file)}；确认输出无误后用 UPDATE_GOLDEN=1 生成`,
    );
    const expected = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.equal(actual.name, expected.name, `${route.name} 基线文件名不一致`);
    assert.equal(actual.path, expected.path, `${route.name} 路由路径变了（D37 要求 URL 不变）`);
    assert.equal(actual.method, expected.method, `${route.name} 请求方法变了`);
    assert.equal(actual.status, expected.status, `${route.name} 状态码变了`);
    assert.equal(actual.contentType, expected.contentType, `${route.name} Content-Type 变了`);
    assert.equal(
      actual.bodySha256,
      expected.bodySha256,
      `${route.name} 响应体字节哈希变了（ASSET_VERSION 已占位，其余内容必须逐字节一致）\n${bodyDiff(expected.body, actual.body)}`,
    );
    assert.equal(actual.body, expected.body, `${route.name} 响应体变了\n${bodyDiff(expected.body, actual.body)}`);
  });
}

// 路由守卫：不是独立的渲染输出，但 STEP-08 的 404 要求与 app.js 的方法限制
// 很容易在重写路由表时被静默删掉，这里用现有 404 基线做交叉断言。
test("golden: routing guards", async () => {
  const notFound = await renderRoute({ name: "guard-404-reference", path: "/no-such-page" });
  assert.equal(notFound.status, 404);
  for (const target of ["/source/nope", "/feed/nope.xml", "/e/no-such-event", "/e/no-such-event/changes"]) {
    const actual = await renderRoute({ name: `guard-${target.replaceAll("/", "-")}`, path: target });
    assert.equal(actual.status, 404, `${target} 必须是 404`);
    assert.equal(actual.bodySha256, notFound.bodySha256, `${target} 必须与 404 页面逐字节一致`);
  }

  const head = await renderRoute({ name: "guard-head-about", path: "/about", method: "HEAD" });
  assert.equal(head.status, 200, "HEAD 页面请求必须仍被接受");
  assert.match(String(head.contentType), /text\/html/);

  const post = await renderRoute({ name: "guard-post-about", path: "/about", method: "POST" });
  assert.equal(post.status, 405, "非 GET/HEAD 的页面请求必须返回 405");
  assert.equal(post.body, "Method Not Allowed");

  const unauthorized = await renderRoute({
    name: "guard-ingest-unauthorized",
    path: "/internal/ingest",
    method: "POST",
    body: "{}",
  });
  assert.equal(unauthorized.status, 401, "缺少 token 的 ingest 必须被拒绝");
  assert.deepEqual(JSON.parse(unauthorized.body), { ok: false, error: "unauthorized" });

  const ingestGet = await renderRoute({ name: "guard-ingest-get", path: "/internal/ingest" });
  assert.equal(ingestGet.status, 405, "GET /internal/ingest 必须返回 405");
  assert.equal(ingestGet.body, "Method Not Allowed");
});

// 基线把 ASSET_VERSION 替换成了占位符；这里单独确认资源版本号仍被拼进每个 HTML 页面。
test("golden: asset version wiring", async () => {
  const marker = `?v=${ASSET_VERSION}`;
  let htmlRoutes = 0;
  for (const route of ROUTES) {
    if ((route.method || "GET") !== "GET") continue;
    const actual = await renderRoute(route);
    if (!String(actual.contentType).startsWith("text/html")) continue;
    htmlRoutes += 1;
    const count = actual.rawBody.split(marker).length - 1;
    assert.equal(count, 4, `${route.name} 的 ?v= 资源版本号拼接数量变了`);
  }
  assert.ok(htmlRoutes >= 15, `HTML 路由数量异常：${htmlRoutes}`);
});

// STEP-08 要求夹具覆盖 0/1/2/3、6 个来源、有/无明细、ok/warn/error/unknown。
// 这里把要求本身钉住，避免以后改夹具时悄悄丢掉某个维度。
test("golden: fixture coverage", () => {
  assert.deepEqual([...new Set(EVENTS.map((event) => event.level))].sort(), [0, 1, 2, 3]);
  assert.deepEqual(
    [...new Set(EVENTS.map((event) => event.source))].sort(),
    [...SOURCE_ORDER].sort(),
  );
  assert.ok(EVENTS.some((event) => (event.changes || []).length > 0), "缺少带 changes 明细的事件");
  assert.ok(EVENTS.some((event) => !(event.changes || []).length), "缺少无 changes 明细的事件");
  assert.deepEqual(
    [...new Set(STATUSES.map((status) => status.status))].sort(),
    ["error", "ok", "unknown", "warn"],
  );
  for (const source of SOURCE_ORDER) {
    assert.ok(
      EVENTS.some((event) => event.source === source && event.level >= 1),
      `${source} 没有 ≥1 级事件，对应 feed 会为空并落到真实墙钟`,
    );
  }
});

// STEP-08 的硬约束：基线文件 ≤30 个、单个 ≤300KB；同时防止删路由后留下旧基线。
test("golden: baseline inventory", () => {
  const files = fs.readdirSync(GOLDEN_DIR).filter((name) => name.endsWith(".json")).sort();
  assert.ok(files.length <= 30, `基线文件超过 30 个：${files.length}`);
  assert.deepEqual(
    files,
    ROUTES.map((route) => `${route.name}.json`).sort(),
    "基线文件与 ROUTES 不一致（可能残留了已删路由的基线）",
  );
  for (const file of files) {
    const size = fs.statSync(path.join(GOLDEN_DIR, file)).size;
    assert.ok(size <= 300 * 1024, `${file} 超过 300KB：${size}`);
  }
});
