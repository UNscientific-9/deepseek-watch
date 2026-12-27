import test from "node:test";
import assert from "node:assert/strict";

import { onRequest } from "../src/app.js";

const SITE = "https://deepseek-watch.pages.dev";

// 最小 Cache API mock：只为验证"首访写缓存、二访命中、404/关闭不缓存"。
function fakeCache() {
  const store = new Map();
  return {
    store,
    async match(request) {
      const entry = store.get(request.url);
      return entry ? entry.clone() : undefined;
    },
    async put(request, response) {
      store.set(request.url, response.clone());
    },
  };
}

function call(path, { env = {}, waitUntil } = {}) {
  return onRequest({
    request: new Request(`${SITE}${path}`, { method: "GET" }),
    env,
    waitUntil: waitUntil || (() => {}),
  });
}

test("GET 页面首访写缓存、二访直接命中缓存（带 s-maxage）", async () => {
  const cache = fakeCache();
  globalThis.caches = { default: cache };
  try {
    const pending = [];
    const first = await call("/about", { waitUntil: (p) => pending.push(p) });
    assert.equal(first.status, 200);
    assert.match(first.headers.get("content-type") || "", /text\/html/);
    // 首次直接渲染的响应本身不带 s-maxage（s-maxage 只加在写进缓存的副本上）。
    assert.equal(first.headers.get("cache-control"), "public, max-age=60, stale-while-revalidate=300");
    await first.text();
    await Promise.all(pending);

    assert.equal(cache.store.size, 1, "应写入一份边缘缓存");
    const stored = cache.store.get(`${SITE}/about`);
    assert.ok(stored, "缓存条目应存在");
    assert.match(stored.headers.get("cache-control") || "", /s-maxage=\d+/);

    // 第二次请求命中缓存：返回的 cache-control 带 s-maxage（只有缓存副本才有）。
    const second = await call("/about", {});
    assert.equal(second.status, 200);
    assert.match(second.headers.get("cache-control") || "", /s-maxage=/);
    await second.text();
  } finally {
    delete globalThis.caches;
  }
});

test("404 页面不写入边缘缓存", async () => {
  const cache = fakeCache();
  globalThis.caches = { default: cache };
  try {
    const pending = [];
    const res = await call("/not-a-real-page", { waitUntil: (p) => pending.push(p) });
    assert.equal(res.status, 404);
    await res.text();
    await Promise.all(pending);
    assert.equal(cache.store.size, 0, "404 不应进入缓存");
  } finally {
    delete globalThis.caches;
  }
});

test("EDGE_CACHE_SECONDS=0 时整体关闭缓存", async () => {
  const cache = fakeCache();
  globalThis.caches = { default: cache };
  try {
    const pending = [];
    const res = await call("/about", {
      env: { EDGE_CACHE_SECONDS: "0" },
      waitUntil: (p) => pending.push(p),
    });
    assert.equal(res.status, 200);
    await res.text();
    await Promise.all(pending);
    assert.equal(cache.store.size, 0, "关闭时不应写缓存");
  } finally {
    delete globalThis.caches;
  }
});
