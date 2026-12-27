#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取一个页面的完整前端包快照，供前后截图对照使用。

用法：
    python tools/frontend-visual/capture_snapshot.py \
      --url https://www.deepseek.com/zh/ \
      --source homepage --label 官网首页 --root .tmp/frontend-bundles

说明：这是本机/验收用的轻量入口，复用 webwatch.bundle_mirror 的抓取与镜像逻辑；
只用于公开页面，带登录态的 Chat / Platform 请使用已有快照，不要在这里登录。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 旧链路退役预留（2026-12-06）：webwatch/ 删掉后不能在 import 期炸掉。
try:
    from webwatch.bundle_mirror import format_snapshot_summary, snapshot  # noqa: E402
    _LEGACY_AVAILABLE = True
except ModuleNotFoundError:  # 旧链路已退役
    _LEGACY_AVAILABLE = False
    LEGACY_RETIRED_MESSAGE = (
        "tools/frontend-visual/capture_snapshot 依赖旧链路 webwatch/bundle_mirror，"
        "该模块已随旧链路退役；需要快照时请改用 pipeline 的前端证据仓库。"
    )


def main() -> int:
    if not _LEGACY_AVAILABLE:
        print(LEGACY_RETIRED_MESSAGE, file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="抓取页面完整前端包快照")
    parser.add_argument("--url", required=True, help="公开页面 URL（https）")
    parser.add_argument("--source", default="homepage", help="快照来源标识，默认 homepage")
    parser.add_argument("--label", default="", help="显示名称，默认用 URL")
    parser.add_argument("--root", default=".tmp/frontend-bundles", help="快照根目录")
    parser.add_argument("--workers", type=int, default=4, help="并发下载数")
    parser.add_argument("--snapshot-id", default="", help="手动指定快照 id（调试用）")
    args = parser.parse_args()
    target = {
        "url": args.url,
        "source": args.source,
        "label": args.label or args.url,
    }
    result = snapshot(
        target,
        Path(args.root),
        workers=max(1, args.workers),
        snapshot_id=args.snapshot_id or None,
    )
    summary = result.get("summary") or {}
    print(format_snapshot_summary(summary))
    if result.get("exit_code"):
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return int(result["exit_code"])
    print(json.dumps({"snapshot_dir": str(result.get("snapshot_dir") or ""), "summary": summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
