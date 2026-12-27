#!/usr/bin/env node
/**
 * 前端快照视觉还原器（本地工具，不连线上、不登录真实账号）
 *
 * 原理：保存下来的前端代码是完整的，缺的只是接口数据。本工具在本地起静态服务，
 * 用 Playwright 拦截接口请求：动态页面返回场景里的假数据，静态页面直接关闭 JS 截图。
 * 所有外部请求都会被拦截，不会真的发到线上。
 *
 * 用法：
 *   node shot.cjs --snapshot <快照目录> --scenario quota-dialog --out <输出目录>
 *   node shot.cjs --snapshot <还原目录> --static --out <输出目录> --viewport 1280x1000
 *   node shot.cjs --snapshot <还原目录> --scenario platform-home --host localhost --out <输出目录>
 *
 * 快照目录要求：包含 page.html 或 index.html，以及它引用的资源（相对路径）。
 */

const http = require("http");
const fs = require("fs");
const path = require("path");

const SCENARIO_DIR = path.join(__dirname, "scenarios");

function loadPlaywright() {
  // 只走标准解析或显式 PLAYWRIGHT_MODULE，不写死本机用户目录。
  const candidates = [process.env.PLAYWRIGHT_MODULE].filter(Boolean);
  try {
    return require("playwright");
  } catch (_) {
    /* 继续找 */
  }
  for (const candidate of candidates) {
    try {
      return require(candidate);
    } catch (_) {
      /* 继续找 */
    }
  }
  throw new Error(
    "找不到 playwright 模块。请设置 PLAYWRIGHT_MODULE 指向已安装的 playwright / playwright-core 目录。"
  );
}

function findBrowser(playwright) {
  const candidates = [
    process.env.BROWSER_PATH,
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/snap/bin/chromium",
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      return candidate;
    } catch (_) {
      /* 继续找 */
    }
  }
  return undefined; // 交给 playwright 用自带浏览器
}

function parseArgs(argv) {
  const out = { themes: ["light"], viewports: ["desktop"], host: "127.0.0.1" };
  for (let i = 2; i < argv.length; i += 1) {
    const key = argv[i];
    const next = argv[i + 1];
    if (key === "--snapshot") (out.snapshot = next), (i += 1);
    else if (key === "--scenario") (out.scenario = next), (i += 1);
    else if (key === "--scenario-file") (out.scenarioFile = next), (i += 1);
    else if (key === "--out") (out.out = next), (i += 1);
    else if (key === "--name") (out.name = next), (i += 1);
    else if (key === "--host") (out.host = next), (i += 1);
    else if (key === "--theme") (out.themes = [next]), (i += 1);
    else if (key === "--viewport") (out.viewports = [next]), (i += 1);
    else if (key === "--cdp") (out.cdp = next), (i += 1);
    else if (key === "--static") out.staticMode = true;
    else if (key === "--all") {
      out.themes = ["light", "dark"];
      out.viewports = ["desktop", "mobile"];
    }
  }
  if (!out.snapshot || !out.out || (!out.staticMode && !out.scenario && !out.scenarioFile) || (out.scenario && out.scenarioFile)) {
    console.error(
      "用法: node shot.cjs --snapshot <dir> --out <dir> (--static | --scenario <name> | --scenario-file <path>) [--host localhost] [--viewport 1280x1000] [--theme light|dark] [--all] [--cdp http://127.0.0.1:9222]"
    );
    process.exit(2);
  }
  return out;
}

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".htm": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".ico": "image/x-icon",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".ttf": "font/ttf",
  ".wasm": "application/wasm",
};

function mimeFor(file) {
  return MIME[path.extname(file).toLowerCase()] || "application/octet-stream";
}

function serve(root) {
  const rootDir = path.resolve(root);
  const server = http.createServer((req, res) => {
    let urlPath = decodeURIComponent((req.url || "/").split("?")[0]);
    if (urlPath === "/") {
      urlPath = fs.existsSync(path.join(rootDir, "index.html")) ? "/index.html" : "/page.html";
    }
    const file = path.resolve(rootDir, "." + urlPath);
    const relative = path.relative(rootDir, file);
    if (relative.startsWith("..") || path.isAbsolute(relative)) {
      res.writeHead(403);
      res.end("forbidden");
      return;
    }
    fs.readFile(file, (err, data) => {
      if (err) {
        res.writeHead(404);
        res.end("not found");
        return;
      }
      res.writeHead(200, {
        "content-type": mimeFor(file),
        "access-control-allow-origin": "*",
        "cache-control": "no-store",
      });
      res.end(data);
    });
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server)));
}

function materialize(value, now) {
  const text = JSON.stringify(value)
    .replace(/\{\{now\+(\d+)\}\}/g, (_, n) => String(now + Number(n)))
    .replace(/\{\{now\}\}/g, String(now));
  return JSON.parse(text);
}

function prepareScenario(scenario) {
  const now = Math.floor(Date.now() / 1000);
  const mocks = {};
  for (const [route, payload] of Object.entries(scenario.mocks || {})) {
    mocks[route] = materialize(payload, now);
  }
  return { ...scenario, mocks };
}

function loadScenario(name) {
  const file = path.join(SCENARIO_DIR, stringOr(name) + ".json");
  return prepareScenario(JSON.parse(fs.readFileSync(file, "utf8")));
}

function loadScenarioFile(file) {
  const resolved = path.resolve(String(file || ""));
  return prepareScenario(JSON.parse(fs.readFileSync(resolved, "utf8")));
}

function stringOr(value) {
  return typeof value === "string" ? value : "";
}

function viewportSize(name) {
  const custom = /^(\d+)x(\d+)$/i.exec(String(name || ""));
  if (custom) return { width: Number(custom[1]), height: Number(custom[2]) };
  if (name === "mobile") return { width: 390, height: 844 };
  return { width: 1280, height: 900 };
}

// 前端启动会读 localStorage 里的远程模型配置；不注入的话模型列表为空，很多界面逻辑不渲染。
const REMOTE_MODEL_STORE = {
  schemaVersion: 2,
  entries: {
    model_configs: {
      id: 61318410,
      value: [
        {
          model_type: "default",
          name: "快速模式",
          description: "",
          welcome_msg: "使用快速模式开始对话",
          is_default: true,
          enabled: true,
          switchable: true,
          show_model_name_in_session: false,
          edit_quota: 10000,
          regenerate_quota: 10000,
          input_character_limit: 2621440,
          think_feature: {},
          search_feature: {},
          regenerate_options: null,
          file_feature: {
            token_limit: 890880,
            token_limit_with_thinking: 890880,
            max_input_file_count: 20,
            max_upload_file_size: 104857600,
            support_file_exts: ["pdf", "png", "jpg", "txt", "md"],
            conflict_with_search: false,
            vision: true,
            enable_thumbnail: true,
          },
          prompt_feature: [],
          tips: {},
          camera_mode: "photo_edit",
        },
      ],
    },
  },
  timestamp: Date.now(),
  remoteVersion: 103,
};

function isInside(root, candidate) {
  const relative = path.relative(path.resolve(root), path.resolve(candidate));
  return relative && !relative.startsWith("..") && !path.isAbsolute(relative);
}

async function installRoutes(context, { port, host, root, scenario, staticMode }) {
  let blocked = 0;
  await context.route("**/*", async (route) => {
    const request = route.request();
    const rawUrl = request.url();
    if (rawUrl.startsWith("data:") || rawUrl.startsWith("blob:")) {
      await route.continue();
      return;
    }
    let url;
    try {
      url = new URL(rawUrl);
    } catch (_) {
      blocked += 1;
      await route.abort();
      return;
    }
    const isScript = request.resourceType() === "script" || /\.(js|mjs)$/i.test(url.pathname);
    if (staticMode && isScript) {
      // 静态模式不执行页面脚本：拦截所有 JS 资源，只保留服务端渲染内容。
      blocked += 1;
      await route.abort();
      return;
    }
    const isLocal =
      (url.hostname === "127.0.0.1" || url.hostname === "localhost" || url.hostname === host) &&
      url.port === String(port);
    if (isLocal) {
      if (!staticMode && url.pathname.startsWith("/api/v0/")) {
        if (process.env.VISUAL_DEBUG) console.log("[api] " + url.pathname);
        const payload =
          scenario.mocks[url.pathname] || {
            code: 0,
            msg: "",
            data: { biz_code: 0, biz_msg: "", biz_data: {} },
          };
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(payload),
        });
        return;
      }
      await route.continue();
      return;
    }
    // 快照里其他域名的资源已经落到 _external/<host>/ 下，运行时拼出来的绝对 CDN 地址也从本地回放。
    const externalRoot = path.join(root, "_external");
    const candidate = path.join(externalRoot, url.hostname.toLowerCase(), decodeURIComponent(url.pathname));
    if (isInside(externalRoot, candidate) && fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      await route.fulfill({
        status: 200,
        contentType: mimeFor(candidate),
        body: fs.readFileSync(candidate),
      });
      return;
    }
    blocked += 1;
    if (process.env.VISUAL_DEBUG) console.log("[blocked] " + rawUrl);
    await route.abort();
  });
  return () => blocked;
}

async function shoot({ browser, server, scenario, outDir, theme, viewport, host, staticMode, snapshotRoot, name }) {
  const port = server.address().port;
  const context = await browser.newContext({
    viewport: viewportSize(viewport),
    colorScheme: theme,
    // 默认按中文页面抓取，避免静态页被前端语言检测跳转到 /en/ 或 /404/。
    locale: process.env.VISUAL_LOCALE || "zh-CN",
    deviceScaleFactor: 1,
    serviceWorkers: "block",
  });
  const page = await context.newPage();

  if (!staticMode) {
    await page.addInitScript(
      ({ modelStore }) => {
        const put = (key, value) =>
          localStorage.setItem(key, JSON.stringify({ value, __version: "0" }));
        put("userToken", "fake-token-demo");
        put("__appKit_userInfo", { id: "demo-user-1" });
        put("__appKit_@deepseek/chat_lastSessionValue", {
          userIsMuted: false,
          userMuteUntil: 0,
          loginMethod: "code",
          siderCollapsed: false,
        });
        localStorage.setItem("__ds_remote_feature_store_model", JSON.stringify(modelStore));
        // 用户级存储里的额度快照：前端用它判断“这个模型额度已耗尽”，缺了它弹窗/提示条不渲染。
        // 注意这个键保存的是裸对象，没有 {value, __version} 包装（与真实站点一致）。
        localStorage.setItem(
          "__appKit_@deepseek/chat_demo-user-1_userStorage",
          JSON.stringify({
            pinnedSessionsFolded: false,
            usageQuotaSnapshot: { generatedAt: Date.now(), exhaustedScopes: [null] },
          })
        );
      },
      { modelStore: REMOTE_MODEL_STORE }
    );
  }

  const blockedCount = await installRoutes(context, {
    port,
    host,
    root: snapshotRoot,
    scenario,
    staticMode,
  });

  try {
    const entry = scenario.entry || (fs.existsSync(path.join(snapshotRoot, "index.html")) ? "index.html" : "page.html");
    await page.goto("http://" + host + ":" + port + "/" + entry, { waitUntil: "domcontentloaded" });
    if (staticMode) {
      // 只保留服务端渲染内容：关闭动画，并把 Next.js hydration 前的 opacity:0 强制显示。
      await page.addStyleTag({
        content:
          "* { animation: none !important; transition: none !important; } div[style*='opacity:0'] { opacity: 1 !important; }",
      });
      await page.waitForTimeout(500);
    } else {
      if (scenario.clickText) {
        try {
          const target = page.getByText(scenario.clickText, { exact: false }).first();
          if (await target.count()) {
            await target.click({ timeout: 4000 });
            await page.waitForTimeout(scenario.clickWaitMs || 2000);
          }
        } catch (_) {
          /* 点击失败不致命，继续等目标文本 */
        }
      }
      if (scenario.waitForText) {
        try {
          await page.waitForFunction(
            (text) => document.documentElement && document.documentElement.innerHTML.includes(text),
            scenario.waitForText,
            { timeout: scenario.timeoutMs || 20000 }
          );
        } catch (error) {
          fs.mkdirSync(outDir, { recursive: true });
          const debugFile = path.join(outDir, "debug-" + (name || scenario.name) + "-" + theme + "-" + viewport + ".png");
          await page.screenshot({ path: debugFile, fullPage: true }).catch(() => {});
          const state = await page
            .evaluate(() => ({
              text: ((document.body && document.body.innerText) || "").slice(0, 400),
              storageKeys: Object.keys(localStorage).filter(
                (k) => k.includes("model") || k.includes("appKit")
              ),
              modelStore: (localStorage.getItem("__ds_remote_feature_store_model") || "").slice(0, 200),
            }))
            .catch(() => null);
          throw new Error(
            "等待「" +
              scenario.waitForText +
              "」超时；当前地址 " +
              page.url() +
              "；调试截图 " +
              debugFile +
              "；状态 " +
              JSON.stringify(state)
          );
        }
      } else {
        await page.waitForTimeout(scenario.waitMs || 6000);
      }
      await page.waitForTimeout(scenario.settleMs || 800);
    }

    fs.mkdirSync(outDir, { recursive: true });
    const baseName = name || scenario.name || "page";
    const file = path.join(outDir, baseName + "-" + theme + "-" + viewport + ".png");
    await page.screenshot({
      path: file,
      fullPage: staticMode ? true : scenario.fullPage !== false,
      animations: "disabled",
    });
    return { file, blocked: blockedCount() };
  } finally {
    await context.close();
  }
}

async function main() {
  const args = parseArgs(process.argv);
  const snapshot = path.resolve(args.snapshot);
  const entryCandidates = ["page.html", "index.html"];
  if (!entryCandidates.some((name) => fs.existsSync(path.join(snapshot, name)))) {
    throw new Error("快照目录里没有 page.html / index.html：" + snapshot);
  }
  const scenario = args.staticMode
    ? { name: args.name || "static", entry: fs.existsSync(path.join(snapshot, "index.html")) ? "index.html" : "page.html", mocks: {} }
    : args.scenarioFile
      ? loadScenarioFile(args.scenarioFile)
      : loadScenario(args.scenario);
  if (!scenario.entry) {
    scenario.entry = fs.existsSync(path.join(snapshot, "page.html")) ? "page.html" : "index.html";
  }
  const { chromium } = loadPlaywright();
  let browser;
  if (args.cdp) {
    // 连接已经启动好的浏览器（适合沙箱环境或复用已有实例）
    browser = await chromium.connectOverCDP(args.cdp);
  } else {
    const executablePath = findBrowser();
    const launchArgs = [];
    // 云服务器常以 root 运行；Chromium 默认拒绝 root，需要显式关沙箱。
    if (process.env.PLAYWRIGHT_NO_SANDBOX === "1" || (typeof process.getuid === "function" && process.getuid() === 0)) {
      launchArgs.push("--no-sandbox");
    }
    if (process.platform === "linux") launchArgs.push("--disable-dev-shm-usage");
    browser = await chromium.launch({ executablePath, headless: true, args: launchArgs });
  }
  const server = await serve(snapshot);
  const outputs = [];
  let blockedTotal = 0;
  try {
    for (const theme of args.themes) {
      for (const viewport of args.viewports) {
        const result = await shoot({
          browser,
          server,
          scenario,
          outDir: path.resolve(args.out),
          theme,
          viewport,
          host: args.host,
          staticMode: Boolean(args.staticMode),
          snapshotRoot: snapshot,
          name: args.name,
        });
        outputs.push(result.file);
        blockedTotal += result.blocked;
        console.log(result.file);
      }
    }
  } finally {
    if (!args.cdp) await browser.close();
    server.close();
  }
  console.log(
    JSON.stringify(
      {
        scenario: scenario.name,
        static: Boolean(args.staticMode),
        outputs,
        blocked_requests: blockedTotal,
      },
      null,
      2
    )
  );
}

main().catch((error) => {
  console.error(error.stack || String(error));
  process.exit(1);
});
