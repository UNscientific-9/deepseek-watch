#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 bundle_mirror 快照还原成可直接静态打开/截图的目录。

用法：
    python tools/frontend-visual/snapshot_site.py --snapshot <manifest.json 或快照目录> --out <输出目录>

快照来自 webwatch.bundle_mirror（manifest.json + blobs/）。还原规则：
  - 页面主站资源按 URL 路径放到输出根目录，例如 /_next/static/...；
  - 其他域名的资源放到 /_external/<host>/...；
  - HTML / CSS 里的绝对 URL 改写成本地路径，根相对路径原样保留；
  - 页面写成 index.html，配合任意静态服务器即可打开。

只处理本地文件，不联网、不写快照目录。截图时建议关闭 JS（只保留服务端渲染），
详见 tools/frontend-visual/README.md。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

TEXT_SUFFIXES = {".html", ".htm", ".css"}


def _candidate_manifests(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    exact = path / "manifest.json"
    if exact.is_file():
        return [exact]
    return sorted(path.glob("**/manifest.json"))


def _find_root(manifest_path: Path, files: list[dict]) -> Path:
    """blob 路径相对于快照根目录；从 manifest 所在目录往上找。"""
    sample = next((item.get("blob") for item in files if item.get("blob")), "")
    if not sample:
        raise SystemExit("manifest 里没有 blob 文件，无法还原：" + str(manifest_path))
    for parent in manifest_path.parents:
        if (parent / str(sample)).is_file():
            return parent
    raise SystemExit("找不到快照根目录（blob 不在 manifest 的上级目录里）：" + str(manifest_path))


def _page_html_path(snap_dir: Path, manifest: dict) -> Path:
    page = manifest.get("page") if isinstance(manifest.get("page"), dict) else {}
    name = str(page.get("page_html") or "page.html")
    candidate = snap_dir / name
    if candidate.is_file():
        return candidate
    blob = str(page.get("page_html_blob") or "")
    if blob:
        root = _find_root(snap_dir / "manifest.json", list(manifest.get("files") or []))
        candidate = root / blob
        if candidate.is_file():
            return candidate
    raise SystemExit("快照里没有页面 HTML：" + str(snap_dir))


def _local_rel(url: str, page_host: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = unquote(parts.path or "/")
    if host == page_host.lower():
        rel = path.lstrip("/") or "index.html"
    else:
        rel = "_external/" + host + "/" + path.lstrip("/")
    # 快照 URL 来自远端页面，仍然拒绝 ..，避免写到输出目录之外。
    if ".." in Path(rel).parts:
        raise SystemExit("快照 URL 含路径穿越，拒绝还原：" + url)
    return rel


def _url_map(manifest: dict, page_host: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in manifest.get("files") or []:
        url = str(item.get("url") or "")
        if not url or not item.get("blob"):
            continue
        mapping[url] = "/" + _local_rel(url, page_host).replace("\\", "/")
    return mapping


def _rewrite(text: str, mapping: dict[str, str]) -> str:
    """一次性替换全部 URL。

    URL 可能互为前缀（一个承载另一个的查询串），所以按长度降序拼成 alternation，
    正则从左到右匹配时最长者先命中，与逐个 str.replace 的结果一致。
    """
    if not mapping:
        return text
    pattern = re.compile("|".join(
        re.escape(url) for url in sorted(mapping, key=len, reverse=True)))
    return pattern.sub(lambda match: mapping[match.group(0)], text)


def build(snapshot: Path, out_dir: Path) -> dict:
    candidates = _candidate_manifests(snapshot)
    if not candidates:
        raise SystemExit("找不到 manifest.json：" + str(snapshot)
                         + "（--snapshot 要指向快照目录）")
    manifest_path = candidates[0]
    snap_dir = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    final_url = str(manifest.get("final_url") or manifest.get("url") or "")
    page_host = (urlsplit(final_url).hostname or "").lower()
    if not page_host:
        raise SystemExit("manifest 缺少 final_url / url，无法确定页面主站：" + str(manifest_path))
    root = _find_root(manifest_path, list(manifest.get("files") or []))
    mapping = _url_map(manifest, page_host)

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    for item in manifest.get("files") or []:
        url = str(item.get("url") or "")
        blob = str(item.get("blob") or "")
        if not url or not blob:
            continue
        source = root / blob
        if not source.is_file():
            continue
        dest = out_dir / _local_rel(url, page_host)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.suffix.lower() in TEXT_SUFFIXES:
            text = source.read_bytes().decode("utf-8", "replace")
            dest.write_text(_rewrite(text, mapping), encoding="utf-8")
        else:
            shutil.copyfile(source, dest)
        copied += 1

    html_path = _page_html_path(snap_dir, manifest)
    html = html_path.read_bytes().decode("utf-8", "replace")
    (out_dir / "index.html").write_text(_rewrite(html, mapping), encoding="utf-8")

    meta = {
        "source_manifest": str(manifest_path),
        "page_url": final_url,
        "page_host": page_host,
        "files_copied": copied,
        "entry": "index.html",
    }
    (out_dir / "render.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return meta


def main() -> int:
    parser = argparse.ArgumentParser(description="把 bundle_mirror 快照还原成静态页面目录")
    parser.add_argument("--snapshot", required=True, help="manifest.json 或包含 manifest.json 的目录")
    parser.add_argument("--out", required=True, help="输出目录")
    args = parser.parse_args()
    meta = build(Path(args.snapshot), Path(args.out))
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
