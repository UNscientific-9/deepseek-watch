// 响应契约测试：黄金基线只比对状态码 / content-type / body，**完全不比对响应头**。
// 也就是说缓存头、安全头、retry-after 这些改坏了，整套测试都不会红。这里把它们钉住。

import test from "node:test";
import assert from "node:assert/strict";

import { onRequest } from "../src/app.js";

const SITE = "https://deepseek-watch.pages.dev";
const SECURITY = {
  "content-security-policy":
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'",
  "referrer-policy": "no-referrer",
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "permissions-policy": "camera=(), microphone=(), geolocation=()",
  "cross-origin-opener-policy": "same-origin",
  "strict-transport-security": "max-age=31536000; includeSubDomains",
};

let seq = 0;

function env(overrides = {}) {
  return {
    DB: {
      prepare(sql) {
        // 只回答「有几条事件」与 meta；其余查询返回空，够渲染空站点。
        return {
          bind() {
            return { first: async () => null, all: async () => ({ results: [] }) };
          },
          first: async () => (sql.includes("COUNT(*) AS total FROM events") ? { total: 0 } : null),
          all: async () => ({ results: [] }),
        };
      },
    },
    INGEST_TOKEN: "test-token",
    SITE_URL: SITE,
    ...overrides,
  };
}

function failingEnv() {
  return {
    DB: {
      prepare() {
        throw new Error("D1 unavailable");
      },
    },
    INGEST_TOKEN: "test-token",
    SITE_URL: SITE,
  };
}

async function call(path, environment = env(), init = {}) {
  seq += 1;
  const request = new Request(SITE + path, {
    method: init.method || "GET",
    headers: { "cf-connecting-ip": "contract-" + seq, ...(init.headers || {}) },
  });
  const original = console.error;
  console.error = () => {};
  try {
    return await onRequest({ request, env: environment, waitUntil() {} });
  } finally {
    console.error = original;
  }
}

function assertSecurityHeaders(response, label) {
  for (const [name, value] of Object.entries(SECURITY)) {
    assert.equal(response.headers.get(name), value, label + " 缺少或改写安全头 " + name);
  }
}

test("HTML 页面：安全头齐全 + 200 缓存 60 秒", async () => {
  const response = await call("/about");
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "text/html; charset=utf-8");
  assert.equal(
    response.headers.get("cache-control"), "public, max-age=60, stale-while-revalidate=300");
  assertSecurityHeaders(response, "/about");
});

test("404：不缓存（避免刚出现的事件链接被旧 404 挡住）", async () => {
  const response = await call("/e/not-a-real-slug");
  assert.equal(response.status, 404);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assertSecurityHeaders(response, "404");
});

test("503：no-store + retry-after 60", async () => {
  const response = await call("/status", failingEnv());
  assert.equal(response.status, 503);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("retry-after"), "60");
  assertSecurityHeaders(response, "503");
});

test("XML 站点地图：安全头齐全 + 可缓存 1 小时", async () => {
  const response = await call("/sitemap.xml");
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "application/xml; charset=utf-8");
  assert.equal(response.headers.get("cache-control"), "public, max-age=3600");
  assertSecurityHeaders(response, "/sitemap.xml");
});

test("RSS：200 带 etag；带 If-None-Match 时返回 304 且头部一致", async () => {
  const first = await call("/feed.xml");
  assert.equal(first.status, 200);
  const etag = first.headers.get("etag");
  assert.ok(etag, "200 响应必须带 etag");
  assert.equal(first.headers.get("cache-control"), "no-store, max-age=0");
  assertSecurityHeaders(first, "/feed.xml");

  const second = await call("/feed.xml", env(), { headers: { "if-none-match": etag } });
  assert.equal(second.status, 304);
  assert.equal(second.headers.get("etag"), etag);
  assert.equal(second.headers.get("cache-control"), "no-store, max-age=0");
  assertSecurityHeaders(second, "/feed.xml 304");
  assert.equal(await second.text(), "");
});

test("405：非 GET/HEAD 请求被拒（含安全头）", async () => {
  const response = await call("/about", env(), { method: "POST" });
  assert.equal(response.status, 405);
  assert.equal(await response.text(), "Method Not Allowed");
  assertSecurityHeaders(response, "405");
});

test("非法来源的 feed / source 走 404，不能渲染成空页面", async () => {
  assert.equal((await call("/feed/notasource.xml")).status, 404);
  assert.equal((await call("/source/notasource")).status, 404);
});

test("尾部斜杠与重复斜杠与无斜杠等价", async () => {
  for (const path of ["/about/", "/about//"]) {
    const response = await call(path);
    assert.equal(response.status, 200, path);
  }
});
