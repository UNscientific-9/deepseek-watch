"""六个来源的唯一配置。新增 / 修改来源只改这里。

口径（2026-12-01）：
  - D13：频率保持现状。文档站 / Chat / Platform / 模型目录 5 分钟；
    Harness 页面 / 手机 App / 模型指纹 30 分钟。
  - 来源是硬枚举，不能多也不能少：docs | chat | platform | harness | app | fingerprint。
  - 一个来源可以有多个「任务」(task)，每个任务有自己的间隔、白名单、比对方式。

字段说明 —— 写 compare.py 只看这一节就够：

| 字段 | 含义 |
|---|---|
| id | 任务 id，形如 docs.pages，必须以所属来源开头 |
| label | 人话名称，进日志与状态页 |
| interval_seconds | 隔多久真跑一次（D13） |
| compare | 比对方式，取值见 COMPARE_KINDS。**不要和 rules 的信号 kind 混用** |
| allowed_hosts | 这个任务允许抓的域名（安全边界） |
| url / sitemap / extra_pages | 抓哪些页面 |
| banner_url | 公告接口的地址构造函数（拿 did 拼 URL；D28：优先走站点自身接口） |
| max_assets | 单页最多解析几个引用资源；0 = 不解析，None = 全部 |
| sitemap_may_be_index | sitemap 可能是 sitemapindex，需要递归抓子 sitemap |
| api | 需要密钥的接口（host / path / method / auth / key_env / paid） |
| missing_key | 没配密钥时怎么办：skip = 跳过（不算失败，D28） |
| channels | 应用商店渠道，含 method（GET/HEAD）与 gives_version |
| url / full_url | npm 两档：url 是轻量的 dist-tags（每轮），full_url 是全量元数据（按 full_interval_seconds） |

这里只有数据，没有逻辑；不联网、不读库，可以单独跑测试。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import quote, urlencode

# ---------------------------------------------------------------- 站点

SITE_NAME = "DeepSeek 观测站"
SITE_URL = "https://deepseek-watch.pages.dev"

# ---------------------------------------------------------------- 来源硬枚举

SOURCE_ORDER = ("docs", "chat", "platform", "harness", "app", "fingerprint")
SOURCE_LABEL = {
    "docs": "官方文档",
    "chat": "Chat 网页",
    "platform": "Platform 控制台",
    "harness": "Harness",
    "app": "手机 App",
    "fingerprint": "模型指纹",
}

# 比对方式（compare.py 按这个分派）。刻意叫 compare，不叫 kind：
# rules.py 里的 kind 是「信号类型」，两套词表混用会让级别静默降级。
COMPARE_KINDS = (
    "page",           # 页面正文 + HTML + 引用资源
    "asset",          # 页面 HTML + 资源清单 + 资源内容（前端包）
    "release",        # GitHub 发版清单（新 tag）
    "npm",            # npm 两档：dist-tags 每轮 + 全量元数据按间隔
    "commits",        # 仓库提交有没有更新（只报有没有，不报数量，D33）
    "desktop",        # 桌面端更新清单（版本号 + 官方下载链接，D32）
    "app",            # 应用商店版本号（苹果 / 安卓分开，D31）
    "catalog",        # 模型目录（增删）
    "fingerprint",    # 模型指纹（后端换模型）
    "balance",        # 余额采样
    "model_versions", # 价格页上的模型版本（rules.model_version_change 的生产者）
)

# ---------------------------------------------------------------- 抓取参数

FETCH_TIMEOUT = 20.0
FETCH_RETRIES = 2
FETCH_MAX_BYTES = 16 * 1024 * 1024
FETCH_MAX_REDIRECTS = 5
# 整轮抓取的时间预算：必须在 systemd TimeoutStartSec 之前收手，否则整轮被 SIGTERM
# 打断、结果没落盘（D25 的跨轮续跑就失去基础）。
ROUND_BUDGET_SECONDS = int(os.environ.get("PIPELINE_ROUND_BUDGET", "240"))

USER_AGENT = f"deepseek-watch/2.0 (+{SITE_URL})"

# 200 响应也可能是验证码 / 维护页；命中这些特征按「没抓到」处理（D15）。
CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
    "checking your browser before accessing",
    "cf-browser-verification",
    "cf-challenge",
    "ddos protection by",
    "please enable cookies",
    "access denied",
    "request blocked",
)

# ---------------------------------------------------------------- 数据目录

EVIDENCE_DIRNAME = "evidence"
DB_FILENAME = "pipeline.sqlite3"

# 证据保留（D39）：最近 30 个版本、总量上限 2 GB，超出按时间淘汰最旧。
EVIDENCE_KEEP_VERSIONS = 30
EVIDENCE_MAX_BYTES = 2 * 1024 * 1024 * 1024

# 巡检记录保留（第 6 条）：每轮每个任务一行、带逐对象明细，不清理约 3.5 MB/天。
CYCLE_RETENTION_DAYS = 30


def _default_data_dir() -> Path:
    env = os.environ.get("PIPELINE_DATA_DIR", "").strip()
    if env:
        return Path(env)
    if os.name == "nt":
        # Windows 上 POSIX 绝对路径会被解析成「当前盘符根 + /var/lib/...」，
        # 本地忘了传 --data-dir 就会往 E:\var\lib\... 写数据。默认落仓库内部。
        return Path(__file__).resolve().parents[1] / ".pipeline-data"
    return Path("/var/lib/deepseek-watch")


DEFAULT_DATA_DIR = _default_data_dir()
EVIDENCE_DIR = DEFAULT_DATA_DIR / EVIDENCE_DIRNAME

# 旧版前端正文的唯一来源，**只读**。不能从 DEFAULT_DATA_DIR 派生：
# 新系统自己的数据目录里没有历史快照，派生出的是个空目录。
LEGACY_BUNDLE_VAULT_DIR = Path(os.environ.get(
    "PIPELINE_BUNDLE_VAULT", "/var/lib/private/deepseek-webwatch/bundle-vault"))


# "C:" / "C:\" / "C:foo"：盘符根或盘符相对路径，拼出来的路径位置不确定。
_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![/\\])")


def looks_like_drive_root(path: str | Path) -> bool:
    """Windows 上把 POSIX 绝对路径当本地路径用，会落到盘符根（如 E:\\var\\lib）。"""
    if os.name != "nt":
        return False
    text = str(path).strip()
    if text.startswith("/"):
        return True
    if _DRIVE_RELATIVE_RE.match(text):
        # "C:" 不是绝对路径，但它会拼出「C 盘当前目录」这种没法预期的位置。
        return True
    candidate = Path(path)
    return candidate.is_absolute() and len(candidate.parts) <= 2


def resolve_data_dir(explicit: str | Path | None = None) -> Path:
    """取数据目录的唯一入口：显式 > 环境变量 > 平台默认；盘符根一律拒绝。"""
    target = Path(explicit) if explicit else DEFAULT_DATA_DIR
    if looks_like_drive_root(target):
        raise ValueError(
            f"数据目录 {target} 会落到盘符根，请显式传 --data-dir 或设置 PIPELINE_DATA_DIR")
    return target


# ---------------------------------------------------------------- 六、模型指纹 / 目录 / 余额

API_HOST = "api.deepseek.com"
API_TIMEOUT = 20.0
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL_CATALOG_PATH = "/models"
BALANCE_PATH = "/user/balance"
CHAT_PATH = "/chat/completions"
FIM_PATH = "/beta/completions"
# 单轮付费探测的硬上限（逻辑请求数），防止模型列表异常时打爆账单。
MAX_PAID_REQUESTS_PER_ROUND = 12
MAX_PROBE_MODELS = 8

# 已知的 system_fingerprint 明文（官方 2026-08-13 起返回的是它的 MD5）。
# 没有这张表，AI 只能看到一串 MD5，说不出「以前是哪个、现在换成哪个」（D0-2）。
# 新值未收录时原样显示摘要，**不猜测**。
FP_PLAINTEXTS = (
    "fp_a18b46594c_prod0820_fp8_kvcache_20260402_fp",
    "fp_v4pro_20260812_prod0820_fp8_kvcache_20260402_fp",
    "fp_v41f_0908_prod0820_fp8_kvcache_20260402_fp",
    "fp_dsv41f_0910_prod0820_fp8_kvcache_20260402_fp",
    "fp_dsv41f_1017_prod0820_fp8_kvcache_20260402_fp",
)

# 价格页（末尾斜杠不能省：无斜杠会回退到「Your First API Call」页面）。
PRICING_PAGE_URL = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"

# ---------------------------------------------------------------- 四、DSH 软件更新

DSH_GITHUB_API = "https://api.github.com"
DSH_GITHUB_REPO = "deepseek-ai/deepseek-harness"
DSH_NPM_REGISTRY = "https://registry.npmjs.org"
DSH_NPM_PACKAGE = "@deepseek-ai/dsh"
DSH_DESKTOP_FEED_ROOT = "https://download.deepseek.com/dsh-desk/feeds"
DSH_DESKTOP_FEEDS = (
    ("win-x64", "stable", "stable.yml"),
    ("win-x64", "nightly", "nightly.yml"),
    ("mac-arm64", "stable", "stable-mac.yml"),
    ("mac-arm64", "nightly", "nightly-mac.yml"),
)
DSH_ALLOWED_HOSTS = ("api.github.com", "registry.npmjs.org", "download.deepseek.com")

# 轮询取满一页：只取 10 条会把更早的 release 永久挡在第一页之外（漏报）。
RELEASE_PAGE_SIZE = 100
COMMITS_PAGE_SIZE = 100
# npm 两档：dist-tags 只有几百字节，每轮都抓；全量元数据 377KB，低频抓。
# 只靠 dist-tags 会漏掉同一小时内连发的中间版本，所以全量那一档必须有。
NPM_METADATA_INTERVAL_SECONDS = int(os.environ.get("PIPELINE_NPM_METADATA_INTERVAL", "3600"))

# ---------------------------------------------------------------- 五、手机 App（D31）

APP_IOS_APP_ID = "6737597349"
APP_IOS_URL = "https://apps.apple.com/cn/app/id6737597349"
APP_TENCENT_URL = "https://sj.qq.com/appdetail/com.deepseek.chat"
APP_XIAOMI_URL = "https://app.mi.com/details?id=com.deepseek.chat"
APP_APK_URL = "https://download.deepseek.com/apk/deepseek.apk"
APP_PLATFORMS = ("ios", "android")

# ---------------------------------------------------------------- 抓取白名单
#
# 刻意逐个写子域，不写裸域 deepseek.com：裸域会让 *.deepseek.com 全部放行，
# 白名单就失去「逐域精确」的意义。少写一个只会让那个资源抓失败（会在状态页标红，
# 不会静默变成「没变化」）。

DOCS_HOSTS = ("api-docs.deepseek.com", "www.deepseek.com", "cdn.deepseek.com")
FRONTEND_HOSTS = (
    "chat.deepseek.com",
    "platform.deepseek.com",
    "www.deepseek.com",
    "cdn.deepseek.com",
    "fe-static.deepseek.com",
)
APP_ALLOWED_HOSTS = ("apps.apple.com", "sj.qq.com", "app.mi.com", "download.deepseek.com")

# ---------------------------------------------------------------- URL 构造（唯一一处）
#
# 这些地址的拼法都有坑（少一段平台目录就 404、@scope/name 要整体编码），
# 所以只在这里拼，别在别处手搓字符串。**定义在 SOURCES 之前**，任务里直接调用：
# 再也不需要「先写占位、回头按 task id 改字典」那种漏改就静默没 URL 的写法。

def desktop_feed_urls() -> tuple[tuple[str, str, str], ...]:
    """(平台, 渠道, 清单完整 URL)。清单按「根目录/平台/文件名」组织。"""
    return tuple(
        (platform, channel, f"{DSH_DESKTOP_FEED_ROOT}/{platform}/{filename}")
        for platform, channel, filename in DSH_DESKTOP_FEEDS
    )


def platform_banner_url(did: str) -> str:
    """Platform 公告接口。必须带 did + scope=banner，否则只返回无关开关。

    did 是随机 UUID，由我们自己生成并存进基线：服务端可能按 did 做灰度，
    每轮换新 did 会让同一批公告看起来天天在变。
    """
    return PLATFORM_BANNER_API + "?" + urlencode(
        {"did": did, "scope": PLATFORM_BANNER_SCOPE})


def github_releases_url(page: int = 1, per_page: int = RELEASE_PAGE_SIZE) -> str:
    return (f"{DSH_GITHUB_API}/repos/{DSH_GITHUB_REPO}/releases"
            f"?per_page={int(per_page)}&page={int(page)}")


def github_commits_url(per_page: int = COMMITS_PAGE_SIZE) -> str:
    return f"{DSH_GITHUB_API}/repos/{DSH_GITHUB_REPO}/commits?per_page={int(per_page)}"


def _npm_package_path() -> str:
    # npm 的 scope 包要整体 URL 编码：@deepseek-ai/dsh -> %40deepseek-ai%2Fdsh
    return quote(DSH_NPM_PACKAGE, safe="")


def npm_metadata_url() -> str:
    return f"{DSH_NPM_REGISTRY}/{_npm_package_path()}"


def npm_dist_tags_url() -> str:
    return f"{DSH_NPM_REGISTRY}/-/package/{_npm_package_path()}/dist-tags"


# ---------------------------------------------------------------- 六个来源

DOCS_SITEMAP = "https://api-docs.deepseek.com/zh-cn/sitemap.xml"
# 官网中文首页不在文档站 sitemap 里，单独盯。
DOCS_EXTRA_PAGES = ("https://www.deepseek.com/zh/",)
PLATFORM_BANNER_API = "https://platform.deepseek.com/api/v0/client/settings"
# 实测（2026-12-01）：不带 scope=banner 只返回无关开关，带 did 才按身份返回公告。
PLATFORM_BANNER_SCOPE = "banner"
# 指纹探测的种子模型。基线里的模型集合只许「只增不减」：探到哪个就记哪个，
# 探不到也不许从集合里删——否则一次网络抖动就把模型永久从监控里抹掉。
FINGERPRINT_SEED_MODELS = ("deepseek-chat", "deepseek-reasoner")

_API_AUTH = "api_key"


def _api(path: str, *, method: str = "GET", paid: bool = False, **extra) -> dict:
    return {"host": API_HOST, "path": path, "method": method, "auth": _API_AUTH,
            "key_env": API_KEY_ENV, "paid": paid, **extra}


SOURCES = {
    "docs": {
        "id": "docs",
        "name": SOURCE_LABEL["docs"],
        "tasks": (
            {
                "id": "docs.pages",
                "label": "文档站全部页面 + 官网首页",
                "interval_seconds": 300,
                "compare": "page",
                "allowed_hosts": DOCS_HOSTS,
                "sitemap": DOCS_SITEMAP,
                "sitemap_may_be_index": True,
                "extra_pages": DOCS_EXTRA_PAGES,
                "max_assets": None,
            },
        ),
    },
    "chat": {
        "id": "chat",
        "name": SOURCE_LABEL["chat"],
        "tasks": (
            {
                "id": "chat.page",
                "label": "Chat 网页",
                "interval_seconds": 300,
                "compare": "asset",
                "allowed_hosts": FRONTEND_HOSTS,
                "url": "https://chat.deepseek.com/",
                "max_assets": None,
            },
        ),
    },
    "platform": {
        "id": "platform",
        "name": SOURCE_LABEL["platform"],
        "tasks": (
            {
                "id": "platform.page",
                "label": "Platform 控制台",
                "interval_seconds": 300,
                "compare": "asset",
                "allowed_hosts": FRONTEND_HOSTS,
                "url": "https://platform.deepseek.com/",
                # JS 渲染但公开：优先走站点自身数据接口（D28）。
                # 页面本身是空壳（实测可见正文 0 字），公告只能从这个接口拿。
                "banner_url": platform_banner_url,
                "max_assets": None,
            },
        ),
    },
    "harness": {
        "id": "harness",
        "name": SOURCE_LABEL["harness"],
        "tasks": (
            {
                "id": "harness.page",
                "label": "Harness 宣传页",
                "interval_seconds": 1800,
                "compare": "page",
                "allowed_hosts": FRONTEND_HOSTS,
                "url": "https://www.deepseek.com/harness/",
                # 现状就是不抓宣传页的资源，保持不动。
                "max_assets": 0,
            },
            {
                "id": "harness.release",
                "label": "DSH 发版（GitHub release）",
                "interval_seconds": 300,
                "compare": "release",
                "allowed_hosts": DSH_ALLOWED_HOSTS,
                "url": github_releases_url(),
            },
            {
                "id": "harness.npm",
                "label": "DSH 发版（npm 版本号 + 全量元数据）",
                "interval_seconds": 300,
                # npm 和 GitHub releases 是两件不相干的事，用不同的比对方式分派，
                # 不再在一个 handler 里按「有没有 poll_url」二次分叉。
                "compare": "npm",
                "allowed_hosts": DSH_ALLOWED_HOSTS,
                "url": npm_dist_tags_url(),
                "full_url": npm_metadata_url(),
                "full_interval_seconds": NPM_METADATA_INTERVAL_SECONDS,
            },
            {
                "id": "harness.commits",
                "label": "DSH 仓库提交",
                "interval_seconds": 300,
                "compare": "commits",
                "allowed_hosts": DSH_ALLOWED_HOSTS,
                "url": github_commits_url(),
                "per_page": COMMITS_PAGE_SIZE,
            },
            {
                "id": "harness.desktop",
                "label": "DSH 桌面客户端",
                "interval_seconds": 300,
                "compare": "desktop",
                "allowed_hosts": DSH_ALLOWED_HOSTS,
                "feeds": desktop_feed_urls(),
            },
        ),
    },
    "app": {
        "id": "app",
        "name": SOURCE_LABEL["app"],
        "tasks": (
            {
                "id": "app.versions",
                "label": "手机 App 版本",
                "interval_seconds": 1800,
                "compare": "app",
                "allowed_hosts": APP_ALLOWED_HOSTS,
                # method 必须是 HEAD 的渠道：官方安装包 22.4 MB，GET 必然撞上限。
                "channels": (
                    # version_pattern 按商店实测写死：三家商店的页面结构完全不同，
                    # 通用正则会被页面自身构建号（如 App Store 的 2646.1.0）或
                    # 商店客户端版本（应用宝自己的 9.3.1）骗走。
                    {"platform": "ios", "channel": "app-store", "url": APP_IOS_URL,
                     "method": "GET", "gives_version": True,
                     "version_pattern": r"版本\s*(\d+\.\d+(?:\.\d+)?)"},
                    {"platform": "android", "channel": "tencent", "url": APP_TENCENT_URL,
                     "method": "GET", "gives_version": True,
                     "version_pattern":
                         r"AppInfo_version[^>]*>\s*V?(?:<!--\s*-->)?\s*(\d+\.\d+(?:\.\d+)?)"},
                    {"platform": "android", "channel": "xiaomi", "url": APP_XIAOMI_URL,
                     "method": "GET", "gives_version": True,
                     "version_pattern":
                         r"版本号\s*</div>\s*<div[^>]*>\s*(\d+\.\d+(?:\.\d+)?)"},
                    # 官方包只提供「这个版本又更新了一次」的时间参考，不出独立版本事件。
                    {"platform": "android", "channel": "official-apk", "url": APP_APK_URL,
                     "method": "HEAD", "gives_version": False},
                ),
            },
        ),
    },
    "fingerprint": {
        "id": "fingerprint",
        "name": SOURCE_LABEL["fingerprint"],
        "tasks": (
            {
                "id": "fingerprint.catalog",
                "label": "模型目录",
                "interval_seconds": 300,
                "compare": "catalog",
                "allowed_hosts": (API_HOST,),
                "api": _api(MODEL_CATALOG_PATH),
                # 没配 key 算「跳过」，不算失败（也不许显示成正常，D8）。
                "missing_key": "skip",
            },
            {
                "id": "fingerprint.fp",
                "label": "模型指纹",
                "interval_seconds": 1800,
                "compare": "fingerprint",
                "allowed_hosts": (API_HOST,),
                "api": _api(
                    FIM_PATH, method="POST", paid=True,
                    fallback_path=CHAT_PATH,
                    max_models=MAX_PROBE_MODELS,
                    max_paid_requests_per_round=MAX_PAID_REQUESTS_PER_ROUND,
                ),
                "missing_key": "skip",
            },
            {
                "id": "fingerprint.balance",
                "label": "余额采样",
                "interval_seconds": 600,
                "compare": "balance",
                "allowed_hosts": (API_HOST,),
                "api": _api(BALANCE_PATH),
                "missing_key": "skip",
            },
            {
                "id": "fingerprint.versions",
                "label": "价格页模型版本",
                "interval_seconds": 1800,
                "compare": "model_versions",
                "allowed_hosts": ("api-docs.deepseek.com",),
                "url": PRICING_PAGE_URL,
            },
        ),
    },
}

# 源级白名单 = 各任务并集（只是给调用方一个总览；真正生效的永远是任务级白名单）。
for _source in SOURCES.values():
    _source["allowed_hosts"] = tuple(dict.fromkeys(
        host for _t in _source["tasks"] for host in _t["allowed_hosts"]))

ALL_SOURCES = tuple(SOURCES)
ALL_TASKS = tuple((sid, task) for sid in SOURCE_ORDER for task in SOURCES[sid]["tasks"])
TASK_IDS = tuple(task["id"] for _sid, task in ALL_TASKS)


def source(source_id: str) -> dict:
    """按 id 取来源定义；返回副本，改它不会污染全局配置。"""
    try:
        src = SOURCES[source_id]
    except KeyError:
        raise KeyError(f"未知来源 {source_id!r}，只允许 {SOURCE_ORDER}") from None
    return {**src, "tasks": tuple(dict(t) for t in src["tasks"])}


def tasks_for(source_id: str) -> tuple[dict, ...]:
    return tuple(dict(t) for t in source(source_id)["tasks"])


def task(task_id: str) -> dict:
    """按任务 id（如 'harness.release'）取任务定义；返回副本。"""
    for _sid, item in ALL_TASKS:
        if item["id"] == task_id:
            return dict(item)
    raise KeyError(f"未知任务 {task_id!r}，只允许 {TASK_IDS}")


# ---------------------------------------------------------------- AI 判读网关（D6）

# 唯一 AI 终审出口：本地 AI 网关。路由组 / token / 上游额度
# 属于部署配置，只从环境变量读，代码里不写死。
# 没配 token 时按「网关不鉴权」处理：请求里不加 x-api-key，也不拼空字符串。
PIPELINE_JUDGE_URL = (os.environ.get("PIPELINE_JUDGE_URL")
                   or "http://127.0.0.1:3425").strip()
PIPELINE_JUDGE_MODEL = (os.environ.get("PIPELINE_JUDGE_MODEL")
                      or "your-model-id").strip()
PIPELINE_JUDGE_TOKEN_ENV = "PIPELINE_JUDGE_TOKEN"
JUDGE_TIMEOUT = 180.0
# 首次尝试之外的额外重试次数；总尝试次数 = 1 + JUDGE_RETRIES。
JUDGE_RETRIES = 1
# 单条事件最多判读多少轮；超过后停止自动重试，避免每 5 分钟重复付费调用。
JUDGE_MAX_ATTEMPTS = int(os.environ.get("PIPELINE_JUDGE_MAX_ATTEMPTS", "5"))
