"""判读材料：把证据版本目录解析成 agent 工作区要的「旧文件 / 新文件」对。

2026-12-10 判读改走 agent（index.md + q.py）之后，材料层要的是原文，不再是压好的
signals。原件本来就按版本存在证据目录里（D39 的 evidence_refs），这里只负责把它们
取出来配对，不复制、不改写、不截断。

两版从哪来：

- 旧版 = 事件登记的 evidence_refs["base_version"]。必须在建事件那一刻记下来：判读已经
  拆成独立服务，等它跑到的时候本轮早已转正，latest.json 指向的已经是新版本，现场再
  去取就取不到旧版了。
- 新版 = 本轮目录，可能在 <round>/files、pending/<round>/files 或 candidate-<round>/files。

配对规则（和 tools/replay_judge.py 同口径）：

- 同路径同时存在 → 一对一；
- 只有新版有 → 新增；
- 只有旧版有 → 默认当「本轮没抓」而不是删除：轻量轮只抓本轮真的变化的文件，旧快照里
  其余文件本来就不在本次抓取范围内。真正的删除由调用方从 changes_json 里点名传进来
  （dropped），只认「不再被页面引用」这类明确信号。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import compare, config, evidence, extract, fetch

logger = logging.getLogger(__name__)

# 判读材料必须覆盖**所有变化的文件**。文本原件原样交给模型；图片 / 字体 / 图标
# 这类二进制由 judge_agent.build_workspace 落成「类型 + 新增/删除/改名 + 大小 +
# sha256」的一行事实，既不整段丢掉，也不把字节解码成 U+FFFD 乱码。
# 2026-12-11：这里原来按 TEXT_SUFFIXES 过滤，二进制变化在进入工作区之前就被丢掉，
# 模型永远看不到——违反「agent 要看到所有变化文件」的口径（回放报告 K7）。
_FILES_DIRNAME = "files"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


@dataclass
class MaterialBundle:
    """一次材料构建的结果；未配对原文与配对 diff 分开保存，避免被当成删除。"""

    pairs: list[tuple]
    unpaired_old: dict[str, bytes]
    unpaired_new: dict[str, bytes]
    notes: list[str]
    full_versions: bool = False
    missing_files: tuple[str, ...] = ()
    missing_old: tuple[str, ...] = ()
    signal_only: bool = False

    def __iter__(self):
        return iter(self.pairs)

    def __bool__(self) -> bool:
        return bool(self.pairs or self.unpaired_old or self.unpaired_new or self.signal_only)

    @property
    def old_files(self) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for old_rel, _new_rel, old_bytes, _new_bytes in self.pairs:
            if old_rel and old_rel != "manifest.json" and old_bytes is not None:
                out[old_rel] = old_bytes
        out.update(self.unpaired_old)
        return out

    @property
    def new_files(self) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for _old_rel, new_rel, _old_bytes, new_bytes in self.pairs:
            if new_rel and new_rel != "manifest.json" and new_bytes is not None:
                out[new_rel] = new_bytes
        out.update(self.unpaired_new)
        return out


def _location(source: str, name: str) -> tuple[str, Path | None]:
    """只在这里决定完整、增量和候选目录的读取优先级。"""
    if source and name:
        sd = evidence.source_dir(source)
        for kind, parent in (("version", sd / name), ("pending", sd / "pending" / name),
                             ("candidate", sd / ("candidate-" + name))):
            root = parent / _FILES_DIRNAME
            if root.is_dir():
                return kind, root
    return "", None


def files_root(source: str, name: str) -> Path | None:
    return _location(source, name)[1]


def is_complete_version(source: str, name: str) -> bool:
    kind, root = _location(source, name)
    return kind == "version" and root is not None and (root.parent / "manifest.json").is_file()


def _valid_sha256(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if _SHA256_RE.fullmatch(text) else ""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


def verify_old_asset_bytes(body: bytes, expected_sha: str) -> bool:
    digest = _valid_sha256(expected_sha)
    return bool(digest) and _sha256_hex(body) == digest


def _put_trusted_hash(out: dict[str, str], rel: str, value: object,
                      conflicts: set[str] | None = None) -> None:
    digest = _valid_sha256(value)
    if not rel or not digest:
        return
    if conflicts is not None and rel in conflicts:
        return
    existing = out.get(rel)
    if existing and existing != digest:
        out[rel] = ""
        if conflicts is not None:
            conflicts.add(rel)
    elif not existing:
        out[rel] = digest


def _same_asset_url(first: str, second: str) -> bool:
    """同一主机 + 路径 + 查询串视为同一当前资源；宁可少补，不拿当前内容当历史。"""
    a = str(first or "").strip()
    b = str(second or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        ua, ub = urlsplit(a), urlsplit(b)
    except ValueError:
        return False
    if (ua.hostname or "").lower() != (ub.hostname or "").lower():
        return False
    return ua.path == ub.path and ua.query == ub.query


def _url_origin(url: str) -> tuple[str, str, str]:
    try:
        parts = urlsplit(str(url or "").strip())
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return "", "", ""
    if not scheme or not host:
        return "", "", ""
    if port is None:
        port = 80 if scheme == "http" else 443 if scheme == "https" else None
    return scheme, host, "" if port is None else str(port)


def _url_directory(url: str) -> str:
    try:
        path = urlsplit(str(url or "").strip()).path
    except ValueError:
        return ""
    return path.rsplit("/", 1)[0].lower()


def _normalize_asset_kind(value: object) -> str:
    kind = str(value or "").strip().lower()
    return {"script": "js", "style": "css", "img": "image"}.get(kind, kind)


def _asset_kind(item: dict) -> str:
    return _normalize_asset_kind(item.get("kind"))


def _asset_pair_mismatch(item: dict) -> str:
    old_url = str(item.get("old_url") or "")
    new_url = str(item.get("new_url") or "")
    old_origin, new_origin = _url_origin(old_url), _url_origin(new_url)
    if (not old_origin[0] or old_origin != new_origin
            or _url_directory(old_url) != _url_directory(new_url)):
        return "与新版不同源或不同目录，不配对"
    old_role = str(item.get("old_role") or "").strip().lower()
    new_role = str(item.get("new_role") or "").strip().lower()
    if old_role and new_role and old_role != new_role:
        return "与新版角色不同，不配对"
    old_kind = _normalize_asset_kind(item.get("old_kind"))
    new_kind = _normalize_asset_kind(item.get("new_kind"))
    if old_kind and new_kind and old_kind != new_kind:
        return "与新版类型不同，不配对"
    return ""


def _infer_tasks(*file_maps: dict[str, bytes]) -> list[str]:
    tasks: set[str] = set()
    for files in file_maps:
        for rel in files:
            if "/assets/" in rel:
                tasks.add(rel.split("/assets/", 1)[0])
            elif (rel.endswith("/manifest.json") or "/pages/" in rel
                  or rel.endswith("/page.html")):
                tasks.add(rel.split("/", 1)[0])
    return sorted(item for item in tasks if item)


def collect(source: str, name: str, *, task: str = "") -> dict[str, bytes]:
    """把一版里的全部文件读成 {相对路径: 字节}。目录不存在时返回空字典。

    不按后缀过滤：二进制在 build_workspace 里会转成一行事实，绝不能在这里静默丢掉。
    task 给了就只读这个任务目录：同轮多个任务共用 files/ 时，别把别的任务整份读进来。
    """
    root = files_root(source, name)
    if root is None:
        return {}
    prefix = task + "/" if task else ""
    return {rel: path.read_bytes() for path in evidence.iter_files(root)
            if (rel := path.relative_to(root).as_posix()).startswith(prefix)}


def collect_view(source: str, base_version: str, *,
                 before_round: str = "", task: str = "",
                 recent_out: set[str] | None = None) -> dict[str, bytes]:
    """「上一轮结束时」的完整文件视图：最近完整版本 + 之后 pending 轮次按序叠加。

    轻量轮只把变化的文件写进 pending/<轮次>/，latest 仍是每天全量轮的完整版本。
    如果判读旧版直接取 latest，就会把 latest 之后所有轻量轮已经报过的变化再算一遍
    （2026-12-10 线上重复事件的根因）。这里把 base 之后、当前轮之前的 pending
    文件依次覆盖到视图上，得到真正的「上一轮结束时」内容；被改名替换的旧文件不删，
    交给 pair() 的「同目录同后缀、大小最接近」规则配成改名，diff 只留本轮增量。

    recent_out 非空时收集「来自中间 pending 轮次」的路径：这些文件是上一轮刚出现 /
    变化过的，只有它们才允许在没有 dropped 名单时按大小猜改名（见 pair()）。
    """
    files = collect(source, base_version, task=task)
    for name in evidence.pending_rounds(source, after=base_version, before=before_round):
        chunk = collect(source, name, task=task)
        files.update(chunk)
        if recent_out is not None:
            recent_out.update(chunk)
    return files


_RENAME_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".css"})


def pair(old: dict[str, bytes], new: dict[str, bytes],
         dropped: list[str] | None = None,
         renamed: dict[str, str] | None = None,
         recent_old: set[str] | None = None, *,
         allow_heuristics: bool = True,
         missing_old: set[str] | None = None,
         exact_renamed: dict[str, str] | None = None) -> list[tuple]:
    """配对成 (旧路径, 新路径, 旧字节, 新字节)；没有的一侧给 None。

    dropped 是调用方点名的「本轮确认删除」的相对路径：它先和同目录同后缀的新文件尝试
    配成改名，配不上才算纯删除——这样分块文件换编号不会被写成「新增一个 + 删除一个」
    两条互不相关的变化。

    renamed 是变化事实里明确写出的「旧地址 → 新地址」映射，优先级最高；
    recent_old 是上一轮 pending 里出现过的旧路径（见 collect_view），只有这些
    未被本轮重抓的旧文件才允许在没有 dropped / renamed 时按大小猜改名。
    """
    dropped_names = dict.fromkeys(str(item) for item in (dropped or ()) if str(item))
    renamed = {str(k): str(v) for k, v in (renamed or {}).items() if str(k) and str(v)}
    recent_old = {str(item) for item in (recent_old or set())}
    pairs: list[tuple] = []
    used_old: set[str] = set()
    # 同路径旧件缺失时禁止被任何改名配对消费；原文由未配对区呈现。
    used_new: set[str] = set(missing_old or ())

    # 当前采集明确说是 B → A 时，历史快照里同址的旧 A 可能早已退役。
    # 只让明示关系抢在同址配对前；找不到 B 就展示 A 未配对，不能回退旧 A。
    for old_rel, new_rel in sorted((exact_renamed or {}).items()):
        if new_rel not in new or new_rel in used_new or old_rel in used_old:
            continue
        used_new.add(new_rel)
        if old_rel in old:
            pairs.append((old_rel, new_rel, old[old_rel], new[new_rel]))
            used_old.add(old_rel)

    skip_same = dropped_names.keys() | renamed.keys() | (exact_renamed or {}).keys()
    new_names = sorted(new)
    for rel in new_names:
        if rel in skip_same:
            continue
        if rel in old and rel not in used_old and rel not in used_new:
            pairs.append((rel, rel, old[rel], new[rel]))
            used_old.add(rel)
            used_new.add(rel)

    # 变化事实明确给出的改名：旧/新两侧都在本轮材料里就直接配，不再猜。
    for old_rel in sorted(renamed):
        new_rel = renamed[old_rel]
        if (old_rel in old and new_rel in new
                and old_rel not in used_old and new_rel not in used_new):
            pairs.append((old_rel, new_rel, old[old_rel], new[new_rel]))
            used_old.add(old_rel)
            used_new.add(new_rel)

    # 仅在确实要猜改名时建索引；显式配对、同名文件和完整版本不多做一次扫描。
    sources = {"old": (old, used_old), "new": (new, used_new)}
    indexes: dict[str, dict[tuple[Path, str], list[str]]] = {}

    def closest(side: str, rel: str, body: bytes, *, allow_size_only: bool) -> str | None:
        files, used = sources[side]
        if side not in indexes:
            groups: dict[tuple[Path, str], list[str]] = {}
            for name in files:
                if name not in used:
                    path = Path(name)
                    groups.setdefault((path.parent, path.suffix), []).append(name)
            indexes[side] = groups
        target = Path(rel)
        # 已消费的名字不得复用；未点名删除时只认上一轮变化过的旧件或完全相同的字节。
        choices = (name for name in indexes[side].get((target.parent, target.suffix), ())
                   if name not in used
                   and (allow_size_only or name in recent_old or files[name] == body))
        return min(choices, key=lambda name: (abs(len(files[name]) - len(body)), name),
                   default=None)

    for rel in dropped_names:
        if rel not in old or rel in used_old:
            continue
        other = closest("new", rel, old[rel], allow_size_only=True) if allow_heuristics else None
        pairs.append((rel, other, old[rel], new[other] if other is not None else None))
        used_old.add(rel)
        if other is not None:
            used_new.add(other)

    for rel in new_names:
        if rel in used_new:
            continue
        # 图片/字体/JSON 等未点名删除的资源，不按大小猜改名。
        other = None
        removed = rel in dropped_names
        if allow_heuristics and (removed or Path(rel).suffix.lower() in _RENAME_SUFFIXES):
            other = closest("old", rel, new[rel], allow_size_only=removed)
        pairs.append((other, rel, old[other] if other is not None else None, new[rel]))
        if other is not None:
            used_old.add(other)

    return pairs


def _removed_asset_urls(changes: list | None, signals: list | None = None) -> list[str]:
    """从机器信号（优先）或展示变化清单里取「确认不再被引用」的资源 URL。"""
    urls: list[str] = []
    for signal in signals or ():
        if not isinstance(signal, dict):
            continue
        if str(signal.get("kind") or "") != "file_change":
            continue
        if str(signal.get("action") or "") != "remove":
            continue
        url = str(signal.get("asset") or "").strip()
        if url and url not in urls:
            urls.append(url)
    for change in changes or ():
        if not isinstance(change, dict):
            continue
        bullets = " ".join(str(item) for item in (change.get("bullets") or []))
        if "不再被页面引用" not in bullets:
            continue
        # 旧事件 / 旧信号可能只有 page 或 asset_urls，保留兜底。
        candidates = change.get("asset_urls")
        if isinstance(candidates, list):
            for url in candidates:
                text = str(url)
                if text and text not in urls:
                    urls.append(text)
        page = str(change.get("page") or "").strip()
        if page and page not in urls and not candidates:
            urls.append(page)
    return urls


def renamed_from_changes(changes: list, task: str,
                         signals: list | None = None) -> dict[str, str]:
    """从变化事实里取「旧地址 → 新地址」的改名映射（相对证据路径）。

    compare 的 rename / change 事实把旧文件名放在 path / renamed 的「旧 → 新」里，
    asset 是新的完整 URL。用同一目录拼回旧 URL，再走 rel_from_url 换成证据路径；
    拿不准的一律跳过（宁可不配，不硬猜）。
    """
    out: dict[str, str] = {}
    for signal in signals or ():
        if not isinstance(signal, dict):
            continue
        if str(signal.get("kind") or "") != "file_change":
            continue
        action = str(signal.get("action") or "")
        if action not in ("rename", "change"):
            continue
        structured = signal.get("renamed_urls")
        if isinstance(structured, list):
            for item in structured:
                if not isinstance(item, dict):
                    continue
                before, after = str(item.get("before") or ""), str(item.get("after") or "")
                if (not before or not after or before == after
                        or _asset_pair_mismatch({"old_url": before, "new_url": after})):
                    continue
                old_rel, new_rel = rel_from_url(before, task), rel_from_url(after, task)
                if old_rel and new_rel and old_rel != new_rel:
                    out.setdefault(old_rel, new_rel)
            continue
        new_url = str(signal.get("asset") or "").strip()
        if not new_url:
            continue
        displays: list[str] = []
        if action == "rename" and isinstance(signal.get("renamed"), list):
            displays = [str(item) for item in signal["renamed"]]
        else:
            displays = [str(signal.get("path") or "")]
        base = new_url.rsplit("/", 1)[0] + "/"
        for display in displays:
            if "→" not in display:
                continue
            # 每条改名自带自己的新文件名：一条事实只带一个 asset（新增清单里的第一个），
            # 拿它当所有条目的新地址，N 个旧文件会被折成「N → 同一个新文件」。
            old_part, new_part = display.split("→", 1)
            old_name = old_part.strip().rsplit("/", 1)[-1]
            new_name = new_part.strip().rsplit("/", 1)[-1]
            if not old_name or not new_name:
                continue
            old_rel = rel_from_url(base + old_name, task)
            new_rel = rel_from_url(base + new_name, task)
            if old_rel and new_rel and old_rel != new_rel:
                out.setdefault(old_rel, new_rel)
    return out


def dropped_from_changes(changes: list, task: str,
                         signals: list | None = None) -> list[str]:
    """从机器信号 / 变化清单里挑出确认删除的文件，换算成证据里的相对路径。"""
    out: list[str] = []
    for url in _removed_asset_urls(changes, signals):
        rel = rel_from_url(url, task)
        if rel and rel not in out:
            out.append(rel)
    return out


def rel_from_url(url: str, task: str) -> str:
    """把事件里的资源 URL 换算成证据目录里的相对路径。

    只换算前端资源（js / css / 字体 / 图片 / manifest）：只有它们会以「不再被页面
    引用」的形式进变化清单，需要点名配对成改名 / 删除。页面地址本身不在这里换算——
    页面外壳在证据里有两套落盘口径（page 任务是 pages/<哈希>.html、asset 任务是
    page.html），光看 URL 分不出来；而它本轮一定被重抓过，同路径自然配成对，
    不需要点名。
    路径由 compare.evidence_rel_for_url 给出：**不能自己拼**，落盘口径里带的
    sha1(url)[:10] 前缀和文件名清洗规则必须是同一份实现，否则永远对不上
    （2026-12-10 就是这样让删除 / 改名配对静默失效的）。
    换不出来的返回空串，调用方按「不点名」处理。
    """
    if not url or not task:
        return ""
    return compare.evidence_rel_for_url(task, url)


def _root_manifest(source: str, name: str) -> bytes | None:
    """一版证据根目录那份 manifest.json（采集清单）的字节；没有返回 None。

    它和 files/ 下面的文件不是一回事：files/ 里的是官网抓下来的原件，根目录这一份
    是采集器自己写的版本清单（file_count / 每文件 sha256 / 大小）。
    """
    root = files_root(source, name)
    if root is None:
        return None
    try:
        return (root.parent / "manifest.json").read_bytes()
    except FileNotFoundError:
        return None


def _collector_pairs(source: str, base_version: str, rounds: list[str],
                     new: dict[str, bytes]) -> list[tuple]:
    """把「采集清单」（版本根目录的 manifest.json）也配成一对。

    为什么要送：它是「这轮到底采到多少文件」的健康信号（file_count 变说明采集范围
    变了，不是官网变了）。judge_agent 按「根级 manifest.json」把它引到 manifest.diff，
    不占 H#、不进 full.diff，模型不会把它当官网证据。
    两边都在时才配：轻量轮的 pending 目录没有根级 manifest，硬配成单边会让索引
    把每一轮都写成「采集清单只有一侧（文件新增 / 消失）」，那是假信号。
    """
    if "manifest.json" in new:
        # 同名材料已经在场（官网自己也有一份 manifest.json）：不盖掉它。
        return []
    old_manifest = _root_manifest(source, base_version)
    new_manifest = None
    for name in sorted(rounds, key=evidence.round_sort_key, reverse=True):
        new_manifest = _root_manifest(source, name)
        if new_manifest is not None:
            break
    if old_manifest is None or new_manifest is None:
        return []
    return [("manifest.json", "manifest.json", old_manifest, new_manifest)]


def _gone_page_urls(changes: list | None, signals: list | None = None) -> list[str]:
    """从机器信号（优先）或变化清单里找出「页面不再出现」的页面地址。"""
    out: list[str] = []
    for signal in signals or ():
        if isinstance(signal, dict) and str(signal.get("kind") or "") == "gone_page":
            url = str(signal.get("page") or "").strip()
            if url and url not in out:
                out.append(url)
    for change in changes or ():
        if not isinstance(change, dict):
            continue
        bullets = " ".join(str(item) for item in (change.get("bullets") or []))
        if "页面不再出现" not in bullets:
            continue
        url = str(change.get("page") or "").strip()
        if url and url not in out:
            out.append(url)
    return out


def _gone_page_pairs(old: dict[str, bytes], task: str,
                     changes: list | None, signals: list | None = None) -> list[tuple]:
    """页面消失事件没有新文件：把旧页面 HTML / 元信息作为单边材料给模型。"""
    if not task:
        return []
    pairs: list[tuple] = []
    for url in _gone_page_urls(changes, signals):
        base = compare._page_evidence_base(url)
        for suffix in (".html", ".json"):
            rel = task + "/" + base + suffix
            if rel in old:
                pairs.append((rel, None, old[rel], None))
    return pairs


_CODE_ASSET_SUFFIXES = frozenset({".js", ".mjs", ".css"})
_MAX_BACKFILL_ASSETS = 24
_BACKFILL_BUDGET_SECONDS = 20.0


def _is_code_asset_url(url: str) -> bool:
    try:
        return Path(urlsplit(str(url)).path).suffix.lower() in _CODE_ASSET_SUFFIXES
    except ValueError:
        return False


def _logical_asset_key(url: str) -> str:
    """同目录、去掉内容哈希后的资源路径键；域名由调用方按场景校验。"""
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        normalized = extract.strip_hash_from_url(text)
        path = urlsplit(normalized).path.lower()
        query = urlsplit(text).query
    except ValueError:
        return ""
    if not path:
        return ""
    return path + (f"?{query}" if query else "")


def _page_refs(files: dict[str, bytes], task: str) -> list[dict]:
    """读取页面旁车 JSON 里保存的 url / ref_urls：旧快照不存资源，但旧地址还在。"""
    prefix = task + "/pages/"
    out: list[dict] = []
    for rel in sorted(files):
        if not rel.startswith(prefix) or not rel.endswith(".json"):
            continue
        try:
            data = json.loads(files[rel].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        refs = [str(item) for item in (data.get("ref_urls") or [])
                if isinstance(item, str) and item]
        if refs:
            out.append({"rel": rel, "url": str(data.get("url") or ""), "refs": refs})
    return out


def _task_asset_manifest(files: dict[str, bytes], task: str) -> list[dict]:
    """读取 Chat/Platform 镜像任务的 manifest.json（含完整资源 URL / sha / role）。"""
    if not task:
        return []
    raw = files.get(task + "/manifest.json")
    if not raw:
        return []
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    entries = data.get("files") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        rel = rel_from_url(url, task)
        if not url or not rel or rel in seen:
            continue
        seen.add(rel)
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({
            "url": url,
            "rel": rel,
            "sha": _valid_sha256(item.get("sha")),
            "role": str(item.get("role") or "").strip().lower(),
            "kind": str(item.get("kind") or "").strip().lower(),
            "size": size,
        })
    return out


def _manifest_asset_hashes(files: dict[str, bytes], task: str) -> dict[str, str]:
    out: dict[str, str] = {}
    conflicts: set[str] = set()
    for item in _task_asset_manifest(files, task):
        _put_trusted_hash(out, item["rel"], item["sha"], conflicts)
    return out


def _manifest_file_hashes(source: str, version: str, task: str = "") -> dict[str, str]:
    raw = _root_manifest(source, version)
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    prefix = task + "/" if task else ""
    return {rel: digest for rel, item in files.items()
            if rel.startswith(prefix) and isinstance(item, dict)
            and (digest := _valid_sha256(item.get("sha256")))}


def _signal_old_hashes(signals: list | None, task: str) -> dict[str, str]:
    out: dict[str, str] = {}
    conflicts: set[str] = set()
    if not task:
        return out
    for signal in signals or ():
        if not isinstance(signal, dict):
            continue
        kind = str(signal.get("kind") or "")
        if kind not in ("file_change", "raw_only_change"):
            continue
        before = _valid_sha256(signal.get("before_sha"))
        if not before:
            continue
        asset = str(signal.get("asset") or "").strip()
        if not asset:
            continue
        action = str(signal.get("action") or "")
        if kind == "raw_only_change":
            _put_trusted_hash(out, rel_from_url(asset, task), before, conflicts)
            continue
        if action == "rename" and isinstance(signal.get("renamed"), list):
            arrows = [str(item) for item in signal["renamed"] if "→" in str(item)]
            if len(arrows) == 1:
                old_name = arrows[0].split("→", 1)[0].strip().rsplit("/", 1)[-1]
                base = asset.rsplit("/", 1)[0] + "/"
                _put_trusted_hash(out, rel_from_url(base + old_name, task), before, conflicts)
            continue
        display = str(signal.get("path") or "")
        if "→" in display:
            old_name = display.split("→", 1)[0].strip().rsplit("/", 1)[-1]
            base = asset.rsplit("/", 1)[0] + "/"
            _put_trusted_hash(out, rel_from_url(base + old_name, task), before, conflicts)
        else:
            _put_trusted_hash(out, rel_from_url(asset, task), before, conflicts)
    return {rel: digest for rel, digest in out.items() if digest}


def _trusted_old_hashes(old: dict[str, bytes], task: str, *,
                        signals: list | None = None,
                        old_hashes: dict[str, str] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    conflicts: set[str] = set()
    for rel, digest in (old_hashes or {}).items():
        _put_trusted_hash(out, str(rel), digest, conflicts)
    for rel, digest in _manifest_asset_hashes(old, task).items():
        _put_trusted_hash(out, rel, digest, conflicts)
    for rel, digest in _signal_old_hashes(signals, task).items():
        _put_trusted_hash(out, rel, digest, conflicts)
    return {rel: digest for rel, digest in out.items() if digest}


def _asset_refs(files: dict[str, bytes], task: str) -> list[dict]:
    out: list[dict] = []
    for item in _task_asset_manifest(files, task):
        out.append({"url": item["url"], "rel": item["rel"], "sha": item["sha"],
                    "role": item["role"], "kind": item["kind"],
                    "page_rel": task + "/manifest.json"})
    for record in _page_refs(files, task):
        for url in record["refs"]:
            rel = rel_from_url(url, task)
            if rel:
                out.append({"url": url, "rel": rel, "sha": "", "role": "", "kind": "",
                            "page_rel": record["rel"]})
    return out


def _manifest_reliable_renames(old: dict[str, bytes], new: dict[str, bytes],
                               task: str, *, used_old: set[str],
                               used_new: set[str],
                               unique_chunks: bool = False) -> dict[str, str]:
    """按可验证 manifest 配对：同源同目录同角色，sha / 唯一入口 / 去哈希词干；完整版本额外允许唯一换编号分片。"""
    def verified(item: dict, files: dict[str, bytes]) -> bool:
        origin = _url_origin(item["url"])
        return (bool(origin[0]) and bool(item["sha"])
                and verify_old_asset_bytes(files[item["rel"]], item["sha"]))

    def scope(item: dict) -> tuple[str, str, str, str]:
        return (*_url_origin(item["url"]), _url_directory(item["url"]))

    new_manifest = _task_asset_manifest(new, task)
    active_new = {item["rel"] for item in new_manifest}
    old_entries = [item for item in _task_asset_manifest(old, task)
                   if item["rel"] in old and item["rel"] not in used_old
                   and item["rel"] not in active_new and verified(item, old)]
    new_entries = [item for item in new_manifest
                   if item["rel"] in new and item["rel"] not in used_new
                   and verified(item, new)]
    if not old_entries or not new_entries:
        return {}
    out: dict[str, str] = {}

    def take(old_item: dict, new_item: dict) -> None:
        old_rel, new_rel = old_item["rel"], new_item["rel"]
        if old_rel == new_rel or old_rel in used_old or new_rel in used_new:
            return
        out[old_rel] = new_rel
        used_old.add(old_rel)
        used_new.add(new_rel)

    def shape(item: dict) -> tuple[str, str]:
        return _asset_kind(item), item["role"]

    def size_ok(first: dict, second: dict) -> bool:
        return not (first["size"] and second["size"]) or first["size"] == second["size"]

    old_by_sha: dict[tuple[str, ...], list[dict]] = {}
    new_by_sha: dict[tuple[str, ...], list[dict]] = {}
    for item in old_entries:
        old_by_sha.setdefault((item["sha"], *shape(item), *scope(item)), []).append(item)
    for item in new_entries:
        new_by_sha.setdefault((item["sha"], *shape(item), *scope(item)), []).append(item)
    for key in sorted(set(old_by_sha) & set(new_by_sha)):
        old_matches, new_matches = old_by_sha[key], new_by_sha[key]
        if (len(old_matches) == 1 and len(new_matches) == 1
                and size_ok(old_matches[0], new_matches[0])):
            take(old_matches[0], new_matches[0])

    old_entries = [item for item in old_entries if item["rel"] not in used_old]
    new_entries = [item for item in new_entries if item["rel"] not in used_new]
    old_entries_role = [item for item in old_entries if item["role"] == "entry"]
    new_entries_role = [item for item in new_entries if item["role"] == "entry"]
    if len(old_entries_role) == 1 and len(new_entries_role) == 1:
        old_item, new_item = old_entries_role[0], new_entries_role[0]
        if (scope(old_item) == scope(new_item)
                and (not old_item["kind"] or not new_item["kind"]
                     or shape(old_item)[0] == shape(new_item)[0])):
            take(old_item, new_item)

    old_entries = [item for item in old_entries if item["rel"] not in used_old]
    new_entries = [item for item in new_entries if item["rel"] not in used_new]
    old_by_key: dict[tuple[str, ...], list[dict]] = {}
    new_by_key: dict[tuple[str, ...], list[dict]] = {}
    for target, entries in ((old_by_key, old_entries), (new_by_key, new_entries)):
        for item in entries:
            logical = _logical_asset_key(item["url"])
            origin = _url_origin(item["url"])
            if logical and origin[0]:
                key = (*origin, logical, *shape(item))
                target.setdefault(key, []).append(item)
    for key in sorted(set(old_by_key) & set(new_by_key)):
        if len(old_by_key[key]) == 1 and len(new_by_key[key]) == 1:
            take(old_by_key[key][0], new_by_key[key][0])

    if unique_chunks:
        old_entries = [item for item in old_entries if item["rel"] not in used_old]
        new_entries = [item for item in new_entries if item["rel"] not in used_new]
        old_by_shape: dict[tuple[str, ...], list[dict]] = {}
        new_by_shape: dict[tuple[str, ...], list[dict]] = {}
        for target, entries in ((old_by_shape, old_entries), (new_by_shape, new_entries)):
            for item in entries:
                kind, role = shape(item)
                if kind not in ("js", "css") or role != "chunk":
                    continue
                key = (*scope(item), kind, role)
                target.setdefault(key, []).append(item)
        for key in sorted(set(old_by_shape) & set(new_by_shape)):
            old_matches, new_matches = old_by_shape[key], new_by_shape[key]
            if len(old_matches) == 1 and len(new_matches) == 1:
                take(old_matches[0], new_matches[0])
    return out


def plan_old_asset_backfill(old: dict[str, bytes], new: dict[str, bytes],
                            task: str, *, exclude_new: set[str] | None = None) -> list[dict]:
    """给本轮新增/改名的 JS/CSS 找旧版对应资源。

    只处理新侧本轮真的存下来的脚本/样式，且只从旧页面 JSON 的 ref_urls 或镜像
    manifest 里找同一逻辑路径的旧地址；候选不唯一就不猜。旧侧已有该文件时不需要
    下载，只返回配对映射，交给 pair() 按 renamed 配对。
    """
    plan: list[dict] = []
    if not task:
        return plan
    missing = sorted(
        rel for rel in new
        if rel.startswith(task + "/assets/")
        and Path(rel).suffix.lower() in _CODE_ASSET_SUFFIXES
        and rel not in old and rel not in (exclude_new or ()))
    if not missing:
        return plan
    new_url_by_rel: dict[str, dict] = {}
    refs = _asset_refs(new, task)
    active_new = {item["rel"] for item in refs}
    for item in refs:
        if not _is_code_asset_url(item["url"]):
            continue
        if item["rel"] in new and item["rel"] not in new_url_by_rel:
            new_url_by_rel[item["rel"]] = item
    if not new_url_by_rel:
        return plan
    old_by_key: dict[str, list[dict]] = {}
    for item in _asset_refs(old, task):
        if not _is_code_asset_url(item["url"]):
            continue
        if item["rel"] in old and item["rel"] in new:
            continue
        key = _logical_asset_key(item["url"])
        if not item["rel"] or not key:
            continue
        bucket = old_by_key.setdefault(key, [])
        if all(existing["url"] != item["url"] or existing["rel"] != item["rel"]
               for existing in bucket):
            bucket.append(item)
    new_by_key: dict[str, list[dict]] = {}
    for rel in missing:
        item = new_url_by_rel.get(rel)
        if not item:
            continue
        key = _logical_asset_key(item["url"])
        if key:
            new_by_key.setdefault(key, []).append(item)
    used_old: set[str] = set()
    for new_rel in missing:
        new_item = new_url_by_rel.get(new_rel)
        if not new_item:
            continue
        key = _logical_asset_key(new_item["url"])
        if len(new_by_key.get(key, [])) != 1:
            continue
        candidates = [item for item in old_by_key.get(key, [])
                      if item["rel"] not in used_old
                      and (item["rel"] not in active_new or item["rel"] == new_rel)]
        if len(candidates) != 1:
            continue
        chosen = candidates[0]
        used_old.add(chosen["rel"])
        plan.append({"new_rel": new_rel, "new_url": new_item["url"],
                     "old_rel": chosen["rel"], "old_url": chosen["url"],
                     "needs_fetch": chosen["rel"] not in old,
                     "old_sha": chosen.get("sha") or "",
                     "old_role": chosen.get("role") or "",
                     "new_role": new_item.get("role") or "",
                     "old_kind": chosen.get("kind") or "",
                     "new_kind": new_item.get("kind") or ""})
    return plan


def _allowed_hosts_for(task: str, old: dict[str, bytes]) -> tuple[str, ...]:
    try:
        return tuple(config.task(task).get("allowed_hosts") or ())
    except KeyError:
        hosts: set[str] = set()
        for record in _page_refs(old, task):
            try:
                host = urlsplit(record["url"]).hostname
            except ValueError:
                host = None
            if host:
                hosts.add(host.lower())
        return tuple(sorted(hosts))


def _is_chat_task(task: str) -> bool:
    text = str(task or "").strip().lower()
    return text == "chat" or text.startswith("chat.")


def _fetch_error_text(exc: Exception) -> str:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if status:
        return f"HTTP {status}"
    text = str(exc).strip().replace("\n", " ")[:80]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def backfill_old_assets(old: dict[str, bytes], new: dict[str, bytes], *,
                        task: str, notes_out: list[str] | None = None,
                        signals: list | None = None,
                        old_hashes: dict[str, str] | None = None,
                        allow_fetch: bool | None = None,
                        missing_out: set[str] | None = None
                        ) -> tuple[dict[str, bytes], dict[str, str]]:
    """旧侧缺的 JS/CSS 按旧页面里的官方地址取回，并返回 old_rel → new_rel 配对表。

    2026-12-14 20:44 首页：旧快照只存了页面 HTML/JSON，旧 7110 等公共 chunk 没落盘，
    判读只能写「旧侧未采集」；旧页面 JSON 的 ref_urls 里其实还留着旧地址。取回失败
    不抛异常、不编内容，只在提示里写明原因，让模型按现有材料如实判断。只有机器
    信号或旧 manifest 给出可信旧哈希、且旧地址不同于新地址时，才允许把补取内容
    当作旧版；同 URL 一律不取。Chat 镜像默认不联网补取，完整版本与回放也不补取。
    """
    old = dict(old)
    notes: list[str] = []
    if not task:
        for rel in new:
            if "/assets/" in rel:
                task = rel.split("/assets/", 1)[0]
                break
    if allow_fetch is None:
        allow_fetch = not _is_chat_task(task)
    explicitly_added = {rel_from_url(str(s.get("asset") or ""), task)
                        for s in signals or () if isinstance(s, dict)
                        and s.get("kind") == "file_change" and s.get("action") == "add"}
    plan = plan_old_asset_backfill(old, new, task, exclude_new=explicitly_added) if task else []
    exact_source = {after: before for before, after in
                    renamed_from_changes([], task, signals).items()} if task else {}
    plan = [item for item in plan
            if exact_source.get(item["new_rel"], item["old_rel"]) == item["old_rel"]]
    mapping: dict[str, str] = {}
    if not plan:
        if notes_out is not None:
            notes_out.extend(notes)
        return old, mapping
    trusted = _trusted_old_hashes(old, task, signals=signals, old_hashes=old_hashes)
    new_manifest_hashes = _manifest_asset_hashes(new, task)
    fetch_items: list[dict] = []
    for item in plan:
        if item["needs_fetch"]:
            fetch_items.append(item)
            continue
        old_rel, new_rel = item["old_rel"], item["new_rel"]
        if old_rel not in old or new_rel not in new:
            continue
        if _same_asset_url(item["old_url"], item["new_url"]):
            continue
        mismatch = _asset_pair_mismatch(item)
        if mismatch:
            notes.append(f"旧侧资源不可信：{Path(urlsplit(item['old_url']).path).name}"
                         f"（{mismatch}）")
            continue
        expected = trusted.get(old_rel, "")
        if expected and not verify_old_asset_bytes(old[old_rel], expected):
            notes.append(f"旧侧资源不可信：{Path(urlsplit(item['old_url']).path).name}"
                         "（旧侧原文 SHA-256 与可信旧哈希不一致，不配对）")
            continue
        expected_new = new_manifest_hashes.get(new_rel, "")
        if expected_new and not verify_old_asset_bytes(new[new_rel], expected_new):
            notes.append(f"新侧资源不可信：{Path(urlsplit(item['new_url']).path).name}"
                         "（原文 SHA-256 与 manifest 不一致，不配对）")
            continue
        mapping[old_rel] = new_rel
    failed: list[str] = []
    fetched: list[dict] = []
    if fetch_items and not allow_fetch:
        reason = "Chat 镜像默认不联网补取" if _is_chat_task(task) else "本次不联网补取"
        for item in fetch_items:
            try:
                name = Path(urlsplit(item["old_url"]).path).name or item["old_rel"]
            except ValueError:
                name = item["old_rel"]
            failed.append(f"{name}（{reason}；旧侧仍缺，不把当前内容当历史）")
        fetch_items = []
    if len(fetch_items) > _MAX_BACKFILL_ASSETS:
        skipped = fetch_items[_MAX_BACKFILL_ASSETS:]
        fetch_items = fetch_items[:_MAX_BACKFILL_ASSETS]
        notes.append(f"旧侧资源补取：本轮缺失的脚本/样式超过单次上限，另有 {len(skipped)} 个未取，"
                     "旧侧仍缺这些文件")
    allowed = _allowed_hosts_for(task, old) if fetch_items else ()
    deadline = time.monotonic() + _BACKFILL_BUDGET_SECONDS
    for item in fetch_items:
        try:
            name = Path(urlsplit(item["old_url"]).path).name or item["old_rel"]
        except ValueError:
            name = item["old_rel"]
        if _same_asset_url(item["old_url"], item["new_url"]):
            failed.append(f"{name}（旧地址与新版相同，不把当前内容当历史）")
            continue
        try:
            fetch.validate_url(item["old_url"], allowed_hosts=allowed)
        except Exception as exc:  # noqa: BLE001 - 补取失败不能带崩判读
            failed.append(f"{name}（{_fetch_error_text(exc)}）")
            continue
        expected = trusted.get(item["old_rel"], "")
        if not expected:
            failed.append(f"{name}（缺少可信旧哈希，不抓取；不把当前内容当历史）")
            continue
        mismatch = _asset_pair_mismatch(item)
        if mismatch:
            failed.append(f"{name}（{mismatch}）")
            continue
        expected_new = new_manifest_hashes.get(item["new_rel"], "")
        if expected_new and not verify_old_asset_bytes(new[item["new_rel"]], expected_new):
            failed.append(f"{name}（新侧原文 SHA-256 与 manifest 不一致，不配对）")
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            failed.append(f"{name}（补取时间预算用完）")
            continue
        try:
            response = fetch.fetch_with_retry(
                item["old_url"], allowed_hosts=allowed, accept=fetch.ACCEPT_ANY,
                timeout=min(8.0, remaining), retries=1)
        except Exception as exc:  # noqa: BLE001 - 补取失败不能带崩判读
            failed.append(f"{name}（{_fetch_error_text(exc)}）")
            continue
        content_type = str((response.headers or {}).get("content-type") or "").lower()
        if response.status != 200 or not response.body:
            failed.append(f"{name}（HTTP {response.status}，无正文）")
            continue
        if "text/html" in content_type:
            failed.append(f"{name}（返回的是 HTML 页面，不是脚本/样式）")
            continue
        if not verify_old_asset_bytes(response.body, expected):
            failed.append(f"{name}（取回内容 SHA-256 与可信旧哈希不一致，不当作旧版）")
            continue
        old[item["old_rel"]] = response.body
        mapping[item["old_rel"]] = item["new_rel"]
        fetched.append(item)
    if missing_out is not None:
        missing_out.update(item["old_rel"] for item in plan if item["old_rel"] not in old)
    if fetched:
        names = "、".join(Path(urlsplit(item["old_url"]).path).name for item in fetched[:5])
        suffix = f" 等 {len(fetched)} 个" if len(fetched) > 5 else ""
        notes.append(f"旧侧资源补取：已从旧页面引用的官方地址取回 {len(fetched)} 个旧版脚本/样式"
                     f"（{names}{suffix}），SHA-256 与可信旧哈希一致，并配成新旧对照")
        logger.info("旧侧资源补取 %s：成功 %d 个，失败 %d 个", task, len(fetched), len(failed))
    for item in failed:
        notes.append(f"旧侧资源补取失败：{item}；该文件旧侧仍缺，只能按现有材料判断，不要猜旧版内容")
    if notes_out is not None:
        notes_out.extend(notes)
    return old, mapping


def _page_ref_candidates(old: dict[str, bytes], new: dict[str, bytes], task: str,
                         paired_old: set[str], paired_new: set[str],
                         dropped_old: set[str], add_old, add_new) -> None:
    old_by_key: dict[str, list[str]] = {}
    for record in _page_refs(old, task):
        for url in record["refs"]:
            if not _is_code_asset_url(url):
                continue
            rel = rel_from_url(url, task)
            if not rel or rel not in old or rel in paired_old or rel in dropped_old:
                continue
            key = _logical_asset_key(url)
            if key and rel not in old_by_key.setdefault(key, []):
                old_by_key[key].append(rel)
    new_url_by_rel: dict[str, str] = {}
    for record in _page_refs(new, task):
        for url in record["refs"]:
            if not _is_code_asset_url(url):
                continue
            rel = rel_from_url(url, task)
            if rel in new and rel not in paired_new and rel not in new_url_by_rel:
                new_url_by_rel[rel] = url
    for new_rel, url in sorted(new_url_by_rel.items()):
        candidates = old_by_key.get(_logical_asset_key(url), [])
        if not candidates:
            continue
        for old_rel in candidates:
            add_old(old_rel)
        add_new(new_rel)


def _sample_names(files: dict[str, bytes], limit: int = 5) -> str:
    names = [Path(rel).name for rel in list(files)[:limit]]
    text = "、".join(names)
    if len(files) > limit:
        text += f" 等 {len(files)} 个"
    return text


def _material_notes(unpaired_old: dict[str, bytes], unpaired_new: dict[str, bytes],
                    full_versions: bool) -> list[str]:
    notes: list[str] = []
    if unpaired_old:
        notes.append(f"未配对旧版原文（仅供核对，不代表已删除）："
                     f"{len(unpaired_old)} 个（{_sample_names(unpaired_old)}）")
    if unpaired_new:
        notes.append(f"未配对新增侧原文（仅供核对，不代表已新增）："
                     f"{len(unpaired_new)} 个（{_sample_names(unpaired_new)}）")
    if full_versions and (unpaired_old or unpaired_new):
        notes.append("完整版本比对：未可靠配对的原文未进入删除/新增 diff，仅作核对材料")
    return notes


def build_material(old: dict[str, bytes], new: dict[str, bytes], *,
                   tasks: list[str] | None = None,
                   dropped: list[str] | None = None,
                   renamed: dict[str, str] | None = None,
                   recent_old: set[str] | None = None,
                   signals: list | None = None,
                   missing_old: set[str] | None = None,
                   full_versions: bool = False,
                   notes_out: list[str] | None = None,
                   same_path_proven: set[str] | None = None) -> MaterialBundle:
    """配对并分出未配对原文；完整版本下未配对文件不冒充新增 / 删除。"""
    task_list = [str(item).strip().rstrip("/")
                 for item in (tasks or _infer_tasks(old, new)) if str(item).strip()]
    rename_map = {str(k): str(v) for k, v in (renamed or {}).items()
                  if str(k) and str(v)}
    dropped_list = [str(item) for item in (dropped or []) if str(item)]
    recent = {str(item) for item in (recent_old or set())}

    exact_renamed = {}
    for task in task_list:
        exact_renamed.update({before: after for before, after in
                              renamed_from_changes([], task, signals).items()
                              if after not in (same_path_proven or ())})
    used_old = ({rel for rel in new if rel in old} - set(exact_renamed.values())
                | (exact_renamed.keys() & old.keys()))
    used_new = (used_old & new.keys()) | set(exact_renamed.values()) | (missing_old or set())
    for old_rel in sorted(rename_map):
        new_rel = rename_map[old_rel]
        if old_rel in old and new_rel in new and old_rel not in used_old and new_rel not in used_new:
            used_old.add(old_rel)
            used_new.add(new_rel)
    explicit_membership = any(isinstance(s, dict) and s.get("kind") == "file_change"
                              and s.get("action") in ("add", "remove") for s in signals or ())
    for task in () if explicit_membership else task_list:
        manifest_map = _manifest_reliable_renames(
            old, new, task, used_old=used_old, used_new=used_new,
            unique_chunks=bool(full_versions))
        for old_rel, new_rel in manifest_map.items():
            rename_map.setdefault(old_rel, new_rel)

    # 镜像清单无法证明的改名，不再让旧的大小近似规则覆盖。
    mirrored = any(f"{name}/manifest.json" in old or f"{name}/manifest.json" in new
                   for name in task_list)
    pairs = pair(old, new, dropped_list, rename_map, recent,
                 allow_heuristics=(not full_versions and not mirrored and not explicit_membership
                                   and not exact_renamed),
                 missing_old=missing_old, exact_renamed=exact_renamed)
    matched_old = {item[0] for item in pairs if item[0] is not None and item[1] is not None}
    matched_new = {item[1] for item in pairs if item[0] is not None and item[1] is not None}
    dropped_old = {item[0] for item in pairs if item[0] is not None and item[1] is None}
    unpaired_old: dict[str, bytes] = {}
    unmatched = set(missing_old or ()) | {t for f, t in exact_renamed.items() if f not in old}
    unpaired_new = {rel: new[rel] for rel in sorted(unmatched) if rel in new}

    if full_versions:
        kept: list[tuple] = []
        for item in pairs:
            if item[0] is None and item[1] is not None and item[3] is not None:
                unpaired_new[item[1]] = item[3]
            else:
                kept.append(item)
        pairs = kept
        for rel, data in sorted(old.items()):
            if rel not in matched_old and rel not in dropped_old:
                unpaired_old[rel] = data
    else:
        addition_rels = {item[1] for item in pairs if item[0] is None and item[1] is not None}
        remove_addition: set[str] = set()

        def add_old(rel: str) -> None:
            if rel in old and rel not in matched_old and rel not in dropped_old:
                unpaired_old[rel] = old[rel]

        def add_new(rel: str) -> None:
            if rel in new and rel not in matched_new:
                unpaired_new[rel] = new[rel]
                if rel in addition_rels:
                    remove_addition.add(rel)

        for task in task_list:
            old_entries = _task_asset_manifest(old, task)
            new_entries = _task_asset_manifest(new, task)
            if old_entries and new_entries:
                old_rels = {item["rel"] for item in old_entries}
                new_rels = {item["rel"] for item in new_entries}
                old_only = old_rels - new_rels
                new_only = new_rels - old_rels
                for rel in sorted(old_only):
                    add_old(rel)
                if old_only:
                    for rel in sorted(new_only):
                        add_new(rel)
            _page_ref_candidates(old, new, task, matched_old, matched_new,
                                 dropped_old, add_old, add_new)
            for rel in _signal_old_hashes(signals, task):
                add_old(rel)
        for old_rel, new_rel in sorted(rename_map.items()):
            add_old(old_rel)
            add_new(new_rel)
        if remove_addition:
            pairs = [item for item in pairs
                     if not (item[0] is None and item[1] in remove_addition)]
        unpaired_old = dict(sorted(unpaired_old.items()))
        unpaired_new = dict(sorted(unpaired_new.items()))

    notes = _material_notes(unpaired_old, unpaired_new, full_versions)
    if notes_out is not None:
        notes_out.extend(notes)
    return MaterialBundle(list(pairs), unpaired_old, unpaired_new, notes, full_versions)


def _rounds_are_full(source: str, rounds: list[str], base_version: str, stage: str) -> bool:
    if not is_complete_version(source, base_version):
        return False
    # 全量候选可能已移入 pending，清单只在转正后才存在。
    if stage == "candidate":
        return True
    for name in rounds:
        kind, root = _location(source, name)
        if kind == "candidate" or (kind == "version" and root is not None
                                   and (root.parent / "manifest.json").is_file()):
            return True
    return False


def _reject_invalid(files: dict[str, bytes], expected) -> set[str]:
    """配对前移除不符合清单的内存副本；磁盘原件不改，缺件依然可恢复。"""
    missing = {rel for rel, digest in expected if rel and
               (rel not in files or (digest and _sha256_hex(files[rel]) != digest))}
    for rel in missing:
        files.pop(rel, None)
    return missing


def _from_snapshots(source: str, old_version: str, task: str,
                    old: dict[str, bytes], new: dict[str, bytes], *,
                    full: bool, recent_old: set[str], allow_fetch: bool | None,
                    changes: list | None, signals: list | None,
                    restored_rels: set[str] | None = None) -> MaterialBundle:
    tasks = [task] if task else _infer_tasks(old, new)
    notes: list[str] = []
    renamed: dict[str, str] = {}
    missing_old: set[str] = set()
    dropped: list[str] = []
    # 机器确认的同路径资源变化，不能用另一个文件当旧件。
    fixed = {}
    for signal in signals or ():
        if (not isinstance(signal, dict) or signal.get("kind") != "file_change"
                or signal.get("action") != "change" or "→" in str(signal.get("path") or "")):
            continue
        before_sha = _valid_sha256(signal.get("before_sha"))
        if not before_sha:
            continue
        path = str(signal.get("path") or "")
        for name in tasks:
            candidates = _signal_old_hashes([signal], name)
            if path.startswith(name + "/"):
                candidates[path] = before_sha
            elif path == "page.html":
                candidates[name + "/page.html"] = before_sha
                page = str(signal.get("page") or "")
                if page:
                    candidates[name + "/" + compare._page_evidence_base(page) + ".html"] = before_sha
            for rel, digest in candidates.items():
                if rel in new:
                    fixed.setdefault(rel, digest)
    # 采集清单每个版本只解析一次。被中间增量覆盖的路径不能再套用旧基线的哈希。
    baseline = {rel: digest for rel, digest in _manifest_file_hashes(source, old_version, task).items()
                if rel not in recent_old}
    for name in tasks:
        old_hashes = {rel: digest for rel, digest in baseline.items() if rel.startswith(name + "/")}
        old, mapping = backfill_old_assets(
            old, new, task=name, notes_out=notes, signals=signals,
            old_hashes=old_hashes, allow_fetch=allow_fetch, missing_out=missing_old)
        renamed.update(mapping)
        restored = restored_rels or set()
        for old_rel, new_rel in renamed_from_changes(changes or [], name, signals).items():
            if old_rel in restored:
                continue
            renamed[old_rel] = new_rel
        dropped.extend(rel for rel in dropped_from_changes(changes or [], name, signals)
                       if rel not in restored)
    invalid = _reject_invalid(old, ((rel, digest) for rel, digest in baseline.items()
                                    if rel not in fixed))
    missing_exact = _reject_invalid(old, fixed.items())
    for rel in list(missing_exact):
        # 内容寻址库只允许逐字节匹配，能修复复制遗漏；没有它就如实待补证。
        try:
            body = evidence.read_blob(fixed[rel])
        except FileNotFoundError:
            continue
        if verify_old_asset_bytes(body, fixed[rel]):
            old[rel] = body
            missing_exact.remove(rel)
    invalid.update(missing_exact)
    if invalid:
        notes.append("旧侧原件缺失或校验失败，不能据此推断新增：" + "、".join(sorted(invalid)))
        missing_old.update(invalid)
    bundle = build_material(
        old, new, tasks=tasks, dropped=dropped, renamed=renamed,
        recent_old=recent_old, signals=signals, full_versions=bool(full),
        missing_old=missing_exact, notes_out=notes, same_path_proven=set(fixed))
    bundle.notes = notes
    bundle.missing_old = tuple(sorted(missing_old | (renamed.keys() - old.keys())
                                      | (set(dropped) - old.keys())))
    return bundle


def material_for_versions(source: str, old_version: str, new_version: str, *,
                          task: str = "", full: bool | None = None,
                          changes: list | None = None,
                          signals: list | None = None,
                          notes_out: list[str] | None = None) -> MaterialBundle:
    """按两个版本取材料；完整版本对完整版本时恢复两侧全部原文。"""
    if not source or not old_version or not new_version:
        return MaterialBundle([], {}, {}, [], False)
    if full is None:
        full = (is_complete_version(source, old_version)
                and is_complete_version(source, new_version))
    recent_old: set[str] = set()
    if full:
        old = collect(source, old_version, task=task)
    else:
        old = collect_view(source, old_version, before_round=new_version,
                           task=task, recent_out=recent_old)
    new = collect(source, new_version, task=task)
    missing = _reject_invalid(new, _manifest_file_hashes(source, new_version, task).items())
    if new:
        bundle = _from_snapshots(
            source, old_version, task, old, new, full=full, recent_old=recent_old,
            allow_fetch=False, changes=changes, signals=signals)
    else:
        bundle = MaterialBundle([], {}, {}, [], bool(full))
    _note_missing(bundle, missing)
    if notes_out is not None:
        notes_out.extend(bundle.notes)
    return bundle


def _note_missing(bundle: MaterialBundle, missing: set[str]) -> None:
    if missing:
        bundle.missing_files = tuple(sorted(missing))
        bundle.notes.append("本轮原件缺失或校验失败，不能据此推断删除或无变化：" + "、".join(bundle.missing_files))


def _page_html_rel(task: str, page_url: str) -> str:
    if not task or not page_url:
        return ""
    return task + "/" + compare._page_evidence_base(page_url) + ".html"


def _page_old_rels(task: str, page_url: str) -> list[str]:
    """页面旧原文在证据里的候选路径：page 任务用 pages/<哈希>.html，asset 任务用 page.html。"""
    if not task or not page_url:
        return []
    return [task + "/page.html", _page_html_rel(task, page_url)]


def _signal_old_originals(old: dict[str, bytes], task: str,
                          signals: list | None
                          ) -> tuple[dict[str, bytes], list[dict], list[dict]]:
    """从 raw_only_change / 空页信号找回上一版相关原文，返回旧原件与两类信号。"""
    raw_only: list[dict] = []
    parse_failed: list[dict] = []
    for signal in signals or ():
        if not isinstance(signal, dict):
            continue
        kind = str(signal.get("kind") or "")
        if kind == "raw_only_change":
            raw_only.append(signal)
        elif kind == "page_html" and signal.get("parse_failed"):
            parse_failed.append(signal)
    picked: dict[str, bytes] = {}
    for signal in raw_only:
        asset = str(signal.get("asset") or "").strip()
        if asset:
            rel = compare.evidence_rel_for_url(task, asset) if task and asset else ""
            if rel and rel in old:
                picked[rel] = old[rel]
            continue
        page = str(signal.get("page") or "").strip()
        for rel in _page_old_rels(task, page):
            if rel in old:
                picked[rel] = old[rel]
    for signal in parse_failed:
        for rel in _page_old_rels(task, str(signal.get("page") or "")):
            if rel in old:
                picked[rel] = old[rel]
    return picked, raw_only, parse_failed


def _stage_none_material(old: dict[str, bytes], task: str,
                         changes: list | None, signals: list | None) -> MaterialBundle | None:
    """轻量轮只留信号、不写新原件时，给判读的最小材料：相关旧原文 + 变化线索。"""
    picked, raw_only, parse_failed = _signal_old_originals(old, task, signals)
    if not raw_only and not parse_failed:
        return None
    notes: list[str] = []
    if raw_only:
        notes.append("本轮仅发生易变值变化（raw_only_change），未保存新原件；"
                     "以下为上一版相关原文，变化事实见任务卡线索。")
    if parse_failed:
        notes.append("本轮页面抓取到空正文（parse_failed），未保存新页面原文；"
                     "以下为上一版页面原文（如有），变化事实见任务卡线索。")
    if not picked:
        notes.append("未找到上一版原文；本轮只有变化线索，不能据此断言具体内容变化。")
    return MaterialBundle([], picked, {}, notes, signal_only=not picked)


def _final_present_assets(signals: list | None) -> set[str]:
    """按信号顺序回放资源增删，返回最终仍在引用的资源 URL。

    多轮合并时 changes/signals 是累计列表，删除后又在后一轮加回的资源不能被
    前一轮的删除名单无条件抹掉。
    """
    present: set[str] = set()
    for signal in signals or ():
        if not isinstance(signal, dict) or str(signal.get("kind") or "") != "file_change":
            continue
        action = str(signal.get("action") or "")
        url = str(signal.get("asset") or "").strip()
        if action == "remove":
            if url:
                present.discard(url)
            continue
        renamed = signal.get("renamed_urls")
        if action in ("rename", "change") and isinstance(renamed, list) and renamed:
            for item in renamed:
                if not isinstance(item, dict):
                    continue
                before = str(item.get("before") or "").strip()
                after = str(item.get("after") or "").strip()
                if before:
                    present.discard(before)
                if after:
                    present.add(after)
            continue
        if action in ("add", "change", "rename") and url:
            present.add(url)
    return present


def _strip_gone_old_duplicates(bundle: MaterialBundle, gone_pairs: list[tuple]) -> None:
    """gone_page 的旧页面已经作为单边配对写进 pairs，不能再在未配对区写一遍。

    完整版本比对会把未配对旧文件放进 unpaired_old；同一路径在 build_workspace
    写盘时会因 open('x') 撞名，整条判读材料构建失败（R1-1）。
    """
    if not gone_pairs:
        return
    gone_in_pairs = {str(item[0]) for item in bundle.pairs if item and item[0]}
    before = len(bundle.unpaired_old)
    for rel in gone_in_pairs:
        bundle.unpaired_old.pop(rel, None)
    if len(bundle.unpaired_old) != before:
        bundle.unpaired_old = dict(sorted(bundle.unpaired_old.items()))


def bundle_for_refs(refs: dict, changes: list | None, signals: list | None) -> MaterialBundle:
    """正式事件的旧侧包含在本次事件前已经采集的增量，独立回放才直接指定两版。"""
    empty = MaterialBundle([], {}, {}, [])
    if not isinstance(refs, dict):
        return empty
    source = str(refs.get("source") or "")
    round_name = str(refs.get("round") or "")
    base_version = str(refs.get("base_version") or "")
    stage = str(refs.get("stage") or "")
    if not source or not round_name or (not base_version and stage != "none"):
        return empty
    raw_rounds = refs.get("rounds")
    rounds = [str(name) for name in raw_rounds if str(name)] if isinstance(raw_rounds, list) else []
    if round_name not in rounds:
        rounds.append(round_name)
    task = str(refs.get("task") or "").strip().rstrip("/")
    full_versions = _rounds_are_full(source, rounds, base_version, stage)
    recent_old: set[str] = set()
    old = (collect_view(source, base_version, before_round=rounds[0], task=task,
                        recent_out=recent_old) if base_version else {})
    gone_urls = _gone_page_urls(changes, signals)
    gone_pairs = _gone_page_pairs(old, task, changes, signals) if gone_urls else []
    new: dict[str, bytes] = {}
    missing: set[str] = set()
    history = refs.get("round_files") or {}
    for name in rounds:
        files = collect(source, name, task=task)
        expected = refs.get("files") if name == round_name else history.get(name)
        hashes = ((str(item.get("path") or ""), _valid_sha256(item.get("sha256")))
                  for item in expected or [] if isinstance(item, dict))
        if not expected and is_complete_version(source, name):
            hashes = _manifest_file_hashes(source, name, task).items()
        invalid = _reject_invalid(files, hashes)
        missing.difference_update(files)
        missing.update(invalid)
        kind, _root = _location(source, name)
        if is_complete_version(source, name):
            new = dict(files)
        elif kind == "candidate" and set(new) <= set(files):
            new = dict(files)
        else:
            new.update(files)
        for rel in invalid:
            new.pop(rel, None)
    tasks = [task] if task else _infer_tasks(old, new)
    final_present = _final_present_assets(signals)
    restored_rels: set[str] = set()
    for name in tasks:
        restored = {rel_from_url(url, name) for url in final_present}
        restored_rels |= restored
        for rel in dropped_from_changes(changes or [], name, signals):
            if rel in restored:
                continue
            new.pop(rel, None)
        for old_rel in renamed_from_changes(changes or [], name, signals):
            if old_rel in restored:
                continue
            new.pop(old_rel, None)
    if gone_urls and not new:
        bundle = empty
        bundle.pairs = gone_pairs
    elif stage == "none" and not old:
        bundle = _stage_none_material(old, task, changes, signals) or empty
        if new:
            bundle.unpaired_old = {rel: new[rel] for rel in sorted(new)}
            bundle.notes.append(
                "基线版本缺失或不可用；以下前序轮次原文仅作参考，不能据此断言新增或具体变化。")
            bundle.signal_only = False
    elif not new and stage == "none":
        bundle = _stage_none_material(old, task, changes, signals) or empty
    else:
        bundle = (_from_snapshots(
            source, base_version, task, old, new, full=full_versions, recent_old=recent_old,
            allow_fetch=False if full_versions else None, changes=changes, signals=signals,
            restored_rels=restored_rels)
            if (new or old) else empty)
        if new:
            bundle.pairs.extend(_collector_pairs(source, base_version, rounds, new))
        if gone_pairs:
            bundle.pairs.extend(gone_pairs)
        _strip_gone_old_duplicates(bundle, gone_pairs)
        # 混合轮（部分页面有新原件、部分只有线索）里，只有线索的那部分也要把
        # 上一版原文补进参考材料，不能因为同轮别的文件进了 new 就整段丢掉（M-4）。
        signal_old, _raw, _failed = _signal_old_originals(old, task, signals)
        existing_old = {item[0] for item in bundle.pairs if item and item[0]}
        existing_old |= set(bundle.unpaired_old)
        added_refs = [rel for rel in sorted(signal_old)
                      if rel not in existing_old and rel not in new]
        if added_refs:
            for rel in added_refs:
                bundle.unpaired_old[rel] = signal_old[rel]
            bundle.unpaired_old = dict(sorted(bundle.unpaired_old.items()))
            bundle.notes.append(
                "同轮另有只有变化线索的页面，补充上一版原文供核对："
                + "、".join(Path(rel).name for rel in added_refs[:5]))
        restored_missing = sorted(rel for rel in restored_rels if rel not in new)
        if restored_missing:
            kept_old = []
            for rel in restored_missing:
                if rel in old and rel not in bundle.unpaired_old:
                    bundle.unpaired_old[rel] = old[rel]
                    kept_old.append(rel)
            if kept_old:
                bundle.unpaired_old = dict(sorted(bundle.unpaired_old.items()))
                bundle.notes.append(
                    "信号显示资源删除后又加回，但本轮没有加回原件；保留上一版原文供核对："
                    + "、".join(Path(rel).name for rel in kept_old[:5]))
            else:
                bundle.notes.append(
                    "信号显示资源删除后又加回，但本轮没有加回原件："
                    + "、".join(Path(rel).name for rel in restored_missing[:5]))
        if gone_urls and new and task:
            for url in gone_urls:
                base = compare._page_evidence_base(url)
                rels = [task + "/" + base + ".html", task + "/" + base + ".json"]
                if not any(rel in old for rel in rels):
                    missing.add(rels[0])
    _note_missing(bundle, missing)
    return bundle


def material_for_refs(refs: dict, changes: list | None = None,
                      signals: list | None = None,
                      notes_out: list[str] | None = None,
                      bundle_out: list[MaterialBundle] | None = None
                      ) -> list[tuple]:
    """兼容只需配对列表的调用方。构建 Agent 工作区时直接用 bundle_for_refs。"""
    bundle = bundle_for_refs(refs, changes, signals)
    if bundle_out is not None:
        bundle_out.append(bundle)
    if notes_out is not None:
        notes_out.extend(bundle.notes)
    return bundle.pairs
