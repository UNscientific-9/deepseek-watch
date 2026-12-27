"""python -m tools.judge_eval 的命令行入口。

  python -m tools.judge_eval list
  python -m tools.judge_eval run --all --out .tmp/judge_eval/run1
  python -m tools.judge_eval report --out .tmp/judge_eval/run1
"""

from __future__ import annotations

import argparse
from pathlib import Path

from . import report, review, runner, scorer


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tools.judge_eval", description="判读质量评测底座（最小版）")
    sub = parser.add_subparsers(dest="command", required=True)

    listed = sub.add_parser("list", help="列出固定用例")
    listed.add_argument("--cases", default=None)

    run = sub.add_parser("run", help="跑固定用例（--all 全部；--case 可挑）")
    run.add_argument("--all", dest="all_cases", action="store_true")
    run.add_argument("--case", action="append", default=[])
    run.add_argument("--cases", default=None)
    run.add_argument("--out", default=".tmp/judge_eval/run")
    run.add_argument("--data-dir", default=None)
    run.add_argument("--model", default=runner.DEFAULT_MODEL)
    run.add_argument("--thinking", default=runner.DEFAULT_THINKING)
    run.add_argument("--timeout", type=float, default=runner.DEFAULT_TIMEOUT)
    run.add_argument("--variant", default="candidate")
    run.add_argument("--build-only", action="store_true")
    run.add_argument("--force", action="store_true")

    rep = sub.add_parser("report", help="把 summary.json 渲染成 report.md")
    rep.add_argument("--out", required=True)
    rep.add_argument("--cases", help="与这次运行的哈希比较的用例文件（默认用仓库用例）")

    rev = sub.add_parser("review", help="离线盲评：生成盲评包或提交人工复核")
    rev.add_argument("--out", required=True)
    mode = rev.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true", help="生成 blind-review.md 和 blind-review.json")
    mode.add_argument("--submit", metavar="REVIEW_JSON", help="校验人工复核并生成 review-report.md")
    return parser


def _pick_cases(cases: list[dict], args: argparse.Namespace) -> list[dict]:
    if args.case:
        wanted: list[str] = []
        for item in args.case:
            wanted.extend(part.strip() for part in item.split(",") if part.strip())
        by_id = {case["id"]: case for case in cases}
        missing = [key for key in wanted if key not in by_id]
        if missing:
            raise SystemExit("未知用例：" + ", ".join(missing) + "（用 list 看可用 id）")
        return [by_id[key] for key in wanted]
    if not args.all_cases:
        raise SystemExit("未选用例：传 --all 或 --case <id>")
    return cases


def cmd_list(args: argparse.Namespace) -> int:
    cases = runner.load_cases(args.cases)
    print(f"判读质量评测用例：{len(cases)} 组")
    for case in cases:
        print(f"  {case['id']:<12} {case['source']:<10} {case['old']} -> {case['new']}  "
              f"points={len(case['points'])} level={case['reference_level']}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cases = runner.load_cases(args.cases)
    wanted = _pick_cases(cases, args)
    digest = runner.cases_sha256(args.cases)
    variants = {args.variant: {"model": args.model, "thinking": args.thinking,
                               "timeout_seconds": args.timeout, "build_only": args.build_only}}
    runner.check_case_version(Path(args.out), digest, variants)
    wanted_keys = {(str(case["id"]), args.variant) for case in wanted}
    rows = []
    for case in wanted:
        print(f"== {case['id']} {case['old']} -> {case['new']} [{args.variant}]", flush=True)
        try:
            row = runner.run_case(
                case, args.out, data_dir=args.data_dir, variant=args.variant,
                model=args.model, thinking=args.thinking, timeout=args.timeout,
                build_only=args.build_only, force=args.force, cases_digest=digest,
            )
        except FileExistsError as exc:
            print(f"   跳过：{exc}")
            continue
        rows.append(row)
        if row.get("error"):
            print("   失败：" + str(row["error"]))
        elif args.build_only:
            print("   工作区已建：" + str(row.get("build", {}).get("files", "?")) + " 个文件")
        else:
            stats = row.get("stats") or {}
            print("   判读 %ss / %s 轮 / %s 次工具 / qcheck=%s / 复核=%s" % (
                row.get("wall_seconds"), stats.get("turns"), stats.get("tool_calls"),
                "PASS" if (row.get("qcheck") or {}).get("ok") else "FAIL",
                scorer.review_label(row)))
    meta = {
        "created_at": runner.now_iso(),
        "cases_sha256": digest,
        "variants": variants,
    }
    path = runner.write_summary(args.out, rows, meta=meta)
    print("汇总：" + str(path))
    if not args.build_only:
        print("报告：" + str(report.write_report(args.out, cases_path=args.cases)))
    if args.build_only:
        failed = any(row.get("error") for row in rows)
    else:
        merged = runner.load_summary(args.out)
        scoped = [row for row in merged
                  if (str(row.get("group")), str(row.get("variant"))) in wanted_keys]
        failed = any(
            row.get("error") or not (row.get("qcheck") or {}).get("ok")
            or scorer.review_failed(row)
            for row in scoped
        )
    return 1 if failed else 0


def cmd_report(args: argparse.Namespace) -> int:
    path = report.write_report(args.out, cases_path=args.cases)
    print("报告：" + str(path))
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    try:
        if args.prepare:
            packet, template = review.prepare_review(args.out)
            print("盲评包：" + str(packet))
            print("待填复核：" + str(template))
            return 0
        path = review.submit_review(args.out, args.submit)
        print("复核报告：" + str(path))
        return 0
    except (OSError, ValueError) as exc:
        print("失败：" + str(exc))
        return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "list":
        return cmd_list(args)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "report":
        return cmd_report(args)
    if args.command == "review":
        return cmd_review(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
