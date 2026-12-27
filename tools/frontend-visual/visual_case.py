#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令生成「页面可见改动」的前后截图对照。

流程：还原两个 bundle_mirror 快照 → 本地静态服务 + Playwright 截图 → 拼三段式对照图
→ 写 report.md / report.json。默认静态 SSR 页面（关闭 JS）；Chat / Platform 这类
需要 mock 数据的页面用 --mode scenario --scenario chat-home。

用法：
    python tools/frontend-visual/visual_case.py \
      --before .tmp/bundle-replay/snapshots/homepage/old \
      --after .tmp/bundle-replay/snapshots/homepage/new \
      --case homepage-title --title "首页主标题"

    python tools/frontend-visual/visual_case.py \
      --before ... --after ... --case chat-home \
      --mode scenario --scenario chat-home --host 127.0.0.1

输出目录默认 .tmp/visual/<日期>-<站点>-<用例>/，包含 before.png、after.png、
compare.png、report.md、report.json 和还原后的 site/ 目录。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

VISUAL_DIR = Path(__file__).resolve().parent
if str(VISUAL_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_DIR))

import compare_shots  # noqa: E402
import snapshot_site  # noqa: E402

SHOT_SCRIPT = VISUAL_DIR / "shot.cjs"


def _slug(value: str, fallback: str = "case") -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "-", value.strip())
    cleaned = cleaned.strip("-._")
    return cleaned or fallback


def _site_name(meta: dict) -> str:
    host = str(meta.get("page_host") or "").strip()
    if not host:
        return "site"
    if host.startswith("www."):
        host = host[4:]
    return _slug(host.replace(".", "-"), "site")


def _peek_meta(source: Path) -> dict:
    """构建前先从 manifest 里读页面地址，用来命名默认输出目录。"""
    try:
        manifest_path = snapshot_site._candidate_manifests(source)[0]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        url = str(manifest.get("final_url") or manifest.get("url") or "")
        return {"page_url": url, "page_host": (urlsplit(url).hostname or "")}
    except Exception:
        return {}


def _run_shot(args, snapshot_dir: Path, out_dir: Path, name: str, host: str) -> Path:
    command = [
        args.node,
        str(SHOT_SCRIPT),
        "--snapshot", str(snapshot_dir),
        "--out", str(out_dir),
        "--name", name,
        "--host", host,
        "--viewport", args.viewport,
        "--theme", args.theme,
    ]
    if args.mode == "scenario":
        if args.scenario_file:
            command.extend(["--scenario-file", args.scenario_file])
        else:
            command.extend(["--scenario", args.scenario])
    else:
        command.append("--static")
    # PLAYWRIGHT_MODULE / BROWSER_PATH 由调用方环境提供（subprocess 默认继承）；
    # 不写死本机路径，也不重复拷一份环境。
    completed = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise SystemExit("截图失败（%s）：\n%s" % (" ".join(command), detail))
    stdout = completed.stdout.strip()
    start = stdout.rfind("{")
    if start < 0:
        raise SystemExit("截图脚本没有返回 JSON：\n" + stdout)
    try:
        payload = json.loads(stdout[start:])
    except json.JSONDecodeError as error:
        raise SystemExit("截图脚本输出无法解析：%s\n%s" % (error, stdout))
    outputs = payload.get("outputs") or []
    if not outputs or not Path(outputs[0]).is_file():
        raise SystemExit("截图脚本没有产出图片：\n" + stdout)
    return Path(outputs[0])


def _write_report(out_dir: Path, meta: dict, result: dict, args) -> None:
    lines = [
        "# " + (args.title or args.case),
        "",
        "- 用例：%s" % args.case,
        "- 页面：%s" % meta.get("page_url", ""),
        "- 视口：%s，主题：%s" % (args.viewport, args.theme),
        "- 模式：%s" % ("静态快照（关闭 JS）" if args.mode == "static" else "场景 mock：" + (args.scenario_file or args.scenario)),
        "- 像素差异：%.2f%%（%d 处变化）" % (
            (result.get("diff_ratio") or 0) * 100, len(result.get("regions") or []),
        ),
        "",
        "![前后对照](compare.png)",
        "",
        "- before.png：改动前",
        "- after.png：改动后",
        "- compare.png：三段式对照图（整页位置 + 变化区域放大）",
        "",
        "> 截图只作直观凭证，不参与流水线抽取、规则判级和 AI 判读。",
        "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
    report = {
        "case": args.case,
        "title": args.title,
        "mode": args.mode,
        "scenario": args.scenario,
        "scenario_file": args.scenario_file,
        "viewport": args.viewport,
        "theme": args.theme,
        "page_url": meta.get("page_url"),
        "page_host": meta.get("page_host"),
        "before_snapshot": str(args.before),
        "after_snapshot": str(args.after),
        "before": str(out_dir / "before.png"),
        "after": str(out_dir / "after.png"),
        "compare": str(out_dir / "compare.png"),
        "diff_ratio": result.get("diff_ratio"),
        "regions": result.get("regions"),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="一键生成页面可见改动的前后截图对照")
    parser.add_argument("--before", required=True, help="改动前快照目录或 manifest.json")
    parser.add_argument("--after", required=True, help="改动后快照目录或 manifest.json")
    parser.add_argument("--case", default="visual", help="用例名，用于输出目录和报告")
    parser.add_argument("--title", default="", help="对照图标题")
    parser.add_argument("--subtitle", default="", help="对照图副标题")
    parser.add_argument("--mode", choices=("static", "scenario"), default="static")
    parser.add_argument("--scenario", default="", help="--mode scenario 时的场景名")
    parser.add_argument("--scenario-file", default="", help="--mode scenario 时的外部场景 JSON 路径（与 --scenario 二选一）")
    parser.add_argument("--host", default="", help="截图页面使用的本地主机名；Platform 用 localhost")
    parser.add_argument("--viewport", default="1280x1000", help="1280x1000 或 desktop/mobile")
    parser.add_argument("--theme", default="light", choices=("light", "dark"))
    parser.add_argument("--layout", choices=("auto", "side", "stack"), default="auto")
    parser.add_argument("--max-regions", type=int, default=3)
    parser.add_argument("--padding", type=int, default=None)
    parser.add_argument("--out", default="", help="输出目录；默认 .tmp/visual/<日期>-<站点>-<用例>")
    parser.add_argument("--node", default=shutil.which("node") or shutil.which("nodejs") or "node",
                        help="Node.js 可执行文件")
    parser.add_argument("--skip-build", action="store_true", help="前后目录已经是还原后的静态站点")
    parser.add_argument("--skip-capture", action="store_true", help="复用输出目录里已有的 before.png/after.png")
    args = parser.parse_args()

    if args.mode == "scenario" and not args.scenario and not args.scenario_file:
        raise SystemExit("--mode scenario 需要同时传 --scenario 或 --scenario-file")
    if args.scenario and args.scenario_file:
        raise SystemExit("--scenario 与 --scenario-file 只能二选一")
    if not SHOT_SCRIPT.is_file():
        raise SystemExit("缺少 shot.cjs：" + str(SHOT_SCRIPT))

    before_source = Path(args.before).resolve()
    after_source = Path(args.after).resolve()
    now = datetime.now()
    peeked = _peek_meta(before_source) or _peek_meta(after_source)
    if args.out:
        out_dir = Path(args.out).resolve()
    else:
        out_dir = (
            Path.cwd() / ".tmp" / "visual" /
            (now.strftime("%Y%m%d") + "-" + _site_name(peeked) + "-" + _slug(args.case))
        )
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.skip_build:
        before_site = before_source
        after_site = after_source
        render_file = before_site / "render.json"
        render = json.loads(render_file.read_text(encoding="utf-8")) if render_file.is_file() else {}
        site_meta = {"page_url": render.get("page_url", ""), "page_host": render.get("page_host", "")}
    else:
        before_site = out_dir / "site" / "before"
        after_site = out_dir / "site" / "after"
        before_meta = snapshot_site.build(before_source, before_site)
        after_meta = snapshot_site.build(after_source, after_site)
        site_meta = after_meta or before_meta

    scenario_name = args.scenario or Path(args.scenario_file).stem
    host = args.host or ("localhost" if scenario_name.startswith("platform") else "127.0.0.1")

    if args.skip_capture:
        before_png = out_dir / "before.png"
        after_png = out_dir / "after.png"
        if not before_png.is_file() or not after_png.is_file():
            raise SystemExit("--skip-capture 需要输出目录里已有 before.png / after.png")
    else:
        before_png = _run_shot(args, before_site, out_dir / "shots", "before", host)
        after_png = _run_shot(args, after_site, out_dir / "shots", "after", host)
        # 统一拷到输出根目录，报告与后续拼图只依赖固定文件名。
        shutil.copyfile(before_png, out_dir / "before.png")
        shutil.copyfile(after_png, out_dir / "after.png")
        before_png = out_dir / "before.png"
        after_png = out_dir / "after.png"

    result = compare_shots.make_compare(
        before_png, after_png, out_dir / "compare.png",
        title=args.title, subtitle=args.subtitle,
        layout=args.layout, max_regions=args.max_regions, padding=args.padding,
        meta={"case": args.case, "viewport": args.viewport, "mode": args.mode},
    )
    _write_report(out_dir, site_meta, result, args)
    print(json.dumps({
        "out": str(out_dir),
        "compare": str(out_dir / "compare.png"),
        "report": str(out_dir / "report.md"),
        "diff_ratio": result.get("diff_ratio"),
        "regions": result.get("regions"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
