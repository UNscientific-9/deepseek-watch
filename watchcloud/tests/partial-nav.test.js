import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const APP_JS = readFileSync(new URL("../public/app.js", import.meta.url), "utf8");

function parseAttributes(tagText) {
  const attrs = [];
  const pattern = /([a-zA-Z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let match;
  while ((match = pattern.exec(tagText))) {
    attrs.push({ name: match[1], value: match[2] ?? match[3] ?? "" });
  }
  return attrs;
}

class FakeNode {
  constructor(tag, attrs = [], textContent = "") {
    this.tag = tag;
    this.attributes = attrs.map((item) => ({ ...item }));
    this.textContent = textContent;
    this.parent = null;
  }

  setAttribute(name, value) {
    const existing = this.attributes.find((item) => item.name === name);
    if (existing) existing.value = String(value);
    else this.attributes.push({ name, value: String(value) });
  }

  getAttribute(name) {
    return this.attributes.find((item) => item.name === name)?.value ?? null;
  }

  remove() {
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((child) => child !== this);
    this.parent = null;
  }
}

function matchesHeadSelector(node, selector) {
  const attrs = Object.fromEntries(node.attributes.map((item) => [item.name, item.value]));
  switch (selector) {
    case 'meta[name="description"]':
      return node.tag === "meta" && attrs.name === "description";
    case 'meta[name="robots"]':
      return node.tag === "meta" && attrs.name === "robots";
    case 'link[rel="canonical"]':
      return node.tag === "link" && attrs.rel === "canonical";
    case 'meta[property^="og:"]':
      return node.tag === "meta" && String(attrs.property || "").startsWith("og:");
    case 'meta[property^="article:"]':
      return node.tag === "meta" && String(attrs.property || "").startsWith("article:");
    case 'meta[name^="twitter:"]':
      return node.tag === "meta" && String(attrs.name || "").startsWith("twitter:");
    case 'script[type="application/ld+json"]':
      return node.tag === "script" && attrs.type === "application/ld+json";
    default:
      return false;
  }
}

function makeHead(children) {
  const head = {
    children,
    querySelectorAll(selector) {
      return this.children.filter((node) => matchesHeadSelector(node, selector));
    },
    appendChild(node) {
      node.remove();
      node.parent = head;
      this.children.push(node);
    },
  };
  for (const node of children) node.parent = head;
  return head;
}

function parseHead(headHtml) {
  const nodes = [];
  const scriptPattern = /<script\b([^>]*)>([\s\S]*?)<\/script>/gi;
  let match;
  while ((match = scriptPattern.exec(headHtml))) {
    const attrs = parseAttributes(match[1]);
    if (attrs.some((attr) => attr.name === "type" && attr.value === "application/ld+json")) {
      nodes.push(new FakeNode("script", attrs, match[2]));
    }
  }
  const withoutScripts = headHtml.replace(scriptPattern, "");
  for (const tag of ["meta", "link"]) {
    const tagPattern = new RegExp(`<${tag}\\b([^>]*)>`, "gi");
    while ((match = tagPattern.exec(withoutScripts))) {
      nodes.push(new FakeNode(tag, parseAttributes(match[1])));
    }
  }
  return nodes;
}

class FakeDOMParser {
  parseFromString(html) {
    const source = String(html);
    const title = (source.match(/<title>([\s\S]*?)<\/title>/i) || [])[1] || "";
    const headHtml = (source.match(/<head[^>]*>([\s\S]*?)<\/head>/i) || [])[1] || "";
    const mainHtml = (source.match(/<div id="main"[^>]*>([\s\S]*?)<\/div>/i) || [])[1];
    const headNodes = parseHead(headHtml);
    return {
      title,
      head: { querySelectorAll: (selector) => headNodes.filter((node) => matchesHeadSelector(node, selector)) },
      getElementById: (id) => (id === "main" && mainHtml !== undefined ? { innerHTML: mainHtml } : null),
    };
  }
}

class FakeElement {}

class FakeAnchor extends FakeElement {
  constructor(href) {
    super();
    this.href = href;
    this.target = "";
  }

  closest(selector) {
    return selector === "a[href]" ? this : null;
  }

  hasAttribute() {
    return false;
  }
}

function pageHtml({ title, main, description, robots = "index,follow,max-image-preview:large", canonical, ogTitle, ogUrl, ogImage = "", articlePublished = "", twitterTitle, twitterSite = "", jsonLd }) {
  return `<!doctype html>
<html lang="zh-CN">
<head>
  <title>${title}</title>
  <meta name="description" content="${description}">
  <meta name="robots" content="${robots}">
  <link rel="canonical" href="${canonical}">
  <meta property="og:type" content="website">
  <meta property="og:title" content="${ogTitle}">
  <meta property="og:url" content="${ogUrl}">
  ${ogImage ? `<meta property="og:image" content="${ogImage}">` : ""}
  ${articlePublished ? `<meta property="article:published_time" content="${articlePublished}">` : ""}
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="${twitterTitle}">
  ${twitterSite ? `<meta name="twitter:site" content="${twitterSite}">` : ""}
  <script type="application/ld+json">${jsonLd}</script>
</head>
<body><div id="main" tabindex="-1">${main}</div></body>
</html>`;
}

function setupApp() {
  let currentUrl = new URL("https://deepseek-watch.pages.dev/");
  const pages = new Map();
  const fetchCalls = [];
  const pushStateCalls = [];
  const docListeners = new Map();
  const winListeners = new Map();
  const rootClasses = new Set();
  const mainClasses = new Set();
  const bodyChildren = [];

  const mainRegion = {
    innerHTML: "",
    focusCalls: [],
    classList: {
      add: (name) => mainClasses.add(name),
      remove: (name) => mainClasses.delete(name),
      contains: (name) => mainClasses.has(name),
    },
    focus(options) {
      this.focusCalls.push(options);
    },
    querySelector(selector) {
      if (selector !== "h1") return null;
      const match = this.innerHTML.match(/<h1[^>]*>([\s\S]*?)<\/h1>/i);
      return match ? { textContent: match[1].replace(/<[^>]*>/g, "").trim() } : null;
    },
  };

  const initialHead = makeHead([
    new FakeNode("meta", parseAttributes('name="description" content="旧描述"')),
    new FakeNode("meta", parseAttributes('name="robots" content="index,follow"')),
    new FakeNode("link", parseAttributes('rel="canonical" href="https://deepseek-watch.pages.dev/"')),
    new FakeNode("meta", parseAttributes('property="og:title" content="旧 OG 标题"')),
    new FakeNode("meta", parseAttributes('property="og:url" content="https://deepseek-watch.pages.dev/"')),
    new FakeNode("meta", parseAttributes('property="og:stale" content="应被移除"')),
    new FakeNode("meta", parseAttributes('name="twitter:title" content="旧 Twitter 标题"')),
    new FakeNode("meta", parseAttributes('name="twitter:site" content="@old"')),
    new FakeNode("meta", parseAttributes('name="theme-color" content="#F4F1E9"')),
    new FakeNode("script", parseAttributes('type="application/ld+json"'), '{"@type":"WebSite","name":"旧站"}'),
  ]);

  const body = {
    children: bodyChildren,
    appendChild(node) {
      node.remove();
      node.parent = body;
      this.children.push(node);
    },
  };

  const document = {
    title: "旧首页 · DeepSeek 观测站",
    head: initialHead,
    body,
    documentElement: {
      dataset: {},
      classList: { add() {}, remove() {} },
      style: { setProperty() {} },
    },
    createElement(tag) {
      return new FakeNode(tag);
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    getElementById(id) {
      if (id === "main") return mainRegion;
      if (id === "signals") return { getBoundingClientRect: () => ({ top: 174 - window.scrollY }) };
      return bodyChildren.find((node) => node.id === id) || null;
    },
    addEventListener(type, handler) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(handler);
    },
  };

  const location = {
    get href() {
      return currentUrl.href;
    },
    set href(value) {
      currentUrl = new URL(String(value));
    },
    get origin() {
      return currentUrl.origin;
    },
    get pathname() {
      return currentUrl.pathname;
    },
    get search() {
      return currentUrl.search;
    },
    get hash() {
      return currentUrl.hash;
    },
  };

  const history = {
    replaceState(state) {
      this.state = state;
    },
    pushState(state, title, url) {
      pushStateCalls.push({ state, title, url });
      currentUrl = new URL(String(url), currentUrl);
    },
  };

  async function fetch(url, init) {
    fetchCalls.push({ url: String(url), init });
    const html = pages.get(String(url));
    if (html === undefined) return { ok: false, status: 404, text: async () => "" };
    return { ok: true, status: 200, text: async () => html };
  }

  const window = {
    fetch,
    DOMParser: FakeDOMParser,
    history,
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    isSecureContext: false,
    scrollY: 0,
    scrollTo({ top }) { this.scrollY = top; },
    innerWidth: 1200,
    innerHeight: 800,
    setTimeout,
    clearTimeout,
    addEventListener(type, handler) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(handler);
    },
  };

  const sandbox = {
    window,
    document,
    location,
    history,
    navigator: { clipboard: null, connection: null },
    Element: FakeElement,
    DOMParser: FakeDOMParser,
    URL,
    fetch,
    setTimeout,
    clearTimeout,
    FormData: class {},
    console,
  };
  vm.runInNewContext(APP_JS, sandbox, { filename: "public/app.js" });

  return {
    window,
    document,
    mainRegion,
    pages,
    fetchCalls,
    pushStateCalls,
    docListeners,
    winListeners,
    currentUrl: () => currentUrl,
    setCurrentUrl: (value) => {
      currentUrl = new URL(value);
    },
    mainClasses,
  };
}

function fire(store, type, event) {
  for (const handler of store.get(type) || []) handler(event);
}

async function settle() {
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));
}

test("局部导航：同步 head 元数据、移动焦点并播报", async () => {
  const app = setupApp();
  app.mainRegion.innerHTML = '<main class="page-main"><h1>全部信号</h1></main>';
  const nextUrl = "https://deepseek-watch.pages.dev/source/docs";
  app.pages.set(
    nextUrl,
    pageHtml({
      title: "官方文档 · DeepSeek 观测站",
      main: '<main class="page-main"><h1>官方文档</h1><p>新内容</p></main>',
      description: "官方文档的新描述",
      robots: "noindex,follow",
      canonical: nextUrl,
      ogTitle: "官方文档 · DeepSeek 观测站",
      ogUrl: nextUrl,
      ogImage: "https://deepseek-watch.pages.dev/og-image.png",
      articlePublished: "2026-12-18T00:00:00.000Z",
      twitterTitle: "官方文档的 Twitter 标题",
      jsonLd: '{"@type":"WebPage","name":"官方文档"}',
    }),
  );

  const anchor = new FakeAnchor(nextUrl);
  const event = {
    defaultPrevented: false,
    button: 0,
    metaKey: false,
    ctrlKey: false,
    shiftKey: false,
    altKey: false,
    target: anchor,
    preventDefault() {
      this.defaultPrevented = true;
    },
  };
  fire(app.docListeners, "click", event);
  await settle();

  assert.equal(event.defaultPrevented, true);
  assert.equal(app.mainRegion.innerHTML, '<main class="page-main"><h1>官方文档</h1><p>新内容</p></main>');
  assert.equal(app.document.title, "官方文档 · DeepSeek 观测站");
  assert.equal(app.pushStateCalls.length, 1);
  assert.equal(app.pushStateCalls[0].state.partial, true);
  assert.equal(app.pushStateCalls[0].url, nextUrl);
  assert.equal(app.mainClasses.has("is-loading"), false);

  const head = app.document.head.children;
  const find = (tag, name, value) => head.filter((node) => node.tag === tag && node.getAttribute(name) === value);
  assert.equal(find("meta", "name", "description").length, 1);
  assert.equal(find("meta", "name", "description")[0].getAttribute("content"), "官方文档的新描述");
  assert.equal(find("meta", "name", "robots").length, 1);
  assert.equal(find("meta", "name", "robots")[0].getAttribute("content"), "noindex,follow");
  assert.equal(find("link", "rel", "canonical").length, 1);
  assert.equal(find("link", "rel", "canonical")[0].getAttribute("href"), nextUrl);
  assert.equal(find("meta", "property", "og:title").length, 1);
  assert.equal(find("meta", "property", "og:title")[0].getAttribute("content"), "官方文档 · DeepSeek 观测站");
  assert.equal(find("meta", "property", "og:url").length, 1);
  assert.equal(find("meta", "property", "og:url")[0].getAttribute("content"), nextUrl);
  assert.equal(find("meta", "property", "og:image").length, 1);
  assert.equal(find("meta", "property", "og:stale").length, 0);
  assert.equal(find("meta", "property", "article:published_time").length, 1);
  assert.equal(find("meta", "name", "twitter:title")[0].getAttribute("content"), "官方文档的 Twitter 标题");
  assert.equal(find("meta", "name", "twitter:site").length, 0);
  assert.equal(find("meta", "name", "theme-color").length, 1);
  assert.equal(find("meta", "name", "theme-color")[0].getAttribute("content"), "#F4F1E9");
  const jsonLd = head.filter((node) => node.tag === "script" && node.getAttribute("type") === "application/ld+json");
  assert.equal(jsonLd.length, 1);
  assert.match(jsonLd[0].textContent, /"@type":"WebPage"/);

  assert.equal(app.mainRegion.focusCalls.length, 1);
  assert.equal(app.mainRegion.focusCalls[0].preventScroll, true);
  const status = app.document.body.children.find((node) => node.id === "route-status");
  assert.ok(status);
  assert.equal(status.className, "sr-only");
  assert.equal(status.getAttribute("role"), "status");
  assert.equal(status.getAttribute("aria-live"), "polite");
  assert.equal(status.getAttribute("aria-atomic"), "true");
  assert.equal(status.textContent, "已切换到：官方文档");
});

test("局部导航：popstate 回放不重复 pushState，但仍同步 head 与焦点", async () => {
  const app = setupApp();
  app.mainRegion.innerHTML = '<main class="page-main"><h1>全部信号</h1></main>';
  const firstUrl = "https://deepseek-watch.pages.dev/source/docs";
  const secondUrl = "https://deepseek-watch.pages.dev/source/chat?level=2";
  app.pages.set(
    firstUrl,
    pageHtml({
      title: "官方文档 · DeepSeek 观测站",
      main: '<main class="page-main"><h1>官方文档</h1></main>',
      description: "文档描述",
      canonical: firstUrl,
      ogTitle: "文档 OG",
      ogUrl: firstUrl,
      twitterTitle: "文档 Twitter",
      jsonLd: '{"@type":"WebPage","name":"文档"}',
    }),
  );
  app.pages.set(
    secondUrl,
    pageHtml({
      title: "Chat 网页 · DeepSeek 观测站",
      main: '<main class="page-main"><h1>Chat 网页</h1></main>',
      description: "Chat 描述",
      canonical: secondUrl,
      ogTitle: "Chat OG",
      ogUrl: secondUrl,
      twitterTitle: "Chat Twitter",
      jsonLd: '{"@type":"WebPage","name":"Chat"}',
    }),
  );

  const anchor = new FakeAnchor(firstUrl);
  app.window.scrollY = 460;
  fire(app.docListeners, "click", {
    defaultPrevented: false,
    button: 0,
    metaKey: false,
    ctrlKey: false,
    shiftKey: false,
    altKey: false,
    target: anchor,
    preventDefault() {},
  });
  await settle();
  assert.equal(app.pushStateCalls.length, 1);
  assert.equal(app.window.scrollY, 460);
  const saved = app.window.history.state;
  assert.equal(saved.scrollY, 460);

  app.window.scrollY = 120;
  app.setCurrentUrl(secondUrl);
  fire(app.winListeners, "popstate", { state: saved });
  await settle();

  assert.equal(app.window.scrollY, 460);
  assert.equal(app.pushStateCalls.length, 1);
  assert.equal(app.document.title, "Chat 网页 · DeepSeek 观测站");
  assert.equal(app.mainRegion.innerHTML, '<main class="page-main"><h1>Chat 网页</h1></main>');
  assert.equal(app.mainRegion.focusCalls.length, 2);
  assert.equal(app.mainRegion.focusCalls[1].preventScroll, true);
  const status = app.document.body.children.find((node) => node.id === "route-status");
  assert.equal(status.textContent, "已切换到：Chat 网页");
  const description = app.document.head.children.filter(
    (node) => node.tag === "meta" && node.getAttribute("name") === "description",
  );
  assert.equal(description.length, 1);
  assert.equal(description[0].getAttribute("content"), "Chat 描述");
  app.setCurrentUrl(secondUrl + "#main");
  fire(app.winListeners, "popstate", {});
  await settle();
  assert.equal(app.fetchCalls.length, 2);
  assert.equal(app.mainRegion.focusCalls.length, 2);
});
