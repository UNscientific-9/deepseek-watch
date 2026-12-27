"""确定性终审：只有「数据不在页面 diff 里」的四类事件不交给模型。

  - 模型指纹变化（_fingerprint_answer）：数据来自指纹接口，页面 diff 里没有；
  - 直接事件（direct_answer）：GitHub Release / npm / 提交 / 桌面端 / 模型目录 /
    价格页版本 / 余额 / App 版本，数据来自外部接口，同样不在 diff 里。

其余一律交给 agent 判读（2026-12-10 用户拍板）。原先「只有原始哈希变化」的
0 级固定答案已删：那件事模型读 diff 自己能判断，代码预设「这是噪音」反而会漏掉
归一化没覆盖到的真实变化。

级别不靠代码判：直接事件的级别由信号种类（_KIND_FLOOR）抬起来，指纹固定按 3 级，
调用方传进来的基准级别通常是 0（「尚未判读」的占位）。
"""

from __future__ import annotations

import re

from . import levels, validate
from .judge_base import _clip, _dedup_strings


def _is_fingerprint_package(package: dict) -> bool:
    """模型指纹变化不交给 AI：换模型是最重要的 3 级事件，不能有被判 0 的可能。"""
    if str(package.get("source") or "") != "fingerprint":
        return False
    signals = package.get("signals")
    if not isinstance(signals, list):
        return False
    return any(isinstance(signal, dict)
               and str(signal.get("kind") or "") == "fingerprint_change"
               for signal in signals)


# 指纹事件的结论是固定文案（这条链路不调模型）：说清性质（后端指纹变了）、变化面
# （哪些模型、价格与计费没变）与边界（指纹不是对外契约）。字数落在 80~220 的校验区间内。
_FINGERPRINT_CONCLUSION = (
    "这是一次模型指纹变化：接口返回的 system_fingerprint 与上一轮不同，"
    "说明后端可能切换了模型或推理配置。变化面限于指纹采样记录里列出的模型，"
    "具体变化以证据中的采样记录为准。"
    "指纹是后端内部标识，不构成对外的硬约束，但它是判断当前实际在跑哪个模型的直接证据。"
)


def _fingerprint_answer(package: dict, rule_level: int) -> dict:
    """指纹事件的确定性终审：不调用模型，直接按固定级别生成可发布文案。

    级别固定 3 级（fingerprint_change 就是「后端换模型」）：调用方传 0 也兜底到 3 级，
    确保最重要的这类事件不会被静默成噪音。
    """
    signals = [signal for signal in package.get("signals") or []
               if isinstance(signal, dict)
               and str(signal.get("kind") or "") == "fingerprint_change"]
    points: list[str] = []
    evidence: list[dict[str, str]] = []
    sections: list[dict[str, str]] = []
    impacts: list[str] = []
    subjects: list[str] = []
    for signal in signals:
        detail = str(signal.get("detail") or "").strip()
        if not detail:
            before = str(signal.get("before") or "").strip()
            after = str(signal.get("after") or "").strip()
            detail = "模型指纹发生变化"
            if before or after:
                detail += "：" + before[:16] + "… → " + after[:16] + "…"
        point = "模型指纹变化：" + detail
        subject = _fingerprint_subject(detail)
        points.append(point)
        subjects.append(subject)
        # 逐项分析：一条省流对应一段，条数必须一致（口径 D34 2026-12-03 版）。
        # 标题写主体（模型名），正文补一句「指纹变化意味着什么」，读者不必懂 fingerprint。
        sections.append({
            "title": subject,
            "text": detail + "。指纹变化通常意味着后端模型或推理配置发生了切换，"
                             "价格与计费口径不随指纹变化直接调整。",
        })
        impacts.append(subject + " 的调用方需复核输出与计费口径")
        evidence.append({
            "claim": "模型指纹发生变化",
            "quote": detail,
            "locator": "fingerprint.fp",
        })
    if not points:
        points = ["模型指纹发生变化（详见证据）"]
        subjects = ["模型指纹采样记录"]
        sections = [{
            "title": "模型指纹采样记录",
            "text": "检测到模型指纹发生变化，指纹变化通常意味着后端模型或推理配置发生了切换。",
        }]
        impacts = ["使用该模型的调用方需复核输出与计费口径"]
        evidence = [{"claim": "模型指纹发生变化",
                     "quote": points[0], "locator": "fingerprint.fp"}]
    level = rule_level if rule_level > levels.LEVEL_NOISE else levels.LEVEL_IMPORTANT
    return {
        "level": level,
        # 标题必须含具体对象：单模型时直接写模型名与指纹前后值，多模型时列出全部模型名。
        "title": (points[0] if len(points) == 1
                  else "模型指纹变化：" + "、".join(_dedup_strings(subjects))),
        "summary_points": points,
        "conclusion": _FINGERPRINT_CONCLUSION,
        "analysis": {"sections": sections},
        "impacts": impacts,
        "evidence": evidence,
        "no_change_check": {"answer": "检测到模型指纹变化，不是无变化。",
                            "basis": ["fingerprint.fp"]},
        "major_topic": {"hit": True, "kind": "新模型",
                        "why": "模型指纹发生变化，可能意味着后端换了模型"},
    }


def _fingerprint_subject(detail: str) -> str:
    """从指纹说明里取模型名当分节标题；取不到时退回采样记录这个主体名。

    compare 生成的 detail 形如「deepseek-chat 指纹 fp_a18b… → fp_v41f…」，
    模型名在前且不含空格；不符合这个形状就不猜，用固定主体名。
    """
    head = detail.split(" 指纹 ", 1)[0].strip()
    if head and len(head) <= 40 and " " not in head:
        return head
    return "模型指纹采样记录"


# ---------------------------------------------------------------- 直接事件
#
# 2026-12-10 用户拍板：GitHub Release / npm / 提交 / 桌面端 / 模型目录 / 价格页版本 /
# 余额 / App 版本这些来源的变化事实由比对层直接给出（signal.detail 就是
# 「新版本 v1.2.3」这类结论），不需要模型再解释。这类事件不调模型，由代码生成
# 可发布文案；model 档（原 deep / light 合并）仍走 AI（见 judge.finalize 的分支）。
#
# 输出必须能过 pipeline.validate.validate：
#   - 省流 1~8 条、每条 5~90 字（按 count_summary_chars 口径）；
#   - 结论 80~500 字；影响与省流一一对应且每条 ≤60 字；
#   - 证据 claim / quote / locator 齐全，quote 必须是 locator 处逐字原文：
#     这里只从 package["texts"] 取原文，绝不自己编。

_TASK_META = {
    "harness.release": {
        "label": "DSH 发版",
        "claim": "官方发版记录",
        "impact": "使用 DSH 的用户可查看新版本说明",
        "section_note": "该记录来自 GitHub Releases，具体更新条目以官方发布说明为准。",
        "conclusion": (
            "这是一次官方发版：GitHub Releases 出现了新的版本记录，说明 DSH 有新的发布内容。"
            "变化面限于发版清单与更新日志本身。"
            "具体版本号与更新条目以证据中的发版记录为准，使用 DSH 的读者可以按版本说明了解本次发布。"),
        "fallback_title": "DSH 发版：新的版本已发布",
    },
    "harness.npm": {
        "label": "DSH npm 版本",
        "claim": "npm 版本记录",
        "impact": "使用 npm 的开发者可升级到新版本",
        "section_note": "该记录来自 npm 注册表，具体版本以官方包信息为准。",
        "conclusion": (
            "这是一次 npm 版本更新：官方包的版本号或发布记录出现了新的变化，"
            "使用 npm 安装 DSH 的开发者可以获取到新的版本。"
            "变化面限于版本号与发布元数据。"
            "具体版本号以证据中的 npm 记录为准，升级前可按官方说明核对兼容性。"),
        "fallback_title": "DSH npm 版本：新的版本号已发布",
    },
    "harness.commits": {
        "label": "DSH 仓库提交",
        "claim": "仓库提交记录",
        "impact": "跟踪 DSH 的读者可查看新提交",
        "section_note": "该记录来自公开代码仓库的提交列表，具体提交以仓库页面为准。",
        "conclusion": (
            "这是一次仓库提交更新：DSH 的公开代码仓库出现了新的提交记录，"
            "说明仓库内容有新的改动进入。变化面限于提交记录本身，"
            "具体提交编号以证据中的仓库记录为准。"),
        "fallback_title": "DSH 仓库：出现新的提交记录",
    },
    "harness.desktop": {
        "label": "DSH 桌面客户端",
        "claim": "桌面客户端发版记录",
        "impact": "桌面端用户可下载安装新版本",
        "section_note": "该记录来自桌面端更新清单，具体安装包以官方下载链接为准。",
        "conclusion": (
            "这是一次桌面客户端发版：DSH 桌面端出现了新的版本记录，并给出了官方下载链接。"
            "变化面限于桌面客户端的版本号与安装包。"
            "具体版本号与下载地址以证据中的发版记录为准，升级前建议关闭正在运行的客户端。"),
        "fallback_title": "DSH 桌面客户端：新的版本已发布",
    },
    "fingerprint.catalog": {
        "label": "模型目录",
        "claim": "模型目录变化记录",
        "impact": "调用方需核对模型可用性",
        "section_note": "该记录来自模型目录接口，具体可用模型以接口返回为准。",
        "conclusion": (
            "这是一次模型目录变化：API 的模型清单出现了新增或下线记录，"
            "说明可调用的模型集合发生了调整。变化面限于模型目录本身，"
            "价格与计费口径本轮以价格页记录为准。具体新增或下线的模型名称以证据中的目录记录为准。"),
        "fallback_title": "模型目录：模型清单出现调整",
    },
    "fingerprint.balance": {
        "label": "API 余额采样",
        "claim": "余额采样记录",
        "impact": "无需处理，本轮只有采样记录",
        "section_note": "该记录来自余额接口的采样，具体数值以接口返回为准。",
        "conclusion": (
            "这是一次 API 余额采样记录：本轮读取了账户余额并写入采样历史，"
            "用于日消耗告警与趋势判断。这条记录本身不构成对外变化，"
            "具体余额数值以证据中的采样记录为准。"),
        "fallback_title": "API 余额采样：出现新的采样记录",
    },
    "app.versions": {
        "label": "手机 App 版本",
        "claim": "应用商店版本记录",
        "impact": "手机端用户可更新到新版本",
        "section_note": "该记录来自应用商店页面，具体版本以商店展示为准。",
        "conclusion": (
            "这是一次手机 App 版本更新：应用商店页面上的版本号出现了新的变化，"
            "说明手机端有新的版本可供更新。变化面限于版本号与商店页面信息，"
            "具体版本号以证据中的应用商店记录为准。"),
        "fallback_title": "手机 App 版本：版本号出现更新",
    },
    "fingerprint.fp": {
        "label": "模型指纹",
        "claim": "模型指纹采样记录",
        "impact": "使用该模型的调用方需复核输出",
        "section_note": "该记录来自模型指纹采样，具体前后值以证据中的采样记录为准。",
        "conclusion": (
            "这是一次模型指纹变化：接口返回的 system_fingerprint 与上一轮不同，"
            "说明后端可能切换了模型或推理配置。变化面限于指纹采样记录里列出的模型，"
            "指纹是后端内部标识，不构成对外的硬约束。"),
        "fallback_title": "模型指纹：采样值出现变化",
    },
}

_GENERIC_META = {
    "label": "来源变更",
    "claim": "来源变更记录",
    "impact": "读者可核对本轮变更记录",
    "section_note": "该记录来自本轮比对信号，具体内容以原始记录为准。",
    "conclusion": (
        "这是一条由代码直接生成的变更记录：来源出现了新的变化信号，"
        "已按规则归档为可发布的变更事件。这条记录不做额外推断，"
        "具体变化内容以证据中的原始记录为准，读者可据此自行核对。"),
    "fallback_title": "来源变更：出现新的变化记录",
}

# 信号种类 -> 直接事件的最低级别。代码不再判级，这张表就是直接事件唯一的级别来源：
# 保证「官方发版 / 模型目录变化」这类机械变化不会被写成噪音。
_KIND_FLOOR = {
    "release": levels.LEVEL_IMPORTANT,
    "catalog_change": levels.LEVEL_IMPORTANT,
    "model_version_change": levels.LEVEL_IMPORTANT,
    "fingerprint_change": levels.LEVEL_IMPORTANT,
    "desktop_release": levels.LEVEL_NOTABLE,
    "commits_release": levels.LEVEL_NOTABLE,
    "commits": levels.LEVEL_MINOR,
    "app_version": levels.LEVEL_MINOR,
}

# 省流单条上限比校验器（90）留 2 字余量：截断时补的省略号也会被 count_summary_chars
# 记 1 个字，留余量才能保证截断后一定不超限。
_SUMMARY_LIMIT = 88


def direct_answer(package: dict, rule_level: int) -> dict:
    """直接事件的可发布文案：不调模型，按信号 detail / 原文生成答案。

    package 是 judge.build_package 的产物；rule_level 是调用方给的基准级别（通常是 0）。
    返回的 dict 一定能过 pipeline.validate.validate（测试覆盖所有直接任务）。
    """
    package = package if isinstance(package, dict) else {}
    task_id = str(package.get("task_id") or "").strip().lower()
    meta = _TASK_META.get(task_id) or _GENERIC_META
    level = _direct_level(package, rule_level)
    facts: list[tuple[int, dict, str, str]] = []
    for index, signal in enumerate(_package_signals(package)):
        quote, locator = _signal_quote(package, index, signal)
        if quote and locator:
            facts.append((index, signal, quote, locator))

    points: list[str] = []
    sections: list[dict[str, str]] = []
    impacts: list[str] = []
    evidence: list[dict[str, str]] = []
    basis: list[str] = []
    seen: set[str] = set()

    for order, (_index, signal, quote, locator) in enumerate(facts[:7]):
        detail = _display_detail(quote)
        point = _unique_point(meta["label"], detail, order, seen)
        points.append(point)
        sections.append({"title": _section_title(meta, signal, order),
                         "text": _section_text(detail, meta)})
        impacts.append(meta["impact"])
        evidence.append({"claim": meta["claim"],
                         "quote": _quote_for_evidence(quote),
                         "locator": locator})
        basis.append(locator)

    if len(facts) > 7:
        hidden = len(facts) - 7
        point = _clip_summary(meta["label"] + "：另有 " + str(hidden) + " 项同类变化")
        if point in seen:
            point = _clip_summary(meta["label"] + "：其余 " + str(hidden) + " 项变化见证据")
        seen.add(point)
        points.append(point)
        remaining = facts[7]
        sections.append({"title": meta["label"] + "：其余变化",
                         "text": "另外还有 " + str(hidden) + " 项同类变化，详见证据记录。"})
        impacts.append(meta["impact"])
        evidence.append({"claim": meta["claim"],
                         "quote": _quote_for_evidence(remaining[2]),
                         "locator": remaining[3]})
        basis.append(remaining[3])

    if not points:
        # 正常不会发生：直接事件一定有可比对的信号。真遇到「一个信号都没有」时，
        # 从证据包任意可引用原文里出一条固定文案，保证仍然能校验 / 发布。
        locator, value = _first_text(package)
        if not value:
            raise ValueError("直接事件没有可引用的原文，无法生成可发布文案")
        detail = _display_detail(value)
        points = [_unique_point(meta["label"], detail, 0, set())]
        sections = [{"title": meta["label"], "text": _section_text(detail, meta)}]
        impacts = [meta["impact"]]
        evidence = [{"claim": meta["claim"], "quote": _quote_for_evidence(value),
                     "locator": locator}]
        basis = [locator]

    # 省流第 1 条会当站点 / RSS / 邮件 / QQ 的标题：2 级以上事件里不能出现
    # 文件名 / 构建哈希 / 体积数字 / 外语原文，也不能是「XX 页面更新」这类空泛写法。
    if level >= 2 and _unsafe_public_title(points[0]):
        points[0] = meta["fallback_title"]

    if len(points) == 1:
        title = points[0]
    else:
        title = _clip(meta["label"] + "：共 " + str(len(points))
                      + " 项变化（" + _display_detail(evidence[0]["quote"]) + "）")

    return {
        "level": level,
        "title": title,
        "summary_points": points,
        "conclusion": meta["conclusion"],
        "analysis": {"sections": sections},
        "impacts": impacts,
        "evidence": evidence,
        "no_change_check": {"answer": "本轮检测到明确变化，不是没有变化。",
                            "basis": basis},
        "major_topic": {"hit": False, "kind": "none",
                        "why": "代码直接生成的机械变更，不涉及需要模型复核的重大主题"},
    }


def _direct_level(package: dict, rule_level: int) -> int:
    """直接事件级别：基准级别 / 包内规则级别 / 信号种类下限的最高值，限制在 0~3。"""
    level = _to_level(rule_level)
    rule = package.get("rule")
    if isinstance(rule, dict):
        level = max(level, _to_level(rule.get("level")))
    for signal in _package_signals(package):
        kind = str(signal.get("kind") or "")
        level = max(level, _KIND_FLOOR.get(kind, levels.LEVEL_NOISE))
    return min(level, levels.LEVEL_IMPORTANT)


def _to_level(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return number if levels.LEVEL_NOISE <= number <= levels.LEVEL_IMPORTANT else 0


def _package_signals(package: dict) -> list[dict]:
    value = package.get("signals") if isinstance(package, dict) else None
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _signal_quote(package: dict, index: int, signal: dict) -> tuple[str, str]:
    """一条信号 -> (逐字引文, texts 里的 locator)。

    优先用 signal.detail（_signal_texts 会把它登记成「signal:N 说明」）；detail 缺失
    或没登记时，退回该信号下任一可引用的原文（版本号 / 平台 / 页面地址等）。
    找不到可引用原文时返回空串，由上层跳过这条信号。
    """
    texts = package.get("texts") if isinstance(package, dict) else None
    if not isinstance(texts, dict):
        texts = {}
    prefix = "signal:" + str(index)
    # 候选顺序：先「signal:N 说明」，再 texts 里其余 signal:N 子项，最后裸 signal:N。
    # 一遍扫完：记下第一个可引用原文做兜底，同时找 detail 的逐字出处。
    ordered = [prefix + " 说明"]
    ordered.extend(key for key in texts if key.startswith(prefix + " "))
    ordered.append(prefix)
    detail = str(signal.get("detail") or "").strip()
    fallback = fallback_locator = ""
    for locator in dict.fromkeys(ordered):
        value = texts.get(locator)
        if not isinstance(value, str):
            continue
        if detail and detail in value:
            return detail, locator
        if not fallback and value.strip():
            fallback = value.strip()
            fallback_locator = locator
    return fallback, fallback_locator


def _first_text(package: dict) -> tuple[str, str]:
    """证据包里第一条可引用的原文（异常兜底用）。"""
    texts = package.get("texts") if isinstance(package, dict) else None
    if not isinstance(texts, dict):
        return "", ""
    if isinstance(texts.get("notes"), str) and texts["notes"].strip():
        return "notes", texts["notes"].strip()
    for locator, value in texts.items():
        if isinstance(value, str) and value.strip():
            return locator, value.strip()
    return "", ""


def _unique_point(label: str, detail: str, order: int, seen: set[str]) -> str:
    """生成一条省流，去重并保证 5~90 字。

    detail 本身已经是完整事实（「新版本 v1.2.3」）时直接用，避免写成
    「DSH 发版：DSH 发版：…」；detail 太短（如只有版本号）时才补主体名。
    """
    body = _strip_fuzzy(detail)
    text = body if validate.count_summary_chars(body) >= validate.SUMMARY_MIN_CHARS \
        else label + "：" + body
    text = _clip_summary(text)
    if validate.count_summary_chars(text) < validate.SUMMARY_MIN_CHARS:
        text = _clip_summary(text + "（变更记录）")
    if text in seen:
        text = _clip_summary(label + "：另一项同类变化（第 " + str(order + 1) + " 项）")
    seen.add(text)
    return text


def _section_title(meta: dict, signal: dict, order: int) -> str:
    subject = ""
    for key in ("tag", "version", "platform"):
        value = str(signal.get(key) or "").strip()
        if value:
            subject = value
            break
    if not subject:
        subject = "第 " + str(order + 1) + " 项"
    return _clip_summary(meta["label"] + "：" + subject, 60)


def _section_text(detail: str, meta: dict) -> str:
    text = detail.rstrip("。；; ") + "。" + meta["section_note"]
    return _clip_summary(text, 500)


def _display_detail(text: str) -> str:
    """把原文压成一行（列表 repr 转成人话）；先限长度，再按省流口径截断。"""
    return _clip_summary(_clip(_humanize_detail(text), 120), 70)


def _humanize_detail(text: str) -> str:
    """把 detail 里的 Python 列表 repr（['a', 'b'] / []）转成读者能看的写法。"""
    def replace(match: re.Match) -> str:
        inner = match.group(1).strip()
        if not inner:
            return "无"
        items = [item.strip().strip("'\"") for item in inner.split(",")]
        return "、".join(item for item in items if item)

    return re.sub(r"\[([^\]]*)\]", replace, _squash(text))


def _quote_for_evidence(quote: str) -> str:
    """证据引文：必须是 locator 处原文的前缀子串，最长 300 字。"""
    return str(quote or "").strip()[:300]


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _strip_fuzzy(text: str) -> str:
    for word in validate.FUZZY_WORDS:
        text = text.replace(word, "")
    return text


def _clip_summary(text: str, limit: int = _SUMMARY_LIMIT) -> str:
    """按 validate.count_summary_chars 的口径截断，截断后补省略号。"""
    text = _squash(text)
    if validate.count_summary_chars(text) <= limit:
        return text
    chars = list(text)
    while chars and validate.count_summary_chars("".join(chars)) > limit:
        chars.pop()
    return "".join(chars).rstrip("，、；：,;: ") + "…"


def _unsafe_public_title(text: str) -> bool:
    """对外标题（省流第 1 条）是否命中 validate 的空泛 / 原文碎片红线。"""
    for pattern in (*validate.VAGUE_TITLE_PATTERNS, *validate.RAW_TITLE_PATTERNS):
        if pattern.search(str(text or "")):
            return True
    return False
