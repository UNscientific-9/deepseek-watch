"""唯一的完整比对：每轮产出「信号 + 对比报告」（D23 / D24 / D25 / D26）。

三条不可让步的性质：
1. **「没有变化」必须是被证明的结论**。只有「全部比完 + 全部成功」才允许说没变化；
   任何一项抓失败 / 解析失败 / 被截断 → 本轮 complete=False，禁止输出「没变化」（D24）。
2. **截断不是免责**。时间预算用完就停，把游标记下来，下一轮接着比（D25）。
3. **失败不许伪装成功**。抓不到就是 fetch_failed，内容用不了就是 parse_failed，
   绝不返回「空结果 = 没变化」。

比对结果分五种状态，含义固定：
    changed        真变了（附信号）
    unchanged      确认没变
    new / gone     页面（或对象）新出现 / 消失
    fetch_failed   没抓到（D15：不产生事件，状态页标红）
    parse_failed   抓到了但内容用不了（D17：照常发布，但要写明解析失败）
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import (api, balance, config, contract, evidence, extract, fetch, frontend,
               fsutil, i18n_facts, jsonio, normalize, store)
from .monitoring.pages import normalize_page_url, normalize_page_urls
# 时间戳只留一份实现（store 是唯一给数据库行打时间的地方）。
from .store import now_iso  # noqa: F401 - 对外仍然叫 compare.now_iso

STATUS_CHANGED = "changed"
STATUS_UNCHANGED = "unchanged"
STATUS_NEW = "new"
STATUS_GONE = "gone"
STATUS_FETCH_FAILED = "fetch_failed"
STATUS_PARSE_FAILED = "parse_failed"
STATUS_SKIPPED = "skipped"
# disabled = 这个检查压根没启用（比如没配 API key）。
# 它既不是「比过」，也不是「该比的没比成」：D28 明确说标了「不登录抓不到」的
# 内容不计入覆盖率，所以它不能永久堵住「没有变化」的结论；但它必须显示出来
# （D8 不许假绿），绝不能悄悄当成正常。
STATUS_DISABLED = "disabled"
STATUS_TRUNCATED = "truncated"

# 这些状态意味着「这一项没比成」，本轮不允许下「没有变化」的结论（D24：
# 任何一项失败、跳过、截断都算没比完）。
INCOMPLETE_STATUSES = frozenset({
    STATUS_FETCH_FAILED, STATUS_PARSE_FAILED, STATUS_TRUNCATED, STATUS_SKIPPED,
})
# 「软」不完整：确实是没比完，但不是抓取/解析出错（来源状态判级时区别对待）。
SOFT_INCOMPLETE = frozenset({STATUS_TRUNCATED, STATUS_SKIPPED, STATUS_DISABLED})

# 证据库的资源类目：与前端解析的 kind 对齐，迁移旧数据时未知 kind 归 other。
_EVIDENCE_CATEGORIES = frozenset({"js", "css", "font", "image", "manifest", "page", "other"})


def _evidence_category(kind: object) -> str:
    value = str(kind or "").strip().lower()
    if value == "script":
        return "js"
    if value == "style":
        return "css"
    if value == "img":
        # extract.references 对 <img>/<video> 用 "img"；证据类目统一成 image，
        # 否则同一张图片会落到 assets/other，和按 URL 反查的 assets/image 对不上。
        return "image"
    return value if value in _EVIDENCE_CATEGORIES else "other"


# ---------------------------------------------------------------- 证据路径

def _evidence_rel(task_id: str, rel: str) -> str:
    """任务证据的相对路径：以 task_id 打头，同一来源下的多个任务互不覆盖。"""
    return str(task_id) + "/" + str(rel)


def _canonical_json(payload: dict) -> bytes:
    """证据里的 JSON 一律规范化：键排序、中文不转义，同一份数据永远同一串字节。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _append_evidence(outcome: "Outcome", rel_path: str, data: bytes) -> None:
    """收一份证据（稳定相对路径 + 原始字节），由 run.py 在信号入库后统一落盘。"""
    outcome.evidence_blobs.append({"path": rel_path, "data": bytes(data)})


def _append_task_data(outcome: "Outcome", payload: dict) -> None:
    """把「这轮比对用的规范化数据」写成任务根目录下的 data.json。"""
    _append_evidence(outcome, _evidence_rel(outcome.task_id, "data.json"), _canonical_json(payload))


# 轻量轮只在真的出现这些状态时才写 data.json：没变化的东西不往 pending 里塞。
_DATA_WRITE_STATUSES = frozenset({STATUS_CHANGED, STATUS_NEW, STATUS_GONE})


# 逐条列出的资源上限：一条事件最多列几个「新增 / 移除」的文件，其余用一条汇总
# 说清总数（不能少说）。改名清单最多列 20 对：只报第一条等于把其余改名藏起来（F-11）。
_MAX_ASSET_SIGNAL_ITEMS = 10
_MAX_RENAMED_SIGNAL_ITEMS = 20
# 单条事件最多逐文件列几条内容变化：再多就是「把 diff 摊平」，模型读 full.diff 更快。
_MAX_FACT_FILES = 10
# 公告接口一条信号里最多列几条「新增 / 下线」，其余用计数说清。
_MAX_BANNER_SIGNAL_ITEMS = 5
# 运行时清单连续缩小多少轮后必须报一条事实：前两轮按「解析可能不完整」保留旧
# 清单是防误报；一直缩下去还不说，就变成真实删除永远不报了。
_RUNTIME_SHRINK_ALERT_ROUNDS = 3


def _want_task_data(outcome: "Outcome", full: bool) -> bool:
    """全量轮每个任务都留数据（候选快照要完整）；轻量轮只写真变了的那一轮。"""
    if full:
        return True
    return any(result.status in _DATA_WRITE_STATUSES for result in outcome.results)


# 列表型信号的逐条展示上限：超过时必须写清总数与「另有 N 条未列出」。

def _list_total_note(total: int, shown: int, label: str) -> str:
    """列表被截断时的人话说明；没超过展示上限返回空串。"""
    omitted = int(total) - int(shown)
    if omitted <= 0:
        return ""
    return "另有 " + str(omitted) + " " + str(label)


_EVIDENCE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _asset_evidence_rel(task_id: str, url: str, kind: object) -> str:
    """前端资源的证据路径：assets/<kind>/<sha1(url)[:10]>-<清洗过的文件名>。

    文件名只由 URL 决定（同一份内容同一个路径，和抓取顺序无关）；查询串、路径
    分隔符、中文等不安全字符统一清洗，sha1 前缀保证不同 URL 不会撞成同一个文件。
    """
    digest = hashlib.sha1(str(url or "").encode("utf-8")).hexdigest()[:10]
    try:
        name = urlsplit(str(url or "")).path.rsplit("/", 1)[-1]
    except ValueError:
        name = ""
    name = _EVIDENCE_NAME_RE.sub("_", name).strip("._")[:64] or "asset"
    return _evidence_rel(task_id, "assets/" + _evidence_category(kind) + "/" + digest + "-" + name)


def evidence_rel_for_url(task_id: str, url: str) -> str:
    """按 URL 反推它在证据目录里的相对路径；认不出类目返回空串。

    存在的理由只有一个：判读材料层手里只有变化清单里的 URL，却要找回证据里那份
    原文（删除 / 改名配对）。路径必须由这里算，不能自己再拼一条——2026-12-10 就踩过：
    材料层自己拼了个不带 sha1(url)[:10] 前缀的路径，和落盘口径对不上，
    「确认删除 / 不再被引用」的配对全部静默失效。
    扩展名到类目只保留 frontend.kind_for_url 一份实现，避免两张表漂移。
    """
    kind = frontend.kind_for_url(url)
    if kind == "other":
        return ""
    return _asset_evidence_rel(task_id, url, kind)


@dataclass
class ObjectResult:
    key: str
    status: str
    signals: list[dict] = field(default_factory=list)
    detail: str = ""
    # 差异总账（ledger）用的双哈希：只有哈希类对象才有，其余留空。
    # 判定以 norm_sha 为准，raw_sha 只用来回答「是不是只变了易变值」。
    raw_sha: str = ""
    norm_sha: str = ""
    before_raw_sha: str = ""
    before_norm_sha: str = ""


@dataclass
class Outcome:
    task_id: str
    source: str
    cycle_at: str
    results: list[ObjectResult] = field(default_factory=list)
    complete: bool = False
    cursor: int = 0
    total: int = 0
    covered: int = 0
    # 首轮完整遍历的累计页面集合：预算截断后跨轮累计，避免「续跑每轮清零」
    # 导致 first_pass_complete 永远不成立（新页面因此永远不通知）。
    pass_seen: set[str] = field(default_factory=set)
    # 「首轮累计集合」只有页面类任务才有。资源类任务现在也有 total/covered 了，
    # 不能再拿 total>0 当「该落盘 pass_seen」的判据（否则每轮白写一行空状态）。
    pass_seen_used: bool = False
    notes: list[str] = field(default_factory=list)
    # 基线句柄：run.py 在「信号真的入库之后」才调它落盘，
    # 避免出现「基线先前进、信号没写进去」的永久漏报（D0-1）。
    baseline: Any = None
    # 大文件证据（前端包等）：比对阶段只把字节收集到这里，由 run.py 在信号入库后
    # 统一落盘（D39），比对函数自己不产生写盘副作用，dry-run 也就天然不写。
    evidence_blobs: list[dict] = field(default_factory=list)
    # 前端包事实文件的本地基线（字节）：同样等信号入库后再由 persist_state 落盘，
    # 否则「事实先前进、信号没写进去」会让这一版接口变化永久漏报（D0-1）。
    facts_payload: bytes | None = None
    # 差异总账的补充对象行（目前只有前端资源的「仅原始哈希变化」）：
    # 单独放这里，绝不塞进 results——results 参与覆盖率与「有没有比完」的判定。
    ledger_objects: list[ObjectResult] = field(default_factory=list)
    # 每轮实际观测到的值（F-15）：由 run.py 平铺进 cycle_reports.detail_json。
    # 稳定轮也要能回答「到底探到了什么」，否则只有 unchanged 两个字，假绿查不出来。
    observations: dict[str, Any] = field(default_factory=dict)
    # URL → 实际终态（含原件路径/sha）；仅全量保留这份账，先有计划再落实原件。
    full_assets: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def signals(self) -> list[dict]:
        out: list[dict] = []
        for result in self.results:
            out.extend(result.signals)
        return out

    def count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)

    @property
    def counters(self) -> dict[str, int]:
        # One traversal; budget is identified by detail regardless of status.
        # A hard fetch failure excludes exhaustion, as in the round report.
        totals = dict(checked=len(self.results), changed=0, unchanged=0, failed=0,
                      failed_hard=0, budget=0, skipped=0, disabled=0, parse_failed=0)
        for result in self.results:
            status = result.status
            budget = fetch.is_budget_detail(result.detail)
            if budget:
                totals["budget"] += 1
            if status == STATUS_UNCHANGED:
                totals["unchanged"] += 1
            elif status == STATUS_FETCH_FAILED:
                totals["failed"] += 1
                if not budget:
                    totals["failed_hard"] += 1
            elif status in (STATUS_CHANGED, STATUS_NEW, STATUS_GONE):
                totals["changed"] += 1
            elif status == STATUS_SKIPPED:
                totals["skipped"] += 1
            elif status == STATUS_DISABLED:
                totals["disabled"] += 1
            elif status == STATUS_PARSE_FAILED:
                totals["parse_failed"] += 1
        return totals

    def finalize(self) -> None:
        """定案：「没有变化」只有在全部比完且全部成功时才成立（D24）。"""
        if not self.results:
            self.complete = False
            self.notes.append("本轮没有任何比对结果，不能判「没变化」")
            return
        # 两项条件缺一不可：① 没有失败项；② 真的把该比的都比了（覆盖率）。
        # 只看①会让「预算截断后只比了一半」也宣布「完整」（D24/D25）。
        covered_ok = self.total <= 0 or self.covered >= self.total
        if not covered_ok:
            self.notes.append("只比了 " + str(self.covered) + "/" + str(self.total)
                              + " 项，覆盖率不足，本轮不许说「没有变化」")
        self.complete = (not any(r.status in INCOMPLETE_STATUSES for r in self.results)
                         and covered_ok)


def _result(outcome: "Outcome", key: str, status: str, detail: str = "",
            signals: list[dict] | None = None, *, raw_sha: str = "",
            norm_sha: str = "", before_raw_sha: str = "",
            before_norm_sha: str = "") -> None:
    """记一条比对结果：带双哈希的那种只有几处，其余照默认值落。"""
    outcome.results.append(ObjectResult(
        key=key, status=status, detail=detail,
        signals=[] if signals is None else signals,
        raw_sha=raw_sha, norm_sha=norm_sha,
        before_raw_sha=before_raw_sha, before_norm_sha=before_norm_sha))


# ---------------------------------------------------------------- 基线

# 任务 id 只允许这些字符（chat.page / platform.page 都合法）；必须以字母数字
# 开头，避免把 task_id 直接拼进路径造成目录穿越（"." / ".."）或 Windows 非法文件名。
# 基线与正文缓存（_safe_task_id）共用这一份：过去两处各定义一次，后一份静默覆盖
# 前一份，读代码的人会以为基线仍按更严的规则校验。
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class _DirtyDict(dict):
    """改一下就算「基线变了」的 dict：meta 直接赋值也能被 save 捕获。

    没有它就得在每个 handler 里记得调 mark_dirty()，漏一个就是「改了却没存」。
    """

    def __init__(self, owner: "Baseline", data: dict | None = None) -> None:
        super().__init__(data or {})
        self._owner = owner

    def __setitem__(self, key, value) -> None:
        # 值没变就不算改过：像 first_pass_complete 这种每轮都会「再确认一次」的
        # meta，不该让整份基线（文档站那边 650 KB）跟着重写一遍。
        if key in self and super().__getitem__(key) == value:
            return
        super().__setitem__(key, value)
        self._owner.dirty = True

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self._owner.dirty = True

    def update(self, *args, **kwargs) -> None:
        super().update(*args, **kwargs)
        self._owner.dirty = True

    def pop(self, key, *args):
        # 键本来就不存在时没有改动，不能把整份基线标脏（否则每轮都重写几百 KB）。
        existed = key in self
        result = super().pop(key, *args)
        if existed:
            self._owner.dirty = True
        return result


# 基线目录里的「建过基线」标记（C-03）。基线文件被删 / 数据目录指错时不能当
# 首次运行：首次运行会把整轮的真变化改成 unchanged、signals 清空，等于白吞一轮。
BASELINE_INIT_MARKER = ".initialized.json"


class Baseline:
    """一个任务的「上次完整快照」。某一项失败时不写它，避免污染基线。

    存成 JSON（含正文），因为「变了什么」需要给出逐字的前后对照（D0-2）。
    """

    def __init__(self, task_id: str, data_dir: Path) -> None:
        if not _TASK_ID_RE.match(task_id or ""):
            # task_id 会直接拼进文件路径，「两点斜杠」之类能写到数据目录外面去。
            raise ValueError("任务 id 非法，拒绝拼基线路径：" + repr(task_id))
        self.task_id = task_id
        self.path = config.data_paths(data_dir).baseline / (task_id + ".json")
        self.dirty = False
        self.objects: dict[str, Any] = _DirtyDict(self)
        self.meta: dict[str, Any] = _DirtyDict(self)
        self.broken = False
        # 基线文件不在、但标记显示曾经建立过：按「缺失」处理，不当首次运行。
        self.missing = False

    def _marker_path(self) -> Path:
        return self.path.parent / BASELINE_INIT_MARKER

    def _initialized_tasks(self) -> list[str]:
        """读标记里已经建过基线的任务 id；坏文件当空列表（宁可多报一次不完整）。"""
        data = jsonio.read_json_object(self._marker_path(), {})
        tasks = data.get("tasks") if isinstance(data, dict) else None
        return [str(item) for item in tasks] if isinstance(tasks, list) else []

    def was_initialized(self) -> bool:
        return self.task_id in self._initialized_tasks()

    def mark_initialized(self) -> None:
        """记下「这个任务已经建过基线」。文件丢了以后靠它区分首次运行与被删。"""
        if not self.path.exists():
            return
        tasks = self._initialized_tasks()
        if self.task_id in tasks:
            return
        tasks.append(self.task_id)
        fsutil.write_atomic(
            self._marker_path(),
            json.dumps({"tasks": sorted(tasks)}, ensure_ascii=False).encode("utf-8"))

    def load(self) -> "Baseline":
        if not self.path.exists():
            # 文件不在可能是第一次跑，也可能是基线被删 / 数据目录指错。后者当首次
            # 运行会把这一轮的真变化吞掉（C-03）：有标记就按「缺失」处理。
            self.missing = self.was_initialized()
            return self
        # 兜底 None 而不是 {}：要能把「读不出来 / 不是对象」和「合法的空对象」分开。
        data = jsonio.read_json_object(self.path, None)
        if data is None:
            # 基线坏了 ≠ 首次运行。当成首次运行就会把这一轮的真变化「建基线」吞掉，
            # 然后永远判没变化（D0-1）。宁可本轮判不完整。
            self.broken = True
            return self
        # 结构不对和读不出来一样危险：objects 若是列表 / 字符串，_DirtyDict 会直接
        # 抛异常带崩整轮；若是「不是 dict 就跳过」，又会被当成首次运行，把真变化
        # 吞进新基线（第 5 条）。两种都按损坏处理，本轮不建基线。
        objects = data.get("objects")
        meta = data.get("meta", {})
        if not isinstance(objects, dict) or not isinstance(meta, dict):
            self.broken = True
            return self
        self.objects = _DirtyDict(self, objects)
        self.meta = _DirtyDict(self, meta)
        self.dirty = False
        return self

    def save(self) -> None:
        """只在这一轮真的改过东西时才写盘。

        71 页的文档任务基线有 650 KB 左右，而稳态每页都走 304、一个对象都不改；
        无条件整份重写一天要白写近 200 MB。
        """
        if not self.dirty:
            return
        payload = {"task_id": self.task_id, "meta": self.meta, "objects": self.objects}
        fsutil.write_atomic(self.path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.dirty = False

    def get(self, key: str) -> Any:
        """原样返回存进去的值（可能是 dict / list / str），调用方自己判断类型。"""
        return self.objects.get(key)

    def put(self, key: str, value: Any) -> None:
        self.objects[key] = value


def _evidence_value(entry: dict, name: str):
    return entry.get("evidence", entry).get(name)


def _retain_evidence_pointer(current: dict, old: dict, saved: bool, fields: tuple[str, ...]) -> None:
    if not saved:
        anchor = {name: _evidence_value(old, name) for name in fields}
        if any(current.get(name) != value for name, value in anchor.items()):
            current["evidence"] = anchor


def _validators(entry: dict, full: bool = False) -> dict[str, str]:
    """条件请求头。full=True 时不给（每日全量对账就是要重新拉一遍，不吃 304）。

    上一轮正文抽取失败的页面也不给：304 只说明「同一份内容没变」，不说明
    「现在能解析了」。必须重新拉 200 才能重试抽取，否则会永久卡在解析失败（H2）。
    """
    out: dict[str, str] = {}
    if full or entry.get("parse_failed_at"):
        return out
    if entry.get("etag"):
        out["If-None-Match"] = str(entry["etag"])
    elif entry.get("last_modified"):
        out["If-Modified-Since"] = str(entry["last_modified"])
    return out


# 条件请求的校验头存在基线 meta 里（B-01 / B-02）：GitHub 发版列表、提交列表、
# App 商店页都在几十 MB/天这个量级，304 一次能省掉 95% 以上的入站流量。
# 页面任务把这些头记在「每条对象记录」里；这里一次只盯一个 URL（或每渠道一条），
# 记在 meta 里就够，不用把基线结构撑开。scope 为空=整个任务一个 URL，
# 非空=按渠道分开存（App 每个平台 / 渠道一条）。
_CONDITIONAL_META = "http_validators"


def _conditional_headers(baseline: Any, *, full: bool, scope: str = "") -> dict[str, str]:
    """基线里记的 ETag / Last-Modified → 条件请求头；全量轮不吃 304。"""
    if full:
        return {}
    stored = baseline.meta.get(_CONDITIONAL_META)
    if not isinstance(stored, dict):
        return {}
    entry = stored.get(scope) if scope else stored
    return _validators(entry if isinstance(entry, dict) else {})


def _remember_validators(baseline: Any, response: fetch.Response,
                         *, scope: str = "") -> None:
    """把这次响应里的校验头记进基线，下一轮才能发条件请求。"""
    fresh = response.validators()
    if not fresh:
        return
    if not scope:
        baseline.meta[_CONDITIONAL_META] = fresh
        return
    stored = baseline.meta.get(_CONDITIONAL_META)
    merged = dict(stored) if isinstance(stored, dict) else {}
    merged[scope] = fresh
    baseline.meta[_CONDITIONAL_META] = merged


def _entry_from(response: fetch.Response, **extra) -> dict[str, Any]:
    """基线里一条对象记录。

    刻意不写「这次核对的时间」：它在哪都是噪声（每轮都会变，但没人读），
    还会让每一轮都把整份基线当成「改过了」重写一遍（文档站那份 650 KB）。
    本轮什么时候比过，cycle_reports 里已经记了。
    """
    entry = {
        "etag": response.headers.get("etag") or "",
        "last_modified": response.headers.get("last-modified") or "",
    }
    entry.update(extra)
    return entry


# ---------------------------------------------------------------- 归一化与双哈希

# 口径（用户 2026-12-03 拍板，task-24）：基线同时存**原始哈希**与**归一化哈希**，
# 判定以归一化哈希为准。归一化只剔三类易变值（访客 IP / CSRF / 请求时间戳），
# 其余一个字节都不动——宁可漏归一化，也绝不把真实变化洗掉（见 normalize.py）。
# 归一化后一致、原始哈希不同：不报内容变化，但必须产出 raw_only_change（0 级留痕），
# 否则就是「静默丢弃」。

RAW_ONLY_DETAIL = "（访客 IP / CSRF / 请求时间戳之外没有差异）"


def _raw_only_signal(key: str, *, field: str, before_sha: str, after_sha: str,
                     detail: str) -> dict:
    """「原始哈希变了、归一化后一致」的信号。

    field 是 "page" 或 "asset"：规则层 / 报告 / 站点都按这两个字段取对象名。
    """
    return {"kind": "raw_only_change", field: key,
            "before_sha": str(before_sha or ""), "after_sha": str(after_sha or ""),
            "detail": detail}


def _file_fact(key: str, *, action: str, page: str, path: str = "",
               detail: str = "", before_sha: str = "", after_sha: str = "",
               before_size: int = 0, after_size: int = 0,
               before_lines: int = 0, after_lines: int = 0,
               rebuild: bool = False) -> dict:
    """构造一条「变化事实」：哪个文件变了、前后哈希 / 体积 / 行数、是否纯重建。

    2026-12-10 起比对层只产出这一种事实（kind=file_change），不再产出「接口变了
    几个 / 文案改了几条 / 语言包哪个 key 改了」这类把变化翻译成人话的中间层——
    那是替模型做判断。这里只陈述代码能算准的东西，空的字段一律不写，
    事件行才不会被一串 0 撑大。
    """
    fact: dict[str, Any] = {"kind": "file_change", "action": action,
                            "page": str(page or ""), "asset": str(key or "")}
    for name, value in (("path", path), ("detail", detail),
                        ("before_sha", before_sha), ("after_sha", after_sha)):
        text = str(value or "").strip()
        if text:
            fact[name] = text
    for name, number in (("before_size", before_size), ("after_size", after_size),
                         ("before_lines", before_lines), ("after_lines", after_lines)):
        if int(number or 0) > 0:
            fact[name] = int(number)
    if rebuild:
        fact["rebuild"] = True
    return fact


def _line_count(text: object) -> int:
    """文本的行数（只数换行，不做任何解析）：给「前后各多少行」当事实。

    不用 difflib 算最小编辑脚本：十几万行的包算一次要上百秒（diff_material.py
    有过实测注释），而事实层只需要一个规模数——真正的增删由模型读 full.diff。
    """
    value = str(text or "")
    if not value:
        return 0
    return value.count("\n") + (0 if value.endswith("\n") else 1)



# ---------------------------------------------------------------- 入口

def _abort(outcome: Outcome, detail: str, *, note: str = "") -> Outcome:
    """本轮不完整地收尾：记一条 parse_failed（可带一条提示），定案后返回。

    三种「拒绝比」的原因共用这一份仪式（基线损坏 / 基线缺失 / 口径不一致），
    免得下次再加一种原因时又抄一遍 append + finalize + return。
    """
    _result(outcome, outcome.task_id, STATUS_PARSE_FAILED, detail)
    if note:
        outcome.notes.append(note)
    outcome.finalize()
    return outcome


def compare_task(conn, task: dict, *, data_dir: Path, full: bool = False,
                 now: str | None = None, write: bool = True,
                 dry_run: bool = False,
                 allow_contract_mismatch: bool = False) -> Outcome:
    """跑一个任务的一轮比对。

    full=True 用于每日全量对账（D26）：不吃 304、不看游标、全部重比。
    dry_run=True 时指纹 / 余额等官方 API 任务一律按「未启用」跳过，绝不发请求。

    allow_contract_mismatch=True 用于 D50 验收轮：口径变了也照常比完，好让验收
    看到真实事件数。这个开关由 run.py 按「--full 且 --dry-run」决定——「哪一轮
    算验收」是编排层的语义，不该由本函数从 dry_run 反推。

    write=False 表示「只比对，不落任何本地状态」——游标、基线都由调用方决定
    什么时候写。run.py 用它来保证顺序：报告与信号先入库，基线最后才前进，
    这样「基线走了、信号没写进去」的永久漏报（D0-1）不会发生。
    """
    source = str(task["id"]).split(".", 1)[0]
    outcome = Outcome(task_id=task["id"], source=source, cycle_at=now or now_iso())
    handler = _HANDLERS.get(task.get("compare"))
    if handler is None:
        outcome.notes.append("未知比对方式 " + repr(task.get("compare")) + "，本轮记不完整")
        _result(outcome, task["id"], STATUS_PARSE_FAILED, "未知比对方式")
        return outcome
    baseline = Baseline(task["id"], data_dir).load()
    if baseline.broken:
        return _abort(outcome, "基线文件损坏，本轮拒绝建立新基线，也不许判「没变化」")
    if baseline.missing:
        # 标记说建过、文件却不在：这是数据问题，不是首次运行。按不完整处理，
        # 既不吞掉本轮变化，也不贸然重建基线（C-03）。
        return _abort(
            outcome,
            "基线文件缺失（标记显示曾经建立过），本轮拒绝当首次运行；"
            "请检查数据目录 / 基线文件是否被删除",
            note="基线文件缺失：本轮不建新基线，也不判「没有变化」")
    first_run = not baseline.objects
    # 基线是用哪个 handler / 比对方式写的：任务从 model_versions 切到 page、
    # 或以后任何 handler 替换时，旧对象键不能拿来和新 handler 比较。
    # 老基线没有这个标记时只补标记（兼容升级）；有标记且不一致时清空基线，
    # 强制按首轮只重建基线，避免把 handler 差异当成内容变化。
    current_mode = str(task.get("compare") or "")
    stored_mode = str(baseline.meta.get("compare_mode") or "")
    if stored_mode and stored_mode != current_mode:
        for key in list(baseline.objects):
            baseline.objects.pop(key, None)
        for key in list(baseline.meta):
            baseline.meta.pop(key, None)
        baseline.meta["compare_mode"] = current_mode
        first_run = True
        outcome.notes.append(
            "比对方式从 " + stored_mode + " 切换为 " + current_mode + "：本轮只重建基线")
    elif not stored_mode:
        baseline.meta["compare_mode"] = current_mode
    # 口径指纹（D50 的代码化闸门）：任务配置里任何影响「比什么」的字段变了，
    # 都不能拿旧基线继续比——那会把新口径多出来的内容当成真实变化。部署体检
    # 会先拦住；这里是运行期防御：不自动清基线、不吞变化，只记不完整等人工迁移。
    contract_problem = contract.check(task, baseline.meta)
    if contract_problem:
        if not allow_contract_mismatch:
            return _abort(outcome, contract_problem, note=contract_problem)
        # 验收轮必须照常比：D50 的验收就是「用生产数据副本跑 --full --dry-run，
        # 期望 0 条新事件」。这里一并拦掉的话，验收只会得到一个「根本没比」的
        # 假 0，人再拿这个 0 去 --accept-contract，等于给没验证过的旧基线盖章。
        outcome.notes.append(
            "比对口径已变化：验收轮照常比对，结果只用于 D50 验收；"
            "验收 0 条新事件后用 --accept-contract --yes 正式接受。"
            "本轮会照常前进基线，只能在生产数据副本上跑，别直接跑生产目录")
    if first_run:
        # 重建基线必须同时清掉「上一遍遍历到哪」的进度：基线没了、cursor 和
        # pass_seen 还在，重建后的第一轮就从旧游标续跑，只给后半段页面建基线；
        # 而 pass_seen 是旧的累计集合、已经覆盖前半段，first_pass_complete 立刻
        # 置 True，第二轮把前半段整批报成 new_page——正是基线铁律要消灭的假事件。
        _clear_progress_state(conn, task["id"])
    try:
        handler(task, baseline, outcome, data_dir=data_dir, full=full, conn=conn, dry_run=dry_run)
    except fetch.FetchBudgetExceeded as exc:
        _result(outcome, task["id"], STATUS_TRUNCATED, str(exc))
    except Exception as exc:  # noqa: BLE001 - 一个任务炸了不能带崩整轮
        outcome.notes.append("比对过程异常：" + type(exc).__name__ + ": " + str(exc))
        _result(outcome, task["id"], STATUS_PARSE_FAILED, type(exc).__name__ + ": " + str(exc))
    if first_run:
        # 首次运行只建基线：否则接上新流水线的第一分钟就会把现有页面全报一遍假事件。
        for result in outcome.results:
            if result.status in (STATUS_CHANGED, STATUS_NEW, STATUS_GONE):
                result.status = STATUS_UNCHANGED
                result.detail = "首次运行：只建基线"
            result.signals = []
        outcome.notes.append("首次运行：只建立基线，不报变化")
    if full:
        _finish_asset_coverage(outcome, baseline)
    _sanitize(outcome)
    outcome.finalize()
    # 口径指纹只在「本轮完整比完」时补写：半截轮不能把「没验证过」盖成「已接受」。
    # 老基线缺少指纹时，下一次完整轮会自动补上；部署体检在此之前只给提示。
    # 演练可跨口径比较，但不能替显式验收更新旧指纹。
    needs_stamp = (not baseline.meta.get(contract.META_KEY)
                   or not isinstance(baseline.meta.get(contract.SNAPSHOT_KEY), dict))
    if outcome.complete and not contract_problem and (first_run or not dry_run) and needs_stamp:
        contract.stamp(baseline.meta, task)
    outcome.baseline = baseline
    if write:
        persist_state(conn, task["id"], outcome, full=full)
    return outcome


def persist_state(conn, task_id: str, outcome: Outcome, *, full: bool = False) -> None:
    """把这一轮的本地状态落盘：基线先走、游标最后走。

    顺序反了就是 D0-1 那种「基线已经前进、信号却没写进去」的永久漏报。
    只保留这一份实现，compare_task 与 run.py 都调它。
    """
    baseline = outcome.baseline
    if baseline is not None:
        if baseline.dirty:
            baseline.save()
        # 基线真的落盘之后才记标记：标记先写、文件没写会反过来把首轮当成
        # 「文件被删」（C-03 的反向假阳性）。
        baseline.mark_initialized()
    if not full:
        _save_cursor(conn, task_id, outcome)
    # 页面任务的「首轮累计集合」在 --full 轮也要落盘：否则全量轮被截断后，
    # 下一轮会读到旧的累计集合，可能提前宣布首轮完成。
    # 只有页面类任务才写：资源类任务也有 total 了，用 total 判断会白写空集合。
    if outcome.pass_seen_used:
        _save_pass_seen(conn, task_id, outcome.pass_seen)


def _sanitize(outcome: Outcome) -> None:
    """失败信息要能定位问题，但不许把内网地址、带凭据的 URL 原样带出去。"""
    for result in outcome.results:
        if result.detail:
            result.detail = fetch.sanitize_text(result.detail, limit=400)
    if outcome.notes:
        outcome.notes = [fetch.sanitize_text(note, limit=400) for note in outcome.notes]


def _get(conn, key: str, default: str = "") -> str:
    try:
        return store.state_get(conn, key, default)
    except Exception:  # noqa: BLE001
        return default


def _save_cursor(conn, task_id: str, outcome: Outcome) -> None:
    try:
        store.state_set(conn, "cursor:" + task_id, str(outcome.cursor))
    except Exception:  # noqa: BLE001
        pass


def _save_pass_seen(conn, task_id: str, seen: set[str]) -> None:
    """保存「这一遍已经比过的页面」。和游标一起写，保证信号入库后才前进。"""
    try:
        store.state_set(conn, "pass_seen:" + task_id, json.dumps(sorted(seen), ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _clear_progress_state(conn, task_id: str) -> None:
    """重建基线时清掉上一遍遍历的进度（游标 + 首轮累计集合）。

    不受 write=False 约束：这不是「保存本轮状态」，而是「修正一份已经和基线
    对不上的旧状态」。清了最多多比一遍（安全方向），留着就是整批假事件。
    """
    for key in ("cursor:", "pass_seen:"):
        try:
            store.state_delete(conn, key + task_id)
        except Exception:  # noqa: BLE001
            pass


def _budget_left() -> bool:
    return all(left is None or left > 0 for left in
               (fetch.round_remaining(), fetch.task_remaining()))


def _full_asset(outcome: Outcome, url: str, *, path: str = "", sha: str = "",
                size: int = 0, reason: str = "not_attempted", detail: str = "") -> None:
    outcome.full_assets[url] = {"reason": reason, "path": path, "sha256": sha,
                                "size": size, "detail": detail}


def _fetch_issue(outcome: Outcome, url: str, exc: fetch.FetchError, *, full: bool) -> None:
    status = _fetch_error_status(exc)
    _result(outcome, url, status, str(exc))
    if full:
        reason = "network_unknown" if exc.kind == "error" else exc.kind
        _full_asset(outcome, url, reason=reason, detail=str(exc))


def _fetch_error_status(exc: fetch.FetchError, *, parse_content: bool = False) -> str:
    """抓取异常 -> 状态：只有预算耗尽算软截断；体积超限是硬失败（R7-2）。"""
    if isinstance(exc, fetch.FetchBudgetExceeded):
        return STATUS_TRUNCATED
    if parse_content and isinstance(exc, (fetch.ParseError, fetch.ContentError)):
        return STATUS_PARSE_FAILED
    return STATUS_FETCH_FAILED


def _finish_asset_coverage(outcome: Outcome, baseline: Baseline) -> None:
    if not outcome.full_assets:
        return
    terminal = {"saved", "not_found"}
    pending = {url: row for url, row in outcome.full_assets.items()
               if row["reason"] not in terminal}
    if pending:
        baseline.meta["full_assets_pending"] = list(pending)
    else:
        baseline.meta.pop("full_assets_pending", None)
    # 列举未抓项。路径/哈希留在 evidence_refs，无须把成功的原件元数据再复制一份进 SQLite。
    outcome.observations["asset_coverage"] = {
        "expected": len(outcome.full_assets), "saved": sum(
            row["reason"] == "saved" for row in outcome.full_assets.values()),
        "not_found": sum(row["reason"] == "not_found" for row in outcome.full_assets.values()),
        "pending": [{"url": fetch.sanitize_text(url), "reason": row["reason"],
                     "detail": fetch.sanitize_text(row["detail"], limit=300)}
                    for url, row in pending.items()],
    }
    if pending and not any(result.status in INCOMPLETE_STATUSES for result in outcome.results):
        _result(outcome, "full#assets", STATUS_TRUNCATED, "全量资源清单还有未完成项")


# ---------------------------------------------------------------- 页面类

_SITEMAP_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)
# 文档站 sitemap 收缩保护：低于保留比例先观察一轮，连续两轮才接受。
# 旧 docwatch 有同样的保护；删掉它会让一次发布截断把整站判成「页面消失」，
# 下一轮恢复后又全部判「新增页面」，同时把基线清空（D0-1）。
_SITEMAP_MIN_KEEP_RATIO = 0.8
_SITEMAP_SHRINK_MIN_PAGES = 10
# 资源清单骤减保护（R6）：清单超过这个数量时，少 10% 就判「解析不完整」；
# 清单小的任务仍按「少于一半」判，避免正常替换被当成异常。
_ASSET_SHRINK_BIG_LIST = 10


def _parse_sitemap(xml: str) -> tuple[list[str], bool, bool]:
    """返回 (URL 列表, 是不是 sitemap 索引, 是否疑似被截断)。

    截断校验（R3）：sitemap 是纯文本，抓到一半（连接被掐、发布方写了一半）
    时正则照样能抠出一批 <loc>，但少了的那部分页面下一轮就会被判「消失」。
    这里只看一件事：结尾标签在不在。没有结尾标签就当整份清单不可信。
    """
    text = xml or ""
    is_index = "<sitemapindex" in text.lower()
    urls = [u.strip() for u in _SITEMAP_LOC_RE.findall(text) if u.strip()]
    closed = "</urlset>" in text or "</sitemapindex>" in text
    truncated = bool(text.strip()) and not closed
    return urls, is_index, truncated


def _docs_zh_pages(urls: list[str]) -> list[str]:
    """文档站 sitemap 的英文路径 → /zh-cn 中文镜像（与旧 docwatch 口径一致）。

    文档站的中文页就是英文路径加 /zh-cn 前缀；生产 sitemap 里经常是英文路径，
    不映射就会去盯英文页，中文页的价格/限流/错误码变化全部漏报。
    """
    return list(normalize_page_urls(urls))


def _extend_pages(pages: list[str], seen: set[str], urls: list[str]) -> None:
    """把一批页面加进清单；同一 URL 跨子 sitemap 只保留一次（H6）。"""
    for url in urls:
        if url not in seen:
            seen.add(url)
            pages.append(url)


def _page_list(task: dict, outcome: Outcome) -> tuple[list[str], bool, bool]:
    """取「这一轮要比哪些页面」。拿不到页面清单 = 整轮失败，不是「没变化」。

    第三个返回值 empty_child 表示「至少有一个子 sitemap 解析出 0 页」。首轮不能
    因为它把整个任务卡成不完整（M1）；但有基线后它也可能意味着该子站临时空壳，
    这一轮不能据此判「页面消失」（复核第 1 条）。
    """
    pages: list[str] = []
    seen: set[str] = set()
    ok = True
    empty_child = False
    sitemap_url = task.get("sitemap")
    if sitemap_url:
        try:
            response = fetch.fetch_with_retry(sitemap_url, allowed_hosts=task["allowed_hosts"])
            urls, is_index, truncated = _parse_sitemap(response.text)
            if truncated:
                # 截断的清单只建基线、不判消失：少了的那部分页面不是下线了（R3）。
                outcome.notes.append("sitemap 响应疑似被截断（没有结尾标签），本轮不判消失")
                ok = False
            if is_index:
                if not task.get("sitemap_may_be_index"):
                    outcome.notes.append("sitemap 变成了 sitemapindex，但配置没允许递归")
                    ok = False
                else:
                    children = [u for u in urls if u.endswith(".xml")]
                    if len(children) > _MAX_SUBMAPS:
                        # 只取前几个子 sitemap 就不能判「页面消失」：没抓到的子 sitemap
                        # 里的页面会被当成 gone 并从基线删掉，从此永久漏监控（D0-1）。
                        outcome.notes.append(
                            "sitemapindex 有 " + str(len(children)) + " 个子 sitemap，"
                            "超过上限 " + str(_MAX_SUBMAPS) + "，本轮页面清单不完整")
                        ok = False
                    # 子 sitemap 之间没有依赖：并发抓完再按原顺序解析。串行时每个子
                    # sitemap 一次 RTT，几十个就是几十秒纯等待（结果与顺序无关）。
                    batch = children[:_MAX_SUBMAPS]
                    subs = fetch.fetch_many(
                        [fetch.FetchJob(url=child) for child in batch],
                        allowed_hosts=task["allowed_hosts"])
                    for child, sub in zip(batch, subs):
                        try:
                            if isinstance(sub, fetch.FetchError):
                                raise sub
                            sub_urls, _, sub_truncated = _parse_sitemap(sub.text)
                            if sub_truncated:
                                outcome.notes.append("子 sitemap 疑似被截断，本轮不判消失：" + child)
                                ok = False
                            if not sub_urls:
                                # 单个子 sitemap 为空不等于「整份清单失败」：合法的空 locale
                                # 不该让 docs 任务永久不完整（M1）。但也不能据此判该子站的
                                # 页面全部消失；先记下来，有基线时本轮跳过消失判定。
                                empty_child = True
                                outcome.notes.append("子 sitemap 解析出 0 个页面，跳过：" + child)
                            else:
                                _extend_pages(pages, seen, _docs_zh_pages(sub_urls))
                        except fetch.FetchBudgetExceeded as exc:
                            _result(outcome, child, STATUS_TRUNCATED, str(exc))
                            ok = False
                        except fetch.FetchError as exc:
                            outcome.notes.append("子 sitemap 抓取失败：" + str(exc))
                            ok = False
            else:
                _extend_pages(pages, seen, _docs_zh_pages(urls))
            if not pages:
                outcome.notes.append("sitemap 解析出 0 个页面，按解析失败处理")
                ok = False
        except fetch.FetchBudgetExceeded as exc:
            _result(outcome, sitemap_url, STATUS_TRUNCATED, str(exc))
            ok = False
        except fetch.FetchError as exc:
            outcome.notes.append("sitemap 抓取失败：" + str(exc))
            ok = False
    # 单个页面的任务（如 Harness 宣传页）没有 sitemap，直接盯一个 URL。
    if task.get("url"):
        _extend_pages(pages, seen, [task["url"]])
    _extend_pages(pages, seen, list(normalize_page_urls(task.get("extra_pages") or ())))
    # 清单里显式排除的页面不参与本轮比对。用 _docs_zh_pages 做与 sitemap
    # 相同的 URL 归一化，避免管理员写英文路径时排除不掉中文镜像页。
    excluded = set(normalize_page_urls([str(url) for url in (task.get("exclude_pages") or ())]))
    if excluded:
        pages = [url for url in pages if normalize_page_url(url) not in excluded]
    return pages, ok, empty_child


def _first_pass_attempted(baseline) -> list[str]:
    """首轮遍历里「抓过但没成功、还没有基线」的页面。

    这些页面已经确认存在，不能再让它们堵住 first_pass_complete；否则一个持续
    404 / 超时的页面会让窗口内所有新页面只建基线、永久丢失 new_page（第 1 条）。
    """
    raw = baseline.meta.get("first_pass_attempted")
    return list(raw) if isinstance(raw, list) else []


def _mark_first_pass_attempted(baseline, page_url: str) -> None:
    attempted = _first_pass_attempted(baseline)
    if page_url not in attempted:
        attempted.append(page_url)
        baseline.meta["first_pass_attempted"] = attempted


def _forget_first_pass_attempted(baseline, page_url: str) -> None:
    attempted = _first_pass_attempted(baseline)
    if page_url in attempted:
        baseline.meta["first_pass_attempted"] = [item for item in attempted if item != page_url]


def _page_list_shrunk(known: set[str], pages: list[str]) -> bool:
    """页面清单是否异常收缩（少到保留比例以下）：这类轮次整份清单都不可信。"""
    return (len(known) >= _SITEMAP_SHRINK_MIN_PAGES
            and len(pages) < len(known) * _SITEMAP_MIN_KEEP_RATIO)


def _compare_page(task, baseline, outcome, *, data_dir, full, conn, **_kw) -> None:
    pages, ok, empty_child = _page_list(task, outcome)
    # 配置里手工加的页面（task.extra_pages）：首次见到只建基线，不报「新增页面」。
    # 这是我们决定开始盯它，不是站点新增了页面；报 3 级 new_page 等于「加一个监控
    # 页面」就推一次站、发一封邮件、发一条 QQ，属于自造的假事件。
    config_pages = set(normalize_page_urls(task.get("extra_pages") or ()))
    excluded_pages = set(normalize_page_urls(
        [str(url) for url in (task.get("exclude_pages") or ())]))
    # 曾经配置过的页面（含已从 extra_pages 摘掉、或放进 exclude_pages 的）：
    # 以后重新加回时只建基线，不再报 new_page。
    managed_pages = set(normalize_page_urls(
        [str(url) for url in (baseline.meta.get("managed_pages") or ())]))
    managed_pages |= config_pages
    managed_pages |= excluded_pages
    # 配置里摘掉一个监控页面时，我们只是不再看它，不是它下线了（R4）：
    # 记下上一轮配置里的页面，本轮从中去掉的键在消失判定里静默删除、不报事件。
    previous_config_pages = set(normalize_page_urls(
        [str(url) for url in (baseline.meta.get("config_pages") or ())]))
    # 旧代码写的页面基线没有 config_pages（P1-8）：迁移窗口见消失判定前那一段。
    legacy_config_pages = "config_pages" not in baseline.meta
    # 摘掉的页面要一直记到它真的从基线里删掉为止：消失判定是「连续两轮确认」，
    # 摘掉后的第一轮只观察，第二轮才删——只记一轮的话第二轮就会被当成站点下线。
    dropped_config_pages = set(normalize_page_urls(
        [str(url) for url in (baseline.meta.get("config_pages_dropped") or ())]))
    dropped_config_pages |= (previous_config_pages - config_pages)
    dropped_config_pages |= excluded_pages
    # 页面如果这轮仍在页面清单里，就不是「配置摘除」：清掉陈旧的 dropped
    # 标记，否则它以后真的从 sitemap 消失时会被永久吞掉。
    dropped_config_pages -= set(pages)
    outcome.total = len(pages)
    outcome.covered = 0
    if not ok:
        # 页面清单不完整时**绝不做消失判定**：那会把整站判成下线、把基线清空，
        # 下一轮又全变成「新增页面」——一次 5xx 抖动就能造几十条假事件。
        # 但已知页面仍要照常比：整轮放弃会让站点永久停比（D24 只要求不许说「没变化」）。
        # 清单完全没拿到 = 抓取失败；拿到了但被截断（子 sitemap 超上限）= 截断。
        status = STATUS_FETCH_FAILED if not pages else STATUS_TRUNCATED
        if pages or not outcome.counters["budget"]:
            _result(outcome, "sitemap", status, "页面清单不完整，本轮不做消失/新增判定")
        if not pages:
            return
    # 页面类任务的基线键必须是页面 URL。旧版非页面 handler（例如
    # fingerprint.versions 以前的 model_versions）会把 models / versions 这类
    # 内部键直接写在同一个基线文件里；任务从旧 handler 切到 page 后，如果把这些
    # 键当成页面，第一轮就会报「页面消失」，生成一条假 3 级事件。
    # 这里在比对前静默清掉非 URL 键，并强制按「首轮」处理：只建页面基线，
    # 不报 gone_page / new_page。丢掉的只是旧 handler 的内部状态，不是页面证据。
    page_keys = set(pages)
    stale_keys = [str(key) for key in baseline.objects
                  if not str(key).startswith(("http://", "https://"))
                  or (not task.get("sitemap") and str(key) not in page_keys)]
    if stale_keys:
        for key in stale_keys:
            baseline.objects.pop(key, None)
        baseline.meta["first_pass_complete"] = False
        baseline.meta.pop("sitemap_shrink_pending", None)
        outcome.notes.append(
            f"清理旧版/非当前页面基线键 {len(stale_keys)} 个，本轮只建页面基线")
    known = set(baseline.objects)
    known_keys = {normalize_page_url(key) for key in known}
    shrunk = ok and bool(known) and _page_list_shrunk(known_keys - excluded_pages, pages)
    # 页面清单突然大幅收缩（发布截断 / 子 sitemap 空壳）时先别判消失：
    # 旧清单保留一轮，连续两轮看到同一份收缩清单才接受。
    if ok and known:
        if shrunk:
            pending = baseline.meta.get("sitemap_shrink_pending")
            if not (isinstance(pending, list) and pending == sorted(pages)):
                baseline.meta["sitemap_shrink_pending"] = sorted(pages)
                ok = False
                outcome.notes.append(
                    "页面清单异常收缩（" + str(len(known)) + " → "
                    + str(len(pages)) + " 页），先保留旧清单，下一轮确认")
                _result(outcome, "sitemap", STATUS_TRUNCATED, "页面清单异常收缩，本轮不做消失/新增判定")
            else:
                # 确认接受后**不能**立刻清标记：消失判定还要再走一轮确认（R3），
                # 这一轮基线里仍然留着旧页面，清掉标记下一轮又会当成「刚收缩」，
                # 永远卡在确认里出不来。等基线真的和清单一致时再清（见下面的收尾）。
                baseline.meta["sitemap_shrink_pending"] = sorted(pages)
                outcome.notes.append(
                    "页面清单连续两轮收缩（" + str(len(known)) + " → "
                    + str(len(pages)) + " 页），确认接受新清单")
        else:
            baseline.meta.pop("sitemap_shrink_pending", None)
    # 有基线后某个子 sitemap 变空：它下面的旧页面不在本轮 pages 里，但没有任何
    # 证据说明这些页面真的下线了。跳过本轮消失判定、保留基线；清单恢复后照常比。
    # 这里不把 ok 置 False：其他健康子 sitemap 里的新页面仍应正常报 new_page。
    # 单 URL 任务的「页面清单」就是配置里的那一个地址（可能再加 extra_pages），
    # 它没有 sitemap 可以证明「某页真的从站点消失」。旧基线里出现任何别的键都只能
    # 是历史 schema / 配置变化的残留，绝不能据此报 gone_page（2026-12-10 误报
    # 3 级事件的直接防线；比上面清非 URL 键更兜底）。
    gone_ok = ok and bool(task.get("sitemap"))
    if ok and empty_child and known:
        missing = known - set(pages)
        if missing:
            gone_ok = False
            outcome.notes.append(
                "有子 sitemap 本轮为空，跳过消失判定，先保留 "
                + str(len(missing)) + " 个页面")
            _result(outcome, "sitemap", STATUS_TRUNCATED, "子 sitemap 为空，本轮不做消失判定")
    # 旧代码写的基线没有 config_pages（P1-8）：升级后第一轮分不清「我们从配置里摘掉的
    # 页面」和「站点下线」，缺失的旧页面先按摘除处理，否则摘页面当天必多一条假
    # gone_page。窗口只留给真的做了消失判定、且清单没异常收缩的那一轮：收缩轮整份
    # 清单都不可信，把真收缩的页面当摘除静默吞掉比一条假事件更糟（D0-1）。
    if gone_ok and legacy_config_pages and not shrunk:
        legacy_missing = sorted(known - set(pages))
        if legacy_missing:
            dropped_config_pages |= set(legacy_missing)
            outcome.notes.append(
                "旧版基线没有配置页面记录，本轮缺少的 " + str(len(legacy_missing))
                + " 个页面先按配置摘除处理，不报消失")
    # 这份配置记录只在真的做了消失判定的轮次写：清单不完整 / 异常收缩 / 子 sitemap
    # 为空的轮次写了，等于白白消耗上面那个迁移窗口，下一轮摘掉的页面照样报假消失。
    if gone_ok:
        baseline.meta["config_pages"] = sorted(config_pages)
        baseline.meta["managed_pages"] = sorted(managed_pages)
    first_pass = bool(baseline.meta.get("first_pass_complete"))
    priority_parents: set[str] = set()
    if full:
        pending_assets = set(baseline.meta.get("full_assets_pending") or ())
        pending_pages = {page: order for order, page in
                         enumerate(baseline.meta.get("full_pages_pending") or ())}
        pages.sort(key=lambda page: pending_pages.get(page, len(pending_pages)))
        # 共用的待补文件只需一个当前父页。其余页面保留原有并发预取窗口。
        for page in pages:
            if not pending_assets:
                break
            entry = baseline.get(page)
            refs = (entry.get("ref_urls") or ()) if isinstance(entry, dict) else ()
            covered = pending_assets.intersection(refs)
            if covered:
                priority_parents.add(page)
                pending_assets.difference_update(covered)
        pages.sort(key=lambda page: page not in priority_parents)
    full_remaining = set(pages) if full else set()
    start = 0 if full else int(_get(conn, "cursor:" + task["id"], "0") or 0)
    # 重建核对在一轮里共用：同一个文件 71 个页面只抓一次、只报一次。
    verify_state: dict = {}
    if start >= len(pages):
        start = 0
    # 首轮完整遍历的累计集合：从游标续跑时接着上一轮的进度，不能每轮清零。
    if first_pass and (full or start == 0):
        outcome.pass_seen = set()
    else:
        try:
            outcome.pass_seen = set(json.loads(_get(conn, "pass_seen:" + task["id"], "[]")))
        except (TypeError, ValueError):
            outcome.pass_seen = set()
    # 只有走到这里（页面类任务）才需要落盘首轮累计集合，见 persist_state。
    outcome.pass_seen_used = True
    skipped_new = False
    # 窗口预取：进入窗口第一页时并发抓后面 16 页的 HTML，后面 15 页直接用结果。
    prefetched: dict[str, Any] = {}
    next_window = start
    for index in range(start, len(pages)):
        page_url = pages[index]
        # 预算只禁止发新请求，不能丢掉提前拿到的结果。
        if page_url not in prefetched and not _budget_left():
            outcome.notes.append("时间预算用完，停在 " + str(index) + "/" + str(len(pages)) + "，下一轮接着比")
            _result(outcome, "budget", STATUS_TRUNCATED, fetch.BUDGET_DETAIL_PREFIX
                    + "已比 " + str(index) + "/" + str(len(pages)))
            outcome.cursor = index
            if full:
                baseline.meta["full_pages_pending"] = (
                    pages[index:] + [p for p in pages[:index] if p in full_remaining])
            if not first_pass and ok and set(pages) <= (
                    outcome.pass_seen | set(_first_pass_attempted(baseline))):
                # 累计只回答「这个页面是否已建首遍基线」；不抬升当轮证据或覆盖。
                baseline.meta["first_pass_complete"] = True
                outcome.pass_seen.clear()
            return
        if page_url not in priority_parents and index >= next_window:
            prefetched = _prefetch_pages(task, baseline, pages, index, full=full)
            next_window = index + _PAGE_PREFETCH_WINDOW
        outcome.cursor = index + 1
        if not ok and page_url not in known:
            # 清单不完整（收缩观察 / 子 sitemap 抓取失败）时，新出现的页面先不建基线：
            # 否则下一轮清单恢复后，它已经有旧 entry，永远不会报 new_page（H3）。
            if not skipped_new:
                outcome.notes.append(
                    "页面清单不完整，新出现的页面本轮先不建基线，等清单恢复后再确认")
                skipped_new = True
            continue
        if _compare_one_page(task, baseline, outcome, page_url,
                             full=full, first_pass_complete=first_pass and ok,
                             verify_state=verify_state,
                             announce_new=page_url not in managed_pages,
                             prefetched=prefetched):
            # 覆盖率只算「真的比完了」的：失败/截断的页面不能算进覆盖，
            # 否则一半没抓到也会宣布「完整」（D24/D25）。
            outcome.covered += 1
            outcome.pass_seen.add(page_url)
            full_remaining.discard(page_url)
    if full and full_remaining:
        baseline.meta["full_pages_pending"] = [p for p in pages if p in full_remaining]
    elif full:
        baseline.meta.pop("full_pages_pending", None)
    if gone_ok:
        # 消失二次确认（R3）：清单没截断、比例也正常，但「少了一两个页面」仍可能是
        # 发布方那一刻的抖动。同一批消失连续两轮都看到才认，中间一轮只保留基线。
        gone_now = sorted(known - set(pages))
        pending_gone = baseline.meta.get("gone_pending")
        if gone_now and not (isinstance(pending_gone, list) and pending_gone == gone_now):
            baseline.meta["gone_pending"] = gone_now
            outcome.notes.append(f"本轮有 {len(gone_now)} 个页面不在清单里，先保留基线，下一轮确认")
            outcome.results.append(ObjectResult(
                key="sitemap#gone", status=STATUS_TRUNCATED,
                detail=f"页面清单比基线少 {len(gone_now)} 页，先保留基线，下一轮确认是否真的消失"))
            gone_now = []
        else:
            baseline.meta.pop("gone_pending", None)
        for page in gone_now:
            baseline.objects.pop(page, None)
            # 确认消失的页面要从 attempted 里清掉：以后它再出现，应正常报新增。
            _forget_first_pass_attempted(baseline, page)
            if page in dropped_config_pages:
                # 我们自己从配置里摘掉的页面：不是站点下线，不报 gone_page（R4）。
                outcome.notes.append("配置里摘掉的监控页面不再比对：" + page)
                continue
            outcome.results.append(ObjectResult(
                key=page, status=STATUS_GONE,
                signals=[{"kind": "gone_page", "page": page}], detail="页面从 sitemap 消失"))
    # 基线已经和这一轮的清单一致：收缩标记到此为止，下一轮再从零观察。
    if set(baseline.objects) == set(pages):
        baseline.meta.pop("sitemap_shrink_pending", None)
    # 已经从基线里删掉的「配置摘除」页面不再需要记着。
    still = sorted(url for url in dropped_config_pages if url in baseline.objects)
    if still:
        baseline.meta["config_pages_dropped"] = still
    else:
        baseline.meta.pop("config_pages_dropped", None)
    # 只有「整份清单都真的比完了」才算首轮遍历结束：中途失败就标了的话，
    # 下一轮新出现的页面会被当成「新增页面」——一次 5xx 就能造一批假事件。
    # 这里看的是「这一遍」的累计集合（跨预算轮），不是单轮 covered：
    # 续跑每轮从 0 开始计数，用 covered 永远凑不齐，新页面会永远不通知。
    # 正文解析失败的页面也算「见过」（基线里已记 html_sha / parse_failed_at）：
    # 否则一个永久解析不了的页面会让新页面永远不通知（H2）。
    # 抓取失败且还没有基线的页面算「已尝试」：它们确实在 sitemap 里，不能堵死
    # 首轮完成，否则窗口内新出现的页面只建基线、3 级 new_page 永久丢失（第 1 条）。
    attempted = set(_first_pass_attempted(baseline))
    if ok and set(pages) <= (outcome.pass_seen | attempted):
        baseline.meta["first_pass_complete"] = True
        outcome.cursor = 0
        outcome.pass_seen.clear()


def _page_evidence_base(page_url: str) -> str:
    """页面证据的文件名：只由 URL 决定（同内容同路径，重复生成结果一致）。"""
    return "pages/" + extract.sha256_hex(page_url.encode("utf-8"))[:8]


def _append_page_evidence(outcome: "Outcome", page_url: str, *, html: bytes,
                          html_sha: str, ref_urls: list[str]) -> None:
    """一个页面的证据：原始 HTML + 元信息 .json。

    2026-12-10 起不再落「抽取后的正文」：判读改成模型自己读原文（old/ new/
    full.diff），抽取层已经下线，先落一份正文等于替模型把该看的东西筛了一遍。
    路径只由 URL 决定（同一份内容永远同一个路径），全量轮才能按文件集合比对。
    """
    base = _page_evidence_base(page_url)
    _append_evidence(outcome, _evidence_rel(outcome.task_id, base + ".html"), bytes(html))
    payload = {"url": page_url, "html_sha": html_sha, "ref_urls": sorted(ref_urls)}
    _append_evidence(outcome, _evidence_rel(outcome.task_id, base + ".json"),
                     _canonical_json(payload))


def _append_page_parse_failed(outcome: "Outcome", page_url: str,
                              html_sha: str) -> None:
    """正文是空的页面只留 .json（写明 parse_failed），不写空的 .html。

    全量轮也要留：否则候选快照里缺这个页面，等于「这页不存在」。
    """
    base = _page_evidence_base(page_url)
    payload = {"url": page_url, "html_sha": html_sha, "ref_urls": [], "parse_failed": True}
    _append_evidence(outcome, _evidence_rel(outcome.task_id, base + ".json"),
                     _canonical_json(payload))


# 页面预取窗口：并发抓下一批页面的 HTML，比对仍在主循环里按 pages 顺序逐个做。
# 2026-12-10 14:09 那轮 docs 73 个页面串行用掉 117 秒、platform 108 秒，合计超过
# 整轮 240 秒预算，后面的 harness 任务全部「预算用完」。预取只改「等」，不改「比」：
# 结果按输入顺序回填，游标 / 首轮累计 / 证据语义都不变。
# 少于 _PAGE_PREFETCH_MIN_PAGES 个页面时不预取：小清单直接单抓更省事，也让
# 「预取」与「单抓」两条路径都能被测试覆盖。
_PAGE_PREFETCH_WINDOW = 16
_PAGE_PREFETCH_MIN_PAGES = 8


def _prefetch_pages(task, baseline, pages: list[str], start: int, *,
                    full: bool) -> dict[str, Any]:
    """并发预取窗口内页面的 HTML，返回 {url: Response | FetchError}。

    条件头与单抓完全一致（_validators），所以 304 / 200 的判定口径不变；
    失败以 FetchError 实例返回，由 _compare_one_page 按原有语义落结果。
    """
    urls = [str(url) for url in pages[start:start + _PAGE_PREFETCH_WINDOW] if url]
    if len(urls) < _PAGE_PREFETCH_MIN_PAGES:
        return {}
    jobs = []
    for url in urls:
        entry = baseline.get(url)
        entry = entry if isinstance(entry, dict) else {}
        jobs.append(fetch.FetchJob(
            url=url, extra_headers=_validators(entry, full),
            must_contain=("deepseek",), allow_empty=True))
    results = fetch.fetch_many(jobs, allowed_hosts=task["allowed_hosts"])
    return dict(zip(urls, results))


def _compare_one_page(task, baseline, outcome, page_url, *, full: bool,
                      first_pass_complete: bool, verify_state: dict,
                      announce_new: bool = True,
                      prefetched: dict[str, Any] | None = None) -> bool:
    """比一个页面；返回「这一项真的比完了」（失败 / 截断都返回 False）。

    `first_pass_complete` 表示「首轮完整遍历已完成」（历史命名 first_pass，勿按
    字面理解）：只有它成立后，无基线的页面才允许报 new_page。

    2026-12-10 起这里只产出**事实**：页面 HTML 变了（前后哈希 / 体积 / 行数）、
    引用的前端文件逐个变了、资源改名 / 新增 / 移除、纯重建是否逐字节核对过。
    正文抽取 / 锚文本 / 页面属性 / 语言包这些「把变化翻译成人话」的中间层全部
    下线——模型直接读 full.diff 和 old/ new/ 原文，自己判断算不算变化。
    """
    raw_entry = baseline.get(page_url)
    entry = raw_entry if isinstance(raw_entry, dict) else {}
    pending = None if prefetched is None else prefetched.get(page_url)
    try:
        # 预取返回异常实例，统一交给下方处理；不要再次请求同一个页面。
        if isinstance(pending, fetch.FetchError):
            raise pending
        response = pending
        if response is None:
            # 页面和 sitemap 一样要走带重试的入口：一次瞬时断连不该等于「这页没变化」。
            response = fetch.fetch_with_retry(
                page_url, allowed_hosts=task["allowed_hosts"],
                extra_headers=_validators(entry, full), must_contain=("deepseek",),
                allow_empty=True)
    except fetch.FetchBudgetExceeded as exc:
        _result(outcome, page_url, STATUS_TRUNCATED, str(exc))
        return False
    except fetch.FetchError as exc:
        _result(outcome, page_url, STATUS_FETCH_FAILED, str(exc))
        # 还没有基线、首轮也没完成：记住「这一页确实在清单里、只是抓不到」，
        # 让它不再堵死首轮完成；恢复成功后只补基线，不误报新增。
        if not entry and not first_pass_complete:
            _mark_first_pass_attempted(baseline, page_url)
        return False
    if full and response.status == 304:
        _result(outcome, page_url, STATUS_FETCH_FAILED, "全量未发送条件头但收到 304，缺少页面原文")
        return False
    if response.status == 304 and entry and entry.get("parse_failed_at"):
        # 上一轮抓到的是空响应（正文不可用）：304 只证明「服务器认为没变」，
        # 我们仍然看不见内容，不能说「没变化」（D17 / D24）。校验头照旧不给，
        # 下一轮会重新拿到正文；在那之前这一页一直是「没比完」。
        outcome.results.append(ObjectResult(
            key=page_url, status=STATUS_PARSE_FAILED,
            signals=[{"kind": "page_html", "page": page_url, "parse_failed": True,
                      "html_sha": str(entry.get("html_sha") or ""),
                      "detail": "上一轮抓到的正文为空，这一轮服务端回 304，内容仍然不可用"}],
            detail="上一轮正文为空，304 不算比完",
            raw_sha=str(entry.get("html_sha") or ""),
            norm_sha=str(entry.get("html_sha_norm") or ""),
            before_raw_sha=str(entry.get("html_sha") or ""),
            before_norm_sha=str(entry.get("html_sha_norm") or "")))
        outcome.pass_seen.add(page_url)
        return False
    if response.status == 304 and entry:
        # 稳态轮（页面 304）没有新 HTML，用基线里的 ref_urls 继续核对前端文件内容：
        # 文件名不变、内容变了也要报（D0-1），否则只能等页面正文变才发现。
        stored_refs = entry.get("ref_urls")
        refs = [str(url) for url in stored_refs] if isinstance(stored_refs, list) else []
        content_signals = _compare_page_dependencies(
            task, baseline, outcome, page_url, refs=refs, ref_kinds=None,
            verify_state=verify_state, full=full)
        outcome.results.append(ObjectResult(
            key=page_url, status=STATUS_CHANGED if content_signals else STATUS_UNCHANGED,
            signals=content_signals, detail="服务端 304",
            raw_sha=str(entry.get("html_sha") or ""),
            norm_sha=str(entry.get("html_sha_norm") or ""),
            before_raw_sha=str(entry.get("html_sha") or ""),
            before_norm_sha=str(entry.get("html_sha_norm") or "")))
        return True

    html = response.text
    # 双哈希：原始（逐字节）+ 归一化（剔除访客 IP / CSRF / 请求时间戳后）。
    # 判定以归一化哈希为准，原始哈希只回答「是不是只变了易变值」。
    html_sha, html_norm_sha = normalize.dual_sha(response.body)
    old = entry if isinstance(entry, dict) else {}
    signals: list[dict] = []
    status = STATUS_UNCHANGED
    detail = ""
    if not (html or "").strip():
        # 抓到了但正文是空的：照常发布，但必须写明解析失败（D17），不许当成没变化。
        outcome.results.append(ObjectResult(
            key=page_url, status=STATUS_PARSE_FAILED,
            signals=[{"kind": "page_html", "page": page_url, "parse_failed": True,
                      "html_sha": html_sha, "detail": "抓到的页面是空响应"}],
            detail="页面正文为空", raw_sha=html_sha, norm_sha=html_norm_sha,
            before_raw_sha=str(old.get("html_sha") or ""),
            before_norm_sha=str(old.get("html_sha_norm") or "")))
        # 200 空页不提供可用原件。保留旧文件及其指纹，下一轮强制重取；
        # 尚无旧原文时也写占位条目，避免首轮基线只剩空对象被判成「首次运行」（M-1）。
        baseline.put(page_url, {**old, "parse_failed_at": str(
            old.get("parse_failed_at") or now_iso())})
        outcome.pass_seen.add(page_url)
        if full:
            _append_page_parse_failed(outcome, page_url, html_sha)
        return False
    # 结构哈希（标签 + 排序后的属性）与正文骨架哈希（去掉标签后的文本节点）。
    # 两者都只用来判断「这次 HTML 变化是不是纯格式 / 注释 / 属性顺序」：
    # 都一致才降级成 0 级留痕；只要正文节点或结构有一处不同，就报成事实，
    # 让模型自己看 full.diff 判断——代码不再替模型下「这算不算变化」的结论。
    skeleton_sha = extract.sha256_hex(extract.html_skeleton(html).encode("utf-8"))
    text_sha = extract.text_skeleton_sha(html)
    refs = extract.references(html, page_url)
    ref_kinds = {ref["url"]: ref["kind"] for ref in refs}
    ref_urls = sorted(ref_kinds)
    old_ref_urls = sorted(str(url) for url in (old.get("ref_urls") or []))
    old_html_norm = str(old.get("html_sha_norm") or "")
    # 原始哈希变了、归一化后一致 = 只变了访客 IP / CSRF / 请求时间戳这类值。
    html_raw_only = (normalize.hash_state(
        old.get("html_sha"), html_sha, old_html_norm, html_norm_sha)
        == normalize.HASH_RAW_ONLY)
    want_evidence = (full or not old
                     or not old.get("html_sha") or old.get("html_sha") != html_sha
                     or old_ref_urls != ref_urls)
    # 只是易变值变了（归一化后一致）不写新证据版本：站点一旦嵌了访客 IP，
    # 每 5 分钟就会往 pending 里塞一份同样的页面。留痕交给差异总账（ledger）。
    saved_html = want_evidence and not (html_raw_only and old_ref_urls == ref_urls and not full)
    if saved_html:
        _append_page_evidence(outcome, page_url, html=bytes(response.body),
                              html_sha=html_sha, ref_urls=ref_urls)
    old_refs = set(old.get("ref_urls") or [])
    refs_only = _refs_only_changed(old_refs, set(ref_urls))
    verified, verify_different = False, False
    content_signals: list[dict] = []
    if full or (old and old_ref_urls == ref_urls):
        # 全量按当前引用取原文，不依赖 HTML 是否换了引用。请求按完整 URL 共用。
        content_signals = _compare_page_dependencies(
            task, baseline, outcome, page_url, refs=ref_urls,
            ref_kinds=ref_kinds, verify_state=verify_state, full=full)
    elif old:
        # 轻量轮引用集合变了：保留的第一方资源仍要继续核对内容；
        # 纯重建的改名资源由下方 resnapshot 路径核对，避免同一地址重复抓取/报告。
        preserved_refs = sorted(old_refs & set(ref_urls))
        if preserved_refs:
            content_signals += _compare_page_assets(
                task, baseline, outcome, page_url, refs=preserved_refs,
                ref_kinds=ref_kinds, verify_state=verify_state, full=False)
    if refs_only and old:
        if full:
            verified, verify_different = _full_rebuild_check(verify_state, old_refs, set(ref_urls))
        else:
            _compare_page_assets(
                task, baseline, outcome, page_url,
                refs=sorted(set(ref_urls) - old_refs), ref_kinds=ref_kinds,
                verify_state=verify_state, full=False, resnapshot=True)
            verified, verify_different = _full_rebuild_check(
                verify_state, old_refs, set(ref_urls), allow_raw_only=True)
    # 语言包独立核对，不受上面「资源清单没变才比内容」的限制：站点重新构建那一轮
    # （资源改名）语言包照样可能改，漏掉这一轮就永远补不上。
    if not (full or (old and old_ref_urls == ref_urls)):
        content_signals += _compare_i18n_packs(
            task, baseline, outcome, page_url, refs=ref_urls, full=full,
            verify_state=verify_state)

    if not old or not old.get("html_sha"):
        # 没有可用旧原文（首次出现，或上一轮只抓到空页占位）：只有「已经完整跑过
        # 一轮」之后新出现的页面才算新增；否则是基线还没铺完（比如上一轮被预算
        # 截断），报「新增页面」就是假事件。
        # 首轮抓取失败过的页面（attempted）也不能报新增：它本来就在 sitemap 里。
        if page_url in _first_pass_attempted(baseline):
            detail = "首次完整遍历中曾尝试抓取，本次成功，先建基线"
            _forget_first_pass_attempted(baseline, page_url)
        elif not announce_new:
            detail = "配置新增的监控页面，本轮只建基线，不报新增"
        elif first_pass_complete:
            status = STATUS_NEW
            # 新增页面只给事实：地址 + HTML 哈希，正文由模型自己读证据里的原文。
            signals.append({"kind": "new_page", "page": page_url, "html_sha": html_sha})
        else:
            detail = "首次完整遍历中：先建基线"
    elif old.get("html_sha") and old["html_sha"] != html_sha:
        status = STATUS_CHANGED
        skeleton_same = (bool(old.get("html_skeleton_sha"))
                         and old.get("html_skeleton_sha") == skeleton_sha
                         and old.get("html_text_sha") == text_sha)
        if html_raw_only or skeleton_same:
            # 只变了易变值，或注释 / 属性顺序 / 标签间空白 / 行内脚本：用户看不到，
            # 不报内容变化，但必须留痕（0 级），不许静默丢弃。
            signals.append(_raw_only_signal(
                page_url, field="page", before_sha=str(old.get("html_sha")),
                after_sha=html_sha,
                detail="页面 HTML 仅注释 / 属性顺序 / 空白 / 内联脚本或脚本引用变化，"
                       "正文节点未变" + RAW_ONLY_DETAIL))
        else:
            signals.append(_file_fact(
                page_url, action="change", page=page_url,
                path="page.html",
                before_sha=str(_evidence_value(old, "html_sha") or ""), after_sha=html_sha,
                before_size=int(_evidence_value(old, "size") or 0), after_size=len(response.body),
                before_lines=int(_evidence_value(old, "html_lines") or 0),
                after_lines=_line_count(html)))
    asset_signals = _asset_signals(old, ref_kinds, refs_only=refs_only, task=task,
                                   content_verified=verified,
                                   content_different=verify_different)
    for signal in asset_signals:
        # 71 个页面共用同一份前端包：这一轮已经报过的文件不再重复报。
        if _claim_asset(verify_state, signal):
            signals.append(signal)
    if asset_signals or content_signals:
        status = STATUS_CHANGED
    signals.extend(content_signals)
    current = _entry_from(
        response, size=len(response.body), html_sha=html_sha,
        html_sha_norm=html_norm_sha, ref_urls=ref_urls,
        html_skeleton_sha=skeleton_sha, html_text_sha=text_sha, html_lines=_line_count(html))
    _retain_evidence_pointer(current, old, saved_html, ("html_sha", "size", "html_lines"))
    baseline.put(page_url, current)
    outcome.results.append(ObjectResult(
        key=page_url, status=status, signals=signals, detail=detail,
        raw_sha=html_sha, norm_sha=html_norm_sha,
        before_raw_sha=str(old.get("html_sha") or ""),
        before_norm_sha=old_html_norm))
    return True
_MAX_VERIFY_FILES = 32
_MAX_VERIFY_BYTES = 4 * 1024 * 1024

# 页面每轮核对前端文件内容的范围：只抓第一方 js/css（图片 / 字体只比 URL，不下载），
# 轻量轮最多 _MAX_VERIFY_FILES 个；全量查完配置范围内的资源，预算不足则留待补抓。
_PAGE_ASSET_KINDS = frozenset({"script", "style", "js", "css"})



def _page_asset_kind(url: str, ref_kinds: dict[str, str] | None = None) -> str:
    """前端文件的 kind：优先用页面解析结果；304 轮没有正文，按扩展名认。"""
    kind = str((ref_kinds or {}).get(url) or "").strip().lower()
    if kind in _PAGE_ASSET_KINDS:
        return kind
    path = urlsplit(url).path.lower()
    if path.endswith(".css"):
        return "css"
    if path.endswith((".js", ".mjs")):
        return "js"
    return ""


def _is_first_party(url: str, task: dict) -> bool:
    """只抓白名单域名：第三方脚本 / 样式不归我们监控，跳过不算失败（D15）。"""
    try:
        fetch.validate_url(url, allowed_hosts=task["allowed_hosts"])
    except fetch.FetchError:
        return False
    return True


def _page_asset_candidates(task: dict, refs: list[str],
                           ref_kinds: dict[str, str] | None) -> list[tuple[str, str]]:
    """页面里值得核对内容的前端文件：[(url, kind)]，按 URL 排序保证顺序稳定。"""
    out: list[tuple[str, str]] = []
    for url in sorted({str(item) for item in refs if item}):
        kind = _page_asset_kind(url, ref_kinds)
        if not kind or not _is_first_party(url, task):
            continue
        out.append((url, kind))
    return out


def _check_page_asset(task, url: str, kind: str, old: object, *,
                      full: bool, outcome: "Outcome", runtime_cache: dict | None = None,
                      resnapshot: bool = False) -> dict:
    """抓一个前端文件并与基线比内容；返回 {"record": 新基线, "fact": 变化事实}。

    只做三件事：抓、算双哈希、和上一版比。内容变了就产出一条事实（前后哈希 /
    体积 / 行数）——「哪几条用户文案变了」「哪几条 CSS 规则变了」这类翻译已经
    下线，模型自己读 full.diff。
    304 只说明「和上一版一样」，沿用旧记录；200 才重新算 sha256。抓失败只记
    fetch_failed（本轮不完整），**不写基线**：下一轮拿旧校验头重试，失败不会被
    洗成「没变化」（D15 / D24）。
    """
    previous = old if isinstance(old, dict) else {}
    try:
        response = runtime_cache.get(url) if runtime_cache is not None else None
        if isinstance(response, fetch.FetchError):
            raise response
        if response is None:
            response = fetch.fetch_with_retry(
                url, allowed_hosts=task["allowed_hosts"], accept=fetch.ACCEPT_ANY,
                extra_headers=_validators(previous, full or resnapshot))
    except fetch.FetchError as exc:
        if runtime_cache is not None:
            runtime_cache[url] = exc
        _fetch_issue(outcome, url, exc, full=full)
        return {"record": None, "fact": None}
    if runtime_cache is not None:
        runtime_cache[url] = response
    if response.status == 304:
        if previous and not (full or resnapshot):
            return {"record": previous, "fact": None}
        # 没有本地快照却回 304：拿不到内容，和抓失败一样处理（D15）。
        _fetch_issue(outcome, url, fetch.HTTPStatusError(
            url, "全量或无本地快照时收到 304，缺少前端原文", status=304), full=full)
        return {"record": None, "fact": None}
    body = bytes(response.body)
    if resnapshot and len(body) > _MAX_VERIFY_BYTES:
        _result(outcome, url + "#verify", STATUS_TRUNCATED, "重建核对跳过：超过体积上限")
        return {"record": None, "fact": None}
    sha, sha_norm = normalize.dual_sha(body)
    size = len(body)
    record = _asset_entry(response, {"kind": kind}, sha=sha, sha_norm=sha_norm, size=size)
    old_sha = str(previous.get("sha") or "")
    old_norm = str(previous.get("sha_norm") or "")
    # 首次取得原文和全量轮都留一份，否则同名 JS/CSS 第一次变化会缺旧侧。
    rel = _asset_evidence_rel(outcome.task_id, url, kind)
    if full or resnapshot or old_sha != sha:
        _append_evidence(outcome, rel, body)
    if full:
        _full_asset(outcome, url, path=rel, sha=sha, size=size, reason="saved")
    fact = None
    if _sha_like(old_sha) and old_sha != sha:
        name = url.rsplit("/", 1)[-1]
        if (normalize.hash_state(old_sha, sha, old_norm, sha_norm)
                == normalize.HASH_RAW_ONLY):
            # 判定以归一化哈希为准：只变了易变值，不算前端内容变化；
            # 但必须留痕（0 级 raw_only_change），不许无声无息。
            fact = _raw_only_signal(
                url, field="asset", before_sha=old_sha, after_sha=sha,
                detail=name + " 原始哈希变化，归一化后与上一版一致" + RAW_ONLY_DETAIL)
            fact["ref_kind"] = kind
        else:
            # page 由调用方 _compare_page_assets 统一回填（一个前端文件被多个页面
            # 引用时，只能由调用方决定算到哪个页面上）；这里先占位，别省掉这个参数。
            fact = _file_fact(
                url, action="change", page="",
                path=rel, detail=name, before_sha=old_sha, after_sha=sha,
                before_size=int(previous.get("size") or 0), after_size=size,
                before_lines=int(previous.get("lines") or 0),
                after_lines=record["lines"])
    return {"record": record, "fact": fact}


def _compare_page_dependencies(task, baseline, outcome, page_url: str, *, refs: list[str],
                               ref_kinds: dict[str, str] | None, verify_state: dict,
                               full: bool) -> list[dict]:
    packs_first = False
    if full and task.get("i18n_packs") and not verify_state.get("i18n", {}).get("done"):
        stored = baseline.meta.get("i18n_packs")
        packs_first = isinstance(stored, dict) and bool(stored.get("budget_pending"))
    # 待补语言包须重新由当前 HTML/webpack 确认，不能用上一轮地址盲补。
    # runtime 响应或失败在当前轮与普通 asset_content 核对共用。
    args = dict(refs=refs, full=full, verify_state=verify_state)
    facts = _compare_i18n_packs(task, baseline, outcome, page_url, **args) if packs_first else []
    facts += _compare_page_assets(task, baseline, outcome, page_url, ref_kinds=ref_kinds, **args)
    if not packs_first:
        facts += _compare_i18n_packs(task, baseline, outcome, page_url, **args)
    return facts


def _compare_page_assets(task, baseline, outcome, page_url: str, *, refs: list[str],
                         ref_kinds: dict[str, str] | None, verify_state: dict,
                         full: bool, resnapshot: bool = False) -> list[dict]:
    """核对页面引用的第一方 js/css 内容；返回本轮要报的变化事实。

    同一个 URL 每轮只抓一次。全量遵循任务 max_assets，轻量另限 _MAX_VERIFY_FILES。
    2026-12-10 起不再「补文案 / 规则事实」：基线只记哈希 / 体积 / 行数，补也没东西可补。
    """
    candidates = ([(url, (ref_kinds or {}).get(url, "other"))
                   for url in refs if _is_first_party(url, task)]
                  if resnapshot else _page_asset_candidates(task, refs, ref_kinds))
    if not candidates:
        return []
    max_assets = task.get("max_assets")
    limit = len(candidates) if max_assets is None else int(max_assets)
    if not full:
        limit = min(limit, _MAX_VERIFY_FILES)
    if limit <= 0:
        return []
    if full:
        pending = verify_state.setdefault("full_assets_pending", {
            url: index for index, url in enumerate(baseline.meta.get("full_assets_pending") or ())})
        candidates.sort(key=lambda item: pending.get(item[0], len(pending)))
        for url, _kind in candidates:
            if url not in outcome.full_assets:
                _full_asset(outcome, url)
    if len(candidates) > limit:
        # 只写 note 不写 results 的话，complete 仍为真、来源仍显示 ok，
        # 第 33 个文件里的变化永远看不见（G04 / D24：跳过的不能写成「没有变化」）。
        note = (page_url + " 引用 " + str(len(candidates)) + " 个前端文件，本轮只核对前 "
                + str(limit) + " 个（其余只比地址）")
        outcome.notes.append(note)
        if not resnapshot or not verify_state.get("truncated_reported"):
            _result(outcome, "rebuild#verify" if resnapshot else page_url + "#assets",
                    STATUS_TRUNCATED, note + "，不能判「资源没变化」")
        if resnapshot:
            verify_state["truncated_reported"] = True
        candidates = candidates[:limit]
    cache = verify_state.setdefault("page_assets", {})
    claimed = verify_state.setdefault("page_assets_reported", set())
    stored = baseline.meta.get("asset_content")
    stored = stored if isinstance(stored, dict) else {}
    verify_state.setdefault("prior_page_assets", stored)
    updates = {}
    facts: list[dict] = []
    for url, kind in candidates:
        item = cache.get(url)
        if item is None:
            runtime_cache = (verify_state.setdefault("runtime_responses", {})
                             if full and task.get("i18n_packs") and i18n_facts.is_webpack_runtime(url)
                             else None)
            item = _check_page_asset(task, url, kind, stored.get(url), full=full,
                                     outcome=outcome, runtime_cache=runtime_cache,
                                     resnapshot=resnapshot)
            cache[url] = item
        record = item.get("record")
        if isinstance(record, dict) and record != stored.get(url):
            updates[url] = record
        fact = item.get("fact")
        if fact and not resnapshot and url not in claimed:
            claimed.add(url)
            # 事实要带上页面地址：站点按 page 分组展示，发布端也按它分「变化组」。
            fact["page"] = page_url
            facts.append(fact)
    # 多页共用一套包，只有真的更新时才复制资源表。
    if updates:
        baseline.meta["asset_content"] = {**stored, **updates}
    return facts


# ---------------------------------------------------------------- 语言包事实
#
# Harness 页的中英文案在懒加载 chunk 里：页面 HTML 里没有、页面直接引用的 25 个文件里
# 也没有，只比引用文件就只能说「脚本变了」，说不出「入口被撤下」。这里只做三件事：
# 解运行时清单拿地址、抓原文、把原文放进证据按版本留存。
#
# 不拆 key、不比 key、不数「哪句话变了」、不判级别——原文进了 old/ new/，变化由
# full.diff 自然体现，看哪儿、看多少由模型自己定（2026-12-10 方向）。


def _i18n_unchecked(outcome: "Outcome", page_url: str, reason: str) -> None:
    """语言包没核对成：记成 skipped，本轮不许宣布「没有变化」（D24）。

    只写 note 不写 results 的话 complete 仍为真，等于把「没看」写成「没变」。
    """
    detail = "语言包未核对（" + reason + "）"
    outcome.notes.append(page_url + " " + detail)
    _result(outcome, page_url + "#i18n", STATUS_SKIPPED, detail)


def _i18n_fact(entry: dict, url: str, rel: str, page_url: str, *,
               before_sha: str, after_sha: str, before_size: int, after_size: int,
               before_lines: int, after_lines: int) -> dict:
    """一条语言包变化事实：块号 + URL + 原文路径 + 前后哈希 / 体积 / 行数。

    只陈述代码能算准的东西。「块号 1486 · Harness 中文」写进 detail，是为了让模型
    看到事实就知道是哪一份语言包，不用再去解一次清单。
    """
    detail = "块号 " + str(entry.get("chunk") or "") + " · " + str(entry.get("label") or "")
    return _file_fact(url, action="change", page=page_url, path=rel, detail=detail,
                      before_sha=before_sha, after_sha=after_sha,
                      before_size=before_size, after_size=after_size,
                      before_lines=before_lines, after_lines=after_lines)


def _compare_i18n_packs(task, baseline, outcome, page_url: str, *, refs: list[str],
                        full: bool, verify_state: dict) -> list[dict]:
    """核对页面用的语言包原文；返回本轮要报的变化事实。

    上一版没存过快照时只补基线、不出事实（首轮不许报「新增了全部语言包」）；
    清单 / 块号 / 抓取任何一处失败都只记「未核对」，绝不写成「没有变化」（D24）。
    一轮只做一次：语言包是整站共用的，多个页面共用同一份清单和同一批文件。

    原文**每轮都落证据**（不只是变化那一轮）：只在变化时存的话，第一次变化必然
    缺旧侧，模型就没法比。证据按内容寻址 + 硬链接去重，同一份内容重复存不额外占盘。
    """
    if not task.get("i18n_packs"):
        return []
    if task.get("max_assets") is not None and int(task.get("max_assets") or 0) == 0:
        # max_assets=0 = 这个页面明确不抓资源（保留语义，不是默认值）。语言包也是
        # 资源，跟着一起不抓：配置说「不抓」还去抓 7 个文件，只会自相矛盾。
        return []
    state = verify_state.setdefault("i18n", {})
    if state.get("done"):
        return []
    state["done"] = True
    runtime_url = next((str(url) for url in refs or ()
                        if i18n_facts.is_webpack_runtime(str(url))
                        and _is_first_party(str(url), task)), "")
    if not runtime_url:
        _i18n_unchecked(outcome, page_url, "页面里没有 webpack 运行时清单")
        return []
    stored = baseline.meta.get("i18n_packs")
    stored = dict(stored) if isinstance(stored, dict) else {}
    runtime = stored.get("runtime") if isinstance(stored.get("runtime"), dict) else {}
    chunk_map = stored.get("chunk_urls")
    chunk_map = dict(chunk_map) if isinstance(chunk_map, dict) else {}
    runtime_cache = verify_state.setdefault("runtime_responses", {}) if full else {}
    try:
        manifest = runtime_cache.get(runtime_url)
        if isinstance(manifest, fetch.FetchError):
            raise manifest
        if manifest is None:
            manifest = fetch.fetch_with_retry(
                runtime_url, allowed_hosts=task["allowed_hosts"], accept=fetch.ACCEPT_ANY,
                extra_headers=_validators(runtime, full))
            runtime_cache[runtime_url] = manifest
    except fetch.FetchBudgetExceeded as exc:
        runtime_cache[runtime_url] = exc
        if full:
            baseline.meta["i18n_packs"] = {**stored, "budget_pending": True}
        _i18n_unchecked(outcome, page_url, "运行时清单没抓（" + str(exc) + "）")
        return []
    except fetch.FetchError as exc:
        runtime_cache[runtime_url] = exc
        _i18n_unchecked(outcome, page_url, "运行时清单抓取失败：" + str(exc))
        return []
    if full and manifest.status == 304:
        _i18n_unchecked(outcome, page_url, "全量收到 304，缺少运行时清单原件")
        return []
    if manifest.status != 304:
        chunk_map = i18n_facts.chunk_urls(manifest.text, runtime_url)
        runtime = _entry_from(manifest, sha=normalize.dual_sha(manifest.body)[0])
    elif not chunk_map:
        # 304 只说明清单没变，不给正文就等于「拿不到块号表」。老基线第一次升级上来
        # 会走到这里：如实记未核对，下一轮（或全量轮不吃 304）再解。
        _i18n_unchecked(outcome, page_url, "回 304 但上一版没记过块号表")
        return []
    if not chunk_map:
        _i18n_unchecked(outcome, page_url, "运行时清单里没有块号表")
        return []

    entries, gaps = i18n_facts.resolve(chunk_map, config.I18N_PACKS)
    packs = stored.get("packs")
    packs = dict(packs) if isinstance(packs, dict) else {}
    facts: list[dict] = []
    if full:
        pending = set(baseline.meta.get("full_assets_pending") or ())
        entries.sort(key=lambda item: str(item.get("url") or "") not in pending)
        for entry in entries:
            url = str(entry.get("url") or "")
            if url not in outcome.full_assets:
                _full_asset(outcome, url)
    budget_pending = False
    for entry in entries:
        url = str(entry.get("url") or "")
        rel = _evidence_rel(outcome.task_id, i18n_facts.evidence_rel(entry["chunk"]))
        record = packs.get(entry["chunk"])
        record = dict(record) if isinstance(record, dict) else {}
        try:
            response = fetch.fetch_with_retry(
                url, allowed_hosts=task["allowed_hosts"], accept=fetch.ACCEPT_ANY,
                extra_headers=_validators(record, full))
        except fetch.FetchError as exc:
            if full:
                _fetch_issue(outcome, url, exc, full=True)
                budget_pending |= isinstance(exc, fetch.FetchBudgetExceeded)
            gaps.append(entry["label"] + "（抓取失败：" + str(exc) + "）")
            continue
        if response.status == 304:
            if full:
                _fetch_issue(outcome, url, fetch.HTTPStatusError(
                    url, "全量收到 304，缺少语言包原件", status=304), full=True)
            elif not record:
                # 没有本地快照却回 304：拿不到原文，和抓失败一样处理（D15）。
                gaps.append(entry["label"] + "（回 304 但本地没有快照）")
            continue
        body = bytes(response.body)
        sha, sha_norm = normalize.dual_sha(body)
        size = len(body)
        lines = _line_count(response.text)
        # 原文先进证据：这一版两侧都能读到，模型不用等下一轮。
        _append_evidence(outcome, rel, body)
        if full:
            _full_asset(outcome, url, path=rel, sha=sha, size=size, reason="saved")
        old_sha = str(record.get("sha") or "")
        old_norm = str(record.get("sha_norm") or "")
        if _sha_like(old_sha) and old_sha != sha:
            if (normalize.hash_state(old_sha, sha, old_norm, sha_norm)
                    == normalize.HASH_RAW_ONLY):
                # 只变了易变值（构建时间戳之类）：不算内容变化，但必须留痕。
                fact = _raw_only_signal(
                    url, field="asset", before_sha=old_sha, after_sha=sha,
                    detail=("块号 " + entry["chunk"] + " · " + entry["label"]
                            + " 原始哈希变化，归一化后与上一版一致" + RAW_ONLY_DETAIL))
                fact["page"] = page_url
                fact["ref_kind"] = "js"
                facts.append(fact)
            else:
                facts.append(_i18n_fact(
                    entry, url, rel, page_url, before_sha=old_sha, after_sha=sha,
                    before_size=int(record.get("size") or 0), after_size=size,
                    before_lines=int(record.get("lines") or 0), after_lines=lines))
        packs[entry["chunk"]] = _entry_from(response, sha=sha, sha_norm=sha_norm,
                                            size=size, lines=lines, url=url)
    # 索引每轮都留：块号 / URL / 原文路径一张表，模型拿着它就能直接去读原文。
    _append_evidence(outcome, _evidence_rel(outcome.task_id, i18n_facts.INDEX_REL),
                     _canonical_json(i18n_facts.index_payload(entries, runtime_url)))
    new_meta = {"runtime": runtime, "chunk_urls": chunk_map, "packs": packs}
    if budget_pending or (not full and stored.get("budget_pending")):
        new_meta["budget_pending"] = True
    if new_meta != stored:
        baseline.meta["i18n_packs"] = new_meta
    if gaps:
        _i18n_unchecked(outcome, page_url, "、".join(gaps))
    return facts


_MAX_SUBMAPS = 100


def _rebuild_note(refs_only: bool, verified: bool, different: bool = False) -> str:
    if not refs_only:
        return ""
    if verified:
        return "（站点重新构建，前端文件内容已逐字节核对一致）"
    if different:
        # 至少有一个改名文件真的核对过且内容不同；不能写成「未核对」（M2）。
        # 只有「核对过且相同」或「根本没核对」时不能走这个分支（复核第 6 条）。
        return "（站点重新构建，前端文件内容已核对且与上一版不同）"
    return "（仅资源文件名，内容未核对）"


def _asset_shas(baseline: "Baseline") -> dict:
    """基线里「前端文件 → 上一版字节指纹」，键是去掉内容哈希的地址。

    纯重建核对只需要回答「改名后的文件内容是否逐字节一致」，所以只存 sha；
    以前存的是抽取出来的文案列表（asset_strings），那是语义层，已经下线。
    存在 meta 里而不是 objects 里：objects 是「一页一个对象」的命名空间，
    往里塞一个别的字典，下一页遍历时会被当成「页面消失」报出来。
    """
    stored = baseline.meta.get("asset_shas")
    if not isinstance(stored, dict):
        stored = {}
        baseline.meta["asset_shas"] = stored
    return stored
def _full_rebuild_check(state: dict, before: set[str], after: set[str], *,
                        allow_raw_only: bool = False) -> tuple[bool, bool]:
    pairs, old_only, new_only = _rename_pairs(after - before, before - after)
    prior, fetched = state.get("prior_page_assets", {}), state.get("page_assets", {})
    verified, different = bool(pairs and not (old_only or new_only)), False
    for old_url, new_url in pairs:
        old = prior.get(old_url) or {}
        new = (fetched.get(new_url) or {}).get("record") or {}
        if not _sha_like(old.get("sha")) or not _sha_like(new.get("sha")):
            verified = False
        elif old["sha"] != new["sha"] and not (
                allow_raw_only and normalize.hash_state(
                    old["sha"], new["sha"], old.get("sha_norm"), new.get("sha_norm"))
                == normalize.HASH_RAW_ONLY):
            verified = False
            different = True
    return verified, different


def _verify_rebuild(ref_kinds: dict[str, str], added_refs: set[str],
                    baseline: "Baseline", task: dict, outcome: "Outcome",
                    state: dict) -> tuple[bool, bool]:
    """重建时核对内容：改名后的前端文件是否和上一版逐字节一致。

    为什么要核对：只比文件名就判「纯重建＝噪音」，一旦打包产物里真带了改动，
    用户就收不到通知（D0-1 最严重的那种漏报）。
    为什么便宜：文档站 70 页共引用 21 个第一方前端文件（重建时整站共用同一份清单），
    正常轮次一次都不抓，只有重建时抓；而且一轮里同一个文件只抓一次（共用缓存）。
    第一次遇到重建时没有上一版记录，就如实说「未核对」，不许默认一致。

    返回 (verified, checked_different)：verified 要求所有改名文件都真的核对过且
    内容一致；checked_different 只表示至少有一个文件核对过、且确实不同。
    """
    if not added_refs:
        return False, False
    cache = state.setdefault("cache", {})
    stored = _asset_shas(baseline)
    # 「内容一致」必须是被证明出来的（D29）：所有改名文件都要真的核对过，
    # 一个都没漏、也没超过上限，才敢写「已确认内容一致」。
    candidates = sorted(added_refs)
    if len(candidates) > _MAX_VERIFY_FILES:
        # 超过上限时后面那些文件根本没核对，却也没有任何记录：本轮照样宣布「完整」。
        # 照 _compare_page_assets 的写法补一条 TRUNCATED，让本轮判「没比完」（D24）。
        detail = ("站点重建改名 " + str(len(candidates)) + " 个前端文件，本轮只核对前 "
                  + str(_MAX_VERIFY_FILES) + " 个（其余只比地址，不能判「内容一致」）")
        outcome.notes.append(detail)
        # 一轮只记一条：71 个页面共用同一份改名清单时，这条截断说明属于整轮，
        # 不属于某一页；按页追加会往 results 里塞 71 条同名结果，条数虚高。
        if not state.get("truncated_reported"):
            state["truncated_reported"] = True
            _result(outcome, "rebuild#verify", STATUS_TRUNCATED, detail)
    verified = bool(candidates) and len(candidates) <= _MAX_VERIFY_FILES
    checked_different = False
    for url in candidates[:_MAX_VERIFY_FILES]:
        stripped = extract.strip_hash_from_url(url)
        if url in cache:
            ok_one, compared = cache[url]
        else:
            ok_one, compared = _verify_one_file(url, stripped, stored, task, outcome,
                                                ref_kinds.get(url, "other"))
            cache[url] = (ok_one, compared)
        # compared=True 只说明「有上一版、也抓到了」；ok_one=False 才说明内容不同。
        checked_different = checked_different or (compared and not ok_one)
        if not ok_one:
            verified = False
    return verified, checked_different
def _verify_one_file(url: str, stripped: str, stored: dict, task: dict,
                     outcome: "Outcome", kind: str = "other"
                     ) -> tuple[bool, bool]:
    """抓一个改名后的前端文件，和上一版比字节；顺便把这一版记进基线。

    只比字节（sha256），不再抽「用户可见文案」——纯重建核对要回答的就是
    「内容是否逐字节一致」这一个问题，文案差异由模型看 full.diff。

    返回 (内容一致, 是否真的核对过)：第二个值用来区分「核对过但不同」和
    「没有上一版可比 / 没抓到」，后者不能声称内容一致（D29 / M2 / M3）。
    """
    previous = stored.get(stripped)
    name = url.rsplit("/", 1)[-1]
    try:
        response = fetch.fetch_with_retry(url, allowed_hosts=task["allowed_hosts"],
                                          accept=fetch.ACCEPT_ANY)
    except fetch.FetchError as exc:
        # 核对不上不影响「页面正文有没有变」这个主结论，但必须说出来（D8）。
        # 而且必须记成一条正式结果：只写 note 的话 finalize 看不见，本轮仍然宣布
        # 「完整」，这个文件的内容就等于没核对过（D24/D25）。
        detail = "重建核对没抓到 " + name + "：" + str(exc)[:80]
        outcome.notes.append(detail)
        _result(outcome, url + "#verify", STATUS_FETCH_FAILED, detail)
        return False, False
    if len(response.body) > _MAX_VERIFY_BYTES:
        detail = "重建核对跳过 " + name + "：超过体积上限"
        outcome.notes.append(detail)
        _result(outcome, url + "#verify", STATUS_TRUNCATED, detail)
        return False, False
    sha, sha_norm = normalize.dual_sha(response.body)
    # D39：前端包这类大文件要留版本（30 版 / 2GB），交给 run.py 落盘。
    # 路径与资源证据同口径：只由 URL 决定，同一份内容永远同一个路径。
    _append_evidence(outcome, _asset_evidence_rel(outcome.task_id, url, kind), bytes(response.body))
    record = {"kind": "sha", "sha": sha, "sha_norm": sha_norm, "lines": _line_count(response.text)}
    stored[stripped] = record
    if not isinstance(previous, dict):
        # 第一次见这个文件（或旧基线只记过文案列表），没有上一版可比。
        return False, False
    old_sha = str(previous.get("sha") or "")
    if not old_sha:
        return False, False
    if old_sha == sha:
        return True, True
    # 原始哈希不同、归一化后一致 = 只变了易变值，内容算一致（不是 0 级噪音，
    # 这条路径本来就是「核对过、内容未变」的结论，等价于 D29 的一致）。
    old_norm = str(previous.get("sha_norm") or "")
    return (normalize.hash_state(old_sha, sha, old_norm, sha_norm) == normalize.HASH_RAW_ONLY), True


def _claim_asset(state: dict, signal: dict) -> bool:
    """一份前端文件（或一条汇总）在一轮里只报一次（页面之间共用，不去重就会成倍刷）。"""
    url = str(signal.get("asset") or "")
    # 汇总信号没有具体资源地址，用 _claim_key 区分「新增 15 个」和「移除 15 个」这类
    # 不同清单；_claim_key 只用于本轮去重，不进入判读证据。
    key = str(signal.pop("_claim_key", "") or url)
    if not key:
        return True
    seen = state.setdefault("assets", set())
    if key in seen:
        return False
    seen.add(key)
    return True


def _refs_only_changed(old_refs: set[str], new_refs: set[str]) -> bool:
    """只差「带内容哈希的文件名」才算纯重建（D29：任何文案差异都不许按重建处理）。"""
    if old_refs == new_refs:
        return False
    removed = old_refs - new_refs
    added = new_refs - old_refs
    if not removed or not added:
        return False
    return ({extract.strip_hash_from_url(u) for u in removed}
            == {extract.strip_hash_from_url(u) for u in added})


def _rename_pairs(added: set[str], removed: set[str]
                  ) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """按「去掉内容哈希后的地址」配对，返回 (pairs, left_old, left_new)。

    pairs 是 (旧地址, 新地址)，按新地址排序，同一份清单每轮顺序稳定。
    只有「同 stem 两边都唯一」才配对：同名 chunk 有多个候选时宁可报增删，
    也不猜改名（配错会把真删除 / 真新增压成 0 级噪音，D0-1）。
    """
    old_by_stem: dict[str, list[str]] = {}
    new_by_stem: dict[str, list[str]] = {}
    for url in sorted(removed):
        old_by_stem.setdefault(extract.strip_hash_from_url(url), []).append(url)
    for url in sorted(added):
        new_by_stem.setdefault(extract.strip_hash_from_url(url), []).append(url)
    pairs: list[tuple[str, str]] = []
    left_old: list[str] = []
    for url in sorted(removed):
        stem = extract.strip_hash_from_url(url)
        olds = old_by_stem.get(stem) or []
        news = new_by_stem.get(stem) or []
        if len(olds) == 1 and len(news) == 1:
            pairs.append((url, news[0]))
        else:
            left_old.append(url)
    paired_new = {new for _old, new in pairs}
    left_new = [url for url in sorted(added) if url not in paired_new]
    pairs.sort(key=lambda item: item[1])
    return pairs, left_old, left_new


def _renamed_detail(renamed: list[str]) -> tuple[str, list[str]]:
    """改名清单信号共用的展示文案：最多列 _MAX_RENAMED_SIGNAL_ITEMS 个，其余说清总数。"""
    shown = renamed[:_MAX_RENAMED_SIGNAL_ITEMS]
    detail = "前端资源改名 " + str(len(renamed)) + " 个"
    if shown:
        detail += "：" + "、".join(shown[:3])
        if len(renamed) > 3:
            detail += " 等"
    note = _list_total_note(len(renamed), len(shown), "个未列出（改名）")
    if note:
        detail += "；" + note
    return detail, shown


def _asset_signals(old: dict, ref_kinds: dict[str, str], *, refs_only: bool,
                   content_verified: bool = False,
                   content_different: bool = False,
                   task: dict | None = None) -> list[dict]:
    """资源清单变化 -> 变化事实。

    文档站这一路只比引用地址、**不下载资源内容**，所以「资源改名」不能声称
    内容一致（D29 的 0 级要的是逐字节一致）——事实里如实带上「是否已核对」，
    算不算噪音由模型判断。

    同一份清单会被 71 个页面共用，所以每条事实都带 _claim_key：一轮里同一批
    改名 / 增删只报一次，不按页面重复刷。
    """
    old_refs = set(old.get("ref_urls") or [])
    if not old_refs:
        return []
    new_refs = set(ref_kinds)
    if task is not None:
        # 第三方脚本 / 样式不归我们监控：它们的地址抖动（CDN 参数、埋点版本）
        # 会变成「新增 / 移除前端资源」的假事件。内容比对早就在
        # _page_asset_candidates 里按白名单过滤，这里补上事实层同样的过滤。
        old_refs = {url for url in old_refs if _is_first_party(url, task)}
        new_refs = {url for url in new_refs if _is_first_party(url, task)}
    removed = old_refs - new_refs
    added = new_refs - old_refs
    if not removed and not added:
        return []
    digest = hashlib.sha1(
        ("\n".join(sorted(added)) + "\n--\n"
         + "\n".join(sorted(removed))).encode("utf-8")).hexdigest()[:12]
    if refs_only:
        # 纯重建：一条事实带完整改名清单。只报第一个会把其余改名藏起来（F-11），
        # 判读看到「前端资源改名」却不知道还改了哪些文件。
        pairs, _left_old, _left_new = _rename_pairs(added, removed)
        old_by_new = {new: old for old, new in pairs}
        renamed: list[str] = []
        for url in sorted(added):
            new_name = url.rsplit("/", 1)[-1]
            before = old_by_new.get(url)
            # 配不上对的新文件仍按原名列出（页面路只比文件名的旧展示口径）。
            renamed.append(before.rsplit("/", 1)[-1] + " → " + new_name if before else new_name)
        detail, shown = _renamed_detail(renamed)
        target = sorted(added)[0]
        fact = _file_fact(
            target, action="rename", page="", path="、".join(shown),
            detail=detail + _rebuild_note(True, content_verified, content_different),
            rebuild=content_verified)
        fact["ref_kind"] = ref_kinds.get(target, "other")
        fact["renamed"] = shown
        fact["renamed_urls"] = [{"before": before, "after": after} for before, after in pairs]
        fact["renamed_count"] = len(renamed)
        fact["_claim_key"] = "asset-rename:" + digest
        return [fact]
    facts: list[dict] = []
    # 逐文件事实不带 _claim_key：去重键就是文件地址本身（_claim_asset 的兜底），
    # 71 个页面共用同一份清单时每个文件只报一次，但不会互相顶掉。
    # 移除文案里不能出现「下线」：判读提示词把「功能下线」列为 3 级，
    # 写成「下线前端资源」会把它带回 3 级（D43：按 1 级处理、正常推送）。
    for urls, action, note in ((added, "add", "新增前端资源"),
                               (removed, "remove", "前端资源不再被页面引用")):
        for url in sorted(urls)[:_MAX_ASSET_SIGNAL_ITEMS]:
            facts.append(_file_fact(url, action=action, page="",
                                    path=url.rsplit("/", 1)[-1], detail=note))
    if len(added) > _MAX_ASSET_SIGNAL_ITEMS or len(removed) > _MAX_ASSET_SIGNAL_ITEMS:
        # 截断了就必须说清总数：只列前 10 个等于把其余变化藏起来（F-11）。
        detail = "资源清单变化：新增 " + str(len(added)) + " 个、移除 " + str(len(removed)) + " 个"
        fact = _file_fact(sorted(added or removed)[0], action="summary", page="",
                          path="", detail=detail)
        fact["_claim_key"] = "asset-summary:" + digest
        facts.append(fact)
    return facts




def _notice_text(notice: object) -> str:
    """从公告项里取正文；结构未知时退回规范化 JSON，保证正文变化能被比较。"""
    if isinstance(notice, dict):
        content = notice.get("content")
        if isinstance(content, dict):
            for key in ("zh_CN", "en_US"):
                value = str(content.get(key) or "").strip()
                if value:
                    return value
        elif isinstance(content, str) and content.strip():
            return content.strip()
        for key in ("zh_CN", "en_US", "title", "text", "content"):
            value = notice.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return json.dumps(notice, ensure_ascii=False, sort_keys=True)[:500]
    return str(notice or "").strip()[:500]


def _compare_banner(task: dict, baseline: Baseline,
                    outcome: "Outcome | None" = None, *,
                    full: bool = False) -> tuple[dict | None, bool]:
    """Platform 公告：页面是纯 JS 空壳，公告只能从站点自己的接口拿（D28）。

    返回 (信号或 None, 是否正常比完)。banner 和 notice 分开存基线：
    旧版本的 banner_items 里没有公告，混在一起会在升级首轮误报（H5）。
    outcome 非空时顺手把「这一轮比到的公告数据」收成证据：没抓接口不写；
    轻量轮只有公告条目真的增删才写（否则每 5 分钟往 pending 里塞一份同样的），
    全量轮每轮都写（候选快照要能整份比对）。
    """
    build_url = task.get("banner_url")
    if not build_url:
        return None, True
    did = str(baseline.get("banner_did") or "")
    if not did:
        # did 自己生成并固定：服务端可能按 did 做灰度，每轮换一个会让同一批公告
        # 看起来天天在变。
        did = uuid.uuid4().hex
        baseline.put("banner_did", did)
    url = build_url(did)
    try:
        data = fetch.fetch_json(url, allowed_hosts=task["allowed_hosts"], expect=dict)
    except fetch.FetchError as exc:
        if outcome is not None and isinstance(exc, fetch.FetchBudgetExceeded):
            outcome.observations["banner_budget_exhausted"] = True
        return None, False
    root = data.get("data")
    biz = root.get("biz_data") if isinstance(root, dict) else None
    settings = biz.get("settings") if isinstance(biz, dict) else None
    if not isinstance(settings, dict):
        settings = {}
    # 结构临时缺失时不能把「旧横幅 / 旧公告不见了」当成真实下线。
    # 但「从来没有过」的键缺失只是空，不应让任务永久不完整（复核第 2 条）。
    previous_banner_raw = baseline.get("banner_items")
    had_banner = isinstance(previous_banner_raw, list) and bool(previous_banner_raw)
    previous_notice_raw = baseline.get("notice_items")
    previous_notice_labels = set()
    if isinstance(previous_notice_raw, list):
        previous_notice_labels = {str(x).split("|", 1)[0] for x in previous_notice_raw}

    banner = settings.get("banner")
    value = banner.get("value") if isinstance(banner, dict) else None
    items = value.get("items") if isinstance(value, dict) else None
    if items is None:
        banner_ok = not had_banner
    else:
        banner_ok = isinstance(items, list)

    banner_items: list[str] = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("show") is False:
                continue
            content = item.get("content") if isinstance(item, dict) else None
            if not isinstance(content, dict):
                # 有旧横幅时结构异常就保留旧基线；没有旧横幅时跳过这条，
                # 避免一个没有文字内容的横幅让任务永远不完整。
                if had_banner:
                    banner_ok = False
                continue
            text = str(content.get("zh_CN") or content.get("en_US") or "").strip()
            if text:
                banner_items.append(str(item.get("type") or "info") + "|" + text)
    banner_items.sort()

    # 用量页 / 充值页公告不在 banner 里；只比 banner 会漏掉计费类公告变化。
    # 逐条存正文而不是拼成一整串：拼串会在 1500 字处截断、还会因顺序变化误报（M4）。
    notice_items: list[str] = []
    # settings 整个为空说明接口结构变了，不能把「公告全没了」当成真实下线。
    notice_ok = bool(settings)
    for key, label in (("notice_usage", "用量页公告"), ("notice_topup", "充值页公告")):
        entry = settings.get(key)
        value = entry.get("value") if isinstance(entry, dict) else None
        if not isinstance(value, list):
            # 键缺失 / 为 null / 不是列表：只有之前确实有这一栏的公告时才算异常。
            if label in previous_notice_labels:
                notice_ok = False
            continue
        for item in value:
            if isinstance(item, dict) and item.get("show") is False:
                continue
            text = _notice_text(item)
            if text:
                notice_items.append(label + "|" + text)
    notice_items.sort()

    previous_banner = previous_banner_raw
    if isinstance(previous_banner, list):
        # 兼容旧基线：如果之前把公告混进了 banner_items，先剔除，避免升级首轮误报。
        previous_banner = [x for x in previous_banner
                           if not str(x).startswith(("用量页公告|", "充值页公告|"))]
    else:
        previous_banner = None
    previous_notice = previous_notice_raw
    if not isinstance(previous_notice, list):
        previous_notice = None
    # 结构没抓全时保留旧基线：不能把「接口暂时坏了」当成「公告全下线」。
    if banner_ok:
        baseline.put("banner_items", banner_items)
    if notice_ok:
        baseline.put("notice_items", notice_items)

    banner_added: list[str] = []
    banner_removed: list[str] = []
    if banner_ok and previous_banner is not None:
        banner_added = [x for x in banner_items if x not in previous_banner]
        banner_removed = [x for x in previous_banner if x not in banner_items]
    notice_added: list[str] = []
    notice_removed: list[str] = []
    if notice_ok and previous_notice is not None:
        notice_added = [x for x in notice_items if x not in previous_notice]
        notice_removed = [x for x in previous_notice if x not in notice_items]
    added = banner_added + notice_added
    removed = banner_removed + notice_removed
    ok = banner_ok and notice_ok
    if outcome is not None and (full or added or removed):
        # 公告接口真的抓到了才留证：只收规范化后的条目（类型|正文），
        # 不写接口里的 did / 时间等每轮都可能变的字段（全量轮会永远判「有变化」）。
        # 轻量轮只在公告条目真的增删时写，零变化的轮次不碰 pending。
        _append_evidence(outcome, _evidence_rel(outcome.task_id, "banner.json"),
                         _canonical_json({"banner": banner_items,
                                          "notice": notice_items}))
    if not added and not removed:
        return None, ok
    shown_added = [x.split("|", 1)[-1] for x in added][:_MAX_BANNER_SIGNAL_ITEMS]
    shown_removed = [x.split("|", 1)[-1] for x in removed][:_MAX_BANNER_SIGNAL_ITEMS]
    detail = "公告变化：新增 " + str(len(added)) + " 条、下线 " + str(len(removed)) + " 条"
    # 截断时必须写清还有多少条没列出（判读模型据此知道不能只看这几条下结论）。
    for note in (_list_total_note(len(added), len(shown_added), "条新增未列出"),
                 _list_total_note(len(removed), len(shown_removed), "条下线未列出")):
        if note:
            detail += "（" + note + "）"
    signal = {"kind": "banner", "detail": detail,
              "added": shown_added, "removed": shown_removed,
              "added_count": len(added), "removed_count": len(removed)}
    return signal, ok


# ---------------------------------------------------------------- 前端包类


# 镜像方案：主脚本小到不像真实前端包（多为测试桩）时，解析不到运行时映射只记说明，
# 不按解析失败处理；真实主包解析不到，就必须承认「这一轮没比完整」。
_MIRROR_MIN_PARSE_BYTES = 4096

# CSS 文件里会继续引用字体 / 图片 / @import：最多向外展开三轮（与旧
# webwatch.bundle_mirror.MAX_CSS_EXPAND_ROUNDS 同口径），防止互相 @import 的环。
_MAX_CSS_EXPAND_ROUNDS = 3
# 资源正文的预取窗口：同一时刻最多抓这么多，取走一条就放掉它的响应体。
# 全量轮一轮要抓 600~700 个前端文件，一次性全部抓完再比对，等于把所有响应体
# 连同解码后的文本一起压在内存里（实测多出约 20MB 常驻）；窗口化后只剩几 MB，
# 抓取仍然并发，顺序与失败口径不变。
_ASSET_PREFETCH_WINDOW = 96

# 基线里的内容指纹必须是 sha256（旧基线可能只写了占位值）：不是 sha256 就
# 没有可比的内容指纹，只能补记新基线，不能据此报「内容变化」。
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.I)


def _asset_entry(response: fetch.Response, ref: dict, *, sha: str, size: int,
                 sha_norm: str = "") -> dict:
    """资源基线：哈希 + 体积，脚本还要记下它里面的中文文案（D1 / D0-2）。

    只存文案本身（主包实测约 456 条、5 KB），不存整份包体；完整资源由
    run.py 的 evidence 内容寻址库按版本保留（D39）。runtime_hash 是镜像方案
    从主脚本运行时清单里读到的短哈希：相同就说明这个 chunk 没必要重抓。
    optional 标记 CSS 常量候选：404 属于正常落空，不能当缺文件。
    """
    entry = _entry_from(response, sha=sha, sha_norm=sha_norm, size=size,
                        lines=_line_count(response.text),
                        runtime_hash=str(ref.get("runtime_hash") or ""),
                        role=str(ref.get("role") or "entry"),
                        name=str(ref.get("name") or ""),
                        kind=str(ref.get("kind") or ""),
                        optional=bool(ref.get("optional")))
    return entry


def _sha_like(value: object) -> bool:
    """基线里的 sha 是不是真正的 sha256；占位值不参与内容比较。

    用 fullmatch：`re.match` 的 `$` 会接受尾随换行，`"a"*64 + "\\n"`
    会被误当成合法 sha，拼出带换行的缓存文件名。
    """
    return bool(_SHA256_RE.fullmatch(str(value or "")))


@dataclass
class _MirrorPrefetch:
    """主脚本预抓结果：映射、每个候选的状态 / 错误与回退说明。"""

    prefetched: dict = field(default_factory=dict)
    maps: dict = field(default_factory=lambda: {"js": None, "css": None})
    main_urls: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    error_by_url: dict[str, str] = field(default_factory=dict)
    failures: dict[str, fetch.FetchError] = field(default_factory=dict)
    statuses: dict[str, Any] = field(default_factory=dict)
    sizes: list[int] = field(default_factory=list)
    map_url: str = ""
    fallback: str = ""
    notes: list[str] = field(default_factory=list)


def _map_side_usable(mapping: Any, side: str) -> bool:
    """某一侧映射有没有可用的 chunk 信息。

    JS 侧必须有哈希表；CSS 侧除了哈希表，platform 的「常量式 CSS 分片」
    （.k=e=>"static/"+e+".<常量>.css"）本身也能配合 JS 哈希表生成候选，
    所以只有 constant 也算这一侧可用（frontend.runtime_maps_usable 对
    「只有 constant、没有 JS」整体返回 False，不能直接拿来判断单侧）。
    """
    if not isinstance(mapping, dict):
        return False
    if side == "css":
        hashes = mapping.get("hashes")
        if isinstance(hashes, dict) and any(str(value or "").strip()
                                            for value in hashes.values()):
            return True
        return bool(str(mapping.get("constant") or "").strip())
    return frontend.runtime_maps_usable({"js": mapping, "css": None})


def _maps_source_url(per_url: dict[str, dict]) -> str:
    """真正产出可用映射的 URL：优先 JS 哈希表，其次 CSS 哈希表 / 常量。"""
    for url, maps in per_url.items():
        if _map_side_usable(maps.get("js"), "js"):
            return url
    for url, maps in per_url.items():
        if _map_side_usable(maps.get("css"), "css"):
            return url
    return ""


def _prefetch_main_scripts(task, page_url: str, html: str, entry: dict, *,
                           full: bool) -> _MirrorPrefetch:
    """抓主脚本并解析运行时资源清单（镜像方案）。

    页面 200 用 HTML 里的主脚本候选；页面 304 没有 HTML，从基线 main_js_urls 取，
    没有就把 entry.assets 里所有像主脚本的键都取出来（不能只取第一个，也不能把
    CSS 误当主脚本）。每个候选的 status / error 都记录，供调用方判断完整性。

    回退规则只有两条：
    - **所有请求都 304（没有 200、没有错误）**才允许整体沿用 entry.runtime_maps；
    - 200 只解析出一边映射、旧基线有另一边时，缺哪边补哪边并在 notes 写清。
    有任何 200 解析失败或请求错误，不得静默回退旧 maps；两边都没有就是本轮 mirror
    失败（由调用方按主脚本大小决定报 #mirror）。
    """
    result = _MirrorPrefetch()
    if not task.get("mirror"):
        return result
    if html:
        urls = frontend.main_script_urls(html, page_url, allowed_hosts=task["allowed_hosts"])
    else:
        urls = [str(item) for item in (entry.get("main_js_urls") or [])
                if item and _is_first_party(str(item), task)]
        if not urls:
            # 兼容升级前建的基线：没有 main_js_urls / role，只能按 URL 形状认主脚本。
            assets = entry.get("assets")
            if isinstance(assets, dict):
                urls = [str(url) for url in assets
                        if frontend.is_main_script_url(str(url)) and _is_first_party(str(url), task)]
        if not urls and entry.get("main_js_url"):
            candidate = str(entry["main_js_url"])
            if _is_first_party(candidate, task):
                urls = [candidate]
    result.main_urls = urls[:10]
    stored = entry.get("runtime_maps")
    old_maps = stored if isinstance(stored, dict) else {}
    old_usable = frontend.runtime_maps_usable(old_maps)
    # 升级前的老基线没记过运行时映射：不能吃 304，否则永远发现不了 chunk。
    bootstrapping = not old_usable
    parsed = {"js": None, "css": None}
    per_url: dict[str, dict] = {}
    # 主脚本之间也没有依赖：并发抓、按同样顺序解析。顺序仍然有意义（先解析出的
    # 映射先合并），所以结果按输入顺序取，不按谁先回来。
    jobs: list[fetch.FetchJob] = []
    for url in result.main_urls:
        old = (entry.get("assets") or {}).get(url) or {}
        if not isinstance(old, dict):
            old = {}
        jobs.append(fetch.FetchJob(
            url=url, accept=fetch.ACCEPT_ANY,
            extra_headers={} if bootstrapping else _validators(old, full)))
    responses = fetch.fetch_many(jobs, allowed_hosts=task["allowed_hosts"])
    for url, response in zip(result.main_urls, responses):
        if isinstance(response, fetch.FetchError):
            message = type(response).__name__ + ": " + str(response)
            result.statuses[url] = "error"
            result.error_by_url[url] = message
            result.failures[url] = response
            result.errors.append(message)
            continue
        result.prefetched[url] = response
        result.statuses[url] = response.status
        if response.status == 304:
            continue
        text = response.text or ""
        result.sizes.append(len(text.encode("utf-8", "replace")))
        maps = frontend.parse_runtime_maps(text)
        per_url[url] = maps
        parsed["js"] = frontend.merge_runtime_maps(parsed["js"], maps.get("js"))
        parsed["css"] = frontend.merge_runtime_maps(parsed["css"], maps.get("css"))
    # ② 200 只解析出一边：缺的那边先从旧基线补齐（保留说明），再做可用性判断。
    #    必须放在「parsed 可用就直接返回」之前，否则「只解析出 JS、旧基线有 CSS
    #    常量 / 哈希」会被提前返回吞掉，平台 CSS 候选整类丢失。
    any_side = any(_map_side_usable(maps.get("js"), "js")
                   or _map_side_usable(maps.get("css"), "css")
                   for maps in per_url.values())
    merged = {"js": parsed.get("js"), "css": parsed.get("css")}
    filled: list[str] = []
    if any_side:
        if not _map_side_usable(merged.get("js"), "js") \
                and _map_side_usable(old_maps.get("js"), "js"):
            merged["js"] = old_maps.get("js")
            filled.append("JS")
        if not _map_side_usable(merged.get("css"), "css") \
                and _map_side_usable(old_maps.get("css"), "css"):
            merged["css"] = old_maps.get("css")
            filled.append("CSS")
    if frontend.runtime_maps_usable(merged):
        result.maps = merged
        if filled:
            result.fallback = "side"
            result.map_url = (_maps_source_url(per_url)
                              or str(entry.get("main_js_url") or result.main_urls[0]))
            result.notes.append("本轮只解析出部分运行时清单，缺失的 "
                                + "、".join(filled) + " 沿用上一版")
        else:
            result.map_url = _maps_source_url(per_url)
        return result
    # ① 全部 304 且没有任何错误：允许整体沿用上一版映射（这是唯一的整体回退）。
    statuses = [result.statuses.get(url) for url in result.main_urls]
    all_304 = (bool(result.main_urls) and not result.errors
               and all(status == 304 for status in statuses))
    if all_304 and old_usable:
        result.maps = {"js": old_maps.get("js"), "css": old_maps.get("css")}
        result.fallback = "stored"
        result.map_url = str(entry.get("main_js_url") or result.main_urls[0])
        result.notes.append("主脚本全部 304：整体沿用上一版运行时清单")
        return result
    return result


def _chunk_shrink_limit(previous_count: int) -> float:
    """资源清单骤减阈值（R6）：清单小按一半，清单大按九成。

    清单小（<10）的任务改动频繁，正常替换就可能少一半，阈值放松；
    清单大时少 10% 几乎只能是解析不完整（主脚本换写法 / CSS 展开失败）。
    """
    return 0.5 if previous_count < _ASSET_SHRINK_BIG_LIST else 0.9


def _add_static_asset(static_assets: list[dict], static_urls: set[str],
                      item: dict) -> None:
    """静态资源去重入列：同一个 URL 只留第一次出现的形态（role / optional 不丢）。"""
    url = str(item.get("url") or "")
    if not url or url in static_urls:
        return
    static_urls.add(url)
    static_assets.append(item)


def _collect_asset_plan(
        task: dict, entry: dict, outcome: Outcome, *,
        page_url: str, html: str, served_304: bool, mirror: _MirrorPrefetch,
        mirror_used: bool, main_js_url: str, previous_chunks: dict[str, dict],
        full: bool = False,
) -> tuple[list[dict], list[dict], set[str], set[str], bool, bool]:
    """排这一轮要比的前端资源清单（P-CMP-02 拆段之一）。

    顺序不能动：HTML 直接引用的静态资源合并 → 镜像入口校验（报 #mirror）→
    运行时清单合并（CSS 展开候选）→ 已确认落空的常量候选 → 运行时清单骤减保护
    → max_assets 截断。返回 (static_assets, assets, known_optional_missing,
    optional_missing_now, assets_truncated, runtime_shrunk)：assets 之后还会被
    比对池按 CSS 展开追加，optional_missing_now 由比对池边比边补、最后写进基线。
    本段不产生信号、不改 covered / total。
    """
    # 镜像入口校验要用：mirror 任务必须能证明主脚本入口（与 main_js_url 同一来源）。
    mirror_enabled = bool(task.get("mirror"))
    main_urls = mirror.main_urls
    # 页面直接引用的静态资源（含 <base> / link / 图片 / 字体 / manifest）。
    # 304 时拿基线里的 entry_assets；老基线没有它才退回 assets 的键。
    static_assets: list[dict] = []
    static_urls: set[str] = set()
    assets_truncated = False

    if served_304:
        stored_entries = entry.get("entry_assets")
        if isinstance(stored_entries, list):
            for item in stored_entries:
                if isinstance(item, dict) and item.get("url"):
                    _add_static_asset(static_assets, static_urls, dict(item))
        else:
            for url in dict(entry.get("assets") or {}):
                text_url = str(url)
                _add_static_asset(static_assets, static_urls,
                                  {"url": text_url,
                                   "kind": frontend.kind_for_url(text_url),
                                   "role": "entry"})
    else:
        # 页面 200 时不再无条件继承上一版的字体 / 图片：页面和 CSS 都成功重解析后，
        # 旧资源是否还在由当前引用决定；CSS 命中 304 或抓取失败时由
        # _compare_asset_pool 的 preserve_children 按 CSS 父子图补回。
        for item in frontend.page_assets(html, page_url,
                                         allowed_hosts=task["allowed_hosts"]):
            _add_static_asset(static_assets, static_urls, dict(item))
        # entry 级回填（R7）：页面 200 但一个入口资源都没解析出来，说明这份 HTML
        # 不可信（截断 / 反爬返回空壳 / 改版把资源挪到别处）。这时按当前 HTML 算
        # 「移除」等于把整站前端判成下线——沿用上一版入口资源，等下一轮再看。
        has_entry = any(str(item.get("role") or "") == "entry" for item in static_assets)
        if not has_entry:
            backfilled = 0
            for item in entry.get("entry_assets") or []:
                if (isinstance(item, dict) and item.get("url")
                        and str(item.get("role") or "") == "entry"):
                    _add_static_asset(static_assets, static_urls, dict(item))
                    backfilled += 1
            if backfilled:
                assets_truncated = True
                outcome.notes.append(
                    f"页面 HTML 没解析出入口资源，沿用上一版 {backfilled} 个，本轮不按移除处理")
    if mirror_enabled and not main_urls:
        # mirror 任务必须能证明主脚本入口：只要识别不到 main/index/app 这类
        # 入口就报 #mirror，不管页面里有没有别的普通脚本（chunk.js 之类不算
        # 主脚本入口，不能靠它静默 complete）。
        _result(outcome, page_url + "#mirror", STATUS_PARSE_FAILED, "未识别到主脚本入口，本轮无法确认按需 chunk")
    elif mirror_enabled and mirror.errors:
        # 主脚本候选抓取失败不能判完整，即使别的候选侥幸解析出了映射。
        failed_names = [url.rsplit("/", 1)[-1] for url in main_urls if url in mirror.error_by_url]
        budget = any(isinstance(item, fetch.FetchBudgetExceeded)
                     for item in mirror.failures.values())
        outcome.results.append(ObjectResult(
            key=page_url + "#mirror",
            status=STATUS_TRUNCATED if budget else STATUS_FETCH_FAILED,
            detail=("主脚本抓取预算耗尽，本轮无法确认按需 chunk："
                    if budget else "主脚本抓取失败，本轮无法确认按需 chunk：")
                   + "、".join(failed_names[:5])))
    elif mirror_enabled and not mirror_used:
        largest = max(mirror.sizes or [0])
        # 小测试桩（<4KB）解析不到映射按兼容处理；真实大脚本解析为空必须报。
        if largest >= _MIRROR_MIN_PARSE_BYTES or not mirror.sizes:
            outcome.results.append(ObjectResult(
                key=page_url + "#mirror", status=STATUS_PARSE_FAILED,
                detail="主脚本运行时资源清单不可用，本轮无法确认按需 chunk 是否变化"))

    static_optional = {str(item["url"]): bool(item.get("optional")) for item in static_assets}
    assets = frontend.mirror_assets(main_js_url, mirror.maps, static_assets)
    for ref in assets:
        if static_optional.get(str(ref.get("url") or "")):
            ref["optional"] = True
    # 平台常量式 CSS 候选多数是预期 404；已知落空的候选不能在每 5 分钟普通轮
    # 反复请求（321 个候选 × 每轮会形成明显的流量/耗时）。记在基线里，普通轮
    # 跳过，full=True 再全量复核，常量变化后 URL 变化自然重新探测。
    optional_urls = {str(ref.get("url") or "") for ref in assets if ref.get("optional")}
    known_optional_missing = {
        str(url) for url in (entry.get("optional_missing") or ())
        if str(url) in optional_urls
    }
    optional_missing_now: set[str] = set(known_optional_missing)
    current_chunk_count = sum(1 for ref in assets if str(ref.get("role") or "") == "chunk")
    runtime_shrunk = False
    # 骤减阈值分两档（R6）：清单小（<10 个）时按「少于一半」判，改动频繁、误报代价高；
    # 清单大时少 10% 就算异常——那多半是解析不完整，不能把半套清单当「删了几百个 chunk」。
    keep_ratio = _chunk_shrink_limit(len(previous_chunks))
    if (not served_304 and mirror_used and not mirror.errors and not mirror.failures
            and len(previous_chunks) >= 4
            and current_chunk_count < len(previous_chunks) * keep_ratio):
        # 运行时清单骤减多半是解析不完整（或主脚本换写法）：先保留旧 chunk，
        # 不能把半套清单当「删除了几百个 chunk」写进基线。
        # 主脚本抓取失败 / 预算耗尽的轮次不能计入收缩 streak（R4-2 / M-2）。
        runtime_shrunk = True
        outcome.results.append(ObjectResult(
            key=page_url + "#mirror", status=STATUS_PARSE_FAILED,
            detail="运行时清单从 " + str(len(previous_chunks)) + " 降到 "
                   + str(current_chunk_count) + "，疑似解析不完整，本轮不按删除处理"))
        outcome.notes.append("运行时清单异常收缩，保留上一版 chunk，本轮不按删除处理")
    max_assets = task.get("max_assets")
    if isinstance(max_assets, int):
        limit = max(0, max_assets)
        if len(assets) > limit:
            assets_truncated = True
            if full:
                for item in assets[limit:]:
                    _full_asset(outcome, str(item["url"]), reason="scope_limit")
                _result(outcome, page_url + "#assets", STATUS_TRUNCATED, "前端清单超出配置上限")
            assets = assets[:limit]
    return (static_assets, assets, known_optional_missing, optional_missing_now,
            assets_truncated, runtime_shrunk)


def _optional_missing_confirmed(exc: fetch.FetchError) -> bool:
    """可选候选（CSS 常量拼出来的地址）是否「确认不存在」。

    只有服务端明确回 404 / 410 才算；超时、5xx、解析失败、抓取预算耗尽都不是
    结论。以前把整个 FetchError 都当成落空，会把一次瞬时 503 / 预算耗尽写成
    基线里的 optional_missing，之后普通轮直接跳过这个地址（要等每日全量才
    重试），本轮覆盖率还记成 100%，等于静默漏报。
    """
    return int(exc.status) in (404, 410)


def _asset_needs_fetch(ref: dict, old_asset: dict, *, full: bool,
                       known_optional_missing: set[str],
                       mirror: "_MirrorPrefetch") -> bool:
    """这一条资源本轮到底要不要发请求（预取与比对循环共用同一套判断）。

    条件抄自循环里的两处跳过：已确认落空的平台 CSS 候选（普通轮）、运行时清单
    命中同一个 runtime_hash 的 chunk（非全量轮）、主脚本已经预抓过的地址。
    两处只要有一处不同步，就会多抓（浪费预算）或少抓（结论缺失）。
    """
    url = str(ref.get("url") or "")
    if not url or url in mirror.prefetched or url in mirror.error_by_url:
        return False
    if bool(ref.get("optional")) and not full and url in known_optional_missing:
        return False
    if (ref.get("role") == "chunk" and ref.get("runtime_hash")
            and old_asset.get("sha") and not full
            and str(old_asset.get("runtime_hash") or "") == str(ref["runtime_hash"])):
        return False
    return True


class _AssetPrefetch:
    """按 planned 顺序分批并发预取资源正文，取走一条就放掉它的响应体。

    为什么并发：镜像方案下一轮要抓几百个 chunk，串行抓的时间几乎全花在等网络上，
    而资源之间没有任何依赖。并发只省时间、不改结论——比对只依赖响应本身，
    不依赖抓取顺序；失败也存进结果，由循环按同一套失败口径处理（不重复请求）。

    为什么分批：一次性把整轮要抓的文件全部抓完再逐个比，等于让所有响应体（以及
    解码后的文本）同时活在内存里，全量轮实测多吃约 20MB。这里只保留一个窗口，
    取走即弃；抓取仍然并发，顺序、请求头、失败口径与一次性预取完全一致。
    """

    def __init__(self, task: dict, planned: list[dict],
                 previous_assets: dict[str, dict], *, full: bool,
                 known_optional_missing: set[str], mirror: "_MirrorPrefetch",
                 window: int = _ASSET_PREFETCH_WINDOW) -> None:
        self._task = task
        self._planned = planned
        self._previous = previous_assets
        self._full = full
        self._known_optional_missing = known_optional_missing
        self._mirror = mirror
        self._window = max(1, int(window))
        self._cursor = 0
        self._buffer: dict[str, Any] = {}

    def take(self, url: str) -> Any:
        """取这个地址的预取结果（Response / FetchError）；没预取到返回 None。"""
        found = self._buffer.pop(url, None)
        if found is not None:
            return found
        # 窗口里没有：可能是「本轮不抓」的条目，也可能是循环中途追加的地址。
        # 每次推进至少消耗一条引用，所以不会空转。
        while self._cursor < len(self._planned):
            self._fill()
            found = self._buffer.pop(url, None)
            if found is not None:
                return found
        return None

    def _fill(self) -> None:
        jobs: list[fetch.FetchJob] = []
        urls: list[str] = []
        while self._cursor < len(self._planned) and len(jobs) < self._window:
            ref = self._planned[self._cursor]
            self._cursor += 1
            url = str(ref.get("url") or "")
            if not url:
                continue
            old_asset = self._previous.get(url) or {}
            if not isinstance(old_asset, dict):
                old_asset = {}
            if not _asset_needs_fetch(ref, old_asset, full=self._full,
                                      known_optional_missing=self._known_optional_missing,
                                      mirror=self._mirror):
                continue
            jobs.append(fetch.FetchJob(url=url, accept=fetch.ACCEPT_ANY,
                                       extra_headers=_validators(old_asset, self._full)))
            urls.append(url)
        if not jobs:
            return
        results = fetch.fetch_many(jobs, allowed_hosts=self._task["allowed_hosts"])
        self._buffer.update(zip(urls, results))


def _prefetch_asset_bodies(task: dict, planned: list[dict],
                           previous_assets: dict[str, dict], *, full: bool,
                           known_optional_missing: set[str],
                           mirror: "_MirrorPrefetch") -> _AssetPrefetch:
    """本轮资源正文的预取窗口：构造时不发请求，循环取到哪条才抓到哪条。"""
    return _AssetPrefetch(task, planned, previous_assets, full=full,
                          known_optional_missing=known_optional_missing,
                          mirror=mirror)


def _fetch_asset(task: dict, url: str, old_asset: dict, *, full: bool,
                 prefetched: _AssetPrefetch | None) -> fetch.Response:
    """抓一个前端文件：优先用本轮并发预取的结果，没有就单抓。

    预取里存的是 Response 或 FetchError；后者说明重试已经做过了，原样抛出，
    让调用方的失败分支（覆盖率 / 待补清单）保持只有一份实现，不会因为
    「并发版多一次请求」把同一件事记两遍。
    """
    cached = prefetched.take(url) if prefetched is not None else None
    if isinstance(cached, fetch.FetchError):
        raise cached
    if cached is not None:
        return cached
    return fetch.fetch_with_retry(url, allowed_hosts=task["allowed_hosts"],
                                  accept=fetch.ACCEPT_ANY,
                                  extra_headers=_validators(old_asset, full))


def _compare_asset_pool(
        task: dict, entry: dict, outcome: Outcome, *,
        served_304: bool, full: bool, mirror: _MirrorPrefetch,
        assets: list[dict], static_assets: list[dict],
        previous_assets: dict[str, dict], known_optional_missing: set[str],
        optional_missing_now: set[str],
        css_graph: dict[str, list[str]] | None = None, assets_truncated: bool = False,
) -> tuple[dict[str, dict], list[dict], list[dict], list[dict], list[dict],
           list[dict], int, list[str]]:
    """逐个资源比内容（P-CMP-02 拆段之二）。

    这一段的每个 continue 就是 D23 / D24 的计数口径：只有真的拿到结论（重抓逐
    字节比过 / 304 / runtime_hash 相同 / sha 相同 / 确认落空）才加 covered，失败
    与跳过不加，覆盖率才会真的下降。返回 (current_assets, changed_assets,
    added_assets, rebuilt_pairs, raw_only_assets, still_pending, failed,
    failed_urls)。

    rebuilt_pairs 是「按去哈希文件名找回上一版」的配对，每项
    {before, after, ref_kind, content_verified}：sha 相同或归一化一致
    （只变了易变值）都算内容没变，把 content_verified 置 True；改名 + 内容也
    变了的那对仍保留，交给 changed_assets 按内容变化报（改名只作附加字段，
    绝不因此降级）。
    """
    static_urls = {str(item.get("url") or "") for item in static_assets}
    changed_assets: list[dict] = []
    added_assets: list[dict] = []
    rebuilt_pairs: list[dict] = []
    # 只变了易变值（归一化后一致）的前端资源：不报内容变化，但必须留痕（0 级）。
    raw_only_assets: list[dict] = []
    current_assets: dict[str, dict] = {}
    still_pending: list[dict] = []
    announce_pending = {item["url"] for item in entry.get("pending_assets") or ()
                        if isinstance(item, dict) and item.get("url") and item.get("announce_add")}

    def remember_pending(ref: dict) -> None:
        url = ref["url"]
        item = {"url": url, "kind": ref["kind"]}
        if url in announce_pending or (entry.get("html_sha") and not served_304
                                       and (not task.get("mirror") or entry.get("mirror_schema"))):
            item["announce_add"] = True
        still_pending.append(item)

    failed = 0
    failed_urls: list[str] = []
    planned = list(assets)
    previous_css = entry.get("css_graph") or {}
    css_graph = css_graph if css_graph is not None else {}
    priority: dict[str, int] = {}
    if full:
        priority = {url: index for index, url in enumerate(entry.get("full_pending_assets") or ())}
        # 旧图只决定先抓哪个父件；子件仍必须由本轮父件响应确认引用。
        while True:
            parents = {parent: min(priority[child] for child in children if child in priority)
                       for parent, children in previous_css.items()
                       if parent not in priority and any(child in priority for child in children)}
            if not parents:
                break
            priority.update(parents)
        planned.sort(key=lambda ref: priority.get(str(ref.get("url") or ""), float("inf")))
        for ref in planned:
            if ref.get("url"):
                _full_asset(outcome, str(ref["url"]))
    planned_urls = {str(ref.get("url") or "") for ref in planned}
    # 平坦的待补列表仍按顺序进既有的并发窗口。只有本轮待确认的 CSS 父子链
    # 必须先处理优先区，否则首批普通资源可能先耗光预算。
    gated = bool(priority and any(parent in planned_urls and any(child in priority for child in children)
                                  for parent, children in previous_css.items()))
    prefetched = _prefetch_asset_bodies(
        task, [ref for ref in planned if ref.get("url") not in priority] if gated else planned,
        previous_assets, full=full, known_optional_missing=known_optional_missing, mirror=mirror)

    def add_ref(ref: dict, *, confirmed: bool = True) -> None:
        url = str(ref.get("url") or "")
        if not url or url in planned_urls:
            return
        planned_urls.add(url)
        if confirmed and url in priority:
            insert_at = index
            while (insert_at < len(planned)
                   and priority.get(planned[insert_at]["url"], float("inf")) <= priority[url]):
                insert_at += 1
            planned.insert(insert_at, ref)
        else:
            planned.append(ref)
        if full:
            _full_asset(outcome, url)
        _add_static_asset(static_assets, static_urls,
                          {key: value for key, value in ref.items()
                           if not str(key).startswith("_")})

    def preserve_children(url: str, ref: dict) -> None:
        if str(ref.get("kind") or "") not in ("css", "style"):
            return
        if url in previous_css:
            children = previous_css[url]
            css_graph[url] = children
        elif url in previous_assets:
            # 老基线没有 CSS 父子图：用旧 entry_assets 兜底，但不能把全量旧资源
            # 写死成这份 CSS 的真实子图（会把别的 CSS 已删除的资源一直兜回来）。
            children = [str(item["url"]) for item in entry.get("entry_assets") or ()
                        if item.get("url") and item.get("role") == "asset"]
        else:
            # 本轮新出现且抓取失败的 CSS：没有旧资产可保，也不伪造父子关系。
            return
        for child in children:
            add_ref({"url": child, "kind": frontend.kind_for_url(child), "role": "asset",
                     "_depth": int(ref.get("_depth") or 0) + 1}, confirmed=False)

    index = 0
    while index < len(planned):
        ref = planned[index]
        index += 1
        url = str(ref.get("url") or "")
        if not url:
            continue
        is_optional = bool(ref.get("optional"))
        if is_optional and not full and url in known_optional_missing:
            # 已确认落空的平台 CSS 候选：普通轮跳过；full 轮仍会重新探测。
            # 它本轮不参与比对，所以不进 total（否则覆盖率永远差这几项）。
            continue
        # 进入本轮比对范围；covered 只在下面各「拿到结论」的分支里加，
        # 失败 / 拿不到结论的分支不加，覆盖率才会真的下降（D24）。
        outcome.total += 1
        old_asset = previous_assets.get(url) or {}
        if not isinstance(old_asset, dict):
            old_asset = {}
        # 镜像方案的关键省流：运行时清单里的 chunk 名字自带内容哈希，上一版又记过
        # 同一个 runtime_hash，说明内容不可能变，直接复用，不必每轮把几百个 chunk
        # 全下载一遍。full=True 是每日全量对账，必须失效（重新抓、重写证据）。
        if (ref.get("role") == "chunk" and ref.get("runtime_hash")
                and old_asset.get("sha") and not full
                and str(old_asset.get("runtime_hash") or "") == str(ref["runtime_hash"])):
            # 文件名带内容哈希且基线记过同一个 runtime_hash：内容不可能变，
            # 这是基线证据给出的结论（不是新下载），计入 covered。
            outcome.covered += 1
            current_assets[url] = old_asset
            continue
        asset_response = mirror.prefetched.get(url)
        if asset_response is None and url in mirror.error_by_url:
            # 主脚本预抓已经失败过，不再重复请求；预算耗尽按软截断，其余按一次失败记录（R5-2/M-5）。
            mirror_exc = mirror.failures.get(url) or fetch.FetchError(
                url, mirror.error_by_url[url])
            if isinstance(mirror_exc, fetch.FetchBudgetExceeded):
                if full:
                    _full_asset(outcome, url, reason="budget", detail=str(mirror_exc))
                if not outcome.observations.get("asset_budget_exhausted"):
                    outcome.observations["asset_budget_exhausted"] = True
                    outcome.results.append(ObjectResult(
                        key=str(task.get("url") or "") + "#assets",
                        status=STATUS_TRUNCATED, detail=str(mirror_exc)))
                if old_asset:
                    current_assets[url] = old_asset
                elif not is_optional:
                    remember_pending(ref)
                preserve_children(url, ref)
                continue
            if is_optional:
                continue
            failed += 1
            failed_urls.append(url)
            if full:
                _fetch_issue(outcome, url, mirror_exc, full=True)
            if old_asset:
                current_assets[url] = old_asset
            else:
                remember_pending(ref)
            preserve_children(url, ref)
            continue
        if asset_response is None:
            try:
                asset_response = _fetch_asset(task, url, old_asset, full=full,
                                              prefetched=None if gated and url in priority else prefetched)
            except fetch.FetchError as exc:
                if isinstance(exc, fetch.FetchBudgetExceeded):
                    # 预算耗尽不是资源坏了：记软截断，本轮没比完，下轮接着比。
                    if full:
                        _full_asset(outcome, url, reason="budget", detail=str(exc))
                    if not outcome.observations.get("asset_budget_exhausted"):
                        outcome.observations["asset_budget_exhausted"] = True
                        outcome.results.append(ObjectResult(
                            key=str(task.get("url") or "") + "#assets",
                            status=STATUS_TRUNCATED, detail=str(exc)))
                    if old_asset:
                        current_assets[url] = old_asset
                    elif not is_optional:
                        remember_pending(ref)
                    preserve_children(url, ref)
                    continue
                if is_optional and _optional_missing_confirmed(exc):
                    # CSS 常量候选：404 / 410 是正常落空，不算失败、不记待补、不报新增。
                    # 「确认不存在」本身就是一个结论，所以计入 covered。
                    optional_missing_now.add(url)
                    if full:
                        _full_asset(outcome, url, reason="not_found", detail=str(exc))
                    outcome.covered += 1
                    continue
                # 其余失败（超时 / 5xx / 解析失败 / 预算耗尽）不是「不存在」：
                # 按真实失败记，本轮不完整，下一轮重新探测；绝不写进 optional_missing。
                failed += 1
                failed_urls.append(url)
                if full:
                    _fetch_issue(outcome, url, exc, full=True)
                preserve_children(url, ref)
                if old_asset:
                    current_assets[url] = old_asset  # 失败的资源保留旧记录，别顺手把基线抹掉
                elif not is_optional:
                    # 新资源第一次就没抓到：记进待补清单，下一轮页面 304 时继续补，
                    # 否则基线里没有它，以后它怎么变都不会再被检查（D0-1）。
                    # 可选候选由运行时清单每轮重新生成，不需要进待补清单。
                    remember_pending(ref)
                continue
        if asset_response.status == 304 and (full or not old_asset):
            _fetch_issue(outcome, url, fetch.HTTPStatusError(
                url, "全量或无同址原件时收到 304，缺少前端原文", status=304), full=full)
            failed += 1
            failed_urls.append(url)
            if old_asset:
                current_assets[url] = old_asset
            elif not is_optional:
                remember_pending(ref)
            preserve_children(url, ref)
            continue
        if is_optional:
            optional_missing_now.discard(url)
        settled = False
        if asset_response.status == 304 and old_asset:
            if (not served_304 and str(ref.get("kind") or "") in ("css", "style")
                    and not entry.get("entry_assets")):
                # 老基线没记过 CSS 展开结果：只能再抓一次正文补齐子资源，
                # 否则字体 / 图片 / @import 会整类消失。失败只记说明，不影响主结论。
                try:
                    asset_response = fetch.fetch_with_retry(
                        url, allowed_hosts=task["allowed_hosts"], accept=fetch.ACCEPT_ANY)
                except fetch.FetchError:
                    outcome.notes.append("CSS 正文没抓到，无法展开内嵌资源："
                                         + url.rsplit("/", 1)[-1])
                    # 304 仅确认同址内容未变，不用于跨地址改名配对。
                    settled = True
            else:
                # 304 = 服务器确认内容没变（与页面任务的 304 同口径）。
                # 页面 200 时，上一轮 CSS 展开出的子资源已在上面从 entry_assets
                # 带入 planned；CSS 没变，展开结果就不可能变，不再重复抓正文
                # （实测每轮可省约 680KB 下行）。
                settled = True
        # 重抓 CSS 正文想补齐子资源、结果服务器还回 304：内容确实没变，
        # 这一项已经拿到结论，覆盖率必须跟着加，否则整轮永远判「没比完」。
        if settled or (asset_response.status == 304 and old_asset):
            preserve_children(url, ref)
            outcome.covered += 1
            current_assets[url] = old_asset
            continue
        # CSS 里直接引用的字体 / 图片 / @import 纳入比对；最多展开三轮。
        if (str(ref.get("kind") or "") in ("css", "style")
                and (full or int(ref.get("_depth") or 0) < _MAX_CSS_EXPAND_ROUNDS)):
            children = frontend.css_refs(
                asset_response.text, url, allowed_hosts=task["allowed_hosts"])
            css_graph[url] = children
            for child_url in children:
                add_ref({"url": child_url, "kind": frontend.kind_for_url(child_url),
                         "role": "asset", "name": child_url.rsplit("/", 1)[-1],
                         "_depth": int(ref.get("_depth") or 0) + 1})
        sha, sha_norm = normalize.dual_sha(asset_response.body)
        size = len(asset_response.body)
        old_sha = str(old_asset.get("sha") or "")
        old_norm = str(old_asset.get("sha_norm") or "")
        # 原始哈希变了、归一化后一致 = 只变了访客 IP / CSRF / 请求时间戳这类值。
        # 没有上一版时 old_sha / old_norm 都是空串，入口落 changed（旧实现返回
        # False），后面「新增资源」的分支照旧走到。
        asset_raw_only = (normalize.hash_state(old_sha, sha, old_norm, sha_norm)
                          == normalize.HASH_RAW_ONLY)
        # 只有真的拿到新内容才留证：轻量轮里 CSS 展开会每轮重抓一次（页面 200、
        # CSS 304 时无条件再取正文），如果「抓到 200 就写」，同一份没变的 CSS
        # 会每 5 分钟往 pending 里塞一份（实测 chat 368KB + platform 315KB / 轮）。
        # 全量轮仍然全量写，保证候选快照能整份比对。
        # 只是易变值变了（归一化后一致）不写证据：站点嵌了访客 IP 时每轮都会
        # 换一份字节，写进去等于每 5 分钟往 pending 里塞一份同样的包。留痕走总账。
        saved_asset = (asset_response.status != 304 and (
            full or not _evidence_value(old_asset, "sha") or (not asset_raw_only and old_sha != sha)))
        if saved_asset:
            rel = _asset_evidence_rel(outcome.task_id, url, ref.get("kind"))
            _append_evidence(outcome, rel, bytes(asset_response.body))
            if full:
                _full_asset(outcome, url, path=rel, sha=sha, size=size, reason="saved")
        if old_asset.get("sha") == sha and not saved_asset:
            # 内容逐字节相同：沿用旧记录，不必重新提取。
            current_assets[url] = old_asset
            outcome.covered += 1  # 下载并逐字节比过：结论是「没变」
            continue
        fresh = _asset_entry(asset_response, ref, sha=sha, size=size, sha_norm=sha_norm)
        _retain_evidence_pointer(fresh, old_asset, saved_asset, ("sha", "size", "lines"))
        current_assets[url] = fresh
        if old_asset.get("sha") == sha:
            outcome.covered += 1
            continue
        if asset_raw_only:
            # 判定以归一化哈希为准：内容没变（只变了易变值），不报 asset_content。
            # 基线仍要前进到新的原始哈希，否则下一轮会拿旧值反复报同一条。
            raw_only_assets.append({"url": url, "kind": str(ref.get("kind") or ""),
                                    "before_sha": old_sha, "after_sha": sha,
                                    "norm_sha": sha_norm})
            outcome.covered += 1
            continue
        if not old_asset:
            # 页面 200 重新解析、首次成功：报「新增前端资源」。首轮建基线时
            # 初次启动没看见的旧资产不报新增。已经建立基线后新发现但抓失败
            # 的 URL，要等拿到原件才报，页面本身回 304 也不能吞掉这条事实。
            if entry and (not served_304 or url in announce_pending) and not is_optional:
                added_assets.append({"url": url, "kind": ref["kind"],
                                     "role": str(ref.get("role") or "")})
            outcome.covered += 1  # 新资源下载成功：已核对（首轮建基线也算）
            continue
        if not _sha_like(old_asset.get("sha")):
            # 老基线没有可比的内容指纹：这一轮确实下载并记了新 sha，算核对过；
            # 但没有可比指纹就不能据此报「内容变化」（下面也不产生事实）。
            outcome.covered += 1
            continue
        # 内容变了：只留事实（前后哈希 / 体积 / 行数 + 改名来源）。到底改了什么，
        # 由模型读 full.diff 和 old/ new/ 原文自己看——比对层不再做语义抽取。
        changed_assets.append({
            "url": url, "kind": ref["kind"],
            "before_sha": str(_evidence_value(old_asset, "sha") or ""), "after_sha": sha,
            "before_size": int(_evidence_value(old_asset, "size") or 0), "after_size": size,
            "before_lines": int(_evidence_value(old_asset, "lines") or 0),
            "after_lines": int(fresh.get("lines") or 0),
        })
        outcome.covered += 1  # 逐字节比过且真的变了：这也是一个结论
    # 当前 CSS 展开完成以前不能确认某个旧地址消失。仍在计划中（即使请求失败）
    # 的地址不是改名来源；清单或依赖不完整时宁可保留独立事实，不猜配对。
    if not served_304 and not failed and not assets_truncated:
        pairs, _, _ = _rename_pairs(
            set(current_assets) - previous_assets.keys(), previous_assets.keys() - planned_urls)
        for before, after in pairs:
            old, new = previous_assets[before], current_assets[after]
            if not isinstance(old, dict) or not _sha_like(old.get("sha")) or not _sha_like(new.get("sha")):
                continue
            if old.get("optional") or new.get("optional"):
                continue
            state = normalize.hash_state(old["sha"], new["sha"], old.get("sha_norm"), new.get("sha_norm"))
            unchanged = old["sha"] == new["sha"] or state == normalize.HASH_RAW_ONLY
            if state == normalize.HASH_RAW_ONLY:
                raw_only_assets.append({"url": after, "kind": str(new.get("kind") or ""),
                                        "before_sha": old["sha"], "after_sha": new["sha"],
                                        "norm_sha": new.get("sha_norm", "")})
            rebuilt_pairs.append({"before": before, "after": after, "ref_kind": new.get("kind", ""),
                                  "content_verified": unchanged})
            if not unchanged:
                changed_assets.append({
                    "url": after, "kind": new.get("kind", ""), "renamed_from": before,
                    "before_sha": str(_evidence_value(old, "sha") or ""), "after_sha": new["sha"],
                    "before_size": int(_evidence_value(old, "size") or 0), "after_size": new.get("size", 0),
                    "before_lines": int(_evidence_value(old, "lines") or 0), "after_lines": new.get("lines", 0),
                })
    return (current_assets, changed_assets, added_assets,
            rebuilt_pairs, raw_only_assets, still_pending, failed, failed_urls)


def _asset_rename_signal(pairs: list[dict]) -> dict:
    """纯重建改名 -> 一条事实（带完整改名清单，内容已逐字节核对）。

    pairs 都是 sha 相同或归一化一致证明内容未变的配对
    （_compare_asset_pool 已核对）。按新地址排序保证同一份清单每轮顺序稳定；
    _claim_key 按完整清单指纹去重，多个页面共用同一份前端包时一轮只报一次。
    """
    ordered = sorted(pairs, key=lambda pair: str(pair.get("after") or ""))
    renamed = [str(pair.get("before") or "").rsplit("/", 1)[-1] + " → "
               + str(pair.get("after") or "").rsplit("/", 1)[-1]
               for pair in ordered]
    detail, shown = _renamed_detail(renamed)
    # ref_kind 取第一个非图片 / 非其它项：混有图片改名时也要按脚本 / 样式
    # 走 D29 的 0 级判定（图片本身只比 URL，没有内容核对）。
    target = next((pair for pair in ordered
                   if str(pair.get("ref_kind") or "") not in ("img", "other")),
                  ordered[0])
    fact = _file_fact(str(target.get("after") or ""), action="rename", page="",
                      path="、".join(shown), detail=detail, rebuild=True)
    fact["ref_kind"] = str(target.get("ref_kind") or "other")
    fact["renamed"] = shown
    fact["renamed_urls"] = [{"before": p["before"], "after": p["after"]} for p in ordered]
    fact["renamed_count"] = len(renamed)
    digest = hashlib.sha1(
        ("\n".join(sorted(str(pair.get("before") or "") for pair in ordered))
         + "\n--\n"
         + "\n".join(sorted(str(pair.get("after") or "") for pair in ordered))
         ).encode("utf-8")).hexdigest()[:12]
    fact["_claim_key"] = "asset-rename:" + digest
    return fact


def _asset_content_signals(
        page_url: str, entry: dict, response: fetch.Response, *,
        served_304: bool, previous_assets: dict[str, dict],
        current_assets: dict[str, dict], changed_assets: list[dict],
        added_assets: list[dict], rebuilt_pairs: list[dict],
        raw_only_assets: list[dict], failed: int, assets_truncated: bool,
        skeleton_sha: str,
) -> tuple[list[dict], str, str, str]:
    """把比对结果翻成变化事实（P-CMP-02 拆段之三）。

    只产出事实：页面外壳变了、前端文件逐个变了、资源改名 / 新增 / 移除、
    纯重建是否逐字节核对过。语言包 / 可见文案 / CSS 规则 / 接口清单 / 请求头
    这些「翻译成人话」的信号全部下线——模型直接读 full.diff 与 old/ new/ 原文，
    自己判断算不算变化、属于哪一类。

    返回 (facts, status, page_html_sha, page_html_norm_sha)。
    """
    consumed_before = {str(pair.get("before") or "") for pair in rebuilt_pairs}
    consumed_all = consumed_before | {str(pair.get("after") or "") for pair in rebuilt_pairs}
    # 页面 200 重新解析、资源清单没被截断时，才允许判「移除」；
    # 304 用的是基线清单，本来就没有移除一说。
    removed_assets: list[dict] = []
    if not served_304 and not assets_truncated:
        for url, item in previous_assets.items():
            if url in current_assets:
                continue
            if not isinstance(item, dict):
                continue
            if item.get("optional"):
                continue
            if url in consumed_before:
                continue  # 已被改名配对消费，不是移除
            removed_assets.append({"url": url,
                                   "kind": str(item.get("kind") or "script"),
                                   "role": str(item.get("role") or "")})
    # 配对过的地址从增删里剔除：改名不是新增 / 移除（否则一次重建会报两遍）。
    added_assets = [item for item in added_assets if str(item.get("url") or "") not in consumed_all]
    removed_assets = [item for item in removed_assets
                      if str(item.get("url") or "") not in consumed_all]

    facts: list[dict] = []
    status = STATUS_UNCHANGED
    verified_pairs = [pair for pair in rebuilt_pairs if pair.get("content_verified")]
    if verified_pairs:
        facts.append(_asset_rename_signal(verified_pairs))
    # 移除文案里不能出现「下线」：判读提示词把「功能下线」列为 3 级，
    # 写成「下线前端资源」会把它带回 3 级（D43：按 1 级处理、正常推送）。
    for items, action, note in ((added_assets, "add", "新增前端资源"),
                                (removed_assets, "remove", "前端资源不再被页面引用")):
        for item in items[:_MAX_ASSET_SIGNAL_ITEMS]:
            facts.append(_file_fact(item["url"], action=action, page=page_url,
                                    path=item["url"].rsplit("/", 1)[-1], detail=note))
    if (len(added_assets) > _MAX_ASSET_SIGNAL_ITEMS
            or len(removed_assets) > _MAX_ASSET_SIGNAL_ITEMS):
        # 截断了就必须说清总数：只列前 10 个等于把其余变化藏起来（F-11）。
        facts.append(_file_fact(
            "", action="summary", page=page_url,
            detail="资源清单变化：新增 " + str(len(added_assets))
                   + " 个、移除 " + str(len(removed_assets)) + " 个"))
    for item in raw_only_assets[:10]:
        # 只变了易变值的前端资源：0 级留痕，绝不静默丢弃（task-24）。
        facts.append(_raw_only_signal(
            item["url"], field="asset", before_sha=item["before_sha"],
            after_sha=item["after_sha"],
            detail=item["url"].rsplit("/", 1)[-1]
                   + " 原始哈希变化，归一化后与上一版一致" + RAW_ONLY_DETAIL))
    for item in changed_assets[:_MAX_FACT_FILES]:
        # 改名 + 内容也变了：path 写成「旧名 → 新名」，但级别按内容变化算，
        # 绝不因为「配对成功」降级。
        name = item["url"].rsplit("/", 1)[-1]
        renamed_from = str(item.get("renamed_from") or "")
        path = ((renamed_from.rsplit("/", 1)[-1] + " → " + name) if renamed_from else name)
        fact = _file_fact(
            item["url"], action="change", page=page_url, path=path,
            before_sha=str(item.get("before_sha") or ""),
            after_sha=str(item.get("after_sha") or ""),
            before_size=int(item.get("before_size") or 0),
            after_size=int(item.get("after_size") or 0),
            before_lines=int(item.get("before_lines") or 0),
            after_lines=int(item.get("after_lines") or 0))
        if renamed_from:
            fact["renamed_urls"] = [{"before": renamed_from, "after": item["url"]}]
        facts.append(fact)
    if len(changed_assets) > _MAX_FACT_FILES:
        facts.append(_file_fact(
            "", action="summary", page=page_url,
            detail="另有 " + str(len(changed_assets) - _MAX_FACT_FILES)
                   + " 个前端文件内容变化（未逐条列出，见 full.diff）"))
    if served_304:
        page_html_sha = str(entry.get("html_sha") or "")
        page_html_norm_sha = str(entry.get("html_sha_norm") or "")
    else:
        page_html_sha, page_html_norm_sha = normalize.dual_sha(response.body)
    if entry.get("parse_failed_at") and not entry.get("html_sha") and not served_304:
        # 上一轮只抓到空页占位、这一轮恢复真实正文：按页面内容恢复出变化事实（M-1）。
        status = STATUS_CHANGED
        facts.append(_file_fact(
            page_url, action="change", page=page_url, path="page.html",
            before_sha="", after_sha=page_html_sha,
            before_size=0, after_size=len(response.body),
            before_lines=0, after_lines=_line_count(response.text)))
    if entry.get("html_sha") and entry["html_sha"] != page_html_sha:
        status = STATUS_CHANGED
        # 页面外壳的「纯格式变化」判定：结构哈希（标签 + 属性）与正文节点哈希
        # （去标签后的文本）都一致，才说明用户看不到任何东西。
        old_text_sha = str(entry.get("html_text_sha") or "")
        new_text_sha = old_text_sha if served_304 else extract.text_skeleton_sha(response.text)
        skeleton_same = (bool(entry.get("html_skeleton_sha")) and bool(skeleton_sha)
                         and entry["html_skeleton_sha"] == skeleton_sha
                         and bool(old_text_sha) and old_text_sha == new_text_sha)
        if ((normalize.hash_state(entry.get("html_sha"), page_html_sha,
                                  entry.get("html_sha_norm"), page_html_norm_sha)
                == normalize.HASH_RAW_ONLY) or skeleton_same):
            # 只变了易变值，或注释 / 属性顺序 / 标签间空白 / 行内脚本：0 级留痕。
            facts.append(_raw_only_signal(
                page_url, field="page", before_sha=str(entry["html_sha"]),
                after_sha=page_html_sha,
                detail="页面外壳仅注释 / 属性顺序 / 空白 / 内联脚本或脚本引用变化，"
                       "正文节点未变" + RAW_ONLY_DETAIL))
        else:
            # D29：只有「资源内容逐字节相同 + 只是带哈希的文件名换了」才算纯重建。
            names_changed = set(previous_assets) != set(current_assets)
            refs_only = (bool(verified_pairs) and names_changed and not failed
                         and not added_assets and not removed_assets
                         and not assets_truncated)
            facts.append(_file_fact(
                page_url, action="change", page=page_url, path="page.html",
                before_sha=str(_evidence_value(entry, "html_sha") or ""), after_sha=page_html_sha,
                before_size=int(_evidence_value(entry, "size") or 0),
                after_size=0 if served_304 else len(response.body),
                before_lines=int(_evidence_value(entry, "html_lines") or 0),
                after_lines=0 if served_304 else _line_count(response.text),
                rebuild=refs_only))
    if changed_assets:
        status = STATUS_CHANGED
    if facts and status == STATUS_UNCHANGED:
        # 资源新增 / 移除 / 改名也是变化：没有它们，站点会收到一条「无变化」的
        # 结果却带着信号，计数与事件判定就会对不上。
        status = STATUS_CHANGED
    return (facts, status, page_html_sha, page_html_norm_sha)


def _persist_asset_baseline(
        task: dict, baseline: Baseline, outcome: Outcome, page_url: str,
        entry: dict, response: fetch.Response, *, served_304: bool, full: bool,
        mirror: _MirrorPrefetch, mirror_used: bool, mirror_incomplete: bool,
        mirror_bootstrap: bool,
        runtime_shrunk: bool, shrink_streak: int,
        preserve_old_css: bool,
        css_graph: dict[str, list[str]],
        static_assets: list[dict], current_assets: dict[str, dict],
        main_js_url: str, page_html_sha: str, page_html_norm_sha: str,
        skeleton_sha: str, html_text_sha: str, html_lines: int,
        optional_missing_now: set[str],
        pending_assets: list[dict], still_pending: list[dict],
        signals: list[dict], status: str, failed: int, failed_urls: list[str],
        banner_ok: bool, page_html_bytes: bytes | None,
        raw_only_assets: list[dict],
) -> None:
    """写回基线并把结果 / 证据按固定顺序落进 outcome（P-CMP-02 拆段之四）。

    顺序不能动：先 put 基线（基线先走这次变化就再也报不出来），再写易变值总账
    与 results，最后写证据；mirror 首轮的 asset_url add 过滤必须发生在 results
    之后（它要按结果重算状态）。
    """
    stored_maps = entry.get("runtime_maps")
    old_maps_usable = frontend.runtime_maps_usable(stored_maps)
    main_urls = mirror.main_urls
    # 镜像不可用 / 清单骤减时保留旧 runtime_maps，避免半套清单覆盖基线。
    effective_maps = mirror.maps
    if (not mirror_used or runtime_shrunk or mirror_incomplete) and old_maps_usable:
        effective_maps = {"js": stored_maps.get("js"), "css": stored_maps.get("css")}
    entry_assets = [{key: value for key, value in item.items()
                     if not str(key).startswith("_")}
                    for item in static_assets if item.get("url")]
    # size 也要进基线：下一轮报页面事实时才能给出「前后各多少字节」，
    # 与 _compare_one_page 那条路保持一致（否则外壳这一行永远只有后值）。
    # 304 的 response.body 为空：不能把基线 size 写成 0，否则下一轮真实变化会显示
    # 「体积 0 → N 字节」。沿用上一版记录的 size。
    page_size = int(entry.get("size") or 0) if served_304 else len(response.body)
    new_entry = _entry_from(response, size=page_size,
                            html_sha=page_html_sha,
                            html_sha_norm=page_html_norm_sha,
                            assets=current_assets, entry_assets=entry_assets,
                            main_js_urls=main_urls, runtime_maps=effective_maps)
    # 连续收缩轮数进基线：下一轮才能判断「已经缩了多久」。不缩的轮次不写这个键，
    # 相当于自动清零。
    if shrink_streak:
        new_entry["runtime_shrink_streak"] = int(shrink_streak)
    if css_graph:
        graph = dict(css_graph)
        if preserve_old_css:
            for url, children in (entry.get("css_graph") or {}).items():
                graph.setdefault(url, children)
        new_entry["css_graph"] = graph
    elif preserve_old_css and entry.get("css_graph"):
        new_entry["css_graph"] = entry["css_graph"]
    if full:
        pending = [url for url, row in outcome.full_assets.items()
                   if row["reason"] not in ("saved", "not_found")]
    else:
        pending = list(entry.get("full_pending_assets") or ())
    if pending:
        new_entry["full_pending_assets"] = pending
    # 正文节点哈希：下一轮判断「这次外壳变化是不是纯格式」要用它。
    # 行数进基线：变化时才能给出「前后各多少行」这个事实（旧版正文不留）。
    for key, value in (("html_skeleton_sha", skeleton_sha),
                       ("html_text_sha", html_text_sha),
                       ("html_lines", int(html_lines or 0)),
                       ("optional_missing", sorted(optional_missing_now)),
                       ("main_js_url", main_js_url),
                       ("mirror_errors", mirror.errors[:5]),
                       ("mirror_fallback", mirror.fallback)):
        if value:
            new_entry[key] = value
    if main_urls:
        new_entry["mirror_candidates"] = [
            {"url": url, "status": mirror.statuses.get(url, ""),
             "error": mirror.error_by_url.get(url, "")}
            for url in main_urls
        ]
    # 只在「主脚本存在且映射可用」或「短主脚本无错误」时标记 schema 成功；
    # 首轮主脚本失败时不能标记，否则下一轮会把几百 chunk 报成新增。
    schema_ok = bool(main_urls) and (
        mirror_used or (not mirror.errors
                        and max(mirror.sizes or [0]) < _MIRROR_MIN_PARSE_BYTES))
    # 旧基线首次升级如果只跑 304，没重新解析页面/CSS，静态资源覆盖还不完整：
    # 这一轮可以继续按迁移过滤，但不能提前把 schema 标记为完成；等一次 200
    # 重新解析全量静态资源后再落标记。
    if schema_ok and not (mirror_bootstrap and served_304):
        new_entry["mirror_schema"] = True
    elif entry.get("mirror_schema") is True:
        new_entry["mirror_schema"] = True
    if served_304:
        for key in ("etag", "last_modified"):
            if not new_entry.get(key):
                new_entry[key] = entry.get(key, "")
    pending_map = {item["url"]: item for item in pending_assets + still_pending}
    new_pending = [pending_map[url] for url in sorted(pending_map) if url not in current_assets]
    if new_pending:
        new_entry["pending_assets"] = new_pending
    # 只变了易变值的前端资源单独进总账：它们不产生 results（那会污染覆盖率），
    # 但「为什么没出内容变化」必须查得到（task-24：不许静默）。
    for item in raw_only_assets:
        outcome.ledger_objects.append(ObjectResult(
            key=item["url"], status=STATUS_UNCHANGED,
            signals=[signal for signal in signals
                     if signal.get("kind") == "raw_only_change"
                     and signal.get("asset") == item["url"]],
            raw_sha=item["after_sha"], norm_sha=item["norm_sha"],
            before_raw_sha=item["before_sha"], before_norm_sha=item["norm_sha"]))
    # 失败只能说明「这一项没比成」，不能吞掉已经比出来的变化（D0-1 优先）。
    outcome.results.append(ObjectResult(
        key=page_url, status=status, signals=signals,
        raw_sha=page_html_sha, norm_sha=page_html_norm_sha,
        before_raw_sha=str(entry.get("html_sha") or ""),
        before_norm_sha=str(entry.get("html_sha_norm") or "")))
    if failed and not full:
        outcome.results.append(ObjectResult(
            key=page_url + "#assets", status=STATUS_FETCH_FAILED,
            detail=str(failed) + " 个前端资源没抓到，本轮不算比完："
                   + "、".join(failed_urls[:5])))
    if not banner_ok:
        if outcome.observations.get("banner_budget_exhausted"):
            _result(outcome, page_url + "#banner", STATUS_TRUNCATED,
                    "公告接口抓取预算耗尽，本轮不算比完")
        else:
            _result(outcome, page_url + "#banner", STATUS_FETCH_FAILED,
                    "公告接口没抓到，不能判「公告没变化」")
    if mirror_bootstrap:
        # 首轮只重建前端资源基线：过滤全部 asset_url add（不只 chunk，CSS 里新展开
        # 出来的字体 / 图片也是首轮才进基线，不能报成「新增前端资源」）；
        # 页面 HTML / 公告 / 文案 / 内容变化等真实信号必须保留，过滤后重算状态。
        filtered = 0
        for result in outcome.results:
            if result.key != page_url:
                continue
            kept = []
            for signal in result.signals:
                action = str(signal.get("action") or "")
                summary_of_assets = (
                    action == "summary"
                    and str(signal.get("detail") or "").startswith("资源清单变化："))
                if (str(signal.get("kind") or "") == "file_change"
                        and (action == "add" or summary_of_assets)):
                    # 「资源清单变化：新增 N 个…」是 add 信号的汇总；只过滤 add
                    # 会留下这条汇总，首轮重建照样报出一条「新增几百个资源」。
                    filtered += 1
                    continue
                kept.append(signal)
            result.signals = kept
            if kept:
                result.status = STATUS_CHANGED
            elif result.status in (STATUS_CHANGED, STATUS_NEW, STATUS_GONE):
                result.status = STATUS_UNCHANGED
        outcome.notes.append(
            "镜像方案启用首轮：只重建前端资源基线，不报本次新增的静态资源"
            + ("（已过滤 " + str(filtered) + " 条）" if filtered else ""))
    # 本轮只有易变值变化（归一化后一致）：页面外壳 / 清单都不写新证据版本，
    # 否则站点一旦嵌了访客 IP，每 5 分钟就往 pending 里塞一份同样的文件。
    # 留痕交给差异总账（ledger 的 raw_only_change）。
    only_raw_only_changes = bool(signals) and all(
        str(signal.get("kind") or "") == "raw_only_change" for signal in signals)
    write_task_data = _want_task_data(outcome, full) and not (only_raw_only_changes and not full)
    saved_html = page_html_bytes is not None and (
        write_task_data or not _evidence_value(entry, "html_sha"))
    _retain_evidence_pointer(new_entry, entry, saved_html, ("html_sha", "size", "html_lines"))
    baseline.put(page_url, new_entry)
    if saved_html:
        # 页面外壳证据：全量轮每轮都写；轻量轮只有本轮真的有变化才写
        # （零变化轮不产生文件，pending 才不会被同样的 HTML 撑大）。
        _append_evidence(outcome, _evidence_rel(outcome.task_id, "page.html"), page_html_bytes)
    if task.get("mirror") and write_task_data:
        # 镜像清单：全量轮每轮都写（候选快照要能整份比对）；轻量轮只在真的有
        # 变化时写，否则每 5 分钟往 pending 里塞一份几十 KB 的同样清单。
        manifest = [
            {"url": url, "kind": str(item.get("kind") or ""),
             "sha": str(_evidence_value(item, "sha") or ""),
             "size": int(_evidence_value(item, "size") or 0),
             "role": str(item.get("role") or "")}
            for url, item in sorted(current_assets.items()) if isinstance(item, dict)
        ]
        _append_evidence(outcome, _evidence_rel(outcome.task_id, "manifest.json"),
                         _canonical_json({"page": page_url, "files": manifest}))


def _compare_asset(task, baseline, outcome, *, data_dir, full, conn, **_kw) -> None:
    """chat / platform：页面外壳 + **前端资源内容** + 站点公告接口。

    这两个站点的页面都是纯 JS 空壳（实测可见正文 0 字），所以这里能证明的范围
    就是：页面外壳、前端资源、以及公告接口。报告不许把它说成「整站没变化」。
    资源内容必须比：文件名不变的 JS 改了内容，只比 URL 会漏（D0-1）。

    2026-12-02 起采用镜像方案：解析主脚本运行时清单，把 HTML 没直接引用的
    按需加载 chunk 一并纳入；chunk 名字带内容哈希时只在哈希变化后重抓。

    P-CMP-02 起按段拆成四个私有函数（计划 / 比对池 / 信号 / 落盘），这里只剩
    编排与计数：段内的口径（信号顺序、covered / total）由各段自己保证，跨段的
    先后顺序只在这里定（保留旧 chunk 必须早于整包事实，落盘必须晚于公告计数）。
    """
    page_url = task["url"]
    entry = baseline.get(page_url)
    if not isinstance(entry, dict):
        entry = {}
    # 迁移首轮只认「成功的新 schema 标记」：entry_assets 在首轮主脚本失败时也会
    # 被写入，不能再用它判断是否迁移过，否则下一轮会把几百 chunk 全报成新增。
    # 旧影子基线没有这个标记：即使 runtime_maps 可用，也要等一次页面 200 重新
    # 解析静态资源（含 CSS 内字体/图片）后才算迁移完成。
    mirror_bootstrap = (bool(task.get("mirror")) and bool(entry)
                        and entry.get("mirror_schema") is not True)
    # 计数口径（D23「这轮比了多少资源」）：total = 本轮纳入比对的对象数
    # （页面外壳 + 公告接口 + 前端资源清单），covered = 本轮拿到结论的对象数。
    # 老系统报告的也是清单规模（webwatch/frontend_evidence.py 的 totals.manifest），
    # 口径一致。所谓「拿到结论」= 重新抓到并逐字节比过 / 304 / runtime_hash 相同 /
    # 内容 sha 相同 / 已确认落空的候选。按哈希跳过的不算「新核对」，但它和页面
    # 任务的 304 一样是有证据的「没变」，必须计入 covered：几百个 chunk 每轮都
    # 按哈希跳过，若不算覆盖，覆盖率永远不满，每轮都判「不完整」，D24 变成噪音。
    outcome.total = 1  # 页面外壳
    outcome.covered = 0
    try:
        # 和页面任务一样走带重试的入口：一次瞬时断连不该等于「这个来源没变化」。
        response = fetch.fetch_with_retry(
            page_url, allowed_hosts=task["allowed_hosts"],
            extra_headers=_validators(entry, full), must_contain=("deepseek",),
            allow_empty=True)
    except fetch.FetchError as exc:
        _result(outcome, page_url, _fetch_error_status(exc), str(exc))
        return
    if full and response.status == 304:
        _result(outcome, page_url, STATUS_FETCH_FAILED, "全量未发送条件头但收到 304，缺少页面原文")
        return
    served_304 = response.status == 304 and bool(entry)
    # 200 逐字比过、304 证明没变，两种都算页面外壳拿到了结论。
    outcome.covered += 1
    # 上一轮新出现、但下载失败的前端资源不在基线里；页面 304 时只能靠这份
    # 「待补清单」重试，否则它永远不会被下载，以后怎么变都看不到（D0-1）。
    # 只在 304 时继承：页面返回 200 说明 HTML 已重新解析，不再引用的旧资源
    # 不能一直挂在清单里，否则每轮抓失败、这个来源永久「本轮不算比完」。
    pending_assets: list[dict] = []
    if served_304:
        for item in entry.get("pending_assets") or ():
            if isinstance(item, str):
                pending_assets.append({"url": item, "kind": "script"})
            elif isinstance(item, dict) and item.get("url"):
                pending_assets.append({"url": str(item["url"]),
                                       "kind": str(item.get("kind") or "script"),
                                       **({"announce_add": True} if item.get("announce_add") else {})})
    html = "" if served_304 else response.text
    if not served_304 and not (html or "").strip():
        html_sha, html_norm_sha = normalize.dual_sha(response.body)
        outcome.results.append(ObjectResult(
            key=page_url, status=STATUS_PARSE_FAILED,
            signals=[{"kind": "page_html", "page": page_url, "parse_failed": True,
                      "html_sha": html_sha, "detail": "抓到的页面是空响应"}],
            detail="页面正文为空", raw_sha=html_sha, norm_sha=html_norm_sha,
            before_raw_sha=str(entry.get("html_sha") or ""),
            before_norm_sha=str(entry.get("html_sha_norm") or "")))
        baseline.put(page_url, {**entry, "parse_failed_at": str(
            entry.get("parse_failed_at") or now_iso())})
        if full:
            _append_page_parse_failed(outcome, page_url, html_sha)
        outcome.covered = 0
        return
    skeleton_sha = (str(entry.get("html_skeleton_sha") or "") if served_304
                    else extract.sha256_hex(extract.html_skeleton(html).encode("utf-8")))
    # 正文节点哈希 / 行数：只用来判断「这次外壳变化是不是纯格式」和给出
    # 「前后各多少行」这个事实；原文由证据目录里的 page.html 提供。
    html_text_sha = (str(entry.get("html_text_sha") or "") if served_304
                     else extract.text_skeleton_sha(html))
    html_lines = int(entry.get("html_lines") or 0) if served_304 else _line_count(html)
    # 页面外壳的原始 HTML：304 不写（这一轮没重新拿到正文）；200 也先暂存，
    # 等本轮 status 算出来再决定——站点不给 ETag/Last-Modified 时每轮都是 200，
    # 不能每轮都往 pending 里塞一份没变化的外壳。
    page_html_bytes = bytes(response.body) if response.status == 200 else None
    # 镜像方案：先抓主脚本、解析运行时清单，再和 HTML 直接引用的 script/style 合并。
    # 平台控制台的中文文案在按需 chunk 里，只跟 HTML 直接引用会漏掉整类事件。
    mirror = _prefetch_main_scripts(task, page_url, html, entry, full=full)
    outcome.notes.extend(mirror.notes)
    mirror_used = frontend.runtime_maps_usable(mirror.maps)
    main_urls = mirror.main_urls
    main_js_url = (mirror.map_url or (main_urls[0] if main_urls else "")
                   or str(entry.get("main_js_url") or ""))

    # 上一版资源清单：计划段要判运行时清单是否骤减，比对池要按 sha / 词干
    # 对上旧记录，信号段还要算「移除」和「只是换哈希改名」，只在这里取一次。
    previous_assets = dict(entry.get("assets") or {})
    previous_chunks = {
        url: item for url, item in previous_assets.items()
        if isinstance(item, dict) and (
            str(item.get("role") or "") == "chunk"
            or (not item.get("role") and item.get("runtime_hash")))
    }
    (static_assets, assets, known_optional_missing, optional_missing_now,
     assets_truncated, runtime_shrunk) = _collect_asset_plan(
        task, entry, outcome, page_url=page_url, html=html,
        served_304=served_304, mirror=mirror, mirror_used=mirror_used,
        main_js_url=main_js_url, previous_chunks=previous_chunks, full=full)
    mirror_enabled = bool(task.get("mirror"))
    mirror_incomplete = mirror_enabled and bool(mirror.errors or mirror.failures)
    mirror_small_stub = (mirror_enabled and not mirror_incomplete and not mirror_used
                         and bool(mirror.sizes)
                         and max(mirror.sizes) < _MIRROR_MIN_PARSE_BYTES)
    mirror_broken = mirror_enabled and (
        mirror_incomplete or (not mirror_used and not mirror_small_stub))
    old_streak = int(entry.get("runtime_shrink_streak") or 0)
    if runtime_shrunk and not mirror_incomplete:
        shrink_streak = old_streak + 1
    elif mirror_broken:
        # 主脚本失败/部分失败/预算耗尽：本轮不可观测，保留已累积的 streak（不增不减）
        shrink_streak = old_streak
    else:
        shrink_streak = 0
    accept_shrunk = (runtime_shrunk and not mirror_incomplete
                     and shrink_streak >= _RUNTIME_SHRINK_ALERT_ROUNDS)
    runtime_shrunk_kept = (runtime_shrunk
                           or (mirror_incomplete and mirror_used and bool(previous_chunks))
                           ) and not accept_shrunk
    if accept_shrunk:
        # 连续多轮都缩：接受新清单并按真实删除处理，不能永远保留旧 chunk。
        outcome.results = [
            item for item in outcome.results
            if not (getattr(item, "key", "") == page_url + "#mirror"
                    and "运行时清单从" in str(getattr(item, "detail", "")))]
        outcome.notes = [
            note for note in outcome.notes
            if "运行时清单异常收缩，保留上一版 chunk" not in note]
    css_graph: dict[str, list[str]] = {}
    (current_assets, changed_assets, added_assets,
     rebuilt_pairs, raw_only_assets, still_pending, failed,
     failed_urls) = _compare_asset_pool(
        task, entry, outcome, served_304=served_304, full=full,
        mirror=mirror, assets=assets, static_assets=static_assets,
        previous_assets=previous_assets,
        known_optional_missing=known_optional_missing,
        optional_missing_now=optional_missing_now, css_graph=css_graph,
        assets_truncated=assets_truncated or runtime_shrunk_kept or mirror_broken)
    # mirror 不可用 / 部分失败 / 清单骤减时，上一版 chunk 必须在算整包事实之前
    # 并回来：少了它们的接口 / 文案，整包事实会把还在的接口判成「移除」，基线也会
    # 被覆盖成半套清单。这一步必须在 _bundle_fact_signals 之前，不是信号段的事。
    if (not mirror_used or runtime_shrunk_kept or mirror_incomplete):
        for url, item in previous_chunks.items():
            current_assets.setdefault(url, item)
    preserve_old_assets = (bool(failed) or assets_truncated or runtime_shrunk_kept
                           or mirror_broken)
    if preserve_old_assets:
        # 本轮有资源没比成 / 清单不完整：旧资产不能从基线里被顺手清掉，
        # 否则下一轮恢复后会把同一批资源误报成新增（P2-1 / P2-2）。
        for url, item in previous_assets.items():
            if url not in current_assets and isinstance(item, dict):
                current_assets[url] = item
    (signals, status, page_html_sha,
     page_html_norm_sha) = _asset_content_signals(
        page_url, entry, response, served_304=served_304,
        # 迁移时，旧 schema 仅有 URL 占位而无有效 digest 的条目不能证明删除。
        previous_assets=({url: item for url, item in previous_assets.items()
                          if isinstance(item, dict) and _sha_like(item.get("sha"))}
                         if mirror_bootstrap else previous_assets),
        current_assets=current_assets, changed_assets=changed_assets, added_assets=added_assets,
        rebuilt_pairs=rebuilt_pairs, raw_only_assets=raw_only_assets,
        failed=failed,
        assets_truncated=(assets_truncated or runtime_shrunk_kept or mirror_broken),
        skeleton_sha=skeleton_sha)
    banner_signal, banner_ok = _compare_banner(task, baseline, outcome, full=full)
    if task.get("banner_url"):
        # 公告接口也是本轮的一个比对对象：抓到并解析出结构才算覆盖；
        # 没抓到就是覆盖率缺口（下面还会补一条 #banner 失败项）。
        outcome.total += 1
        if banner_ok:
            outcome.covered += 1
    if banner_signal:
        signals.append(banner_signal)
        status = STATUS_CHANGED
    # 清单连续缩小：前两轮保留旧清单是防解析不完整造成的误报；连续到阈值仍
    # 不恢复，就把「一直在缩」当事实报出来并接受新清单，不再无限保留旧 chunk。
    if accept_shrunk:
        current_chunks = sum(
            1 for ref in assets if str(ref.get("role") or "") == "chunk")
        signals.append(_file_fact(
            "", action="summary", page=page_url,
            detail=("运行时资源清单连续 " + str(shrink_streak) + " 轮异常收缩（上一版 "
                    + str(len(previous_chunks)) + " 个 chunk，本轮只认出 "
                    + str(current_chunks) + " 个）；已接受新清单，按真实删除 / 收缩处理")))
        status = STATUS_CHANGED
    elif shrink_streak == _RUNTIME_SHRINK_ALERT_ROUNDS:
        current_chunks = sum(
            1 for ref in assets if str(ref.get("role") or "") == "chunk")
        signals.append(_file_fact(
            "", action="summary", page=page_url,
            detail=("运行时资源清单连续 " + str(shrink_streak) + " 轮异常收缩（上一版 "
                    + str(len(previous_chunks)) + " 个 chunk，本轮只认出 "
                    + str(current_chunks) + " 个）；已保留旧清单，请检查解析是否完整，"
                    "或确认是否真实删除")))
        status = STATUS_CHANGED
    _persist_asset_baseline(
        task, baseline, outcome, page_url, entry, response, served_304=served_304,
        full=full, mirror=mirror, mirror_used=mirror_used,
        mirror_incomplete=mirror_incomplete,
        mirror_bootstrap=mirror_bootstrap, runtime_shrunk=runtime_shrunk_kept,
        shrink_streak=(0 if accept_shrunk else shrink_streak),
        preserve_old_css=preserve_old_assets,
        css_graph=css_graph,
        static_assets=static_assets, current_assets=current_assets,
        main_js_url=main_js_url, page_html_sha=page_html_sha,
        page_html_norm_sha=page_html_norm_sha, skeleton_sha=skeleton_sha,
        html_text_sha=html_text_sha, html_lines=html_lines,
        optional_missing_now=optional_missing_now,
        pending_assets=pending_assets, still_pending=still_pending,
        signals=signals, status=status, failed=failed,
        failed_urls=failed_urls, banner_ok=banner_ok,
        page_html_bytes=page_html_bytes,
        raw_only_assets=raw_only_assets)


# ---------------------------------------------------------------- 发版 / 提交 / 桌面端

def _due_for_full(task: dict, baseline: Baseline) -> bool:
    """全量检查按自己的间隔跑（npm 全量元数据有好几 MB，不能每轮都拉）。"""
    interval = int(task.get("full_interval_seconds") or 0)
    if interval <= 0:
        return False
    last = str(baseline.meta.get("full_at") or "")
    if not last:
        return True
    try:
        when = datetime.fromisoformat(last)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - when).total_seconds() >= interval


# npm 注册表的 time 字段里混着两个「包的元数据时间」，不是版本发布时间：
# created 是包首次创建、modified 是最近一次改包（每次发布都会刷新）。拿它们和
# 版本时间一起比，每次发版都会多报一条「npm 已发布版本被改动：modified」。
_NPM_META_TIME_KEYS = frozenset({"created", "modified"})
# 「已经报过的版本」最多记多少条：只用于挡住同一版本的第二次报告（dist-tags 档
# 先报、一小时后全量元数据档又看到同一个版本），不参与比对、不影响判级。
_MAX_NPM_REPORTED_VERSIONS = 200


def _npm_reported_versions(baseline: Baseline) -> dict[str, str]:
    """基线里记的「已报版本 -> 报出时间」；坏数据当空，不影响本轮比对。"""
    raw = baseline.get("npm_reported")
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items()}


def _mark_npm_reported(baseline: Baseline, versions: list[str], when: str) -> None:
    """把这一轮报出去的版本记进基线：同一版本的后续档位不再重复出事件。"""
    if not versions:
        return
    reported = _npm_reported_versions(baseline)
    for version in versions:
        reported[str(version)] = when
    if len(reported) > _MAX_NPM_REPORTED_VERSIONS:
        ordered = sorted(reported.items(), key=lambda item: item[1])
        reported = dict(ordered[-_MAX_NPM_REPORTED_VERSIONS:])
    baseline.put("npm_reported", reported)


def _npm_full_check(task: dict, baseline: Baseline, outcome: Outcome,
                    *, full: bool = False,
                    dist_tag_versions: frozenset = frozenset()
                    ) -> tuple[list[dict], dict]:
    """npm 全量元数据：发现「全量元数据里出现新版本」和「老版本被重新发布」两类事。

    dist-tags 只挂 latest / next 等几个标签，老版本补丁（例如 0.2.2-rc.6）不会
    出现在 dist-tags 里；只看 dist-tags 会漏掉这类新版本，所以版本集合差也要报。
    但 dist-tags 已经覆盖过的版本（本轮挂着 / 之前报过）不能再报一次：同一次发布
    会被两档各出一条事件，网页 / RSS / 邮件全重复（2026-12-12 0.3.0-rc.1）。
    第二个返回值是「这一轮拿到的全量元数据」（time / versions），供 data.json
    留证；没抓或抓坏了就是空 dict。full=True 绕过节流：D26 每日全量必须重抓。
    """
    full_url = task.get("full_url")
    extra: dict = {}
    if not full_url:
        return [], extra
    if not full and not _due_for_full(task, baseline):
        return [], extra
    try:
        meta = fetch.fetch_json(full_url, allowed_hosts=task["allowed_hosts"])
    except fetch.FetchError as exc:
        _result(outcome, "npm#full", _fetch_error_status(exc), str(exc))
        return [], extra
    times = meta.get("time") if isinstance(meta, dict) else None
    if not isinstance(times, dict) or not times:
        _result(outcome, "npm#full", STATUS_PARSE_FAILED, "npm 全量元数据里没有发布时间表，拒绝判「没变化」")
        return [], extra
    snapshot = {str(key): str(value) for key, value in times.items()}
    previous = dict(baseline.get("npm_times") or {})
    baseline.put("npm_times", snapshot)
    baseline.meta["full_at"] = now_iso()
    extra["time"] = snapshot
    versions = meta.get("versions") if isinstance(meta, dict) else None
    current_versions = (sorted(str(name) for name in versions)
                        if isinstance(versions, dict) and versions else [])
    # 版本集合也要比：dist-tags 只挂最新几个，老版本补丁 / rc 重新发布不会改
    # dist-tags，只看时间表会漏掉「全量元数据里出现了新版本」这件事（D33）。
    previous_versions = list(baseline.get("npm_versions") or [])
    if current_versions:
        extra["versions"] = current_versions
        baseline.put("npm_versions", current_versions)
    new_versions = [name for name in current_versions if name not in set(previous_versions)]
    # dist-tags 已经覆盖过的版本不再由全量档重复报：同一版本号在 dist-tags 变化时
    # 已经出过事件，一小时后全量元数据再看到它只是同一件事。
    covered = set(dist_tag_versions) | set(_npm_reported_versions(baseline))
    fresh_versions = [name for name in new_versions if name not in covered]
    # created / modified 是包的元数据时间，不是版本发布时间：每次发布 modified 都会
    # 刷新，把它当「已发布版本被改动」报出去是纯噪音，还会让事件内容指纹每次都变。
    moved = sorted(key for key, value in snapshot.items()
                   if key not in _NPM_META_TIME_KEYS
                   and previous.get(key) not in (None, value))
    signals: list[dict] = []
    if previous_versions:
        # 第一次抓全量只是建基线：切换当天不能把历史版本全报一遍（与其它 handler 同一条铁律）。
        if fresh_versions:
            detail = "npm 出现新版本：" + "、".join(fresh_versions[:5])
            note = _list_total_note(len(fresh_versions), 5, "条未列出")
            if note:
                detail += "（" + note + "）"
            signal = {"kind": "release", "detail": detail,
                      "added_count": len(fresh_versions), "removed_count": 0}
            if len(fresh_versions) == 1:
                # 只有一个新版本时带上版本号：跨来源同版本去重要用它当锚点。
                # 多版本汇总信号没有单一版本，不带 version（宁可不去重，不能吞掉别的版本）。
                signal["version"] = fresh_versions[0]
            signals.append(signal)
            # 全量档先发现、dist-tags 还没跟到：也记进「已报版本」，等标签跟到同一
            # 版本时不再出第二条（与 dist-tags 先报、全量档后到的场景对称）。
            _mark_npm_reported(baseline, fresh_versions, now_iso())
        if moved:
            detail = "npm 已发布版本被改动：" + "、".join(moved[:5])
            note = _list_total_note(len(moved), 5, "条未列出")
            if note:
                detail += "（" + note + "）"
            signals.append({"kind": "release", "detail": detail,
                            "added_count": 0, "removed_count": 0,
                            "changed_count": len(moved)})
    return signals, extra


def _compare_npm(task, baseline, outcome, *, full: bool = False, **_kw) -> None:
    """npm 的两档：dist-tags 每轮，全量元数据按 full_interval_seconds。

    全量轮（full=True）不吃全量元数据的节流：D26 每日全量必须重新抓一遍。
    """
    try:
        data = fetch.fetch_json(task["url"], allowed_hosts=task["allowed_hosts"])
    except fetch.FetchError as exc:
        # dist-tags 是抓取型接口：一次超时 / 5xx 应该记「抓取失败」，
        # 不能冒到 compare_task 的通用 except 里被写成「解析失败」（状态页失真）。
        # 反过来也不能把正文坏了（不是 JSON / 顶层不是对象）记成抓取失败：
        # FetchError 是所有抓取异常的基类，按异常类型分，不按基类一把抓。
        _result(outcome, "npm", _fetch_error_status(exc, parse_content=True), str(exc))
        return
    current = {str(tag): str(value) for tag, value in data.items()}
    if not current:
        # 一次 200 的空对象不能清掉基线：下一轮真实 tag 来了会被当成首次运行，
        # 整段空窗期的变化被静默吞掉。
        _result(outcome, "npm", STATUS_PARSE_FAILED,
                "dist-tags 返回空对象，拒绝清空基线（下一轮重试）")
        return
    previous = dict(baseline.get("npm_tags") or {})
    baseline.put("npm_tags", current)
    # dist-tags 这一档先算出来：全量档要靠它认出「这个版本 dist-tags 已经报过」，
    # 否则同一次发布会先由 dist-tags 出一条、一小时后全量元数据再出一条。
    signals: list[dict] = []
    reported_now: list[str] = []
    # 事件按「版本号」记，不按「标签」记：next / latest 会先后指向同一个版本，
    # 后到的标签只是跟随，不是新的发布（2026-12-14 latest 跟到 0.3.0-rc.1，而
    # 这个版本 12-12 已由 next 报过，又推了一条重复的三级事件）。同一轮里多个
    # 标签一起切到同一版本，也合成一条，detail 里列出全部标签。
    changed: dict[str, list[str]] = {}
    for tag, version in current.items():
        if previous.get(tag) != version:
            changed.setdefault(version, []).append(tag)
    reported = _npm_reported_versions(baseline)
    for version in sorted(changed):
        if version in reported:
            # 这个版本已经报过：只把新标签写进基线，不再出第二条事件。
            continue
        # version 既给人看（detail），也当结构化锚点：同一版本的 GitHub
        # release 晚到时靠它认出「这是同一次发布」，不再单独出事件。
        signals.append({"kind": "release",
                        "detail": "npm " + "、".join(sorted(changed[version]))
                                  + " → " + version,
                        "version": version})
        reported_now.append(version)
    full_signals: list[dict] = []
    extra: dict = {}
    # 全量轮绕过节流（D26 全量重抓）；轻量轮首次只建 npm 基线时维持原样，
    # 不额外拉几 MB 全量元数据，等下一次到点再抓。
    if previous or full:
        full_signals, extra = _npm_full_check(
            task, baseline, outcome, full=full,
            dist_tag_versions=frozenset(current.values()))
    if not previous:
        # 首次运行只建基线：否则一切换上来就会把现有版本全报一遍假事件。
        # 建基线这一轮不算「报过」，不往已报版本里记。
        _result(outcome, "npm", STATUS_UNCHANGED, "建立 npm 基线")
        if _want_task_data(outcome, full):
            payload = {"dist_tags": current}
            payload.update(extra)
            _append_task_data(outcome, payload)
        return
    _mark_npm_reported(baseline, reported_now, now_iso())
    signals.extend(full_signals)
    _result(outcome, "npm", STATUS_CHANGED if signals else STATUS_UNCHANGED, "", signals)
    if _want_task_data(outcome, full):
        payload = {"dist_tags": current}
        payload.update(extra)
        _append_task_data(outcome, payload)


# GitHub release body 里的更新日志：站点详情页直接照搬，所以解析成
# {"blocks": [{"type": "heading|bullet|paragraph", "text": ...}]}。
# 口径与旧链路 webwatch/dsh_updates.parse_release_note 一致：中文区优先、英文区
# 整段丢弃、列表项转 bullet、中文普通段落保留；英文总结段落不能混进中文日志。
_RELEASE_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_RELEASE_BULLET_RE = re.compile(r"^[-*•]\s+(.+)$")
_RELEASE_LINK_LINE_RE = re.compile(r"^\[[^\]]*\]\(#[^)]*\)(?:\s*\|\s*\[[^\]]*\]\(#[^)]*\))?$")
_RELEASE_HEADING_TAG_RE = re.compile(r"<h([1-6])([^>]*)>(.*?)</h\1>", re.I | re.S)
_RELEASE_ENGLISH_HEADING_RE = re.compile(r"(?im)^#{1,6}\s+[^\n]*(?:english|英文)\s*$")
# 实测最大的一个 release 中文区约 75 条；上限只是防御异常输入（站点侧同样截 100 块）。
_MAX_RELEASE_NOTE_BLOCKS = 100
# 等发版说明的版本最多记多少条：正常只有最近几个版本，防止异常数据撑大基线。
_MAX_AWAITING_NOTES = 200


def _release_normalize(value: object) -> str:
    return normalize.squash_ws(value)


def _release_cut_english(text: str) -> str:
    """截掉 release body 的英文区（当前格式 <h3 id="en-…">，旧格式 ## English）。"""
    for match in _RELEASE_HEADING_TAG_RE.finditer(text):
        attrs = match.group(2) or ""
        inner = html.unescape(re.sub(r"<[^>]+>", " ", match.group(3))).lower()
        id_match = re.search(r'\bid\s*=\s*["\']([^"\']*)["\']', attrs, re.I)
        heading_id = (id_match.group(1) if id_match else "").lower()
        if (re.match(r"^(?:en|english)(?:$|[-_])", heading_id)
                or "english" in heading_id or "english" in inner or "英文" in inner):
            return text[: match.start()]
    marker = _RELEASE_ENGLISH_HEADING_RE.search(text)
    if marker:
        return text[: marker.start()]
    marker = re.search(r"(?im)^\s*English\s*$", text)
    if marker:
        return text[: marker.start()]
    return text


def _release_html_to_lines(text: str) -> str:
    """release body 的 HTML 片段转成带 Markdown 标题 / 列表标记的纯文本。"""
    def heading_repl(match: re.Match) -> str:
        inner = html.unescape(re.sub(r"<[^>]+>", " ", match.group(3))).strip()
        return "\n" + "#" * int(match.group(1)) + " " + _release_normalize(inner) + "\n"

    text = _RELEASE_HEADING_TAG_RE.sub(heading_repl, text)
    text = re.sub(r"<li[^>]*>", "\n- ", text, flags=re.I)
    text = re.sub(r"</(?:li|p|div|ul|ol|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text)


def _release_note_blocks(text: str) -> list[dict]:
    blocks: list[dict] = []
    for raw_line in text.splitlines():
        line = _release_normalize(raw_line)
        if not line:
            continue
        heading = _RELEASE_MD_HEADING_RE.match(line)
        if heading:
            title = _release_normalize(heading.group(2))
            # 顶部「0.1.3-alpha.2 · 中文」只是版本区标题，不是变更分类。
            if title and "· 中文" not in title and title not in ("中文", "Chinese"):
                blocks.append({"type": "heading", "text": title[:500]})
            continue
        if _RELEASE_LINK_LINE_RE.match(line) or re.fullmatch(r"中文\s*\|\s*English", line):
            continue
        if re.fullmatch(r"-{3,}", line) or line.lower().startswith("full changelog"):
            continue
        bullet = _RELEASE_BULLET_RE.match(line)
        if bullet:
            item = bullet.group(1).strip()
            if len(item) >= 2:
                blocks.append({"type": "bullet", "text": item[:500]})
            continue
        # 没有列表标记的普通段落也照搬；纯英文段落丢弃（英文总结常排在英文标题之前）。
        if not any("\u4e00" <= char <= "\u9fff" for char in line):
            continue
        blocks.append({"type": "paragraph", "text": re.sub(r"^>\s*", "", line)[:500]})
        if len(blocks) >= _MAX_RELEASE_NOTE_BLOCKS:
            break
    return blocks[:_MAX_RELEASE_NOTE_BLOCKS]


def _parse_release_note(body: object) -> dict:
    """GitHub release body -> 站点认的 {"blocks": [...]}；没有正文时返回空 blocks。

    先截英文区再解析；没有中文区（或英文区标记缺失）时退回全文，避免整条说明丢失。
    """
    text = str(body or "")
    if not text.strip():
        return {"blocks": []}
    blocks = _release_note_blocks(_release_html_to_lines(_release_cut_english(text)))
    if not blocks:
        blocks = _release_note_blocks(_release_html_to_lines(text))
    return {"blocks": blocks}


def _compare_release(task, baseline, outcome, *, full: bool = False, **_kw) -> None:
    """GitHub release 列表：报「出现了新 tag」，并把 body 解析成站点认的更新日志。

    站点详情页直接照搬更新日志，所以 body 要解析成 release_note 写进信号；
    body 为空时照常发版本事件（不能因为官方还没写说明就漏报发版），把 tag 记进
    meta.awaiting_notes，等说明补上时能认出该回填哪个版本。
    """
    # B-01：发版列表带 40 多个版本的正文，一天几十 MB；带上 ETag 之后大多数轮次
    # 只拿一个 304。抓取失败在本地收口：预算耗尽记软截断，其余按旧口径分类（R5-3）。
    headers = _conditional_headers(baseline, full=full)
    try:
        response = fetch.fetch_with_retry(task["url"], allowed_hosts=task["allowed_hosts"],
                                          accept=fetch.ACCEPT_JSON, extra_headers=headers)
    except fetch.FetchError as exc:
        _result(outcome, "releases", _fetch_error_status(exc, parse_content=True), str(exc))
        return
    if response.status == 304 and headers:
        _result(outcome, "releases", STATUS_UNCHANGED, "GitHub 回 304，发版列表与上一版一致")
        return
    releases = fetch.parse_json_response(response, expect=list)
    if not releases:
        # 空列表不等于「全部下架」：一次接口抖动就能把 40 多个版本全报成下线（假 3 级）。
        _result(outcome, "releases", STATUS_PARSE_FAILED, "发版列表返回空，拒绝判「版本全部下线」")
        return
    # 解析成功才记校验头：正文坏了却记下新 ETag，下一轮会回 304，
    # 这次真实变化要等到全量轮才补报（轻量轮整天空窗）。
    _remember_validators(baseline, response)
    entries = [{"tag": str(item.get("tag_name") or ""),
                "published_at": str(item.get("published_at") or ""),
                "name": str(item.get("name") or "")}
               for item in releases if item.get("tag_name")]
    bodies = {str(item.get("tag_name") or ""): item.get("body")
              for item in releases if item.get("tag_name")}
    parsed_notes: dict[str, dict] = {}

    def note_for(tag: str) -> dict:
        """按需解析：只解析本轮真正要展示 / 回填的 tag，历史版本不重复跑正则。"""
        if tag not in parsed_notes:
            parsed_notes[tag] = _parse_release_note(bodies.get(tag))
        return parsed_notes[tag]
    # 证据按 tag 排序：接口顺序变化不该让同一份数据变成「有变化」。
    payload = {"tags": sorted(entries, key=lambda item: item["tag"])}
    tags = [item["tag"] for item in entries]
    previous = list(baseline.get("tags") or [])
    baseline.put("tags", tags)
    awaiting_raw = baseline.meta.get("awaiting_notes")
    awaiting = dict(awaiting_raw) if isinstance(awaiting_raw, dict) else {}
    new_tags: list[str] = []
    if not previous:
        # 首次运行只建基线：切换当天不能把 44 个历史版本全报一遍。
        _result(outcome, "releases", STATUS_UNCHANGED, "建立发版基线（" + str(len(tags)) + " 个版本）")
    else:
        new_tags = [tag for tag in tags if tag not in previous]
        signals: list[dict] = []
        for tag in new_tags[:20]:
            blocks = note_for(tag).get("blocks") or []
            signal = {"kind": "release", "tag": tag, "detail": "新版本 " + tag}
            if blocks:
                # 站点只认 {blocks:[{type,text}]}（publish._release_note 的入参）。
                signal["release_note"] = {"blocks": blocks}
            signals.append(signal)
        if len(new_tags) > 20:
            signals.append({"kind": "release",
                            "detail": "另有 " + str(len(new_tags) - 20)
                                      + " 个新版本未列出（共 " + str(len(new_tags)) + " 个）",
                            "added_count": len(new_tags), "removed_count": 0})
        # 官方先发版本、后补说明是常态：先记下缺说明的 tag，下一轮才有据可查。
        for tag in new_tags[:20]:
            if not note_for(tag).get("blocks"):
                awaiting[tag] = {"first_seen": now_iso()}
        # 说明补上后：补一条信号，让 run.py 认出「同 tag 回填」而不是新建同版本
        # 事件（D2）。版本没变、只有说明补上时也必须发信号，否则回填逻辑不可达。
        for tag in list(awaiting):
            blocks = note_for(tag).get("blocks") or []
            if not blocks:
                continue
            awaiting.pop(tag, None)
            signals.append({"kind": "release", "tag": tag,
                            "release_note": {"blocks": blocks},
                            "detail": "发版说明已补上：" + tag})
        if len(awaiting) > _MAX_AWAITING_NOTES:
            awaiting = dict(list(awaiting.items())[-_MAX_AWAITING_NOTES:])
        outcome.results.append(ObjectResult(
            key="releases",
            status=STATUS_CHANGED if (new_tags or signals) else STATUS_UNCHANGED,
            signals=signals))
    if awaiting:
        baseline.meta["awaiting_notes"] = awaiting
    elif "awaiting_notes" in baseline.meta:
        baseline.meta.pop("awaiting_notes", None)
    if _want_task_data(outcome, full):
        _append_task_data(outcome, payload)


_COMMIT_RELEASE_RE = re.compile(r"^release\(dsh\)", re.I)


def _compare_commits(task, baseline, outcome, *, full: bool = False, **_kw) -> None:
    """D33：只判断「有没有新提交」，不数条数、也不保留提交清单。

    清单不进证据包、不写 data.json——站点和判读都只用「有新提交 + 新编号」，
    多存一份整页提交既没人读，也白占证据目录。
    """
    # B-01：提交列表同样带 ETag，没有新提交时只回一个 304。
    headers = _conditional_headers(baseline, full=full)
    try:
        response = fetch.fetch_with_retry(task["url"], allowed_hosts=task["allowed_hosts"],
                                          accept=fetch.ACCEPT_JSON, extra_headers=headers)
    except fetch.FetchError as exc:
        _result(outcome, "commits", _fetch_error_status(exc, parse_content=True), str(exc))
        return
    if response.status == 304 and headers:
        _result(outcome, "commits", STATUS_UNCHANGED, "GitHub 回 304，提交列表与上一版一致")
        return
    commits = fetch.parse_json_response(response, expect=list)
    if not commits:
        _result(outcome, "commits", STATUS_PARSE_FAILED, "提交列表为空，拒绝建立空基线")
        return
    # 同发版列表：解析成功后才记校验头，避免 304 把解析失败的变化藏起来。
    _remember_validators(baseline, response)
    newest = str(commits[0].get("sha") or "")
    previous = str(baseline.get("newest") or "")
    signals: list[dict] = []
    status = STATUS_UNCHANGED
    if not previous:
        baseline.put("newest", newest)
        outcome.notes.append("首次运行：提交只建基线，不报变化")
    elif newest != previous:
        # D33：初版只报「有提交更新」，不报具体数量。
        # 只看「本轮真正新增的提交」：previous 是上一轮看到的最新 sha，它在列表里
        # 的位置之前才是新增的。以前扫 commits[:10]，发版后 9 轮内的普通提交都会
        # 被误标成「含发版提交」升 2 级（2026-12-08 审查）。
        position = next((index for index, commit in enumerate(commits)
                         if str(commit.get("sha") or "") == previous), len(commits))
        is_release = any(_COMMIT_RELEASE_RE.match(str(c.get("commit", {}).get("message") or ""))
                         for c in commits[:position])
        signals.append({"kind": "commits_release" if is_release else "commits",
                        "sha": newest, "previous_sha": previous,
                        "detail": "DSH 仓库有新的提交" + ("（含发版提交）" if is_release else "")})
        baseline.put("newest", newest)
        status = STATUS_CHANGED
    _result(outcome, "commits", status, "", signals)


_FEED_LINE_RE = re.compile(r"^(?:-\s*)?([A-Za-z][\w-]*):\s*(.*)$")


def _parse_feed(text: str) -> dict[str, str]:
    """解析桌面端的更新清单（electron-builder 用的简单 YAML）。

    坑：清单里链接写的是折叠标量（url: >- 换行再写正文），只按「key: 值」
    取会拿到 ">-" 这种垃圾值——下载链接就丢了，而桌面端事件必须带官方下载
    链接（D32）。这里按 YAML 的折叠 / 字面块规则把换行后的正文接回来。
    """
    out: dict[str, str] = {}
    lines = (text or "").splitlines()
    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        index += 1
        match = _FEED_LINE_RE.match(stripped)
        if not match:
            continue
        # 列表项的 "- " 也算缩进：块正文必须比 key 更深，回到同级就结束。
        indent = len(raw) - len(raw.lstrip(" ")) + (2 if stripped.startswith("- ") else 0)
        key, value = match.group(1), match.group(2).strip()
        if value in (">", ">-", "|", "|-"):
            block: list[str] = []
            while index < len(lines):
                nxt = lines[index]
                if not nxt.strip():
                    index += 1
                    continue
                if len(nxt) - len(nxt.lstrip(" ")) <= indent:
                    break
                block.append(nxt.strip())
                index += 1
            out.setdefault(key, "\n".join(block) if value.startswith("|") else "".join(block))
            continue
        if value:
            # 同一个 key 出现多次时保留第一条：files 列表的第一项才是主安装包。
            out.setdefault(key, value.strip().strip("'\""))
    return out


_URL_FORBIDDEN_CHARS = frozenset('\\<>"`|')


def _safe_http_url(url: object, allowed_hosts: tuple[str, ...]) -> tuple[str, str]:
    """外部内容里的链接只接受 http/https 且域名在白名单内；返回 (链接, 问题)。"""
    text = str(url or "").strip()
    if not text:
        return "", "缺少链接"
    if any(ch.isspace() or ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F
           or ch in _URL_FORBIDDEN_CHARS for ch in text):
        return "", "链接含非法字符，已丢弃"
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        return "", "链接格式不合法，已丢弃"
    if parts.scheme.lower() not in ("http", "https"):
        return "", "链接只接受 http/https，已丢弃"
    if parts.username is not None or parts.password is not None:
        return "", "链接不允许包含账号密码，已丢弃"
    host = (parts.hostname or "").strip().lower()
    hosts = {str(item).strip().lower() for item in (allowed_hosts or ())}
    if not host or host not in hosts:
        return "", "下载链接域名不在白名单，已丢弃"
    return text, ""


def _compare_desktop(task, baseline, outcome, *, full: bool = False, **_kw) -> None:
    signals: list[dict] = []
    # 跨轮 / 跨渠道去重：同一平台同一版本只报一次（与 App 同口径，存基线）。
    reported_raw = baseline.get("reported") or {}
    reported: dict[str, list[str]] = {}
    if isinstance(reported_raw, dict):
        for name, value in reported_raw.items():
            if isinstance(value, list):
                reported[str(name)] = [str(item) for item in value if str(item)]
            elif value:
                reported[str(name)] = [str(value)]
    # 这一轮比对用的桌面端数据：平台/渠道 → 版本 + 官方下载链接（D32）。
    payload: dict[str, dict] = {}
    for platform, channel, url in task.get("feeds") or ():
        key = platform + "/" + channel
        try:
            response = fetch.fetch_with_retry(url, allowed_hosts=task["allowed_hosts"],
                                              accept=fetch.ACCEPT_ANY)
        except fetch.FetchError as exc:
            _result(outcome, key, _fetch_error_status(exc), str(exc))
            continue
        fields = _parse_feed(response.text)
        version = (fields.get("version") or "").strip()
        raw_download = (fields.get("url") or "").strip()
        # D32：站点要显示各通道的发布时间。清单里没有 releaseDate 时留空串，
        # 绝不用「本轮发现时间」或 now_iso() 去补（那就是造假时间）。
        release_date = (fields.get("releaseDate") or "").strip()
        if not version:
            _result(outcome, key, STATUS_PARSE_FAILED, "清单里没有 version，拒绝判「没变化」")
            continue
        if raw_download:
            download, problem = _safe_http_url(raw_download, task["allowed_hosts"])
        else:
            download, problem = "", "清单里没有下载链接"
        previous = str(baseline.get(key) or "")
        status = STATUS_UNCHANGED
        if previous and version != previous:
            if not download:
                # 版本变了却给不出官方下载链接：这条推送出去也是废的（D32）。
                # **不能把新版本号写进基线**：写进去下一轮版本号就等于基线，
                # 链接补上后会被判成「没有新版本」，这次发版永久漏报。
                _result(outcome, key, STATUS_PARSE_FAILED, "版本变了但拿不到官方下载链接：" + problem)
                continue
            seen_versions = reported.get(platform) or []
            if version in seen_versions:
                # nightly / stable 指向同一个包是常态（实测两边内容完全相同），
                # 同一平台同一版本跨轮 / 跨渠道只报一条（D31 同理）。
                outcome.notes.append(key + " 的 " + version + " 已经报过（同平台同版本只出一条）")
            else:
                reported[platform] = (seen_versions + [version])[-_MAX_REPORTED_VERSIONS:]
                baseline.put("reported", reported)
                status = STATUS_CHANGED
                signals.append({"kind": "desktop_release",
                                "detail": key + " 版本 " + previous + " → " + version,
                                "download_url": download, "platform": platform,
                                "version": version,
                                # D32：publish.build_structured 用它填 desktop_release_dates。
                                "release_date": release_date})
        baseline.put(key, version)
        payload[key] = {"version": version, "url": download, "release_date": release_date}
        _result(outcome, key, status, problem)
    _result(outcome, "summary", STATUS_CHANGED if signals else STATUS_UNCHANGED, "", signals)
    _prune_channel_baseline(baseline, outcome,
                            {platform + "/" + channel
                             for platform, channel, _url in task.get("feeds") or ()},
                            tuple(config.DESKTOP_PLATFORMS))
    if _want_task_data(outcome, full):
        _append_task_data(outcome, payload)


# ---------------------------------------------------------------- App

_APP_VERSION_PATTERNS = (
    re.compile(r"(?:版本|Version)\s*[:：]?\s*v?(\d+\.\d+(?:\.\d+)?)", re.I),
    re.compile(r'"version"\s*:\s*"(\d+\.\d+(?:\.\d+)?)"'),
    re.compile(r"v?(\d+\.\d+\.\d+)(?=[\s<\"'])"),
)


def extract_app_version(text: str, pattern: str = "") -> str:
    """按渠道规则抽 App 版本号。

    pattern 由 config 按各商店实测写死。抽不出来就返回空，让调用方记解析失败
    （D17），不许退回通用正则去猜——实测通用正则会抓到页面自身构建号
    （App Store 的 2646.1.0）或商店客户端版本（应用宝的 9.3.1）。
    """
    if pattern:
        match = re.search(pattern, text or "")
        if not match:
            return ""
        return match.group(1) if match.re.groups else match.group(0)
    cleaned = re.sub(r'content="[\d.]+-external"', "", text or "")
    for candidate in _APP_VERSION_PATTERNS:
        match = candidate.search(cleaned)
        if match:
            return match.group(1)
    return ""


# App Store 版本历史弹层：旧链路 webwatch/app_updates.py:129-148 已验证过的结构。
# 只用来补站点详情页的「更新说明 / 商店发布日期」，不参与版本比对（比的对象仍然
# 只有版本号），所以不需要按 D50 迁移基线。
_APPLE_NOTES_MODAL_RE = re.compile(
    r"(?:版本历史记录|Version History)</h1>\s*</div>\s*<div[^>]*>\s*<ul>(.*?)</ul>",
    re.S)
_APPLE_NOTES_ITEM_RE = re.compile(r"<li>(.*?)</li>", re.S)
_APPLE_NOTES_VERSION_RE = re.compile(
    r'<span[^>]*>([0-9]+(?:\.[0-9]+)+)</span>\s*<time datetime="([^"]+)"')
_APPLE_NOTES_HTML_RE = re.compile(r"<!-- HTML_TAG_START -->(.*?)<!-- HTML_TAG_END -->", re.S)
_APP_STORE_PAIR_RE = re.compile(
    r'"primarySubtitle":"(?:版本\s*)?([0-9]+(?:\.[0-9]+)*)",'
    r'"secondarySubtitle":"([^"]+)"')
_TENCENT_UPDATED_RE = re.compile(
    r"更新时间\s*</p>\s*<p[^>]*>\s*([0-9]{4}[.\-/][0-9]{1,2}[.\-/][0-9]{1,2})")
_XIAOMI_UPDATED_RE = re.compile(r"更新时间\s*</div>\s*<div[^>]*>\s*([0-9]{4}-[0-9]{2}-[0-9]{2})")
_APP_NOTE_MAX = 20
_MONTHS = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
           "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
_MONTH_DAY_YEAR_RE = re.compile(r"(?:[A-Za-z]{3},?\s+)?([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})")
_DAY_MONTH_YEAR_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})")


def _app_day(value: str) -> str:
    """把商店日期统一成 YYYY-MM-DD；认不出返回空串（不猜）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.fullmatch(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", text)
    if match:
        return (f"{int(match.group(1)):04d}-{int(match.group(2)):02d}"
                f"-{int(match.group(3)):02d}")
    match = _MONTH_DAY_YEAR_RE.search(text)
    if match and match.group(1) in _MONTHS:
        return (f"{int(match.group(3)):04d}-{_MONTHS[match.group(1)]:02d}"
                f"-{int(match.group(2)):02d}")
    match = _DAY_MONTH_YEAR_RE.search(text)
    if match and match.group(2) in _MONTHS:
        return (f"{int(match.group(3)):04d}-{_MONTHS[match.group(2)]:02d}"
                f"-{int(match.group(1)):02d}")
    return ""


def _strip_html_text(value: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", value or "", flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text)


def extract_app_notes(text: str) -> dict[str, list[str]]:
    """从 App Store 页面解析「版本 -> 更新说明」；解析不出返回空字典。"""
    modal = _APPLE_NOTES_MODAL_RE.search(text or "")
    if not modal:
        return {}
    notes: dict[str, list[str]] = {}
    for item in _APPLE_NOTES_ITEM_RE.findall(modal.group(1)):
        version_match = _APPLE_NOTES_VERSION_RE.search(item)
        if not version_match:
            continue
        note_match = _APPLE_NOTES_HTML_RE.search(item)
        if not note_match:
            continue
        lines = [line.strip().lstrip("-*• ").strip()
                 for line in _strip_html_text(note_match.group(1)).splitlines()]
        cleaned = [line for line in lines if line]
        if cleaned:
            notes[version_match.group(1)] = cleaned[:_APP_NOTE_MAX]
    return notes


def extract_app_release_day(text: str, channel: dict, version: str,
                            response: Any = None) -> str:
    """商店发布日期（YYYY-MM-DD）；认不出返回空串，不猜。

    清单里配了 date_pattern 就先按它取（第 1 组是日期）：新增商店只要写一条正则，
    不用改 Python。没配或没匹配上才走各商店的内置分支。
    """
    pattern = str(channel.get("date_pattern") or "")
    if pattern:
        match = re.search(pattern, text or "")
        if match:
            day = _app_day(match.group(1) if match.re.groups else match.group(0))
            if day:
                return day
    name = str(channel.get("channel") or "")
    if name == "app-store":
        for match in _APP_STORE_PAIR_RE.finditer(text or ""):
            if match.group(1) == version:
                return _app_day(match.group(2))
        return ""
    if name == "tencent":
        match = _TENCENT_UPDATED_RE.search(text or "")
        return _app_day(match.group(1)) if match else ""
    if name == "xiaomi":
        match = _XIAOMI_UPDATED_RE.search(text or "")
        return _app_day(match.group(1)) if match else ""
    if response is not None:
        return _app_day(str(response.validators().get("last-modified") or ""))
    return ""


# 每个平台最多记住最近多少个已报版本：只用于「同版本不重复报」，不参与判级。
_MAX_REPORTED_VERSIONS = 20


# ---------------------------------------------------------------- 渠道基线自愈

def _prune_channel_baseline(baseline: Any, outcome: Outcome, keys: set[str],
                            platforms: tuple[str, ...]) -> None:
    """清单里已经没有的渠道：摘掉它的基线键与校验头，不报「渠道消失」。

    与页面清单的 managed_pages 同口径：从清单里暂停 / 删除一个渠道是配置行为，
    不是对方下架；留着旧值反而会在重新启用时冒充「刚刚变了」。抓取失败的渠道
    仍在清单里，键也还在，不会被误摘。
    """
    stale = sorted(str(key) for key in baseline.objects
                   if str(key).split("/", 1)[0] in platforms
                   and "/" in str(key) and str(key) not in keys)
    if not stale:
        return
    for key in stale:
        baseline.objects.pop(key, None)
    stored = baseline.meta.get(_CONDITIONAL_META)
    if isinstance(stored, dict):
        for key in stale:
            stored.pop(key, None)
        if stored:
            baseline.meta[_CONDITIONAL_META] = stored
        else:
            baseline.meta.pop(_CONDITIONAL_META, None)
    outcome.notes.append("清单里已没有 " + "、".join(stale)
                         + "：基线键与校验头已摘除（不报渠道消失）")


def _compare_app(task, baseline, outcome, *, full: bool = False, **_kw) -> None:
    signals: list[dict] = []
    # 这一轮比对用的 App 数据：平台/渠道 → 版本号（HEAD 渠道是校验头 JSON 串）。
    payload: dict[str, str] = {}
    # D31：每个平台每个版本只出最早那一条事件。这里记的是「这个平台已经报过哪些版本」，
    # 存在基线里，所以隔一天才有别的商店上架同一个版本时也不会再报一次。
    # 必须是集合而不是「最后报过的那一个」：版本回退（2.10 → 2.9.9 → 2.10）再回来时，
    # 只记最后值会把 2.10 当成新版本再报一遍。
    reported_raw = baseline.get("reported") or {}
    reported: dict[str, list[str]] = {}
    if isinstance(reported_raw, dict):
        for name, value in reported_raw.items():
            if isinstance(value, list):
                reported[str(name)] = [str(item) for item in value if str(item)]
            elif value:
                reported[str(name)] = [str(value)]
    channels = list(task.get("channels") or ())
    # 渠道之间互不依赖（多平台商店页，单个页面一天几十到两百 MB）：并发抓，
    # 回来按同样顺序比对。带上 ETag 之后版本没变时只回 304，并发不改变判定口径。
    jobs: list[fetch.FetchJob] = []
    headers_by_key: dict[str, dict[str, str]] = {}
    for channel in channels:
        key = channel["platform"] + "/" + channel["channel"]
        method = channel.get("method", "GET")
        # B-02：商店页很大，带上 ETag 之后版本没变时只回 304。
        headers = ({} if method == "HEAD" else _conditional_headers(baseline, full=full, scope=key))
        headers_by_key[key] = headers
        jobs.append(fetch.FetchJob(
            url=channel["url"], method=method, extra_headers=headers,
            retries=int(channel.get("retries", config.FETCH_RETRIES)),
            backoff=float(channel.get("backoff", 1.0))))
    responses = fetch.fetch_many(jobs, allowed_hosts=task["allowed_hosts"])
    for channel, response in zip(channels, responses):
        key = channel["platform"] + "/" + channel["channel"]
        method = channel.get("method", "GET")
        try:
            if isinstance(response, fetch.FetchError):
                raise response
            if method == "HEAD":
                current = json.dumps(response.validators(), sort_keys=True)
                version = ""
            else:
                headers = headers_by_key.get(key) or {}
                if response.status == 304 and headers:
                    # 304 说明页面没变，沿用基线里的版本号；不是「没抓到」。
                    version = str(baseline.get(key) or "")
                    current = version
                    if current:
                        _result(outcome, key, STATUS_UNCHANGED, "商店页回 304，版本号与上一版一致")
                        continue
                else:
                    # 商店页面里有推荐位、评论等会自己变的内容，整页哈希会天天假报变化。
                    # 只比「版本号」；抽不出来就按解析失败处理（D17），不许伪装成没变化。
                    version = extract_app_version(
                        response.text, str(channel.get("version_pattern") or ""))
                    current = version
        except fetch.FetchError as exc:
            _result(outcome, key, _fetch_error_status(exc), str(exc))
            continue
        if not current:
            outcome.results.append(ObjectResult(
                key=key, status=STATUS_PARSE_FAILED,
                detail="抓到了但没抽出"+("版本号" if method == "GET" else "校验头")))
            continue
        # 版本号抽出来了才记校验头：抽不出来却记下新 ETag，下一轮 304 会把
        # 这次真实的版本变化当成「没变化」。HEAD 渠道不发条件请求，校验头
        # 只用于当轮比较，不写进基线（与旧行为一致，避免无意义的状态漂移）。
        if method != "HEAD":
            _remember_validators(baseline, response, scope=key)
        payload[key] = current
        previous = str(baseline.get(key) or "")
        if not previous:
            baseline.put(key, current)
            _result(outcome, key, STATUS_UNCHANGED, "首次运行建基线")
            continue
        if current == previous:
            _result(outcome, key, STATUS_UNCHANGED)
            continue
        baseline.put(key, current)
        if not channel.get("gives_version"):
            _result(outcome, key, STATUS_UNCHANGED, "安装包变化（仅时间参考）")
            continue
        platform = channel["platform"]
        seen_versions = reported.get(platform) or []
        if current in seen_versions:
            outcome.notes.append(key + " 的 " + current + " 已经报过（同平台同版本只出一条）")
            _result(outcome, key, STATUS_UNCHANGED, "同一版本已上报过，不重复出事件")
            continue
        reported[platform] = (seen_versions + [current])[-_MAX_REPORTED_VERSIONS:]
        baseline.put("reported", reported)
        # 更新说明 / 商店发布日期：站点详情页要读 payload.notes / payload.released_at。
        # 只在出事件时解析，不参与版本比对（比的对象仍然只有版本号，D50 不需要迁移）。
        notes = (extract_app_notes(response.text).get(current, []) if method != "HEAD" else [])
        released_at = extract_app_release_day(
            response.text if method != "HEAD" else "", channel, current,
            response=response)
        signals.append({"kind": "app_version",
                        "detail": channel["platform"] + " " + channel["channel"] + " "
                                  + (("→ " + version) if version else "商店页面已更新"),
                        "platform": channel["platform"], "version": current,
                        # D31：同一 App 有多个商店渠道，事件要能说清是哪个渠道来的。
                        "sources": [key],
                        "notes": notes,
                        "released_at": released_at})
        _result(outcome, key, STATUS_CHANGED)
    _result(outcome, "summary", STATUS_CHANGED if signals else STATUS_UNCHANGED, "", signals)
    _prune_channel_baseline(baseline, outcome,
                            {channel["platform"] + "/" + channel["channel"]
                             for channel in channels},
                            tuple(config.APP_PLATFORMS))
    if _want_task_data(outcome, full):
        _append_task_data(outcome, payload)


# ---------------------------------------------------------------- 指纹来源

def _fingerprint_switch_off(task, key: str | None = None) -> bool:
    """指纹付费探针是否被总开关关掉（价格页 versions 没有 api 配置，不受影响）。

    没配 key 时仍走原来的「未配置 API key」文案：这样状态页能区分
    「根本没 key」和「有 key 但开关没开」，不会被开关文案盖住。

    `key` 由调用方传入时不再重读环境变量：同一轮 `_missing_key` /
    `_unconfigured` 会连着判断「有没有 key」和「开关开没开」，环境变量在
    一轮内不会变，重复读取只是白跑。
    """
    if not task.get("api"):
        return False
    if not str(task.get("id") or "").startswith("fingerprint."):
        return False
    if key is None:
        key = api.api_key((task.get("api") or {}).get("key_env"))
    if not key:
        return False
    return not config.fingerprint_probe_enabled()


def _missing_key(task) -> bool:
    key = api.api_key((task.get("api") or {}).get("key_env"))
    if not key:
        return True
    return _fingerprint_switch_off(task, key)


def _unconfigured(task, outcome, key: str, *, dry_run: bool = False) -> bool:
    """没配 key / 开关关掉 / 演练模式：记「未启用」，不算比过，也不算错误（D28）。"""
    if dry_run and task.get("api"):
        _result(outcome, key, STATUS_DISABLED, "演练模式：不调用官方 API（不会产生任何请求）")
        return True
    api_key = api.api_key((task.get("api") or {}).get("key_env"))
    if api_key and not _fingerprint_switch_off(task, api_key):
        return False
    if api_key:
        detail = ("指纹探针总开关未开启（" + config.FINGERPRINT_SWITCH_ENV
                  + "）：这项检查没启用，不会显示成正常")
    else:
        detail = "未配置 API key：这项检查没启用（会显示成未启用，不会显示成正常）"
    _result(outcome, key, STATUS_DISABLED, detail)
    return True


def _looks_incomplete(previous: list[str], current: list[str]) -> bool:
    """残页保护：接口只返回一部分（限流 / 灰度 / 改版）时不能当「下线」。

    与 main 的 fingerprint._catalog_looks_incomplete 同口径：旧基线为空不算
    （首次运行只建基线）；当前为空算残页；零交集算残页；不足一半算残页。
    不做这层判断时，一次部分响应就会发出假 3 级「模型下线」，还会把残缺
    结果写进基线——恢复后再发一条「新增」，两边都说不清。
    """
    if not previous:
        return False
    if not current:
        return True
    old_set = {str(item) for item in previous}
    new_set = {str(item) for item in current}
    if not (old_set & new_set):
        return True
    # 严格少于一半才判残页：2→1、4→2 这种「刚好一半」也可能是真实下线，
    # 不能一律吞掉；价格页的别名迁移由 _compare_model_versions 的映射比对负责。
    return len(new_set) * 2 < len(old_set)


def _compare_catalog(task, baseline, outcome, *, full: bool = False,
                     dry_run: bool = False, **_kw) -> None:
    if _unconfigured(task, outcome, "catalog", dry_run=dry_run):
        return
    data = api.request(task["api"]["path"])
    models = [str(item.get("id") or "") for item in (data.get("data") or []) if item.get("id")]
    if not models:
        # 空列表不是「模型全下线」：一次接口抖动就能造出一条假 3 级。
        _result(outcome, "catalog", STATUS_PARSE_FAILED, "模型目录返回空列表，拒绝判「全部下线」")
        return
    previous = list(baseline.get("models") or [])
    # 目录变少先留一轮（R5）：2→1 这种「刚好一半」也可能是限流 / 灰度 / 改版返回的
    # 残页，直接报 3 级「模型下线」就是一次假事件。连续两轮看到同一份清单才接受。
    pending = baseline.meta.get("catalog_shrink_pending")
    confirmed = isinstance(pending, list) and pending == sorted(models)
    # confirmed 必须同时压住两个条件：_looks_incomplete 对「不到一半 / 零交集」永远
    # 为真，只让它管第二个条件时 4→1 这类大幅缩水会永久停在观察轮，基线永不前进、
    # 真实下线永远不出事件（P1-7）。观察轮最多一轮。
    if (not confirmed) and (_looks_incomplete(previous, models)
                            or len(models) < len(previous)):
        baseline.meta["catalog_shrink_pending"] = sorted(models)
        outcome.results.append(ObjectResult(
            key="catalog", status=STATUS_PARSE_FAILED,
            detail="模型目录疑似残页（旧基线 " + str(len(previous)) + " 个，本次只返回 "
                   + str(len(models)) + " 个），先保留旧基线，下一轮确认"))
        return
    baseline.meta.pop("catalog_shrink_pending", None)
    added = [m for m in models if m not in previous]
    removed = [m for m in previous if m not in models]
    signals: list[dict] = []
    if added or removed:
        signals.append({"kind": "catalog_change",
                        "detail": "模型目录变化：新增 " + str(added) + "，下线 " + str(removed)})
    stamp = now_iso()
    if previous and (added or removed):
        # 状态页「最近目录变化」：旧链路记在 models state 的 last_catalog_change，
        # 新链路写进基线 meta，心跳发布时带给站点。首轮（previous 为空）只建基线，
        # 不记「新增了全部模型」，否则切正式当天状态页会冒出一条假变化。
        baseline.meta["last_change"] = {"at": stamp, "added": added[:20], "removed": removed[:20],}
    baseline.put("models", models)
    # 站点模型目录面板要显示「首次记录」：第一次在目录里看到时记下时间。
    # 只在新模型出现时改 meta，稳态不会每轮重写基线。
    first_seen = dict(baseline.meta.get("first_seen") or {})
    for model in models:
        first_seen.setdefault(model, stamp)
    baseline.meta["first_seen"] = {model: first_seen[model] for model in models}
    outcome.results.append(ObjectResult(
        key="catalog", status=STATUS_CHANGED if (added or removed) else STATUS_UNCHANGED,
        signals=signals))
    if _want_task_data(outcome, full):
        # 接口顺序不是语义，排序后同一份模型集合永远同一串字节。
        _append_task_data(outcome, {"models": sorted(models)})


def _fingerprint_payload(path: str, model: str, settings: dict) -> dict:
    """指纹探测载荷：FIM 与 Chat 的请求体不一样，必须按 path 分开。

    FIM（/beta/completions）只认 prompt，Chat（/chat/completions）只认 messages：
    两边都用 messages 时 FIM 每次 400，指纹其实一次都没探到（D0-1 最严重的那种漏报）。
    FIM 的 prompt="hi" + max_tokens=1 实测是 2+1 个 token，比 Chat 的 5+1 省一半；
    接口不可用时仍按原顺序回退到 Chat，载荷各自正确。
    """
    if path == str(settings.get("path") or ""):
        return {"model": model, "prompt": "hi", "max_tokens": 1, "stream": False}
    return {"model": model, "max_tokens": 1, "stream": False,
            "messages": [{"role": "user", "content": "hi"}]}


def _fp_plaintext(value: str) -> str:
    """指纹值 → 明文；未收录返回空串（**绝不猜**，见 config.FP_PLAINTEXTS 注释）。

    官方 2026-08-13 起返回的是明文的 MD5，所以明文与 MD5 两种形式都要认。
    表很小（5 条），每次现查不建模块级缓存：表改了 / 测试 patch 了立刻生效。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    for label in config.FP_PLAINTEXTS:
        if raw == label or raw == hashlib.md5(label.encode("utf-8")).hexdigest():
            return label
    return ""


def _catalog_models(data_dir: Any) -> list[str]:
    """读「模型目录」任务基线里的模型集合（fp 任务用它补监控新模型）。

    两个任务的基线按 task id 隔离：catalog 把新模型写进自己的基线后，fp 读不到，
    新模型的指纹就永远没人探（2026-12-06 审计 P0）。读不到 / 基线损坏都返回空，
    fp 仍按自己的基线 + 种子跑，不能因为读别的任务失败而判本轮失败。
    """
    if not data_dir:
        return []
    try:
        other = Baseline("fingerprint.catalog", Path(data_dir)).load()
    except Exception:  # noqa: BLE001 - 读别的任务基线失败不影响本任务
        return []
    if other.broken:
        return []
    return [str(item) for item in (other.get("models") or []) if str(item)]


def _fp_observers(settings: dict) -> list[dict[str, str]]:
    """本轮要用的观测点：一把 API key 一个。

    第一个观测点强制用任务配置里的 key_env（默认 DEEPSEEK_API_KEY），这样只配一把
    key 的部署与多观测点之前完全一致；其余观测点各读自己的环境变量。
    """
    primary = str(settings.get("key_env") or config.API_KEY_ENV).strip()
    observers: list[dict[str, str]] = []
    for index, item in enumerate(config.FINGERPRINT_OBSERVERS):
        raw = item if isinstance(item, dict) else {}
        label = str(raw.get("label") or "").strip()
        key_env = primary if index == 0 else str(raw.get("key_env") or "").strip()
        if not label or not key_env:
            continue
        if any(item["label"] == label or item["key_env"] == key_env for item in observers):
            continue
        observers.append({"label": label, "key_env": key_env})
    return observers


def _fp_key_identity(key: str) -> str:
    """API key 的不可逆标识：只用于判断观测点身份是否换了，不把明文写进基线。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _fp_hot_window_active(conn, cycle_at: str) -> bool:
    """当前是否在「变化后 2 小时热窗」内（状态由 run._note_fingerprint_hot 写 state）。"""
    if conn is None:
        return False
    until = store.parse_iso(store.state_get(conn, config.FINGERPRINT_HOT_UNTIL_KEY, ""))
    now = store.parse_iso(cycle_at or "")
    if until is None or now is None:
        return False
    if until.tzinfo is None:
        until = until.astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    return now < until


def _fp_observer_mode(conn, outcome) -> str:
    """本轮观测点模式：auto 时平常轮流、热窗内并发；其余模式按开关原样用。"""
    mode = config.fingerprint_observer_mode()
    if mode == config.FINGERPRINT_OBSERVER_MODE_AUTO:
        return (config.FINGERPRINT_OBSERVER_MODE_CONCURRENT
                if _fp_hot_window_active(conn, outcome.cycle_at)
                else config.FINGERPRINT_OBSERVER_MODE_ROTATE)
    return mode


def _fp_rotate_observer(baseline, available: list[dict[str, str]]) -> dict[str, str]:
    """按名单顺序轮：上次探过 X 就轮到 X 的下一个；没记录从第一个起。"""
    labels = [item["label"] for item in available]
    cursor = str(baseline.meta.get("fp_observer_cursor") or "")
    index = (labels.index(cursor) + 1) % len(labels) if cursor in labels else 0
    return available[index]


def _fp_probe_observer(settings: dict, models: list[str], budget: int,
                       key_env: str) -> dict[str, str]:
    """按一个观测点探测这批模型的指纹：FIM 优先、失败回退 Chat，请求数用尽就停。"""
    probes: dict[str, str] = {}
    left = budget
    for model in models:
        if left <= 0:
            break
        for path in (settings.get("path"), settings.get("fallback_path")):
            if not path or left <= 0:
                continue
            left -= 1
            try:
                data = api.request(path, method="POST",
                                   payload=_fingerprint_payload(path, model, settings),
                                   key_env=key_env)
            except api.ApiError:
                continue
            fingerprint = str(data.get("system_fingerprint") or "")
            if fingerprint:
                probes[model] = fingerprint
                break
    return probes


def _fp_stored_observers(baseline: Any, observers: list[dict[str, str]],
                         previous: dict[str, str]) -> dict[str, dict[str, str]]:
    """基线里各观测点上次看到的指纹；旧基线（只有一份 probes）归第一个观测点。

    迁移不能产生事件：把历史值记在 A 名下，B 首次探测只是建自己的基线。
    """
    stored: dict[str, dict[str, str]] = {}
    raw = baseline.get("observers")
    if isinstance(raw, dict):
        for label, values in raw.items():
            if isinstance(values, dict):
                stored[str(label)] = {str(model): str(value)
                                      for model, value in values.items() if str(value)}
    if not stored and previous:
        stored[observers[0]["label"]] = dict(previous)
    return stored


def _fp_short(value: str) -> str:
    """指纹短标签：已收录写明文，未收录给前 12 位（括注里用，不带「未收录」后缀）。"""
    plain = _fp_plaintext(value)
    if plain:
        return plain
    raw = str(value or "")
    return raw[:12] + "…" if len(raw) > 12 else raw


def _fp_change_note(observers: list[dict[str, str]], observations: dict[str, dict[str, str]],
                    changed: dict[str, tuple[str, str]], model: str, old: str) -> str:
    """事件正文里的观测点括注：说清这个新值是哪个观测点看到的、别人是不是还停在旧值。"""
    labels = [item["label"] for item in observers if item["label"] in changed]
    if len(changed) > 1:
        values = {changed[label][1] for label in labels}
        if len(values) == 1:
            return "（观测点 " + "、".join(labels) + " 都看到）"
        return "（" + "；".join("观测点 " + label + " 看到 " + _fp_short(changed[label][1])
                                for label in labels) + "）"
    label = labels[0]
    # 另一个观测点还停在旧值 = 只切换了部分账号的后端（灰度），这是最该说清的一句。
    still_old = [item["label"] for item in observers
                 if item["label"] != label and item["label"] in observations
                 and (observations.get(item["label"]) or {}).get(model) == old]
    if not still_old:
        return ""
    return "（观测点 " + label + " 看到；观测点 " + "、".join(still_old) + " 未变）"


def _fp_drop_catch_up(changes: dict[str, dict[str, tuple[str, str]]],
                       stored: dict[str, dict[str, str]],
                       observers: list[dict[str, str]],
                       reported: dict[str, str]) -> list[str]:
    """另一个观测点已经有的同一个新值，后跟上的那个不再重复出事件。

    一次后端灰度切换会让先切的那批账号先变、其余的过几分钟才跟上；两边各报一条
    等于同一个切换推两次。只有跟到「别人已经有的值」才吞，变到第三个值照常报。
    「别人有」不等于「已经报过」：新观测点首轮只建基线、换 key 首轮只更新展示，
    这些值都还没出过事件，旧观测点跟上来时必须照常报。
    """
    notes: list[str] = []
    labels = [item["label"] for item in observers]
    for model in sorted(changes):
        for label in list(changes[model]):
            _, fingerprint = changes[model][label]
            if reported.get(model) != fingerprint:
                continue
            ahead = [other for other in labels
                     if other != label and (stored.get(other) or {}).get(model) == fingerprint]
            if not ahead:
                continue
            changes[model].pop(label)
            notes.append(model + "：观测点 " + label + " 跟上了观测点 "
                         + "、".join(ahead) + " 已有的同一个值，本轮不重复报")
        if not changes[model]:
            changes.pop(model)
    return notes


def _compare_fingerprint(task, baseline, outcome, *, full: bool = False,
                         dry_run: bool = False, **_kw) -> None:
    settings = task.get("api") or {}
    if dry_run and task.get("api"):
        _result(outcome, "fp", STATUS_DISABLED, "演练模式：不调用官方 API（不会产生任何请求）")
        return
    observers = _fp_observers(settings)
    available: list[dict[str, str]] = []
    # 同一个账号的两把 key 是同一个观测点：重复探只是把同一份结果花两遍钱。
    keys_in_use: dict[str, str] = {}
    configured_key: dict[str, str] = {}
    key_ids: dict[str, str] = {}
    for item in observers:
        value = api.api_key(item["key_env"])
        if not value:
            continue
        configured_key[item["label"]] = value
        key_ids[item["label"]] = _fp_key_identity(value)
        twin = keys_in_use.get(value)
        if twin:
            outcome.notes.append("观测点 " + item["label"] + " 与 " + twin
                                 + " 用的是同一把 key，本轮按一个观测点算")
            continue
        keys_in_use[value] = item["label"]
        available.append(item)
    if not available:
        stored_observers = baseline.get("observers")
        lost = sorted(stored_observers) if isinstance(stored_observers, dict) else []
        for label in lost:
            outcome.results.append(ObjectResult(
                key="fp#" + label, status=STATUS_FETCH_FAILED,
                detail="观测点 " + label + " 以前探过、现在没有可用的 API key"))
        if lost:
            outcome.notes.append("观测点 " + "、".join(lost)
                                 + " 以前探过、现在没有可用的 API key，本轮记为不完整")
        _result(outcome, "fp", STATUS_DISABLED,
                "未配置 API key：这项检查没启用（会显示成未启用，不会显示成正常）")
        return
    if _fingerprint_switch_off(task, api.api_key(available[0]["key_env"])):
        _result(outcome, "fp", STATUS_DISABLED,
                "指纹探针总开关未开启（" + config.FINGERPRINT_SWITCH_ENV
                + "）：这项检查没启用，不会显示成正常")
        return
    # 基线里的模型集合只增不减：探不到某个模型不代表它下线（下线是 catalog 的活），
    # 但把它从集合里删掉，就再也不会去探它了——永久漏监控。
    # 例外：2026-12-04 修正前误用的旧别名要从基线里剔除；它们实际都命中默认模型，
    # 留着会继续探错模型、并在站点上显示成两个假模型。
    legacy = {str(item) for item in config.FINGERPRINT_LEGACY_MODELS}
    stored_models = [str(item) for item in (baseline.get("models") or []) if str(item)]
    # P0（2026-12-06 审计）：模型集合 = 种子 + 本任务已探过的 + catalog 基线里的。
    # 只增不减：某个模型本轮没探到不能把它从集合里删掉，否则一次抖动就永久漏监控。
    candidates = [*config.FINGERPRINT_SEED_MODELS, *stored_models,
                  *_catalog_models(_kw.get("data_dir"))]
    models = [item for item in dict.fromkeys(candidates) if item and item not in legacy]
    # 0 是合法配置（一个模型 / 一次请求都不探），不能用 or 吞成默认值：
    # 一旦有人显式配 0，or 会让它变成 8/12，多探多花钱（E3）。
    raw_models = settings.get("max_models")
    limit = (config.MAX_PROBE_MODELS if raw_models is None or str(raw_models).strip() == ""
             else int(raw_models))
    raw_requests = settings.get("max_paid_requests_per_round")
    requests_left = (config.MAX_PAID_REQUESTS_PER_ROUND
                     if raw_requests is None or str(raw_requests).strip() == ""
                     else int(raw_requests))
    budget = requests_left
    # 0 是合法配置（这轮不探），不能用 or 吞成默认值（E3）。
    if limit <= 0 or budget <= 0:
        outcome.results.append(ObjectResult(
            key="fp", status=STATUS_SKIPPED,
            detail="按配置本轮不探指纹（max_models=" + str(limit)
                   + " / max_paid_requests_per_round=" + str(budget) + "）"))
        return
    observer_mode = _fp_observer_mode(_kw.get("conn"), outcome)
    probe_observers = available
    if observer_mode == config.FINGERPRINT_OBSERVER_MODE_ROTATE:
        picked = _fp_rotate_observer(baseline, available)
        probe_observers = [picked]
        outcome.observations["fingerprint_observer_pick"] = picked["label"]
        if len(available) > 1:
            outcome.notes.append("轮流模式：本轮只探观测点 " + picked["label"]
                                 + "（共 " + str(len(available)) + " 个观测点轮换）")
    outcome.observations["fingerprint_observer_mode"] = observer_mode
    # max_paid_requests_per_round 是「每个观测点」的上限：一把 key 被限流 / 挂掉
    # 不能把另一把 key 的额度吃掉，否则第二观测点等于没接。
    probes_by_observer: dict[str, dict[str, str]] = {}
    for observer in probe_observers:
        probes_by_observer[observer["label"]] = _fp_probe_observer(
            settings, models[:limit], budget, observer["key_env"])
    if observer_mode == config.FINGERPRINT_OBSERVER_MODE_ROTATE:
        baseline.meta["fp_observer_cursor"] = probe_observers[0]["label"]
    # 以前探过的观测点现在没 key（或从名单里删掉）不能静默跳过：记 fp#label 失败，
    # 让本轮标成不完整；轮流模式里「已配 key、这轮没轮到」不算失败。
    stored_observers = baseline.get("observers")
    stored_labels = set(stored_observers) if isinstance(stored_observers, dict) else set()
    available_labels = {item["label"] for item in available}
    stale = sorted(label for label in stored_labels
                   if label not in available_labels
                   and configured_key.get(label) not in keys_in_use)
    for label in stale:
        outcome.results.append(ObjectResult(
            key="fp#" + label, status=STATUS_FETCH_FAILED,
            detail="观测点 " + label + " 以前探过、现在没有可用的 API key"))
    if stale:
        outcome.notes.append("观测点 " + "、".join(stale)
                             + " 以前探过、现在没有可用的 API key，本轮记为不完整")
    previous = dict(baseline.get("probes") or {})
    for legacy_model in config.FINGERPRINT_LEGACY_MODELS:
        previous.pop(legacy_model, None)
    if not any(probes_by_observer.values()):
        # 一次都没探到 ≠ 没变化：这是最该报警的时候（D8 不许假绿、D24 不许说没变化）。
        _result(outcome, "fp", STATUS_FETCH_FAILED, "本轮一次指纹都没探到，不能判「没变化」")
        return
    stored = _fp_stored_observers(baseline, observers, previous)
    raw_reported = baseline.get("reported")
    # 旧基线没有 reported 时不能把 probes 展示值当成「已上报」：换 key / 新观测点
    # 首轮只更新展示不出事件，展示值可能从未报过（R3-1）。宁可首次升级轮不吞跟值。
    reported = ({str(key): str(value) for key, value in raw_reported.items() if str(value)}
                if isinstance(raw_reported, dict) else {})
    # D53 ③：换 key = 换观测点身份。清掉这个 label 记住的旧值，首次探测只建基线；
    # 否则新账号第一次探测会被当成「它变了」误报。旧基线没有钥匙标识时先补记，不清值。
    prior_stored = {label: dict(values) for label, values in stored.items()}
    saved_key_ids = baseline.get("observer_keys")
    saved_key_ids = dict(saved_key_ids) if isinstance(saved_key_ids, dict) else {}
    rotated = [label for label in sorted(key_ids)
               if saved_key_ids.get(label) and saved_key_ids[label] != key_ids[label]]
    if rotated:
        for label in rotated:
            stored.pop(label, None)
        outcome.notes.append("观测点 " + "、".join(rotated)
                             + " 的 API key 已更换，按新观测点重建基线")
    expected = min(limit, len(models))
    for label, probes in probes_by_observer.items():
        if not probes:
            outcome.results.append(ObjectResult(
                key="fp#" + label, status=STATUS_FETCH_FAILED,
                detail="观测点 " + label + " 一次指纹都没探到"))
        elif len(probes) < expected:
            outcome.results.append(ObjectResult(
                key="fp#" + label, status=STATUS_FETCH_FAILED,
                detail="观测点 " + label + " 只探到 " + str(len(probes))
                       + "/" + str(expected) + " 个模型的指纹"))
    changes: dict[str, dict[str, tuple[str, str]]] = {}
    for label, probes in probes_by_observer.items():
        seen = stored.get(label) or {}
        for model, fingerprint in probes.items():
            old = seen.get(model)
            if old and old != fingerprint:
                changes.setdefault(model, {})[label] = (old, fingerprint)
    # 同一把 key 配在多个位置时只有第一个是有效观测点；别名保留的旧值不能当「别人已领先」，
    # 否则会把实际观测点的真变化吞掉。
    active_labels = [item["label"] for item in available]
    outcome.notes.extend(_fp_drop_catch_up(changes, stored, available, reported))
    stamp = now_iso()
    signals: list[dict] = []
    display = dict(previous)
    origin = baseline.get("fp_origin")
    origin = dict(origin) if isinstance(origin, dict) else {}
    rotated_set = set(rotated)
    rotated_origin_models: set[str] = set()
    for model in list(origin):
        item = origin.get(model)
        if isinstance(item, dict) and str(item.get("observer") or "") in rotated_set:
            origin.pop(model, None)
            rotated_origin_models.add(model)
    changed_models: set[str] = set()
    for model in sorted(changes):
        changed = changes[model]
        label = next(item["label"] for item in observers if item["label"] in changed)
        old, fingerprint = changed[label]
        # 正文只给新旧对比：收录了明文的写明文，没收录的给前 12 位，绝不猜。
        signals.append({"kind": "fingerprint_change",
                        "detail": model + " 指纹 " + _fp_short(old)
                                  + " → " + _fp_short(fingerprint)
                                  + _fp_change_note(observers, probes_by_observer,
                                                    changed, model, old),
                        "before": old, "after": fingerprint,
                        "before_plain": _fp_plaintext(old),
                        "after_plain": _fp_plaintext(fingerprint),
                        "observer": label,
                        "observers": sorted(changed)})
        # 展示值以「变了的那一个」为准：另一个人没变不能把这次变化盖回去。
        display[model] = fingerprint
        reported[model] = fingerprint
        origin[model] = {"observer": label, "at": stamp}
        changed_models.add(model)
    # 换 key 首轮不能继续展示上一把 key 留下的旧值：能拿到本轮新探测就更新
    # 展示值和来源；拿不到则回退到仍有效的观测点，连回退都没有就清掉旧展示。
    rotated_probe: dict[str, tuple[str, str]] = {}
    current_probe: dict[str, tuple[str, str]] = {}
    stored_live: dict[str, tuple[str, str]] = {}
    for label in active_labels:
        for model, fingerprint in (probes_by_observer.get(label) or {}).items():
            current_probe.setdefault(model, (label, fingerprint))
            if label in rotated_set:
                rotated_probe.setdefault(model, (label, fingerprint))
        for model, value in (stored.get(label) or {}).items():
            stored_live.setdefault(model, (label, value))
    affected = set(rotated_origin_models)
    for model, shown in previous.items():
        if model in affected or model in changed_models:
            continue
        owner = origin.get(model)
        owner_label = str(owner.get("observer") or "") if isinstance(owner, dict) else ""
        if owner_label in active_labels and owner_label not in rotated_set:
            continue
        if any((stored.get(label) or {}).get(model) == shown
               or (probes_by_observer.get(label) or {}).get(model) == shown
               for label in active_labels if label not in rotated_set):
            continue
        if model in rotated_probe or any(
                (prior_stored.get(label) or {}).get(model) == shown
                for label in rotated_set):
            affected.add(model)
    for model in sorted(affected - changed_models):
        owner = origin.get(model)
        owner_label = str(owner.get("observer") or "") if isinstance(owner, dict) else ""
        if owner_label in active_labels and owner_label not in rotated_set:
            continue
        replacement = rotated_probe.get(model) or current_probe.get(model)
        if replacement:
            label, fingerprint = replacement
            display[model] = fingerprint
            origin[model] = {"observer": label, "at": stamp}
            continue
        fallback = stored_live.get(model)
        if fallback:
            display[model] = fallback[1]
            origin.pop(model, None)
            continue
        display.pop(model, None)
        origin.pop(model, None)
    # 以前没探到过的模型也要进展示值，否则站点模型目录里「当前指纹」是空的。
    for observer in observers:
        for model, fingerprint in (probes_by_observer.get(observer["label"]) or {}).items():
            display.setdefault(model, fingerprint)
    # 基线只增不减：某轮某个模型没探到（请求失败 / 被限流）不能把它的旧指纹一起丢掉，
    # 否则下一轮探到新指纹时没有旧值可比，后端悄悄换模型也发现不了（D0-1）。
    merged: dict[str, dict[str, str]] = {label: dict(values) for label, values in stored.items()}
    for label, probes in probes_by_observer.items():
        merged.setdefault(label, {}).update(probes)
    saved_key_ids.update(key_ids)
    baseline.put("observer_keys", saved_key_ids)
    baseline.put("observers", merged)
    baseline.put("probes", display)
    baseline.put("reported", reported)
    baseline.put("fp_origin", origin)
    baseline.put("models", sorted({*models, *display}))
    _result(outcome, "fp", STATUS_CHANGED if signals else STATUS_UNCHANGED, "", signals)
    per_observer = {label: dict(sorted(probes.items()))
                    for label, probes in sorted(probes_by_observer.items())}
    if _want_task_data(outcome, full):
        # 只写这一轮真的探到的指纹（排序），失败的模型不写空值。
        _append_task_data(outcome, {"fingerprints": dict(sorted(display.items())),
                                    "fingerprint_observers": per_observer})
    # F-15：同样的值也要进每轮报告（不等于全量轮证据文件）。
    # 稳定轮如果只留一句 unchanged，事后分不清「真没变」和「其实没探到」。
    outcome.observations["fingerprints"] = dict(sorted(display.items()))
    outcome.observations["fingerprint_observers"] = per_observer


def _balance_sample(data: dict) -> tuple[str, float | None, str]:
    """从 /user/balance 响应里取一次读数：优先 CNY，否则第一个币种。

    返回 (币种, 金额, 原始文本)。金额解析不出时给 None，由调用方记解析失败——
    不能拿 0 顶上，否则一次接口抖动就会被当成「余额掉到 0」。
    """
    infos = data.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        return "", None, ""
    chosen = None
    for item in infos:
        if not isinstance(item, dict):
            continue
        currency = str(item.get("currency") or "").strip().upper()
        if currency == "CNY":
            chosen = item
            break
        if chosen is None:
            chosen = item
    if chosen is None:
        return "", None, ""
    currency = str(chosen.get("currency") or "").strip().upper() or "CNY"
    # 0 是合法余额：用 or 会把数字 0 吞成空串，随后被当成「没有可用金额」报解析失败。
    raw_value = chosen.get("total_balance")
    raw = "" if raw_value is None else str(raw_value).strip()
    amount = balance._amount(raw)
    return currency, amount, raw


def _compare_balance(task, baseline, outcome, *, full: bool = False,
                     dry_run: bool = False, **_kw) -> None:
    if _unconfigured(task, outcome, "balance", dry_run=dry_run):
        return
    data = api.request(task["api"]["path"])
    currency, amount, raw = _balance_sample(data)
    if amount is None:
        _result(outcome, "balance", STATUS_PARSE_FAILED, "余额响应里没有可用金额（" + (currency or "无币种") + "）")
        return
    # 只采样、不比较：余额是健康指标，不是要播报的「变化」，所以永远记 unchanged。
    baseline.put("total", raw)
    # 日消耗告警靠一串采样点：旧链路存在 balance-history.json，新链路放进同一份
    # 基线（90 天 / 8000 点上限），切正式后第一次采样就开始积累。
    now_text = outcome.cycle_at or now_iso()
    now_dt = balance.parse_at(now_text) or datetime.now(timezone.utc)
    started = str(baseline.get("watch_started_at") or "")
    if not started:
        started = now_text
        baseline.put("watch_started_at", started)
    points = baseline.get("history")
    if not isinstance(points, list):
        points = []
    points = balance.add_point(points, now_text, amount, currency)
    points = balance.prune(points, now=now_dt)
    baseline.put("history", points)
    summary = balance.summarize(points, now=now_dt, started_at=started,
                                currency=currency, amount=amount)
    # 告警判定在 run.py：这里只把这一轮的读数摘要交上去，不发信、不写告警状态。
    outcome.observations["balance"] = summary
    _result(outcome, "balance", STATUS_UNCHANGED)
    # 余额不参与证据快照：余额数值天然每轮都变，写进 data.json 会让 fingerprint
    # 来源每次全量都「有差异 → 转正新版本」，与「零变化删新留老」相违背。


# 价格页的写法很杂：deepseek-chat、DeepSeek-V4.1-Flash、DeepSeek V5、DeepSeek-V3.2-Exp。
# 只认 deepseek-<已知词> 的话，「DeepSeek V5」这种新版本根本报不出来。

# 加新的比对方式时注意：**首次运行只建基线、不报变化**这条铁律是每个 handler
# 自己负责的（compare_task 只在整份基线为空时统一兜一层）。新 handler 忘了做，
# 切流当天就会刷一批假事件。
_HANDLERS = {
    "page": _compare_page,
    "asset": _compare_asset,
    "release": _compare_release,
    "npm": _compare_npm,
    "commits": _compare_commits,
    "desktop": _compare_desktop,
    "app": _compare_app,
    "catalog": _compare_catalog,
    "fingerprint": _compare_fingerprint,
    "balance": _compare_balance,
}
