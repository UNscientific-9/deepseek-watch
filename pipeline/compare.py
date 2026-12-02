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

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import api, config, extract, fetch, store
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


@dataclass
class ObjectResult:
    key: str
    status: str
    signals: list[dict] = field(default_factory=list)
    detail: str = ""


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
    notes: list[str] = field(default_factory=list)
    # 基线句柄：run.py 在「信号真的入库之后」才调它落盘，
    # 避免出现「基线先前进、信号没写进去」的永久漏报（D0-1）。
    baseline: Any = None
    # 大文件证据（前端包等）：比对阶段只把字节收集到这里，由 run.py 在信号入库后
    # 统一落盘（D39），比对函数自己不产生写盘副作用，dry-run 也就天然不写。
    evidence_blobs: list[dict] = field(default_factory=list)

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
        return {
            "checked": len(self.results),
            "changed": self.count(STATUS_CHANGED) + self.count(STATUS_NEW) + self.count(STATUS_GONE),
            "unchanged": self.count(STATUS_UNCHANGED),
            "failed": self.count(STATUS_FETCH_FAILED),
            "skipped": self.count(STATUS_SKIPPED),
            "disabled": self.count(STATUS_DISABLED),
            "parse_failed": self.count(STATUS_PARSE_FAILED),
        }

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


# ---------------------------------------------------------------- 基线

_TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,60}$")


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


class Baseline:
    """一个任务的「上次完整快照」。某一项失败时不写它，避免污染基线。

    存成 JSON（含正文），因为「变了什么」需要给出逐字的前后对照（D0-2）。
    """

    def __init__(self, task_id: str, data_dir: Path) -> None:
        if not _TASK_ID_RE.match(task_id or ""):
            # task_id 会直接拼进文件路径，「两点斜杠」之类能写到数据目录外面去。
            raise ValueError("任务 id 非法，拒绝拼基线路径：" + repr(task_id))
        self.task_id = task_id
        self.path = Path(data_dir) / "baseline" / (task_id + ".json")
        self.dirty = False
        self.objects: dict[str, Any] = _DirtyDict(self)
        self.meta: dict[str, Any] = _DirtyDict(self)
        self.broken = False

    def load(self) -> "Baseline":
        if not self.path.exists():
            return self
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 基线坏了 ≠ 首次运行。当成首次运行就会把这一轮的真变化「建基线」吞掉，
            # 然后永远判没变化（D0-1）。宁可本轮判不完整。
            self.broken = True
            return self
        # 结构不对和读不出来一样危险：objects 若是列表 / 字符串，_DirtyDict 会直接
        # 抛异常带崩整轮；若是「不是 dict 就跳过」，又会被当成首次运行，把真变化
        # 吞进新基线（第 5 条）。两种都按损坏处理，本轮不建基线。
        objects = data.get("objects") if isinstance(data, dict) else None
        meta = data.get("meta", {}) if isinstance(data, dict) else None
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"task_id": self.task_id, "meta": self.meta, "objects": self.objects}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)
        self.dirty = False

    def get(self, key: str) -> Any:
        """原样返回存进去的值（可能是 dict / list / str），调用方自己判断类型。"""
        return self.objects.get(key)

    def put(self, key: str, value: Any) -> None:
        self.objects[key] = value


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


# ---------------------------------------------------------------- 入口

def compare_task(conn, task: dict, *, data_dir: Path, full: bool = False,
                 now: str | None = None, write: bool = True) -> Outcome:
    """跑一个任务的一轮比对。

    full=True 用于每日全量对账（D26）：不吃 304、不看游标、全部重比。

    write=False 表示「只比对，不落任何本地状态」——游标、基线都由调用方决定
    什么时候写。run.py 用它来保证顺序：报告与信号先入库，基线最后才前进，
    这样「基线走了、信号没写进去」的永久漏报（D0-1）不会发生。
    """
    source = str(task["id"]).split(".", 1)[0]
    outcome = Outcome(task_id=task["id"], source=source, cycle_at=now or now_iso())
    handler = _HANDLERS.get(task.get("compare"))
    if handler is None:
        outcome.notes.append("未知比对方式 " + repr(task.get("compare")) + "，本轮记不完整")
        outcome.results.append(ObjectResult(key=task["id"], status=STATUS_PARSE_FAILED,
                                            detail="未知比对方式"))
        return outcome
    baseline = Baseline(task["id"], data_dir).load()
    if baseline.broken:
        outcome.results.append(ObjectResult(
            key=task["id"], status=STATUS_PARSE_FAILED,
            detail="基线文件损坏，本轮拒绝建立新基线，也不许判「没变化」"))
        outcome.finalize()
        return outcome
    first_run = not baseline.objects
    try:
        handler(task, baseline, outcome, data_dir=data_dir, full=full, conn=conn)
    except Exception as exc:  # noqa: BLE001 - 一个任务炸了不能带崩整轮
        outcome.notes.append("比对过程异常：" + type(exc).__name__ + ": " + str(exc))
        outcome.results.append(ObjectResult(key=task["id"], status=STATUS_PARSE_FAILED,
                                            detail=type(exc).__name__ + ": " + str(exc)))
    if first_run:
        # 首次运行只建基线：否则接上新流水线的第一分钟就会把现有页面全报一遍假事件。
        for result in outcome.results:
            if result.status in (STATUS_CHANGED, STATUS_NEW, STATUS_GONE):
                result.status = STATUS_UNCHANGED
                result.detail = "首次运行：只建基线"
            result.signals = []
        outcome.notes.append("首次运行：只建立基线，不报变化")
    _sanitize(outcome)
    outcome.finalize()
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
    if baseline is not None and baseline.dirty:
        baseline.save()
    if not full:
        _save_cursor(conn, task_id, outcome)
    # 页面任务的「首轮累计集合」在 --full 轮也要落盘：否则全量轮被截断后，
    # 下一轮会读到旧的累计集合，可能提前宣布首轮完成。
    if outcome.total > 0:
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
        store.state_set(conn, "pass_seen:" + task_id,
                        json.dumps(sorted(seen), ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _budget_left() -> bool:
    remaining = fetch.round_remaining()
    return remaining is None or remaining > 0


# ---------------------------------------------------------------- 页面类

_SITEMAP_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)
# 文档站 sitemap 收缩保护：低于保留比例先观察一轮，连续两轮才接受。
# 旧 docwatch 有同样的保护；删掉它会让一次发布截断把整站判成「页面消失」，
# 下一轮恢复后又全部判「新增页面」，同时把基线清空（D0-1）。
_SITEMAP_MIN_KEEP_RATIO = 0.8
_SITEMAP_SHRINK_MIN_PAGES = 10
_DOCS_HOST = "api-docs.deepseek.com"


def _parse_sitemap(xml: str) -> tuple[list[str], bool]:
    """返回 (页面 URL 列表, 是不是 sitemap 索引)。"""
    is_index = "<sitemapindex" in (xml or "").lower()
    return [u.strip() for u in _SITEMAP_LOC_RE.findall(xml or "") if u.strip()], is_index


def _docs_zh_pages(urls: list[str]) -> list[str]:
    """文档站 sitemap 的英文路径 → /zh-cn 中文镜像（与旧 docwatch 口径一致）。

    文档站的中文页就是英文路径加 /zh-cn 前缀；生产 sitemap 里经常是英文路径，
    不映射就会去盯英文页，中文页的价格/限流/错误码变化全部漏报。
    """
    out: list[str] = []
    for url in urls:
        parts = urlsplit(url)
        if (parts.hostname or "") != _DOCS_HOST:
            out.append(url)
            continue
        path = parts.path or "/"
        low = path.lower()
        if low.endswith(".xml") or "/sitemap" in low:
            continue
        if not path.endswith("/"):
            path += "/"
        if path.startswith("/zh-cn/") or path == "/zh-cn":
            zh = path
        else:
            zh = "/zh-cn" + path
        full = "https://" + _DOCS_HOST + zh
        if full not in out:
            out.append(full)
    return out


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
            urls, is_index = _parse_sitemap(response.text)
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
                    for child in children[:_MAX_SUBMAPS]:
                        try:
                            sub = fetch.fetch_with_retry(child, allowed_hosts=task["allowed_hosts"])
                            sub_urls, _ = _parse_sitemap(sub.text)
                            if not sub_urls:
                                # 单个子 sitemap 为空不等于「整份清单失败」：合法的空 locale
                                # 不该让 docs 任务永久不完整（M1）。但也不能据此判该子站的
                                # 页面全部消失；先记下来，有基线时本轮跳过消失判定。
                                empty_child = True
                                outcome.notes.append("子 sitemap 解析出 0 个页面，跳过：" + child)
                            else:
                                _extend_pages(pages, seen, _docs_zh_pages(sub_urls))
                        except fetch.FetchError as exc:
                            outcome.notes.append("子 sitemap 抓取失败：" + str(exc))
                            ok = False
            else:
                _extend_pages(pages, seen, _docs_zh_pages(urls))
            if not pages:
                outcome.notes.append("sitemap 解析出 0 个页面，按解析失败处理")
                ok = False
        except fetch.FetchError as exc:
            outcome.notes.append("sitemap 抓取失败：" + str(exc))
            ok = False
    # 单个页面的任务（如 Harness 宣传页）没有 sitemap，直接盯一个 URL。
    if task.get("url"):
        _extend_pages(pages, seen, [task["url"]])
    _extend_pages(pages, seen, list(task.get("extra_pages") or ()))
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
        baseline.meta["first_pass_attempted"] = [
            item for item in attempted if item != page_url]


def _compare_page(task, baseline, outcome, *, data_dir, full, conn, **_kw) -> None:
    pages, ok, empty_child = _page_list(task, outcome)
    outcome.total = len(pages)
    outcome.covered = 0
    if not ok:
        # 页面清单不完整时**绝不做消失判定**：那会把整站判成下线、把基线清空，
        # 下一轮又全变成「新增页面」——一次 5xx 抖动就能造几十条假事件。
        # 但已知页面仍要照常比：整轮放弃会让站点永久停比（D24 只要求不许说「没变化」）。
        # 清单完全没拿到 = 抓取失败；拿到了但被截断（子 sitemap 超上限）= 截断。
        status = STATUS_FETCH_FAILED if not pages else STATUS_TRUNCATED
        outcome.results.append(ObjectResult(key="sitemap", status=status,
                                            detail="页面清单不完整，本轮不做消失/新增判定"))
        if not pages:
            return
    known = set(baseline.objects)
    # 页面清单突然大幅收缩（发布截断 / 子 sitemap 空壳）时先别判消失：
    # 旧清单保留一轮，连续两轮看到同一份收缩清单才接受。
    if ok and known:
        shrunk = (len(known) >= _SITEMAP_SHRINK_MIN_PAGES
                  and len(pages) < len(known) * _SITEMAP_MIN_KEEP_RATIO)
        if shrunk:
            pending = baseline.meta.get("sitemap_shrink_pending")
            if not (isinstance(pending, list) and pending == sorted(pages)):
                baseline.meta["sitemap_shrink_pending"] = sorted(pages)
                ok = False
                outcome.notes.append(
                    "页面清单异常收缩（" + str(len(known)) + " → "
                    + str(len(pages)) + " 页），先保留旧清单，下一轮确认")
                outcome.results.append(ObjectResult(
                    key="sitemap", status=STATUS_TRUNCATED,
                    detail="页面清单异常收缩，本轮不做消失/新增判定"))
            else:
                baseline.meta.pop("sitemap_shrink_pending", None)
                outcome.notes.append(
                    "页面清单连续两轮收缩（" + str(len(known)) + " → "
                    + str(len(pages)) + " 页），确认接受新清单")
        else:
            baseline.meta.pop("sitemap_shrink_pending", None)
    # 有基线后某个子 sitemap 变空：它下面的旧页面不在本轮 pages 里，但没有任何
    # 证据说明这些页面真的下线了。跳过本轮消失判定、保留基线；清单恢复后照常比。
    # 这里不把 ok 置 False：其他健康子 sitemap 里的新页面仍应正常报 new_page。
    gone_ok = ok
    if ok and empty_child and known:
        missing = known - set(pages)
        if missing:
            gone_ok = False
            outcome.notes.append(
                "有子 sitemap 本轮为空，跳过消失判定，先保留 "
                + str(len(missing)) + " 个页面")
            outcome.results.append(ObjectResult(
                key="sitemap", status=STATUS_TRUNCATED,
                detail="子 sitemap 为空，本轮不做消失判定"))
    first_pass = bool(baseline.meta.get("first_pass_complete"))
    start = 0 if full else int(_get(conn, "cursor:" + task["id"], "0") or 0)
    # 重建核对在一轮里共用：同一个文件 71 个页面只抓一次、只报一次。
    verify_state: dict = {}
    if start >= len(pages):
        start = 0
    # 首轮完整遍历的累计集合：从游标续跑时接着上一轮的进度，不能每轮清零。
    if full or start == 0:
        outcome.pass_seen = set()
    else:
        try:
            outcome.pass_seen = set(json.loads(_get(conn, "pass_seen:" + task["id"], "[]")))
        except (TypeError, ValueError):
            outcome.pass_seen = set()
    skipped_new = False
    for index in range(start, len(pages)):
        if not _budget_left():
            outcome.notes.append("时间预算用完，停在 " + str(index) + "/" + str(len(pages)) + "，下一轮接着比")
            outcome.results.append(ObjectResult(key="budget", status=STATUS_TRUNCATED,
                                                detail="已比 " + str(index) + "/" + str(len(pages))))
            outcome.cursor = index
            return
        outcome.cursor = index + 1
        page_url = pages[index]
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
                             verify_state=verify_state):
            # 覆盖率只算「真的比完了」的：失败/截断的页面不能算进覆盖，
            # 否则一半没抓到也会宣布「完整」（D24/D25）。
            outcome.covered += 1
            outcome.pass_seen.add(page_url)
    if gone_ok:
        for page in sorted(known - set(pages)):
            baseline.objects.pop(page, None)
            # 确认消失的页面要从 attempted 里清掉：以后它再出现，应正常报新增。
            _forget_first_pass_attempted(baseline, page)
            outcome.results.append(ObjectResult(
                key=page, status=STATUS_GONE,
                signals=[{"kind": "gone_page", "page": page}], detail="页面从 sitemap 消失"))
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


def _compare_one_page(task, baseline, outcome, page_url, *, full: bool,
                      first_pass_complete: bool, verify_state: dict) -> bool:
    """比一个页面；返回「这一项真的比完了」（失败 / 截断都返回 False）。

    `first_pass_complete` 表示「首轮完整遍历已完成」（历史命名 first_pass，勿按
    字面理解）：只有它成立后，无基线的页面才允许报 new_page。
    """
    entry = baseline.get(page_url) if isinstance(baseline.get(page_url), dict) else {}
    try:
        # 页面和 sitemap 一样要走带重试的入口：一次瞬时断连不该等于「这页没变化」。
        response = fetch.fetch_with_retry(
            page_url, allowed_hosts=task["allowed_hosts"],
            extra_headers=_validators(entry, full))
    except fetch.FetchBudgetExceeded as exc:
        outcome.results.append(ObjectResult(key=page_url, status=STATUS_TRUNCATED, detail=str(exc)))
        return False
    except fetch.FetchError as exc:
        outcome.results.append(ObjectResult(key=page_url, status=STATUS_FETCH_FAILED,
                                            detail=str(exc)))
        # 还没有基线、首轮也没完成：记住「这一页确实在清单里、只是抓不到」，
        # 让它不再堵死首轮完成；恢复成功后只补基线，不误报新增（第 1 条）。
        if not entry and not first_pass_complete:
            _mark_first_pass_attempted(baseline, page_url)
        return False
    if response.status == 304 and entry:
        # 上一轮正文抽取失败时，304 只说明「同一份内容没变」，不代表内容能解析。
        # 直接记 unchanged 会把失败洗掉，页面坏了却每轮报「没变化」（D17/D24）。
        if entry.get("parse_failed_at"):
            outcome.results.append(ObjectResult(
                key=page_url, status=STATUS_PARSE_FAILED,
                signals=[{"kind": "page_html", "page": page_url, "parse_failed": True,
                          "html_sha": entry.get("html_sha") or "",
                          "detail": "服务端 304，但上一轮正文抽取失败，内容仍不可用"}],
                detail="正文抽取失败（304 未解除）"))
            # 这一页已经「见过」并记进基线；不能因为它永久解析不了就堵死首轮完成。
            outcome.pass_seen.add(page_url)
            return False
        outcome.results.append(ObjectResult(key=page_url, status=STATUS_UNCHANGED,
                                            detail="服务端 304"))
        return True

    html = response.text
    text = extract.page_text(html)
    html_sha = extract.sha256_hex(response.body)
    old = entry if isinstance(entry, dict) else {}
    signals: list[dict] = []
    status = STATUS_UNCHANGED
    detail = ""

    if not text:
        # 抓到了但抽不出正文（D17）：照常发布，但必须写明解析失败。
        outcome.results.append(ObjectResult(
            key=page_url, status=STATUS_PARSE_FAILED,
            signals=[{"kind": "page_html", "page": page_url, "parse_failed": True,
                      "html_sha": html_sha,
                      "detail": "页面结构可能大改，本次正文抽取失败"}],
            detail="正文抽取失败"))
        # 解析失败**不能覆盖**旧正文：否则下一轮真变了也只能说「HTML 变了」，
        # 说不出「从什么变成什么」（D0-2）。
        # 失败时间只在第一次失败时记：每轮都写新时间戳会让整份基线（约 650 KB）
        # 因为一个永久解析不了的页面每 5 分钟重写一次（复核第 7 条）。
        failed_at = str(old.get("parse_failed_at") or "") or now_iso()
        entry = _entry_from(response, html_sha=html_sha, parse_failed_at=failed_at)
        if old.get("text"):
            entry["text"] = old.get("text") or ""
            entry["text_sha"] = old.get("text_sha") or ""
        baseline.put(page_url, entry)
        # 解析失败也算「见过」：基线里已记下 html_sha / parse_failed_at，
        # 首轮遍历可以完成，否则一个坏页会让新页面永远不通知（H2）。
        outcome.pass_seen.add(page_url)
        return False

    text_sha = extract.sha256_hex(text.encode())
    refs = extract.references(html, page_url)
    ref_kinds = {ref["url"]: ref["kind"] for ref in refs}
    ref_urls = sorted(ref_kinds)
    # 纯重建口径只在这一处算：D29 的判定逻辑不能有两份，否则迟早只改一处。
    old_refs = set(old.get("ref_urls") or [])
    refs_only = _refs_only_changed(old_refs, set(ref_urls))
    # 重建时才有必要核对「改名后的文件里，用户看到的文案有没有变」。
    # 正常轮次一次都不多抓（只在真出现重建时抓那几个改名的文件）。
    verified, string_changes, verify_different = (False, [], False)
    if refs_only and old:
        verified, string_changes, verify_different = _verify_rebuild(
            ref_kinds, set(ref_urls) - old_refs, baseline, task, outcome, verify_state)

    if not old:
        # 只有「已经完整跑过一轮」之后新出现的页面才算新增；否则是基线还没铺完
        # （比如上一轮被预算截断），报「新增页面」就是假事件。
        # 首轮抓取失败过的页面（attempted）也不能报新增：它本来就在 sitemap 里，
        # 只是之前没抓到；这次成功只补基线。
        if page_url in _first_pass_attempted(baseline):
            detail = "首次完整遍历中曾尝试抓取，本次成功，先建基线"
            _forget_first_pass_attempted(baseline, page_url)
        elif first_pass_complete:
            status = STATUS_NEW
            signals.append({"kind": "new_page", "page": page_url})
        else:
            detail = "首次完整遍历中：先建基线"
    elif old.get("text_sha") and old["text_sha"] != text_sha:
        diff = extract.text_diff(old.get("text") or "", text)
        status = STATUS_CHANGED
        signals.append({"kind": "page_text", "page": page_url,
                        "before": old.get("text") or "", "after": text,
                        "text_changed_chars": diff["chars"],
                        # 逐行差异是「变了什么」的定位依据，之前算出来就丢了。
                        "added_lines": diff["added"][:20],
                        "removed_lines": diff["removed"][:20],
                        # 敏感词判定用全量差异（只给前 20 行会漏掉第 25 行的价格，D42）。
                        "sensitive_text": diff.get("sensitive_text") or "",
                        "added_count": diff["added_count"],
                        "removed_count": diff["removed_count"]})
    elif old.get("html_sha") and old["html_sha"] != html_sha:
        status = STATUS_CHANGED
        signals.append({"kind": "page_html", "page": page_url, "refs_only": refs_only,
                        "content_verified": verified, "html_sha": html_sha,
                        "detail": "页面 HTML 变化" + _rebuild_note(
                            refs_only, verified, verify_different)})
    asset_signals = _asset_signals(old, ref_kinds, refs_only=refs_only,
                                  content_verified=verified,
                                  content_different=verify_different)
    # 资源清单变了也是变化：漏掉这一步会让报告写「没变化」，而信号明明在（D0-1）。
    if asset_signals or string_changes:
        status = STATUS_CHANGED
    for signal in asset_signals:
        # 71 个页面共用同一份前端包：这一轮已经报过的文件不再重复报（否则一次重建 70 条）。
        if _claim_asset(verify_state, signal):
            signals.append(signal)
    for change in string_changes:
        signals.append({"kind": "frontend_visible", "asset": change["asset"],
                        "detail": change["name"] + " 用户可见文案变化：新增 "
                                  + str(len(change["added"])) + " 条、移除 "
                                  + str(len(change["removed"])) + " 条",
                        "added": change["added"][:5], "removed": change["removed"][:5]})
    baseline.put(page_url, _entry_from(response, html_sha=html_sha, text=text,
                                       text_sha=text_sha, ref_urls=ref_urls))
    outcome.results.append(ObjectResult(key=page_url, status=status, signals=signals,
                                        detail=detail))
    return True


# 重建核对的上限：一轮里最多核对几个改名文件、单个文件多大。文档站 70 页其实
# 只引用 3 个前端文件（main.*.js / runtime~main.*.js / styles.*.css），成本很低；
# 首页那种 Next.js 站点有十几个 chunk，也要拦一下，别把整轮预算吃掉。
_MAX_VERIFY_FILES = 8
_MAX_VERIFY_BYTES = 4 * 1024 * 1024
# sitemapindex 最多递归抓多少个子 sitemap。超过上限时整轮记「页面清单不完整」，
# 宁可这一轮不比，也不能把没抓到的页面判成「消失」并从基线删掉。
_MAX_SUBMAPS = 100


def _rebuild_note(refs_only: bool, verified: bool, different: bool = False) -> str:
    if not refs_only:
        return ""
    if verified:
        return "（站点重新构建，用户可见文案未变）"
    if different:
        # 至少有一个改名文件真的核对过且内容不同；不能写成「未核对」（M2）。
        # 只有「核对过且相同」或「根本没核对」时不能走这个分支（复核第 6 条）。
        return "（站点重新构建，前端文件内容已核对且与上一版不同）"
    return "（仅资源文件名，内容未核对）"


def _asset_strings(baseline: "Baseline") -> dict:
    """基线里「前端文件 → 中文文案」的记录，键是去掉内容哈希的地址。

    存在 meta 里而不是 objects 里：objects 是「一页一个对象」的命名空间，
    往里塞一个别的字典，下一页遍历时会被当成「页面消失」报出来。
    """
    stored = baseline.meta.get("asset_strings")
    if not isinstance(stored, dict):
        stored = {}
        baseline.meta["asset_strings"] = stored
    return stored


def _verify_rebuild(ref_kinds: dict[str, str], added_refs: set[str],
                    baseline: "Baseline", task: dict, outcome: "Outcome",
                    state: dict) -> tuple[bool, list[dict], bool]:
    """重建时核对内容：改名后的前端文件里，用户能看到的文案是否和上一版一模一样。

    为什么要核对：只比文件名就判「纯重建＝噪音」，一旦打包产物里真带了文案改动，
    用户就收不到通知（D0-1 最严重的那种漏报）。
    为什么便宜：文档站 70 页只引用 3 个前端文件，正常轮次一次都不抓，只有重建时抓；
    而且一轮里同一个文件只抓一次（70 个页面共用缓存）。
    第一次遇到重建时没有上一版记录，就把这一版记下来、如实说「内容未核对」。

    返回 (verified, changes, checked_different)：checked_different 只表示至少有一个
    文件「真的核对过且内容不同」。只核对过但内容一致、或根本没核对，都不能说
    「已核对且与上一版不同」（复核第 6 条）。
    """
    if not added_refs:
        return False, [], False
    cache = state.setdefault("cache", {})
    reported = state.setdefault("reported", set())
    stored = _asset_strings(baseline)
    changes: list[dict] = []
    # 「内容一致」必须是被证明出来的（D29）：所有改名文件都要真的核对过
    # （脚本 / 样式比中文文案，图片 / 字体 / 其它比字节哈希），一个都没漏、
    # 也没超过上限，才敢写「已确认内容一致」。第一次见到的文件没有上一版可比，
    # 如实说「未核对」，不许默认一致。
    candidates = sorted(added_refs)
    verified = bool(candidates) and len(candidates) <= _MAX_VERIFY_FILES
    checked_different = False
    for url in candidates[:_MAX_VERIFY_FILES]:
        stripped = extract.strip_hash_from_url(url)
        if stripped in cache:
            ok_one, one, compared = cache[stripped]
        else:
            ok_one, one, compared = _verify_one_file(url, stripped, stored, task, outcome,
                                                     ref_kinds.get(url, "other"))
            cache[stripped] = (ok_one, one, compared)
        # compared=True 只说明「有上一版、也抓到了」；ok_one=False 才说明内容不同。
        checked_different = checked_different or (compared and not ok_one)
        if not ok_one:
            verified = False
        if one and stripped not in reported:
            reported.add(stripped)
            changes.extend(one)
    return verified, changes, checked_different


def _verify_one_file(url: str, stripped: str, stored: dict, task: dict,
                     outcome: "Outcome", kind: str = "other"
                     ) -> tuple[bool, list[dict], bool]:
    """抓一个改名后的前端文件，和上一版比；顺便把这一版记进基线。

    脚本 / 样式比中文文案（能说清用户看到什么变了）；图片 / 字体 / 其它比字节哈希
    （抽不出文案，但「内容一致」同样必须被证明，不能因为跳过就默认一致）。

    返回 (内容一致, 文案差异, 是否真的核对过)：第三个值用来区分「核对过但不同」
    和「没有上一版可比 / 没抓到」，后者不能声称内容一致（D29 / M2 / M3）。
    """
    previous = stored.get(stripped)
    name = url.rsplit("/", 1)[-1]
    try:
        response = fetch.fetch_with_retry(url, allowed_hosts=task["allowed_hosts"],
                                          accept=fetch.ACCEPT_ANY)
    except fetch.FetchError as exc:
        # 核对不上不影响「页面正文有没有变」这个主结论，但必须说出来（D8）。
        outcome.notes.append("重建核对没抓到 " + name + "：" + str(exc)[:80])
        return False, [], False
    if len(response.body) > _MAX_VERIFY_BYTES:
        outcome.notes.append("重建核对跳过 " + name + "：超过体积上限")
        return False, [], False
    if kind in ("script", "style"):
        current = extract.visible_strings(response.text)
        # 同时记内容指纹：只比中文文案会漏掉「代码/样式变了但文案没变」，
        # 那样真实前端变化会被判成 0 级纯重建（D0-1 / D29）。
        record = {"kind": "text", "text": current,
                  "sha": extract.sha256_hex(response.body)}
        # D39：前端包这类大文件要留版本（30 版 / 2GB），交给 run.py 落盘。
        outcome.evidence_blobs.append(
            {"label": name, "data": bytes(response.body), "url": url})
    else:
        record = {"kind": "sha", "sha": extract.sha256_hex(response.body)}
        current = []
    stored[stripped] = record
    if isinstance(previous, list):
        # 旧基线只记过文案列表（script/style）；按文案比较。
        previous = {"kind": "text", "text": previous}
    if not isinstance(previous, dict):
        return False, [], False  # 第一次见这个文件，没有上一版可比
    if record["kind"] == "sha":
        old_sha = str(previous.get("sha") or "")
        if not old_sha:
            return False, [], False
        return (old_sha == record["sha"]), [], True
    previous_text = list(previous.get("text") or [])
    before = set(previous_text)
    now = set(current)
    added = [value for value in current if value not in before]
    removed = [value for value in previous_text if value not in now]
    old_sha = str(previous.get("sha") or "")
    if added or removed:
        return False, [{"asset": url, "name": name,
                        "added": added, "removed": removed}], True
    if not old_sha:
        # 旧基线只记过文案、没有字节指纹：不能声称「内容一致」（M3）。
        return False, [], False
    if old_sha == record.get("sha"):
        return True, [], True
    # 可见文案没变但字节变了（CSS 布局 / JS 逻辑）：核对过，且确实不同（M2）。
    return False, [], True


def _claim_asset(state: dict, signal: dict) -> bool:
    """一份前端文件在一轮里只报一次（页面之间共用，不去重就会成倍刷）。"""
    url = str(signal.get("asset") or "")
    if not url:
        return True
    seen = state.setdefault("assets", set())
    if url in seen:
        return False
    seen.add(url)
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


def _asset_signals(old: dict, ref_kinds: dict[str, str], *, refs_only: bool,
                   content_verified: bool = False,
                   content_different: bool = False) -> list[dict]:
    """资源清单变化 -> 信号。

    文档站这一路只比引用地址、**不下载资源内容**，所以「资源改名」不能声称
    内容一致（D29 的 0 级要的是逐字节一致），判级交给规则按 1 级处理。
    """
    old_refs = set(old.get("ref_urls") or [])
    if not old_refs:
        return []
    new_refs = set(ref_kinds)
    removed = old_refs - new_refs
    added = new_refs - old_refs
    if not removed and not added:
        return []
    if refs_only:
        target = sorted(added)[0]
        return [{"kind": "asset_url", "asset": target, "action": "rename",
                 "ref_kind": ref_kinds.get(target, "other"),
                 "content_verified": content_verified,
                 "detail": "前端资源改名" + _rebuild_note(
                     True, content_verified, content_different)}]
    signals: list[dict] = []
    for url in sorted(added)[:10]:
        signals.append({"kind": "asset_url", "asset": url, "action": "add",
                        "detail": "新增前端资源"})
    for url in sorted(removed)[:10]:
        # 文案里不能出现「下线」：AI 终审的提示词把「功能下线」列为 3 级，
        # 写成「下线前端资源」会把它带回 3 级（用户口径见 D43：按 1 级处理、
        # 按 D11 正常推送，不为它单开「不打扰」）。
        signals.append({"kind": "asset_url", "asset": url, "action": "remove",
                        "detail": "前端资源不再被页面引用"})
    return signals


# ---------------------------------------------------------------- 公告接口

def _kb(size: int) -> str:
    if size <= 0:
        return "未知大小"
    if size < 1024:
        return str(size) + " B"
    if size < 1024 * 1024:
        return str(round(size / 1024, 1)) + " KB"
    return str(round(size / 1024 / 1024, 1)) + " MB"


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


def _compare_banner(task: dict, baseline: Baseline) -> tuple[dict | None, bool]:
    """Platform 公告：页面是纯 JS 空壳，公告只能从站点自己的接口拿（D28）。

    返回 (信号或 None, 是否正常比完)。banner 和 notice 分开存基线：
    旧版本的 banner_items 里没有公告，混在一起会在升级首轮误报（H5）。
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
    except fetch.FetchError:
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

    previous_banner = baseline.get("banner_items")
    if isinstance(previous_banner, list):
        # 兼容旧基线：如果之前把公告混进了 banner_items，先剔除，避免升级首轮误报。
        previous_banner = [x for x in previous_banner
                           if not str(x).startswith(("用量页公告|", "充值页公告|"))]
    else:
        previous_banner = None
    previous_notice = baseline.get("notice_items")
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
    if not added and not removed:
        return None, ok
    return ({"kind": "banner",
             "detail": "公告变化：新增 " + str(len(added)) + " 条、下线 " + str(len(removed)) + " 条",
             "added": [x.split("|", 1)[-1] for x in added][:5],
             "removed": [x.split("|", 1)[-1] for x in removed][:5]}, ok)


# ---------------------------------------------------------------- 前端包类

# 超过这个体积的脚本不去提取文案：压缩包大到这个份上，扫描时间会把整轮预算吃掉，
# 而真正的用户文案都在主包（实测 1.6 MB 的主包约 456 条中文文案）。
_MAX_STRING_SCAN_BYTES = 8 * 1024 * 1024


# 基线条目里没有 "visible" 有两类原因：升级前的老记录，或者资源不是脚本
# （script 条目一定会有这个键，哪怕是空列表）。前者在第一次拿到正文时要补上，
# 否则等它真变了才发现「上一版没记过文案、没法比」——那就白白漏掉一次 2 级。
_STRING_CHECKED_KINDS = ("script",)


def _needs_strings(entry: dict, ref: dict) -> bool:
    return ref["kind"] in _STRING_CHECKED_KINDS and "visible" not in entry


def _asset_entry(response: fetch.Response, ref: dict, *, sha: str, size: int) -> dict:
    """资源基线：哈希 + 体积，脚本还要记下它里面的中文文案（D1 / D0-2）。

    只存文案本身（主包实测约 456 条、5 KB），不存整份包体：这样「用户看到什么变了」
    能给出逐字证据，又不必为此另建一个几十 GB 的快照库。
    """
    entry = _entry_from(response, sha=sha, size=size)
    if ref["kind"] in _STRING_CHECKED_KINDS and size <= _MAX_STRING_SCAN_BYTES:
        entry["visible"] = extract.visible_strings(response.text)
    return entry


def _visible_delta(before, after) -> tuple[list[str], list[str]]:
    """前后两版 bundle 的中文文案差。任一侧没记录（None）就不比较，宁可少说。"""
    if before is None or after is None:
        return [], []
    known = set(before)
    current = set(after)
    return ([v for v in after if v not in known],
            [v for v in before if v not in current])


def _compare_asset(task, baseline, outcome, *, data_dir, full, conn, **_kw) -> None:
    """chat / platform：页面外壳 + **前端资源内容** + 站点公告接口。

    这两个站点的页面都是纯 JS 空壳（实测可见正文 0 字），所以这里能证明的范围
    就是：页面外壳、前端资源、以及公告接口。报告不许把它说成「整站没变化」。
    资源内容必须比：文件名不变的 JS 改了内容，只比 URL 会漏（D0-1）。
    """
    page_url = task["url"]
    entry = baseline.get(page_url)
    if not isinstance(entry, dict):
        entry = {}
    try:
        response = fetch.fetch(page_url, allowed_hosts=task["allowed_hosts"],
                               extra_headers=_validators(entry, full))
    except fetch.FetchError as exc:
        outcome.results.append(ObjectResult(key=page_url, status=STATUS_FETCH_FAILED,
                                            detail=str(exc)))
        return
    served_304 = response.status == 304 and bool(entry)
    # 上一轮新出现、但下载失败的前端资源不在基线里；页面 304 时只能靠这份
    # 「待补清单」重试，否则它永远不会被下载，以后怎么变都看不到（D0-1）。
    # 只在 304 时继承：页面返回 200 说明 HTML 已重新解析，不再引用的旧资源
    # 不能一直挂在清单里，否则每轮抓失败、这个来源永久「本轮不算比完」。
    pending_assets: list[dict] = []
    assets_truncated = False
    if served_304:
        for item in entry.get("pending_assets") or ():
            if isinstance(item, str):
                pending_assets.append({"url": item, "kind": "script"})
            elif isinstance(item, dict) and item.get("url"):
                pending_assets.append({"url": str(item["url"]),
                                       "kind": str(item.get("kind") or "script")})
    if served_304:
        # 页面没变 ≠ 资源没变：文件名不变的 JS 改了内容，只比页面会漏（D0-1）。
        # 所以 304 之后仍要按基线里的资源清单逐个做条件请求。
        html = ""
        known = dict(entry.get("assets") or {})
        assets = [{"url": url, "kind": "script"} for url in known]
        for item in pending_assets:
            if item["url"] not in known:
                assets.append(dict(item))
    else:
        html = response.text
        raw_assets = [r for r in extract.references(html, page_url)
                      if r["kind"] in ("script", "style")]
        max_assets = task.get("max_assets")
        if isinstance(max_assets, int):
            # 截断时不能拿「本轮没看到的资源」判移除；0 表示这个任务不解析资源。
            assets_truncated = max_assets <= 0 or len(raw_assets) > max_assets
            assets = raw_assets[:max_assets] if max_assets > 0 else []
        else:
            assets = raw_assets
    previous_assets = dict(entry.get("assets") or {})
    # 「同一个文件换了名字」：按去掉内容哈希的地址找回上一版，
    # 才能真的比内容。只比文件名的话，前端一重建就等于内容不用看了（D29）。
    previous_by_stem = {extract.strip_hash_from_url(url): item
                        for url, item in previous_assets.items()}
    changed_assets: list[dict] = []
    added_assets: list[dict] = []
    rebuilt_assets: list[str] = []
    current_assets: dict[str, dict] = {}
    still_pending: list[dict] = []
    failed = 0

    for ref in assets:
        url = ref["url"]
        old_asset = previous_assets.get(url) or {}
        matched_by_stem = False
        if not old_asset:
            same_file = previous_by_stem.get(extract.strip_hash_from_url(url))
            if isinstance(same_file, dict):
                old_asset = same_file
                matched_by_stem = True
        try:
            asset_response = fetch.fetch_with_retry(
                url, allowed_hosts=task["allowed_hosts"], accept=fetch.ACCEPT_ANY,
                extra_headers=_validators(old_asset, full))
        except fetch.FetchError:
            failed += 1
            if old_asset:
                current_assets[url] = old_asset  # 失败的资源保留旧记录，别顺手把基线抹掉
            else:
                # 新资源第一次就没抓到：记进待补清单，下一轮页面 304 时继续补，
                # 否则基线里没有它，以后它怎么变都不会再被检查（D0-1）。
                still_pending.append({"url": url, "kind": ref["kind"]})
            continue
        if asset_response.status == 304 and old_asset:
            current_assets[url] = old_asset
            continue
        sha = extract.sha256_hex(asset_response.body)
        size = len(asset_response.body)
        if old_asset.get("sha") == sha and not _needs_strings(old_asset, ref):
            # 内容逐字节相同：沿用旧记录（含上一版记下的文案），不必重新提取。
            current_assets[url] = old_asset
            if matched_by_stem:
                rebuilt_assets.append(url)
            continue
        fresh = _asset_entry(asset_response, ref, sha=sha, size=size)
        current_assets[url] = fresh
        if old_asset.get("sha") == sha:
            # 内容其实没变，只是老基线没记过文案，这一轮补上；这不是变化。
            if matched_by_stem:
                rebuilt_assets.append(url)
            continue
        if not old_asset:
            # 页面 200 重新解析、这个文件第一次出现：报「新增前端资源」。
            # 首轮建基线时 entry 为空，不能把现有文件全报成新增（假事件）；
            # 304 轮只可能是在补抓之前失败的新文件，它早就被页面引用了，也不算新增。
            if entry and not served_304:
                added_assets.append({"url": url, "kind": ref["kind"]})
            continue
        if not old_asset.get("sha"):
            continue
        changed_assets.append({
            "url": url, "kind": ref["kind"],
            "before_sha": str(old_asset.get("sha")), "after_sha": sha,
            "before_size": int(old_asset.get("size") or 0), "after_size": size,
            # None = 上一版没记过文案（老基线），这种情况不能拿来做前后对比。
            "before_visible": old_asset.get("visible"),
            "after_visible": fresh.get("visible"),
        })

    # 页面 200 重新解析、资源清单没被 max_assets 截断时，才允许判「移除」；
    # 304 用的是基线清单，本来就没有移除一说。
    removed_assets: list[dict] = []
    if not served_304 and not assets_truncated:
        current_stems = {extract.strip_hash_from_url(url) for url in current_assets}
        for url in previous_assets:
            if url in current_assets:
                continue
            if extract.strip_hash_from_url(url) in current_stems:
                continue  # 只是换哈希改名，不是移除
            removed_assets.append({"url": url, "kind": "script"})

    signals: list[dict] = []
    status = STATUS_UNCHANGED
    for item in added_assets[:10]:
        signals.append({"kind": "asset_url", "asset": item["url"], "action": "add",
                        "ref_kind": item["kind"], "detail": "新增前端资源"})
    for item in removed_assets[:10]:
        # 文案里不能出现「下线」：AI 提示词把「功能下线」列为 3 级，会把它带回 3 级。
        signals.append({"kind": "asset_url", "asset": item["url"], "action": "remove",
                        "detail": "前端资源不再被页面引用"})
    if added_assets or removed_assets:
        status = STATUS_CHANGED

    # 用户可见文案变化一条都不能省；没有可见文案的内容变化最多列 10 条，
    # 其余用一条汇总说明还有多少（第 3 条：基线记住了全部，信号不能只报前 10 个）。
    visible_changes: list[tuple[dict, list[str], list[str]]] = []
    content_changes: list[dict] = []
    for item in changed_assets:
        added, removed = _visible_delta(item["before_visible"], item["after_visible"])
        if added or removed:
            visible_changes.append((item, added, removed))
        else:
            content_changes.append(item)
    for item, added, removed in visible_changes:
        name = item["url"].rsplit("/", 1)[-1]
        # 用户能看到的文案变了：这条必须带逐字前后对照，判级交给规则（2 级）。
        signals.append({"kind": "frontend_visible", "asset": item["url"],
                        "detail": name + " 用户可见文案变化：新增 " + str(len(added))
                                  + " 条、移除 " + str(len(removed)) + " 条",
                        "added": added[:5], "removed": removed[:5],
                        "before_sha": item["before_sha"], "after_sha": item["after_sha"]})
    for item in content_changes[:10]:
        name = item["url"].rsplit("/", 1)[-1]
        # 内容变了但没提取到用户可见文案：给体积/哈希前后作证据，
        # 不许只写「内容变化」四个字（D0-2）。
        signals.append({"kind": "asset_content", "asset": item["url"],
                        "detail": name + " 内容变化（" + item["kind"] + "，"
                                  + _kb(item["before_size"]) + " → " + _kb(item["after_size"]) + "）",
                        "before_sha": item["before_sha"], "after_sha": item["after_sha"],
                        "before_size": item["before_size"], "after_size": item["after_size"]})
    hidden = len(content_changes) - 10
    if hidden > 0:
        signals.append({"kind": "asset_content", "asset": "",
                        "detail": "另有 " + str(hidden) + " 个前端文件内容变化（未逐条列出）"})
    if changed_assets:
        status = STATUS_CHANGED
    page_html_sha = (entry.get("html_sha") or "") if served_304 else extract.sha256_hex(response.body)
    if entry.get("html_sha") and entry["html_sha"] != page_html_sha and not changed_assets:
        status = STATUS_CHANGED
        # D29：只有「资源内容逐字节相同 + 只是带哈希的文件名换了」才算纯重建。
        # 原来只看文件名变化就判重建，真实的内容改动会被当成噪音压到 0 级。
        # 新增 / 移除文件都不算纯重建，否则新文件会被 0 级噪音吞掉（第 7 条）。
        names_changed = set(previous_assets) != set(current_assets)
        refs_only = (bool(rebuilt_assets) and names_changed and not failed
                     and not added_assets and not removed_assets
                     and not assets_truncated)
        signals.append({"kind": "page_html", "page": page_url, "refs_only": refs_only,
                        # refs_only 在这里是「资源内容逐个 sha 对上」证明出来的，可以判 0。
                        "content_verified": refs_only, "html_sha": page_html_sha,
                        "detail": "页面外壳变化" + ("（前端纯重建，资源内容一致）" if refs_only
                                                  else "（资源内容也变了或没抓到，不能当重建）")})
    banner_signal, banner_ok = _compare_banner(task, baseline)
    if banner_signal:
        signals.append(banner_signal)
        status = STATUS_CHANGED
    new_entry = _entry_from(response, html_sha=page_html_sha, assets=current_assets)
    if served_304:
        for key in ("etag", "last_modified"):
            if not new_entry.get(key):
                new_entry[key] = entry.get(key, "")
    pending_map = {item["url"]: item["kind"] for item in pending_assets}
    pending_map.update({item["url"]: item["kind"] for item in still_pending})
    new_pending = [{"url": url, "kind": pending_map[url]}
                   for url in sorted(pending_map) if url not in current_assets]
    if new_pending:
        new_entry["pending_assets"] = new_pending
    baseline.put(page_url, new_entry)
    # 失败只能说明「这一项没比成」，不能吞掉已经比出来的变化（D0-1 优先）。
    outcome.results.append(ObjectResult(key=page_url, status=status, signals=signals))
    if failed:
        outcome.results.append(ObjectResult(
            key=page_url + "#assets", status=STATUS_FETCH_FAILED,
            detail=str(failed) + " 个前端资源没抓到，本轮不算比完"))
    if not banner_ok:
        outcome.results.append(ObjectResult(
            key=page_url + "#banner", status=STATUS_FETCH_FAILED,
            detail="公告接口没抓到，不能判「公告没变化」"))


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


def _npm_full_check(task: dict, baseline: Baseline, outcome: Outcome) -> list[dict]:
    """npm 全量元数据：只用来发现「老版本被重新发布 / 被撤下」这类事。"""
    full_url = task.get("full_url")
    if not full_url or not _due_for_full(task, baseline):
        return []
    try:
        meta = fetch.fetch_json(full_url, allowed_hosts=task["allowed_hosts"])
    except fetch.FetchError as exc:
        outcome.results.append(ObjectResult(key="npm#full", status=STATUS_FETCH_FAILED,
                                            detail=str(exc)))
        return []
    times = meta.get("time") if isinstance(meta, dict) else None
    if not isinstance(times, dict) or not times:
        outcome.results.append(ObjectResult(
            key="npm#full", status=STATUS_PARSE_FAILED,
            detail="npm 全量元数据里没有发布时间表，拒绝判「没变化」"))
        return []
    snapshot = {str(key): str(value) for key, value in times.items()}
    previous = dict(baseline.get("npm_times") or {})
    baseline.put("npm_times", snapshot)
    baseline.meta["full_at"] = now_iso()
    moved = sorted(key for key, value in snapshot.items()
                   if previous.get(key) not in (None, value))
    if not moved:
        return []
    return [{"kind": "release",
             "detail": "npm 已发布版本被改动：" + "、".join(moved[:5])}]


def _compare_npm(task, baseline, outcome, **_kw) -> None:
    """npm 的两档：dist-tags 每轮，全量元数据按 full_interval_seconds。"""
    data = fetch.fetch_json(task["url"], allowed_hosts=task["allowed_hosts"])
    current = {str(tag): str(value) for tag, value in (data or {}).items()}
    previous = dict(baseline.get("npm_tags") or {})
    baseline.put("npm_tags", current)
    if not previous:
        # 首次运行只建基线：否则一切换上来就会把现有版本全报一遍假事件。
        outcome.results.append(ObjectResult(key="npm", status=STATUS_UNCHANGED,
                                            detail="建立 npm 基线"))
        return
    signals = []
    for tag, version in current.items():
        if previous.get(tag) != version:
            signals.append({"kind": "release", "detail": "npm " + tag + " → " + version})
    signals.extend(_npm_full_check(task, baseline, outcome))
    outcome.results.append(ObjectResult(
        key="npm", status=STATUS_CHANGED if signals else STATUS_UNCHANGED, signals=signals))


def _compare_release(task, baseline, outcome, **_kw) -> None:
    """GitHub release 列表。只报「出现了新 tag」，不报数量以外的细节（D33）。"""
    releases = fetch.fetch_json(task["url"], allowed_hosts=task["allowed_hosts"], expect=list)
    if not releases:
        # 空列表不等于「全部下架」：一次接口抖动就能把 40 多个版本全报成下线（假 3 级）。
        outcome.results.append(ObjectResult(
            key="releases", status=STATUS_PARSE_FAILED,
            detail="发版列表返回空，拒绝判「版本全部下线」"))
        return
    tags = [str(item.get("tag_name") or "") for item in releases if item.get("tag_name")]
    previous = list(baseline.get("tags") or [])
    baseline.put("tags", tags)
    if not previous:
        # 首次运行只建基线：切换当天不能把 44 个历史版本全报一遍。
        outcome.results.append(ObjectResult(key="releases", status=STATUS_UNCHANGED,
                                            detail="建立发版基线（" + str(len(tags)) + " 个版本）"))
        return
    new_tags = [tag for tag in tags if tag not in previous]
    signals = [{"kind": "release", "detail": "新版本 " + tag} for tag in new_tags[:20]]
    outcome.results.append(ObjectResult(
        key="releases", status=STATUS_CHANGED if new_tags else STATUS_UNCHANGED, signals=signals))


_COMMIT_RELEASE_RE = re.compile(r"^release\(dsh\)", re.I)


def _compare_commits(task, baseline, outcome, **_kw) -> None:
    commits = fetch.fetch_json(task["url"], allowed_hosts=task["allowed_hosts"], expect=list)
    if not commits:
        outcome.results.append(ObjectResult(key="commits", status=STATUS_PARSE_FAILED,
                                            detail="提交列表为空，拒绝建立空基线"))
        return
    newest = str(commits[0].get("sha") or "")
    previous = str(baseline.get("newest") or "")
    signals: list[dict] = []
    status = STATUS_UNCHANGED
    if not previous:
        baseline.put("newest", newest)
        outcome.notes.append("首次运行：提交只建基线，不报变化")
    elif newest != previous:
        # D33：初版只报「有提交更新」，不报具体数量。
        is_release = any(_COMMIT_RELEASE_RE.match(str(c.get("commit", {}).get("message") or ""))
                         for c in commits[:10])
        signals.append({"kind": "commits_release" if is_release else "commits",
                        "sha": newest, "previous_sha": previous,
                        "detail": "DSH 仓库有新的提交" + ("（含发版提交）" if is_release else "")})
        baseline.put("newest", newest)
        status = STATUS_CHANGED
    outcome.results.append(ObjectResult(key="commits", status=status, signals=signals))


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


def _compare_desktop(task, baseline, outcome, **_kw) -> None:
    signals: list[dict] = []
    emitted: dict[str, str] = {}
    for platform, channel, url in task.get("feeds") or ():
        key = platform + "/" + channel
        try:
            response = fetch.fetch_with_retry(url, allowed_hosts=task["allowed_hosts"],
                                              accept=fetch.ACCEPT_ANY)
        except fetch.FetchError as exc:
            outcome.results.append(ObjectResult(key=key, status=STATUS_FETCH_FAILED,
                                                detail=str(exc)))
            continue
        fields = _parse_feed(response.text)
        version = (fields.get("version") or "").strip()
        download = (fields.get("url") or "").strip()
        if not version:
            outcome.results.append(ObjectResult(
                key=key, status=STATUS_PARSE_FAILED,
                detail="清单里没有 version，拒绝判「没变化」"))
            continue
        problem = ""
        if download:
            if (urlsplit(download).hostname or "").lower() not in task["allowed_hosts"]:
                problem = "下载链接域名不在白名单，已丢弃"
                download = ""
        else:
            problem = "清单里没有下载链接"
        previous = str(baseline.get(key) or "")
        status = STATUS_UNCHANGED
        if previous and version != previous:
            if not download:
                # 版本变了却给不出官方下载链接：这条推送出去也是废的（D32）。
                # **不能把新版本号写进基线**：写进去下一轮版本号就等于基线，
                # 链接补上后会被判成「没有新版本」，这次发版永久漏报。
                outcome.results.append(ObjectResult(
                    key=key, status=STATUS_PARSE_FAILED,
                    detail="版本变了但拿不到官方下载链接：" + problem))
                continue
            dedupe = platform + "@" + version
            if emitted.get(dedupe):
                # nightly / stable 指向同一个包是常态（实测两边内容完全相同），
                # 同一个版本只报一条（D31 同理）。
                outcome.notes.append(key + " 与 " + emitted[dedupe] + " 是同一版本，已合并")
            else:
                emitted[dedupe] = key
                status = STATUS_CHANGED
                signals.append({"kind": "desktop_release",
                                "detail": key + " 版本 " + previous + " → " + version,
                                "download_url": download, "platform": platform,
                                "version": version})
        baseline.put(key, version)
        outcome.results.append(ObjectResult(key=key, status=status, detail=problem))
    outcome.results.append(ObjectResult(key="summary",
                                        status=STATUS_CHANGED if signals else STATUS_UNCHANGED,
                                        signals=signals))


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
        return match.group(1) if match else ""
    cleaned = re.sub(r'content="[\d.]+-external"', "", text or "")
    for candidate in _APP_VERSION_PATTERNS:
        match = candidate.search(cleaned)
        if match:
            return match.group(1)
    return ""


# 每个平台最多记住最近多少个已报版本：只用于「同版本不重复报」，不参与判级。
_MAX_REPORTED_VERSIONS = 20


def _compare_app(task, baseline, outcome, *, full, **_kw) -> None:
    signals: list[dict] = []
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
    for channel in task.get("channels") or ():
        key = channel["platform"] + "/" + channel["channel"]
        method = channel.get("method", "GET")
        try:
            if method == "HEAD":
                response = fetch.head_with_retry(channel["url"], allowed_hosts=task["allowed_hosts"])
                current = json.dumps(response.validators(), sort_keys=True)
                version = ""
            else:
                response = fetch.fetch_with_retry(channel["url"], allowed_hosts=task["allowed_hosts"])
                # 商店页面里有推荐位、评论等会自己变的内容，整页哈希会天天假报变化。
                # 只比「版本号」；抽不出来就按解析失败处理（D17），不许伪装成没变化。
                version = extract_app_version(response.text,
                                              str(channel.get("version_pattern") or ""))
                current = version
        except fetch.FetchError as exc:
            outcome.results.append(ObjectResult(key=key, status=STATUS_FETCH_FAILED,
                                                detail=str(exc)))
            continue
        if not current:
            outcome.results.append(ObjectResult(
                key=key, status=STATUS_PARSE_FAILED,
                detail="抓到了但没抽出"+("版本号" if method == "GET" else "校验头")))
            continue
        previous = str(baseline.get(key) or "")
        if not previous:
            baseline.put(key, current)
            outcome.results.append(ObjectResult(key=key, status=STATUS_UNCHANGED,
                                                detail="首次运行建基线"))
            continue
        if current == previous:
            outcome.results.append(ObjectResult(key=key, status=STATUS_UNCHANGED))
            continue
        baseline.put(key, current)
        if not channel.get("gives_version"):
            outcome.results.append(ObjectResult(key=key, status=STATUS_UNCHANGED,
                                                detail="安装包变化（仅时间参考）"))
            continue
        platform = channel["platform"]
        seen_versions = reported.get(platform) or []
        if current in seen_versions:
            outcome.notes.append(key + " 的 " + current + " 已经报过（同平台同版本只出一条）")
            outcome.results.append(ObjectResult(key=key, status=STATUS_UNCHANGED,
                                                detail="同一版本已上报过，不重复出事件"))
            continue
        reported[platform] = (seen_versions + [current])[-_MAX_REPORTED_VERSIONS:]
        baseline.put("reported", reported)
        signals.append({"kind": "app_version",
                        "detail": channel["platform"] + " " + channel["channel"] + " "
                                  + (("→ " + version) if version else "商店页面已更新"),
                        "platform": channel["platform"], "version": current})
        outcome.results.append(ObjectResult(key=key, status=STATUS_CHANGED))
    outcome.results.append(ObjectResult(key="summary",
                                        status=STATUS_CHANGED if signals else STATUS_UNCHANGED,
                                        signals=signals))


# ---------------------------------------------------------------- 指纹来源

def _missing_key(task) -> bool:
    return not api.api_key((task.get("api") or {}).get("key_env"))


def _unconfigured(task, outcome, key: str) -> bool:
    """没配 key 的处理：记「未启用」，既不算比过，也不算该比的没比成（D28）。"""
    if not _missing_key(task):
        return False
    outcome.results.append(ObjectResult(
        key=key, status=STATUS_DISABLED,
        detail="未配置 API key：这项检查没启用（会显示成未启用，不会显示成正常）"))
    return True


def _compare_catalog(task, baseline, outcome, **_kw) -> None:
    if _unconfigured(task, outcome, "catalog"):
        return
    data = api.request(task["api"]["path"])
    models = [str(item.get("id") or "") for item in (data.get("data") or []) if item.get("id")]
    if not models:
        # 空列表不是「模型全下线」：一次接口抖动就能造出一条假 3 级。
        outcome.results.append(ObjectResult(
            key="catalog", status=STATUS_PARSE_FAILED,
            detail="模型目录返回空列表，拒绝判「全部下线」"))
        return
    previous = list(baseline.get("models") or [])
    added = [m for m in models if m not in previous]
    removed = [m for m in previous if m not in models]
    signals: list[dict] = []
    if added or removed:
        signals.append({"kind": "catalog_change",
                        "detail": "模型目录变化：新增 " + str(added) + "，下线 " + str(removed)})
    baseline.put("models", models)
    # 站点模型目录面板要显示「首次记录」：第一次在目录里看到时记下时间。
    # 只在新模型出现时改 meta，稳态不会每轮重写基线。
    first_seen = dict(baseline.meta.get("first_seen") or {})
    stamp = now_iso()
    for model in models:
        first_seen.setdefault(model, stamp)
    baseline.meta["first_seen"] = {model: first_seen[model] for model in models}
    outcome.results.append(ObjectResult(
        key="catalog", status=STATUS_CHANGED if (added or removed) else STATUS_UNCHANGED,
        signals=signals))


def _compare_fingerprint(task, baseline, outcome, **_kw) -> None:
    if _unconfigured(task, outcome, "fp"):
        return
    settings = task.get("api") or {}
    # 基线里的模型集合只增不减：探不到某个模型不代表它下线（下线是 catalog 的活），
    # 但把它从集合里删掉，就再也不会去探它了——永久漏监控。
    models = list(baseline.get("models") or config.FINGERPRINT_SEED_MODELS)
    limit = int(settings.get("max_models") or config.MAX_PROBE_MODELS)
    requests_left = int(settings.get("max_paid_requests_per_round")
                        or config.MAX_PAID_REQUESTS_PER_ROUND)
    probes: dict[str, str] = {}
    for model in models[:limit]:
        if requests_left <= 0:
            break
        for path in (settings.get("path"), settings.get("fallback_path")):
            if not path or requests_left <= 0:
                continue
            requests_left -= 1
            try:
                data = api.request(path, method="POST",
                                   payload={"model": model, "stream": False, "max_tokens": 1,
                                            "messages": [{"role": "user", "content": "hi"}]})
            except api.ApiError:
                continue
            fingerprint = str(data.get("system_fingerprint") or "")
            if fingerprint:
                probes[model] = fingerprint
                break
    previous = dict(baseline.get("probes") or {})
    signals: list[dict] = []
    for model, fingerprint in probes.items():
        old = previous.get(model)
        if old and old != fingerprint:
            signals.append({"kind": "fingerprint_change",
                            "detail": model + " 指纹 " + old[:12] + "… → " + fingerprint[:12] + "…",
                            "before": old, "after": fingerprint})
    if not probes:
        # 一次都没探到 ≠ 没变化：这是最该报警的时候（D8 不许假绿、D24 不许说没变化）。
        outcome.results.append(ObjectResult(
            key="fp", status=STATUS_FETCH_FAILED,
            detail="本轮一次指纹都没探到，不能判「没变化」"))
        return
    expected = min(limit, len(models))
    if len(probes) < expected:
        outcome.results.append(ObjectResult(
            key="fp#partial", status=STATUS_FETCH_FAILED,
            detail="只探到 " + str(len(probes)) + "/" + str(expected) + " 个模型的指纹"))
    # 基线只增不减：某轮某个模型没探到（请求失败 / 被限流）不能把它的旧指纹一起丢掉，
    # 否则下一轮探到新指纹时没有旧值可比，后端悄悄换模型也发现不了（D0-1）。
    merged_probes = dict(previous)
    merged_probes.update(probes)
    baseline.put("probes", merged_probes)
    baseline.put("models", sorted({*models, *probes}))
    outcome.results.append(ObjectResult(
        key="fp", status=STATUS_CHANGED if signals else STATUS_UNCHANGED, signals=signals))


def _compare_balance(task, baseline, outcome, **_kw) -> None:
    if _unconfigured(task, outcome, "balance"):
        return
    data = api.request(task["api"]["path"])
    total = ""
    for item in data.get("balance_infos") or []:
        if str(item.get("currency")) == "CNY":
            total = str(item.get("total_balance") or "")
    # 只采样、不比较：余额是健康指标，不是要播报的「变化」，所以永远记 unchanged。
    baseline.put("total", total)
    outcome.results.append(ObjectResult(key="balance", status=STATUS_UNCHANGED))


# 价格页的写法很杂：deepseek-chat、DeepSeek-V4.1-Flash、DeepSeek V5、DeepSeek-V3.2-Exp。
# 只认 deepseek-<已知词> 的话，「DeepSeek V5」这种新版本根本报不出来。
_MODEL_VERSION_RE = re.compile(
    r"deepseek[-_\s]*(?:v\d+(?:\.\d+)*|chat|reasoner|coder)"
    r"(?:[-_\s]*(?:v?\d+(?:\.\d+)*|flash|pro|lite|exp|beta|preview))*", re.I)


def _compare_model_versions(task, baseline, outcome, **_kw) -> None:
    try:
        response = fetch.fetch_with_retry(task["url"], allowed_hosts=task["allowed_hosts"])
    except fetch.FetchError as exc:
        outcome.results.append(ObjectResult(key="versions", status=STATUS_FETCH_FAILED,
                                            detail=str(exc)))
        return
    text = extract.page_text(response.text)
    found = sorted({m.group(0).strip() for m in _MODEL_VERSION_RE.finditer(text)})
    if not found:
        # 抽不到版本号不等于「版本全下架」：多半是页面结构改了，必须标解析失败。
        outcome.results.append(ObjectResult(
            key="versions", status=STATUS_PARSE_FAILED,
            detail="价格页没抽到任何模型版本，拒绝判「没变化」"))
        return
    previous = list(baseline.get("versions") or [])
    added = sorted(set(found) - set(previous))
    removed = sorted(set(previous) - set(found))
    signals: list[dict] = []
    if added:
        signals.append({"kind": "model_version_change",
                        "detail": "价格页出现新版本：" + "、".join(added[:5])})
    if removed:
        # 只算新增会漏掉「模型被下架 / 改名」——那同样是用户要知道的变化。
        signals.append({"kind": "model_version_change",
                        "detail": "价格页不再出现：" + "、".join(removed[:5])})
    baseline.put("versions", found)
    outcome.results.append(ObjectResult(
        key="versions", status=STATUS_CHANGED if signals else STATUS_UNCHANGED,
        signals=signals))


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
    "model_versions": _compare_model_versions,
}
