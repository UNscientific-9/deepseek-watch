"""监控清单命令行：check / list / probe。"""
from __future__ import annotations

import argparse
import sys

from .loader import CatalogError


def _counts() -> tuple[int, int, int, int]:
    from pipeline import config
    docs = config.task("docs.pages")
    app = config.task("app.versions")
    desktop = config.task("harness.desktop")
    return (len(docs.get("extra_pages") or ()), len(docs.get("exclude_pages") or ()),
            len(app.get("channels") or ()), len(desktop.get("feeds") or ()))


def _check() -> int:
    extra, excluded, channels, feeds = _counts()
    print(f"清单校验通过：页面额外 {extra} 个 / 排除 {excluded} 个；"
          f"App 渠道 {channels} 个；桌面 feed {feeds} 个")
    return 0


def _list(task_id: str = "") -> int:
    from pipeline import config
    for _sid, task in config.ALL_TASKS:
        if task_id and task["id"] != task_id:
            continue
        print(f"{task['id']}\t{task['label']}")
        if task["id"] == "docs.pages":
            for url in task.get("extra_pages") or ():
                print(f"  extra\t{url}")
            for url in task.get("exclude_pages") or ():
                print(f"  exclude\t{url}")
        elif task["id"] == "app.versions":
            for channel in task.get("channels") or ():
                print(f"  {channel['platform']}/{channel['channel']}\t"
                      f"{channel.get('label', channel['channel'])}\t{channel['url']}")
        elif task["id"] == "harness.desktop":
            for platform, channel, url in task.get("feeds") or ():
                print(f"  {platform}/{channel}\t{url}")
    return 0


def _probe(task_id: str, platform: str, channel: str) -> int:
    from pipeline import compare, config, fetch
    task = config.task(task_id)
    selected = None
    for item in task.get("channels") or ():
        if item["platform"] == platform and item["channel"] == channel:
            selected = item
            break
    if selected is None:
        print(f"找不到渠道：{task_id} {platform}/{channel}", file=sys.stderr)
        return 1
    method = str(selected.get("method") or "GET").upper()
    retries = int(selected.get("retries", config.FETCH_RETRIES))
    backoff = float(selected.get("backoff", 1.0))
    try:
        if method == "HEAD":
            response = fetch.head_with_retry(
                selected["url"], allowed_hosts=task["allowed_hosts"],
                retries=retries, backoff=backoff)
        else:
            response = fetch.fetch_with_retry(
                selected["url"], allowed_hosts=task["allowed_hosts"],
                accept=fetch.ACCEPT_ANY, retries=retries, backoff=backoff)
    except fetch.FetchError as exc:
        print(f"试抓失败：{exc}", file=sys.stderr)
        return 1
    version = ""
    if method != "HEAD":
        version = compare.extract_app_version(
            response.text, selected.get("version_pattern") or "")
    released = compare.extract_app_release_day(
        response.text, selected, version, response=response)
    shown_version = "（HEAD 渠道，无版本号）" if method == "HEAD" else (version or "（未抽出）")
    print(f"status={response.status} bytes={len(response.body)} "
          f"version={shown_version} released_at={released or '（未认出）'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline.monitoring")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="校验清单并输出来源数量")
    list_parser = sub.add_parser("list", help="列出清单里的条目")
    list_parser.add_argument("--task", default="")
    probe_parser = sub.add_parser("probe", help="按清单 URL 试抓一个 App 渠道")
    probe_parser.add_argument("--task", default="app.versions")
    probe_parser.add_argument("--platform", required=True)
    probe_parser.add_argument("--channel", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            return _check()
        if args.command == "list":
            return _list(args.task)
        if args.command == "probe":
            return _probe(args.task, args.platform, args.channel)
    except CatalogError as exc:
        print(f"监控清单错误：{exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
