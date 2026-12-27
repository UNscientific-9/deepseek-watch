import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { SOURCE_ORDER } from "../src/constants.js";
import { displayEventLevel, displayEventSummary, displayEventTitle, formatRelativeTime, kindLabel, renderAbout, renderDetail, renderEventChanges, renderHome, renderLlms, renderSitemap, renderSource, renderStatus } from "../src/render.js";

// 多个用例要检查同一份样式表，读一次即可（测试期间不会改动它）。
const SITE_CSS = readFileSync(new URL("../public/site.css", import.meta.url), "utf8");

const baseStatusArgs = {
  statuses: [],
  daily: [],
  eventDaily: [],
  totalEvents: 0,
  counts: {},
  lastIngest: 0,
  todayEvents: 0,
  siteUrl: "https://deepseek-watch.pages.dev",
};

test("kindLabel names DSH release and commit events", () => {
  assert.equal(kindLabel("dsh_release"), "DSH 发版");
  assert.equal(kindLabel("dsh_commit"), "DSH 提交");
});

test("kindLabel names App release events", () => {
  assert.equal(kindLabel("app_release"), "App 更新");
});

test("home hero source count comes from SOURCE_ORDER", () => {
  const html = renderHome({
    events: [],
    total: 0,
    totalAll: 0,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  const expected = String(SOURCE_ORDER.length).padStart(2, "0");
  assert.match(html, new RegExp(expected + "<span>个来源</span>"));
  assert.doesNotMatch(html, /05<span>个来源/);
});

test("detail page uses the final compact layout", () => {
  const event = {
    id: "detail-final-test",
    slug: "detail-final-test",
    source: "docs",
    kind: "docwatch",
    level: 2,
    levelLabel: "值得看",
    quality: "ok",
    title: "详情页定稿测试事件",
    summary: "这是一次用于验证详情页定稿的事件。",
    impact: "影响说明。",
    action: "建议说明。",
    signalCount: 1,
    changedTs: 1764500000,
    detectedTs: 1764500000,
    pageUrl: "https://api-docs.deepseek.com/",
    archiveUrl: "",
    evidence: ["证据一"],
    payload: { what_changed: "正文有更新。", analysis: { tldr_points: ["要点一。"] } },
  };
  const html = renderDetail({ event, previous: null, next: null, siteUrl: "https://deepseek-watch.pages.dev", changes: [] });
  assert.match(html, /class="page-main detail-page detail-final"/);
  assert.match(html, /class="detail-brief"/);
});

test("final detail styles keep the new TL;DR card and old body scale", () => {
  const css = SITE_CSS;
  assert.match(css, /\.detail-final \.detail-brief \{/);
  assert.match(css, /\.detail-final \.detail-brief ul\.tldr-list li \{[^}]*font-size: 17px/);
  assert.match(css, /\.detail-final \.detail-group p \{[^}]*font-size: 15px/);
  assert.doesNotMatch(css, /\.detail-final \.detail-group p \{[^}]*max-width/);
  assert.match(css, /details\.detail-section > summary\.section-head \{[^}]*justify-content: flex-start/);
  assert.match(css, /details\.detail-section > summary\.section-head > \.mono \{[^}]*margin-left: auto/);
});

test("App release detail shows platform sources and release notes without a TL;DR", () => {
  const html = renderDetail({
    event: {
      id: "app:android:2.10.0",
      slug: "app-android-release-2-10-0",
      source: "app",
      kind: "app_release",
      level: 1,
      levelLabel: "轻微",
      quality: "unknown",
      title: "DeepSeek App Android v2.10.0 更新",
      summary: "应用宝 2026-11-25；小米应用商店 2026-11-26；官方 APK 2026-11-25",
      impact: "DeepSeek 官方手机 App（Android）发布了 v2.10.0。",
      action: "打开应用商店查看更新说明。",
      signalCount: 3,
      changedTs: 1764075105,
      detectedTs: 1764075105,
      pageUrl: "https://sj.qq.com/appdetail/com.deepseek.chat",
      archiveUrl: "",
      evidence: [],
      payload: {
        platform: "android",
        version: "2.10.0",
        released_at: "2026-11-25T12:51:45Z",
        sources: [
          { key: "tencent", label: "应用宝", version: "2.10.0", released_at: "2026-11-25", url: "https://sj.qq.com/appdetail/com.deepseek.chat" },
          { key: "xiaomi", label: "小米应用商店", version: "2.10.0", released_at: "2026-11-26", url: "https://app.mi.com/details?id=com.deepseek.chat" },
          { key: "apk", label: "官方 APK", version: "", released_at: "2026-11-25T12:51:45Z", url: "https://download.deepseek.com/apk/deepseek.apk" },
        ],
        notes: [],
      },
    },
    previous: null,
    next: null,
    changes: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /手机 App \/ App 更新/);
  assert.match(html, /Android/);
  assert.match(html, /应用宝/);
  assert.match(html, /2026-11-25/);
  assert.match(html, /官方 APK/);
  assert.match(html, /平台数/);
  assert.doesNotMatch(html, /省流 \/ TL;DR/);
});

test("DSH release detail copies the complete release note without a TL;DR", () => {
  const html = renderDetail({
    event: {
      id: "dsh:release:0.2.3-alpha.2",
      slug: "dsh-release-0-2-3-alpha-2",
      source: "harness",
      kind: "dsh_release",
      level: 3,
      levelLabel: "重要",
      quality: "unknown",
      title: "DSH 新版本 v0.2.3-alpha.2",
      summary: "官方更新日志共 3 条。",
      impact: "DeepSeek Harness（DSH）发布了新版本。",
      action: "打开 GitHub 发版说明查看完整变更。",
      signalCount: 3,
      changedTs: 1763047866,
      detectedTs: 1763047866,
      pageUrl: "https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.2.3-alpha.2",
      archiveUrl: "",
      evidence: ["新增功能 A", "修复问题 B"],
      payload: {
        version: "0.2.3-alpha.2",
        tag: "dsh-v0.2.3-alpha.2",
        notes: ["新增功能 A", "新增功能 B", "修复问题 C"],
        release_note: {
          blocks: [
            { type: "heading", text: "新增功能" },
            { type: "bullet", text: "新增功能 A" },
            { type: "bullet", text: "新增功能 B" },
            { type: "heading", text: "问题修复" },
            { type: "bullet", text: "修复问题 C" },
          ],
        },
        desktop_channels: ["stable"],
        signals: ["npm", "github_release", "desktop:stable"],
        desktop_release_dates: { stable: "2026-11-18T10:15:27Z" },
        desktop_files: { stable: { url: "https://download.deepseek.com/dsh-desk/bin/win-x64/stable/deepseek-harness-0.2.2-rc.5-win-x64.exe", size: 299594368, sha512: "abc" } },
        backfill: false,
        what_changed: "## 新增功能\n- 新增功能 A\n- 新增功能 B\n## 问题修复\n- 修复问题 C",
      },
    },
    previous: null,
    next: null,
    changes: [
      {
        idx: 0,
        page: "Release dsh-v0.2.3-alpha.2",
        level: 3,
        isAsset: false,
        isError: false,
        noise: false,
        hasDiff: false,
        diffBytes: 0,
        bullets: ["新增功能 A", "修复问题 B"],
        diff: "",
        note: "https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.2.3-alpha.2",
      },
    ],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /Harness \/ DSH 发版/);
  assert.match(html, /v0\.2\.3-alpha\.2/);
  assert.match(html, /重要/);
  assert.match(html, /说明条数/);
  assert.match(html, /更新日志 \/ RELEASE NOTES/);
  assert.match(html, /3 条/);
  assert.match(html, /新增功能 A/);
  assert.match(html, /新增功能 B/);
  assert.match(html, /修复问题 C/);
  assert.match(html, /桌面端发布时间 \/ DESKTOP/);
  assert.match(html, /2026-11-18/);
  assert.match(html, /下载安装包/);
  assert.match(html, /<h3 class="release-note-heading">新增功能<\/h3>/);
  assert.doesNotMatch(html, /省流 \/ TL;DR/);
  assert.doesNotMatch(html, /变化明细 \/ DETAILS/);
  assert.doesNotMatch(html, /查看全部变化摘要/);
});

test("DSH commit detail hides the TL;DR but keeps the commit details", () => {
  const html = renderDetail({
    event: {
      id: "dsh:commits:841f76d3c51966375ebed9b25512ebce4ac02079",
      slug: "dsh-commits-841f76d3c51966375ebed9b25512ebce4ac02079",
      source: "harness",
      kind: "dsh_commit",
      level: 1,
      levelLabel: "轻微",
      quality: "unknown",
      title: "DSH 仓库新增 100 个提交（含 v0.2.3-alpha.3 发版准备）",
      summary: "841f76d3 Merge pull request #9462 from deepseek-harness/worktree-release-dsh-0.2.3-alpha.3；bb64ccbb release(dsh): 0.2.3-alpha.3；",
      impact: "DSH 仓库 master 出现新提交，通常说明正在准备下一个版本。",
      action: "打开 GitHub 查看提交详情。",
      signalCount: 100,
      changedTs: 1795866037,
      detectedTs: 1795869926,
      pageUrl: "https://github.com/deepseek-ai/deepseek-harness/compare/0daacca...841f76d3",
      archiveUrl: "",
      evidence: ["841f76d3 Merge pull request #9462", "bb64ccbb release(dsh): 0.2.3-alpha.3"],
      payload: {
        count: 100,
        commits: [
          { sha: "841f76d3c51966375ebed9b25512ebce4ac02079", short: "841f76d3", title: "Merge pull request #9462 from deepseek-harness/worktree-release-dsh-0.2.3-alpha.3", updated: "2026-11-28T11:40:37Z", url: "https://github.com/deepseek-ai/deepseek-harness/commit/841f76d3c51966375ebed9b25512ebce4ac02079" },
          { sha: "bb64ccbbf1961926ea452b0f63447514b8cfa474", short: "bb64ccbb", title: "release(dsh): 0.2.3-alpha.3", updated: "2026-11-28T11:21:12Z", url: "https://github.com/deepseek-ai/deepseek-harness/commit/bb64ccbbf1961926ea452b0f63447514b8cfa474" },
        ],
        what_changed: "841f76d3 Merge pull request #9462 from deepseek-harness/worktree-release-dsh-0.2.3-alpha.3；bb64ccbb release(dsh): 0.2.3-alpha.3；",
      },
    },
    previous: null,
    next: null,
    changes: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /Harness \/ DSH 提交/);
  assert.match(html, /变化明细 \/ DETAILS/);
  assert.match(html, /841f76d3/);
  assert.doesNotMatch(html, /省流 \/ TL;DR/);
});

test("DSH release without a release note only says it is released", () => {
  const html = renderDetail({
    event: {
      id: "dsh:release:0.2.3-alpha.3",
      slug: "dsh-release-0-2-3-alpha-3",
      source: "harness",
      kind: "dsh_release",
      level: 3,
      levelLabel: "重要",
      quality: "unknown",
      title: "DSH v0.2.3-alpha.3 发布",
      summary: "",
      impact: "",
      action: "打开 GitHub 发版说明查看完整变更。",
      signalCount: 1,
      changedTs: 1763047866,
      detectedTs: 1763047866,
      pageUrl: "https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.2.3-alpha.3",
      archiveUrl: "",
      evidence: [],
      payload: { version: "0.2.3-alpha.3", notes: [], signals: ["github_release"], backfill: false },
    },
    previous: null,
    next: null,
    changes: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /发布状态 \/ RELEASE/);
  assert.match(html, /已发布/);
  assert.doesNotMatch(html, /省流 \/ TL;DR/);
  assert.doesNotMatch(html, /没有额外说明/);
  assert.doesNotMatch(html, /更新日志 \/ RELEASE NOTES/);
});

test("status history renders 14 cells per source and marks abnormal checks orange", () => {
  const html = renderStatus({
    ...baseStatusArgs,
    statusHistory: {
      chat: [
        { status: "ok", checkedTs: 1763047866, detail: "" },
        { status: "warn", checkedTs: 1763051466, detail: "抓取超时" },
      ],
    },
  });
  assert.match(html, /最近 14 次巡检/);
  assert.match(html, /history-cell is-warn/);
  assert.match(html, /history-cell is-ok/);
  assert.equal((html.match(/history-cell /g) || []).length, 14 * SOURCE_ORDER.length);
});

test("status page and home switch to STALE when pushes stop", () => {
  const lastCheckedTs = 1763047866;
  const nowTs = lastCheckedTs + 36 * 60;
  const statuses = [{ source: "chat", status: "ok", lastCheckedTs, lastSuccessTs: lastCheckedTs, detail: "" }];

  const statusHtml = renderStatus({ ...baseStatusArgs, statuses, nowTs });
  assert.match(statusHtml, /数据已停更/);
  assert.match(statusHtml, /已经 36 分钟没有新数据/);

  const homeHtml = renderHome({
    events: [],
    total: 0,
    totalAll: 0,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses,
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
    nowTs,
  });
  assert.match(homeHtml, /STALE/);
  assert.match(homeHtml, /status-strip is-stale/);
});

test("level filter and pagination keep the active search keyword", () => {
  const event = {
    id: "chat:1",
    slug: "chat-1",
    source: "chat",
    kind: "page_change",
    level: 2,
    levelLabel: "值得看",
    title: "额度提示变化",
    summary: "提示文案更新",
    impact: "",
    action: "",
    signalCount: 1,
    changedTs: 1763047866,
    detectedTs: 1763047866,
    pageUrl: "https://chat.deepseek.com",
    archiveUrl: "",
    evidence: [],
    payload: {},
    searchText: "",
  };
  const html = renderHome({
    events: [event],
    total: 45,
    totalAll: 45,
    limit: 20,
    offset: 0,
    q: "pricing",
    activeSource: "",
    activeLevel: "3",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  // 切换级别时必须保留 q；翻页链接也必须保留 q + level。
  assert.match(html, /href="\/\?q=pricing&amp;level=3"/);
  assert.match(html, /href="\/\?q=pricing&amp;level=3&amp;page=2"/);
  // 每条记录的箭头链接要有可区分的无障碍名称。
  assert.match(html, /aria-label="打开详情：额度提示变化"/);
});

test("source navigation keeps the active keyword and level", () => {
  const html = renderSource({
    source: "harness",
    events: [],
    total: 0,
    limit: 20,
    offset: 0,
    activeLevel: "3",
    q: "dsh",
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  // 切换来源时不能静默丢掉另外两个筛选条件。
  assert.match(html, /href="\/source\/docs\?q=dsh&amp;level=3"/);
  assert.match(html, /href="\/\?q=dsh&amp;level=3"/);
  // 当前来源本身也保留同样的条件。
  assert.match(html, /href="\/source\/harness\?q=dsh&amp;level=3"/);
});

test("fingerprint source page renders the current model catalog", () => {
  const html = renderSource({
    source: "fingerprint",
    events: [],
    total: 0,
    limit: 20,
    offset: 0,
    activeLevel: "",
    q: "",
    statuses: [],
    counts: { fingerprint: 0 },
    siteUrl: "https://deepseek-watch.pages.dev",
    modelsSnapshot: {
      checked_at: "2026-11-16T10:50:00Z",
      catalog_available: true,
      models: [
        {
          id: "deepseek-v4-pro",
          fingerprint: "d400d062347a13495558bb956f2a0a0c",
          fingerprint_checked_at: "2026-11-16T10:50:00Z",
          first_seen: "2026-11-16T10:50:00Z",
          in_catalog: true,
        },
      ],
      last_change: {
        at: new Date(Date.now() - 3600 * 1000).toISOString(),
        added: ["deepseek-v4-pro"],
        removed: [],
      },
    },
  });
  assert.match(html, /当前模型目录/);
  assert.match(html, /deepseek-v4-pro/);
  // 2026-12-11 R18：价格页版本列已下线（价格页由 docs.pages 监控），不再有版本号。
  assert.doesNotMatch(html, /价格页版本/);
  assert.match(html, /NEW/);
  assert.match(html, /最近一次目录变化/);
  assert.match(html, /目录来自官方/);
  assert.match(html, /模型目录每 5 分钟/);
  assert.doesNotMatch(html, /不消耗 token/);
});

test("other source pages do not render the model catalog", () => {
  const html = renderSource({
    source: "chat",
    events: [],
    total: 0,
    limit: 20,
    offset: 0,
    activeLevel: "",
    q: "",
    statuses: [],
    counts: { chat: 0 },
    siteUrl: "https://deepseek-watch.pages.dev",
    modelsSnapshot: {
      catalog_available: true,
      models: [{ id: "deepseek-v4-pro" }],
    },
  });
  assert.doesNotMatch(html, /当前模型目录/);
});

test("about page no longer renders the colophon sidebar", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  assert.doesNotMatch(html, /COLOPHON/);
  assert.match(html, /这里记录 DeepSeek 文档、网页、手机 App 和模型指纹的变化/);
  assert.match(html, /一个一起看信号的/);
  assert.match(html, /id="qq"/);
});

test("layout includes the theme toggle and early theme script", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  assert.match(html, /data-theme-toggle/);
  assert.match(html, /src="\/theme\.js\?v=/);
  assert.match(html, /name="color-scheme"/);
});

test("layout no longer includes the retired first-party usage script", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  assert.doesNotMatch(html, /\/usage\.js/);
});

test("layout does not include any analytics snippet", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  assert.doesNotMatch(html, /beacon\.min\.js/);
});

test("header shows the public QQ group entry", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  assert.match(html, /class="qq-button"/);
  assert.match(html, /QQ 群聊 · 复制群号/);
  assert.match(html, /721260245/);
});

test("footer no longer shows site version and commit", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  // 线上页面不再标注版本号 / commit，避免每次部署都暴露构建信息。
  assert.doesNotMatch(html, /footer-version/);
  assert.doesNotMatch(html, /v\d+\.\d+\.\d+ · [0-9a-f]{7}/);
});

test("home title contains search-friendly keywords", () => {
  const html = renderHome({
    events: [],
    total: 0,
    totalAll: 0,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /<title>DeepSeek 更新与文档变化监控 · DeepSeek 观测站<\/title>/);
});

test("layout includes social metadata and website structured data", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  assert.match(html, /property="og:title"/);
  assert.match(html, /property="og:description"/);
  assert.match(html, /name="twitter:card" content="summary_large_image"/);
  assert.match(html, /property="og:image" content="https:\/\/deepseek-watch\.pages\.dev\/og-image\.png"/);
  assert.match(html, /name="twitter:image"/);
  assert.match(html, /rel="sitemap"/);
  assert.match(html, /"@type":"WebSite"/);
});

test("detail page includes article metadata and structured data", () => {
  const html = renderDetail({
    event: {
      slug: "docwatch-1",
      source: "docs",
      kind: "update",
      level: 2,
      title: "测试标题",
      summary: "测试摘要",
      impact: "影响说明",
      action: "建议动作",
      signalCount: 1,
      changedTs: 1763047866,
      detectedTs: 1763051466,
      payload: { model: "example-model-a" },
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(html, /解读模型/);
  assert.doesNotMatch(html, /example-provider-ai\/example-model-a/);
  assert.match(html, /property="og:type" content="article"/);
  assert.match(html, /property="article:published_time"/);
  assert.match(html, /"@type":"Article"/);
  assert.match(html, /"headline":"测试标题"/);
});

test("detail page shows the tldr first and never renders diff bodies", () => {
  const html = renderDetail({
    event: {
      slug: "docwatch-tldr",
      source: "docs",
      kind: "docwatch",
      level: 3,
      title: "价格调整",
      summary: "价格页输出价从 13.5 涨到 15 元/百万 tokens，输入价没变。",
      impact: "成本 +11%",
      action: "检查预算",
      signalCount: 1,
      changedTs: 1763047866,
      payload: {
        what_changed: "价格表输出价 13.50 → 15.00 元（高峰），输入价 4 元未动。",
        model_note: "规则判 3 级没问题",
        changes: [
          {
            page: "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
            level: 3,
            noise: false,
            has_diff: true,
            diff_bytes: 120,
            bullets: ["输出价 13.5 → 15"],
            // 旧事件可能仍带着 diff：详情页必须不展示。
            diff: "－旧内容\n＋新内容",
            note: "价格页",
          },
        ],
      },
      evidence: ["evidence 1"],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /省流 \/ TL;DR/);
  assert.match(html, /价格页输出价从 13\.5 涨到 15 元\/百万 tokens，输入价没变/);
  assert.match(html, /变化明细 \/ DETAILS/);
  assert.match(html, /按原始记录整理，未做结构化解读/);
  assert.match(html, /价格表输出价 13\.50 → 15\.00 元（高峰），输入价 4 元未动。/);
  assert.doesNotMatch(html, /class="detail-tldr"/);
  // 没有 event_changes 行时不给对比入口，避免点进去是空页面（P2-49）。
  assert.doesNotMatch(html, /查看完整对比/);
  // 摘要来自 payload.changes，对比页来自 event_changes，不能逐行生成 #change-N。
  assert.doesNotMatch(html, /changes#change-\d/);
  assert.doesNotMatch(html, /<pre class="diff">/);
  assert.doesNotMatch(html, /－旧内容/);
  assert.doesNotMatch(html, /＋新内容/);
});

test("detail page refuses non-http(s) links from legacy payload URLs", () => {
  const dsh = renderDetail({
    event: eventFixture({
      kind: "dsh_release",
      source: "harness",
      payload: {
        version: "1.0.0",
        desktop_channels: ["win-x64:stable", "mac-arm64:stable"],
        desktop_release_dates: {
          "win-x64:stable": "2026-12-01",
          "mac-arm64:stable": "2026-12-01",
        },
        desktop_files: {
          "win-x64:stable": { url: "javascript:alert(1)", size: 100 },
          "mac-arm64:stable": { url: "https://download.deepseek.com/dsh.dmg", size: 100 },
        },
      },
    }),
    previous: null,
    next: null,
    changes: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(dsh, /href="javascript:/i);
  assert.match(dsh, /href="https:\/\/download\.deepseek\.com\/dsh\.dmg"/);

  const app = renderDetail({
    event: eventFixture({
      kind: "app_release",
      source: "app",
      payload: {
        platform: "android",
        version: "2.10.0",
        sources: [
          { label: "应用宝", version: "2.10.0", url: "javascript:alert(1)" },
          { label: "官网", version: "2.10.0", url: "https://example.com/app" },
        ],
        notes: [],
      },
    }),
    previous: null,
    next: null,
    changes: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(app, /href="javascript:/i);
  assert.match(app, /<strong>应用宝<\/strong>/);
  assert.match(app, /href="https:\/\/example\.com\/app"/);

  const detail = renderDetail({
    event: eventFixture({
      pageUrl: "javascript:alert(1)",
      archiveUrl: "data:text/html,<script>alert(1)</script>",
    }),
    previous: null,
    next: null,
    changes: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(detail, /href="javascript:/i);
  assert.doesNotMatch(detail, /href="data:/i);
  assert.doesNotMatch(detail, /打开原始页面|查看归档快照/);
});

test("structured docs analysis renders two-tier brief and hides model diagnostics", () => {
  const html = renderDetail({
    event: {
      slug: "docwatch-structured",
      source: "docs",
      kind: "docwatch",
      level: 3,
      title: "4 个接口文档删去联网搜索「计费」措辞，站点重建",
      summary: "create-chat-completion 与 create-completion 页：联网工具返回说明由「计费的搜索与抓取次数」改为「搜索与抓取的次数」",
      action: "无需操作",
      signalCount: 82,
      changedTs: 1763047866,
      payload: {
        what_changed: "旧字段仍在，供回退使用。",
        model_note: "EACCES / BRIEF.md / manifest.json 这些内部诊断不能出现。",
        analysis: {
          headline: "服务端搜索抓取改免费，直调 Search/Fetch 仍按次计费",
          tldr: "价格页和服务端搜索计费口径调整。",
          tldr_points: ["服务端搜索与抓取不再单独计费。", "直接调用 Search / Fetch API 仍按成功请求收费。"],
          overview: "本轮 11 个页面围绕计费口径调整。",
          sections: [
            {
              title: "价格页：计价项改名",
              paragraphs: ["价格页把两个计价项改成 Search API 与 Fetch API，图片搜索独立计价行删除。"],
            },
            {
              title: "接入指南：一免一收",
              paragraphs: ["Claude Code 的 Web Search 不再计费。", "Codex Alpha Search 继续按成功请求收费。"],
            },
          ],
          action: "无需操作；直接调用 API 的用户核对账单。",
          degraded: false,
        },
      },
      evidence: ["价格页 diff"],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /省流 \/ TL;DR/);
  assert.match(html, /服务端搜索与抓取不再单独计费/);
  assert.match(html, /详细分析 \/ FULL ANALYSIS/);
  assert.match(html, /价格页：计价项改名/);
  assert.match(html, /接入指南：一免一收/);
  assert.match(html, /建议 \/ ACTION/);
  assert.match(html, /class="detail-group"/);
  assert.doesNotMatch(html, /MODEL NOTE/);
  assert.doesNotMatch(html, /EACCES/);
  assert.doesNotMatch(html, /BRIEF\.md/);
  assert.doesNotMatch(html, /WHAT CHANGED \/ 发生了什么/);
  assert.doesNotMatch(html, /class="detail-tldr"/);
  assert.match(html, /<details class="detail-section detail-full" open>/);
});

test("structured analysis degraded state shows a reader-facing caveat", () => {
  const html = renderDetail({
    event: {
      slug: "docwatch-structured-degraded",
      source: "docs",
      kind: "docwatch",
      level: 2,
      title: "测试",
      summary: "测试摘要",
      signalCount: 1,
      changedTs: 1763047866,
      payload: {
        analysis: {
          headline: "测试",
          tldr: "测试",
          tldr_points: ["测试要点。"],
          overview: "",
          sections: [{ title: "测试主题", paragraphs: ["测试段落。"] }],
          action: "无需操作",
          degraded: true,
        },
      },
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /本条结论依据有限，建议对照原文核实/);
});

test("structured analysis escapes section text", () => {
  const html = renderDetail({
    event: {
      slug: "docwatch-structured-xss",
      source: "docs",
      kind: "docwatch",
      level: 2,
      title: "测试",
      summary: "测试",
      signalCount: 1,
      changedTs: 1763047866,
      payload: {
        analysis: {
          tldr_points: ["<img src=x onerror=alert(1)>"],
          sections: [{ title: "<script>alert(2)</script>", paragraphs: ["<b>段落</b>"] }],
          action: "<b>点击</b>",
        },
      },
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(html, /<img src=x/);
  assert.doesNotMatch(html, /<script>alert/);
  assert.match(html, /&lt;img src=x/);
  assert.match(html, /&lt;script&gt;alert/);
});

test("detail page prefers real change groups over raw commit/assets summary", () => {
  const html = renderDetail({
    event: {
      slug: "web-platform-test",
      source: "platform",
      kind: "page_change",
      level: 3,
      title: "平台控制台更新",
      summary: "测试摘要",
      impact: "影响",
      action: "无需操作",
      signalCount: 2,
      changedTs: 1763047866,
      payload: {
        changes: [
          { kind: "commit", old: "0c1d152c", new: "21066fbf" },
          { kind: "assets", added: ["https://x/main.new.js"], removed: ["https://x/main.old.js"], changed: [] },
        ],
      },
      evidence: ["前端版本：0c1d152c → 21066fbf"],
    },
    changes: [
      { page: "版本与构建", bullets: ["commit：0c1d152c → 21066fbf"], isAsset: false },
      { page: "语言包", bullets: ["核对到 1 个语言包分片"], isAsset: false },
      { page: "资源核对", bullets: ["资源清单 323 个：新增 1，移除 1，内容变化 1"], isAsset: true },
    ],
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /3 条摘要/);
  assert.match(html, /版本与构建/);
  assert.match(html, /语言包/);
  assert.match(html, /资源核对/);
  assert.doesNotMatch(html, /没有文字摘要/);
  // 没有 diff 的 event_changes 只能叫「变化摘要」，不能承诺完整对比（P2-48）。
  assert.match(html, /查看全部变化摘要/);
  assert.doesNotMatch(html, /查看完整对比/);
});

test("detail page shows only TL;DR when summary and detail are the same sentence", () => {
  const html = renderDetail({
    event: {
      slug: "docwatch-old",
      source: "docs",
      kind: "docwatch",
      level: 1,
      title: "旧事件",
      summary: "这是旧的省流回退内容",
      signalCount: 1,
      changedTs: 1763047866,
      payload: {},
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /省流 \/ TL;DR/);
  assert.match(html, /这是旧的省流回退内容/);
  // 省流和唯一一段详情逐字相同：不再让读者读两遍，也不渲染空的 DETAILS。
  assert.doesNotMatch(html, /变化明细 \/ DETAILS/);
  assert.doesNotMatch(html, /详细分析 \/ FULL ANALYSIS/);
  assert.doesNotMatch(html, /class="detail-tldr"/);
  // 没有目录就不渲染底部按钮。
  assert.doesNotMatch(html, /查看完整对比/);
});

test("changes page renders diffs, expands substantive groups and is noindex,follow", () => {
  const html = renderEventChanges({
    event: {
      slug: "docwatch-changes",
      source: "docs",
      kind: "docwatch",
      level: 3,
      title: "价格调整",
      changedTs: 1763047866,
    },
    changes: [
      {
        idx: 0,
        page: "https://example.com/pricing",
        level: 3,
        noise: false,
        hasDiff: true,
        diffBytes: 2048,
        bullets: ["输出价变化"],
        diff: "－旧内容\n＋新内容",
        note: "价格页",
      },
      {
        idx: 1,
        page: "https://example.com/assets/main.js",
        level: 0,
        noise: true,
        hasDiff: true,
        diffBytes: 300,
        bullets: [],
        diff: "－hash a\n＋hash b",
        note: "",
      },
    ],
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /<meta name="robots" content="noindex,follow">/);
  // 默认全部折叠：一进来不展开，用户自己点开
  assert.match(html, /<details class="change change-group" id="change-0">/);
  assert.match(html, /<details class="change change-group" id="change-1">/);
  assert.doesNotMatch(html, /id="change-0" open/);
  assert.doesNotMatch(html, /id="change-1" open/);
  // 折叠行就带增删行数，绿加红减，不用展开就能看到规模
  assert.match(html, /<b class="diff-stat-add">\+1<\/b>/);
  assert.match(html, /<b class="diff-stat-del">-1<\/b>/);
  // 标签、大小与增删行数分组渲染，右对齐的统计不随左侧网址长度漂移
  assert.match(html, /<span class="change-meta"><span class="change-tags"><span class="change-kind">有对比<\/span><span class="change-size mono">2\.0 KB<\/span><\/span><span class="diff-stat">/);
  // 左右对照：左原文（删除）右新内容（新增），行内只高亮真正变了的那一小段
  assert.match(html, /<div class="diff-cell is-del"><mark class="diff-mark">旧<\/mark>内容<\/div>/);
  assert.match(html, /<div class="diff-cell is-add"><mark class="diff-mark">新<\/mark>内容<\/div>/);
  // 改动是重建出来的，页面要有声明
  assert.match(html, /改前改后由采集到的文本差异重建/);
  assert.match(html, /2 组 · 1 组有实质对比/);
  assert.match(html, /展开全部 2 组/);
  assert.match(html, /2\.0 KB/);
  assert.match(html, /价格页/);
});

test("changes page with all=1 expands noise groups and flips the toggle", () => {
  const html = renderEventChanges({
    event: {
      slug: "docwatch-all",
      source: "docs",
      kind: "docwatch",
      level: 0,
      title: "重建",
      changedTs: 1763047866,
    },
    changes: [
      { idx: 0, page: "a", level: 0, noise: false, hasDiff: true, diff: "＋x", note: "" },
    ],
    siteUrl: "https://deepseek-watch.pages.dev",
    showAll: true,
  });
  assert.match(html, /id="change-0" open/);
  assert.match(html, /全部收起/);
  assert.match(html, /href="\/e\/docwatch-all\/changes"/);
});

test("changes page shows a friendly empty state", () => {
  const html = renderEventChanges({
    event: {
      slug: "docwatch-empty",
      source: "docs",
      kind: "docwatch",
      level: 2,
      title: "没有明细",
      changedTs: 1763047866,
    },
    changes: [],
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /该事件暂无对比明细。/);
  assert.match(html, /href="\/e\/docwatch-empty"/);
  assert.doesNotMatch(html, /change-stack"><details/);
});

test("legacy python-list diff renders as side-by-side cells on the changes page", () => {
  const html = renderEventChanges({
    event: {
      slug: "docwatch-legacy",
      source: "docs",
      kind: "update",
      level: 2,
      title: "旧事件",
      changedTs: 1763047866,
    },
    changes: [
      {
        idx: 0,
        page: "https://example.com",
        level: 2,
        noise: false,
        hasDiff: true,
        bullets: [],
        diff: "['－旧内容', '＋新内容']",
        note: "",
      },
    ],
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /<div class="diff-cell is-del"><mark class="diff-mark">旧<\/mark>内容<\/div>/);
  assert.match(html, /<div class="diff-cell is-add"><mark class="diff-mark">新<\/mark>内容<\/div>/);
  assert.doesNotMatch(html, /\[&#39;－旧内容/);
});

test("split diff keeps unmatched lines on one side and flags wholesale rewrites", () => {
  const html = renderEventChanges({
    event: {
      slug: "docwatch-mixed",
      source: "docs",
      kind: "docwatch",
      level: 2,
      title: "增减不配对",
      changedTs: 1763047866,
    },
    changes: [
      {
        idx: 0,
        page: "https://example.com/page",
        level: 2,
        noise: false,
        hasDiff: true,
        bullets: [],
        diff: "－输出价 13.50 元\n＋输出价 15.00 元\n＋工具调用费 5 元/千次",
        note: "",
      },
      {
        idx: 1,
        page: "https://example.com/rewrite",
        level: 2,
        noise: false,
        hasDiff: true,
        bullets: [],
        diff: "－完全不同的旧内容\n＋另起炉灶的新写法",
        note: "",
      },
    ],
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  // 第一组：前两行按相似度配上，第三行只在新内容一侧，左侧留空
  assert.match(html, /<div class="diff-cell diff-empty" aria-hidden="true"><\/div><div class="diff-cell is-add">/);
  assert.match(html, /<b class="diff-stat-add">\+2<\/b>/);
  assert.match(html, /<b class="diff-stat-del">-1<\/b>/);
  // 第二组：两边差太多，配不上就不硬配，明确标注未做逐行配对
  assert.match(html, /class="diff-note"/);
  assert.match(html, /未做逐行配对/);
});

// 只展示真正改动的 +/- 行：上下文行是 unified diff 为定位补的，全渲染出来会把改动淹掉。
// 下面四条用例覆盖「带上下文 / 只有删除 / 只有新增 / 空 diff」四种形态。
function renderSingleChangeDiff(diff) {
  return renderEventChanges({
    event: { slug: "docwatch-visible-diff", source: "docs", kind: "docwatch", level: 2, title: "只留改动", changedTs: 1763047866 },
    changes: [{ idx: 0, page: "https://example.com/pricing", level: 2, noise: false, hasDiff: true, bullets: [], diff, note: "" }],
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
}

test("changes page drops unchanged context lines but keeps the hunk header", () => {
  const html = renderSingleChangeDiff([
    "@@ -1,6 +1,6 @@",
    " 价格表标题",
    "-输出价：13.5 元",
    "+输出价：15 元",
    " 页脚说明",
    "\\ No newline at end of file",
  ].join("\n"));
  // hunk 头保留：读者要知道这处改动落在文件的哪一段
  assert.match(html, /<div class="diff-hunk mono">@@ -1,6 \+1,6 @@<\/div>/);
  // 改动本身照旧左右配对
  assert.match(html, /<div class="diff-cell is-del">/);
  assert.match(html, /<div class="diff-cell is-add">/);
  // 上下文行和「文件末尾无换行」标记都不渲染
  assert.doesNotMatch(html, /价格表标题/);
  assert.doesNotMatch(html, /页脚说明/);
  assert.doesNotMatch(html, /No newline at end of file/);
  // 两侧一模一样的白底单元格是上下文行的痕迹，应该一个都不剩
  assert.doesNotMatch(html, /<div class="diff-cell">/);
  // 折叠行上的规模统计口径不变
  assert.match(html, /<b class="diff-stat-add">\+1<\/b>/);
  assert.match(html, /<b class="diff-stat-del">-1<\/b>/);
});

test("hunk body lines starting with -- / ++ are not dropped as file headers", () => {
  const html = renderSingleChangeDiff([
    "--- a/docs.md",
    "+++ b/docs.md",
    "@@ -1 +1 @@",
    "---旧分隔线与说明",
    "+++新分隔线与说明",
  ].join("\n"));
  // 文件头仍然不渲染
  assert.doesNotMatch(html, /a\/docs\.md/);
  assert.doesNotMatch(html, /b\/docs\.md/);
  // 删除/新增行的正文原样保留（去掉 diff 前缀后的 -- / ++）
  assert.match(html, /<div class="diff-cell is-del"><mark class="diff-mark">--旧<\/mark>分隔线与说明<\/div>/);
  assert.match(html, /<div class="diff-cell is-add"><mark class="diff-mark">\+\+新<\/mark>分隔线与说明<\/div>/);
  assert.match(html, /<b class="diff-stat-add">\+1<\/b>/);
  assert.match(html, /<b class="diff-stat-del">-1<\/b>/);
});

test("changes page never pairs changes that were separated by context lines", () => {
  // 上下文行是「上一处改动到此为止」的分界：丢掉它之后不能把两处改动配成一行。
  const html = renderSingleChangeDiff([
    "@@ -1,3 +1,3 @@",
    "-输出价：13.5 元",
    " 中间的说明文字",
    "+输出价：15 元",
  ].join("\n"));
  assert.match(html, /class="diff-cell is-del">.*?<\/div><div class="diff-cell diff-empty"/);
  assert.match(html, /class="diff-cell diff-empty"[^>]*><\/div><div class="diff-cell is-add"/);
  assert.doesNotMatch(html, /中间的说明文字/);
});

test("changes page renders pure deletions and pure additions on one side", () => {
  const removed = renderSingleChangeDiff("-旧的一行\n-旧的另一行");
  assert.match(removed, /<div class="diff-cell is-del">旧的一行<\/div><div class="diff-cell diff-empty" aria-hidden="true"><\/div>/);
  assert.match(removed, /<b class="diff-stat-del">-2<\/b>/);
  assert.doesNotMatch(removed, /is-add/);

  const addedOnly = renderSingleChangeDiff("+新的一行");
  assert.match(addedOnly, /<div class="diff-cell diff-empty" aria-hidden="true"><\/div><div class="diff-cell is-add">新的一行<\/div>/);
  assert.match(addedOnly, /<b class="diff-stat-add">\+1<\/b>/);
  assert.doesNotMatch(addedOnly, /is-del/);
});

test("changes page survives empty diffs and diffs with only a hunk header", () => {
  // 老数据里可能出现「只有 hunk 头、没有一行增删」的 diff：别渲染成空框。
  for (const diff of ["", "@@ -1,5 +1,5 @@", "@@ -1,5 +1,5 @@\n 上下文甲\n 上下文乙"]) {
    const html = renderSingleChangeDiff(diff);
    assert.doesNotMatch(html, /class="diff-split/);
    assert.match(html, /这一组没有可展示的文本/);
  }
});

test("multi-file diffs do not count context lines twice or treat file headers as changes", () => {
  const html = renderSingleChangeDiff([
    "diff --git a/one.md b/one.md",
    "--- a/one.md",
    "+++ b/one.md",
    "@@ -1,3 +1,3 @@",
    " keep-a",
    "-before-one",
    "+after-one",
    " tail-a",
    "diff --git a/two.md b/two.md",
    "--- a/two.md",
    "+++ b/two.md",
    "@@ -1,3 +1,3 @@",
    " keep-b",
    "-before-two",
    "+after-two",
    " tail-b",
  ].join("\n"));
  assert.doesNotMatch(html, /one\.md|two\.md/);
  assert.match(html, /before<\/mark>-one/);
  assert.match(html, /after<\/mark>-two/);
  assert.match(html, /<b class="diff-stat-add">\+2<\/b>/);
  assert.match(html, /<b class="diff-stat-del">-2<\/b>/);
  assert.equal((html.match(/class="diff-hunk mono"/g) || []).length, 2);
});

test("multi-hunk diffs reset both side counts before the next file header", () => {
  const html = renderSingleChangeDiff([
    "diff --git a/one.md b/one.md",
    "--- a/one.md",
    "+++ b/one.md",
    "@@ -1,3 +1,3 @@",
    " alpha",
    "-old-1",
    "+new-1",
    " omega",
    "@@ -10,3 +10,4 @@",
    " beta",
    "-old-2",
    "+new-2a",
    "+new-2b",
    " gamma",
    "diff --git a/two.md b/two.md",
    "--- a/two.md",
    "+++ b/two.md",
    "@@ -1,4 +1,4 @@",
    " h1",
    " h2",
    "-old-3",
    "+new-3",
    " h3",
  ].join("\n"));
  assert.doesNotMatch(html, /one\.md|two\.md/);
  assert.match(html, /<b class="diff-stat-add">\+4<\/b>/);
  assert.match(html, /<b class="diff-stat-del">-3<\/b>/);
  assert.equal((html.match(/class="diff-hunk mono"/g) || []).length, 3);
});

test("sitemap includes lastmod for event pages", () => {
  const xml = renderSitemap(
    [{ slug: "docwatch-1", changedTs: 1763047866 }],
    "https://deepseek-watch.pages.dev",
  );
  assert.match(xml, /<loc>https:\/\/deepseek-watch\.pages\.dev\/e\/docwatch-1<\/loc><lastmod>\d{4}-\d{2}-\d{2}<\/lastmod>/);
});

test("detail directory labels webwatch change groups instead of '未命名页面'", () => {
  const html = renderDetail({
    event: {
      slug: "web-chat-1",
      source: "chat",
      kind: "page_change",
      level: 2,
      title: "Chat 页面更新",
      summary: "Chat 页面正文有变化",
      signalCount: 1,
      changedTs: 1763047866,
      payload: { changes: [{ kind: "text", preview: "新增了一个入口按钮" }] },
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /文字变化/);
  assert.match(html, /新增了一个入口按钮/);
  assert.doesNotMatch(html, /未命名页面/);
});

test("detail renders the user-readable analysis brief before technical evidence", () => {
  const html = renderDetail({
    event: {
      slug: "web-chat-2",
      source: "chat",
      kind: "page_change",
      level: 3,
      title: "额度用完时，聊天界面会多一条提示",
      summary: "额度用完时会出现提示。",
      signalCount: 2,
      changedTs: 1763047866,
      payload: {
        changes: [{ kind: "assets", preview: "资源变化" }],
        analysis: {
          headline: "额度用完时，聊天界面会多一条提示",
          tldr: "额度用完时会出现提示。",
          visible_changes: ["输入框上方会出现「使用额度已达上限，请额度恢复后再试」。"],
          impact: ["使用受限额度的用户会看到提示。"],
          action: "无需操作",
          model: "example-model-b",
          confidence: "medium",
          degraded: false,
        },
      },
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /省流 \/ TL;DR/);
  assert.match(html, /变化明细 \/ DETAILS/);
  assert.match(html, /变化内容/);
  assert.match(html, /输入框上方会出现/);
  assert.match(html, /<h3>影响<\/h3>/);
  assert.match(html, /使用受限额度的用户会看到提示/);
  assert.match(html, /建议 \/ ACTION/);
  // 模型名和置信度不展示给读者。
  assert.doesNotMatch(html, /example-provider-ai\/example-model-b/);
  assert.doesNotMatch(html, /置信度/);
  assert.doesNotMatch(html, /analysis-meta/);
  assert.doesNotMatch(html, /UPDATE BRIEF/);
});

test("analysis events fold evidence and technical check into detail page", () => {
  const html = renderDetail({
    event: {
      slug: "web-chat-3",
      source: "chat",
      kind: "page_change",
      level: 3,
      title: "额度用完时，聊天界面会多一条提示",
      summary: "额度用完时会出现提示。",
      signalCount: 2,
      changedTs: 1763047866,
      payload: {
        changes: [
          { page: "新增接口", bullets: ["`/api/v0/chat/status`"] },
          { page: "新增用户文案", bullets: ["「使用额度已达上限，请额度恢复后再试」"] },
        ],
        frontend: {
          old_commit: "4d89b69a",
          new_commit: "85af6250",
          old_build: { appVersion: "2.7.1" },
          new_build: { appVersion: "2.8.0", commit_datetime: "2026/11/13 15:17:43" },
          main_js: { old_size: 1634000, new_size: 1657849 },
          main_css: { old_size: 300030, new_size: 303171 },
          totals: { manifest: 612, added: 0, removed: 0, changed: 612 },
        },
        analysis: {
          headline: "额度用完时，聊天界面会多一条提示",
          tldr: "额度用完时会出现提示。",
          visible_changes: ["输入框上方会出现「使用额度已达上限，请额度恢复后再试」。"],
          impact: ["使用受限额度的用户会看到提示。"],
          action: "无需操作",
          model: "example-model-b",
          confidence: "medium",
          degraded: false,
        },
      },
      evidence: ["前端版本：4d89b69a → 85af6250"],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /<details class="detail-section">/);
  assert.match(html, /<summary class="section-head">/);
  assert.match(html, /EVIDENCE \/ 依据/);
  assert.match(html, /TECHNICAL \/ 技术核对/);
  assert.match(html, /brief-list/);
  assert.match(html, /新增接口/);
  assert.match(html, /2\.7\.1/);
  assert.match(html, /2\.8\.0/);
  assert.match(html, /主包大小/);
  assert.match(html, /资源清单/);
  assert.doesNotMatch(html, /EVIDENCE \/ 证据/);
});

test("events without analysis still use the new detail layout", () => {
  const html = renderDetail({
    event: {
      slug: "web-chat-legacy",
      source: "chat",
      kind: "page_change",
      level: 2,
      title: "Chat 网页正文更新",
      summary: "页面正文有变化。",
      impact: "可能对应文案调整。",
      action: "打开页面确认。",
      signalCount: 1,
      changedTs: 1763047866,
      payload: { changes: [{ kind: "text", preview: "文字变化" }] },
      evidence: ["脚本资源：内容变化 2 个"],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(html, /UPDATE BRIEF/);
  assert.match(html, /省流 \/ TL;DR/);
  assert.match(html, /变化明细 \/ DETAILS/);
  // summary 和唯一的变化句相同，已去重；影响段仍保留。
  assert.match(html, /<h3>影响<\/h3>/);
  assert.match(html, /建议 \/ ACTION/);
  assert.match(html, /打开页面确认/);
  assert.match(html, /EVIDENCE \/ 证据/);
});

test("empty analysis lists fall back to event fields in the two-tier layout", () => {
  const html = renderDetail({
    event: {
      slug: "web-chat-empty",
      source: "chat",
      kind: "page_change",
      level: 2,
      title: "Chat 网页更新",
      summary: "页面有变化。",
      signalCount: 1,
      changedTs: 1763047866,
      payload: { analysis: { headline: "提示", tldr: "提示", visible_changes: [], impact: [] } },
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /省流 \/ TL;DR/);
  assert.match(html, /页面有变化/);
  assert.match(html, /变化明细 \/ DETAILS/);
  assert.match(html, /变化内容/);
  assert.doesNotMatch(html, /UPDATE BRIEF/);
});

test("analysis text is escaped before rendering", () => {
  const html = renderDetail({
    event: {
      slug: "web-chat-xss",
      source: "chat",
      kind: "page_change",
      level: 2,
      title: "<script>alert(1)</script>",
      summary: "<b>tldr</b>",
      signalCount: 1,
      changedTs: 1763047866,
      payload: {
        analysis: {
          headline: "<script>alert(1)</script>",
          tldr: "<b>tldr</b>",
          visible_changes: ["<img src=x onerror=alert(1)>"],
          impact: ["<script>alert(2)</script>"],
          action: "<b>click</b>",
          model_note: "<i>note</i>",
        },
      },
      evidence: ["<svg onload=alert(3)>"],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(html, /<img src=x/);
  assert.doesNotMatch(html, /<script>alert/);
  assert.match(html, /&lt;img src=x/);
  assert.match(html, /&lt;script&gt;alert/);
});

test("degraded analysis states that no model interpretation was generated", () => {
  const html = renderDetail({
    event: {
      slug: "web-chat-degraded",
      source: "chat",
      kind: "page_change",
      level: 2,
      title: "Chat 网页前端版本更新",
      summary: "检测到前端更新；模型解读未生成。",
      signalCount: 1,
      changedTs: 1763047866,
      payload: {
        analysis: {
          headline: "Chat 网页前端版本更新",
          tldr: "检测到前端更新；模型解读未生成。",
          visible_changes: ["界面上新增了一条提示：「使用额度已达上限，请额度恢复后再试」"],
          impact: ["具体影响无法确认，建议打开原始页面核对。"],
          action: "如需确认，请打开原始页面。",
          model: "规则兜底",
          confidence: "low",
          degraded: true,
        },
      },
      evidence: [],
    },
    previous: null,
    next: null,
    statuses: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /本条结论依据有限，建议对照原文核实/);
  assert.match(html, /省流 \/ TL;DR/);
  assert.match(html, /变化明细 \/ DETAILS/);
});

function eventFixture(overrides = {}) {
  return {
    id: "web:1",
    slug: "web-1",
    source: "chat",
    kind: "page_change",
    level: 2,
    levelLabel: "值得看",
    title: "Chat 页面更新",
    summary: "页面有变化。",
    impact: "",
    action: "",
    signalCount: 1,
    changedTs: 1763047866,
    detectedTs: 1763047866,
    evidence: [],
    payload: {},
    ...overrides,
  };
}

test("home cards no longer show quality badges for any quality value", () => {
  const html = renderHome({
    events: [
      eventFixture({ id: "web:partial", slug: "web-partial", quality: "partial" }),
      eventFixture({ id: "web:repaired", slug: "web-repaired", quality: "repaired" }),
      eventFixture({ id: "web:internal", slug: "web-internal", quality: "internal" }),
      eventFixture({ id: "web:ok", slug: "web-ok", quality: "ok" }),
      eventFixture({ id: "web:unknown", slug: "web-unknown", quality: "unknown" }),
    ],
    total: 5,
    totalAll: 5,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  // 质量闸门状态只在状态页做统计，列表卡片不再挂徽标（用户 2026-12-04 要求）。
  assert.doesNotMatch(html, /quality-badge/);
  assert.match(html, /<span class="level level-2">/);
});

test("home feed groups events by day and shows relative time", () => {
  const nowTs = Math.floor(Date.parse("2026-11-29T12:00:00+08:00") / 1000);
  const html = renderHome({
    events: [
      eventFixture({ id: "web:a", slug: "web-a", changedTs: nowTs - 2 * 3600 }),
      eventFixture({ id: "web:b", slug: "web-b", changedTs: nowTs - 26 * 3600 }),
    ],
    total: 2,
    totalAll: 2,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
    nowTs,
  });
  // 日期分组：今天 / 昨天各自成组，读者不用自己比对日期。
  assert.match(html, /今天 · 11-29/);
  assert.match(html, /昨天 · 11-28/);
  assert.match(html, /2 小时前/);
  // 旧的序号 + 竖线 + 圆点装饰不再渲染。
  assert.doesNotMatch(html, /signal-rail/);
  assert.doesNotMatch(html, /signal-index/);
});

test("home feed summary reflects the latest update and total", () => {
  const nowTs = Math.floor(Date.parse("2026-11-29T12:00:00+08:00") / 1000);
  const html = renderHome({
    events: [eventFixture({ changedTs: nowTs - 30 * 60 })],
    total: 1,
    totalAll: 89,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
    recentCount: 12,
    nowTs,
  });
  assert.match(html, /最新更新 30 分钟前/);
  assert.match(html, /过去 24 小时 12 条/);
  assert.match(html, /共 89 条记录/);
});

test("relative time formats minutes, hours and earlier days", () => {
  const nowTs = Math.floor(Date.parse("2026-11-29T12:00:00+08:00") / 1000);
  assert.equal(formatRelativeTime(nowTs - 30, nowTs), "刚刚");
  assert.equal(formatRelativeTime(nowTs - 5 * 60, nowTs), "5 分钟前");
  assert.equal(formatRelativeTime(nowTs - 3 * 3600, nowTs), "3 小时前");
  assert.match(formatRelativeTime(nowTs - 30 * 3600, nowTs), /^昨天 \d{2}:\d{2}$/);
  assert.match(formatRelativeTime(nowTs - 3 * 86400, nowTs), /^11-26 \d{2}:\d{2}$/);
});

test("confirmed recheck keeps partial quality data but renders no badge", () => {
  const event = eventFixture({
    quality: "partial",
    payload: {
      quality: "partial",
      recheck: {
        state: "done",
        verdict: "confirmed",
        basis: "已核对，但关键文件有截断",
      },
    },
  });
  const html = renderDetail({
    event,
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /已复核/);
  assert.doesNotMatch(html, /quality-badge/);
});

test("vague public copy renders without a quality badge", () => {
  const event = eventFixture({
    quality: "partial",
    summary: "登录设备管理相关代码有调整，具体可见效果尚待核对。",
    payload: {
      quality: "partial",
      recheck: {
        state: "done",
        verdict: "confirmed",
        basis: "旧复核认为关键文件有截断",
      },
    },
  });
  const html = renderDetail({
    event,
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /具体可见效果尚待核对/);
  assert.doesNotMatch(html, /quality-badge/);
});

test("history rewrite marks the old recheck as expired and asks for re-review", () => {
  const event = eventFixture({
    quality: "partial",
    summary: "登录设备管理相关代码有调整，具体可见效果尚待核对。",
    payload: {
      quality: "partial",
      recheck: {
        state: "done",
        verdict: "confirmed",
        at: "2026-11-25T07:07:46Z",
        basis: "原复核时关键文件有截断，具体可见效果尚待核对",
        applied: ["title", "summary", "impact", "action", "quality"],
      },
      history_rewrite: {
        at: "2026-11-30T07:40:00+08:00",
        task: "deepseek-watch-history-rewrite-20261129",
        note: "历史正文按新模板重写；以下原复核字段已由新版解读取代",
        previous_recheck_applied: ["title", "summary", "impact", "action", "quality"],
      },
    },
  });
  const html = renderDetail({
    event,
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /历史重写·待重新复核/);
  assert.match(html, /原复核依据/);
  assert.match(html, /2026-11-30/);
  assert.doesNotMatch(html, /quality-badge/);
  // 结论已过期：整页不应再出现任何“已复核”字样，读者只会看到“历史重写·待重新复核”。
  assert.doesNotMatch(html, /已复核/);
});

test("legacy display levels are corrected without changing the database value", () => {
  assert.equal(
    displayEventLevel({ level: 3, kind: "dsh_release", action: "历史版本补录，仅用于回看。" }),
    1,
  );
  assert.equal(
    displayEventLevel({ level: 3, quality: "unknown", title: "Platform 控制台前端版本更新" }),
    1,
  );
  assert.equal(
    displayEventLevel({ level: 3, quality: "unknown", title: "平台控制台更新，界面变化无法确认" }),
    2,
  );
  assert.equal(
    displayEventLevel({
      level: 3,
      quality: "unknown",
      title: "Chat 网页更新：图片预览与图表显示相关部分有调整",
    }),
    2,
  );
  assert.equal(
    displayEventLevel({ level: 3, quality: "unknown", title: "本次为内部调整，未发现界面变化" }),
    1,
  );
  // 第 13 条：quality=ok 是新流水线的显式信任标记，不能再被标题子串改写。
  assert.equal(displayEventLevel({ level: 3, quality: "ok", title: "价格调整" }), 3);
  assert.equal(
    displayEventLevel({
      level: 3,
      quality: "ok",
      title: "Chat 网页更新：图片预览与图表显示相关部分有调整",
    }),
    3,
  );
  assert.equal(
    displayEventLevel({ level: 3, quality: "ok", title: "平台控制台更新，界面变化无法确认" }),
    3,
  );
});

test("internal adjustment events are relabelled and grouped below the main feed", () => {
  const html = renderHome({
    events: [
      eventFixture({ id: "web:normal", slug: "web-normal", title: "正常更新" }),
      eventFixture({
        id: "web:internal",
        slug: "web-internal",
        quality: "internal",
        title: "本次为内部调整，未发现界面变化",
        summary: "本次没有提取到明确的用户可见变化。",
      }),
    ],
    total: 2,
    totalAll: 2,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /internal-events/);
  assert.match(html, /未捕获到用户可见变化（可能为内部调整）/);
  assert.doesNotMatch(html, /quality-badge/);
  assert.doesNotMatch(html, /本次为内部调整，未发现界面变化/);
});

test("legacy uncaptured titles are upgraded from frontend byte evidence", () => {
  const event = eventFixture({
    quality: "internal",
    level: 1,
    title: "未捕获到用户可见变化（可能为内部调整）",
    summary: "本次没有提取到明确的用户可见变化。",
    payload: {
      frontend: {
        totals: { manifest: 612, added: 0, removed: 0, changed: 1 },
        main_js: { old_size: 1664072, new_size: 1664075 },
      },
    },
  });
  assert.equal(
    displayEventTitle(event),
    "仅有技术变化：main.js 1,664,072 → 1,664,075 字节",
  );
  assert.match(displayEventSummary(event), /仅检测到技术变化：main\.js/);
  assert.match(displayEventSummary(event), /未提取到用户可见文案/);

  const partial = eventFixture({
    quality: "partial",
    title: "未捕获到用户可见变化（可能为内部调整）",
    payload: {
      frontend: { totals: { manifest: 323, added: 1, removed: 1, changed: 0 } },
    },
  });
  assert.equal(
    displayEventTitle(partial),
    "未捕获到用户可见变化（可能为内部调整）",
  );
});

test("technical-only internal events keep the concrete file/byte title", () => {
  const title = "仅有技术变化：main.js：1,664,072 → 1,664,075 字节（+3）";
  const summary = "仅检测到技术变化：main.js：1,664,072 → 1,664,075 字节（+3）；未提取到用户可见文案。";
  const event = eventFixture({
    quality: "internal",
    level: 1,
    title,
    summary,
    impact: "对日常使用没有可见影响，本次只有资源层面的技术变化。",
    action: "如需核对，可查看下方变化明细里的文件与字节变化。",
    payload: {
      frontend: {
        totals: { manifest: 612, added: 0, removed: 0, changed: 1 },
        main_js: { old_size: 1664072, new_size: 1664075 },
        changed_files: [{ key: "js:entry", name: "main.js", kind: "js", role: "entry" }],
      },
    },
  });
  assert.equal(displayEventTitle(event), title);
  assert.equal(displayEventSummary(event), summary);
  assert.equal(displayEventLevel(event), 1);
  const html = renderDetail({
    event,
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /仅有技术变化：main\.js/);
  assert.match(html, /只检测到资源层面的技术变化/);
  assert.match(html, /TECHNICAL \/ 技术核对/);
  assert.doesNotMatch(html, /quality-badge/);
  assert.doesNotMatch(html, /这条记录没有抓到可读的界面变化/);
});

test("recheck-corrected events still show the raw technical evidence", () => {
  const event = eventFixture({
    quality: "ok",
    level: 2,
    title: "登录设备管理页有小幅调整",
    summary: "登录设备管理相关代码有调整，具体可见效果尚待核对。",
    payload: {
      frontend: {
        totals: { manifest: 612, added: 0, removed: 0, changed: 1 },
        main_js: { old_size: 1666669, new_size: 1666571 },
      },
      analysis: {
        headline: "旧判读标题",
        tldr: "旧判读摘要",
        visible_changes: ["旧判读内容"],
        impact: [],
        action: "无需操作",
      },
      recheck: {
        state: "done",
        verdict: "confirmed",
        applied: ["summary", "impact", "action"],
      },
    },
  });
  const html = renderDetail({
    event,
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /TECHNICAL \/ 技术核对/);
  assert.doesNotMatch(html, /旧判读内容/);
});

test("detail page has no quality badge but keeps the level decision block without model details", () => {
  const html = renderDetail({
    event: eventFixture({
      quality: "partial",
      payload: {
        quality: "partial",
        level_decision: {
          final: 2,
          source: "guard",
          rule: 1,
          ai: 2,
          reason: "证据不完整，按值得看发布并标注待核实",
          ai_reason: "模型内部推理",
        },
        analysis: {
          visible_changes: ["界面上多了一条提示"],
          impact: [],
          action: "",
          model: "example-model-a",
          confidence: "high",
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(html, /quality-badge/);
  assert.match(html, /LEVEL DECISION \/ 判级依据/);
  assert.match(html, /证据不完整，按值得看发布并标注待核实/);
  assert.match(html, /最终级别/);
  assert.match(html, /规则原始级别/);
  assert.match(html, /判级来源/);
  assert.match(html, /质量闸门/);
  // 模型名、置信度、模型原始理由都不展示。
  assert.doesNotMatch(html, /example-provider-ai\/example-model-a/);
  assert.doesNotMatch(html, /置信度/);
  assert.doesNotMatch(html, /模型内部推理/);
});

test("detail page shows a small reviewed note for regraded events", () => {
  const html = renderDetail({
    event: eventFixture({
      quality: "ok",
      payload: {
        quality: "ok",
        level_decision: {
          final: 2,
          source: "rule",
          rule: 3,
          reason: "按新标准复核：局部可见调整，级别由 3 调整为 2。",
        },
        regrade: {
          at: "2026-11-18",
          basis: "按新标准复核：局部可见调整，级别由 3 调整为 2。",
          from_level: 3,
          to_level: 2,
          from_quality: "unknown",
          to_quality: "ok",
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /class="recheck-note"/);
  assert.match(html, /已重评/);
  assert.doesNotMatch(html, /已复核/);
  assert.match(html, /2026-11-18/);
  assert.match(html, /原 3 级 → 2 级/);
  assert.match(html, /依据：按新标准复核/);
});

test("detail page omits the reviewed note for ordinary events", () => {
  const html = renderDetail({
    event: eventFixture({ payload: {} }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(html, /class="recheck-note"/);
});

test("detail change index hides technical first bullets but the changes page keeps them", () => {
  const event = eventFixture({
    slug: "web-technical",
    title: "Chat 前端发版",
    payload: {},
  });
  const changes = [
    {
      idx: 0,
      page: "版本与构建",
      level: 2,
      isAsset: false,
      bullets: ["commit：0c1d152c → 21066fbf", "版本：2.7.1 → 2.8.0"],
    },
    {
      idx: 1,
      page: "新增用户文案",
      level: 2,
      isAsset: false,
      bullets: ["「使用额度已达上限，请额度恢复后再试」"],
    },
    {
      idx: 2,
      page: "资源核对",
      level: 2,
      isAsset: true,
      bullets: ["资源清单 323 个：新增 1，移除 1，内容变化 1", "main.js：1,634,000 → 1,657,849 字节"],
    },
  ];
  const detailHtml = renderDetail({
    event,
    previous: null,
    next: null,
    changes,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(detailHtml, /版本与构建/);
  assert.match(detailHtml, /「使用额度已达上限，请额度恢复后再试」/);
  assert.doesNotMatch(detailHtml, /commit：/);
  assert.doesNotMatch(detailHtml, /0c1d152c/);
  assert.doesNotMatch(detailHtml, /资源清单 323/);
  assert.doesNotMatch(detailHtml, /字节/);

  const changesHtml = renderEventChanges({
    event,
    changes,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  // 原始技术 bullet 仍保留在 /changes 页，供需要的人核对。
  assert.match(changesHtml, /commit：0c1d152c → 21066fbf/);
  assert.match(changesHtml, /资源清单 323 个/);
});

test("detail change index is folded by default", () => {
  const event = eventFixture({ slug: "web-folded", title: "Chat 文案更新" });
  const html = renderDetail({
    event,
    previous: null,
    next: null,
    changes: [
      {
        idx: 0,
        page: "新增用户文案",
        level: 2,
        isAsset: false,
        bullets: ["「当前对话已归档」"],
      },
    ],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(
    html,
    /<details class="detail-section">\n\s*<summary class="section-head"><h2 class="eyebrow">CHANGES \/ 变化摘要<\/h2><span class="mono">1 条摘要<\/span><\/summary>/,
  );
  assert.doesNotMatch(html, /<details class="detail-section" open>[\s\S]*?CHANGES \/ 变化摘要/);
});

test("changes page without diffs speaks of a summary and hides the compare promises", () => {
  const html = renderEventChanges({
    event: eventFixture({ slug: "web-summary", title: "Chat 文案更新" }),
    changes: [
      {
        idx: 0,
        page: "新增用户文案",
        level: 2,
        noise: false,
        hasDiff: false,
        bullets: ["「当前对话已归档」"],
        diff: "",
        note: "",
      },
    ],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /变化摘要/);
  assert.doesNotMatch(html, /左右对照/);
  assert.doesNotMatch(html, /展开全部/);
  assert.doesNotMatch(html, /改前改后由采集到的文本差异重建/);
  assert.match(html, /「当前对话已归档」/);
});

test("html-only detail page has no dead compare link and explains the structural change", () => {
  const html = renderDetail({
    event: eventFixture({
      slug: "web-html-only",
      kind: "html",
      title: "Chat 页面结构变化",
      payload: { changes: [{ kind: "html", preview: "页面结构有变化" }] },
    }),
    previous: null,
    next: null,
    changes: [],
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /页面结构变化/);
  assert.match(html, /本轮只检测到页面结构变化/);
  assert.doesNotMatch(html, /查看完整对比/);
  assert.doesNotMatch(html, /查看全部变化摘要/);
});

test("status page renders the capture and push panel without truncating error details", () => {
  const longDetail = `采集异常详情：${"原始错误信息".repeat(40)}`;
  const html = renderStatus({
    ...baseStatusArgs,
    statuses: [
      {
        source: "chat",
        status: "warn",
        lastCheckedTs: 1763047866,
        lastSuccessTs: 1763047866,
        lastEventTs: 0,
        detail: longDetail,
      },
    ],
    pushMeta: {
      lastPushTs: 1763047866,
      eventCount: 128,
      newEventCount: 12,
      pushedCount: 10,
      rejectedCount: 2,
      deadLetterCount: 1,
      backlogCount: 3,
      sourceCounts: { docs: 100, chat: 20, platform: 5, harness: 2, fingerprint: 1 },
      collectionErrors: [{ source: "watchsite", detail: longDetail }],
      qualityCounts: { ok: 90, partial: 12, unknown: 26 },
    },
    nowTs: 1763134266,
  });
  assert.match(html, /采集与推送/);
  assert.match(html, /最近推送/);
  assert.match(html, /站点事件总数/);
  assert.match(html, /本轮推送/);
  assert.match(html, /各来源计数/);
  assert.match(html, /质量分布/);
  assert.match(html, /推送结果/);
  assert.match(html, /本轮新增/);
  assert.match(html, /成功推送/);
  assert.match(html, /待重试（被拒收）/);
  assert.match(html, /死信（不再重推）/);
  assert.match(html, /积压未推送/);
  assert.match(html, /采集异常/);
  // 明细在 <details> 里完整输出，不截断、不省略。
  assert.ok(html.includes(longDetail));
  // 只报告「什么时候检查过模型目录」的卡片没有信息量，已移除。
  assert.doesNotMatch(html, /pipeline-label">模型目录/);
  assert.match(html, /待核实/);
  assert.match(html, /推送器/);
});

test("status page shows 暂无 in every empty push panel slot", () => {
  const html = renderStatus({ ...baseStatusArgs, pushMeta: null });
  assert.match(html, /采集与推送/);
  assert.match(html, /还没有收到推送记录/);
  assert.match(html, /站点事件总数/);
  assert.match(html, /当前已入库的全部信号/);
  assert.match(html, /推送结果/);
  assert.ok((html.match(/暂无/g) || []).length >= 8);
});

test("legacy sentence splitting does not break inside Chinese quotes", () => {
  const html = renderDetail({
    event: eventFixture({
      title: "停止词补充上限",
      summary: "停止词补充 512 字节上限。",
      payload: {
        what_changed:
          "使用 Anthropic API 页把「完全支持」改成「完全支持。最多 16 个非空字符串，每个字符串不能超过 512 字节」。其余 66 页只是前端重建。",
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(html, /<p>最多 16 个非空字符串/);
  assert.match(html, /完全支持。最多 16 个非空字符串/);
});

test("pure negative TL;DR points are dropped and duplicate detail sentences removed", () => {
  const html = renderDetail({
    event: eventFixture({
      title: "停止词补充上限",
      summary: "停止词补充 512 字节上限。",
      payload: {
        analysis: {
          tldr_points: ["停止词补了 512 字节上限。", "价格与接口未变"],
          visible_changes: ["价格与接口未变", "使用超过 512 字节停止词的人需要检查。"],
          impact: [],
          action: "",
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  // 纯否定句不再作为省流点，也不在详情里重复出现。
  assert.doesNotMatch(html, /价格与接口未变/);
  assert.match(html, /停止词补了 512 字节上限/);
  assert.match(html, /使用超过 512 字节停止词的人需要检查/);
  // 新模板不再要求模型输出 action，空值时不显示「建议」区块。
  assert.doesNotMatch(html, /建议 \/ ACTION/);
});

test("empty blocks are not rendered and contradiction/missing events render without badges", () => {
  const detail = renderDetail({
    event: eventFixture({
      title: "只有影响的事件",
      summary: "",
      impact: "对普通用户没有影响。",
      action: "",
      payload: {},
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.doesNotMatch(detail, /0 条要点/);
  assert.doesNotMatch(detail, /0 个主题/);
  assert.match(detail, /<h3>影响<\/h3>/);

  const home = renderHome({
    events: [
      eventFixture({ id: "web:contradiction", slug: "web-contradiction", quality: "contradiction" }),
      eventFixture({ id: "web:missing", slug: "web-missing", quality: "missing" }),
    ],
    total: 2,
    totalAll: 2,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  // contradiction / missing 也不再挂徽标：列表只保留级别。
  assert.doesNotMatch(home, /quality-badge/);
});

test("recheck-corrected summary replaces stale analysis and what_changed", () => {
  const html = renderDetail({
    event: eventFixture({
      title: "复核修正后的标题",
      summary: "复核修正后的摘要：登录入口出现调整。",
      impact: "所有需要登录的用户都会看到新的入口。",
      action: "按页面提示登录即可",
      payload: {
        what_changed: "旧判读：这里原本写着一段已经被证伪的变化。",
        recheck: {
          state: "done",
          verdict: "contradicted",
          applied: ["title", "summary", "impact", "action"],
          from: { title: "旧标题", summary: "旧摘要" },
        },
        analysis: {
          tldr: "旧判读的省流句。",
          visible_changes: ["旧判读的可见变化。"],
          impact: ["旧判读的影响。"],
          action: "旧判读的建议。",
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /复核修正后的摘要/);
  assert.match(html, /所有需要登录的用户都会看到新的入口/);
  assert.match(html, /按页面提示登录即可/);
  assert.doesNotMatch(html, /旧判读的省流句/);
  assert.doesNotMatch(html, /旧判读的可见变化/);
  assert.doesNotMatch(html, /已经被证伪的变化/);
});

test("home list uses recheck-corrected title and summary", () => {
  const html = renderHome({
    events: [
      eventFixture({
        title: "复核修正后的标题",
        summary: "复核修正后的摘要。",
        payload: {
          recheck: {
            state: "done",
            applied: ["title", "summary"],
            from: { title: "旧标题", summary: "旧摘要" },
          },
        },
      }),
    ],
    total: 1,
    totalAll: 1,
    limit: 20,
    offset: 0,
    q: "",
    activeSource: "",
    activeLevel: "",
    statuses: [],
    counts: {},
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /复核修正后的标题/);
  assert.match(html, /复核修正后的摘要/);
  assert.doesNotMatch(html, /旧摘要/);
});

test("recheck level upgrade is shown in review note and level decision", () => {
  const html = renderDetail({
    event: eventFixture({
      level: 3,
      payload: {
        level_decision: {
          final: 2,
          source: "rule",
          rule: 2,
          reason: "规则判为局部更新",
        },
        recheck: {
          state: "done",
          verdict: "contradicted",
          applied: ["level", "title"],
          level_applied: true,
          from_level: 2,
          to_level: 3,
          basis: "登录流程属于核心使用路径",
          level_suggestion: {
            suggested: 3,
            reason: "登录入口调整影响核心使用路径",
          },
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /复核后 2 级 → 3 级/);
  assert.match(html, /登录入口调整影响核心使用路径/);
  assert.match(html, /发布后复核/);
  assert.match(html, /level-text-3/);
});

test("review note uses reader language and separates spans", () => {
  const html = renderDetail({
    event: eventFixture({
      payload: {
        recheck: {
          at: "2026-11-18",
          basis: "按 2026-11 新标准用当前 docwatch 规则重算历史 signals：级别维持 3",
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  assert.match(html, /已复核/);
  assert.match(html, /监控规则/);
  assert.match(html, /信号/);
  assert.match(html, /级别维持 3 级/);
  assert.doesNotMatch(html, /signals/);
  assert.doesNotMatch(html, /docwatch 规则/);
  // 多个 span 之间有可复制/可朗读的分隔符。
  assert.match(html, /class="recheck-sep" aria-hidden="true">·<\/span>/);
});

test("段落断在引号中间时合并，段首不残留标点", () => {
  const html = renderDetail({
    event: eventFixture({
      title: "引号断段",
      summary: "引号断段测试。",
      payload: {
        analysis: {
          tldr_points: ["测试要点。"],
          sections: [{ title: "主题", paragraphs: [
            "输出「确定要归档项目 X 吗？",
            "」后接一个加粗的后果句。",
            "第二段使用新增字段 projectsArchiveWarning，中文为「归档后 key 立即被禁用。",
            "」。与旧文案相比，新增内容明确了这两个实际后果。",
          ] }],
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  const group = (html.match(/<section class="detail-group">[\s\S]*?<\/section>/) || [""])[0];
  assert.doesNotMatch(group, /<p>」/, "段首不应残留右引号");
  assert.doesNotMatch(group, /<p>。/, "段首不应残留句号");
  assert.match(group, /吗？」后接一个加粗的后果句/, "断在引号中间的两段应合并");
});

test("long structured paragraphs are split at sentence boundaries", () => {
  const sentenceA = "第一句说清楚改前是什么。";
  const sentenceB = "第二句说清楚改后是什么以及对谁有影响。";
  const html = renderDetail({
    event: eventFixture({
      title: "长段落",
      summary: "长段落测试。",
      payload: {
        analysis: {
          tldr_points: ["测试要点。"],
          sections: [{ title: "主题", paragraphs: [sentenceA.repeat(10) + sentenceB.repeat(10)] }],
        },
      },
    }),
    previous: null,
    next: null,
    siteUrl: "https://deepseek-watch.pages.dev",
  });
  const group = (html.match(/<section class="detail-group">[\s\S]*?<\/section>/) || [""])[0];
  assert.ok((group.match(/<p>/g) || []).length >= 2, "长段落应按句拆成多段");
});

test("copy buttons declare what they copy", () => {
  const html = renderAbout({ statuses: [], siteUrl: "https://deepseek-watch.pages.dev" });
  assert.match(html, /data-copy-name="订阅地址"/);
  assert.match(html, /data-copy-name="群号"/);
});

test("header QQ button keeps its icon and shows a copy tooltip", () => {
  const css = SITE_CSS;
  const block = (css.match(/\.qq-button \{\r?\n  position: relative;[\s\S]*?\n\}/) || [""])[0];
  assert.ok(block, "standalone .qq-button rule should exist");
  assert.match(block, /width:\s*36px/);
  assert.match(css, /\.qq-button:hover \.qq-tip/);
});

test("detail styles wrap long tokens and provide print rules", () => {
  const css = SITE_CSS;
  const wrapBlock = (css.match(/\.feed-head h2,[\s\S]*?\n\}/) || [""])[0];
  assert.match(wrapBlock, /\.detail-group p/);
  assert.match(wrapBlock, /\.detail-group h3/);
  assert.match(wrapBlock, /\.tldr-list li/);
  assert.match(css, /@media print/);
});

test("status detail column wraps long errors instead of ellipsizing them", () => {
  const css = SITE_CSS;
  const block = (css.match(/\.status-detail \{[^}]*\}/) || [""])[0];
  assert.ok(block, "base .status-detail rule should exist");
  assert.doesNotMatch(block, /text-overflow:\s*ellipsis/);
  assert.doesNotMatch(block, /white-space:\s*nowrap/);
  assert.match(block, /overflow-wrap:\s*anywhere/);
});

test("version changes move from public copy to the evidence list", () => {
  const event = {
    id: "web:chat:version-test",
    slug: "web-chat-version-test",
    source: "chat",
    kind: "page_change",
    level: 2,
    levelLabel: "值得看",
    quality: "ok",
    title: "Chat 用量明细更新",
    summary: "本次更新涉及用量明细。版本号从 2.8.0 变成 2.10.0。",
    impact: "影响说明。",
    action: "无需操作。",
    signalCount: 1,
    changedTs: 1764075105,
    detectedTs: 1764075105,
    pageUrl: "https://chat.deepseek.com/",
    archiveUrl: "",
    evidence: ["前端版本：589c8931 → 46064d2f", "脚本资源：新增 3 个，移除 3 个"],
    payload: {
      frontend: { old_build: { appVersion: "2.8.0" }, new_build: { appVersion: "2.10.0" } },
      analysis: {
        headline: "Chat 用量明细更新",
        tldr: "本次更新涉及用量明细。",
        tldr_points: ["新增用量明细。", "关于/版本信息里的版本号从 2.8.0 变成 2.10.0。"],
        visible_changes: ["新增用量明细。", "关于/版本信息中的版本号从 2.8.0 更新为 2.10.0。"],
        overview: "本次更新涉及用量明细。",
        sections: [
          { title: "用量明细", paragraphs: ["新增用量明细。"] },
          { title: "版本号等无实质变化的部分", paragraphs: ["关于/版本信息中的版本号从 2.8.0 更新为 2.10.0，属于常规版本推进。"] },
        ],
        action: "无需操作。",
      },
    },
  };
  const html = renderDetail({ event, previous: null, next: null, siteUrl: "https://deepseek-watch.pages.dev", changes: [] });
  const evidenceAt = html.indexOf("EVIDENCE / 证据");
  const versionAt = html.indexOf("2.8.0");
  assert.ok(evidenceAt >= 0, "detail should include the evidence section");
  assert.ok(versionAt > evidenceAt, "version numbers should only appear in evidence, not TL;DR/body");
  assert.match(html, /应用版本：2\.8\.0 → 2\.10\.0/);
  assert.doesNotMatch(displayEventSummary(event), /2\.8\.0/);
});

// ---- 判读模板改版（省流 → 结论 → 影响 → 逐项分析 → 证据）----

// 新版判读事件的固定形状：analysis 带 conclusion / impacts，证据区前几条是采集侧
// 变更元数据（前端版本 / 脚本 / 样式 / HTML 哈希），后面才是 AI 引文。
function templateV2Event(overrides = {}) {
  return eventFixture({
    id: "web:chat:template-v2",
    slug: "web-chat-template-v2",
    quality: "ok",
    title: "Chat 账单页新增导出入口",
    summary: "账单页新增导出入口。",
    impact: "需要报销的用户可以直接导出账单。",
    changedTs: 1764075105,
    detectedTs: 1764075105,
    pageUrl: "https://chat.deepseek.com/",
    archiveUrl: "",
    evidence: [
      "前端版本：ed0d9096 → 2576f33e",
      "脚本资源：main.b2127178f0.js → main.525bbccb8e.js",
      "样式资源：main.7cc6cff5ed.css → main.e379e4a189.css",
      "页面 HTML 哈希：744011f7 → 8ce8a678",
      "账单页顶部新增了导出按钮。",
    ],
    payload: {
      analysis: {
        tldr_points: ["账单页新增导出入口。", "导出按日打包。", "普通聊天不受影响。"],
        conclusion: "这轮只改了账单导出，价格与接口都没动。",
        impacts: ["需要报销的用户：可以直接导出账单。", "只聊天的用户：不受影响。"],
        sections: [{ title: "账单页：导出入口", paragraphs: ["账单页顶部新增导出按钮。"] }],
        action: "",
      },
    },
    ...overrides,
  });
}

function renderTemplateDetail(event) {
  return renderDetail({ event, previous: null, next: null, siteUrl: "https://deepseek-watch.pages.dev", changes: [] });
}

test("detail page orders TL;DR, conclusion, impacts, full analysis and evidence", () => {
  const html = renderTemplateDetail(templateV2Event());
  const positions = {
    tldr: html.indexOf("省流 / TL;DR"),
    conclusion: html.indexOf("结论 / CONCLUSION"),
    impact: html.indexOf("影响 / IMPACT"),
    full: html.indexOf("详细分析 / FULL ANALYSIS"),
    evidence: html.indexOf("EVIDENCE / 证据"),
  };
  for (const [name, at] of Object.entries(positions)) {
    assert.ok(at >= 0, name + " 块应该出现");
  }
  assert.ok(positions.tldr < positions.conclusion, "结论在省流之后");
  assert.ok(positions.conclusion < positions.impact, "影响在结论之后");
  assert.ok(positions.impact < positions.full, "影响在详细分析之前");
  assert.ok(positions.full < positions.evidence, "证据排在详细分析之后");
  assert.match(html, /这轮只改了账单导出，价格与接口都没动。/);
  assert.match(html, /<li>需要报销的用户：可以直接导出账单。<\/li>/);
});

test("conclusion reuses the TL;DR card markup", () => {
  const html = renderTemplateDetail(templateV2Event());
  const section = html.slice(html.indexOf("结论 / CONCLUSION") - 200, html.indexOf("影响 / IMPACT"));
  assert.match(section, /class="detail-brief detail-conclusion"/);
  assert.match(section, /<ul class="tldr-list">/);
});

test("impacts render as a bullet list with a count", () => {
  const html = renderTemplateDetail(templateV2Event());
  const section = html.slice(html.indexOf("影响 / IMPACT"), html.indexOf("详细分析 / FULL ANALYSIS"));
  assert.match(section, /2 条/);
  assert.match(section, /<ul class="brief-list">/);
  assert.match(section, /<li>只聊天的用户：不受影响。<\/li>/);
});

test("technical metadata rows stay in the evidence area before AI quotes", () => {
  const html = renderTemplateDetail(templateV2Event());
  const evidenceAt = html.indexOf("EVIDENCE / 证据");
  const versionAt = html.indexOf("前端版本：ed0d9096 → 2576f33e");
  const scriptAt = html.indexOf("脚本资源：main.b2127178f0.js → main.525bbccb8e.js");
  const styleAt = html.indexOf("样式资源：main.7cc6cff5ed.css → main.e379e4a189.css");
  const hashAt = html.indexOf("页面 HTML 哈希：744011f7 → 8ce8a678");
  const quoteAt = html.indexOf("账单页顶部新增了导出按钮。");
  for (const [name, at] of Object.entries({ evidenceAt, versionAt, scriptAt, styleAt, hashAt, quoteAt })) {
    assert.ok(at >= 0, name + " 应该出现");
  }
  assert.ok(versionAt > evidenceAt, "变更元数据在证据区里");
  assert.ok(scriptAt > versionAt && styleAt > scriptAt && hashAt > styleAt, "元数据行按版本 → 脚本 → 样式 → 哈希排列");
  assert.ok(quoteAt > hashAt, "AI 引文排在变更元数据之后");
});

test("events without conclusion and impacts keep the old two-tier layout", () => {
  const event = templateV2Event();
  delete event.payload.analysis.conclusion;
  delete event.payload.analysis.impacts;
  const html = renderTemplateDetail(event);
  assert.match(html, /省流 \/ TL;DR/);
  assert.doesNotMatch(html, /结论 \/ CONCLUSION/);
  assert.doesNotMatch(html, /影响 \/ IMPACT/);
});

test("conclusion identical to the only TL;DR point is not repeated", () => {
  const event = templateV2Event();
  event.payload.analysis.tldr_points = ["这轮只改了账单导出，价格与接口都没动。"];
  event.payload.analysis.sections = [];
  const html = renderTemplateDetail(event);
  assert.match(html, /省流 \/ TL;DR/);
  assert.doesNotMatch(html, /结论 \/ CONCLUSION/);
});

test("conclusion and impacts are escaped", () => {
  const event = templateV2Event();
  event.payload.analysis.conclusion = "<img src=x onerror=alert(1)>";
  event.payload.analysis.impacts = ["<script>alert(2)</script>"];
  const html = renderTemplateDetail(event);
  assert.doesNotMatch(html, /<img src=x/);
  assert.doesNotMatch(html, /<script>alert/);
  assert.match(html, /&lt;img src=x/);
  assert.match(html, /&lt;script&gt;alert/);
});

test("version pairs in conclusion move to the evidence list", () => {
  const event = templateV2Event();
  event.payload.analysis.conclusion = "版本号从 2.8.0 变成 2.10.0。这轮只改了账单导出。";
  const html = renderTemplateDetail(event);
  const evidenceAt = html.indexOf("EVIDENCE / 证据");
  assert.match(html, /这轮只改了账单导出。/);
  assert.doesNotMatch(html, /版本号从 2\.8\.0 变成 2\.10\.0/);
  assert.ok(html.indexOf("版本号：从 2.8.0 变成 2.10.0") > evidenceAt, "版本号只留在证据区");
});

test("llms.txt 渲染：事件按「级别 标题 来源 日期 链接」逐行列出", () => {
  const body = renderLlms(
    [
      {
        slug: "web-chat-20261207t082010z-489e50aa",
        source: "chat",
        kind: "page",
        level: 2,
        title: "Chat 页新增输入行为埋点",
        summary: "说明",
        changedTs: 1790000000,
        signalCount: 1,
      },
    ],
    "https://example.com/",
  );
  assert.match(body, /^# DeepSeek 观测站/);
  assert.match(
    body,
    /- \[2\] Chat 页新增输入行为埋点 — Chat 网页 · \d{4}-\d{2}-\d{2} — https:\/\/example\.com\/e\/web-chat-20261207t082010z-489e50aa/,
  );
  // 尾部斜杠不能拼出双斜杠
  assert.doesNotMatch(body, /example\.com\/\/e\//);
});

test("llms.txt 渲染：没有事件时也给出入口与口径，不留空文件", () => {
  const body = renderLlms([], "https://example.com");
  assert.match(body, /## 机器入口/);
  assert.match(body, /## 最近事件（0 条/);
  assert.match(body, /https:\/\/example\.com\/feed\.xml/);
});
