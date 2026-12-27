(() => {
  // 全站脚本：复制 RSS 地址 / QQ 群号、主题切换与站内局部导航。
  // 没有第三方请求，也不使用 Cookie。
  async function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
    const input = document.createElement("textarea");
    input.value = text;
    input.setAttribute("readonly", "");
    input.style.position = "fixed";
    input.style.opacity = "0";
    document.body.appendChild(input);
    input.select();
    const ok = document.execCommand("copy");
    input.remove();
    return ok;
  }

  const copyStatus = document.getElementById("copy-status");
  // 多个复制按钮共用同一行状态提示：每次写入递增序号，定时器只清自己那一次，
  // 否则先点的按钮 1.6 秒后会把后点按钮的「已复制」提前抹掉。
  let copyStatusSeq = 0;
  // 每个按钮各自计时：同一页可能有多条 RSS 地址，共用一个 timer 会让
  // 先点的按钮永远停在「已复制」。
  const copyTimers = new WeakMap();
  for (const node of document.querySelectorAll("[data-copy]")) {
    // 带提示气泡的图标按钮：复制反馈写进气泡，不能替换按钮 textContent（会连图标一起删掉）。
    const tip = node.querySelector("[data-copy-tip]");
    const labelNode = tip || node;
    // 记住原始按钮文案；不能用「当前 textContent」，否则连续点击会把「已复制」当成原文。
    if (!node.dataset.copyLabel) node.dataset.copyLabel = labelNode.textContent;
    node.addEventListener("click", async (event) => {
      event.preventDefault();
      const text = node.getAttribute("data-copy") || node.textContent || "";
      const label = node.dataset.copyLabel;
      let ok = false;
      try {
        ok = await copy(text);
      } catch {
        ok = false;
      }
      window.clearTimeout(copyTimers.get(node) || 0);
      if (tip) {
        tip.textContent = ok ? `已复制群号 ${text}` : "复制失败，请重试";
        node.classList.toggle("is-copied", ok);
        node.classList.toggle("is-copy-failed", !ok);
      } else {
        node.textContent = ok ? "已复制" : "复制失败";
      }
      const statusSeq = (copyStatusSeq += 1);
      if (copyStatus) {
        const name = node.dataset.copyName || "内容";
        copyStatus.textContent = ok
          ? `已复制${name} ${text}`
          : "复制失败，请重试";
      }
      // 失败也恢复原文案：否则按钮会一直停在「复制失败」，用户不知道还能再试。
      copyTimers.set(
        node,
        window.setTimeout(() => {
          if (tip) {
            tip.textContent = label;
            node.classList.remove("is-copied", "is-copy-failed");
          } else {
            node.textContent = label;
          }
          if (copyStatus && statusSeq === copyStatusSeq) copyStatus.textContent = "";
        }, 1600),
      );
    });
  }

  const root = document.documentElement;
  const toggle = document.querySelector("[data-theme-toggle]");
  const themeMeta = document.querySelector('meta[name="theme-color"]');
  const systemDark = window.matchMedia("(prefers-color-scheme: dark)");
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const supportsViewTransition = typeof document.startViewTransition === "function";
  let themeTransitioning = false;

  function effectiveTheme() {
    return root.dataset.theme || (systemDark.matches ? "dark" : "light");
  }

  function syncThemeUi() {
    const isDark = effectiveTheme() === "dark";
    if (themeMeta) themeMeta.setAttribute("content", isDark ? "#0C161B" : "#F4F1E9");
    if (toggle) {
      const label = isDark ? "切换到浅色主题" : "切换到深色主题";
      toggle.setAttribute("aria-label", label);
      toggle.setAttribute("title", label);
    }
  }

  function applyTheme(next) {
    root.dataset.theme = next;
    try {
      localStorage.setItem("ds-theme", next);
    } catch {
      // 无法保存时本次切换仍然生效。
    }
    syncThemeUi();
  }

  function toggleTheme(event) {
    if (themeTransitioning) return;

    const next = effectiveTheme() === "dark" ? "light" : "dark";

    // 不支持 View Transitions 或用户偏好减少动效时，直接切换。
    if (!supportsViewTransition || reduceMotion.matches) {
      applyTheme(next);
      return;
    }

    // 固定取按钮中心：无论点在按钮哪个位置或键盘触发，圆心都落在按钮正中。
    const button = event.currentTarget instanceof Element ? event.currentTarget : toggle;
    const rect = button ? button.getBoundingClientRect() : null;
    const x = rect ? rect.left + rect.width / 2 : window.innerWidth / 2;
    const y = rect ? rect.top + rect.height / 2 : window.innerHeight / 2;

    root.style.setProperty("--theme-vt-x", `${x}px`);
    root.style.setProperty("--theme-vt-y", `${y}px`);

    // 浅色展开、深色收拢。
    root.classList.remove("theme-switch-to-light", "theme-switch-to-dark");
    root.classList.add(next === "light" ? "theme-switch-to-light" : "theme-switch-to-dark");

    themeTransitioning = true;
    let transition;
    try {
      transition = document.startViewTransition(() => applyTheme(next));
    } catch {
      themeTransitioning = false;
      root.classList.remove("theme-switch-to-light", "theme-switch-to-dark");
      applyTheme(next);
      return;
    }
    transition.finished.finally(() => {
      themeTransitioning = false;
      root.classList.remove("theme-switch-to-light", "theme-switch-to-dark");
    });
  }

  if (toggle) {
    toggle.addEventListener("click", toggleTheme);
  }

  systemDark.addEventListener?.("change", syncThemeUi);
  syncThemeUi();

  // 打印 / 存 PDF 时展开所有折叠区，避免 EVIDENCE / 判级依据被截掉。
  const openedForPrint = new Set();
  window.addEventListener("beforeprint", () => {
    openedForPrint.clear();
    for (const details of document.querySelectorAll("details")) {
      if (!details.open) {
        openedForPrint.add(details);
        details.open = true;
      }
    }
  });
  window.addEventListener("afterprint", () => {
    for (const details of openedForPrint) details.open = false;
    openedForPrint.clear();
  });

  // 站内筛选 / 换来源 / 翻页只替换主内容区：不再整页重载，也就不闪、不跳回顶部。
  // 服务端仍然是普通 HTML 页面，关掉 JS 或直接访问链接都照常工作。
  const mainRegion = document.getElementById("main");
  const PARTIAL_PATH = /^\/(?:$|source\/)/;
  const canPartial =
    mainRegion &&
    PARTIAL_PATH.test(location.pathname) &&
    typeof window.fetch === "function" &&
    typeof window.DOMParser === "function" &&
    window.history &&
    typeof window.history.pushState === "function";

  if (canPartial) {
    const CACHE_TTL = 60_000;
    const cache = new Map();
    let latest = 0;
    let loadingTimer = 0;
    let displayedRoute = location.pathname + location.search;

    function partialUrl(event) {
      const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
      if (!link) return null;
      if (link.target && link.target !== "_self") return null;
      if (link.hasAttribute("download")) return null;
      const url = new URL(link.href, location.href);
      if (url.origin !== location.origin) return null;
      if (!PARTIAL_PATH.test(url.pathname)) return null;
      // 同页锚点交给浏览器自己处理。
      if (url.hash && url.pathname === location.pathname && url.search === location.search) return null;
      return url;
    }

    function loadHtml(url) {
      const key = url.href;
      const hit = cache.get(key);
      if (hit && Date.now() - hit.at < CACHE_TTL) return hit.promise;
      const promise = fetch(key, { credentials: "same-origin", headers: { accept: "text/html" } })
        .then((response) => {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          return response.text();
        })
        .catch((error) => {
          cache.delete(key);
          throw error;
        });
      cache.set(key, { at: Date.now(), promise });
      if (cache.size > 12) cache.delete(cache.keys().next().value);
      return promise;
    }

    const HEAD_NODES = [
      ['meta[name="description"]', "meta"],
      ['meta[name="robots"]', "meta"],
      ['link[rel="canonical"]', "link"],
      ['meta[property^="og:"]', "meta"],
      ['meta[property^="article:"]', "meta"],
      ['meta[name^="twitter:"]', "meta"],
      ['script[type="application/ld+json"]', "script"],
    ];

    function syncHead(doc) {
      if (!doc.head) return;
      for (const [selector, tag] of HEAD_NODES) {
        for (const node of Array.from(document.head.querySelectorAll(selector))) node.remove();
        for (const source of Array.from(doc.head.querySelectorAll(selector))) {
          const node = document.createElement(tag);
          for (const attr of Array.from(source.attributes)) node.setAttribute(attr.name, attr.value);
          if (tag === "script") node.textContent = source.textContent;
          document.head.appendChild(node);
        }
      }
    }

    function ensureRouteStatus() {
      let status = document.getElementById("route-status");
      if (!status) {
        status = document.createElement("div");
        status.id = "route-status";
        status.className = "sr-only";
        status.setAttribute("role", "status");
        status.setAttribute("aria-live", "polite");
        status.setAttribute("aria-atomic", "true");
        document.body.appendChild(status);
      }
      return status;
    }

    function announceSwap() {
      const heading = mainRegion.querySelector("h1");
      const label = String(heading?.textContent || document.title || "").replace(/\s+/g, " ").trim();
      ensureRouteStatus().textContent = label ? `已切换到：${label}` : "页面已更新";
    }

    function focusMain() {
      try {
        mainRegion.focus({ preventScroll: true });
      } catch {
        mainRegion.focus();
      }
    }

    function swapIn(html) {
      const doc = new DOMParser().parseFromString(html, "text/html");
      const next = doc.getElementById("main");
      if (!next) return false;
      syncHead(doc);
      mainRegion.innerHTML = next.innerHTML;
      if (doc.title) document.title = doc.title;
      focusMain();
      announceSwap();
      return true;
    }

    // 换页后把列表顶部放到顶栏下面；只是换筛选条件时保持原位。
    function reveal() {
      const feed = document.getElementById("signals");
      if (!feed) return;
      const top = feed.getBoundingClientRect().top + window.scrollY - 74;
      if (window.scrollY > top) window.scrollTo({ top, behavior: "auto" });
    }

    async function navigate(url, { push = true, paginate = false, scrollY } = {}) {
      const token = (latest += 1);
      // 上一次导航的 140ms 定时器要先清掉：快速连点时它的句柄会被新导航覆盖，
      // 过期回调仍会给 mainRegion 加 is-loading，而新导航的 finally 只清自己的
      // 状态，没人再移除 → 主区永久停在 opacity:0.55。
      window.clearTimeout(loadingTimer);
      loadingTimer = window.setTimeout(() => mainRegion.classList.add("is-loading"), 140);
      try {
        const html = await loadHtml(url);
        if (token !== latest) return;
        if (push) history.replaceState({ ...history.state, scrollY: window.scrollY }, "");
        if (!swapIn(html)) throw new Error("partial swap failed");
        if (push) history.pushState({ partial: true }, "", url.href);
        displayedRoute = url.pathname + url.search;
        if (paginate) reveal();
        else if (!push && Number.isFinite(scrollY)) window.scrollTo({ top: scrollY, behavior: "instant" });
      } catch {
        // 局部刷新失败就退回整页跳转，功能不能因为优化而变差。
        if (token === latest) location.href = url.href;
      } finally {
        if (token === latest) {
          window.clearTimeout(loadingTimer);
          mainRegion.classList.remove("is-loading");
        }
      }
    }

    document.addEventListener("click", (event) => {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const url = partialUrl(event);
      if (!url) return;
      event.preventDefault();
      navigate(url, { paginate: Boolean(event.target.closest(".pagination")) });
    });

    // 搜索框走同一套局部刷新，但要拦住表单默认提交。
    document.addEventListener("submit", (event) => {
      const form = event.target instanceof Element ? event.target.closest(".search-form") : null;
      if (!form) return;
      event.preventDefault();
      const url = new URL(form.getAttribute("action") || location.pathname, location.href);
      url.search = "";
      for (const [key, value] of new FormData(form)) {
        const text = String(value).trim();
        if (text) url.searchParams.set(key, text);
      }
      navigate(url);
    });

    window.addEventListener("popstate", (event) => {
      if (location.pathname + location.search === displayedRoute) {
        // 同页锚点交给浏览器，同时让仍在路上的旧请求失效。
        latest += 1;
        window.clearTimeout(loadingTimer);
        mainRegion.classList.remove("is-loading");
        return;
      }
      navigate(new URL(location.href), { push: false, scrollY: event.state?.scrollY });
    });

    // 鼠标停在链接上就先取回来，点下去基本是瞬间换内容。
    let hoverTimer = 0;
    document.addEventListener("mouseover", (event) => {
      if (navigator.connection && navigator.connection.saveData) return;
      const url = partialUrl(event);
      if (!url) return;
      window.clearTimeout(hoverTimer);
      hoverTimer = window.setTimeout(() => {
        loadHtml(url).catch(() => {});
      }, 90);
    });
  }
})();
