// ingest.js 的上限契约测试。
//
// 这些 MAX_* 是站点的对外契约（推送端按同一预算分块），但原来的测试一条都没直接
// 覆盖它们的**数值**：把上限调大或调小，全套测试仍然全绿。这里用「刚好等于上限
// 通过、超一条被拒/被截断」的方式把关键数值钉死，不复制实现里的常量。

import test from "node:test";
import assert from "node:assert/strict";

import { handleIngest, normalizeEventDetailed } from "../src/ingest.js";

const NOW = 1763047866;

function fakeDb() {
  const statements = [];
  return {
    statements,
    DB: {
      prepare(sql) {
        return {
          bind(...args) {
            const statement = { sql, args };
            statements.push(statement);
            return {
              ...statement,
              first: async () => null,
              all: async () => ({ results: [] }),
            };
          },
        };
      },
      async batch() {},
    },
  };
}

function event(overrides = {}) {
  return {
    id: "docwatch:491",
    slug: "docwatch-491",
    source: "docs",
    kind: "docwatch",
    level: 3,
    title: "价格调整",
    summary: "输出价从 13.5 调到 15",
    impact: "成本上升",
    action: "检查预算",
    signal_count: 2,
    changed_ts: NOW - 60,
    detected_ts: NOW - 60,
    page_url: "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
    archive_url: "",
    evidence: ["价格行有变化"],
    payload: { changes: [] },
    ...overrides,
  };
}

function request(bodyText) {
  return new Request("https://deepseek-watch.pages.dev/internal/ingest", {
    method: "POST",
    headers: {
      authorization: "Bearer test-token",
      "content-type": "application/json",
    },
    body: bodyText,
  });
}

async function post(body, db = fakeDb()) {
  const response = await handleIngest(request(JSON.stringify(body)), {
    INGEST_TOKEN: "test-token",
    DB: db.DB,
  });
  return { response, payload: await response.json(), db };
}

test("MAX_EVENTS = 100：刚好 100 条接收，101 条整批拒绝", async () => {
  const hundred = Array.from({ length: 100 }, (_, index) =>
    event({ id: "docwatch:" + index, slug: "docwatch-" + index }));
  const ok = await post({ events: hundred });
  assert.equal(ok.response.status, 200);
  assert.equal(ok.payload.ok, true);

  const tooMany = [...hundred, event({ id: "docwatch:extra", slug: "docwatch-extra" })];
  const rejected = await post({ events: tooMany });
  assert.equal(rejected.response.status, 400);
  assert.equal(rejected.payload.error, "too many events");
});

test("MAX_STATUSES = 20：21 条状态整批拒绝", async () => {
  const status = (index) => ({ source: "docs", status: "ok", last_checked_ts: NOW - 60 - index });
  const ok = await post({ statuses: Array.from({ length: 20 }, (_, i) => status(i)) });
  assert.equal(ok.response.status, 200);

  const rejected = await post({ statuses: Array.from({ length: 21 }, (_, i) => status(i)) });
  assert.equal(rejected.response.status, 400);
  assert.equal(rejected.payload.error, "too many statuses");
});

test("MAX_BODY_BYTES = 4_000_000：刚好通过、多一个字节 413", async () => {
  // 必须双向钉：只测「超过」的话，把常量改小仍然恒真（原来是 4MiB+1，与常量的十进制口径也不一致）。
  const send = async (declared) => {
    const response = await handleIngest(
      new Request("https://deepseek-watch.pages.dev/internal/ingest", {
        method: "POST",
        headers: {
          authorization: "Bearer test-token",
          "content-type": "application/json",
          "content-length": String(declared),
        },
        body: "{}",
      }),
      { INGEST_TOKEN: "test-token", DB: fakeDb().DB },
    );
    return response.status;
  };
  assert.equal(await send(4_000_000), 200);
  assert.equal(await send(4_000_001), 413);
});

test("MAX_EVIDENCE = 20 / 单条 1000 字符", () => {
  const many = Array.from({ length: 21 }, (_, index) => "证据" + index);
  const stored = JSON.parse(normalizeEventDetailed(event({ evidence: many }), NOW).event.evidenceJson);
  assert.equal(stored.length, 20);
  assert.equal(stored[19], "证据19");

  const long = "x".repeat(1500);
  const clipped = JSON.parse(normalizeEventDetailed(event({ evidence: [long] }), NOW).event.evidenceJson);
  assert.equal(clipped[0].length, 1000);
});

test("MAX_CHANGE_GROUPS = 100 / 每组 8 条要点、单条 500 字符、备注 1000 字符", () => {
  const changes = Array.from({ length: 101 }, (_, index) => ({
    page: "https://example.test/" + index,
    level: 2,
    bullets: Array.from({ length: 9 }, () => "b".repeat(600)),
    note: "n".repeat(1200),
  }));
  const stored = normalizeEventDetailed(event({ changes_detail: changes }), NOW).event.changesDetail;
  assert.equal(stored.length, 100);
  const first = stored[0];
  assert.equal(JSON.parse(first.bulletsJson).length, 8);
  assert.equal(JSON.parse(first.bulletsJson)[0].length, 500);
  assert.equal(first.note.length, 1000);
});

test("MAX_DIFF_CHARS = 20000：超长 diff 截断并留痕", () => {
  const diff = "d".repeat(25_000);
  const change = normalizeEventDetailed(
    event({ changes_detail: [{ page: "https://example.test/a", level: 2, diff }] }), NOW,
  ).event.changesDetail[0];
  assert.equal(change.hasDiff, 1);
  assert.equal(Array.from(change.diff).length <= 20_000, true);
  assert.match(change.diff, /已截断，原文/);
  assert.ok(change.diffBytes > 20_000);
});

test("MAX_MODELS_IN_SNAPSHOT = 50：多出的模型被裁掉", async () => {
  const models = Array.from({ length: 51 }, (_, index) => ({ id: "model-" + index }));
  const { db } = await post({
    meta: { models_snapshot: { checked_at: "2026-12-02T00:00:00+08:00", models } },
  });
  // metaStatement 把白名单键拼进 SQL，值走绑定参数。
  const snapshotStatement = db.statements.find(
    (item) => item.sql.includes("INSERT INTO meta") && item.sql.includes("'models_snapshot'"));
  assert.ok(snapshotStatement, "应当写入 models_snapshot");
  const snapshot = JSON.parse(snapshotStatement.args[0]);
  assert.equal(snapshot.models.length, 50);
});

test("MAX_PUSH_META_ERRORS = 40：采集异常最多收 40 条", async () => {
  const collectionErrors = Array.from({ length: 41 }, (_, index) => "错误 " + index);
  const { db } = await post({ meta: { collection_errors: collectionErrors } });
  const statement = db.statements.find(
    (item) => item.sql.includes("INSERT INTO meta") && item.sql.includes("'collection_errors'"));
  assert.ok(statement, "应当写入 collection_errors");
  assert.equal(JSON.parse(statement.args[0]).length, 40);
});

test("MAX_MODELS_SNAPSHOT_CHARS = 60000：整块超限则不落库（不影响同批事件）", async () => {
  const models = Array.from({ length: 50 }, (_, index) => ({ id: "m" + index, note: "x".repeat(2000) }));
  const { response, db } = await post({
    meta: { models_snapshot: { checked_at: "2026-12-02T00:00:00+08:00", models } },
  });
  assert.equal(response.status, 200);
  const statement = db.statements.find(
    (item) => item.sql.includes("INSERT INTO meta") && item.sql.includes("'models_snapshot'"));
  assert.equal(statement, undefined, "超过 6 万字符的快照不能落库");
});

test("MAX_PUSH_META_ERROR_CHARS = 1000：单条采集异常截到 1000 字符", async () => {
  const { db } = await post({ meta: { collection_errors: ["e".repeat(1500)] } });
  const statement = db.statements.find(
    (item) => item.sql.includes("INSERT INTO meta") && item.sql.includes("'collection_errors'"));
  assert.ok(statement);
  assert.equal(JSON.parse(statement.args[0])[0].detail.length, 1000);
});

test("MAX_TOTAL_STATEMENTS = 500：刚好 500 条通过、501 条整批拒绝", async () => {
  // 每条事件 = 1 主行 + 1 DELETE + N 组 INSERT；再加 2 条 meta。
  // 99×3 组 + 1×1 组 → 99×5 + 1×3 + 2 = 500（刚好通过）；最后一条改 2 组 → 501（拒绝）。
  // 必须卡在这个边界上：原来写死 100 条×6 组 = 802 条，无论常量调成 500/600/700 都恒真。
  const build = (lastGroups) => Array.from({ length: 100 }, (_, index) =>
    event({
      id: "docwatch:" + index,
      slug: "docwatch-" + index,
      changes_detail: Array.from(
        { length: index === 99 ? lastGroups : 3 },
        (_, group) => ({ page: "https://example.test/" + group, level: 2 }),
      ),
    }));

  const atLimit = await post({ events: build(1) });
  assert.equal(atLimit.response.status, 200);
  assert.equal(atLimit.payload.statement_count, undefined);

  const overLimit = await post({ events: build(2) });
  assert.equal(overLimit.response.status, 400);
  assert.equal(overLimit.payload.error, "too many statements");
  assert.equal(overLimit.payload.statement_count, 501);
});

test("单个事件组超过 50 条语句时拆批发送，不整批 500", async () => {
  // 单事件最多 100 组明细（MAX_CHANGE_GROUPS），主行 1 + DELETE 1 + 100 INSERT = 102 条，
  // 超过拼批预算 50。修复前 runStatements 直接 throw → 整个请求 500，同批事件一起失败，
  // 重试还是同样失败（事件永久发不出去）。
  const db = fakeDb();
  const sizes = [];
  db.DB.batch = async (items) => { sizes.push(items.length); };
  const changes = Array.from({ length: 60 }, (_, index) => ({
    page: "https://example.test/" + index,
    level: 2,
  }));
  const { response, payload } = await post(
    { events: [event({ changes_detail: changes })] }, db);
  assert.equal(response.status, 200);
  assert.equal(payload.ok, true);
  assert.ok(sizes.length >= 2, "60 组明细必须拆成多批，实际：" + sizes.join(","));
  assert.ok(sizes.every((size) => size <= 50), "每批不超过 50 条：" + sizes.join(","));
});

test("signal_count 上限 100000：超限钳制，正常值保留，非法值回退 1", () => {
  assert.equal(normalizeEventDetailed(event({ signal_count: 1_000_000 }), NOW).event.signalCount, 100_000);
  assert.equal(normalizeEventDetailed(event({ signal_count: 100_000 }), NOW).event.signalCount, 100_000);
  assert.equal(normalizeEventDetailed(event({ signal_count: 82 }), NOW).event.signalCount, 82);
  assert.equal(normalizeEventDetailed(event({ signal_count: "abc" }), NOW).event.signalCount, 1);
  assert.equal(normalizeEventDetailed(event({ signal_count: -5 }), NOW).event.signalCount, 1);
  assert.equal(normalizeEventDetailed(event({ signal_count: Infinity }), NOW).event.signalCount, 1);
});
