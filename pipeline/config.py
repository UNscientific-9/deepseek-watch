"""六个来源的唯一配置。新增 / 修改来源只改这里。

页面、App 商店渠道、桌面更新 feed 这类「监控对象清单」在
pipeline/monitoring/catalog.json；本文件保留静态任务定义与公开访问器，
由 apply_catalog() 在 import 期把清单注入。

口径（2026-12-01）：
  - D13：文档站 / Chat / Platform / 模型目录 5 分钟；Harness 页面 / 手机 App 30 分钟。
    模型指纹常态 10 分钟，发现变化后 2 小时热窗内 5 分钟一轮；
    多观测点默认平时轮流（每轮一个）、热窗并发，见 PIPELINE_FINGERPRINT_OBSERVER_MODE。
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
| mirror | 是否解析主脚本运行时清单（镜像方案）：True 时把按需 chunk 一并纳入 |
| i18n_packs | 是否核对懒加载语言包（Next.js 站点）：True 时按块号解清单、抓原文进证据 |
| sitemap_may_be_index | sitemap 可能是 sitemapindex，需要递归抓子 sitemap |
| api | 需要密钥的接口（host / path / method / auth / key_env / paid） |
| missing_key | 没配密钥时怎么办：skip = 跳过（不算失败，D28） |
| channels | 应用商店渠道，含 method（GET/HEAD）与 gives_version |
| url / full_url | npm 两档：url 是轻量的 dist-tags（每轮），full_url 是全量元数据（按 full_interval_seconds） |

这里只有数据与结构组装；不联网、不读库，但会读取同包的监控清单文件。
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

from .monitoring import apply_catalog, load_catalog

# 这些任务字段只影响「多久跑一次 / 怎么显示 / 用什么凭证」，不改变比对结果，
# 因此不参与口径指纹（见 contract.py）。递归生效：任务里嵌套的 channels / api
# 字典同样适用。放在 config 而不是 contract 里——这里才是「字段是什么」的唯一
# 真相，新增字段时在字段表旁边就能决定它算不算口径。
CONTRACT_IGNORED_KEYS = frozenset({
    "id", "label", "name", "interval_seconds", "full_interval_seconds",
    "missing_key", "key_env", "auth", "paid", "max_paid_requests_per_round",
    "retries", "backoff",
    # 每个任务自己的时间份额下限（budget_seconds）：只决定「能抓多久」，不改变
    # 比什么、比出什么。放进指纹等于调一次预算就要迁移一遍基线，得不偿失。
    "budget_seconds",
    # 页面清单的增删由 page handler 的 config_pages 机制专门处理（新增不报、
    # 摘掉不报 gone，见 compare._compare_page / R4）；不放进口径指纹，
    # 否则每次加/减一个监控页都要走全量迁移，反而增加误操作面。
    "extra_pages", "exclude_pages",
    # 只标记这个任务由清单管理，不参与比对口径；contract.snapshot 用它判断是否
    # 要把 allowed_hosts 从口径里剥掉（清单任务加监控域名不该走 D50 迁移）。
    "catalog_managed",
})


def _env_int(name: str, default: int) -> int:
    """读整数环境变量：空值 / 纯空白按「没配置」用默认值。

    以前直接 int(os.environ.get(...))：env 里写成 `PIPELINE_ROUND_BUDGET=` 会让
    import 期 int("") 抛错，六个来源全停（review.md 2026-12-07 登记项）。
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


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


def source_label(source: object, *, with_id: bool = False) -> str:
    """来源中文名；未知来源原样返回，空值按「未知来源」。

    with_id=True 时追加「（来源 id）」，供日志 / 自检同时看到中文名与 id。
    """
    key = str(source or "")
    label = SOURCE_LABEL.get(key, key or "未知来源")
    return label + "（" + key + "）" if with_id else label

# ---------------------------------------------------------------- 六个检查功能开关
#
# 2026-12-04 用户要求：六个检查功能分别做成可开关配置，不改代码就能停掉某一个
# （比如暂时不花钱探指纹、或者某个来源一直抓不到先关掉）。
#
# 写法：PIPELINE_DISABLED_SOURCES=app,fingerprint（逗号或空格分隔，大小写不敏感）。
# 关闭 = 该来源名下所有任务不再被调度：不抓、不比对、不判读、不出事件；
# 基线 / 证据 / 事件原样保留，重新打开后从上次基线继续比。
# 注意：关闭期间「没看」不等于「没变化」——重新打开后的第一轮会把这段空档里
# 的变化按正常流程报出来，这是预期行为，不是补报错误。
# 写错来源名在 import 阶段直接报错：宁可起不来，也不要静默关错一个来源。
SOURCE_SWITCH_ENV = "PIPELINE_DISABLED_SOURCES"

# 指纹付费探针总开关（catalog / fp / balance 三项）。
# 默认关闭：没配 key 或不想产生付费调用时，三项只记「未启用」，不抓、不花钱。
# 打开条件：环境里同时有 DEEPSEEK_API_KEY（可直接复用老站 /opt/deepseek-webwatch/env
# 里的同名 key），然后设 PIPELINE_FINGERPRINT_ENABLED=1。
# 价格页不在此开关内：它由 docs.pages 按普通页面监控（2026-12-11 起不再单独建
# fingerprint.versions 任务，避免同一页抓两遍、出一对重复事件）。
FINGERPRINT_SWITCH_ENV = "PIPELINE_FINGERPRINT_ENABLED"
_FINGERPRINT_TRUE = frozenset({"1", "true", "yes", "on"})


def parse_env_flag(raw: str) -> bool:
    """把 1/true/yes/on 解析为 True；其余（含空）为 False。"""
    return str(raw or "").strip().lower() in _FINGERPRINT_TRUE


def fingerprint_probe_enabled() -> bool:
    """指纹付费探针是否开启（默认关闭）。"""
    return parse_env_flag(os.environ.get(FINGERPRINT_SWITCH_ENV, ""))


# 指纹观测点模式开关（多把 key 怎么轮）：
#   auto（默认）—— 平常轮流（每轮只探一个观测点，按名单顺序轮）；发现变化后 2 小时热窗内并发（全部观测点都探）。
#   concurrent —— 全程并发：每轮所有观测点都探。
#   rotate —— 全程轮流：热窗内也只探一个。
# 只影响每轮探哪些观测点，不改频率（10 分钟常态 / 5 分钟热窗）与比对口径。
FINGERPRINT_OBSERVER_MODE_ENV = "PIPELINE_FINGERPRINT_OBSERVER_MODE"
FINGERPRINT_OBSERVER_MODE_AUTO = "auto"
FINGERPRINT_OBSERVER_MODE_CONCURRENT = "concurrent"
FINGERPRINT_OBSERVER_MODE_ROTATE = "rotate"
FINGERPRINT_OBSERVER_MODES = (
    FINGERPRINT_OBSERVER_MODE_AUTO,
    FINGERPRINT_OBSERVER_MODE_CONCURRENT,
    FINGERPRINT_OBSERVER_MODE_ROTATE,
)


def parse_fingerprint_observer_mode(raw: object) -> str:
    """解析观测点模式：空 = auto；未知值直接报错，不能静默当默认。"""
    text = str(raw or "").strip().lower()
    if not text:
        return FINGERPRINT_OBSERVER_MODE_AUTO
    aliases = {"自动": FINGERPRINT_OBSERVER_MODE_AUTO,
               "并发": FINGERPRINT_OBSERVER_MODE_CONCURRENT,
               "轮流": FINGERPRINT_OBSERVER_MODE_ROTATE}
    text = aliases.get(text, text)
    if text not in FINGERPRINT_OBSERVER_MODES:
        raise ValueError(
            FINGERPRINT_OBSERVER_MODE_ENV + " 只能是 "
            + " / ".join(FINGERPRINT_OBSERVER_MODES) + "，收到 " + repr(raw))
    return text


def fingerprint_observer_mode() -> str:
    return parse_fingerprint_observer_mode(os.environ.get(FINGERPRINT_OBSERVER_MODE_ENV, ""))


def parse_disabled_sources(raw: str) -> tuple[str, ...]:
    """把 PIPELINE_DISABLED_SOURCES 解析成来源 id 元组；未知来源直接报错。"""
    items = [item.strip().lower() for item in re.split(r"[,\s]+", raw or "") if item.strip()]
    unknown = [item for item in items if item not in SOURCE_ORDER]
    if unknown:
        raise ValueError(
            f"{SOURCE_SWITCH_ENV} 里有未知来源 {unknown}，只允许 {list(SOURCE_ORDER)}")
    return tuple(dict.fromkeys(items))


DISABLED_SOURCES = parse_disabled_sources(os.environ.get(SOURCE_SWITCH_ENV, ""))


def source_enabled(source_id: str) -> bool:
    """这个检查功能是否开启（默认六个全开）。"""
    return source_id not in DISABLED_SOURCES


def enabled_sources() -> tuple[str, ...]:
    """当前开启的来源，顺序与 SOURCE_ORDER 一致。"""
    return tuple(source_id for source_id in SOURCE_ORDER if source_enabled(source_id))

# 比对方式（compare.py 按这个分派）。刻意叫 compare，不叫 kind：
# 信号里的 kind 是「信号类型」，两套词表混用会让比对结果静默错位。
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
)

# ---------------------------------------------------------------- 抓取参数

FETCH_TIMEOUT = 20.0
# 重试次数（不含第一次）。2026-12-10 23:49 harness.commits 撞上 GitHub 502，
# 重试 2 次仍失败；提到 3 次覆盖绝大多数瞬时抖动，再多只会拖长整轮。
FETCH_RETRIES = 3
FETCH_MAX_BYTES = 16 * 1024 * 1024
FETCH_MAX_REDIRECTS = 5
# 整轮抓取的时间预算：必须在 systemd TimeoutStartSec 之前收手，否则整轮被 SIGTERM
# 打断、结果没落盘（D25 的跨轮续跑就失去基础）。
ROUND_BUDGET_SECONDS = _env_int("PIPELINE_ROUND_BUDGET", 250)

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

# data_dir 下的固定布局。所有子目录 / 固定文件名只在这里拼一次，别处一律走
# data_paths() 取，避免 "ledger" / "baseline" / "pipeline.sqlite3" 各处手写写歪。
EVIDENCE_DIRNAME = "evidence"
LEDGER_DIRNAME = "ledger"
BASELINE_DIRNAME = "baseline"
FACTS_DIRNAME = "facts"
REPORTS_DIRNAME = "reports"
JUDGE_ARCHIVE_DIRNAME = "judge-archive"
DB_FILENAME = "pipeline.sqlite3"
HEALTH_FILENAME = "health-alert.json"

# 证据保留（D39 / 第一 P0 口径）：按来源分额度，不再全局混抢。
# 每个来源独立目录、独立版本、独立额度；某来源满了只淘汰该来源最旧版本。
# 双限制：最近 30 个完整版本（第二道保险）+ 每个来源的字节额度（主限制），
# 哪个先到就按哪个淘汰；latest 指向的最新完整快照永远保留。
# 单一来源的一份完整快照本身超过额度属极端场景，暂不处理（见 docs/review.md）。
_MB = 1024 * 1024
EVIDENCE_SOURCE_QUOTAS = {
    "chat": 1150 * _MB,
    "platform": 550 * _MB,
    "docs": 200 * _MB,
    "harness": 60 * _MB,
    "app": 50 * _MB,
    "fingerprint": 38 * _MB,
}
EVIDENCE_KEEP_VERSIONS = 30
# 每日全量轮（D26）要全量重抓、不吃 304，耗时远大于 5 分钟轻量轮。
# 必须在 systemd TimeoutStartSec 之前收手，否则整轮被 SIGTERM 打断。
FULL_ROUND_BUDGET_SECONDS = _env_int("PIPELINE_FULL_BUDGET", 1800)

# 巡检记录保留（第 6 条）：每轮每个任务一行、带逐对象明细，不清理约 3.5 MB/天。
CYCLE_RETENTION_DAYS = 30

# 事件级判读材料快照（2026-12-09）：每条事件把「AI 判读时看到的证据包」压一份，
# 判读成功后 state 里的材料就删了，没有这份快照事后只能看到结论。压缩后一般
# 5~10KB，两道闸门同时生效（谁先到算谁）：180 天、总量 200MB，从最旧的删。
BUNDLE_RETENTION_DAYS = _env_int("PIPELINE_BUNDLE_DAYS", 180)
BUNDLE_MAX_BYTES = _env_int("PIPELINE_BUNDLE_MAX_BYTES", 200 * _MB)

# 证据备份快照（2026-12-09 用户拍板）：每天给证据目录拍一份硬链接快照，留在本机
# 同一块盘上、保留 30 天。用户明确「就在服务器存」，所以它不是异地容灾，防的是
# 「误删 / 改坏 / 淘汰后想翻回来」；整块盘坏掉时备份一起没，这一点写进文档。
EVIDENCE_BACKUP_ENABLED = bool(_env_int("PIPELINE_EVIDENCE_BACKUP", 1))
EVIDENCE_BACKUP_KEEP_DAYS = _env_int("PIPELINE_EVIDENCE_BACKUP_DAYS", 30)


def _default_data_dir() -> Path:
    env = os.environ.get("PIPELINE_DATA_DIR", "").strip()
    if env:
        return Path(env)
    if os.name == "nt":
        # Windows 上 POSIX 绝对路径会被解析成「当前盘符根 + /var/lib/...」，
        # 本地忘了传 --data-dir 就会往 E:\var\lib\... 写数据。默认落仓库内部。
        return Path(__file__).resolve().parents[1] / ".pipeline-data"
    return Path("/var/lib/deepseek-pipeline")


DEFAULT_DATA_DIR = _default_data_dir()
EVIDENCE_DIR = DEFAULT_DATA_DIR / EVIDENCE_DIRNAME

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


def _default_judge_archive_root() -> Path:
    """判读工作区归档根目录：显式环境变量 > data_dir/judge-archive。

    与 resolve_data_dir 同口径：显式配置的路径也要过盘符根检查，避免 Windows
    上把 POSIX 路径误当本地路径、把归档写到盘符根。
    """
    env = os.environ.get("PIPELINE_JUDGE_ARCHIVE_ROOT", "").strip()
    if env:
        target = Path(env)
        if looks_like_drive_root(target):
            raise ValueError(
                f"归档目录 {target} 会落到盘符根，请设置 PIPELINE_JUDGE_ARCHIVE_ROOT")
        return target
    return resolve_data_dir() / JUDGE_ARCHIVE_DIRNAME


@dataclass(frozen=True)
class DataPaths:
    """data_dir 下的固定布局：五个子目录 + 两个固定文件。

    只由 data_paths() 构造；新增目录时改这里和上面的 *_DIRNAME 就够了。
    """

    evidence: Path
    ledger: Path
    baseline: Path
    facts: Path
    reports: Path
    db: Path
    health: Path


def data_paths(data_dir: str | Path) -> DataPaths:
    """按数据目录展开全部固定路径；调用方不再自己拼子目录名。"""
    root = Path(data_dir)
    return DataPaths(
        evidence=root / EVIDENCE_DIRNAME,
        ledger=root / LEDGER_DIRNAME,
        baseline=root / BASELINE_DIRNAME,
        facts=root / FACTS_DIRNAME,
        reports=root / REPORTS_DIRNAME,
        db=root / DB_FILENAME,
        health=root / HEALTH_FILENAME,
    )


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
# 指纹变化后的短时加密：2 小时热窗，窗内 5 分钟一轮（再变续期）。
FINGERPRINT_HOT_INTERVAL_SECONDS = 300
FINGERPRINT_HOT_WINDOW_SECONDS = 2 * 60 * 60
FINGERPRINT_HOT_UNTIL_KEY = "fingerprint.fp:hot_until"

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
DSH_ALLOWED_HOSTS = ("api.github.com", "registry.npmjs.org", "download.deepseek.com")

# 轮询取满一页：只取 10 条会把更早的 release 永久挡在第一页之外（漏报）。
RELEASE_PAGE_SIZE = 100
# 提交只判断「有没有新提交」、不保留清单（D33）：取 10 条够识别最近一次发版提交，
# 再多抓只是把整页提交塞进证据包，既没用到也白占带宽。
COMMITS_PAGE_SIZE = 10
# npm 两档：dist-tags 只有几百字节，每轮都抓；全量元数据 377KB，低频抓。
# 只靠 dist-tags 会漏掉同一小时内连发的中间版本，所以全量那一档必须有。
NPM_METADATA_INTERVAL_SECONDS = _env_int("PIPELINE_NPM_METADATA_INTERVAL", 3600)

# ---------------------------------------------------------------- 五、手机 App（D31）

# 平台枚举：清单校验（monitoring.loader）与渠道基线自愈（compare）共用一份，
# 两处不一致会让「暂停一个渠道」摘错基线键。test_monitoring_catalog 有断言。
APP_PLATFORMS = ("ios", "android")
DESKTOP_PLATFORMS = ("win-x64", "mac-arm64")

APP_IOS_URL = "https://apps.apple.com/cn/app/id6737597349"
APP_TENCENT_URL = "https://sj.qq.com/appdetail/com.deepseek.chat"
APP_XIAOMI_URL = "https://app.mi.com/details?id=com.deepseek.chat"
APP_APK_URL = "https://download.deepseek.com/apk/deepseek.apk"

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

# ---------------------------------------------------------------- 语言包块号（事实表）
#
# Harness / 官网是 Next.js：中英文案不在页面 HTML、也不在页面直接引用的 25 个文件里，
# 而在几个懒加载 chunk 的 JSON 模块里。文件名带内容哈希，哈希每轮都变，**块号不变**，
# 所以这里只记块号，地址每轮从 webpack 运行时清单解（见 pipeline/i18n_facts.py）。
#
# 2026-12-10 实测：这 6 个块号在当时的运行时清单里全部命中，且都是
# JSON.parse(...) 形式的语言包（整站 / Harness / 下载页，中英各一份）。
# 换打包器或大版本升级会让块号失效——失效时只记「语言包未核对」，绝不当「没变化」。
#
# 这里只给「块号 + 人话名」，不记文件名、不记 key：解析与取原文都在 i18n_facts 里。
I18N_PACKS = (
    ("334", "整站中文"),
    ("759", "整站英文"),
    ("1486", "Harness 中文"),
    ("9265", "Harness 英文"),
    ("6893", "下载页中文"),
    ("113", "下载页英文"),
)

# ---------------------------------------------------------------- URL 构造（唯一一处）
#
# 这些地址的拼法都有坑（少一段平台目录就 404、@scope/name 要整体编码），
# 所以只在这里拼，别在别处手搓字符串。**定义在 SOURCES 之前**，任务里直接调用：
# 再也不需要「先写占位、回头按 task id 改字典」那种漏改就静默没 URL 的写法。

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
PLATFORM_BANNER_API = "https://platform.deepseek.com/api/v0/client/settings"
# 实测（2026-12-01）：不带 scope=banner 只返回无关开关，带 did 才按身份返回公告。
PLATFORM_BANNER_SCOPE = "banner"
# 指纹探测的种子模型。必须用官方 /models 与价格页里的真实模型 ID：
# 2026-12-04 修正历史上误用的旧别名 deepseek-chat / deepseek-reasoner——两个别名
# 实际都命中默认模型 deepseek-flash，返回同一个指纹，v4-pro 从没被探到。
# 基线里的模型集合只许「只增不减」：探到哪个就记哪个，探不到也不许从集合里删
# ——否则一次网络抖动就把模型永久从监控里抹掉。已知错误的旧别名单独在读取时剔除。
FINGERPRINT_SEED_MODELS = ("deepseek-flash", "deepseek-v4-pro")
FINGERPRINT_LEGACY_MODELS = ("deepseek-chat", "deepseek-reasoner")
# 指纹探测的观测点：一把 API key 一个。同一时刻不同账号可能被路由到不同后端
# （2026-12-14 实测：别人 16:54–17:50 看到 73542ed2，我们这把 key 全程 bc19ba97，
# 连探 39 次没命中），单个观测点永远看不到别人所在的分组。
# 每个观测点各记各的基线：谁变了就按谁的值出事件，另一个人没变只写进事件正文。
# 第一个观测点的环境变量由任务配置的 key_env 决定（默认 DEEPSEEK_API_KEY），
# 所以只配一把 key 的部署与多观测点之前完全一致；后面几个没配就整轮跳过。
FINGERPRINT_OBSERVERS = (
    {"label": "A", "key_env": API_KEY_ENV},
    {"label": "B", "key_env": "DEEPSEEK_API_KEY_2"},
)

_API_AUTH = "api_key"


def _api(path: str, *, method: str = "GET", paid: bool = False, **extra) -> dict:
    return {"host": API_HOST, "path": path, "method": method, "auth": _API_AUTH,
            "key_env": API_KEY_ENV, "paid": paid, **extra}


_BASE_SOURCES = {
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
                "max_assets": None,
                # 73 个页面 + 前端资源，是六个来源里最重的一个任务，却和 npm 那种
                # 一个请求的任务平分同一份时间：整轮按「到点任务数」均分时只拿到
                # 250/9 ≈ 28 秒，上游一慢就被截断（2026-12-13 20:39 只比完 15/73）。
                # 给它一个自己的下限；正常 5 秒就跑完时这个值完全不起作用。
                "budget_seconds": 90,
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
                # 镜像方案：解析主脚本运行时清单，把按需加载的 chunk 也纳入比对。
                "mirror": True,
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
                # 平台控制台的中文文案在按需 chunk 里；不做运行时清单就只能看主包。
                "mirror": True,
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
                # 宣传页的鉴权提示等改动只落在 JS 里：不核对资源内容就永远发现不了
                # （D0-1）。实测 25 个第一方前端文件（21 脚本 + 4 样式），取 32 与
                # 页面级资源核对上限（_MAX_VERIFY_FILES）同口径。
                "max_assets": 32,
                # 中英文案在懒加载语言包里，既不在 HTML 也不在页面引用的 25 个文件里：
                # 只比引用的文件就只能说「脚本变了」，说不出「入口被撤下」这类改动。
                # 核对方式只有「解清单 + 存原文」，key 级比对已经随抽取层下线。
                "i18n_packs": True,
                # 要解运行时清单再核对 20 多个 chunk：任务多的那几轮只分到 20 秒
                # 下限，上游慢一轮就「语言包未核对」（2026-12-13 22:04）。正常 3.6 秒。
                "budget_seconds": 60,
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
            },
            {
                "id": "harness.desktop",
                "label": "DSH 桌面客户端",
                "interval_seconds": 300,
                "compare": "desktop",
                "allowed_hosts": DSH_ALLOWED_HOSTS,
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
                # 2026-12-14 实测指纹会来回翻（16:54 翻到 7354、17:50 翻回 bc19、
                # 18:34 后又翻到 7354），30 分钟一轮最多晚半小时才发现。常态 10 分钟
                # 一轮；发现变化后 2 小时热窗内改 5 分钟一轮（再变续期），之后回 10 分钟。
                # 一轮只探 2 个模型、各 3 token，每天约 0.01 元。
                "interval_seconds": 600,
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
            # 价格页不再单独建任务：docs.pages 的 sitemap 里本来就有
            # /zh-cn/quick_start/pricing/，同一页每轮抓两次、比两次，一处变化还会
            # 由两个任务各出一条事件（R18，2026-12-11）。价格页归 docs 监控。
        ),
    },
}

CATALOG = load_catalog()
SOURCES = apply_catalog(_BASE_SOURCES, CATALOG)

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
    return copy.deepcopy(src)


def tasks_for(source_id: str) -> tuple[dict, ...]:
    return tuple(copy.deepcopy(t) for t in source(source_id)["tasks"])


def task(task_id: str) -> dict:
    """按任务 id（如 'harness.release'）取任务定义；返回副本。"""
    for _sid, item in ALL_TASKS:
        if item["id"] == task_id:
            return copy.deepcopy(item)
    raise KeyError(f"未知任务 {task_id!r}，只允许 {TASK_IDS}")


# ---------------------------------------------------------------- JudgeGateway 判读网关（D6）

# 唯一 AI 终审出口：judge_agent agent + JudgeGateway 路由组。真实路由组 / token / 上游额度
# 属于部署配置，只从环境变量读，代码里不写死。
# 没配 token 时按「网关不鉴权」处理：请求里不加 x-api-key，也不拼空字符串。
JUDGE_GATEWAY_BASE_URL = (os.environ.get("JUDGE_GATEWAY_BASE_URL")
                   or "http://127.0.0.1:3425").strip()
# 2026-12-09 用户定：判读统一走 JudgeGateway 路由组 judge-default-group。
# 组内顺序：gateway-model-a（优先）→ gateway-model-b → gateway-model-c。
# 仍然允许环境变量覆盖，部署侧以 /opt/deepseek-pipeline/env 为准。
JUDGE_GATEWAY_JUDGE_GROUP = (os.environ.get("JUDGE_GATEWAY_JUDGE_GROUP")
                      or "judge-default-group").strip()
JUDGE_GATEWAY_TOKEN_ENV = "JUDGE_GATEWAY_TOKEN"
JUDGE_TIMEOUT = 180.0
# 首次尝试之外的额外重试次数；总尝试次数 = 1 + JUDGE_RETRIES。
JUDGE_RETRIES = 1
# 单条事件最多判读多少轮；超过后停止自动重试，避免每 5 分钟重复付费调用。
JUDGE_MAX_ATTEMPTS = _env_int("PIPELINE_JUDGE_MAX_ATTEMPTS", 5)
# 判读重试计数在 state 表里的键前缀。证据淘汰也要读它：已经转死信的事件不会再
# 读材料，那些证据不必再为它保留（否则一条死信能让一份证据永远不被淘汰）。
JUDGE_ATTEMPTS_PREFIX = "judge_attempts:"
# 判读从流水线里拆出来之后（2026-12-10），判读由独立的 deepseek-judge 服务消费，
# 队列就是 events 里 judged_at IS NULL 的那些行。积压超过这个数说明判读跟不上，
# 必须告警：否则事件会一直堆着不上站，而流水线那边看起来一切正常。
JUDGE_BACKLOG_ALERT = _env_int("PIPELINE_JUDGE_BACKLOG_ALERT", 12)
# 判读引擎：2026-12-10 起只有 agent 一条路（用户拍板删掉 API 兜底）。
# 材料配不出来时不降级、不用压缩材料凑一条，而是明确失败并记错误等人工看——
# 宁可少一条结论，也不要一条基于残缺材料的结论。原来的 PIPELINE_JUDGE_ENGINE
# 开关随老路径一起删除。
# agent 版判读单条的上限。实测最慢 210 秒（大压缩包），留足余量给重试和收尾；
# 比老路径的 JUDGE_TIMEOUT=180 大一个量级，因为 agent 要跑几十轮工具调用。
JUDGE_AGENT_TIMEOUT = float(_env_int("PIPELINE_JUDGE_AGENT_TIMEOUT", 1800))
# agent 工作区根目录：每条事件一个子目录，判读成功后整个目录压成 tar.gz 归档，
# 原目录删除；失败的工作区不压缩、原样保留（2026-12-10 用户拍板）。
JUDGE_WORK_ROOT = os.environ.get("PIPELINE_JUDGE_WORK_ROOT") or "/srv/deepseek-watch/work/judge"
REPLAY_FAILURE_LIMIT_MIB = _env_int("PIPELINE_REPLAY_FAILURE_LIMIT_MIB", 512)
# 归档根目录：默认 <data_dir>/judge-archive，可显式配置。
JUDGE_ARCHIVE_ROOT = _default_judge_archive_root()
# 保留策略：最近 90 天 或 最多 500 条，谁先到算谁。
JUDGE_ARCHIVE_MAX_AGE_DAYS = _env_int("PIPELINE_JUDGE_ARCHIVE_DAYS", 90)
JUDGE_ARCHIVE_MAX_COUNT = _env_int("PIPELINE_JUDGE_ARCHIVE_MAX_COUNT", 500)
# 失败判读工作区保留上限：最近 200 份 / 总量 2GB，谁先到算谁（P2-J18）。
JUDGE_FAILED_WORK_MAX_COUNT = _env_int("PIPELINE_JUDGE_FAILED_WORK_MAX_COUNT", 200)
JUDGE_FAILED_WORK_MAX_MIB = _env_int("PIPELINE_JUDGE_FAILED_WORK_MAX_MIB", 2048)
# agent 用的模型。空 = 走 JUDGE_GATEWAY_JUDGE_GROUP 那条路由组（生产默认）。
JUDGE_AGENT_MODEL = (os.environ.get("PIPELINE_JUDGE_AGENT_MODEL") or "").strip()
# 单条事件最多尝试上站多少轮；超过后转死信（不再自动重试，等人工处理）。
# 旧链路 watchsite/push.py 是「连续 5 次拒收转死信」，这里对齐同一口径（D30）。
PUBLISH_MAX_ATTEMPTS = _env_int("PIPELINE_PUBLISH_MAX_ATTEMPTS", 5)
# 通知失败跨轮上限（C-05）：坏收件人 / 群永久失败时，不能每 5 分钟重试一次。
# 5 次约等于 25 分钟，够覆盖 SMTP / OneBot 的短时故障，又不至于一天刷 288 次。
NOTIFY_MAX_ATTEMPTS = _env_int("PIPELINE_NOTIFY_MAX_ATTEMPTS", 5)
