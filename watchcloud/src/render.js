// 对外唯一入口：app.js / rss.js 只从这里导入。
// 实现在 render-common.js（公共底座）、render-event.js（事件详情）、render-pages.js（页面）。
// 拆文件不改变任何 export 的名字与签名。
export {
  attr, dayKey, esc, formatDate, formatDay, formatNumber, formatRelativeTime,
  headingText, layout, levelBadge, statusDot,
} from "./render-common.js";
export {
  displayEventLevel, displayEventSummary, displayEventTitle, kindLabel,
  renderDetail, renderEventChanges,
} from "./render-event.js";
export {
  renderAbout, renderHome, renderNotFound, renderRobots, renderSitemap,
  renderSource, renderStatus, renderSubscribe,
} from "./render-pages.js";
