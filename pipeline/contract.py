"""任务级「比对口径指纹」：把「这一轮到底比什么」固定成一个可核对的值。

为什么需要它（借鉴 changedetection.io 的 filter config hash）：
    过去「改了口径必须迁移基线」只写在部署文档里，靠人记。漏一次就可能把
    「新口径多抽出来的东西」当成真实变化，误发事件（D50 记录的 2026-12-05
    就是典型案例）。把任务配置里真正影响比对结果的字段算成指纹存进基线，
    部署体检就能在启动新代码前发现「口径变了但基线没迁移」，直接拦住。

边界：
    - 只覆盖「任务配置」这一层（监控哪些页面 / 资源、抓取与比对开关等）；
    - 代码级的比对 / 抽取语义变化，靠 contract_version 显式 +1 来标记；
    - 指纹只用于部署闸门与运行期防御，不参与判读、不裁剪材料、不替模型做决定。

对外只有四个入口：fingerprint / check / stamp / snapshot。
"""
from __future__ import annotations

import hashlib
import json

from . import config

# 口径版本：凡是改变「比出来的结果」的代码语义，必须 +1。
# 只改巡检间隔、日志、显示名、重试次数这类不影响结果的字段，不要动它。
# 2：npm 两档去重（dist-tags 已报的版本全量档不再重复报）+ 不再把注册表的
#    created / modified 当成「已发布版本被改动」。
# 3：全量与轻量共用可信资产观测，按当前引用判定改名、补抓新增及证据配对。
# 4：指纹观测点按 API key 不可逆标识区分身份：换 key 重建该点基线，
#    旧观测点后来没有可用 key 时记不完整。
# 5：指纹只在值已上报时合并跟值、桌面端跨轮同版本去重、运行时清单收缩收敛、
#    轻量轮按当前引用裁剪旧资源、镜像候选过滤第三方域名、预算耗尽统一软截断、
#    空 200 重抓一次后按空页发布。
CONTRACT_VERSION = 5

# 基线 meta 里的两个键：哈希用于快速比较，快照用于告诉人「到底哪几个字段变了」。
META_KEY = "compare_contract_hash"
SNAPSHOT_KEY = "compare_contract"
# 口径不一致错误的固定前缀：给人看的提示语从这里开始，别在别处另起同义说法。
MISMATCH_PREFIX = "比对口径已变化"

# 这几个常量不在 task 里，却会改变比对结果（语言包块号、指纹候选模型）。
# 进程内不会变，模块加载时算一次，稳态轮不再重复深拷贝。
_I18N_PACKS_SNAPSHOT = tuple(tuple(item) for item in config.I18N_PACKS)
_FINGERPRINT_SEED_SNAPSHOT = tuple(config.FINGERPRINT_SEED_MODELS)
_FINGERPRINT_LEGACY_SNAPSHOT = tuple(config.FINGERPRINT_LEGACY_MODELS)


def _clean(value):
    """把任务配置变成可稳定序列化的结构，去掉不影响比对结果的字段。"""
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in sorted(value.items())
                if str(key) not in config.CONTRACT_IGNORED_KEYS}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if callable(value):
        # 配置里有些字段是函数（例如 platform_banner_url）：直接 str() 会带内存地址，
        # 同一份代码换进程就算出不同指纹。用模块名 + 限定名，跨进程稳定。
        return ("callable:" + str(getattr(value, "__module__", ""))
                + "." + str(getattr(value, "__qualname__", "")))
    return type(value).__name__ + ":" + str(value)


def snapshot(task: dict) -> dict:
    """任务口径快照：只保留影响比对结果的字段，键按字典序稳定排序。

    除任务字段外，把「不在 task 里、但会改变比对结果」的模块常量也带上：
    否则改 I18N_PACKS / 指纹种子模型时指纹不变，只能靠人记得 bump 版本。
    """
    out = _clean(task or {})
    if (task or {}).get("catalog_managed"):
        # 清单管理的任务：抓取白名单由清单的 extra_hosts 驱动，加一个监控域名不代表
        # 「比什么」变了（页面 / 渠道清单本身才是口径，且各自有自愈机制）。
        # 剥掉它，新增域名就不用再走一遍 D50 迁移。
        out.pop("allowed_hosts", None)
    if out.get("i18n_packs"):
        out["_i18n_packs"] = _I18N_PACKS_SNAPSHOT
    if out.get("compare") == "fingerprint":
        out["_fingerprint_seed_models"] = _FINGERPRINT_SEED_SNAPSHOT
        out["_fingerprint_legacy_models"] = _FINGERPRINT_LEGACY_SNAPSHOT
    return out


def _dump(value, *, compact: bool = False) -> str:
    """全模块唯一的序列化口径：指纹与字段比较共用，参数只维护一份。"""
    if compact:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), default=str)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _digest(snap: dict) -> str:
    return hashlib.sha256(_dump(
        {"contract_version": CONTRACT_VERSION, "task": snap}, compact=True
    ).encode("utf-8")).hexdigest()


def fingerprint(task: dict) -> str:
    """任务口径指纹：同一份口径永远得到同一串哈希；任一相关字段变化都会变。"""
    return _digest(snapshot(task))


def changed_fields(stored: object, current: dict) -> list[str]:
    """对比基线里存的口径快照与当前任务，返回变了的顶层字段名（给报错用）。"""
    old = stored if isinstance(stored, dict) else {}
    return [name for name in sorted(set(old) | set(current))
            if _dump(old.get(name)) != _dump(current.get(name))]


def check(task: dict, meta: dict) -> str:
    """基线 meta 与当前任务口径是否一致；一致或老基线缺指纹返回空串。

    只算一次快照：稳态轮（哈希相同）不会为了一句不存在的提示白建第二份。
    """
    stored = str(meta.get(META_KEY) or "")
    if not stored:
        return ""
    current = snapshot(task)
    if stored == _digest(current):
        return ""
    stored_snapshot = meta.get(SNAPSHOT_KEY)
    if not isinstance(stored_snapshot, dict) or not stored_snapshot:
        detail = "（旧基线没有快照，无法列出字段）"
    else:
        names = changed_fields(stored_snapshot, current)
        detail = "、".join(names[:8]) if names else "口径版本已更新（CONTRACT_VERSION 变化）"
    return (MISMATCH_PREFIX + "：" + detail + "。必须先按 D50 迁移基线："
            "用生产数据副本跑 --full --dry-run 确认 0 条新事件，"
            "再执行 python -m pipeline.baseline_audit --accept-contract --yes"
            "（顺序见 deploy/README.md 第 3.1 节）。")


def stamp(meta: dict, task: dict) -> None:
    """把当前口径写进基线 meta：哈希与快照必须成对写，全仓只有这一个入口。"""
    snap = snapshot(task)
    meta[META_KEY] = _digest(snap)
    meta[SNAPSHOT_KEY] = snap
