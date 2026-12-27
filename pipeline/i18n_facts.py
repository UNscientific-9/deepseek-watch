"""语言包事实索引：把 webpack 运行时清单里的「块号 → 语言包 URL」解出来。

为什么需要这一层：Harness / 官网这类 Next.js 站点的中英文案**不在页面 HTML 里**，
而在几个懒加载 chunk 的 JSON 模块里：

    (self.webpackChunk_N_E=self.webpackChunk_N_E||[]).push([[1486],{11486:function(e){
    e.exports=JSON.parse('{"Index":{"harnessNavDownload":"下载桌面版",...}}')}}])

文件名带内容哈希（`1486.b8f314c74e58b05c.js`），哈希表在 webpack 运行时的 `p.u` 里，
所以「先解运行时清单、再按块号取地址」才能拿到用户真正看到的中英文原文。

这一层只做**事实**，不做任何判断（2026-12-10 用户拍板的方向）：

    - 产出只有三样：块号、URL、原文文件路径。原文进证据目录，按版本留存，
      变化由 full.diff 自然体现——不拆 key、不比 key、不数「哪句话变了」、
      不判级别（这些都在 2026-12-10 的 i18n_packs.py 里，已随抽取层一起删掉）。
    - 解不出清单、块号不在清单里、抓取失败：返回缺口说明，调用方按「未核对」
      处理，**绝不能当成「没有变化」**（D24）。

纯函数：不联网、不读库、不写盘，可以单独跑测试。
"""

from __future__ import annotations

import re

# webpack 运行时里的「逻辑块号 : 值」。两类值混在同一个对象里：
#   - 内容哈希 16 位十六进制（`1486:"b8f314c74e58b05c"`）；
#   - 改名后的块名 8 位（`891:"0196bd61"`，Next.js 用数字开头的短名替代块号）。
# 按长度区分这两类（旧 webwatch.i18n_packs 的实测口径，换打包器要重新核对）。
_PAIR_RE = re.compile(r'(\d+)\s*:\s*"([0-9a-f]{8,16})"')
# 名字是 8 位、内容哈希是 12 位以上：分界取 12，留出 10~11 位的兼容空间。
_HASH_MIN_LEN = 12

# 语言包原文在证据目录里的相对路径前缀。
INDEX_REL = "i18n/index.json"
_PACK_DIR = "i18n/"


def is_webpack_runtime(url: str) -> bool:
    """这个脚本是不是 webpack 运行时（块号 → 文件名 的清单在这）。

    Next.js 把它单独打成一个 `webpack-<hash>.js`：页面里 21 个脚本只有它带清单，
    其余 chunk 里没有 `p.u` 映射。
    """
    name = (url or "").rsplit("/", 1)[-1].lower()
    return name.startswith("webpack-") or name.startswith("webpack.")


def chunk_urls(webpack_text: str, webpack_url: str) -> dict[str, str]:
    """块号 → 静态文件地址；解不出来返回空字典。

    地址按「运行时所在目录 + 块名 + 内容哈希 + .js」拼。为什么用运行时所在目录当
    基址：Next.js 把运行时和 chunk 放在同一个 `static/chunks/` 目录里（实测
    `/_next/static/chunks/webpack-xxx.js` 与 `/_next/static/chunks/1486.xxx.js`），
    而 `p.u` 里的前缀（`"static/chunks/"`）与目录名重复，直接用目录反而对得上。

    少数块会被改名（`891:"0196bd61"`）：改名表里的短名替换块号，拼进文件名。
    """
    base = (webpack_url or "").rsplit("/", 1)[0] + "/"
    names: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for chunk_id, value in _PAIR_RE.findall(webpack_text or ""):
        if len(value) >= _HASH_MIN_LEN:
            hashes[chunk_id] = value
        else:
            names[chunk_id] = value
    out: dict[str, str] = {}
    for chunk_id, digest in hashes.items():
        name = names.get(chunk_id) or chunk_id
        out[chunk_id] = base + name + "." + digest + ".js"
    return out


def evidence_rel(chunk_id: str) -> str:
    """语言包原文在证据里的相对路径：块号即身份。

    文件名里的内容哈希每轮都变，不能拿来当路径（一改就成了「新增文件 + 删除文件」，
    模型看不到「同一份语言包变了什么」）；块号跨构建稳定，拿它当路径最稳。
    """
    return _PACK_DIR + str(chunk_id or "").strip() + ".js"


def resolve(chunk_map: dict[str, str],
            packs: object) -> tuple[list[dict], list[str]]:
    """块号表 + 配置里的块号 → 语言包条目；缺块号的记进 gaps。

    packs 是 `((块号, 人话名), ...)` 这类可迭代结构。返回：

    - entries：[{"chunk": "1486", "label": "Harness 中文", "url": "https://…"}]
    - gaps：解不出来的块号说明（调用方必须报成「未核对」，不许静默跳过）
    """
    entries: list[dict] = []
    gaps: list[str] = []
    for item in packs or ():
        try:
            chunk_id, label = item
        except (TypeError, ValueError):
            continue
        key = str(chunk_id or "").strip()
        name = str(label or "").strip() or key
        if not key:
            continue
        url = str((chunk_map or {}).get(key) or "").strip()
        if not url:
            gaps.append(name + "（块号 " + key + " 不在运行时清单里）")
            continue
        entries.append({"chunk": key, "label": name, "url": url})
    return entries, gaps


def index_payload(entries: list[dict], runtime_url: str) -> dict:
    """事实索引：块号 → 人话名 → URL → 原文文件路径。

    只列这三样，不写「哪句话变了」：模型拿着这张表就能去 old/ new/ 里读原文，
    看哪儿、看多少由它自己定。
    """
    rows = []
    for entry in entries or ():
        chunk_id = str(entry.get("chunk") or "").strip()
        if not chunk_id:
            continue
        rows.append({
            "chunk": chunk_id,
            "label": str(entry.get("label") or ""),
            "url": str(entry.get("url") or ""),
            "path": evidence_rel(chunk_id),
        })
    rows.sort(key=lambda row: (len(row["chunk"]), row["chunk"]))
    return {"runtime": str(runtime_url or ""), "packs": rows}
