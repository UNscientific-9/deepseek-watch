"""历史事件批量回放：一串相邻版本挨个跑真实判读，汇总时间 / 轮次 / 用量 / 卡点。

用法（服务器，root）：
  python3 tools/replay_batch.py --discover              # 列出有哪些可回放的相邻版本
  python3 tools/replay_batch.py --limit 5 --run         # 真跑前 5 组
  python3 tools/replay_batch.py --only 08,03,20 --run   # 按组号跑

只读：不写数据库、不写证据目录、不通知、不上站。回答只落在 --out 目录里。

为什么要有它：单组回放只能看「这一组顺不顺」，看不出「判读到底吃多少时间、
多少轮、多少钱、卡在哪个工具上」。批量跑完把 judge_agent.log 里的 turn_start /
tool_execution_* / message_end.usage 摊平成一张表，才谈得上优化。
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import evidence, judge_agent, replay_retention, validate  # noqa: E402
from tools import replay_agent  # noqa: E402

root_manifest_pair = replay_agent.root_manifest_pair

DATA_DIR = Path("/var/lib/deepseek-pipeline")

REPLAY_MODEL = replay_agent.REPLAY_MODEL


def discover(data_dir: Path, targets):
    """找出每个来源里时间相邻的两版，凑成可回放的一组。"""
    groups = []
    for target in targets:
        base = data_dir / "evidence" / target
        if not base.is_dir():
            continue
        versions = sorted((p.name for p in base.iterdir() if p.is_dir() and p.name[:4].isdigit()),
                          key=evidence.round_sort_key)
        for old, new in zip(versions, versions[1:]):
            groups.append({"target": target, "old": old, "new": new})
    return groups


def select(groups, *, only: str = "", pick: int = 0, seed: int | None = None,
           limit: int = 0):
    """挑这一轮要跑哪些组。

    先按组号筛，再随机抽 `pick` 组，最后才截 `limit`。随机抽样放在截断之前，
    否则「随机」永远只在前 N 组里抽，样本还是偏的。抽到的组按原顺序返回。
    """
    if only:
        wanted = set(w.strip() for w in only.split(",") if w.strip())
        groups = [group for group in groups if group["tag"].split("-")[0] in wanted]
    if pick and pick < len(groups):
        chosen = random.Random(seed).sample(range(len(groups)), pick)
        groups = [groups[index] for index in sorted(chosen)]
    if limit:
        groups = groups[: limit]
    return groups


def parse_pi_log(path: Path):
    """把 judge_agent 的 JSONL 日志摊成几个数：轮次、工具调用、用量、慢调用。

    口径与生产埋点同源（judge_agent.log_stats）：回放报告里的轮次 / 工具数
    要和线上记的数字对得上，两处各写一份迟早漂移。
    """
    return judge_agent.log_stats(path)


def build_group(group, dest: Path, data_dir: Path, *, staging_ready=None):
    """照生产口径把两版材料落成判读工作区。"""
    started = time.monotonic()
    metadata = replay_agent.build_replay(group, dest, data_dir, staging_ready=staging_ready)
    if metadata is None:
        return {"skipped": "两版没有可比对的文件"}

    def kb(name):
        path = dest / name
        return round(path.stat().st_size / 1024, 1) if path.is_file() else 0
    return {
        "build_seconds": round(time.monotonic() - started, 1),
        "files": len(metadata.get("files") or []),
        "full_diff_kb": kb("full.diff"),
        "index_kb": kb("index.md"),
        "nav_kb": kb(judge_agent.NAV_NAME),
    }


def load_answer(workdir: Path) -> dict:
    """读已交付答案；待补证标记优先，不把旁留草稿当成结果。"""
    try:
        answer = judge_agent.read_answer(workdir)
    except (judge_agent.PendingEvidenceError, OSError, ValueError):
        return {}
    return answer if isinstance(answer, dict) else {}


def answer_summary(workdir: Path, *, failed: bool) -> dict:
    """汇总答案指标；运行失败或待补证时按无答案计，不读旁留草稿。"""
    answer = {} if failed else load_answer(workdir)
    if answer and validate.validate(answer):
        answer = {}
    return {
        "level": answer.get("level"),
        "conclusion_chars": len(answer.get("conclusion") or ""),
        "evidence": len(answer.get("evidence") or []),
        "answer_written": bool(answer),
    }


def run_group(group, dest: Path, timeout: float, *, provider: str = "judgegateway",
              model: str | None = REPLAY_MODEL, thinking: str = "high",
              defer_retention: bool = False):
    model = model or REPLAY_MODEL
    if defer_retention:
        return _run_group(group, dest, timeout, provider, model, thinking)
    with replay_retention.tracking(dest, group) as track:
        replay_retention.resume(dest)
        track(dest)
        result = _run_group(group, dest, timeout, provider, model, thinking)
        replay_retention.register(dest, group, result)
        return result


def _run_group(group, dest, timeout, provider, model, thinking):
    started = time.monotonic()
    error = None
    try:
        replay_agent.run_replay(group, dest, unit="replay-" + group["tag"], timeout=timeout,
                                provider=provider, model=model, thinking=thinking)
    except Exception as exc:  # noqa: BLE001 - 单组失败不该中断整批
        error = (type(exc).__name__ + ": " + str(exc))[:300]
    wall = round(time.monotonic() - started, 1)
    result = {
        "requested_model": model,
        "wall_seconds": wall,
        "error": error,
        "judge_agent": parse_pi_log(dest / judge_agent.LOG_NAME),
        **answer_summary(dest, failed=error is not None),
    }
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="历史事件批量回放")
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    parser.add_argument(
        "--targets", default="platform,chat,docs,fingerprint,harness")
    parser.add_argument("--out", default=str(replay_retention.DEFAULT_ROOT))
    parser.add_argument("--only", default="", help="只跑这些组号，逗号分隔")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--random", type=int, default=0,
                        help="随机抽这么多组（0=不随机）；配合 --seed 可复现")
    parser.add_argument("--seed", type=int, default=None,
                        help="随机种子；不给就每次都不一样，给了就能原样重跑")
    parser.add_argument("--timeout", type=float, default=0.0,
                        help="单组等待上限；0=不设自动上限（默认），>0 才按秒限时")
    parser.add_argument("--provider", default="judgegateway")
    parser.add_argument("--model", default=REPLAY_MODEL,
                        help="回放判读用哪个模型；默认 " + REPLAY_MODEL)
    parser.add_argument("--thinking", default="high")
    parser.add_argument("--discover", action="store_true")
    parser.add_argument("--run", action="store_true")
    return parser


def main() -> int:
    args = _build_parser().parse_args()

    data_dir = Path(args.data_dir)
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    groups = discover(data_dir, targets)
    for index, group in enumerate(groups, 1):
        group["tag"] = "%02d-%s" % (index, group["target"])

    seed = args.seed
    if args.random and seed is None:
        seed = random.randrange(1, 1000000)
    groups = select(groups, only=args.only, pick=args.random, seed=seed,
                    limit=args.limit)

    if args.discover:
        if args.random:
            print("随机抽 %d 组（种子 %d，加 --seed %d 可原样重跑）："
                  % (len(groups), seed, seed))
        else:
            print("可回放 %d 组：" % len(groups))
        for group in groups:
            print("  %s  %-12s %s -> %s" % (
                group["tag"], group["target"], group["old"], group["new"]))
        return 0

    out = Path(args.out)
    replay_agent.prepare_output(out, data_dir)
    summary = []
    for group in groups:
        dest = replay_retention.destination(out, group["tag"])
        print("== %s %s %s -> %s" % (
            group["tag"], group["target"], group["old"], group["new"]), flush=True)
        row = dict(group)
        row["workspace"] = dest.name
        with replay_retention.tracking(dest, group) as track:
            row.update(build_group(group, dest, data_dir, staging_ready=track))
            if row.get("skipped"):
                print("   跳过：" + row["skipped"], flush=True)
                summary.append(row)
                continue
            print("   材料 %ss  full.diff %sKB  index %sKB  导航 %sKB" % (
                row["build_seconds"], row["full_diff_kb"],
                row["index_kb"], row["nav_kb"]), flush=True)
            if args.run:
                row.update(run_group(group, dest, args.timeout, provider=args.provider,
                                     model=args.model, thinking=args.thinking, defer_retention=True))
                judge_agent = row["judge_agent"]
                print("   判读 %ss  %s 轮  %s 次工具（%s 次报错）  token in %s / cache %s / out %s  花费 %.4f" % (
                    row["wall_seconds"], judge_agent["turns"], judge_agent["tool_calls"], judge_agent["tool_errors"],
                    judge_agent["input"], judge_agent["cache_read"], judge_agent["output"], judge_agent["cost"]), flush=True)
                if row["error"]:
                    print("   失败：" + row["error"], flush=True)
                elif row["answer_written"]:
                    print("   结论：%s 级  %s 字  %s 条证据" % (
                        row["level"], row["conclusion_chars"], row["evidence"]), flush=True)
            replay_retention.register(dest, group, row, built_only=not args.run)
        summary.append(row)

    for row in summary:
        if row.get("error"):
            row["error"] = row["error"].split(":", 1)[0]
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("汇总：" + str(out / "summary.json"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
