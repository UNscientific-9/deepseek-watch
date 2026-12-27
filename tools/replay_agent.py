"""历史镜像回放（agent 版）：把两版材料落成目录，交给 judge_agent 自己读、自己跑命令判读。

用法（服务器上，root）：
  python3 tools/replay_agent.py --target platform \
      --from 2026-12-09T20-04-00 --to 2026-12-09T20-27-05 --build
  python3 tools/replay_agent.py ... --run          # 真的跑 judge_agent，产出 analysis.json

只读：不写数据库、不写证据目录、不通知、不上站。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import evidence, judge, judge_agent, judge_material, replay_retention, validate  # noqa: E402


# 回放默认模型：单条、批量、评测共用；生产判读仍走自己的路由，不受这里影响。
REPLAY_MODEL = "gateway-model"


def _version_dir(target: str, version: str) -> Path:
    files = judge_material.files_root(target, version)
    if files is None:
        raise SystemExit(f"找不到版本目录：{target}/{version}（完整、增量或候选）")
    return files.parent


def _material_bundle(data_dir: Path, target: str, start: str,
                     end: str) -> judge_material.MaterialBundle:
    """完整版本对完整版本取全量原文；end 是 pending 时只取增量材料。"""
    evidence.configure(data_dir)
    return judge_material.material_for_versions(target, start, end)


def _material_pair(data_dir: Path, target: str, start: str, end: str) -> list[tuple]:
    """仅返回配对列表；回放构建还需保留未配对原文。"""
    return _material_bundle(data_dir, target, start, end).pairs


def material_facts(bundle: judge_material.MaterialBundle) -> dict:
    facts = judge._round_facts({}, bundle)
    facts.pop("complete", None)
    facts["collection_complete"] = "unknown"
    return facts


def save_material_facts(dest: Path, metadata: dict, facts: dict) -> None:
    metadata["replay_facts"] = facts
    (Path(dest) / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")


def load_replay_context(workdir: Path) -> tuple[dict | None, list[str]]:
    try:
        metadata = json.loads((Path(workdir) / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, []
    if not isinstance(metadata, dict):
        return None, []
    facts = metadata.get("replay_facts")
    reasons = metadata.get("reasons")
    return (facts if isinstance(facts, dict) else None,
            reasons if isinstance(reasons, list) else [])


def _output_name(target: str, start: str, end: str) -> str:
    """工作目录名：带 from 与 to，同一 --to 用不同 --from 回放不会互相覆盖。"""
    return f"{target}-{start}-to-{end}".replace(":", "-")


def _chown_tree(root: Path) -> None:
    """把工作目录交给 judge_agent 用户；Windows 本地回放没有 judge_agent 用户 / os.chown，直接跳过。"""
    if not hasattr(os, "chown"):
        return
    try:
        shutil.chown(root, user="judge_agent", group="judge_agent")
        for path in root.rglob("*"):
            shutil.chown(path, user="judge_agent", group="judge_agent")
    except (OSError, LookupError) as exc:
        # 本地非 root 跑回放时也不该因为交权失败而中断。
        print(f"警告：无法把工作目录交给 judge_agent（{type(exc).__name__}: {exc}），已跳过")


def root_manifest_pair(old_dir: Path, new_dir: Path) -> list:
    """两侧都有采集清单才比；轻量轮或未转正候选没有清单，不代表原件缺失。"""
    try:
        old_bytes = (old_dir / "manifest.json").read_bytes()
        new_bytes = (new_dir / "manifest.json").read_bytes()
    except FileNotFoundError:
        return []
    if old_bytes == new_bytes:
        return []
    return [("manifest.json", "manifest.json", old_bytes, new_bytes)]


def prepare_output(root: Path, data_dir: Path) -> None:
    """先检查再清理，绝不向证据树内写工作区、索引或汇总。"""
    out, originals = root.resolve(), (data_dir / "evidence").resolve()
    if out.is_relative_to(originals) or originals.is_relative_to(out):
        raise ValueError("回放输出目录不能与原始证据重叠")
    root.mkdir(parents=True, exist_ok=True)
    replay_retention.maintain(root)


def build_replay(group: dict, dest: Path, data_dir: Path, *, staging_ready=None) -> dict | None:
    """单条、批量、评测共用同一份原文、清单、提示事实与暂存登记。"""
    target, start, end = group["target"], group["old"], group["new"]
    bundle = _material_bundle(data_dir, target, start, end)
    old_dir = _version_dir(target, start)
    new_dir = _version_dir(target, end)
    if not bundle:
        return None
    # 不覆盖 files/ 里本身同名的原件，与生产材料层一致。
    if ("manifest.json" not in bundle.unpaired_new
            and all(new != "manifest.json" for _, new, _, _ in bundle.pairs)):
        bundle.pairs.extend(root_manifest_pair(old_dir, new_dir))
    metadata = judge_agent.build_workspace(
        dest, task_id=f"{target}.page", source=target, level=0, pairs=bundle,
        reasons=[f"回放 {start} → {end}", *bundle.notes], staging_ready=staging_ready)
    save_material_facts(dest, metadata, material_facts(bundle))
    _chown_tree(dest)
    return metadata


def run_replay(group: dict, dest: Path, *, model: str | None = REPLAY_MODEL,
               **options) -> dict:
    """复用生产任务卡和格式校验；漏传模型时走回放默认模型，不继承生产路由。"""
    facts, reasons = load_replay_context(dest)
    target = group["target"]
    prompt = judge_agent.render_task_card(
        f"{target}.page", target, reasons or [f"回放 {group['old']} → {group['new']}"],
        workdir=dest, facts=facts)
    answer = judge_agent.run_pi(dest, prompt=prompt, model=model or REPLAY_MODEL,
                                review=True, **options)
    if validate.validate(answer):
        raise ValueError("回放答案未通过格式校验")
    return answer


def main() -> int:
    parser = argparse.ArgumentParser(description=f"历史回放模型 {REPLAY_MODEL}，只准备材料请使用 --build")
    parser.add_argument("--data-dir", default=os.environ.get("PIPELINE_DATA_DIR", "/var/lib/deepseek-pipeline"))
    parser.add_argument("--target", default="platform")
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--to", dest="end", required=True)
    parser.add_argument("--out", default=str(replay_retention.DEFAULT_ROOT))
    parser.add_argument("--build", action="store_true", help="只落目录，不跑 judge_agent")
    parser.add_argument("--run", action="store_true", help="落目录并跑 judge_agent")
    parser.add_argument("--timeout", type=float, default=0.0,
                        help="单组等待上限；0=不设自动上限（默认），>0 才按秒限时")
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    prepare_output(Path(args.out), data_dir)
    event_id = _output_name(args.target, args.start, args.end)
    dest = replay_retention.destination(Path(args.out), event_id)
    group = {"target": args.target, "old": args.start, "new": args.end}
    with replay_retention.tracking(dest, group) as track:
        metadata = build_replay(group, dest, data_dir, staging_ready=track)
        if metadata is None:
            print("两版没有可比对的文件")
            return 1
        unpaired_count = len(metadata["unpaired"])
        print(f"工作目录：{dest}")
        for item in metadata["files"]:
            print(f"  {item['name']}: {item['old_lines']}→{item['new_lines']} 行，"
                  f"{item['hunks']} 处差异，formatter={item['formatter']}"
                  + (f"，告警：{item['warnings']}" if item["warnings"] else ""))
        if unpaired_count:
            print(f"  未配对原文（仅供核对）：{unpaired_count} 个，清单见 unpaired.txt")
        print(f"  full.diff：{(dest / 'full.diff').stat().st_size} 字节；"
              f"导航.md：{(dest / judge_agent.NAV_NAME).stat().st_size} 字节")

        if args.build and not args.run:
            replay_retention.register(dest, group, {}, built_only=True)
            print("已落目录（--build）。加 --run 才会真的启动 judge_agent。")
            return 0

        answer = run_replay(group, dest, unit=f"judge-{event_id.lower()}",
                            timeout=args.timeout, model=REPLAY_MODEL)
        result = {"requested_model": REPLAY_MODEL, "level": answer["level"],
                  "answer_written": True}
        replay_retention.register(dest, group, result)
        print(json.dumps(answer, ensure_ascii=False, indent=2)[:4000])
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
