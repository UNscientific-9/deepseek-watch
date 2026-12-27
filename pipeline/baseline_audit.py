"""基线体检：在部署前检查生产基线是否还符合当前任务的比对方式。

默认只读、不修改任何文件；--accept-contract 是唯一写入入口（人工接受新口径），
并且必须再加 --yes 才真的落盘——不带 --yes 只列计划。用法：

    python -m pipeline.baseline_audit --data-dir /var/lib/deepseek-pipeline
    python -m pipeline.baseline_audit --data-dir /var/lib/deepseek-pipeline --accept-contract
    python -m pipeline.baseline_audit --data-dir /var/lib/deepseek-pipeline --accept-contract --yes

检查项：
- 页面任务（compare=page）的 baseline.objects 键必须是页面 URL；旧的
  model_versions 等 handler 留下的 models / versions 键会被报出来。
- baseline.meta.compare_mode 与当前任务 compare 不一致时报告（说明上次是别的
  handler 写的，直接跑可能产生假 gone/new）。
- baseline.meta.compare_contract_hash 与当前任务口径指纹不一致时阻断：说明改了
  比对口径却没迁移基线（D50），必须先全量验收 0 事件，再用
  --accept-contract --yes 人工接受新口径。
- compare_mode / 口径指纹缺失的老基线只提示（兼容期会补标记，不阻塞），但页面
  任务若同时含非 URL 键则必须人工确认迁移。

退出码：0 = 全部通过；1 = 有问题（部署脚本可据此阻断）；2 = 数据目录不可读。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import compare, config, contract

# 问题分类。只有口径不一致能被 --accept-contract 放过，其余都是「基线结构不对，
# 必须先迁移」。用 code 而不是提示语前缀分类：改一句文案不会把结构错误误判成
# 「可接受的口径变化」，而那个误判的方向正好是放行坏基线。
CODE_CONTRACT_MISMATCH = "contract_mismatch"
CODE_NO_BASELINE = "no_baseline"
CODE_MISSING_MODE = "missing_compare_mode"
CODE_MISSING_CONTRACT = "missing_contract_hash"


def inspect_task(task: dict, data_dir: Path
                 ) -> tuple[list[tuple[str, str]], list[tuple[str, str]], compare.Baseline]:
    """体检一个任务，返回 (阻断问题, 提示, 已加载的基线)。

    两个列表都是 (code, message)：code 给程序分类，message 给人看。基线一并返回，
    调用方不必再 load 一次——生产基线单份就有 650 KB，同一轮读两遍纯属浪费。
    """
    baseline = compare.Baseline(task["id"], data_dir).load()
    problems: list[tuple[str, str]] = []
    notes: list[tuple[str, str]] = []
    if baseline.broken:
        problems.append(("broken", "基线文件损坏，无法解析"))
        return problems, notes, baseline
    if baseline.missing:
        problems.append(("missing_file", "基线标记存在但文件缺失（C-03 数据问题）"))
        return problems, notes, baseline
    if not baseline.objects:
        # 空基线要分清两种情况（R8）：还没跑过（正常，提示）和「标记说建过、
        # 文件里却一个对象都没有」（数据问题，阻断）。后者放过去，下一轮会把
        # 整站当成「新增页面」全报一遍。
        if baseline.was_initialized():
            problems.append(
                ("empty", "标记显示建过基线，但文件里一个对象都没有（数据问题）"))
        else:
            notes.append((CODE_NO_BASELINE, "还没有基线（该任务还没跑过）"))
        return problems, notes, baseline

    mode = str(baseline.meta.get("compare_mode") or "")
    expected = str(task.get("compare") or "")
    if mode and mode != expected:
        problems.append(("compare_mode",
                         "compare_mode=" + mode + "，当前任务=" + expected + "，必须先迁移"))
    elif not mode:
        notes.append((CODE_MISSING_MODE, "缺少 compare_mode（老基线兼容期，本轮会补标记）"))

    message = contract.check(task, baseline.meta)
    if message:
        problems.append((CODE_CONTRACT_MISMATCH, message))
    elif not baseline.meta.get(contract.META_KEY):
        notes.append((CODE_MISSING_CONTRACT,
                      "缺少口径指纹（老基线兼容期，下一次完整轮成功后自动补齐）"))

    if expected == "page":
        bad = [str(key) for key in baseline.objects
               if not str(key).startswith(("http://", "https://"))]
        if bad:
            problems.append(("non_url_keys", "页面基线含非 URL 键 " + str(len(bad)) + " 个："
                             + "、".join(bad[:5])))
    return problems, notes, baseline


def audit_task(task: dict, data_dir: Path) -> tuple[list[str], list[str]]:
    """只要人话文本的薄壳；需要分类或基线对象时用 inspect_task。"""
    problems, notes, _baseline = inspect_task(task, data_dir)
    return [msg for _code, msg in problems], [msg for _code, msg in notes]


def accept_contract(data_dir: Path, task_ids: list[str] | None = None,
                    *, confirmed: bool = False) -> int:
    """人工接受当前口径：把指纹写进基线（只在 D50 全量验收 0 事件后使用）。

    这是唯一允许改基线口径指纹的入口；普通体检仍然只读。执行前复用体检结果，
    除了「口径指纹不一致」之外的任何阻断问题都不放过——结构不对的基线必须先迁移。

    confirmed=False 只列计划、不写盘：盖章等于宣布「新口径已经在生产数据上验证过」，
    误触的代价正是这个功能要防的——拿旧口径快照比新口径，多出来的内容被当成真实变化。
    """
    ids = list(task_ids or [str(task["id"]) for _source, task in config.ALL_TASKS])
    failed = False
    ready = []
    pending = 0
    for task_id in ids:
        try:
            task = config.task(task_id)
        except KeyError:
            failed = True
            print("  [ERROR] " + task_id + "：未知任务 id")
            continue
        problems, notes, baseline = inspect_task(task, data_dir)
        blocking = [msg for code, msg in problems if code != CODE_CONTRACT_MISMATCH]
        blocking.extend(msg for code, msg in notes
                        if code in (CODE_MISSING_MODE, CODE_MISSING_CONTRACT))
        if blocking:
            failed = True
            print("  [ERROR] " + task_id + "：先处理基线结构问题再接受口径")
            for item in blocking:
                print("          " + item)
            continue
        if any(code == CODE_NO_BASELINE for code, _msg in notes):
            print("  [SKIP]  " + task_id + "：还没跑过，跳过")
            continue
        if not confirmed:
            pending += 1
            print("  [DRY]   " + task_id + "：将写入口径指纹 "
                  + contract.fingerprint(task)[:12] + "…")
            continue
        ready.append((task_id, task, baseline))
    if failed and confirmed:
        print("结果：存在阻断问题，未更新任何任务")
        return 1
    for task_id, task, baseline in ready:
        baseline.meta["compare_mode"] = str(task.get("compare") or "")
        contract.stamp(baseline.meta, task)
        baseline.save()
        print("  [OK]    " + task_id + "：口径指纹已更新")
    if not confirmed:
        print("结果：待更新 " + str(pending) + " 个任务（尚未写入）"
              + ("，有失败" if failed else ""))
        print("确认已按 D50 用生产数据副本跑过 --full --dry-run 且 0 条新事件后，"
              "加 --yes 执行")
        return 1 if (pending or failed) else 0
    print("结果：已更新 " + str(len(ready)) + " 个任务")
    return 0


def run(data_dir: Path) -> int:
    errors_total = 0
    warnings_total = 0
    print("基线体检：" + str(data_dir))
    # 目录级先查一遍（R8）：指错目录 / 空目录时每个任务都会「看起来正常」，
    # 体检全绿放过去，下一轮就是整站重建成基线、真变化全被吞掉。
    base_dir = config.data_paths(data_dir).baseline
    if not base_dir.is_dir():
        print("  [ERROR] 基线目录不存在：" + str(base_dir))
        print("结果：发现 1 个阻断问题")
        return 1
    files = [path for path in base_dir.glob("*.json")
             if path.name != compare.BASELINE_INIT_MARKER]
    if not files:
        print("  [ERROR] 基线目录里一个基线文件都没有：目录指错了？")
        print("结果：发现 1 个阻断问题")
        return 1
    for _source_id, task in config.ALL_TASKS:
        problems, notes, _baseline = inspect_task(dict(task), data_dir)
        if problems:
            errors_total += len(problems)
            print("  [ERROR] " + str(task["id"]))
            for _code, item in problems:
                print("          " + item)
        if notes:
            warnings_total += len(notes)
            print("  [WARN]  " + str(task["id"]) + "："
                  + "；".join(msg for _code, msg in notes))
        if not problems and not notes:
            print("  [OK]    " + str(task["id"]))
    if errors_total:
        print("结果：发现 " + str(errors_total) + " 个阻断问题")
        return 1
    print("结果：通过" + ("（" + str(warnings_total) + " 条提示）" if warnings_total else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查流水线基线是否可安全使用")
    parser.add_argument("--data-dir", required=True, help="数据目录（含 baseline/）")
    parser.add_argument("--accept-contract", action="store_true",
                        help="人工接受当前口径（仅在 D50 全量验收 0 事件后使用）")
    parser.add_argument("--yes", action="store_true",
                        help="与 --accept-contract 一起用：确认已跑过 D50 全量验收")
    parser.add_argument("--task", action="append", default=[],
                        help="与 --accept-contract 一起用：只处理指定任务 id，可重复")
    args = parser.parse_args(argv)
    try:
        if args.accept_contract:
            return accept_contract(Path(args.data_dir), args.task,
                                   confirmed=args.yes)
        return run(Path(args.data_dir))
    except OSError as exc:
        print("数据目录不可读：" + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
