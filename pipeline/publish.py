"""唯一的站点写入口：POST /internal/ingest（口径 D30 / 交接文档 §8.6）。

**别的模块不许自己向站点发请求。** 所有事件上站都走 `publish_event()`，
这样「已上站」状态、重试、告警和日志才有唯一出处。

硬规则：
    - `judged_at` 为空的事件绝不上站（D5）：AI 还没写解读，就不许把规则原文推给用户；
    - 对外文案一律取 AI 终审结果（summary_points / analysis.sections / impact / advice），
      不再使用事件行里的初始 title / summary，避免「规则直出」重新混上站（D1 / D5）；
    - 只有服务端明确接收（HTTP 2xx + `ok: true` + 接收条数 > 0）才写 `published=1`；
    - 5xx / 网络错误最多重试 2 次；4xx 与服务端拒收不重试（重试同一份内容不会变好）；
    - 任何失败都记「哪条事件、什么错、试了几次」；日志与异常里绝不含 INGEST_TOKEN。

环境变量：
    INGEST_URL            站点 ingest 地址，默认 https://deepseek-watch.pages.dev/internal/ingest
    INGEST_TOKEN          Bearer token；没配时视为配置缺失，拒绝发送（不发裸请求）
    INGEST_ALLOWED_HOST   额外允许的 ingest 域名（逗号分隔），用于灰度 / 自定义域名

字段契约以 `watchcloud/src/ingest.js` 的 `normalizeEventDetailed()` 为准：
    id / slug / source / kind / level / level_label / title / summary / impact / action /
    signal_count / changed_ts / detected_ts / page_url / archive_url / evidence /
    changes_detail / payload / search_text
其中 ingest.js 不读取 `created_at`；事件时间由 `created_at` 转成 epoch 的 `changed_ts`。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from itertools import islice
from typing import Any, Callable

from . import config, extract, frontend, jsonio, levels, net, normalize, retry, store
from .normalize import as_text as _text, text_list as _text_list

logger = logging.getLogger(__name__)

DEFAULT_INGEST_URL = "https://deepseek-watch.pages.dev/internal/ingest"
DEFAULT_INGEST_HOST = "deepseek-watch.pages.dev"
INGEST_URL_ENV = "INGEST_URL"
INGEST_TOKEN_ENV = "INGEST_TOKEN"
INGEST_ALLOWED_HOST_ENV = "INGEST_ALLOWED_HOST"

REQUEST_TIMEOUT = 30.0
# 首次尝试 + 最多 2 次重试。
MAX_ATTEMPTS = 3
# 第 1 / 2 次失败后的等待秒数；测试可整体替换成 (0, 0)。取值算法在 retry.delay_for。
RETRY_DELAYS = (2.0, 5.0)
MAX_RESPONSE_BYTES = 1_000_000
MAX_INGEST_BYTES = 4_000_000

# 与 watchcloud/src/ingest.js 的归一化上限对齐，避免服务端静默截断。
MAX_EVIDENCE = 20
MAX_EVIDENCE_CHARS = 1000
# 逐条影响：与省流一一对应，判读模板最多 20 条（D34），多出来的不发布。
MAX_IMPACTS = 20

# 技术证据行：采集侧硬证据（前端版本 / 资源文件名 / 页面哈希 / 接口 / 文案）排在
# AI 引文前面。原始信号在判读完成后会被删掉（run.py 的 judge_input），所以事件入库时
# 由 build_structured 先把要展示的那部分挑进 structured_json，发布时再转成人话。
# 2026-12-10 起 compare 不再产出语义信号，只产出「变化事实」（_FACT_KIND）：
# 哪个文件变了、各多少行增删、前后哈希、是否纯重建。下面这套按 kind 拼人话的
# 分支保留，只为读库里的历史事件——它们的 structured_json 里存的是旧信号。
_TECH_SIGNAL_KINDS = ("file_change",
                      "build_meta", "api_change", "asset_url", "asset_content",
                      "frontend_visible", "page_attr", "css_change", "i18n_change",
                      "page_html",
                      # 灰度开关改名 / 请求头变化：键名 / 头名本身就是证据，
                      # 必须进技术证据行（reference/2-flags.md、4-instrument.md）。
                      "flag_change", "instrument_change",
                      # 元数据对照（payload.meta）要这两类信号的数据：内容变化的体积、
                      # 指纹的前后值。它们不会多出证据行（_technical_lines 不处理它们），
                      # 加进白名单只是让发布时仍拿得到（契约 2.1 的例外条款）。
                      "fingerprint_change")
_TECH_SIGNAL_FIELDS = ("kind", "page", "asset", "detail", "before", "after",
                       "action", "ref_kind", "role", "field", "added", "removed",
                       "added_count", "removed_count",
                       # 变化事实（file_change）：证据相对路径 + 行数 + 双哈希 + 纯重建标记。
                       # 站点技术证据栏和元数据对照表都从这里读，不再需要语义信号。
                       "path", "before_sha", "after_sha", "before_lines", "after_lines", "rebuild",
                       # 语言包 key 级变化：包名 + 改值项（旧值 → 新值）；
                       # CSS 变量变化 / 同一文案重复次数变化也走这里。
                       "pack", "changed", "changed_count", "changed_vars",
                       "repeat_changed",
                       # 资源改名清单（旧文件名 → 新文件名）与内容变化前后的体积：
                       # 详情页「元数据对照」按对生成行，发布时已经拿不到原始信号。
                       # renamed_from：文件名换了、内容也变了的旧地址（asset_content）。
                       # renamed_count：改名总数（列表本身只带前 10 条）。
                       "renamed", "renamed_count", "renamed_from",
                       "before_size", "after_size",
                       # 页面 HTML 哈希（page_html 信号）。旧值字段现在还没有人产出，
                       # 先留在这里：采集侧补上 before_html_sha 后，证据行自动变成
                       # 「旧 → 新」，发布端不用再改。
                       "html_sha", "before_html_sha",
                       # 代码级技术变化：摘要给人看，code_added / code_removed
                       # 给「变化明细」重建 diff（删除方向不能写成新增）。
                       "technical_note", "code_added", "code_removed")
_MAX_TECH_SIGNALS = 40
_MAX_TECH_ITEMS = 10
_MAX_TECH_ITEM_CHARS = 200
# 资源证据行一行最多列几项：证据合计上限 20 条，单行太长会把 AI 引文挤出去。
_MAX_ASSET_ITEMS = 6
# 语言包逐条明细：每个包最多 3 条、整条事件最多 5 条，单条明细最多 160 字。
# 中文文案改写是最常见的变化类型，只给「改值 N 条」等于没说；但明细也不能挤爆证据区。
_MAX_I18N_DETAIL_LINES = 3
_MAX_I18N_DETAIL_TOTAL = 5
_MAX_I18N_ENTRY_CHARS = 160
# 资源类型 -> 证据行里的中文名；顺序就是证据行的展示顺序。
_ASSET_LABELS = (("js", "脚本资源"), ("script", "脚本资源"),
                 ("css", "样式资源"), ("style", "样式资源"),
                 ("font", "字体资源"), ("image", "图片资源"),
                 ("img", "图片资源"), ("manifest", "清单文件"))
_ASSET_LABEL_ORDER = ("脚本资源", "样式资源", "字体资源", "图片资源", "清单文件", "其他资源")
# 信号没带 ref_kind 时按扩展名兜底：文档站那一路只比引用地址，不带资源类型。
_ASSET_EXT_LABELS = (
    ((".js", ".mjs"), "脚本资源"),
    ((".css",), "样式资源"),
    (frontend.FONT_EXTS, "字体资源"),
    ((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico"), "图片资源"),
    ((".json", ".webmanifest"), "清单文件"),
)
# 页面 HTML 哈希只写前 8 位：和站点上「commit-id」那一档信息的粒度一致。
_HEX_HASH_RE = re.compile(r"[0-9a-fA-F]{8,}")
_HTML_HASH_AFTER_KEYS = ("html_sha", "after", "after_sha")
_HTML_HASH_BEFORE_KEYS = ("before_html_sha", "before_sha", "before")
_NO_VALUE = "（无）"
# 详情页「元数据对照」表（payload.meta，契约 .tmp/meta-contract.md 第 2 节）：
# 最多 12 行、label ≤ 24 字符、before / after ≤ 120 字符，只列真的变化过的项。
# 三端（发布 / 旧链路采集 / 站点 ingest.js）必须同口径。
MAX_META_ROWS = 12
MAX_META_LABEL_CHARS = 24
MAX_META_VALUE_CHARS = 120
# 站点状态页「采集异常」列表上限，与 watchcloud/src/ingest.js 的
# MAX_PUSH_META_ERRORS 对齐；单条说明上限也按那边的 1000 字符截断。
MAX_COLLECTION_ERRORS = 40
MAX_COLLECTION_ERROR_CHARS = 1000
# 资源改名一行只放一对、同类最多 3 行；新增 / 移除清单每行最多 3 个文件名。
_MAX_META_ASSET_PAIRS = 3
_MAX_META_LIST_ITEMS = 3
# ingest.js 的 MAX_CHANGE_GROUPS=100：单事件主行 1 + DELETE 1 + 每组 INSERT 1。
# 服务端已能拆批处理超长事件组，但这里仍比 100 更严一点：发布端主动少带几组，
# 比让一次请求扛 100 条明细更稳，也不会碰到单事件 payload 的体积上限。
MAX_CHANGE_GROUPS = 48
MAX_CHANGE_BULLETS = 8
MAX_CHANGE_BULLET_CHARS = 500
MAX_CHANGE_NOTE_CHARS = 1000
MAX_PAYLOAD_CHARS = 60_000
MAX_SEARCH_CHARS = 20_000
# 与 watchcloud/src/ingest.js 的 MAX_MODELS_IN_SNAPSHOT 对齐。
MAX_MODELS_SNAPSHOT = 50
MIN_CHANGED_TS = 946_684_800  # 2000-01-01，ingest.js 的下限

# 站点详情页结构化字段的上限。站点自己最多展示 10 条来源 / 200 条说明，
# 但这里比站点更严：结构化字段和 AI 正文共用 payload 的 60,000 字符上限
# （见 _fit_payload_block），放不下会导致整条事件发不出去，宁可少带一点。
MAX_STRUCTURED_SOURCES = 10
MAX_STRUCTURED_CHANNELS = 10
MAX_STRUCTURED_NOTES = 40
MAX_STRUCTURED_NOTE_CHARS = 500
MAX_RELEASE_NOTE_BLOCKS = 100
MAX_RELEASE_NOTE_CHARS = 500
# 单条更新日志的总字数上限：100 块 × 500 字 = 50,000 字符，会和 AI 正文一起顶穿
# payload 的 60,000 上限（_fit_payload_block 无法裁剪它，只能整条拒发）。
# 官方实测最长的一版中文日志约 7,000 字，20,000 足够，留出正文空间。
MAX_RELEASE_NOTE_TOTAL_CHARS = 20_000

# 事件 kind：流水线内部用任务的 compare 名（page / asset / app …），站点认的是历史标签
# （watchcloud/src/render-event.js 的 KIND_LABELS：page_text / assets / app_release …）。
# 在出口统一映射一次，否则新链路所有事件在站上都会显示成「其它变化」，
# 且 DSH 下载区块 / App 双平台区块不会渲染（D31/D32）。
SITE_KINDS = {
    "page": "page_text",
    "asset": "assets",
    # 平台公告不是「前端资源」：站点有独立的 platform_banner 标签与展示。
    # 事件种类由 run._event_row 按信号内容覆盖到 banner（见 _event_compare_kind）。
    "banner": "platform_banner",
    "release": "dsh_release",
    "npm": "dsh_release",
    "commits": "dsh_commit",
    "desktop": "dsh_release",
    "app": "app_release",
    "catalog": "catalog",
    "fingerprint": "fingerprint",
    "balance": "fingerprint",
    "model_versions": "model_version",
}


def site_kind(kind: str) -> str:
    """把任务的 compare 名映射成站点认的 kind；未知值原样返回（不猜）。"""
    return SITE_KINDS.get(kind, kind)


# build_structured 接受「信号 kind」，也接受任务的 compare 名：run.py 的
# _event_row 里拿得到的是后者，直接传进来不必再绕一层映射。
STRUCTURED_KINDS = {
    "app_version": "app",
    "app": "app",
    "app_release": "app",
    "desktop_release": "desktop",
    "desktop": "desktop",
    "dsh_release": "desktop",
    # GitHub release（任务 harness.release 的 compare 名）：带 tag + 官方更新日志。
    "release": "release",
    # npm 版本事件（任务 harness.npm 的 compare 名）：只带 version，作为
    # 「同一版本只出一条事件」的锚点（run._store_one_event 的跨来源闸门）。
    "npm": "npm",
}

# 详情页「打开原始页面」的兜底地址：审计 P1#8 —— app / desktop / release / npm /
# catalog 这类事件的 AI 引文里没有 URL（judge 只给 page_text 的 locator 编页面地址），
# 按钮会整块消失。main 是每条事件自己写死 page_url（collect.py / fingerprint.py /
# dsh_updates.py），这里补的是同一件事：先按事件类别、再按来源退到官方入口页。
_KIND_PAGE_URL = {
    "catalog": config.PRICING_PAGE_URL,
    "model_versions": config.PRICING_PAGE_URL,
    "fingerprint": config.PRICING_PAGE_URL,
    "balance": config.PRICING_PAGE_URL,
    "npm": "https://www.npmjs.com/package/" + config.DSH_NPM_PACKAGE,
    "commits": "https://github.com/" + config.DSH_GITHUB_REPO + "/commits",
    "release": "https://github.com/" + config.DSH_GITHUB_REPO + "/releases",
    "desktop": "https://github.com/" + config.DSH_GITHUB_REPO + "/releases",
}
_SOURCE_PAGE_URL = {
    "docs": "https://api-docs.deepseek.com/",
    "chat": "https://chat.deepseek.com/",
    "platform": "https://platform.deepseek.com/",
    "harness": "https://www.deepseek.com/harness/",
    "app": config.APP_IOS_URL,
    "fingerprint": config.PRICING_PAGE_URL,
}
# page_url 只接受官方域名：站点把非法 URL 当成整条事件拒收（ingest.js:196-198），
# 而 AI 引文里可能夹带站外链接，所以出口按「抓取白名单 + 页面站」再校验一次。
def _catalog_page_hosts() -> tuple[str, ...]:
    """清单注入的抓取域名也要被认成官方页面域名。

    只改清单（例如 docs.pages.extra_hosts）时，任务级 allowed_hosts 会变，
    但 config.DOCS_HOSTS 等静态常量不变；这里把清单结果一并并进来。
    """
    hosts: list[str] = []
    for task_id in ("docs.pages", "app.versions", "harness.desktop"):
        hosts.extend(config.task(task_id).get("allowed_hosts") or ())
    return tuple(dict.fromkeys(hosts))


_OFFICIAL_PAGE_HOSTS = frozenset(
    config.DOCS_HOSTS + config.FRONTEND_HOSTS + config.APP_ALLOWED_HOSTS
    + config.DSH_ALLOWED_HOSTS + ("github.com", "www.npmjs.com")
    + _catalog_page_hosts())
# AI 引文里链接后面常直接粘中文标点或说明（「…/pricing/，第 12 行」）：
# 先按 URL 合法字符集截断，再去掉末尾的 ASCII 标点。
_URL_CHARS_RE = re.compile(r"[^A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]")
_URL_END_CHARS = ".,;:!?)]}'\""

Post = Callable[[str, dict[str, str], bytes], tuple]


class PublishPayloadError(ValueError):
    """事件内容不满足站点 ingest 契约；这种错误重试也不会成功。"""


# ---------------------------------------------------------------- 组包


def _published_signal_count(event: dict[str, Any], change_groups: list[dict[str, Any]]) -> int:
    """站点详情页「变化处」的数字。

    旧链路推的是本轮信号条数（n_signals）。新链路的变化组会被截到 48 组，
    组数不能反推信号数，所以优先用事件行上记的原始条数；老事件没有这一列
    （或为 0）时回退到变化组数，至少保持「至少 1」的原语义。
    """
    try:
        recorded = int(event.get("signal_count") or 0)
    except (TypeError, ValueError):
        recorded = 0
    return recorded if recorded > 0 else max(1, len(change_groups))


def build_payload(event: dict[str, Any], analysis: dict[str, Any], *,
                  changes: list[dict[str, Any]] | None = None,
                  signals: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """把库里的事件 + AI 终审结果转成 ingest.js 认识的 snake_case 事件。

    只使用 `normalizeEventDetailed()` 真正读取的顶层字段；不在顶层造新字段名。
    `created_at` 是事件行里的 ISO 时间，这里转成 ingest 需要的 epoch `changed_ts`。

    `changes` 是采集侧按信号重建的技术变化组（含逐行 diff）；没有时退回 AI 证据
    生成的变化摘要，保证老事件和单元测试仍可用。

    `signals` 是采集侧的技术信号；不传时从事件行的 structured_json 里取
    （`build_structured` 写入的 technical_signals），转成证据行放在 AI 引文前面。
    """
    if not isinstance(event, dict):
        raise PublishPayloadError("event 必须是字典")
    if not isinstance(analysis, dict):
        raise PublishPayloadError("analysis 必须是字典")

    event_id = _text(event.get("id")).strip()
    if not event_id:
        raise PublishPayloadError("事件缺少 id")
    if len(event_id) > 220:
        raise PublishPayloadError("事件 id 超过服务端 220 字符上限")

    source = _text(event.get("source")).strip()
    if source not in config.SOURCE_ORDER:
        raise PublishPayloadError(f"未知来源 {source!r}，只允许 {config.SOURCE_ORDER}")
    # 原始 kind 是任务的 compare 名（page / asset / app / desktop / release / npm /
    # commits / catalog / fingerprint …）；站点 kind 由它映射，page_url 兜底也要用它。
    compare_kind = _text(event.get("kind")).strip() or "page"
    kind = site_kind(compare_kind)
    if len(kind) > 60:
        logger.warning("事件 %s 的 kind 超过服务端 60 字符上限，已截断", event_id)
        kind = kind[:60]

    level = _final_level(event, analysis)
    # D1 / D5：对外文案只取 AI 终审结果，不取事件行里可能仍是规则直出的 title / summary。
    points = _summary_points(analysis)
    tldr_points = [_clip(point, 300) for point in points]
    title = tldr_points[0]
    summary = _clip("；".join(points), 4000)
    # 判读模板改版（省流 + 结论 + 影响 + 逐项分析 + 证据）：结论一句话、影响逐条。
    # 老事件没有这两个字段就不写，站点也不会渲染空块。
    conclusion = _clip(_text(analysis.get("conclusion")).strip(), 2000)
    impacts = [_clip(item, 300) for item in _text_list(analysis.get("impacts"))][:MAX_IMPACTS]
    impact = _clip(_text(analysis.get("impact")).strip(), 2000)
    if not impact and impacts:
        # 顶层 impact 还供 RSS / 列表摘要读：新模板只给逐条 impacts 时拼成一句，
        # 别让「影响」整段从 RSS 里消失。
        impact = _clip("；".join(impacts), 2000)
    advice = _clip(_text(analysis.get("advice")).strip(), 2000)

    sections = [
        {"title": _clip(title, 200), "paragraphs": _split_paragraphs(text)}
        for title, text in normalize.analysis_sections(analysis)
    ]
    evidence_items = normalize.evidence_items(analysis)
    # 技术证据（前端版本 / 接口 / 资源 / 文案）排在 AI 引文前面：先给硬事实，
    # 再看 AI 的解读；两类合计不超过站点的 MAX_EVIDENCE。
    structured = dict(_event_structured(event))
    technical = _technical_evidence(analysis, structured, signals)
    tech_signals = structured.pop("technical_signals", None)
    evidence = (technical + [_format_evidence(item) for item in evidence_items])[:MAX_EVIDENCE]
    if len(technical) + len(evidence_items) > MAX_EVIDENCE:
        logger.warning(
            "事件 %s 有 %d 条证据（技术 %d + AI %d），站点最多展示 %d 条；"
            "其余仍保留在变化明细与本地判读记录中",
            event_id, len(technical) + len(evidence_items), len(technical),
            len(evidence_items), MAX_EVIDENCE,
        )
    if isinstance(changes, list) and changes:
        # 事件行的 level 可能是判读前的占位：变化组必须跟最终级别一致，不能保留旧级别。
        change_groups = [
            {**group, "level": level, "noise": level == levels.LEVEL_NOISE}
            for group in changes if isinstance(group, dict)
        ]
    else:
        change_groups = _changes_detail(evidence_items, level, event_id=event_id)

    now = int(time.time())
    changed_ts = _parse_created_at(event.get("created_at"))
    if changed_ts < MIN_CHANGED_TS or changed_ts > now + 300:
        raise PublishPayloadError(f"created_at 对应的时间戳 {changed_ts} 超出服务端允许范围")

    analysis_block: dict[str, Any] = {
        "tldr_points": tldr_points,
        "sections": sections,
        "action": _clip(advice, 800),
    }
    # 结论 / 影响是判读模板的新字段（站点详情页的「结论」「影响」两块直接读它们）。
    # 老事件没有就不写：站点按字段是否存在决定渲不渲染，空数组会渲染成空列表。
    if conclusion:
        analysis_block["conclusion"] = conclusion
    if impacts:
        analysis_block["impacts"] = impacts
    payload_block = {
        # 新流水线的事件已经过规则 + AI 终审：明确标 ok，站点不再按旧链路的
        # 标题子串规则改写展示级别（第 13 条）。站点只认白名单值。
        "quality": "ok",
        "analysis": analysis_block,
        "what_changed": summary,
        # 详情页「依据」分组的兜底数据；权威变化明细在顶层 changes_detail。
        "changes": _payload_changes(change_groups),
    }
    # D31 / D32：App 平台/版本、DSH 桌面下载链接由 run.py 从 compare 信号整理后
    # 写进事件行的 structured_json；这里只补站点详情页要读的字段，不覆盖 AI 正文
    # （analysis / what_changed / changes / quality 已存在时 setdefault 不生效）。
    for key, value in structured.items():
        payload_block.setdefault(key, value)
    # 详情页「元数据对照」：技术信号 -> 版本 / 资源 / 体积 / 哈希 / 接口 / 计数行。
    # 原始信号在判读后就被删了，所以优先用事件里存下的 technical_signals；
    # 它计入 payload 体积（_fit_payload_block 仍照常裁 changes / what_changed）。
    meta_rows = build_meta(signals if isinstance(signals, list) else tech_signals)
    if meta_rows:
        payload_block["meta"] = meta_rows
    payload_block = _fit_payload_block(payload_block, event_id)

    return {
        "id": event_id,
        "slug": _slug(event_id),
        "source": source,
        "kind": kind,
        "level": level,
        "level_label": levels.LEVEL_LABEL[level],
        "title": title,
        "summary": summary,
        "impact": impact,
        "action": advice,
        "signal_count": _published_signal_count(event, change_groups),
        "changed_ts": changed_ts,
        "detected_ts": now,
        # 详情页至少要能点进来源页：AI 引文 → 技术信号 → 变化明细 → 结构化字段
        # → 官方入口页（见 _page_url；非 page_text 事件靠后面几级才有地址）。
        "page_url": _page_url(
            evidence=evidence_items, tech_signals=tech_signals,
            changes=change_groups, structured=structured,
            kind=compare_kind, source=source),
        "archive_url": "",
        "evidence": evidence,
        "changes_detail": change_groups,
        "payload": payload_block,
        # 结论 / 影响也要能搜到：用户常按「影响」里的说法回查事件。
        "search_text": _search_text(
            source, title, summary, impact, advice, sections, evidence_items,
            extra=technical + ([conclusion] if conclusion else []) + impacts),
    }


def _event_body(payload: dict) -> bytes:
    def encode() -> bytes:
        return json.dumps({"events": [payload]}, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")

    body = encode()
    excess = len(body) - MAX_INGEST_BYTES
    if excess <= 0:
        return body
    groups = payload["changes_detail"]
    block = payload["payload"]
    directory = block.get("changes")
    for index in reversed(range(len(groups))):
        group = groups[index]
        if not group.get("diff"):
            continue
        diff_bytes = len(group["diff"].encode("utf-8"))
        excess -= len(json.dumps(group["diff"], ensure_ascii=False).encode("utf-8")) - 2
        group["diff"] = ""
        omitted = ("原始对比约 " + _size_text(diff_bytes)
                   + "，超过站点单条事件 4 MB 上限，本次已省略；变化要点与依据仍按原文保留。")
        existing = str(group.get("note") or "").strip()
        group["note"] = _clip(omitted + ("；" + existing if existing else ""),
                              MAX_CHANGE_NOTE_CHARS)
        if directory:
            directory[index].update(has_diff=False, diff_bytes=0, note=group["note"])
            # 省略说明可能让目录超出字符上限。去掉重复目录后立刻重算，避免多删原文。
            _fit_payload_block(block, payload["id"])
            directory = block.get("changes")
            if not directory:
                excess = 0
        if excess <= 0:
            body = encode()
            excess = len(body) - MAX_INGEST_BYTES
            if excess <= 0:
                return body
    raise PublishPayloadError("仅变化摘要已超过站点接收上限")


def _size_text(size: int) -> str:
    if size >= 1024 * 1024:
        divisor, unit = 1024 * 1024, " MB"
    else:
        divisor, unit = 1024, " KB"
        size = max(size, 0)
    return ("%.1f" % (size / divisor)).rstrip("0").rstrip(".") + unit


def _event_structured(event: dict[str, Any]) -> dict[str, Any]:
    """读取事件行里的 structured_json；缺失 / 不是 JSON 对象时返回空字典。"""
    return jsonio.parse_json_object(event.get("structured_json"), {})


# ---------------------------------------------------------------- 结构化字段

# 站点对 App 平台的展示文案（render-event.js 按 payload.platform 小写值判断）。
APP_PLATFORM_LABEL = {"ios": "iOS", "android": "Android"}
APP_PLATFORM_URL = {"ios": config.APP_IOS_URL, "android": config.APP_TENCENT_URL}
# compare 的 sources 项是 "platform/channel"（如 "android/tencent"）；站点 sources 行
# 要显示「哪个商店、什么版本、点进哪里」，这里映射成用户看得懂的文案和官方地址。
APP_CHANNEL_LABEL = {
    "app-store": "App Store",
    "tencent": "腾讯应用宝",
    "xiaomi": "小米应用商店",
    "official-apk": "官方安装包",
}
APP_CHANNEL_URL = {
    "app-store": config.APP_IOS_URL,
    "tencent": config.APP_TENCENT_URL,
    "xiaomi": config.APP_XIAOMI_URL,
    "official-apk": config.APP_APK_URL,
}


def _app_channel_catalog() -> dict[str, dict[str, str]]:
    """清单里各渠道的展示名与官方地址（monitoring/catalog.json）。

    批次二起站点上的商店名 / 链接由清单决定：改清单里的 label / url 就同时改了
    抓取地址和事件展示。上面两张内置表只兜底历史事件里已经不在清单中的渠道
    （例如已暂停的腾讯应用宝），否则老事件会显示成一串英文短名。
    """
    out: dict[str, dict[str, str]] = {}
    try:
        task = config.task("app.versions")
    except KeyError:
        return out
    for item in task.get("channels") or ():
        if not isinstance(item, dict):
            continue
        name = _text(item.get("channel")).strip()
        if name:
            out[name] = {"label": _text(item.get("label")).strip(),
                         "url": _text(item.get("url")).strip()}
    return out


def _app_channel_label(catalog: dict[str, dict[str, str]], name: str) -> str:
    return (catalog.get(name) or {}).get("label") or APP_CHANNEL_LABEL.get(name, name)


def _app_channel_url(catalog: dict[str, dict[str, str]], name: str) -> str:
    return (catalog.get(name) or {}).get("url") or APP_CHANNEL_URL.get(name, "")


def build_structured(signals: list[dict[str, Any]], *, kind: str) -> dict[str, Any]:
    """把 compare 信号整理成站点详情页读取的结构化字段（口径 D31 / D32）。

    纯函数：不读库、不发网络请求，同样的输入永远得到同样的输出。

    站点契约（只读参考 watchcloud/src/render-event.js）：
        - DSH 发版：payload.version / desktop_channels / desktop_files /
          desktop_release_dates / release_note；
        - 手机 App：payload.platform / version / sources / notes；
        - GitHub release：payload.tag / release_note（站点按 release_note.blocks
          渲染「更新日志」，见 render-event.js 的 renderDshReleaseNotes）。

    kind 传信号 kind（app_version / desktop_release / release）；也兼容任务的
    compare 名（app / desktop / release）和站点 kind（app_release / dsh_release），
    run.py 直接传 task["compare"] 也能用。其它 kind 不造站点结构，只带技术信号。

    technical_signals 不是站点字段：它是技术证据行的原料（前端版本 / 接口 /
    资源 / 文案），随事件一起入库，发布时由 build_payload 取出来转成人话。
    """
    items = signals if isinstance(signals, list) else []
    group = STRUCTURED_KINDS.get(_text(kind).strip())
    if group == "app":
        structured = _app_structured(items)
    elif group == "desktop":
        structured = _desktop_structured(items)
    elif group == "release":
        structured = _release_structured(items)
    elif group == "npm":
        structured = _npm_structured(items)
    else:
        structured = {}
    technical = _technical_signals(items)
    if technical:
        structured["technical_signals"] = technical
    return structured


def _app_structured(signals: list[dict[str, Any]]) -> dict[str, Any]:
    """D31：App 事件带 platform / version / sources / notes。

    D31 要求 iOS 与 Android 分开记录，正常一个事件只有一个平台，输出站点
    直接能渲染的单平台形状；万一两个平台挤进同一事件，退化成 platforms
    列表（每项自成一组），不能把 Android 的版本伪装成 iOS。
    """
    groups: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    # 商店发布日期（D31「按各官方渠道的最早日期记录」）：站点详情页读 payload.released_at。
    days: list[str] = []
    for signal in signals:
        if not isinstance(signal, dict) or signal.get("kind") != "app_version":
            continue
        platform = _text(signal.get("platform")).strip().lower()
        if not platform:
            continue
        version = _text(signal.get("version")).strip()
        group = groups.setdefault(platform, {"version": "", "sources": []})
        if not group["version"]:
            group["version"] = version
        for row in _app_sources(signal, platform=platform, version=version):
            if row not in group["sources"]:
                group["sources"].append(row)
        for note in _text_list(signal.get("notes")):
            if note not in notes:
                notes.append(note)
        day = _text(signal.get("released_at")).strip()
        if day:
            days.append(day)
    if not groups:
        return {}
    notes = [_clip(note, MAX_STRUCTURED_NOTE_CHARS) for note in notes[:MAX_STRUCTURED_NOTES]]
    released_at = min(days) if days else ""
    if len(groups) == 1:
        platform, group = next(iter(groups.items()))
        result = {
            "platform": platform,
            "version": group["version"],
            "sources": group["sources"],
            "notes": notes,
        }
        if released_at:
            result["released_at"] = released_at
        return result
    result = {
        "platforms": [
            {"platform": platform, "version": group["version"],
             "sources": group["sources"]}
            for platform, group in groups.items()
        ],
        "notes": notes,
    }
    if released_at:
        result["released_at"] = released_at
    return result


def _link_url(url: str) -> str:
    return url if len(url) <= 800 else ""


def _app_sources(signal: dict[str, Any], *, platform: str,
                 version: str) -> list[dict[str, str]]:
    """单个 App 信号 -> 站点 sources 行（只保留站点真正读取的 label / version / url）。"""
    rows: list[dict[str, str]] = []
    catalog = _app_channel_catalog()
    raw = signal.get("sources")
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            channel = _text(item.get("channel")).strip()
            label = (_text(item.get("label")).strip()
                     or _app_channel_label(catalog, channel))
            rows.append({
                "label": _clip(label, 200),
                "version": _clip(_text(item.get("version")).strip() or version, 100),
                "url": _link_url(_text(item.get("url")).strip()
                                 or _app_channel_url(catalog, channel)),
            })
        elif isinstance(item, str) and item.strip():
            channel = _app_channel(item)
            rows.append({
                "label": _clip(_app_channel_label(catalog, channel), 200),
                "version": _clip(version, 100),
                "url": _link_url(_app_channel_url(catalog, channel)),
            })
    if not rows:
        # 采集侧还没带 sources 时，至少给出平台名、版本和商店地址，站点不会渲染成「未知来源」。
        rows.append({
            "label": _clip(_text(signal.get("label") or signal.get("channel")).strip()
                           or APP_PLATFORM_LABEL.get(platform, platform), 200),
            "version": _clip(version, 100),
            "url": _link_url(_text(signal.get("url")).strip()
                             or APP_PLATFORM_URL.get(platform, "")),
        })
    rows = [row for row in rows if row["label"] or row["version"] or row["url"]]
    return rows[:MAX_STRUCTURED_SOURCES]


def _app_channel(item: str) -> str:
    """compare 的 sources 项是 "platform/channel"；也接受直接给渠道名（没有斜杠）。"""
    _, _, channel = item.strip().partition("/")
    return channel.strip() or item.strip()


def _desktop_structured(signals: list[dict[str, Any]]) -> dict[str, Any]:
    """D32：DSH 桌面客户端事件带版本、通道、官方下载链接和发布时间。"""
    version = ""
    channels: list[str] = []
    files: dict[str, dict[str, str]] = {}
    dates: dict[str, str] = {}
    release_note: dict[str, Any] = {}
    for signal in signals:
        if not isinstance(signal, dict) or signal.get("kind") != "desktop_release":
            continue
        platform = _text(signal.get("platform")).strip()
        channel = _desktop_channel(signal, platform=platform)
        if not channel:
            continue
        if not version:
            version = _text(signal.get("version")).strip()
        if channel not in channels:
            channels.append(channel)
        if channel not in files:
            files[channel] = {
                "url": _link_url(_text(signal.get("download_url")).strip()),
                "version": _clip(_text(signal.get("version")).strip(), 100),
            }
        if channel not in dates:
            day = _first_text(signal, "release_date", "released_at", "desktop_release_date")
            if day:
                dates[channel] = _clip(day, 80)
        if not release_note:
            release_note = _release_note(signal.get("release_note"))
    if not channels:
        return {}
    return {
        "version": _clip(version, 100),
        "desktop_channels": channels[:MAX_STRUCTURED_CHANNELS],
        "desktop_files": files,
        "desktop_release_dates": dates,
        "release_note": release_note,
    }


def _desktop_channel(signal: dict[str, Any], *, platform: str) -> str:
    """信号 -> 站点通道名：Windows 用 stable，Mac 用 mac-arm64:stable。

    优先取显式 channel 字段；没有就从 compare 的 detail（形如
    win-x64/stable 版本 1.0 → 1.1）里取。都取不到时退回平台名：
    标签难看一点没关系，不能把官方下载链接丢掉（D32）。
    """
    channel = _text(signal.get("channel")).strip()
    if not channel:
        match = re.match(r"^([^/\s]+)/([^\s]+)", _text(signal.get("detail")).strip())
        if match and (not platform or match.group(1) == platform):
            channel = match.group(2)
            platform = platform or match.group(1)
    if not channel:
        channel = platform
    if not channel:
        return ""
    # 站点按「mac-arm64: 前缀 = Mac，否则 Windows」显示通道名，和旧链路一致。
    if platform == "mac-arm64" and ":" not in channel:
        return "mac-arm64:" + channel
    return channel


def _npm_structured(signals: list[dict[str, Any]]) -> dict[str, Any]:
    """npm 发版事件带 version：跨来源同版本去重（run._store_one_event）的锚点。

    npm 没有 GitHub 那样的 tag；dist-tag 变化 / 单版本新增的信号会带 version。
    多版本汇总信号没有单一版本号，不造结构——宁可不去重，也不能拿第一个版本
    冒充整条事件（会把别的版本一起吞掉）。
    """
    for signal in signals:
        if not isinstance(signal, dict) or signal.get("kind") != "release":
            continue
        version = _text(signal.get("version")).strip()
        if version:
            return {"version": _clip(version, 100)}
    return {}


def _release_structured(signals: list[dict[str, Any]]) -> dict[str, Any]:
    """D1：GitHub release 事件带 tag 与官方更新日志。

    站点对 kind=dsh_release 的事件直接照搬 payload.release_note.blocks
    （render-event.js 的 renderDshReleaseNotes）；tag 不进页面，但它是
    「官方后补说明时回填同一条事件」的锚点（run._store_one_event），所以即使
    body 还没写也要落进 structured_json，release_note 只在真有内容时出现。
    """
    tag = ""
    blocks: list[dict[str, Any]] = []
    total = 0
    for signal in signals:
        if not isinstance(signal, dict) or signal.get("kind") != "release":
            continue
        if not tag:
            tag = _clip(_text(signal.get("tag")).strip(), 100)
        for block in _release_note(signal.get("release_note")).get("blocks") or []:
            # 同一轮可能带多个 tag：说明不丢，重复块只留一份（站点只认 type/text）。
            if block in blocks:
                continue
            # 单条日志的字数上限要跨信号一起算，否则多 tag 一轮会把 payload 顶穿。
            if total + len(block["text"]) > MAX_RELEASE_NOTE_TOTAL_CHARS:
                break
            total += len(block["text"])
            blocks.append(block)
    if not tag:
        # 没有 tag 就没有回填锚点，也没法在页面上说清是哪个版本：不造结构。
        return {}
    structured: dict[str, Any] = {"tag": tag}
    if blocks:
        structured["release_note"] = {"blocks": blocks[:MAX_RELEASE_NOTE_BLOCKS]}
    return structured


def _release_note(value: object) -> dict[str, Any]:
    """站点只认 {blocks: [{type, text}]}；信号里没有更新日志时返回空对象。"""
    if not isinstance(value, dict):
        return {}
    blocks: list[dict[str, str]] = []
    total = 0
    raw = value.get("blocks")
    for block in raw if isinstance(raw, list) else []:
        if not isinstance(block, dict):
            continue
        text = _text(block.get("text")).strip()
        if not text:
            continue
        text = _clip(text, MAX_RELEASE_NOTE_CHARS)
        if total + len(text) > MAX_RELEASE_NOTE_TOTAL_CHARS:
            # 再往后整条 payload 会顶穿 60,000 上限（发布端只能整条拒发）。
            break
        total += len(text)
        blocks.append({"type": _text(block.get("type")).strip() or "paragraph", "text": text,})
    return {"blocks": blocks[:MAX_RELEASE_NOTE_BLOCKS]} if blocks else {}


def _first_text(source: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = _text(source.get(key)).strip()
        if value:
            return value
    return ""


def _final_level(event: dict[str, Any], analysis: dict[str, Any]) -> int:
    """最终级别优先取 AI 终审（analysis.level），缺失时才回退事件行。"""
    level = levels.resolve_level(analysis, event)
    if level is None:
        raise PublishPayloadError("事件缺少合法的 level")
    return level


def _summary_points(analysis: dict[str, Any]) -> list[str]:
    points = _text_list(analysis.get("summary_points"))
    if not points:
        # 没有 AI 省流就不许发布；绝不拿规则文案或默认句顶上（D5 / D0-2）。
        raise PublishPayloadError("analysis.summary_points 为空，没有可发布的 AI 省流内容")
    return points


def _split_paragraphs(text: str) -> list[str]:
    """把一节正文切成段落：模型给了空行就按空行，没给就按句号切 2~4 段。

    站点按段落渲染，一整坨文字在页面上很难读。模型是否遵守「用空行分段」
    不稳定，所以这里兜一层，不依赖它自觉。
    """
    parts = normalize.paragraphs(text)
    if len(parts) > 1:
        return parts
    sentences = [item for item in re.split(r"(?<=[。！？])", text) if item.strip()]
    if len(sentences) <= 2:
        return [text.strip()]
    groups = min(4, max(2, len(sentences) // 3))
    size = (len(sentences) + groups - 1) // groups
    return ["".join(sentences[start:start + size]).strip()
            for start in range(0, len(sentences), size)]


def _format_evidence(item: dict[str, str]) -> str:
    parts: list[str] = []
    if item["claim"]:
        parts.append(item["claim"])
    if item["quote"]:
        parts.append("原文：" + item["quote"])
    if item["locator"]:
        parts.append("位置：" + item["locator"])
    return _clip(" ｜ ".join(parts), MAX_EVIDENCE_CHARS)


# ---------------------------------------------------------------- 技术证据


def _technical_signals(signals: object) -> list[dict[str, Any]]:
    """从比对信号里挑出要当证据展示的技术信号（字段裁剪 + 条数上限）。

    存进事件行的 structured_json：判读完成后原始信号会被删掉，发布端只剩这份。
    只留证据行真正用到的字段，不把整包信号（含大段原文）塞进事件行。
    """
    if not isinstance(signals, list):
        return []
    out: list[dict[str, Any]] = []
    for signal in signals:
        if not isinstance(signal, dict):
            continue
        if _text(signal.get("kind")).strip() not in _TECH_SIGNAL_KINDS:
            continue
        item: dict[str, Any] = {}
        for key in _TECH_SIGNAL_FIELDS:
            value = signal.get(key)
            if isinstance(value, str):
                if value.strip():
                    item[key] = _clip(value, _MAX_TECH_ITEM_CHARS)
            elif isinstance(value, int) and not isinstance(value, bool):
                item[key] = value
            elif isinstance(value, bool):
                # 纯重建标记只有 true 有意义：false 不写进事件行，省字节也少歧义。
                if value:
                    item[key] = value
            elif isinstance(value, list):
                items = [_clip(entry, _MAX_TECH_ITEM_CHARS) for entry in value
                         if isinstance(entry, str) and entry.strip()]
                if items:
                    item[key] = items[:_MAX_TECH_ITEMS]
        if item.get("kind"):
            out.append(item)
        if len(out) >= _MAX_TECH_SIGNALS:
            break
    return _merge_page_html(out)


def _merge_page_html(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """多条 page_html 信号合成一条（证据行只展示一个哈希，但要说清变了几个页面）。

    文档站整站重建时一次会有几十条 page_html：原样入库既撑大事件行，又会把
    _MAX_TECH_SIGNALS 的预算吃光，脚本 / 样式这些更具体的事实反而进不了证据区。
    合成后只留首个页面的哈希和页面总数（pages 字段）。
    """
    merged: dict[str, Any] | None = None
    pages: list[str] = []
    rest: list[dict[str, Any]] = []
    before = 0
    for item in items:
        if item.get("kind") != "page_html":
            rest.append(item)
            if merged is None:
                before += 1
            continue
        page = _text(item.get("page")).strip()
        if page and page not in pages:
            pages.append(page)
        if merged is None:
            merged = dict(item)
            continue
        # 首个信号的哈希可能为空（只有 refs_only / parse_failed）：拿后面的补上。
        for key in ("html_sha", "before_html_sha"):
            if not merged.get(key) and item.get(key):
                merged[key] = item[key]
    if merged is None:
        return items
    merged["pages"] = len(pages) or 1
    return rest[:before] + [merged] + rest[before:]


def _technical_evidence(analysis: dict[str, Any], structured: dict[str, Any],
                        signals: object) -> list[str]:
    """技术信号 -> 人话证据行（放在 evidence 最前面，AI 引文排在后面）。

    signals 为 None 时从 structured["technical_signals"] 取：那是事件入库时
    build_structured 写进 structured_json 的裁剪结果（发布时已经拿不到原始信号）。
    analysis 里 AI 已经逐字引用过的行不再重复，避免证据区同一句话出现两遍。
    """
    raw = signals
    if not isinstance(raw, list):
        block = structured if isinstance(structured, dict) else {}
        raw = block.get("technical_signals")
    if not isinstance(raw, list):
        return []
    quoted = _quoted_text(analysis)
    lines: list[str] = []
    for line in _technical_lines(raw):
        # 站点单条证据上限 1000 字符（ingest.js），超了会被服务端截断。
        line = _clip(line, MAX_EVIDENCE_CHARS)
        if not line or line in lines:
            continue
        if quoted and line in quoted:
            continue
        lines.append(line)
    return lines



# ---------------------------------------------------------------- 变化事实

# compare 产出的「变化事实」只有一种 kind：一个文件变了。字段固定为
# action（change/add/remove/rename）、page、path、added、removed、
# before_sha / after_sha、before_size / after_size、rebuild。
# 判断类的事（算不算变化、什么级别、该不该报）由模型看原始 diff 决定，
# 发布端只负责把这些事实摆到技术证据栏里，不做任何解读。
_FACT_KIND = "file_change"
# 单条事件最多逐文件列几行：站点单事件证据上限 20 条，逐文件行占满了，
# AI 的引文就会被挤出去。超出的用一句「另有 N 个文件」兜住总数，不丢规模。
_MAX_FACT_LINES = 10
# 元数据对照表里逐文件哈希最多几行（表本身上限 12 行）。
_MAX_META_FACT_ROWS = 4


def _fact_items(signals: list) -> list[dict[str, Any]]:
    """从信号列表里挑出变化事实（新链路唯一的证据来源）。

    连文件标识都没有的条目直接丢掉：这种半截事实只会让证据栏多一句
    「变化文件：1 个」却说不清是哪个文件，不如不写。
    """
    out: list[dict[str, Any]] = []
    for item in signals or ():
        if not isinstance(item, dict):
            continue
        if _text(item.get("kind")).strip() != _FACT_KIND:
            continue
        if not any(_text(item.get(key)).strip()
                   for key in ("path", "detail", "asset")):
            continue
        out.append(item)
    return out


def _fact_lines(signals: list) -> list[str]:
    """变化事实 -> 证据行：先给总规模，再逐文件给行数 / 哈希，纯重建单独汇总。

    这是 2026-12-10 之后技术证据栏的唯一来源。旧信号那套「接口变化 / 文案增删 /
    语言包改值」不再产出——那些是把变化翻译成人话的中间层，按新口径由模型自己
    看 diff 得出；发布端只陈述事实，不下结论。
    """
    items = _fact_items(signals)
    if not items:
        return []
    lines: list[str] = []
    changed = [item for item in items if not item.get("rebuild")]
    rebuilt = [item for item in items if item.get("rebuild")]
    added = sum(_count(item.get("added"), 0) for item in changed)
    removed = sum(_count(item.get("removed"), 0) for item in changed)
    head = "变化文件：" + str(len(items)) + " 个"
    if added or removed:
        head += "（新增 " + format(added, ",") + " 行、删除 " + format(removed, ",") + " 行）"
    lines.append(head)
    if rebuilt:
        lines.append(f"纯重建：{len(rebuilt)} 个文件内容逐字节相同，只有文件名里的哈希变了")
    shown = 0
    for item in items:
        if shown >= _MAX_FACT_LINES:
            break
        line = _fact_line(item)
        if line and line not in lines:
            lines.append(line)
            shown += 1
    if len(items) > shown:
        lines.append("另有 " + str(len(items) - shown) + " 个文件变化，逐处见 full.diff")
    return lines


def _fact_line(item: dict[str, Any]) -> str:
    """单个事实 -> 一行：路径 + 行数 + 前后哈希。拿不到路径时退回 detail。"""
    name = _clip(_text(item.get("path")).strip() or _text(item.get("detail")).strip(), 200)
    if not name:
        return ""
    # 页面外壳事实的 path 是固定的 page.html：换成页面地址，否则一行里看不出是哪一页。
    page = _text(item.get("page")).strip()
    if name == "page.html" and page:
        name = "页面外壳 " + page
    action = _text(item.get("action")).strip() or "change"
    added = _count(item.get("added"), 0)
    removed = _count(item.get("removed"), 0)
    before = _short_hash(item.get("before_sha"))
    after = _short_hash(item.get("after_sha"))
    if action == "add":
        text = "新增文件 " + name
        return text + ("：" + _fact_line_delta(added, removed) if added or removed else "")
    if action == "remove":
        text = "移除文件 " + name
        return text + ("：" + _fact_line_delta(added, removed) if added or removed else "")
    if action == "rename":
        if item.get("rebuild"):
            return "改名 " + name + "（内容逐字节相同）"
        return "改名 " + name + ("：" + _fact_line_delta(added, removed)
                                 if added or removed else "")
    parts: list[str] = []
    delta = _fact_line_delta(added, removed)
    if delta:
        parts.append(delta)
    else:
        # 采集侧给的是「前后各多少行 / 多少字节」这种事实（不给 +/- 行数，
        # 那是 diff 统计，模型读 full.diff 更快）：有就照实写出来。
        before_lines = _count(item.get("before_lines"), 0)
        after_lines = _count(item.get("after_lines"), 0)
        before_size = _count(item.get("before_size"), 0)
        after_size = _count(item.get("after_size"), 0)
        if before_lines or after_lines:
            if before_lines == after_lines == 1 and (before_size or after_size):
                # 压缩成单行的 JS / CSS：行数 1 → 1 没有信息量，改报体积。
                parts.append("体积 " + format(before_size, ",") + " → "
                             + format(after_size, ",") + " 字节")
            else:
                parts.append("行数 " + format(before_lines, ",") + " → " + format(after_lines, ","))
        elif before_size or after_size:
            parts.append("体积 " + format(before_size, ",") + " → "
                         + format(after_size, ",") + " 字节")
    if before and after and before != after:
        parts.append("哈希 " + before + " → " + after)
    elif after:
        parts.append("哈希 " + after)
    if not parts:
        # 行数和哈希都拿不到（例如二进制文件）：至少说清是哪个文件变了。
        parts.append(_clip(_text(item.get("detail")).strip(), 200) or "内容变化")
    return name + "：" + "，".join(parts)


def _fact_line_delta(added: int, removed: int) -> str:
    """「+12 / -3 行」；只有一侧有数时只写那一侧，两侧都没有返回空串。"""
    if not added and not removed:
        return ""
    if added and removed:
        return "+" + format(added, ",") + " / -" + format(removed, ",") + " 行"
    if added:
        return "+" + format(added, ",") + " 行"
    return "-" + format(removed, ",") + " 行"


def _technical_lines(signals: list) -> list[str]:
    """按「版本 → 资源文件名 → 页面哈希 → 接口 → 文案」生成证据行。

    资源行写「旧文件名 → 新文件名」：重建时同一个文件只是换了哈希名，只报「新增 3 个、
    移除 3 个」看不出到底换了哪几个（D0-2）。同类资源合并成一行，配不上对的单独标
    新增 / 移除 / 改名。页面 HTML 哈希只在采集侧给到值时才写。
    """
    # 事实行排在最前面：新链路的事件只有事实（没有语义信号），
    # 历史事件只有旧信号（没有事实），两条路互不干扰。
    fact_lines = _fact_lines(signals)
    versions: list[str] = []
    apis: list[str] = []
    hash_line = ""
    page_total = 0
    pages: list[str] = []
    assets: dict[str, dict[str, list[tuple[str, str]]]] = {}
    renames: dict[str, list[str]] = {}
    flags: list[str] = []
    instruments: list[str] = []
    visible = [0, 0]
    css = [0, 0]
    page_attrs: list[str] = []
    content: list[str] = []
    i18n: dict[str, list[int]] = {}
    i18n_changed: dict[str, int] = {}
    # 语言包逐条明细（key＝值 / 旧 → 新）。只有计数的话，读者看到「改值 2 条」
    # 却不知道改的是哪句——中文文案改写是最常见的变化，这条必须有出口。
    i18n_detail: dict[str, dict[str, None]] = {}
    for signal in signals:
        if not isinstance(signal, dict):
            continue
        kind = _text(signal.get("kind")).strip()
        if kind == "build_meta":
            line = _build_meta_line(signal)
            if line and line not in versions:
                versions.append(line)
        elif kind == "api_change":
            line = _api_change_line(signal)
            if line and line not in apis:
                apis.append(line)
        elif kind == "page_html":
            page = _text(signal.get("page")).strip()
            if page and page not in pages:
                pages.append(page)
            # 信号入库时多条 page_html 会被合成一条，页面总数在 pages 字段里。
            page_total = max(page_total, _count(signal.get("pages"), len(pages)))
            if not hash_line:
                hash_line = _html_hash_line(signal)
        elif kind == "asset_url":
            url = _text(signal.get("asset")).strip()
            name = _asset_file_name(url)
            action = _text(signal.get("action")).strip()
            if not name:
                continue
            label = _asset_label(signal)
            if action == "rename":
                bucket = renames.setdefault(label, [])
                # 页面路 / 前端包路的改名信号都带 renamed（旧 → 新）清单；
                # 老信号没有清单时退回新文件名 +「（改名）」。
                pairs = _text_list(signal.get("renamed"))
                if pairs:
                    for pair in pairs:
                        if pair not in bucket:
                            bucket.append(pair)
                elif name and name not in bucket:
                    bucket.append(name + "（改名）")
            elif action in ("add", "remove"):
                # 只统计真的新增 / 移除；rename 是「同一个文件换了哈希名」，
                # 既不是新增也不是移除（否则一次重建会报「新增 3 个，移除 0 个」）。
                group = assets.setdefault(label, {"removed": [], "added": []})
                group["removed" if action == "remove" else "added"].append((_asset_key(url), name))
        elif kind == "page_attr":
            detail = _text(signal.get("detail")).strip()
            if detail and detail not in page_attrs:
                page_attrs.append(detail)
        elif kind == "asset_content":
            line = _asset_content_line(signal)
            if line and line not in content:
                content.append(line)
            note = _text(signal.get("technical_note")).strip()
            if note:
                line = "代码变化：" + note
                if line not in content:
                    content.append(_clip(line, MAX_EVIDENCE_CHARS))
        elif kind == "flag_change":
            line = _flag_change_line(signal)
            if line and line not in flags:
                flags.append(line)
        elif kind == "instrument_change":
            line = _instrument_change_line(signal)
            if line and line not in instruments:
                instruments.append(line)
        else:
            pack = _add_visible_change(kind, signal, visible, css, i18n)
            if pack is not None:
                i18n_changed[pack] = i18n_changed.get(pack, 0) + _count(
                    signal.get("changed_count"), len(signal.get("changed") or []))
                detail = i18n_detail.setdefault(pack, {})
                _add_i18n_entries(signal, detail)
    lines = list(versions)
    for label in _ASSET_LABEL_ORDER:
        line = _asset_line(label, assets.get(label), renames.get(label))
        if line:
            lines.append(line)
    # 开关 / 请求头排在具体文件内容（asset_content）之前：先说清「变的是哪个
    # 键名 / 头名」，再说文件体积。
    lines.extend(flags)
    lines.extend(instruments)
    if hash_line:
        # 一条事件可能覆盖多个页面（文档站整站重建）：只写首个页面的哈希，
        # 但说清一共变了几个页面，免得读者以为整站只有一个页面变了。
        page_total = max(page_total, len(pages))
        if page_total > 1:
            hash_line += "（共 " + str(page_total) + " 个页面）"
        lines.append(hash_line)
    lines.extend(content)
    lines.extend(apis)
    lines.extend(page_attrs)
    if visible[0] or visible[1]:
        lines.append("前端包用户可见文案：新增 " + str(visible[0])
                     + " 条、移除 " + str(visible[1]) + " 条")
    if css[0] or css[1]:
        lines.append("前端样式规则：新增 " + str(css[0]) + " 条、移除 " + str(css[1]) + " 条")
    detail_budget = _MAX_I18N_DETAIL_TOTAL
    for pack, (added, removed) in i18n.items():
        changed = i18n_changed.get(pack, 0)
        lines.append(pack + " 语言包：新增 " + str(added) + " 条、移除 "
                     + str(removed) + " 条、改值 " + str(changed) + " 条")
        # 逐条明细排在计数行后面：先给规模，再给「具体改了哪句」。
        # 全局有上限——整条事件的证据最多 20 条，明细占太多会把 AI 引文挤出去。
        for entry in islice(i18n_detail.get(pack) or {}, _MAX_I18N_DETAIL_LINES):
            if detail_budget <= 0:
                break
            lines.append(pack + " 语言包改值：" + _clip(entry, _MAX_I18N_ENTRY_CHARS))
            detail_budget -= 1
    return fact_lines + lines


def _add_i18n_entries(signal: dict, detail: dict[str, None]) -> None:
    """把逐条明细写入同一语言包字典：改值优先，其次新增，最后移除。"""
    for key in ("changed", "added", "removed"):
        values = signal.get(key)
        if not isinstance(values, list):
            continue
        for item in values:
            text = _text(item).strip()
            if text:
                detail[text] = None


def _asset_content_line(signal: dict) -> str:
    """asset_content 信号 -> 「文件内容：a.js（1,644,301 → 1,650,982 字节）」。

    只有哈希时读者只能知道「这个文件变了」；带上体积至少能看出是长胖还是瘦身。
    文件名也换了（改名 + 内容变化）时写成「旧名 → 新名」，改名不降级、不丢。
    """
    name = _asset_file_name(_text(signal.get("asset")))
    if not name:
        return ""
    renamed_from = _asset_file_name(_text(signal.get("renamed_from")))
    if renamed_from and renamed_from != name:
        name = renamed_from + " → " + name
    before = _byte_text(signal.get("before_size"))
    after = _byte_text(signal.get("after_size"))
    if before and after and before != after:
        return "文件内容：" + name + "（" + before + " → " + after + " 字节）"
    if after:
        return "文件内容：" + name + "（" + after + " 字节）"
    return ""


def _byte_text(value: object) -> str:
    """正整数 -> 千分位字符串；布尔 / 负数 / 非整数一律当没有。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return ""
    return format(value, ",")


def _asset_line(label: str, bucket: dict[str, list[tuple[str, str]]] | None,
                renames: list[str] | None) -> str:
    """同类资源合并成一行：「脚本资源：main.b2127178f0.js → main.525bbccb8e.js」。

    配对按「去掉内容哈希后的地址」：同一个文件换哈希名时两边能对上，配上对就是
    「旧 → 新」；配不上的才是真的新增 / 移除（D29 的纯重建语义）。
    """
    added: dict[str, list[str]] = {}
    for key, name in (bucket or {}).get("added", []):
        added.setdefault(key, []).append(name)
    items: list[str] = []
    for key, name in (bucket or {}).get("removed", []):
        names = added.get(key) or []
        if not names:
            items.append(name + "（移除）")
            continue
        new_name = names.pop(0)
        # 文件名没带哈希（同名文件内容变了）：写成「内容变化」，不写 a.js → a.js。
        items.append(name + "（内容变化）" if new_name == name else name + " → " + new_name)
    for names in added.values():
        items.extend(name + "（新增）" for name in names)
    # renames 已经是「旧名 → 新名」（或老信号的「新名（改名）」），原样展示。
    items.extend(renames or [])
    items = list(dict.fromkeys(items))
    if not items:
        return ""
    total = len(items)
    if total > _MAX_ASSET_ITEMS:
        items = items[:_MAX_ASSET_ITEMS] + ["另有 " + str(total - _MAX_ASSET_ITEMS) + " 项"]
    return label + "：" + "；".join(items)


def _flag_change_line(signal: dict) -> str:
    """flag_change 信号 -> 「远程开关：minor_mode_gate → minor_mode_gate_v2」。

    改名 / 新增 / 移除三清单分开拼：改名直接给「旧 → 新」；新增 / 移除先给
    总数再给前几项。批量降级（清单为空、只有 detail）时原样返回 detail。
    """
    renamed = _text_list(signal.get("renamed"))
    added = _text_list(signal.get("added"))
    removed = _text_list(signal.get("removed"))
    if not renamed and not added and not removed:
        return _text(signal.get("detail")).strip()
    parts: list[str] = []
    if renamed:
        total = _count(signal.get("renamed_count"), len(renamed))
        shown = renamed[:_MAX_ASSET_ITEMS]
        text = "、".join(shown)
        if total > len(shown):
            text += " 等 " + str(total) + " 项"
        parts.append(text)
    if added:
        parts.append(_counted_list_text(
            added, "新增", _count(signal.get("added_count"), len(added))))
    if removed:
        parts.append(_counted_list_text(
            removed, "移除", _count(signal.get("removed_count"), len(removed))))
    return "远程开关：" + "；".join(parts)


def _instrument_change_line(signal: dict) -> str:
    """instrument_change 信号 -> 「请求头：新增 1 个（X-Trace-Id）」。"""
    added = _text_list(signal.get("added"))
    removed = _text_list(signal.get("removed"))
    if not added and not removed:
        return ""
    parts: list[str] = []
    for values, label, count_key in ((added, "新增", "added_count"),
                                     (removed, "移除", "removed_count")):
        if not values:
            continue
        parts.append(_counted_list_text(values, label, _count(signal.get(count_key), len(values))))
    return "请求头：" + "；".join(parts)


def _counted_list_text(values: list[str], label: str, total: int) -> str:
    """「新增 3 个（a、b 等）」：明细只列前 _MAX_ASSET_ITEMS 条，总数照实写。"""
    shown = values[:_MAX_ASSET_ITEMS]
    text = label + " " + str(total) + " 个（" + "、".join(shown)
    if total > len(shown):
        text += " 等"
    return text + "）"


def _asset_file_name(url: str) -> str:
    """资源地址 -> 文件名：证据行里只写文件名，整条 CDN 地址太占地方。"""
    raw = _text(url).strip()
    if not raw:
        return ""
    path = urllib.parse.urlsplit(raw).path
    return _clip(path.rsplit("/", 1)[-1] or raw, 120)


def _asset_key(url: str) -> str:
    """同一个文件换哈希名时两边共有的地址（D29 口径，见 extract.strip_hash_from_url）。"""
    return extract.strip_hash_from_url(_text(url).strip())


def _html_hash_line(signal: dict[str, Any]) -> str:
    """「页面 HTML 哈希：旧前 8 位 → 新前 8 位」；只拿到新值时就只写新值。"""
    after = _short_hash(_first_text(signal, *_HTML_HASH_AFTER_KEYS))
    before = _short_hash(_first_text(signal, *_HTML_HASH_BEFORE_KEYS))
    if before and after and before != after:
        return "页面 HTML 哈希：" + before + " → " + after
    value = after or before
    if not value:
        return ""
    return "页面 HTML 哈希：" + value


def _short_hash(value: object) -> str:
    """哈希前 8 位；不是十六进制哈希（拿不到 / 脏值）时返回空串，宁可不写。"""
    match = _HEX_HASH_RE.match(_text(value).strip())
    return match.group(0)[:8] if match else ""


def _build_meta_line(signal: dict[str, Any]) -> str:
    """「前端版本：old → new」；采集侧已经写好 detail 时直接用它。"""
    detail = _text(signal.get("detail")).strip()
    if detail:
        return detail
    before = _text(signal.get("before")).strip() or _NO_VALUE
    after = _text(signal.get("after")).strip() or _NO_VALUE
    return "前端版本：" + before + " → " + after


def _api_change_line(signal: dict[str, Any]) -> str:
    """「接口变化：新增 1 个（POST /api/v1/...）、移除 0 个」。"""
    added = _text_list(signal.get("added"))
    removed = _text_list(signal.get("removed"))
    added_count = _count(signal.get("added_count"), len(added))
    removed_count = _count(signal.get("removed_count"), len(removed))
    if not added_count and not removed_count:
        return ""
    line = "接口变化：新增 " + str(added_count) + " 个"
    if added:
        line += "（" + "、".join(added[:3]) + "）"
    line += "、移除 " + str(removed_count) + " 个"
    if removed:
        line += "（" + "、".join(removed[:3]) + "）"
    return line


def _visible_counts(signal: dict[str, Any]) -> tuple[int, int]:
    """用户可见文案的增删条数：优先用采集侧的全量计数（清单只带前几条）。"""
    added = _text_list(signal.get("added"))
    removed = _text_list(signal.get("removed"))
    return (_count(signal.get("added_count"), len(added)),
            _count(signal.get("removed_count"), len(removed)))


def _add_visible_change(kind: str, signal: dict[str, Any],
                        visible: list[int], css: list[int],
                        i18n: dict[str, list[int]]) -> str | None:
    """按信号类型累加新增 / 移除计数；语言包额外返回包名，供技术行继续累计改值。"""
    pack = None
    if kind == "frontend_visible":
        bucket = visible
    elif kind == "css_change":
        bucket = css
    elif kind == "i18n_change":
        # 语言包按包名分行：整站 / Harness / 下载页的中英文案是六份不同的字典，
        # 合成一行会让读者以为一次改了六份。
        pack = _text(signal.get("pack")).strip() or "语言包"
        bucket = i18n.setdefault(pack, [0, 0])
    else:
        return None
    added, removed = _visible_counts(signal)
    bucket[0] += added
    bucket[1] += removed
    return pack


def _count(value: object, fallback: int) -> int:
    """采集侧的全量计数；和清单条数不一致时取较大值（宁可多说，不能少说）。"""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return max(value, fallback)
    return fallback


def _asset_label(signal: dict[str, Any]) -> str:
    """资源类型 -> 证据行的中文名；信号没带类型时按扩展名兜底（文档站那一路）。"""
    kind = (_text(signal.get("ref_kind")).strip() or _text(signal.get("role")).strip()).lower()
    for raw, label in _ASSET_LABELS:
        if kind == raw:
            return label
    path = urllib.parse.urlsplit(_text(signal.get("asset")).strip()).path.lower()
    for exts, label in _ASSET_EXT_LABELS:
        if path.endswith(exts):
            return label
    return "其他资源"


# ---------------------------------------------------------------- 元数据对照

# build_meta 信号的 field -> 站点对照表的行名（契约 2.1 只认这三个构建字段）。
_META_BUILD_LABELS = {
    "commit_id": "版本",
    "commitid": "版本",
    "commit": "版本",
    "app_version": "应用版本",
    "appversion": "应用版本",
    "clientversion": "应用版本",
    "build_time": "构建时间",
    "buildtime": "构建时间",
    "commit_datetime": "构建时间",
}
_META_HTML_LABEL = "页面 HTML 哈希"
_META_API_LABEL = "接口"
_META_CSS_LABEL = "样式规则"
_META_VISIBLE_LABEL = "用户可见文案"
_META_CONTENT_LABEL = "文件内容"
_META_FINGERPRINT_LABEL = "指纹"
# 改名清单 / 指纹细节里的「旧 → 新」：两种箭头都认（采集侧两种写法都有）。
_META_ARROW_RE = re.compile(r"\s*(?:→|->)\s*")


def build_meta(signals: object) -> list[dict[str, str]]:
    """技术信号 -> 详情页「元数据对照」表（契约 .tmp/meta-contract.md 第 2 节）。

    纯函数：不读库、不发请求、不看当前时间，同样的输入永远得到同样的输出。
    行序固定「版本 / 构建 → 资源文件名 → 体积 → 页面哈希 → 接口 → 文案 / 样式 /
    语言包计数」，最多 12 行；只列真的变化过的项，不变的项一律不列。

    **绝不抛异常**：这张表只是附加证据，脏数据最多让它整块消失，不能让事件发不出去。
    """
    try:
        rows = _meta_rows(signals)
    except Exception:  # noqa: BLE001 - 元数据表不能带崩发布
        logger.warning("元数据对照生成失败，已跳过（事件照常发布）")
        return []
    return rows[:MAX_META_ROWS]


def _meta_rows(signals: object) -> list[dict[str, str]]:
    """按信号 kind 收集各类行，再按契约顺序拼成一张表（内部实现）。"""
    items = ([item for item in signals if isinstance(item, dict)]
             if isinstance(signals, list) else [])
    if not items:
        return []
    # 新链路只给事实：文件数 / 行数 / 前后哈希 / 纯重建，排在这张表最前面。
    fact_rows = _fact_meta_rows(items)
    build_rows: list[dict[str, str]] = []
    rename_rows: dict[str, list[dict[str, str]]] = {}
    asset_added: dict[str, list[str]] = {}
    asset_removed: dict[str, list[str]] = {}
    content_rows: list[dict[str, str]] = []
    html_rows: list[dict[str, str]] = []
    api_removed: list[str] = []
    api_added: list[str] = []
    fingerprint_rows: list[dict[str, str]] = []
    visible = [0, 0]
    css = [0, 0]
    i18n: dict[str, list[int]] = {}
    for signal in items:
        kind = _text(signal.get("kind")).strip()
        if kind == "build_meta":
            _meta_add(build_rows, _build_meta_row(signal))
        elif kind == "asset_url":
            label = _asset_label(signal)
            action = _text(signal.get("action")).strip()
            if action == "rename":
                # 一行只放一对（main.a.js → main.b.js），同类多对则多行。
                bucket = rename_rows.setdefault(label, [])
                for pair in _text_list(signal.get("renamed")):
                    _meta_add(bucket, _meta_pair_row(label, pair))
            elif action in ("add", "remove"):
                name = _asset_file_name(_text(signal.get("asset")))
                target = asset_added if action == "add" else asset_removed
                _meta_add(target.setdefault(label, []), name)
        elif kind == "asset_content":
            _meta_add(content_rows, _asset_content_row(signal))
        elif kind == "page_html":
            _meta_add(html_rows, _page_html_meta_row(signal))
        elif kind == "api_change":
            for path in _text_list(signal.get("removed")):
                _meta_add(api_removed, path)
            for path in _text_list(signal.get("added")):
                _meta_add(api_added, path)
        elif kind == "fingerprint_change":
            _meta_add(fingerprint_rows, _fingerprint_row(signal))
        else:
            _add_visible_change(kind, signal, visible, css, i18n)

    rows: list[dict[str, str]] = list(fact_rows) + list(build_rows)
    for label in _ASSET_LABEL_ORDER:
        rows.extend((rename_rows.get(label) or [])[:_MAX_META_ASSET_PAIRS])
    for label in _ASSET_LABEL_ORDER:
        added_names = asset_added.get(label) or []
        if added_names:
            rows.append(_meta_row("新增" + label, "", _meta_list(added_names)))
        removed_names = asset_removed.get(label) or []
        if removed_names:
            rows.append(_meta_row("移除" + label, _meta_list(removed_names), ""))
    rows.extend(content_rows)
    rows.extend(html_rows)
    rows.append(_meta_row(_META_API_LABEL, _meta_list(api_removed), _meta_list(api_added)))
    rows.append(_meta_count_row(_META_VISIBLE_LABEL, visible))
    rows.append(_meta_count_row(_META_CSS_LABEL, css))
    for pack, counts in i18n.items():
        rows.append(_meta_count_row(_clip(pack, MAX_META_LABEL_CHARS - 4) + " 语言包", counts))
    rows.extend(fingerprint_rows)
    return [row for row in rows if row]



def _fact_meta_rows(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    """变化事实 -> 元数据对照表的头几行：文件数 / 行数 / 逐文件哈希 / 纯重建。

    这张表是「前后对照」的形状（label / before / after），事实里没有「旧值」
    这一侧（文件要么变了、要么新出现），所以 before 留空、after 写事实本身；
    只有逐文件哈希是真的前后两值。表最多 12 行，逐文件哈希最多 4 行。
    """
    facts = _fact_items(items)
    if not facts:
        return []
    changed = [item for item in facts if not item.get("rebuild")]
    rebuilt = [item for item in facts if item.get("rebuild")]
    added = sum(_count(item.get("added"), 0) for item in changed)
    removed = sum(_count(item.get("removed"), 0) for item in changed)
    rows: list[dict[str, str]] = [_meta_row("变化文件", "", str(len(facts)) + " 个"),]
    delta = _fact_line_delta(added, removed)
    if delta:
        rows.append(_meta_row("行数变化", "", delta))
    for item in changed[:_MAX_META_FACT_ROWS]:
        name = _text(item.get("path")).strip()
        before = _short_hash(item.get("before_sha"))
        after = _short_hash(item.get("after_sha"))
        if name and (before or after):
            rows.append(_meta_row(name, before, after))
    if rebuilt:
        rows.append(_meta_row("纯重建", "", str(len(rebuilt)) + " 个文件内容逐字节相同"))
    return [row for row in rows if row]

def _meta_row(label: object, before: object, after: object) -> dict[str, str] | None:
    """一行对照：label / before / after 按契约裁剪；两侧都空或没变化就不列。"""
    name = _clip(_text(label).strip(), MAX_META_LABEL_CHARS)
    old = _clip(_text(before).strip(), MAX_META_VALUE_CHARS)
    new = _clip(_text(after).strip(), MAX_META_VALUE_CHARS)
    if not name or (not old and not new) or old == new:
        return None
    return {"label": name, "before": old, "after": new}


def _meta_add(bucket: list, value: object) -> None:
    """去重追加：同一行（或同一个文件名）只留一份。"""
    if value and value not in bucket:
        bucket.append(value)


def _meta_list(items: list[str]) -> str:
    """清单 -> 「a、b、c」：每格最多 3 项，多出来的写明还有几项。"""
    names = [item for item in items if item][:_MAX_META_LIST_ITEMS]
    if not names:
        return ""
    text = "、".join(names)
    if len(items) > len(names):
        text += " 等 " + str(len(items)) + " 项"
    return text


def _meta_count_row(label: str, counts: list[int]) -> dict[str, str] | None:
    """计数型一行：变化前 = 移除条数、变化后 = 新增条数。

    采集侧只给「新增 / 移除」条数，没有前后全量条数；两格都写 N 条，
    分别对应契约 2.1 的 before / after。
    """
    added, removed = int(counts[0]), int(counts[1])
    if not added and not removed:
        return None
    return _meta_row(label, str(removed) + " 条", str(added) + " 条")


def _build_meta_row(signal: dict[str, Any]) -> dict[str, str] | None:
    """build_meta 信号 -> 「版本 / 应用版本 / 构建时间」一行。"""
    field = _text(signal.get("field")).strip().lower()
    label = _META_BUILD_LABELS.get(field)
    if not label:
        # 不认识的构建字段不硬编行名：宁可少一行，也不在对照表里造新项目。
        return None
    return _meta_row(label, signal.get("before"), signal.get("after"))


def _meta_pair_row(label: str, pair: object) -> dict[str, str] | None:
    """「main.a.js → main.b.js」-> 一行；配不成对（没有箭头）就不列。"""
    parts = _META_ARROW_RE.split(_text(pair).strip(), maxsplit=1)
    if len(parts) != 2:
        return None
    return _meta_row(label, parts[0].strip(), parts[1].strip())


def _asset_content_row(signal: dict[str, Any]) -> dict[str, str] | None:
    """asset_content 信号 -> 「文件内容：<文件名>（<体积>）」。

    文件名也换了时 before 用旧名、after 用新名（改名 + 内容变化说清是哪一对）。
    """
    name = _asset_file_name(_text(signal.get("asset")))
    if not name:
        return None
    renamed_from = _asset_file_name(_text(signal.get("renamed_from")))
    before_name = renamed_from if renamed_from and renamed_from != name else name
    return _meta_row(_META_CONTENT_LABEL,
                     _meta_sized(before_name, signal.get("before_size")),
                     _meta_sized(name, signal.get("after_size")))


def _meta_sized(name: str, size: object) -> str:
    """「文件名（1,644,301 字节）」；体积拿不到就只写文件名（契约 2.1）。"""
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return name
    return name + "（" + format(size, ",") + " 字节）"


def _page_html_meta_row(signal: dict[str, Any]) -> dict[str, str] | None:
    """page_html 信号 -> 「页面 HTML 哈希：旧前 8 位 → 新前 8 位」。"""
    return _meta_row(
        _META_HTML_LABEL,
        _short_hash(_first_text(signal, *_HTML_HASH_BEFORE_KEYS)),
        _short_hash(_first_text(signal, *_HTML_HASH_AFTER_KEYS)))


def _fingerprint_row(signal: dict[str, Any]) -> dict[str, str] | None:
    """指纹：有明文用明文，没有就退回 detail 里「a… → b…」的前 12 位（契约 2.1）。"""
    before = _text(signal.get("before")).strip()
    after = _text(signal.get("after")).strip()
    if not before or not after:
        detail_before, detail_after = _meta_detail_pair(_text(signal.get("detail")))
        before = before or detail_before
        after = after or detail_after
    return _meta_row(_META_FINGERPRINT_LABEL, before, after)


def _meta_detail_pair(detail: str) -> tuple[str, str]:
    """从「deepseek-chat 指纹 abc123… → def456…」里取两侧值（各取前 12 位）。"""
    parts = _META_ARROW_RE.split(detail.strip(), maxsplit=1)
    if len(parts) != 2:
        return "", ""
    head = parts[0].split()
    tail = parts[1].split()
    before = head[-1].strip("…").strip()[:12] if head else ""
    after = tail[0].strip("…").strip()[:12] if tail else ""
    return before, after


def _quoted_text(analysis: object) -> str:
    """AI 证据里已经出现过的原文（claim / quote / locator 拼在一起）。"""
    block = analysis if isinstance(analysis, dict) else {}
    raw = block.get("evidence")
    parts: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        for key in ("claim", "quote", "locator"):
            value = _text(item.get(key)).strip()
            if value:
                parts.append(value)
    return " ".join(parts)


def build_signal_changes(signals: list[dict[str, Any]], *, level: int,
                         event_id: str = "") -> list[dict[str, Any]]:
    """把比对信号整理成站点 /changes 页可直接渲染的逐组变化。

    新流水线的 AI 证据只有 claim / quote / locator，没有「旧文→新文」的字节；
    站点原来的「查看完整对比」需要 diff，所以从 compare 信号里的 before / after、
    added / removed 重建 unified diff。没有可重建 diff 的组只展示变化摘要，不硬造。
    """
    groups: dict[str, dict[str, Any]] = {}
    # 换编号的资源：新地址 -> 旧地址。同一份代码换了文件名，站点上不该出现
    # 「移除旧文件 / 新增新文件」两组（读者会当成两件事），稍后并成一组。
    renamed: dict[str, str] = {}
    for signal in signals or []:
        if not isinstance(signal, dict):
            continue
        page = _signal_page(signal)
        old_page = str(signal.get("renamed_from") or "").strip()
        if old_page and old_page != page:
            renamed[page] = old_page
        group = groups.get(page)
        if group is None:
            group = {
                "page": _clip(page, 500),
                "level": int(level),
                "is_asset": _signal_is_asset(signal),
                "is_error": False,
                "noise": int(level) == levels.LEVEL_NOISE,
                "bullets": [],
                "asset_urls": [],
                "note": "",
                "diff": "",
            }
            groups[page] = group
        if signal.get("kind") == _FACT_KIND and signal.get("path") == "page.html":
            group["is_asset"] = False
        bullet = _signal_bullet(signal)
        if bullet and bullet not in group["bullets"]:
            group["bullets"].append(bullet)
        # 资源删除事实：把 URL 留在变化组里，判读材料层才能把「不再被页面引用」
        # 对应回证据里的旧文件。页面地址不能代替资源 URL（2026-12-11 审查）。
        if (str(signal.get("kind") or "") == _FACT_KIND
                and str(signal.get("action") or "") == "remove"):
            asset_url = _text(signal.get("asset")).strip()
            if asset_url and asset_url not in group["asset_urls"]:
                group["asset_urls"].append(asset_url)
        # 变化位置清单：站点上「改了几处、分别在第几行」比一句「内容变化」有用得多。
        note = _material_index_note(_material_text(signal))
        if note and not group["note"]:
            group["note"] = _clip(note, MAX_CHANGE_NOTE_CHARS)
        diff = _signal_diff(signal)
        if diff and not group["diff"]:
            group["diff"] = _clip_diff(diff)

    # 构建产物换编号（7767 → 3995）：并成一组，并在要点里写明「原 X 重新打包为 Y」。
    # 不合并的话，AI 判读引用的那份代码差异会落在「新增」组，读者却在「移除」组里找，
    # 永远对不上（2026-12-08 平台实况）。
    for new_page, old_page in renamed.items():
        target, source = groups.get(new_page), groups.get(old_page)
        if target is None or source is None:
            continue
        old_name = _asset_file_name(old_page) or old_page
        new_name = _asset_file_name(new_page) or new_page
        target["bullets"] = ["换编号：原 " + old_name + " 重新打包为 " + new_name] + [
            bullet for bullet in target["bullets"] if bullet]
        for bullet in source["bullets"]:
            # 「不再被页面引用」已被上面的换编号说明覆盖，不重复占一行。
            if not bullet or bullet == "前端资源不再被页面引用":
                continue
            if bullet not in target["bullets"]:
                target["bullets"].append(bullet)
        if source["diff"] and not target["diff"]:
            target["diff"] = source["diff"]
        if source["note"] and not target["note"]:
            target["note"] = source["note"]
        for asset_url in source.get("asset_urls") or []:
            if asset_url not in target["asset_urls"]:
                target["asset_urls"].append(asset_url)
        del groups[old_page]

    changes: list[dict[str, Any]] = []
    eligible = [g for g in groups.values() if g["bullets"] or g["diff"]]
    for group in eligible:
        if len(group["bullets"]) > MAX_CHANGE_BULLETS:
            logger.warning(
                "事件 %s 的页面 %s 有 %d 条变化要点，站点单组最多展示 %d 条",
                event_id or "-", group["page"], len(group["bullets"]),
                MAX_CHANGE_BULLETS,
            )
            group["bullets"] = group["bullets"][:MAX_CHANGE_BULLETS]
        changes.append(group)
        if len(changes) >= MAX_CHANGE_GROUPS:
            break
    if len(eligible) > len(changes):
        logger.warning(
            "事件 %s 的变化涉及 %d 个页面，超过站点 %d 组上限；"
            "其余只保留在本地判读记录中",
            event_id or "-", len(eligible), MAX_CHANGE_GROUPS,
        )
    return changes


def _signal_page(signal: dict[str, Any]) -> str:
    page = str(signal.get("page") or "").strip()
    if page:
        return page
    asset = str(signal.get("asset") or "").strip()
    return asset or "证据"


_PAGE_EXCERPT = "网页对照为节选，省略了部分内容。"


def _page_comparison(old: str, new: str) -> tuple[str, str]:
    if old == new or not old.strip() or not new.strip():
        return "", ""
    if max(len(old), len(new)) <= 20_000 or (old.count("\n") < 1500 and new.count("\n") < 1500):
        diff = _signal_diff({"before": old, "after": new})
        if len(diff) <= 20_000:
            return diff, ""
    # 单行压缩页面的改动可能在末尾，按首个不同字符同时截取两侧。
    pos = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b),
               min(len(old), len(new)))
    start = max(0, pos - 400)
    left, right = old[start:pos + 800], new[start:pos + 800]
    if left.splitlines() == right.splitlines():
        return "", ""
    return _signal_diff({"before": left, "after": right}), _PAGE_EXCERPT


def _verified_page(roots, rel: str, digest: str) -> str:
    for root in roots:
        path = root / rel
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            raw = stream.read(200_001)
        if len(raw) > 200_000 or hashlib.sha256(raw).hexdigest() != digest:
            return ""
        return normalize.normalize_html(raw.decode("utf-8"))
    return ""


def fill_change_diffs_from_evidence(
    changes: list[dict[str, Any]], *, refs: dict[str, Any], signals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    from . import compare, evidence, judge_material

    if not refs:
        return changes
    pages = {c["page"]: c for c in changes if not c.get("diff")}
    facts = [f for f in signals if isinstance(f, dict) and f.get("kind") == _FACT_KIND
             and f.get("action") == "change" and f.get("path") == "page.html"
             and isinstance(f.get("page"), str) and f["page"] in pages and f.get("asset", f["page"]) == f["page"]
             and f.get("before_sha") and f.get("after_sha")]
    if not facts:
        return changes
    try:
        source, task = refs["source"], refs["task"]
        base, current = refs["base_version"], refs["round"]
        if not base or not current or refs.get("stage") == "none":
            return changes
        spec = next(t for sid, t in config.ALL_TASKS if sid == source and t["id"] == task)
        latest = judge_material.files_root(source, current)
        if latest is None:
            return changes
        names = [base, *evidence.prior_pending_rounds(refs)]
        old_roots = [root for name in reversed(names)
                     if (root := judge_material.files_root(source, name)) is not None]
    except Exception as exc:
        logger.warning("网页对照目录不可用（%s）", type(exc).__name__)
        return changes

    for fact in facts:
        page = fact["page"]
        group = pages[page]
        try:
            if spec["compare"] == "asset" and page == spec.get("url"):
                rel = task + "/page.html"
            elif spec["compare"] == "page":
                rel = task + "/" + compare._page_evidence_base(page) + ".html"
            else:
                continue
            old = _verified_page(old_roots, rel, fact["before_sha"])
            new = _verified_page([latest], rel, fact["after_sha"])
            diff, note = _page_comparison(old, new)
            if diff:
                group["diff"] = diff
                if note:
                    group["note"] = note + group.get("note", "")
        except Exception as exc:
            logger.warning("无法生成网页对照，保留摘要（%s）", type(exc).__name__)
    return changes


def merge_changes(existing: list[dict], incoming: list[dict]) -> list[dict]:
    groups = {}
    for change in [*existing, *incoming]:
        fact = {k: v for k, v in change.items() if k not in ("level", "noise", "diff")}
        fact["note"] = str(fact.get("note") or "").removeprefix(_PAGE_EXCERPT)
        key = json.dumps(fact, sort_keys=True, ensure_ascii=False)
        previous = groups.get(key)
        if not previous or not previous.get("diff"):
            groups[key] = change
        elif change.get("diff") and change["diff"] != previous["diff"]:
            groups[(key, change["diff"])] = change
    return list(groups.values())


def _signal_is_asset(signal: dict[str, Any]) -> bool:
    kind = str(signal.get("kind") or "")
    if kind == _FACT_KIND:
        # 事实的 page 是页面地址、path 是具体文件：文件不是页面本身才算资源。
        path = str(signal.get("path") or "")
        return not path.endswith((".html", ".htm")) and bool(path)
    return kind in ("asset_url", "asset_content", "frontend_visible")


def _signal_bullet(signal: dict[str, Any]) -> str:
    detail = str(signal.get("detail") or "").strip()
    if not detail:
        kind = str(signal.get("kind") or "")
        if kind == "page_text":
            detail = "页面正文变化"
        elif kind == "new_page":
            detail = "新增页面"
        elif kind == "gone_page":
            detail = "页面不再出现"
        elif kind == "page_html":
            detail = "页面结构变化"
        elif kind == "fingerprint_change":
            detail = "模型指纹变化"
        elif kind == _FACT_KIND:
            # 事实没有 detail 时按字段拼一行，站点「变化要点」不能空着。
            detail = _fact_line(signal)
    return _clip(detail, MAX_CHANGE_BULLET_CHARS)


# 材料里的 unified diff 正文从 @@ 开始；之前的表格是给人看的索引，
# 塞进站点左右对照会变成一堆竖线，所以单独取。
_MATERIAL_DIFF_START = re.compile(r"^@@ ", re.M)
# 索引表的一行：| 1 | 第 12–19 行 | +2 | -1 | 首行内容 | 外层结构 |
_MATERIAL_INDEX_ROW = re.compile(
    r"^\|\s*(\d+)\s*\|\s*([^|]+?)\s*\|\s*\+(\d+)\s*\|\s*-(\d+)\s*\|\s*([^|]*?)\s*\|")


def _material_text(signal: dict[str, Any]) -> str:
    """取信号里的差异材料正文；没有就返回空串（老事件、非前端包都走这条）。"""
    semantic = signal.get("semantic")
    if not isinstance(semantic, dict):
        return ""
    material = semantic.get("diff_material")
    if not isinstance(material, dict):
        return ""
    text = material.get("material")
    return text if isinstance(text, str) else ""


def _material_diff_body(material: str) -> str:
    """只取 unified diff 正文（@@ 开始），供站点左右对照渲染。

    材料在 diff 后面还有「达到长度上限」这类 Markdown 提示：直接切到末尾的话，
    站点会把提示当成一行上下文渲染进左右对照，读者会以为那是文件里的内容。
    所以只收 diff 真正可能的行，遇到别的就停。
    """
    match = _MATERIAL_DIFF_START.search(material)
    if not match:
        return ""
    lines: list[str] = []
    for line in material[match.start():].splitlines():
        # diff 行只可能是 hunk 头 / 新增 / 删除 / 上下文 / 空行（\\ 是「文件末尾无换行」标记）。
        if line and line[0] not in "@+- \\":
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _material_index_note(material: str) -> str:
    """把材料里的位置索引压成一句话，给站点「变化位置」用。"""
    rows: list[str] = []
    for line in material.splitlines():
        match = _MATERIAL_INDEX_ROW.match(line)
        if not match:
            continue
        _, location, added, removed, first = match.groups()
        first = (first or "").strip() or "（内容略）"
        rows.append("第" + location.strip() + " 增" + added + "/删" + removed + "：" + first[:60])
    if not rows:
        return ""
    # 行号是切分后的行号，不对应线上原始文件，不说明会让人以为能按行号去线上找。
    return "变化位置（行号来自切分后的文件）：" + "；".join(rows[:8])


def _signal_diff(signal: dict[str, Any]) -> str:
    """从信号里的旧/新文本或增删行生成 unified diff；没有可比内容返回空串。"""
    # 采集侧已经生成过完整差异材料时直接用它：材料带 8 行上下文和外层结构定位，
    # 比在这里用 n=3 重新拼一份准得多，也让站上和模型看到的是同一份证据。
    material_body = _material_diff_body(_material_text(signal))
    if material_body:
        return material_body
    before = signal.get("before")
    after = signal.get("after")
    if isinstance(before, str) or isinstance(after, str):
        old = before if isinstance(before, str) else ""
        new = after if isinstance(after, str) else ""
        if old.strip() or new.strip():
            if "\n" not in old and "\n" not in new and len(old) < 300 and len(new) < 300:
                return "-" + old + "\n+" + new
            return "\n".join(difflib.unified_diff(
                old.splitlines(), new.splitlines(),
                fromfile="旧", tofile="新", lineterm="", n=3,
            ))

    code_added = signal.get("code_added")
    code_removed = signal.get("code_removed")
    added_lines = ([str(item).strip() for item in code_added if str(item).strip()]
                   if isinstance(code_added, list) else [])
    removed_code = ([str(item).strip() for item in code_removed if str(item).strip()]
                    if isinstance(code_removed, list) else [])
    if added_lines or removed_code:
        lines = ["--- 旧", "+++ 新", "@@ -1 +1 @@"]
        lines.extend("-" + item for item in removed_code)
        lines.extend("+" + item for item in added_lines)
        return "\n".join(lines)

    removed = signal.get("removed")
    added = signal.get("added")
    removed_lines = ([str(item) for item in removed if str(item).strip()]
                     if isinstance(removed, list) else [])
    added_lines = ([str(item) for item in added if str(item).strip()]
                   if isinstance(added, list) else [])
    if not removed_lines:
        removed_lines = [str(item) for item in signal.get("removed_lines") or []
                         if str(item).strip()] if isinstance(signal.get("removed_lines"), list) else []
    if not added_lines:
        added_lines = [str(item) for item in signal.get("added_lines") or []
                       if str(item).strip()] if isinstance(signal.get("added_lines"), list) else []
    if not removed_lines and not added_lines:
        return ""
    lines = ["--- 旧", "+++ 新", "@@ -1 +1 @@"]
    lines.extend("-" + item for item in removed_lines)
    lines.extend("+" + item for item in added_lines)
    return "\n".join(lines)


def _clip_diff(text: str) -> str:
    marker = "\n…（diff 已截断）"
    limit = 20_000
    if len(text) <= limit:
        return text
    return text[:limit - len(marker)] + marker


def _changes_detail(
    evidence: list[dict[str, str]], level: int, *, event_id: str,
) -> list[dict[str, Any]]:
    """AI 证据兜底：按 locator 里的页面分组，转成 ingest 的 changes_detail。

    只有在没有采集侧技术变化组时才走这里；AI 输出契约没有旧/新正文，所以每条的
    diff 为空、只展示依据要点。技术信号能重建 diff 时，run.py 会先把
    ``build_signal_changes()`` 的结果写进事件，publish 不再覆盖成空 diff。
    """
    groups: dict[str, dict[str, list[str]]] = {}
    for item in evidence:
        page = _locator_page(item["locator"])
        group = groups.setdefault(page, {"bullets": [], "locators": []})
        bullet = _evidence_bullet(item)
        if bullet and bullet not in group["bullets"]:
            group["bullets"].append(bullet)
        if item["locator"] and item["locator"] not in group["locators"]:
            group["locators"].append(item["locator"])

    if len(groups) > MAX_CHANGE_GROUPS:
        logger.warning(
            "事件 %s 的证据涉及 %d 个页面，超过服务端 %d 组上限；其余只保留在本地判读记录中",
            event_id, len(groups), MAX_CHANGE_GROUPS,
        )
        groups = dict(list(groups.items())[:MAX_CHANGE_GROUPS])

    changes: list[dict[str, Any]] = []
    for page, group in groups.items():
        bullets = group["bullets"]
        if len(bullets) > MAX_CHANGE_BULLETS:
            logger.warning(
                "事件 %s 的页面 %s 有 %d 条依据，站点单组最多展示 %d 条",
                event_id, page, len(bullets), MAX_CHANGE_BULLETS,
            )
            bullets = bullets[:MAX_CHANGE_BULLETS]
        changes.append({
            "page": _clip(page, 500),
            "level": level,
            "is_asset": False,
            "is_error": False,
            "noise": level == levels.LEVEL_NOISE,
            "bullets": bullets,
            "note": _clip("；".join(group["locators"]), MAX_CHANGE_NOTE_CHARS),
            "diff": "",
        })
    return changes


def _evidence_bullet(item: dict[str, str]) -> str:
    if item["claim"] and item["quote"]:
        text = item["claim"] + "：" + item["quote"]
    elif item["claim"]:
        text = item["claim"]
    elif item["quote"]:
        text = "原文：" + item["quote"]
    else:
        text = item["locator"]
    return _clip(text, MAX_CHANGE_BULLET_CHARS)


def _payload_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """payload.changes 是站点详情页的兜底分组；真实明细仍走 changes_detail。"""
    return [
        {
            **{key: value for key, value in change.items() if key != "diff"},
            "has_diff": bool(str(change.get("diff") or "").strip()),
            "diff_bytes": len(str(change.get("diff") or "").encode("utf-8")),
        }
        for change in changes
    ]


def _fit_payload_block(block: dict[str, Any], event_id: str) -> dict[str, Any]:
    """payload 超限时先丢可再生的重复字段，仍超限才拒绝发送。

    `changes` 与 `what_changed` 都能从 `analysis` / 顶层字段重建：
    前者只是详情页兜底分组，后者是 tldr_points 的拼接。逐级丢弃并留日志，
    比把整条事件永久卡在「payload too large」更符合 D0-1。
    """
    if _json_chars(block) <= MAX_PAYLOAD_CHARS:
        return block
    for key in ("changes", "what_changed"):
        block.pop(key)
        logger.warning(
            "事件 %s 的 payload 超过 %d 字符上限，已移除可再生的 %s 后重试",
            event_id, MAX_PAYLOAD_CHARS, key,
        )
        if _json_chars(block) <= MAX_PAYLOAD_CHARS:
            return block
    raise PublishPayloadError(
        f"payload 超过服务端 {MAX_PAYLOAD_CHARS} 字符上限，且无法安全裁剪，拒绝发送")


def _json_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


_URL_RE = re.compile(r"https?://[^\s]+")


def _first_url(text: str, limit: int) -> str:
    """取文本里第一个 http(s) 链接；超过长度上限时返回空串。"""
    match = _URL_RE.search(text)
    if match and len(match.group(0)) <= limit:
        return match.group(0)
    return ""


def _locator_page(locator: str) -> str:
    return _first_url(locator, 500) or "证据"


def _official_page_url(value: object, limit: int = 800) -> str:
    """取文本里第一个「https + 官方域名」的链接；不合格一律返回空串。

    站点对 page_url 的要求是完整 http(s) 地址，非法值会让整条事件被拒收
    （watchcloud/src/ingest.js:196-198）；而 AI 引文里的链接可能带中文标点、
    可能是 http、也可能指向站外。宁可不给，也不给一条会被整条丢弃的地址。
    """
    match = _URL_RE.search(_text(value))
    if not match:
        return ""
    url = _URL_CHARS_RE.split(match.group(0), 1)[0].rstrip(_URL_END_CHARS)
    if len(url) > limit:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        _ = parts.port
    except ValueError:
        # AI 引文可能写出畸形地址（如未闭合的 IPv6 方括号）：当没有，不让它
        # 把整条事件带崩（publish_event 只把 ValueError 记成「payload 不合法」）。
        return ""
    if parts.scheme != "https" or parts.username is not None or host not in _OFFICIAL_PAGE_HOSTS:
        return ""
    return url


def _page_url(*, evidence: list[dict[str, str]], tech_signals: object,
              changes: list[dict[str, Any]], structured: dict[str, Any],
              kind: str, source: str) -> str:
    """详情页「打开原始页面」的地址（站点 render-event.js 读 page_url）。

    审计 P1#8：只有 page_text 的 AI 引文里带页面地址，app / desktop / release /
    npm / catalog 这类事件的 locator 里根本没有 URL，按钮会整块消失。这里按
    「AI 引文 → 技术信号 → 变化明细 → 结构化字段 → 官方入口页」逐级退回，
    保证每条事件都能点进官方页面（main 是每条事件自己写死 page_url）。
    """
    for item in evidence:
        url = _official_page_url(item.get("locator"))
        if url:
            return url
    for signal in tech_signals if isinstance(tech_signals, list) else []:
        if not isinstance(signal, dict):
            continue
        for key in ("page", "asset"):
            url = _official_page_url(signal.get(key))
            if url:
                return url
    for group in changes:
        if not isinstance(group, dict):
            continue
        # 采集侧变化组的 page 就是被比对的页面 / 资源地址（build_signal_changes）。
        for key in ("page", "note"):
            url = _official_page_url(group.get(key))
            if url:
                return url
    structured_urls = _structured_page_urls(structured)
    if structured_urls:
        return structured_urls[0]
    return _default_page_url(kind, source, structured)


def _structured_page_urls(structured: dict[str, Any]) -> list[str]:
    """结构化字段里自带的官方地址：App 各商店链接、DSH 桌面端下载链接。"""
    urls: list[str] = []
    files = structured.get("desktop_files")
    for row in files.values() if isinstance(files, dict) else []:
        if isinstance(row, dict):
            urls.append(_official_page_url(row.get("url")))
    sources = structured.get("sources")
    for row in sources if isinstance(sources, list) else []:
        if isinstance(row, dict):
            urls.append(_official_page_url(row.get("url")))
    return [url for url in urls if url]


def _default_page_url(kind: str, source: str, structured: dict[str, Any]) -> str:
    """最后一级兜底：按事件类别 / 来源给官方入口页（全部是 https 官方域名）。"""
    if kind == "release":
        tag = _text(structured.get("tag")).strip()
        if tag:
            # GitHub release 的 tag 可能带斜杠，整段编码后再拼，避免拼出畸形地址。
            return ("https://github.com/" + config.DSH_GITHUB_REPO + "/releases/tag/"
                    + urllib.parse.quote(tag, safe=""))
    if kind == "app":
        platform = _text(structured.get("platform")).strip().lower()
        return APP_PLATFORM_URL.get(platform) or config.APP_IOS_URL
    if kind in _KIND_PAGE_URL:
        return _KIND_PAGE_URL[kind]
    return _SOURCE_PAGE_URL.get(source, "")


def _search_text(
    source: str,
    title: str,
    summary: str,
    impact: str,
    advice: str,
    sections: list[dict[str, Any]],
    evidence: list[dict[str, str]],
    extra: list[str] | None = None,
) -> str:
    parts = [config.source_label(source), title, summary, impact, advice]
    # 技术证据行（前端版本 / 接口变化）也要能搜到：用户常按版本号回查。
    parts.extend(extra or ())
    for section in sections:
        parts.append(_text(section.get("title")))
        parts.extend(_text(paragraph) for paragraph in section.get("paragraphs") or [])
    for item in evidence:
        parts.extend([item["claim"], item["quote"], item["locator"]])
    return _clip(" ".join(part for part in parts if part), MAX_SEARCH_CHARS)


def _slug(event_id: str) -> str:
    """ingest.js 硬性要求 slug 为 [a-z0-9-]+；从 id 稳定派生，冲突交给服务端加后缀。"""
    text = re.sub(r"[^a-z0-9]+", "-", event_id.lower()).strip("-")
    if not text:
        text = "event-" + hashlib.sha256(event_id.encode("utf-8")).hexdigest()[:12]
    return text[:140].strip("-")


def _parse_created_at(value: object) -> int:
    raw = _text(value).strip()
    if not raw:
        raise PublishPayloadError("事件缺少 created_at")
    parsed = store.parse_iso(raw)
    if parsed is None:
        raise PublishPayloadError(f"created_at 不是合法 ISO 时间：{raw[:40]}") from None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return int(parsed.timestamp())


def _clip(text: object, limit: int) -> str:
    raw = _text(text)
    if len(raw) <= limit:
        return raw
    marker = "…（已截断）"
    keep = max(0, limit - len(marker))
    return raw[:keep] + marker


# ---------------------------------------------------------------- 发布


def ingest_settings() -> tuple[str, str]:
    """站点 ingest 的 (地址, token)，与真正发送时读的是同一份环境变量。

    只读不校验、不打印；缺 token 由调用方按自己的文案处理。
    """
    url = (os.environ.get(INGEST_URL_ENV) or DEFAULT_INGEST_URL).strip()
    token = (os.environ.get(INGEST_TOKEN_ENV) or "").strip()
    return url, token


def _send_ingest(body: bytes, *, post: "Post | None",
                 accept: Callable[[object, object], tuple[bool, str]],
                 ) -> tuple[bool, str, int, object, int]:
    """向站点发一次 ingest（带重试）；发布事件与心跳共用这一条路径。

    返回 (是否成功, 最后错误, 尝试次数, 最后一次 HTTP 状态, 接收条数)。
    尝试次数为 0 表示还没发（缺 token / URL 不合法），日志文案由调用方决定。
    """
    url, token = ingest_settings()
    if not token:
        return False, f"缺少环境变量 {INGEST_TOKEN_ENV}，未发送请求", 0, None, 0
    try:
        _validate_ingest_url(url)
    except ValueError as exc:
        return False, f"{INGEST_URL_ENV} 不合法：{exc}", 0, None, 0
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "deepseek-watch-pipeline/2.0",
        "Authorization": f"Bearer {token}",
    }
    poster = post or _post_json
    last_error = ""
    status: object = None
    attempt = 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        retry_after = None
        try:
            result = poster(url, headers, body)
            # 生产实现多带一个 Retry-After；测试 / 旧注入点只返回两元组。
            if isinstance(result, tuple) and len(result) >= 3:
                status, text, retry_after = result[0], result[1], result[2]
            else:
                status, text = result
        except Exception as exc:  # noqa: BLE001 - 网络异常统一分类，日志不带 token
            last_error = _redact(f"{type(exc).__name__}: {exc}", token)
            retryable = True
        else:
            accepted, reason = accept(status, text)
            if accepted:
                count = (accepted if isinstance(accepted, int)
                         and not isinstance(accepted, bool) else 0)
                return True, "", attempt, status, count
            last_error = _redact(reason, token)
            retryable = _retryable_status(status)
        if not retryable or attempt >= MAX_ATTEMPTS:
            break
        if status == 429:
            # 站点按 IP 每分钟限流；等窗口重置再试，不能把限流当内容失败。
            wait = _retry_after_seconds(retry_after)
            if wait is None:
                wait = 30.0
            time.sleep(min(wait, 60.0))
        else:
            time.sleep(retry.delay_for(attempt, RETRY_DELAYS))
    return False, last_error, attempt, status, 0


def _record_publish_metric(conn: Any, event_id: str, started: float, *,
                           ok: bool, status: Any, attempt: Any,
                           size: int) -> None:
    """记一条上站耗时（2026-12-13）：只写 metrics 表，写失败不影响发布。"""
    try:
        store.record_metric(conn, "publish", event_id,
                            int((time.monotonic() - started) * 1000),
                            {"ok": bool(ok), "status": status,
                             "attempt": int(attempt or 0), "bytes": int(size)})
    except Exception as exc:  # noqa: BLE001 - 埋点失败不能带崩发布
        logger.debug("上站埋点写入失败：%s", type(exc).__name__)

def publish_event(
    conn: Any,
    event_id: str,
    *,
    post: Post | None = None,
    dry_run: bool = False,
) -> bool:
    """把一条已判读事件推到站点，成功后写 `published=1`。

    `post` 是注入点：`post(url, headers, body) -> (status, text)`，测试必须传假实现，
    生产缺省走 urllib；`dry_run=True` 只记录将要发送的内容，不发请求、也不要求 token。
    """
    event = store.get_event(conn, event_id)
    if event is None:
        logger.error("发布失败：事件 %s 不存在", event_id)
        return False
    if not event.get("judged_at"):
        logger.error("发布失败：事件 %s 还没 AI 判读（judged_at 为空），按 D5 不上站", event_id)
        return False

    try:
        analysis = json.loads(event.get("analysis_json") or "")
    except (TypeError, ValueError):
        analysis = None
    if not isinstance(analysis, dict):
        logger.error("发布失败：事件 %s 的 analysis_json 缺失或不是 JSON 对象", event_id)
        return False

    changes = jsonio.parse_json_array(event.get("changes_json"))

    try:
        payload = build_payload(event, analysis, changes=changes)
        body = _event_body(payload)
    except (PublishPayloadError, TypeError, ValueError) as exc:
        logger.error("发布失败：事件 %s 的 payload 不合法：%s", event_id, exc)
        return False

    started = time.monotonic()
    url, _token = ingest_settings()

    if dry_run:
        logger.info(
            "发布 dry-run：事件 %s（%s，%d 级）→ %s；body %d 字节；标题：%s",
            event_id, payload["source"], payload["level"], url, len(body), payload["title"],
        )
        logger.debug("发布 dry-run payload：%s", body.decode("utf-8", "replace"))
        return True

    ok, error, attempt, status, accepted_count = _send_ingest(
        body, post=post, accept=_accept_result)
    _record_publish_metric(conn, event_id, started, ok=ok, status=status,
                           attempt=attempt, size=len(body))
    if ok:
        if store.mark_published(conn, event_id, expected=event):
            logger.info(
                "发布成功：事件 %s 已上站（HTTP %s，接收 %d 条，尝试 %d 次）",
                event_id, status, accepted_count, attempt,
            )
        else:
            logger.warning(
                "发布回执已过期：事件 %s 的旧版本已上站（HTTP %s），"
                "期间合并的新修订保持待判读，不会被误标为已发布",
                event_id, status,
            )
        return True
    if attempt == 0:
        logger.error("发布失败：事件 %s，%s", event_id, error)
    else:
        logger.error(
            "发布失败：事件 %s（%s），原因：%s，尝试 %d 次",
            event_id, event.get("source") or "未知来源", error, attempt,
        )
    return False


# ---------------------------------------------------------------- 心跳

def _collection_errors(conn: Any) -> list[dict[str, str]]:
    """站点状态页「采集异常」：按任务列出最近一次硬错误（D8 / D15）。

    旧 watchsite 每轮把 collection_errors 推给站点；新链路必须继续推，
    否则切正式后站点会一直显示旧推送端留下的过期错误。没有错误时也要
    显式推空数组——ingest.js 只在字段存在时才覆盖，缺字段不会清旧值。

    顺序按 config.ALL_TASKS（来源 / 任务）排，不按 state 键的字典序：
    站点上「官方文档」在「Chat 网页」前面，读起来才和来源状态行一致。
    """
    rows = {str(row.get("task_id") or ""): row for row in store.list_task_status(conn)}
    ordered: list[tuple[str, str, str, dict[str, Any]]] = []
    for source_id, task in config.ALL_TASKS:
        task_id = str(task["id"])
        row = rows.get(task_id)
        if isinstance(row, dict):
            ordered.append((source_id, task_id, str(task.get("label") or task_id), row))
    # 老库 / 半迁移状态下可能有已不在配置里的任务 id：放在最后，不丢。
    known = {item[1] for item in ordered}
    for task_id, row in sorted(rows.items()):
        if task_id in known or not isinstance(row, dict):
            continue
        ordered.append((task_id.split(".", 1)[0], task_id, task_id, row))

    errors: list[dict[str, str]] = []
    seen_sources: set[str] = set()
    for source_id, _task_id, task_label, row in ordered:
        status = _text(row.get("status")).strip()
        error = _text(row.get("error")).strip()
        if status != "error" or not error:
            continue
        seen_sources.add(source_id)
        errors.append({
            "source": config.source_label(source_id),
            "detail": _clip(task_label + "：" + error, MAX_COLLECTION_ERROR_CHARS),
        })
        if len(errors) >= MAX_COLLECTION_ERRORS:
            return errors
    # 任务级错误缺失时用来源级 last_error 兜底（半迁移 / 老库也能显示）。
    for row in store.get_source_status(conn):
        source_id = _text(row.get("source")).strip()
        error = _text(row.get("last_error")).strip()
        if not source_id or not error or source_id in seen_sources:
            continue
        errors.append({
            "source": config.source_label(source_id),
            "detail": _clip(error, MAX_COLLECTION_ERROR_CHARS),
        })
        if len(errors) >= MAX_COLLECTION_ERRORS:
            break
    return errors


def _state_count(conn: Any, prefix: str, *, minimum: int = 0,
                 maximum: int | None = None) -> int:
    """按状态键前缀计数（value 当整数比较，坏值当 0）。

    发布重试次数 / 死信标记存在 state 表里（run.py 的 PUBLISH_*_PREFIX），
    这里只读聚合值，不碰事件正文。
    """
    total = 0
    # 固定发布前缀不含通配符；任意前缀里的 [ * ? 按字面量转义，仍走 key 索引。
    pattern = prefix.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]") + "*"
    for (raw,) in conn.execute("SELECT value FROM state WHERE key GLOB ?", (pattern,)):
        try:
            value = int(str(raw))
        except (TypeError, ValueError):
            value = 0
        if value >= minimum and (maximum is None or value <= maximum):
            total += 1
    return total


def _delivery_meta(conn: Any) -> dict[str, Any]:
    """D30 站点状态页的「采集与推送」计数：每轮心跳都刷新，避免新链路接管后
    状态页仍显示旧 watchsite 的过期数字。

    只做聚合计数，不暴露任何事件正文。字段名与 watchcloud/src/ingest.js 的
    normalizePushMeta() 白名单一致；事件级「已上站 / 已推送」仍以本地 events 表
    的 published / pushed 两列为准。

    「成功推送 / 积压」按 published（已上站）统计：新链路上站与通知是两个阶段，
    events.pushed 表示 QQ/邮件是否送达，不能拿来当上站数。待重试 / 死信分别读
    run.py 写的 publish_attempts / publish_dead 状态键（D30）。
    """
    today = datetime.now().astimezone().date().isoformat()
    rows = conn.execute(
        "SELECT source, COUNT(*), COUNT(CASE WHEN created_at LIKE ? THEN 1 END) "
        "FROM events GROUP BY source ORDER BY source", (today + "%",)).fetchall()
    source_counts = {str(source): int(count) for source, count, _ in rows}
    new_today = sum(int(today_count) for _, _, today_count in rows)
    total = sum(source_counts.values())
    published = int(conn.execute("SELECT COUNT(*) FROM events WHERE published = 1").fetchone()[0])
    return {
        "last_push_ts": int(time.time()),
        "event_count": total,
        "new_event_count": new_today,
        "pushed_count": published,
        "rejected_count": _state_count(
            conn, store.PUBLISH_ATTEMPTS_PREFIX, minimum=1,
            maximum=max(0, config.PUBLISH_MAX_ATTEMPTS - 1)),
        "dead_letter_count": _state_count(conn, store.PUBLISH_DEAD_PREFIX, minimum=1),
        "backlog_count": max(0, total - published),
        "source_counts": source_counts,
        # 状态页「采集异常」：没有错误也要推空数组，才能清掉旧推送端的旧值。
        "collection_errors": _collection_errors(conn),
    }


def build_heartbeat(conn: Any, data_dir: Any) -> dict[str, Any]:
    """每轮心跳：来源状态 + 模型目录快照 + D30 推送计数，不产生事件。

    站点状态页依赖这份心跳保持新鲜；没有新事件时也要每轮推一次（第 4 条）。
    """
    meta: dict[str, Any] = _delivery_meta(conn)
    snapshot = _models_snapshot(conn, data_dir)
    if snapshot:
        meta["models_snapshot"] = snapshot
    return {"events": [], "statuses": _source_statuses(conn), "meta": meta}


def publish_heartbeat(conn: Any, *, data_dir: Any, post: Post | None = None,
                      dry_run: bool = False) -> bool:
    """把心跳推给站点；成功（HTTP 2xx + ok: true）返回 True。"""
    payload = build_heartbeat(conn, data_dir)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    url, _token = ingest_settings()
    if dry_run:
        logger.info(
            "心跳 dry-run：%d 个来源状态，模型快照=%s → %s",
            len(payload["statuses"]),
            "有" if payload["meta"].get("models_snapshot") else "无", url,
        )
        return True
    ok, error, attempt, status, _accepted = _send_ingest(body, post=post, accept=_accept_heartbeat)
    if ok:
        logger.info("心跳成功：%d 个来源状态，HTTP %s", len(payload["statuses"]), status)
        return True
    if attempt == 0:
        logger.error("心跳失败：%s", error)
    else:
        logger.error("心跳失败：%s，尝试 %d 次", error, attempt)
    return False


def _accept_heartbeat(status: object, text: object) -> tuple[bool, str]:
    """心跳没有事件，不能沿用「接收条数 > 0」的判定；ok: true 即成功。"""
    if not _is_http_status(status):
        return False, f"推送实现返回了非法状态码：{status!r}"
    body = text.decode("utf-8", "replace") if isinstance(text, bytes) else _text(text)
    if not 200 <= status < 300:
        return False, f"HTTP {status}：{_brief(body)}"
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return False, f"HTTP {status} 响应不是合法 JSON：{_brief(body)}"
    if not isinstance(data, dict) or data.get("ok") is not True:
        return False, f"HTTP {status} 服务端返回失败：{_brief(body)}"
    return True, ""


def _source_statuses(conn: Any) -> list[dict[str, Any]]:
    rows = {str(row.get("source") or ""): row for row in store.get_source_status(conn)}
    last_events = _last_event_ts(conn)
    now = int(time.time())
    out: list[dict[str, Any]] = []
    for source in config.SOURCE_ORDER:
        row = rows.get(source) or {}
        status = _text(row.get("status")).strip()
        if status not in ("ok", "warn", "error", "unknown"):
            status = "unknown"
        out.append({
            "source": source,
            "label": config.source_label(source),
            "last_checked_ts": _iso_epoch(row.get("updated_at")) or None,
            "last_success_ts": _iso_epoch(row.get("last_ok_at")) or None,
            "last_event_ts": last_events.get(source) or None,
            "status": status,
            "detail": _status_detail(row),
            "updated_ts": now,
        })
    return out


def _status_detail(row: dict[str, Any]) -> str:
    if not row:
        return "还没有巡检记录"
    error = _text(row.get("last_error")).strip()
    if error:
        return _clip(error, 500)
    try:
        detail = json.loads(row.get("detail_json") or "{}")
    except (TypeError, ValueError):
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    disabled = detail.get("disabled")
    if isinstance(disabled, list) and disabled:
        return _clip("未启用：" + "、".join(str(item) for item in disabled[:3]), 500)
    if detail.get("complete") is False:
        return "部分任务未完成"
    return ""


def _last_event_ts(conn: Any) -> dict[str, int]:
    rows = conn.execute(
        "SELECT source, MAX(created_at) AS last FROM events GROUP BY source").fetchall()
    return {str(row["source"]): _iso_epoch(row["last"]) for row in rows}


def _iso_epoch(value: object) -> int:
    raw = _text(value).strip()
    if not raw:
        return 0
    parsed = store.parse_iso(raw)
    if parsed is None:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return max(0, int(parsed.timestamp()))


# P2-19：站点状态页的目录面板与 /healthz 的 catalog_failing 都读这几个字段，
# 字段名与 main 的 watchsite/collect.py:_models_snapshot 保持一致。
CATALOG_TASK_ID = "fingerprint.catalog"
CATALOG_HEALTH_KEY = "publish:catalog_health"
# compare._compare_catalog 的残页保护文案；命中它说明接口只返回了一部分，
# 按 main 的口径记 catalog_incomplete_streak，不算一次失败。
CATALOG_INCOMPLETE_MARK = "残页"


def _catalog_health(conn: Any) -> dict[str, Any]:
    """模型目录检查的连续失败 / 残页保护计数（P2-19）。

    main 把这两个计数写在 webwatch 的 models 状态里；新链路没有那份 state，
    只能从 task_status 推：同一份任务结果（updated_at 相同）只计一次，否则
    每轮心跳都会把同一次失败再数一遍。残页不算失败——main 的
    _apply_catalog_snapshot 也只加 incomplete_streak，不碰 fail_streak。
    """
    stored = _state_json(conn, CATALOG_HEALTH_KEY)
    row = store.get_task_status(conn, CATALOG_TASK_ID) or {}
    status = _text(row.get("status")).strip()
    error = _clip(_text(row.get("error")).strip(), 500)
    stamp = _text(row.get("updated_at")).strip()
    health = {
        "fail_streak": _non_negative(stored.get("fail_streak")),
        "incomplete_streak": _non_negative(stored.get("incomplete_streak")),
        "last_error": _text(stored.get("last_error")).strip(),
        "stamp": _text(stored.get("stamp")).strip(),
    }
    if not stamp or stamp == health["stamp"]:
        return health
    if status == "error" and CATALOG_INCOMPLETE_MARK in error:
        health["incomplete_streak"] += 1
        health["last_error"] = error
    elif status == "error":
        health["fail_streak"] += 1
        health["last_error"] = error or "模型目录检查失败"
    elif status == "ok":
        health["fail_streak"] = 0
        health["incomplete_streak"] = 0
        health["last_error"] = ""
    # warn / unknown（例如没配 API key 的「未启用」）：既不算成功也不算失败，
    # 计数保持原样，只推进 stamp，避免同一份结果被重复计数。
    health["stamp"] = stamp
    try:
        store.state_set(conn, CATALOG_HEALTH_KEY, json.dumps(health, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 计数写不进去只影响 streak 精度，不能带崩心跳
        logger.warning("模型目录健康度写入失败，本轮计数未落盘")
    return health


def _state_json(conn: Any, key: str) -> dict[str, Any]:
    """读本地 state 里的 JSON 对象；缺失 / 坏数据一律当空对象。"""
    return jsonio.parse_json_object(store.state_get(conn, key, ""), {})


def _non_negative(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _catalog_last_change(value: object) -> dict[str, Any] | None:
    """状态页「最近目录变化」：{at, added[], removed[]}，形状与旧链路一致。

    旧链路由 webwatch 把 last_catalog_change 写进 models state；新链路由 compare
    写进指纹目录基线的 meta，这里原样转给站点。没变化过返回 None，站点显示
    「无（与上次相同）」——所以不能填假数据。
    """
    if not isinstance(value, dict):
        return None
    raw_added = value.get("added")
    raw_removed = value.get("removed")
    added = [
        _clip(_text(item).strip(), 120)
        for item in (raw_added if isinstance(raw_added, list) else [])
        if _text(item).strip()
    ][:20]
    removed = [
        _clip(_text(item).strip(), 120)
        for item in (raw_removed if isinstance(raw_removed, list) else [])
        if _text(item).strip()
    ][:20]
    at = _clip(_text(value.get("at")).strip(), 40)
    if not at and not added and not removed:
        return None
    return {"at": at, "added": added, "removed": removed}


def _models_snapshot(conn: Any, data_dir: Any) -> dict[str, Any] | None:
    """从指纹任务的基线里取模型目录与指纹，拼成站点展示的快照。"""
    from . import compare  # 避免 publish 与 compare 在模块加载期互相牵连

    catalog = compare.Baseline("fingerprint.catalog", data_dir).load()
    probes_baseline = compare.Baseline("fingerprint.fp", data_dir).load()
    # 即使这一轮还没有目录，也要先把失败 / 残页计数维护起来：站点状态页靠它
    # 判断「目录连续挂了几次」，healthz 的 catalog_failing 阈值是 3 次。
    health = _catalog_health(conn)
    models = [str(item) for item in (catalog.get("models") or []) if str(item).strip()]
    probes = probes_baseline.get("probes")
    if not isinstance(probes, dict):
        probes = {}
    model_ids = list(dict.fromkeys(models + [str(key) for key in probes]))
    checked_at = (store.state_get(conn, "last_run:fingerprint.catalog", "")
                  or store.state_get(conn, "last_run:fingerprint.fp", ""))
    if not model_ids or not checked_at:
        # 空快照不能覆盖线上已有的完整目录；站点会保留上一份。
        return None
    fp_checked_at = store.state_get(conn, "last_run:fingerprint.fp", "")
    first_seen = catalog.meta.get("first_seen")
    if not isinstance(first_seen, dict):
        first_seen = {}
    catalog_set = set(models)
    rows = [
        {
            "id": model,
            "fingerprint": _text(probes.get(model)).strip(),
            "fingerprint_checked_at": fp_checked_at if probes.get(model) else "",
            "first_seen": _text(first_seen.get(model)).strip(),
            "in_catalog": model in catalog_set,
        }
        for model in model_ids[:MAX_MODELS_SNAPSHOT]
    ]
    return {
        "checked_at": checked_at,
        # P2-19：main 的快照同时给 catalog_checked_at（与 checked_at 同义），
        # 新消费方不用猜旧字段的含义。
        "catalog_checked_at": checked_at,
        "catalog_available": bool(models),
        # 状态页目录面板「连续失败 / 残页保护 / 脱敏错误」与 healthz 都读这三个
        # 字段；main 的 watchsite/collect.py 用同样的名字透传。
        "catalog_last_error": health["last_error"],
        "catalog_fail_streak": health["fail_streak"],
        "catalog_incomplete_streak": health["incomplete_streak"],
        "models": rows,
        "last_change": _catalog_last_change(catalog.meta.get("last_change")),
    }


def _is_http_status(value: object) -> bool:
    """bool 是 int 的子类，不能当状态码。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _accept_result(status: object, text: object) -> tuple[int, str]:
    """解释 post 的返回：返回 (接收条数, 失败原因)；接收 0 条时原因必须可读。"""
    if not _is_http_status(status):
        return 0, f"推送实现返回了非法状态码：{status!r}"
    body = text.decode("utf-8", "replace") if isinstance(text, bytes) else _text(text)
    if not 200 <= status < 300:
        return 0, f"HTTP {status}：{_brief(body)}"
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return 0, f"HTTP {status} 响应不是合法 JSON：{_brief(body)}"
    if not isinstance(data, dict):
        return 0, f"HTTP {status} 响应不是 JSON 对象：{_brief(body)}"
    if data.get("ok") is not True:
        return 0, f"HTTP {status} 服务端返回失败：{_brief(body)}"

    raw_count = data.get("event_count", data.get("accepted"))
    try:
        accepted = int(raw_count)
    except (TypeError, ValueError):
        accepted = 0
    if accepted > 0:
        return accepted, ""

    reason = ""
    rejected = data.get("rejected")
    if isinstance(rejected, list) and rejected:
        first = rejected[0]
        if isinstance(first, dict):
            reason = _text(first.get("reason")).strip()
        elif isinstance(first, str):
            reason = first.strip()
    message = f"HTTP {status} 服务端接收 0 条"
    if reason:
        message += f"：{reason}"
    return 0, message


def _retryable_status(status: object) -> bool:
    """5xx 与 429 重试；其余 4xx（含 413）与 2xx 拒收都不重试。

    429 是站点限流（每分钟 30 次 ingest），不是内容问题：等窗口重置就能成功。
    413 是 payload 超过站点 4MB 上限，重试也不会变小，按永久失败处理。
    """
    return _is_http_status(status) and (500 <= status < 600 or status == 429)


def _retry_after_seconds(value: object) -> float | None:
    """Retry-After 的秒数形式；HTTP 日期形式或坏值一律返回 None（用默认等待）。"""
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return max(0.0, seconds)


def _brief(value: object, limit: int = 300) -> str:
    text = re.sub(r"\s+", " ", _text(value)).strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _redact(text: str, token: str) -> str:
    """错误信息可能来自异常 / 服务端回显；token 绝不能进日志。"""
    if token:
        return text.replace(token, "[REDACTED]")
    return text


# ---------------------------------------------------------------- 真实 HTTP


def _post_json(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str, str | None]:
    """生产实现：POST 一次，返回 (status, text, Retry-After)。

    Retry-After 只在 429 等限流响应里有值；连接错误向上抛给重试。
    """
    _validate_ingest_url(url)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    retry_after: str | None = None
    try:
        with net.OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
            status = int(getattr(response, "status", 0) or 0)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        try:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
        except Exception:  # noqa: BLE001 - 读响应体失败不影响状态码分类
            raw = b""
        finally:
            exc.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        # 超长响应按无效处理：不把上游的任意大文本带进日志 / 内存。
        return status, "", retry_after
    return status, raw.decode("utf-8", "replace"), retry_after


def _validate_ingest_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise ValueError("INGEST_URL 必须是 https://")
    host = (parts.hostname or "").lower()
    if host not in _allowed_ingest_hosts():
        raise ValueError(
            f"INGEST_URL 主机必须是 {DEFAULT_INGEST_HOST} 或 {INGEST_ALLOWED_HOST_ENV} 里的域名")
    if parts.port not in (None, 443):
        raise ValueError("INGEST_URL 端口必须是 443")
    if parts.username or parts.password:
        raise ValueError("INGEST_URL 不允许包含账号密码")
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError("INGEST_URL 含控制字符")


def _allowed_ingest_hosts() -> set[str]:
    hosts = {DEFAULT_INGEST_HOST}
    raw = os.environ.get(INGEST_ALLOWED_HOST_ENV, "")
    hosts.update(item.strip().lower() for item in raw.split(",") if item.strip())
    return hosts
