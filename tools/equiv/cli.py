"""命令行：录制真实抓取、回放两版代码、逐字段比对产出。

    python -m tools.equiv record --tape .tmp/equiv/tape-fresh.jsonl
    python -m tools.equiv record --state .tmp/equiv/record/fresh --tape .tmp/equiv/tape-steady.jsonl
    python -m tools.equiv run --tape .tmp/equiv/tape-steady.jsonl --state .tmp/equiv/record/fresh \
        --old 4ca3cbb^ --out .tmp/equiv/report --mutate all

record 会真的联网抓一遍（只读，不写生产数据目录）；run 全程离线。
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from types import ModuleType
from typing import Any

from pipeline import config

from . import diff, mutate, observe, outlet, tape, vintage

REPO = Path(__file__).resolve().parents[2]
CACHE = REPO / ".tmp" / "equiv"


def all_task_ids() -> list[str]:
    return [task["id"] for _source, task in config.ALL_TASKS]


def pick(raw: str | None) -> list[str]:
    if not raw:
        return all_task_ids()
    wanted = [item.strip() for item in raw.split(",") if item.strip()]
    unknown = [item for item in wanted if item not in all_task_ids()]
    if unknown:
        raise SystemExit("未知任务：" + "、".join(unknown) + "；可选：" + "、".join(all_task_ids()))
    return wanted


def resolve_new(raw: str) -> tuple[ModuleType, str]:
    if raw == "worktree":
        return vintage.current(), "worktree"
    return vintage.load(raw, repo=REPO, cache_dir=CACHE / "vintage"), vintage.label(raw, repo=REPO)


def cmd_record(args: argparse.Namespace) -> int:
    tasks = pick(args.tasks)
    tape_path = Path(args.tape)
    run_dir = CACHE / "record" / (args.label or tape_path.stem)
    if run_dir.exists():
        shutil.rmtree(run_dir)
    writer = tape.Writer(tape_path, meta={"state": str(args.state or ""),
                                          "full": bool(args.full),
                                          "label": run_dir.name,
                                          "tasks": tasks})
    module = vintage.current()
    with writer:
        for task_id in tasks:
            session = outlet.Recorder(writer, task_id)
            payload = observe.run(module, task_id=task_id, state_src=args.state,
                                  run_dir=run_dir, session=session,
                                  full=args.full, now=args.now, reset=False)
            outcome = payload["outcome"]
            print("录 " + task_id.ljust(20) + " 请求 " + str(len(payload["requests"])).rjust(4)
                  + "  完整 " + str(outcome["complete"]).ljust(5)
                  + "  结果 " + str(len(outcome["results"])).rjust(3)
                  + "  变化 " + str(outcome["counters"].get("changed", 0)))
    print("录像 " + str(tape_path) + "：" + str(writer.count) + " 条")
    print("状态目录 " + str(run_dir) + "（下一轮用 --state 指向它，就能录到 304）")
    return 0


def _observe(module: ModuleType, task_id: str, entries: list[tape.Entry],
             args: argparse.Namespace, tag: str, now: str | None = None,
             state_src: Path | None = None) -> dict[str, Any]:
    session = outlet.Replayer(entries)
    try:
        return observe.run(module, task_id=task_id, state_src=state_src or args.state,
                           run_dir=CACHE / "run" / tag / task_id, session=session,
                           full=args.full, now=now or args.now)
    except Exception as exc:  # 一版崩了也是结论：写成观测，让差异表把它摆出来
        return {"__exception__": type(exc).__name__ + ": " + str(exc)[:400]}


def chain(module: ModuleType, task_id: str, entries: list[tape.Entry],
          args: argparse.Namespace, tag: str, now: str | None = None) -> dict[str, Any]:
    """连跑 N 轮，后一轮从前一轮的状态起跑。

    有些行为本来就是跨轮的：「页面消失」第一轮只记「先保留基线，下一轮确认」，
    第二轮才真的判 gone。只跑一轮等于永远测不到那条路。
    """
    rounds: list[dict[str, Any]] = []
    state = args.state
    for index in range(max(1, args.rounds)):
        round_tag = tag + "-r" + str(index)
        rounds.append(_observe(module, task_id, entries, args, round_tag, now=now, state_src=state))
        state = CACHE / "run" / round_tag / task_id
    return {"rounds": rounds}


def slice_for(entries: list[tape.Entry], task_id: str) -> list[tape.Entry]:
    """按任务切片；没有 task 字段的老录像退化成整份。"""
    if not any(entry.task for entry in entries):
        return entries
    return [entry for entry in entries if entry.task in ("", task_id)]


def rounds_of(payload: dict[str, Any]) -> list[dict[str, Any]]:
    value = payload.get("rounds")
    return value if isinstance(value, list) else [payload]


def consumed_urls(old_obs: dict[str, Any], new_obs: dict[str, Any]) -> set[str]:
    urls: set[str] = set()
    for payload in rounds_of(old_obs) + rounds_of(new_obs):
        urls |= {str(item["url"]) for item in payload.get("requests") or []}
    return urls


def counted(payload: dict[str, Any], key: str) -> int:
    return sum(len(round_payload.get(key) or []) for round_payload in rounds_of(payload))


def outcome_of(payload: dict[str, Any]) -> dict[str, Any]:
    rounds = rounds_of(payload)
    value = rounds[-1].get("outcome") if rounds else None
    return value if isinstance(value, dict) else {}


def changed_total(payload: dict[str, Any]) -> int:
    """变化数按轮累加：第一轮真的变了、第二轮回到稳态，只看最后一轮会显示成 0。"""
    total = 0
    for round_payload in rounds_of(payload):
        value = round_payload.get("outcome")
        if isinstance(value, dict):
            total += int((value.get("counters") or {}).get("changed", 0))
    return total


def cmd_run(args: argparse.Namespace) -> int:
    tasks = pick(args.tasks)
    meta, entries = tape.read(Path(args.tape))
    if not entries:
        raise SystemExit("录像是空的：" + str(args.tape))
    if bool(meta.get("full")) != bool(args.full):
        raise SystemExit("录像录于 full=" + str(bool(meta.get("full")))
                         + "，本次跑的是 full=" + str(bool(args.full))
                         + "；全量轮发的条件请求头不同，必须用同口径录的录像")
    if args.rounds > 1 and not args.full:
        raise SystemExit("连跑多轮必须配 --full：非全量轮第二轮会带条件请求头，"
                         "请求键和录像对不上，全变成 miss")
    old_module = vintage.load(args.old, repo=REPO, cache_dir=CACHE / "vintage")
    old_tag = vintage.label(args.old, repo=REPO)
    new_module, new_tag = resolve_new(args.new)
    expected = tuple(args.expected or diff.EXPECTED_PREFIXES)
    names = mutate.MUTATORS if args.mutate == "all" else [item.strip() for item in
                                                          (args.mutate or "").split(",") if item.strip()]

    rows: list[dict[str, Any]] = []
    for task_id in tasks:
        task_entries = slice_for(entries, task_id)
        old_base = chain(old_module, task_id, task_entries, args, "old-base-" + task_id)
        new_base = chain(new_module, task_id, task_entries, args, "new-base-" + task_id)
        allowed = consumed_urls(old_base, new_base)
        scenarios = [("base", task_entries, "原样回放，不改任何字节",
                      old_base, new_base)]
        for name in names:
            changed, note = mutate.apply(name, task_entries, allowed)
            scenarios.append((name, changed, note, None, None))
        for scenario, scenario_entries, note, old_obs, new_obs in scenarios:
            tag = scenario + "-" + task_id
            if old_obs is None or new_obs is None:
                old_obs = chain(old_module, task_id, scenario_entries, args, "old-" + tag)
                new_obs = chain(new_module, task_id, scenario_entries, args, "new-" + tag)
            volatile: list[str] = []
            if args.selfcheck:
                again = chain(new_module, task_id, scenario_entries, args, "again-" + tag)
                volatile = diff.volatile_paths(new_obs, again)
            groups = diff.classify(diff.compare(old_obs, new_obs), volatile=volatile,
                                   expected=expected)
            row = {"scenario": scenario, "note": note, "task_id": task_id, "groups": groups,
                   "volatile": volatile,
                   "old_misses": counted(old_obs, "misses"), "new_misses": counted(new_obs, "misses"),
                   "old_unused": counted(old_obs, "unused"), "new_unused": counted(new_obs, "unused"),
                   "old_requests": counted(old_obs, "requests"),
                   "new_requests": counted(new_obs, "requests"),
                   "old_complete": outcome_of(old_obs).get("complete"),
                   "new_complete": outcome_of(new_obs).get("complete"),
                   "old_changed": changed_total(old_obs),
                   "new_changed": changed_total(new_obs)}
            rows.append(row)
            if args.dump_obs:
                folder = Path(args.out) / "obs"
                folder.mkdir(parents=True, exist_ok=True)
                for side, payload in (("old", old_obs), ("new", new_obs)):
                    (folder / (tag + "-" + side + ".json")).write_text(
                        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            flag = "" if not groups["real"] else "  <-- 有真差异"
            print(scenario.ljust(9) + task_id.ljust(20)
                  + " 真差异 " + str(len(groups["real"])).rjust(4)
                  + " 预期 " + str(len(groups["expected"])).rjust(3)
                  + " 不稳定 " + str(len(groups["volatile"])).rjust(3)
                  + " 请求 " + str(row["old_requests"]) + "/" + str(row["new_requests"])
                  + " miss " + str(row["old_misses"]) + "/" + str(row["new_misses"]) + flag)

    real_total = sum(len(row["groups"]["real"]) for row in rows)
    report = {"old": old_tag, "new": new_tag, "tape": str(args.tape),
              "state": str(args.state or ""), "full": bool(args.full),
              "selfcheck": bool(args.selfcheck), "expected": list(expected),
              "real_total": real_total, "rows": rows}
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
    (out_dir / "report.md").write_text(render(report), encoding="utf-8")
    print("")
    print("真差异合计 " + str(real_total) + " 条；报告 " + str(out_dir / "report.md"))
    return 1 if real_total else 0


def render(report: dict[str, Any]) -> str:
    lines = ["# 等价性差分报告", "",
             "| 项 | 值 |", "|---|---|",
             "| 旧版 | " + report["old"] + " |",
             "| 新版 | " + report["new"] + " |",
             "| 录像 | " + report["tape"] + " |",
             "| 起跑线 | " + (report["state"] or "（空目录）") + " |",
             "| 全量轮 | " + ("是" if report["full"] else "否") + " |",
             "| 自检 | " + ("是" if report["selfcheck"] else "否（不稳定项未校准）") + " |",
             "| 真差异合计 | " + str(report["real_total"]) + " |", "",
             "## 分场景 × 任务", "",
             "| 场景 | 任务 | 真差异 | 预期 | 不稳定 | 请求 旧/新 | miss 旧/新 | 变化 旧/新 | 完整 旧/新 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for row in report["rows"]:
        lines.append("| " + row["scenario"] + " | " + row["task_id"]
                     + " | " + str(len(row["groups"]["real"]))
                     + " | " + str(len(row["groups"]["expected"]))
                     + " | " + str(len(row["groups"]["volatile"]))
                     + " | " + str(row["old_requests"]) + "/" + str(row["new_requests"])
                     + " | " + str(row["old_misses"]) + "/" + str(row["new_misses"])
                     + " | " + str(row["old_changed"]) + "/" + str(row["new_changed"])
                     + " | " + str(row["old_complete"]) + "/" + str(row["new_complete"]) + " |")
    for row in report["rows"]:
        real = row["groups"]["real"]
        if not real:
            continue
        lines.extend(["", "### " + row["scenario"] + " / " + row["task_id"] + " 的真差异", "",
                      "| 路径 | 旧版 | 新版 |", "|---|---|---|"])
        for item in real[:80]:
            lines.append("| " + item["path"] + " | " + diff.brief(item["left"]).replace("|", "\\|")
                         + " | " + diff.brief(item["right"]).replace("|", "\\|") + " |")
        if len(real) > 80:
            lines.append("| （另有 " + str(len(real) - 80) + " 条，见 report.json） | | |")
    volatile = sorted({path for row in report["rows"] for path in row["volatile"]})
    if volatile:
        lines.extend(["", "## 自检算出的不稳定项（已忽略）", ""])
        lines.extend("- " + path for path in volatile[:80])
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tools.equiv",
                                     description="等价性差分回放：真实录像 → 两版代码 → 逐字段比对")
    subs = parser.add_subparsers(dest="command", required=True)

    def common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--state", type=Path, default=None, help="起跑线数据目录（会整份复制）")
        sub.add_argument("--tasks", default=None, help="逗号分隔的任务 id；缺省为全部")
        sub.add_argument("--full", action="store_true", help="全量轮：不吃 304")
        sub.add_argument("--now", default=observe.DEFAULT_NOW, help="固定时钟，保证两版一致")

    record = subs.add_parser("record", help="联网录一份真实抓取")
    common(record)
    record.add_argument("--tape", type=Path, required=True)
    record.add_argument("--label", default=None, help="状态目录名，缺省取录像文件名")
    record.set_defaults(func=cmd_record)

    run = subs.add_parser("run", help="用录像跑新旧两版并比对")
    common(run)
    run.add_argument("--tape", type=Path, required=True)
    run.add_argument("--old", required=True, help="旧版提交（如 4ca3cbb^）")
    run.add_argument("--new", default="worktree", help="新版提交；缺省用当前工作区代码")
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--mutate", default=None,
                     help="逗号分隔的变异，或 all；缺省只回放原样录像")
    run.add_argument("--selfcheck", action="store_true", help="同一版跑两遍，先算出不稳定项")
    run.add_argument("--rounds", type=int, default=1,
                     help="连跑几轮（后一轮从前一轮状态起跑）；大于 1 时必须配 --full")
    run.add_argument("--dump-obs", action="store_true", help="把每份观测单独落盘")
    run.add_argument("--expected", action="append", default=None,
                     help="预期内的差异路径前缀，可重复")
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
