#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""docwatch.collect.text —— 页面正文抽取与段落级 diff。

这两个能力原本写在 v1 的 `docwatch/watch_docs.py` 里，v2 一直在 import 复用。
v1 整体下线后，只把这几个纯函数原样搬到这里，行为逐字保持一致：
    - extract_page(html) -> (title, lines)
    - diff_lines(old, new) -> [{kind, before, after}]
    - content_hash(lines) -> sha256
"""

from __future__ import annotations

import difflib
import hashlib
import html as html_mod
import re

# 归一化阶段直接丢掉的行（页脚 / 时间戳 / 导航噪音）
NOISE_PATTERNS = (
    re.compile(r"^最后更新(于)?\s*[:：]?\s*\d"),
    re.compile(r"^last updated", re.I),
    re.compile(r"^(©|\(c\)|copyright)", re.I),
    re.compile(r"^(版权所有|版权)", re.I),
    re.compile(r"^(上一页|下一页|编辑此页|edit this page|previous|next)\s*$", re.I),
    re.compile(r"^(本页目录|on this page|目录)\s*$", re.I),
    re.compile(r"^(搜索|search|登录|log ?in|sign ?up|注册)\s*$", re.I),
    # 文档站自身的 UI 按钮 / 提示条，稳定但无意义
    re.compile(r"^复制 ?(markdown|代码|链接)?"),
    re.compile(r"^打开 ?(markdown|代码)"),
    re.compile(r"^(跳到主要内容|skip to main content|回到顶部)$", re.I),
    re.compile(r"^(本页总览|table of contents)$", re.I),
    re.compile(r"\|\s*deepseek api docs\s*$", re.I),
)

# ---------------------------------------------------------------- 正文抽取

_BLOCK_RE = re.compile(
    r"(?is)</?(p|div|br|li|tr|h[1-6]|section|article|pre|blockquote|td|th|dt|dd|table|ul|ol)[^>]*>"
)
_DROP_RE = re.compile(
    r"(?is)<(script|style|nav|header|footer|aside|svg|noscript|iframe|form)[^>]*>.*?</\1>"
)
_COMMENT_RE = re.compile(r"(?s)<!--.*?-->")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_ARTICLE_RE = re.compile(r"(?is)<article[^>]*>(.*?)</article>")
_MAIN_RE = re.compile(r"(?is)<main[^>]*>(.*?)</main>")
_TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_H1_RE = re.compile(r"(?is)<h1[^>]*>(.*?)</h1>")


def _plain_text(fragment: str) -> str:
    text = _TAG_RE.sub(" ", fragment)
    text = html_mod.unescape(text)
    text = text.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "")
    return re.sub(r"\s+", " ", text).strip()


def _lines_from(fragment: str) -> list[str]:
    """把一段 HTML 变成「干净的正文段落列表」。"""
    text = _COMMENT_RE.sub(" ", fragment)
    text = _DROP_RE.sub(" ", text)
    text = _BLOCK_RE.sub("\n", text)
    text = _TAG_RE.sub(" ", text)
    text = html_mod.unescape(text)
    text = text.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "")

    lines: list[str] = []
    for raw in text.split("\n"):
        line = re.sub(r"[ \t\u00a0]+", " ", raw).strip()
        if len(line) < 2:
            continue
        if any(p.search(line) for p in NOISE_PATTERNS):
            continue
        if not re.search(r"[\w\u4e00-\u9fff]", line):
            continue
        if lines and lines[-1] == line:
            continue
        lines.append(line)
    return lines


def extract_page(html: str) -> tuple[str, list[str]]:
    """返回 (标题, 正文段落列表)。

    页面上可能有好几个 <article>（卡片、相关阅读），所以把 <article> / <main> / 整页
    都试一遍，取正文最长的那个 —— 比「抓第一个 article」稳得多。
    """
    title = ""
    m = _TITLE_RE.search(html)
    if m:
        title = _plain_text(m.group(1))
    if not title:
        m = _H1_RE.search(html)
        title = _plain_text(m.group(1)) if m else ""
    title = re.sub(r"\s*[|｜]\s*DeepSeek.*$", "", title).strip()

    best: list[str] = []
    best_len = 0
    for frag in [m.group(1) for m in _ARTICLE_RE.finditer(html)] + \
                [m.group(1) for m in _MAIN_RE.finditer(html)] + [html]:
        lines = _lines_from(frag)
        size = sum(len(x) for x in lines)
        if size > best_len:
            best, best_len = lines, size
    return title, best


def content_hash(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 比对

def diff_lines(old: list[str], new: list[str]) -> list[dict]:
    """段落级差异，返回 [{kind, before, after}]。"""
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    out: list[dict] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        before, after = old[i1:i2], new[j1:j2]
        if tag == "replace":
            out.append({"kind": "change", "before": before, "after": after})
        elif tag == "delete":
            out.append({"kind": "del", "before": before, "after": []})
        else:
            out.append({"kind": "add", "before": [], "after": after})
    return out
