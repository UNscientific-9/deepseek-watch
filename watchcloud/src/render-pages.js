// 列表 / 状态 / 静态页面。页面只组合 common 与 event 的展示函数，不自己发明口径。
import {
  REPO_URL, SITE_NAME, SOURCES, SOURCE_ORDER, STATUS_HISTORY_SIZE, STATUS_LABELS,
  STATUS_TREND_DAYS, levelFilterLabel, levelLabel, sourceLabel,
} from "./constants.js";
import {
  QUALITY_DISTRIBUTION_LABELS, QUALITY_DISTRIBUTION_ORDER, QQ_GROUP_NUMBER, arrayOr, attr,
  dataFreshness, dayKey, emptyState, esc, filterChipUrl, formatDate, formatNumber,
  formatRelativeTime, groupEventsByDay, layout, levelBadge, nowSeconds, objectOr, pagination,
  panelHead, recordOrNull, sidebar, sitemapLastmod, statusDot, statusStrip,
  svg,
} from "./render-common.js";
import { displayEventLevel, displayEventSummary, displayEventTitle, isUncapturedChange } from "./render-event.js";

function signalCountText(event) {
  const count = formatNumber(event.signalCount);
  if (event.kind === "dsh_release") return `${count} 条说明`;
  if (event.kind === "dsh_commit") return `${count} 个提交`;
  return `${count} 处变化`;
}

function eventRow(event, nowTs = nowSeconds(), dayContext = null) {
  const date = formatDate(event.changedTs);
  const relative = formatRelativeTime(event.changedTs, nowTs, dayContext);
  const title = displayEventTitle(event);
  const summary = displayEventSummary(event);
  const level = displayEventLevel(event);
  const internal = isUncapturedChange(event);
  return `<article class="signal l${internal ? "0" : level}${internal ? " signal-internal" : ""}">
    <div class="signal-body">
      <div class="signal-meta">
        <span class="mono source-tag">${esc(sourceLabel(event.source))}</span>
        <span class="meta-dot" aria-hidden="true"></span>
        <time datetime="${attr(new Date(event.changedTs * 1000).toISOString())}" title="${attr(date)}">${esc(relative)}</time>
        ${event.signalCount > 1 ? `<span class="meta-dot" aria-hidden="true"></span><span>${signalCountText(event)}</span>` : ""}
        ${internal ? `<span class="level level-internal">未定级</span>` : levelBadge(level)}
      </div>
      <h3><a href="/e/${attr(event.slug)}">${esc(title)}</a></h3>
      ${summary ? `<p class="signal-summary">${esc(summary)}</p>` : ""}
    </div>
    <a class="signal-arrow" href="/e/${attr(event.slug)}" aria-label="${attr(`打开详情：${title}`)}">${svg("arrow")}</a>
  </article>`;
}

// 「未捕获」记录从主信号流拆出、默认折叠；页面总数与分页不变，避免误以为是已确认更新。
function renderSignalList(events, emptyHtml, nowTs = nowSeconds()) {
  if (!events.length) return emptyHtml;
  // 传 0 / 非法值时保持 formatRelativeTime 自己的兜底口径，不拿 1970 年当「今天」。
  const dayContext = Number(nowTs) ? { today: dayKey(nowTs), yesterday: dayKey(nowTs - 86400) } : null;
  const normal = events.filter((event) => !isUncapturedChange(event)), uncaptured = events.filter(isUncapturedChange);
  const groupedHtml = groupEventsByDay(normal, nowTs).map((group) => `<section class="day-group">
      <h3 class="day-head"><span>${esc(group.label)}</span><span class="day-count">${formatNumber(group.events.length)} 条</span></h3>
      ${group.events.map((event) => eventRow(event, nowTs, dayContext)).join("")}
    </section>`).join("");
  return `${normal.length ? groupedHtml : `<p class="internal-empty">本页记录均为未捕获到用户可见变化的内部调整。</p>`}
    ${uncaptured.length ? `<details class="internal-events">
      <summary><span>未提取到用户可见文案的记录</span><b>${formatNumber(uncaptured.length)} 条</b></summary>
      <div class="internal-events-list">${uncaptured.map((event) => eventRow(event, nowTs, dayContext)).join("")}</div>
    </details>` : ""}`;
}

function isoToTimestamp(value) {
  const ms = Date.parse(String(value || ""));
  return Number.isNaN(ms) ? 0 : Math.floor(ms / 1000);
}

function modelCatalogPanel(snapshot) {
  if (!snapshot) {
    return `<section class="catalog-panel" aria-labelledby="catalog-title">
      <div class="section-head">
        <div><p class="eyebrow">CURRENT MODELS / 当前模型目录</p><h2 id="catalog-title">官方 /models 现在有哪些模型</h2></div>
        <span class="mono">等待 /models 数据</span>
      </div>
      <p class="catalog-note">还没有模型目录快照。后台成功读取官方 /models 后，下一次推送会显示在这里。</p>
    </section>`;
  }
  const models = arrayOr(snapshot.models).filter((model) => model && typeof model === "object" && !Array.isArray(model));
  const change = recordOrNull(snapshot.last_change), added = arrayOr(change?.added).filter(Boolean), removed = arrayOr(change?.removed).filter(Boolean);
  const changeTs = isoToTimestamp(change?.at);
  const changedRecently = changeTs > 0 && nowSeconds() - changeTs < 7 * 86400;
  const changeParts = [];
  if (added.length) changeParts.push(`新增 ${added.map((id) => `<code>${esc(id)}</code>`).join("、")}`);
  if (removed.length) changeParts.push(`下架 ${removed.map((id) => `<code>${esc(id)}</code>`).join("、")}`);
  const changeText = changeParts.length ? `${esc(formatDate(changeTs))} · ${changeParts.join("；")}` : "无（与上次相同）";
  const checkedTs = isoToTimestamp(snapshot.checked_at);
  const checkedText = checkedTs ? formatDate(checkedTs) : "—";
  const rows = models.map((model) => {
    const firstSeenTs = isoToTimestamp(model.first_seen);
    const fingerprintTs = isoToTimestamp(model.fingerprint_checked_at) || checkedTs;
    const isNew = changedRecently && added.includes(model.id);
    return `<div class="catalog-row" role="row">
      <span class="catalog-id mono" role="cell" data-label="模型 API ID">${esc(model.id)}${isNew ? `<span class="catalog-new">NEW</span>` : ""}${model.in_catalog === false ? `<span class="catalog-tag">价格页</span>` : ""}</span>
      <span class="catalog-fp mono" role="cell" data-label="当前指纹" title="${attr(model.fingerprint || "")}">${esc(model.fingerprint || "—")}</span>
      <span class="mono" role="cell" data-label="首次记录">${esc(firstSeenTs ? formatDate(firstSeenTs) : "—")}</span>
      <span class="mono" role="cell" data-label="最近检查">${esc(fingerprintTs ? formatDate(fingerprintTs) : "—")}</span>
    </div>`;
  }).join("");
  return `<section class="catalog-panel" aria-labelledby="catalog-title">
    <div class="section-head">
      <div><p class="eyebrow">CURRENT MODELS / 当前模型目录</p><h2 id="catalog-title">官方 /models 现在有哪些模型</h2></div>
      <span class="mono">${formatNumber(models.length)} MODELS · 检查于 ${esc(checkedText)}</span>
    </div>
    <div class="catalog-summary">
      <p class="catalog-change${changeParts.length ? " is-changed" : ""}"><span>最近一次目录变化：</span>${changeText}</p>
      ${snapshot.catalog_available === false ? `<p class="catalog-note">这次快照没有 /models 目录，只显示价格页里的模型版本。</p>` : ""}
    </div>
    <div class="catalog-list" role="table" aria-label="当前模型目录">
      <div class="catalog-row catalog-head" role="row">
        <span role="columnheader">模型 API ID</span><span role="columnheader">当前指纹</span><span role="columnheader">首次记录</span><span role="columnheader">最近检查</span>
      </div>
      ${rows || `<p class="catalog-note">还没有模型数据，下一次巡检后出现。</p>`}
    </div>
    <p class="catalog-foot">目录来自官方 <code>GET /models</code>；新增或下架模型时会生成一条「模型目录」事件。<a href="/source/fingerprint">查看相关事件 ${svg("arrow")}</a></p>
  </section>`;
}

// 首页与来源页共用的信号流区块；缩进与旧模板逐字节一致。
function feedSection({
  sectionAttrs = "", eyebrow, heading, latestLine, summaryLine, filtered, q, activeLevel,
  chipUrl, events, empty, nowTs, total, limit, offset, basePath, params,
}) {
  return `<section class="feed"${sectionAttrs} aria-labelledby="feed-title">
        <div class="feed-head">
          <div>
            <p class="eyebrow">${eyebrow}</p>
            <h2 id="feed-title">${heading}</h2>
          </div>
          <p class="feed-summary">${latestLine ? `${latestLine}<br>` : ""}${esc(summaryLine)}</p>
        </div>
        ${filtered ? `<div class="active-filters">
          ${q ? `<a href="${attr(chipUrl("q"))}">关键词：${esc(q)} ×</a>` : ""}
          ${activeLevel !== "" ? `<a href="${attr(chipUrl("level"))}">级别：${esc(levelFilterLabel(activeLevel))} ×</a>` : ""}
        </div>` : ""}
        <div class="signal-list">
          ${renderSignalList(events, empty, nowTs)}
        </div>
        ${pagination({ total, limit, offset, basePath, params })}
      </section>`;
}

// 首页默认只看 3 级，标题要跟着级别走，不能一律写「最新变化」。
const LEVEL_HEADINGS = { high: "重要与值得看", 3: "重要变化", 2: "值得看的变化", 1: "轻微变化", 0: "噪音记录" };

function levelHeading(level) {
  // 空字符串表示「所有级别」；Number("") 是 0，不挡住会误显示成「噪音记录」。
  if (level === "" || level === null || level === undefined) return "最新变化";
  return LEVEL_HEADINGS[String(level)] || "最新变化";
}

export function renderHome({ events, total, totalAll, limit, offset, q, activeSource, activeLevel, statuses, counts, siteUrl, recentCount = null, nowTs = nowSeconds() }) {
  const latest = events[0];
  const freshness = dataFreshness(statuses, nowTs);
  const params = {};
  if (q) params.q = q;
  // 首页的级别必须显式写进翻页 / 链接：省略 level 会被默认值当成「只看重要」，
  // 读者在「所有级别」翻页时就会突然跳回重要视图。
  params.level = activeLevel === "" ? "all" : activeLevel;
  if (activeSource) params.source = activeSource;
  const filterBase = activeSource ? `/source/${activeSource}` : "/";
  // chip 只删除自己代表的筛选条件，保留其余条件。
  const chipUrl = (drop) => filterChipUrl(filterBase, params, drop, true);
  const filtered = Boolean(q || activeLevel !== "");
  const summaryParts = [];
  if (q) {
    summaryParts.push(`筛选出 ${formatNumber(total)} 条`);
  } else if (activeLevel !== "") {
    // 首页默认只看 3 级；这里不能说成「筛选出」，否则读者会以为自己动过筛选。
    summaryParts.push(`${levelFilterLabel(activeLevel)} · 共 ${formatNumber(total)} 条`);
  } else {
    if (recentCount !== null && recentCount !== undefined) summaryParts.push(`过去 24 小时 ${formatNumber(recentCount)} 条`);
    summaryParts.push(`共 ${formatNumber(totalAll ?? total)} 条记录`);
  }
  const summaryLine = summaryParts.join(" · ");
  const latestLine = latest && !filtered ? `最新更新 ${esc(formatRelativeTime(latest.changedTs, nowTs))}` : "";
  const body = `<main class="home">
    <section class="hero">
      <div class="hero-top">
        <p class="eyebrow">DEEPSEEK SIGNAL DESK / 独立观测</p>
        <p class="hero-stamp mono">${esc(formatDate(nowTs, true))} · 北京时间</p>
      </div>
      <div class="hero-copy">
        <h1>把每一次变化<span class="hero-break"></span>变成可读的<span class="mark">信号</span></h1>
        <p class="hero-lead">持续观察 DeepSeek 的公开页面、模型指纹与接口文档。只记录发生了什么、可能影响什么，以及你什么时候该看一眼。</p>
      </div>
    </section>
    <div class="home-grid">
      ${sidebar({ counts, activeSource, activeLevel, q, basePath: filterBase })}
      ${feedSection({
        sectionAttrs: ' id="signals"', eyebrow: "SIGNAL STREAM / 信号流",
        heading: q ? `搜索「${esc(q)}」` : activeSource ? esc(sourceLabel(activeSource)) : levelHeading(activeLevel),
        latestLine, summaryLine, filtered, q, activeLevel, chipUrl, events, nowTs, total, limit, offset, basePath: filterBase, params,
        empty: emptyState({
          title: q ? "没有匹配的筛选结果" : activeLevel === "high" ? "最近没有重要或值得看的记录" : activeLevel !== "" ? `没有${levelLabel(activeLevel)}级别的记录` : (totalAll ?? total) > 0 ? "这一页没有记录" : "还没有信号",
          text: q ? "当前条件下没有记录，换一个关键词或清除筛选。" : activeLevel !== "" ? "换一个级别，或者点左侧「所有级别」看全部信号。" : (totalAll ?? total) > 0 ? "页码可能已经过期，回到第一页看看。" : "监控已就绪。第一次采集之后，这里会出现可读的变化记录。",
          action: !filtered,
        }),
      })}
    </div>
    <section class="site-status" aria-labelledby="site-status-title">
      <p class="eyebrow" id="site-status-title">SITE STATUS / 站点状态</p>
      <dl class="hero-facts">
        <div><dt>已记录</dt><dd>${formatNumber(totalAll ?? total)}<span>条信号</span></dd></div>
        <div><dt>监控</dt><dd>${String(SOURCE_ORDER.length).padStart(2, "0")}<span>个来源</span></dd></div>
        <div><dt>巡检</dt><dd>≤30<span>分钟</span></dd></div>
      </dl>
      ${statusStrip(statuses, freshness)}
      <p class="hero-note">没有账号、没有 Cookie。<br>你只需要一个 RSS 阅读器。</p>
    </section>
  </main>`;
  return layout({
    title: "DeepSeek 更新与文档变化监控", path: "/", body, activeNav: "home", siteUrl,
    description: "DeepSeek 观测站：持续记录 DeepSeek 公开页面、文档与模型指纹的变化，提供可读解读与 RSS 订阅。",
  });
}

export function renderSource({ source, events, total, limit, offset, activeLevel, q = "", counts, siteUrl, modelsSnapshot = null, nowTs = nowSeconds() }) {
  const info = SOURCES[source];
  const params = {};
  if (activeLevel !== "") params.level = activeLevel;
  if (q) params.q = q;
  const filterBase = `/source/${source}`;
  const chipUrl = (drop) => filterChipUrl(filterBase, params, drop);
  const filtered = Boolean(q || activeLevel !== "");
  const latest = events[0];
  const summaryLine = filtered ? `筛选出 ${formatNumber(total)} 条` : `共 ${formatNumber(counts[source] || 0)} 条记录`;
  const latestLine = latest && !filtered ? `最新更新 ${esc(formatRelativeTime(latest.changedTs, nowTs))}` : "";
  const body = `<main class="page-main source-page">
    <header class="page-head">
      <p class="eyebrow">SOURCE / ${esc(info.short)}</p>
      <div class="page-head-grid">
        <div>
          <h1>${esc(info.label)}</h1>
          <p class="page-lead">${esc(info.description)}</p>
        </div>
        <div class="page-head-side">
          <span class="big-count">${formatNumber(counts[source] || 0)}</span>
          <span class="mono">RECORDED SIGNALS</span>
          <span class="mono">巡检：${esc(info.cadence)}</span>
        </div>
      </div>
    </header>
    ${info.catalog ? modelCatalogPanel(modelsSnapshot) : ""}
    <div class="home-grid">
      ${sidebar({ counts, activeSource: source, activeLevel, q, basePath: filterBase })}
      ${feedSection({
        sectionAttrs: ' id="signals"', eyebrow: `SIGNAL STREAM / ${esc(info.short)}`,
        heading: q ? `搜索「${esc(q)}」` : activeLevel !== "" ? esc(levelFilterLabel(activeLevel)) : "全部记录",
        latestLine, summaryLine, filtered, q, activeLevel, chipUrl, events, nowTs, total, limit, offset, basePath: filterBase, params,
        empty: emptyState({
          title: filtered ? "没有匹配的筛选结果" : (counts[source] || 0) > 0 ? "这一页没有记录" : "这个来源还没有信号",
          text: filtered ? "当前条件下没有记录，换一个关键词或清除筛选。" : (counts[source] || 0) > 0 ? "页码可能已经过期，回到第一页看看。" : "监控已就绪。第一次采集之后，这里会出现记录。",
          action: !filtered,
        }),
      })}
    </div>
  </main>`;
  return layout({ title: info.label, description: info.description, path: `/source/${source}`, body, activeNav: "home", siteUrl });
}

// 状态页：只给读者看「正不正常、多久前」；内部流水号 / UTC ISO 时间不直接铺开。

function friendlyStatusDetail(status) {
  const detail = String(status?.detail || "").trim();
  if (!detail || status?.status === "ok" || /^最后成功[:：]/.test(detail)) return "—";
  return detail
    .replace(/#\d+/g, "")
    .replace(/\d{4}-\d{2}-\d{2}T[\d:.]+Z/g, (value) => {
      const ts = Date.parse(value);
      return Number.isNaN(ts) ? value : formatDate(Math.floor(ts / 1000));
    })
    .replace(/\s+/g, " ");
}

function relativeAgeText(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  if (value < 60) return "刚刚";
  if (value < 3600) return `${Math.floor(value / 60)} 分钟前`;
  if (value < 86400) return `${Math.floor(value / 3600)} 小时前`;
  return `${Math.floor(value / 86400)} 天前`;
}

function statusTimeCell(ts, nowTs, srLabel) {
  if (!ts) return `<span class="mono" role="cell"><span class="sr-only">${srLabel}：</span>—</span>`;
  const age = relativeAgeText(nowTs - Number(ts));
  return `<span class="mono status-time" role="cell"><span class="sr-only">${srLabel}：</span>${esc(formatDate(ts))}<em>${esc(age)}</em></span>`;
}

function statusTable(statuses, nowTs = nowSeconds()) {
  if (!statuses.length) return emptyState({ title: "还没有状态数据", text: "第一次推送后，这里会显示每个来源的最后巡检时间。" });
  const details = statuses.map((status) => friendlyStatusDetail(status));
  const showDetail = details.some((detail) => detail && detail !== "—");
  return `<div class="status-table" role="table" aria-label="各来源监控状态">
    <div class="status-row status-head" role="row">
      <span role="columnheader">来源</span><span role="columnheader">状态</span><span role="columnheader">最后成功</span><span role="columnheader">最后信号</span>${showDetail ? `<span role="columnheader">说明</span>` : ""}
    </div>
    ${statuses.map((status, index) => `<div class="status-row" role="row">
      <span class="status-source" role="cell"><a href="/source/${attr(status.source)}">${esc(status.label || sourceLabel(status.source))}</a></span>
      <span role="cell"><span class="sr-only">状态：</span>${statusDot(status.status)} ${esc(STATUS_LABELS[status.status] || "待采集")}</span>
      ${statusTimeCell(status.lastSuccessTs, nowTs, "最后成功")}
      ${statusTimeCell(status.lastEventTs, nowTs, "最后信号")}
      ${showDetail ? `<span class="status-detail" role="cell"><span class="sr-only">说明：</span>${esc(details[index])}</span>` : ""}
    </div>`).join("")}
  </div>`;
}

function statusHistoryPanel(statusHistory = {}) {
  const rows = SOURCE_ORDER.map((source) => {
    // 手机端只放得下 14 格；桌面也统一用 14 格，避免“标题写 30、实际看到 14”。
    const entries = Array.isArray(statusHistory[source]) ? statusHistory[source].slice(0, STATUS_HISTORY_SIZE) : [];
    const padded = [...Array(STATUS_HISTORY_SIZE - entries.length).fill(null), ...entries.reverse()];
    let okCount = 0;
    let warnCount = 0;
    let emptyCount = 0;
    const cells = padded.map((item) => {
      if (!item) {
        emptyCount += 1;
        return `<span class="history-cell is-empty" aria-label="暂无记录"></span>`;
      }
      const isOk = item.status === "ok", isAbnormal = item.status === "warn" || item.status === "error";
      if (isOk) okCount += 1;
      else if (isAbnormal) warnCount += 1;
      const state = isOk ? "正常" : isAbnormal ? "抓取异常" : "待采集", cls = isOk ? "is-ok" : isAbnormal ? "is-warn" : "is-unknown";
      const label = `${formatDate(item.checkedTs)} · ${state}`;
      return `<span class="history-cell ${cls}" title="${attr(label)}" aria-label="${attr(label)}"></span>`;
    }).join("");
    const summary = `最近 ${STATUS_HISTORY_SIZE} 次巡检：正常 ${okCount} 次，异常 ${warnCount} 次，暂无记录 ${emptyCount} 次`;
    return `<div class="history-row">
      <a class="history-source" href="/source/${attr(source)}">${esc(sourceLabel(source))}</a>
      <div class="history-cells" role="img" aria-label="${attr(`${sourceLabel(source)}，${summary}`)}">${cells}</div>
    </div>`;
  }).join("");
  return `<div class="status-history">
    <div class="history-legend">
      <span><i class="history-legend-mark is-ok"></i>正常</span>
      <span><i class="history-legend-mark is-warn"></i>抓取异常</span>
      <span><i class="history-legend-mark is-unknown"></i>暂无记录</span>
    </div>
    <div class="history-scroll" tabindex="0" role="group" aria-label="最近巡检记录">${rows}</div>
  </div>`;
}

function pipelineSourceLabel(source) {
  const key = String(source || "").trim();
  if (key === "watchsite") return "推送器";
  if (key === "docwatch") return "文档采集";
  if (key === "webwatch") return "网页采集";
  return key ? sourceLabel(key) : "采集端";
}

// 「采集与推送」只保留最近推送、事件总数、来源计数；运维口径收进「技术明细」。
function pipelinePanel(pushMeta, nowTs, totalEvents = null) {
  const meta = objectOr(pushMeta);
  const countValue = (raw) => (raw === null || raw === undefined || !Number.isFinite(Number(raw)) ? null : Number(raw));
  const lastPushTs = Number(meta.lastPushTs) > 0 ? Number(meta.lastPushTs) : 0;
  const eventCount = countValue(meta.eventCount);
  const newEventCount = countValue(meta.newEventCount);
  const pushedCount = countValue(meta.pushedCount);
  const rejectedCount = countValue(meta.rejectedCount);
  const deadLetterCount = countValue(meta.deadLetterCount);
  const backlogCount = countValue(meta.backlogCount);
  const sourceCounts = recordOrNull(meta.sourceCounts);
  const qualityCounts = recordOrNull(meta.qualityCounts);
  const collectionErrors = Array.isArray(meta.collectionErrors) ? meta.collectionErrors : null;
  const siteTotal = totalEvents === null || totalEvents === undefined ? eventCount : Number(totalEvents);
  const sourceItems = sourceCounts
    ? SOURCE_ORDER.map((source) => `<li><span>${esc(sourceLabel(source))}</span><b>${formatNumber(sourceCounts[source] || 0)}</b></li>`).join("")
    : "";
  const qualityItems = qualityCounts
    ? QUALITY_DISTRIBUTION_ORDER.filter((key) => Number(qualityCounts[key] || 0) > 0)
        .map((key) => `<li><b>${formatNumber(qualityCounts[key])}</b><span>${esc(QUALITY_DISTRIBUTION_LABELS[key] || key)}</span></li>`).join("")
    : "";
  const pushResultItems = [["本轮新增", newEventCount], ["成功推送", pushedCount], ["待重试（被拒收）", rejectedCount], ["死信（不再重推）", deadLetterCount], ["积压未推送", backlogCount]]
    .map(([label, value]) => `<li><span>${label}</span><b>${value === null ? "暂无" : formatNumber(value)}</b></li>`).join("");
  const errorItems = (collectionErrors || []).map((item) => {
    const source = item && typeof item === "object" ? String(item.source || "") : "";
    const detail = item && typeof item === "object" ? String(item.detail || "") : String(item || "");
    if (!detail) return "";
    return `<li>${source ? `<b class="pipeline-error-source">${esc(pipelineSourceLabel(source))}</b>` : ""}<span>${esc(detail)}</span></li>`;
  }).filter(Boolean).join("");
  return `<section class="status-panel pipeline-panel">
    ${panelHead("PIPELINE / 采集与推送", "采集与推送", "OPS VIEW")}
    <div class="pipeline-cards">
      <div class="pipeline-card">
        <span class="pipeline-label">最近推送</span>
        <strong>${lastPushTs ? esc(formatDate(lastPushTs)) : "暂无"}</strong>
        <span class="pipeline-note">${lastPushTs ? `${esc(relativeAgeText(nowTs - lastPushTs))}更新` : "还没有收到推送记录"}</span>
      </div>
      <div class="pipeline-card">
        <span class="pipeline-label">站点事件总数</span>
        <strong>${siteTotal === null || !Number.isFinite(siteTotal) ? "暂无" : formatNumber(siteTotal)}</strong>
        <span class="pipeline-note">当前已入库的全部信号</span>
      </div>
      <div class="pipeline-card">
        <span class="pipeline-label">本轮推送</span>
        <strong>${pushedCount === null && newEventCount === null ? "暂无" : `${pushedCount === null ? "—" : formatNumber(pushedCount)} / ${newEventCount === null ? "—" : formatNumber(newEventCount)}`}</strong>
        <span class="pipeline-note">成功入库 / 本轮新增</span>
      </div>
    </div>
    <div class="pipeline-grid">
      <div class="pipeline-block">
        <h3>各来源计数</h3>
        ${sourceItems ? `<ul class="pipeline-source-list">${sourceItems}</ul>` : `<p class="pipeline-empty">暂无</p>`}
      </div>
    </div>
    <details class="pipeline-technical">
      <summary><span>技术明细</span><b>质量分布 / 推送结果 / 采集异常</b></summary>
      <p class="pipeline-note">推送端最近一轮统计的事件总数：${eventCount === null ? "暂无" : formatNumber(eventCount)}</p>
      <div class="pipeline-grid">
        <div class="pipeline-block">
          <h3>质量分布</h3>
          ${qualityItems ? `<ul class="pipeline-quality-list">${qualityItems}</ul>` : `<p class="pipeline-empty">暂无</p>`}
        </div>
        <div class="pipeline-block">
          <h3>推送结果</h3>
          <ul class="pipeline-source-list">${pushResultItems}</ul>
        </div>
        <div class="pipeline-block">
          <h3>采集异常</h3>
          ${errorItems ? `<ul class="pipeline-errors-list">${errorItems}</ul>` : `<p class="pipeline-empty">最近一轮推送没有报告采集异常。</p>`}
        </div>
      </div>
    </details>
  </section>`;
}

// 近 N 天的日期桶（从早到晚），rssStats 和 eventTrend 共用。
function dayWindow(nowTs, initial) {
  const byDay = new Map();
  for (let index = STATUS_TREND_DAYS - 1; index >= 0; index -= 1) {
    byDay.set(dayKey(nowTs - index * 86400), initial());
  }
  return byDay;
}

// rssStats 与 eventTrend 的柱状图完全同构，只有轨道样式不同。
function barsHtml(rows, isEvent = false) {
  const max = Math.max(1, ...rows.map(([, value]) => value));
  const track = isEvent ? "bar-track is-event" : "bar-track";
  return `<div class="bars">
      ${rows.map(([day, value]) => {
        const width = Math.max(0, Math.min(100, Math.round((value / max) * 100 / 5) * 5));
        return `<div class="bar-row">
        <span class="bar-day mono">${esc(day.slice(5))}</span>
        <span class="${track}"><i class="bar-fill-${width}"></i></span>
        <span class="bar-value mono">${formatNumber(value)}</span>
      </div>`;
      }).join("")}
    </div>`;
}

function rssStats(daily, todayEvents, nowTs) {
  const byDay = dayWindow(nowTs, () => ({ total: 0, sources: {} }));
  for (const row of daily) {
    if (!byDay.has(row.day)) continue;
    const entry = byDay.get(row.day);
    entry.total += row.requests;
    entry.sources[row.source] = (entry.sources[row.source] || 0) + row.requests;
  }
  const rows = [...byDay.entries()];
  const total = rows.reduce((sum, [, value]) => sum + value.total, 0);
  const today = byDay.get(dayKey(nowTs))?.total || 0;
  const breakdown = rows.reduce((acc, [, value]) => {
    for (const [source, count] of Object.entries(value.sources)) acc[source] = (acc[source] || 0) + count;
    return acc;
  }, {});
  return `<section class="stats-section">
    <div class="section-head">
      <div><p class="eyebrow">RSS PULLS / 拉取统计</p><h2>订阅拉取记录（近似）</h2></div>
      <span class="stats-total"><strong>${formatNumber(total)}</strong><span class="mono">LAST ${STATUS_TREND_DAYS} DAYS</span></span>
    </div>
    <div class="stats-today">
      <div><strong>${formatNumber(today)}</strong><span>今天记录到的拉取</span></div>
      <div><strong>${formatNumber(todayEvents)}</strong><span>今天新增事件</span></div>
      <div><strong>${formatNumber(rows[rows.length - 2]?.[1].total || 0)}</strong><span>昨天记录到的拉取</span></div>
    </div>
    <p class="stats-note">只记录日期、订阅源和次数。没有 IP、User-Agent、Cookie，也没有读者身份。为了控制数据库写入，每个运行实例每天每个 feed 最多记 1 次，所以这里显示的是拉取下限，不是真实拉取次数，更不等于订阅人数。</p>
    ${barsHtml(rows.map(([day, value]) => [day, value.total]))}
    <p class="stats-foot mono">SOURCE BREAKDOWN · ${Object.entries(breakdown).map(([source, count]) => `${esc(source === "all" ? "全部 feed" : sourceLabel(source))} ${formatNumber(count)}`).join(" · ") || "暂无拉取"}</p>
  </section>`;
}

function eventTrend(eventDaily, nowTs) {
  const byDay = dayWindow(nowTs, () => 0);
  for (const row of eventDaily) if (byDay.has(row.day)) byDay.set(row.day, row.count);
  const rows = [...byDay.entries()];
  const total = rows.reduce((sum, [, count]) => sum + count, 0);
  return `<section class="status-panel compact event-trend">
    ${panelHead("EVENTS / 新增事件", `近 ${STATUS_TREND_DAYS} 天新增`, `${formatNumber(total)} EVENTS`)}
    ${barsHtml(rows, true)}
  </section>`;
}

export function renderStatus({ statuses, statusHistory = {}, daily, eventDaily = [], totalEvents, counts, lastIngest, pushMeta = null, todayEvents = 0, siteUrl, nowTs = nowSeconds() }) {
  const freshness = dataFreshness(statuses, nowTs);
  const lastPush = Number(pushMeta?.lastPushTs) > 0 ? Number(pushMeta.lastPushTs) : Number(lastIngest) || 0;
  const staleNotice = freshness.stale
    ? `<div class="status-stale" role="alert">
        <b>数据已停更</b>
        <span>最后一次收到推送是 ${esc(formatDate(freshness.newestTs))}，已经 ${formatNumber(freshness.ageMinutes)} 分钟没有新数据。下面的来源状态停留在那次推送，不能代表现在。</span>
      </div>`
    : "";
  const body = `<main class="page-main status-page">
    <header class="page-head">
      <p class="eyebrow">SYSTEM / 监控状态</p>
      <div class="page-head-grid">
        <div>
          <h1>这条观测线还在正常工作吗？</h1>
          <p class="page-lead">Chat / Platform 网页与文档约每 5 分钟、Harness 页面约每 30 分钟、模型目录约每 5 分钟、模型指纹平时约每 10 分钟、发现变化后 2 小时内约每 5 分钟巡检一次。状态异常时，网站会保留最后一次成功的记录，不伪装成新鲜数据。</p>
        </div>
        <div class="page-head-side">
          <span class="big-count">${formatNumber(totalEvents)}</span>
          <span class="mono">TOTAL SIGNALS</span>
          <span class="mono">${lastPush ? `上次推送 ${formatDate(lastPush)}` : "等待第一次推送"}</span>
        </div>
      </div>
    </header>
    ${staleNotice}
    <div class="status-layout">
      <section class="status-panel history-panel">
        ${panelHead("RECENT CHECKS", `最近 ${STATUS_HISTORY_SIZE} 次巡检`, "绿色正常 · 橙色异常 · 灰色无记录")}
        ${statusHistoryPanel(statusHistory)}
      </section>
      <section class="status-panel">
        ${panelHead("SOURCE HEALTH", "来源健康度", `${statuses.length} SOURCES`)}
        ${statusTable(statuses, nowTs)}
      </section>
      ${pipelinePanel(pushMeta, nowTs, totalEvents)}
      ${rssStats(daily, todayEvents, nowTs)}
      ${eventTrend(eventDaily, nowTs)}
      <section class="status-panel compact">
        ${panelHead("COVERAGE", "记录分布")}
        <div class="coverage-list">
          ${SOURCE_ORDER.map((source) => `<a href="/source/${source}"><span>${esc(sourceLabel(source))}</span><b>${formatNumber(counts[source] || 0)}</b></a>`).join("")}
        </div>
      </section>
    </div>
  </main>`;
  return layout({
    title: "监控状态", path: "/status", body, activeNav: "status", siteUrl,
    description: "DeepSeek 观测站的来源健康度、采集与推送状态、巡检节奏与 RSS 拉取统计。",
  });
}

// 静态页。

function feedLink(href, label, siteUrl) {
  // RSS 阅读器需要完整地址；页面展示和复制都补上站点域名。
  const full = siteUrl ? `${siteUrl.replace(/\/$/, "")}${href}` : href;
  return `<div class="feed-link">
    <a href="${attr(href)}"><span>${esc(label)}</span><code>${esc(full)}</code></a>
    <button type="button" class="copy-button" data-copy="${attr(full)}" data-copy-name="订阅地址" aria-label="${attr(`复制${label}的 RSS 地址`)}">复制</button>
  </div>`;
}

function proseSection(eyebrow, title, body) {
  return `<section>
          <p class="eyebrow">${eyebrow}</p>
          <h2>${title}</h2>
          ${body}
        </section>`;
}

export function renderAbout({ siteUrl }) {
  const body = `<main class="page-main about-page">
    <header class="page-head about-head">
      <p class="eyebrow">ABOUT / 关于本站</p>
      <h1><span class="nowrap">一个一起看信号的</span><span class="mark">变化观测站</span></h1>
      <p class="page-lead">这里记录 DeepSeek 文档、网页、手机 App 和模型指纹的变化，整理成可读的中文信号，再通过 RSS 交给你。本站是非官方项目，与 DeepSeek 及其关联公司无隶属或授权关系。</p>
    </header>
    <div class="about-grid">
      <article class="about-copy">
        ${proseSection("01 / WHAT IT DOES", "只记录「发生了什么」", "<p>后台巡检六个公开来源：官方文档、Chat 网页、Platform 控制台、Harness、手机 App 与模型指纹。检测到变化时，按规则判断级别，生成简短的影响与建议，并保留原始页面链接和证据。</p>")}
        ${proseSection("02 / HOW TO READ", "级别是一个路标，不是结论", `<div class="level-explain">
            ${[3, 2, 1, 0].map((level) => `<div>${levelBadge(level)}<p>${esc({ 3: "可能会影响价格、能力或兼容性，建议尽快看。", 2: "值得花几分钟确认，可能要调整用法。", 1: "轻微变化，知道即可。", 0: "构建、缓存或纯前端抖动，通常可以忽略。" }[level])}</p></div>`).join("")}
          </div>`)}
        ${proseSection("03 / PRIVACY", "没有账号，也就不需要信任一个账号系统", "<p>全站只读，不使用 Cookie 或账号系统。RSS 拉取只按日期汇总，不记录 IP、User-Agent 或身份，不能定位到个人。</p>")}
        ${proseSection("04 / RSS", "把变化放进你的阅读器", `<p>把地址粘进任意 RSS 阅读器即可；默认只推送级别 1 及以上的记录。</p>
          <div class="feed-links">
            ${feedLink("/feed.xml", "全部信号", siteUrl)}
            ${SOURCE_ORDER.map((source) => feedLink(`/feed/${source}.xml`, sourceLabel(source), siteUrl)).join("")}
          </div>`)}
        ${QQ_GROUP_NUMBER ? `<section id="qq">
          <p class="eyebrow">05 / COMMUNITY</p>
          <h2>有问题，来群里说</h2>
          <p>站点没有评论区和账号。发现误报、想加一个监控页面，或者只是聊聊，都可以来 QQ 群。</p>
          <div class="feed-links qq-links">
            <div class="feed-link">
              <span class="qq-label"><span>QQ 交流群</span><code>${esc(QQ_GROUP_NUMBER)}</code></span>
              <button type="button" class="copy-button" data-copy="${attr(QQ_GROUP_NUMBER)}" data-copy-name="群号" aria-label="复制 QQ 群号">复制群号</button>
            </div>
          </div>
        </section>` : ""}
        ${proseSection("06 / OPEN SOURCE", "代码在 GitHub", `<p>项目以 MIT 许可开源；发现问题、想补充监控页面，欢迎开 Issue 或提交 PR。</p>
          <p><a class="button-quiet" href="${attr(REPO_URL)}" target="_blank" rel="noopener">打开 GitHub 仓库 ${svg("arrow")}</a></p>`)}
      </article>
    </div>
  </main>`;
  return layout({
    title: "关于", path: "/about", body, activeNav: "about", siteUrl,
    description: "DeepSeek 观测站是什么、如何阅读级别、隐私与 RSS 说明。",
  });
}

export function renderSubscribe({ siteUrl }) {
  const body = `<main class="page-main subscribe-page">
    <header class="page-head">
      <p class="eyebrow">SUBSCRIBE / 订阅</p>
      <h1><span class="nowrap">把变化放进</span><span class="mark">你的阅读器</span></h1>
      <p class="page-lead">不需要账号，也没有邮件打扰。复制一个 RSS 地址，粘进任意阅读器即可；默认只推送级别 1 及以上的记录。</p>
    </header>
    <div class="about-grid">
      <article class="about-copy">
        ${proseSection("01 / ALL SIGNALS", "订阅全部信号", `<p>一个地址覆盖文档、Chat、Platform、Harness、手机 App 和模型指纹六个来源。</p>
          <div class="feed-links">${feedLink("/feed.xml", "全部信号", siteUrl)}</div>`)}
        ${proseSection("02 / BY SOURCE", "只订阅你关心的来源", `<p>按来源拆分，适合只想跟某一类变化的读者。</p>
          <div class="feed-links">
            ${SOURCE_ORDER.map((source) => feedLink(`/feed/${source}.xml`, sourceLabel(source), siteUrl)).join("")}
          </div>`)}
        ${proseSection("03 / HOW TO", "怎么用", `<p>复制上面的地址 → 打开 Feedly、Inoreader、NetNewsWire 或任意 RSS 阅读器 → 添加订阅。网页和 RSS 的内容一致，不需要注册。</p>
          <p>不想用 RSS？可以用 Blogtrottr、Feedrabbit 这类“RSS 转邮件”服务，把地址填进去即可；本站不保存你的邮箱。</p>`)}
        ${proseSection("04 / OPEN SOURCE", "想自己部署？", `<p>站点和采集器都在 GitHub 上，MIT 许可，部署说明见仓库 <code>docs/DEPLOY.md</code>。</p>
          <p><a class="button-quiet" href="${attr(REPO_URL)}" target="_blank" rel="noopener">打开 GitHub 仓库 ${svg("arrow")}</a></p>`)}
      </article>
    </div>
  </main>`;
  return layout({
    title: "订阅", path: "/subscribe", body, activeNav: "", siteUrl,
    description: "订阅 DeepSeek 观测站：全部信号或按来源拆分的 RSS，无需账号。",
  });
}

export function renderNotFound({ siteUrl }) {
  return layout({
    title: "页面不存在", description: "这个页面不存在。", path: "/404",
    body: `<main class="not-found"><p class="eyebrow">404 / LOST SIGNAL</p><h1>这条信号<br>没有找到</h1><p>链接可能已经过期，或者这个页面从未存在。</p><a class="button-primary" href="/">回到信号流 ${svg("arrow")}</a></main>`,
    activeNav: "", siteUrl, noIndex: true,
  });
}

export function renderSitemap(events, siteUrl) {
  const base = siteUrl.replace(/\/$/, "");
  const latestLastmod = sitemapLastmod(events[0]?.changedTs);
  const urls = [
    ...[ "/", "/about", "/subscribe", "/status", "/feed.xml" ].map((path) => ({ path, lastmod: latestLastmod })),
    ...SOURCE_ORDER.map((source) => ({ path: `/source/${source}`, lastmod: latestLastmod })),
    ...SOURCE_ORDER.map((source) => ({ path: `/feed/${source}.xml`, lastmod: latestLastmod })),
    ...events.map((event) => ({ path: `/e/${event.slug}`, lastmod: sitemapLastmod(event.changedTs) })),
  ];
  return `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
${urls.map(({ path, lastmod }) => `  <url><loc>${esc(base + path)}</loc>${lastmod ? `<lastmod>${lastmod}</lastmod>` : ""}</url>`).join("\n")}
</urlset>`;
}

// /llms.txt（D-01 最小版）：给 LLM 与脚本一条稳定的纯文本入口。
// 只做这一份索引，不做单条 md / 分类分片——同一份记录导出多份，一致性和维护
// 成本都会翻倍，而我们总共只有百来条事件，一份 llms.txt + RSS 已经够读。
export function renderLlms(events, siteUrl) {
  const base = siteUrl.replace(/\/$/, "");
  const lines = [
    "# " + SITE_NAME,
    "",
    "> 只读观测站：记录 DeepSeek 官方公开页面、手机 App 与模型指纹的变化，"
      + "每条变化都附证据、影响与建议。不是 DeepSeek 官方项目。",
    "",
    "## 机器入口",
    "",
    "- 全部事件 RSS：" + base + "/feed.xml",
    ...SOURCE_ORDER.map((source) => "- " + sourceLabel(source) + " RSS："
      + base + "/feed/" + source + ".xml"),
    "- 站点地图：" + base + "/sitemap.xml",
    "- 健康检查：" + base + "/healthz",
    "",
    "## 口径",
    "",
    "- 级别：0 噪音 / 1 轻微 / 2 值得看 / 3 重要（0 级照常归档，不发邮件）",
    "- 来源：" + SOURCE_ORDER.map((source) => source + "（" + sourceLabel(source) + "）").join(" / "),
    "",
    "## 最近事件（" + events.length + " 条，按变化时间倒序）",
    "",
  ];
  for (const event of events) {
    lines.push(
      "- [" + displayEventLevel(event) + "] " + displayEventTitle(event)
      + " — " + sourceLabel(event.source) + " · " + formatDate(event.changedTs, false)
      + " — " + base + "/e/" + event.slug,
    );
  }
  lines.push("");
  return lines.join("\n");
}

export function renderRobots(siteUrl) {
  const base = siteUrl.replace(/\/$/, "");
  return `User-agent: *
Allow: /
Disallow: /internal/

Sitemap: ${base}/sitemap.xml
`;
}
