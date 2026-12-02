"""DeepSeek 手机 App 更新监控。

监控三类官方 / 官方分发渠道：
1. App Store（cn）的版本历史：拿到最近 25 个版本的版本号、精确发布时间和更新说明；
2. 应用宝、小米应用商店：拿到当前版本号和商店更新时间；
3. 官方 APK 直链：用 HEAD 取 Last-Modified / ETag，作为安卓官方安装包的
   更新时间参考，不下载安装包本身。

用户口径（2026-11-29 确认）：
- 苹果和安卓分开记录，互不合并；
- 同一平台同一版本只保留一条事件，发布时间取该平台所有来源里最早的日期；
- 手机 App 更新事件只上站 / RSS，不推送 QQ / 邮件，所以固定为 1 级（轻微）；
- iOS 首次接入补录 App Store 最近 25 个历史版本（1 级），安卓从当前版本开始。
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from . import config
from .events import build_event, iso, parse_iso
from .redact import redact
from .safe_fetch import fetch, head

MAX_NOTES = 200
MAX_VERSIONS_SEEN = 500
MAX_APP_SOURCES = 10
BEIJING = timezone(timedelta(hours=8))

_APPLE_PAIR_RE = re.compile(
    r'"primarySubtitle":"(?:版本\s*)?([0-9]+(?:\.[0-9]+)*)",'
    r'"secondarySubtitle":"([^"]+)"'
)
_APPLE_MODAL_RE = re.compile(
    r"(?:版本历史记录|Version History)</h1>\s*</div>\s*<div[^>]*>\s*<ul>(.*?)</ul>",
    re.S,
)
_APPLE_LI_RE = re.compile(r"<li>(.*?)</li>", re.S)
_APPLE_VERSION_RE = re.compile(
    r'<span[^>]*>([0-9]+(?:\.[0-9]+)+)</span>\s*<time datetime="([^"]+)"'
)
_HTML_NOTE_RE = re.compile(r"<!-- HTML_TAG_START -->(.*?)<!-- HTML_TAG_END -->", re.S)
_MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}


def _app_state(state: dict) -> dict:
    section = state.get("app")
    if not isinstance(section, dict):
        section = {}
        state["app"] = section
    return section


def _text_list(value: object, limit: int = MAX_VERSIONS_SEEN) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result[-limit:]


def _version_key(value: str) -> tuple[int, ...]:
    numbers = [int(part) for part in re.findall(r"\d+", value)]
    return tuple(numbers) or (0,)


def _parse_apple_time(value: object) -> str:
    """把 App Store JSON 里的 Fri Nov 27 2026 07:25:35 GMT+0000 转成 ISO。"""
    text = str(value or "").strip()
    match = re.match(
        r"[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})\s+"
        r"(\d{2}):(\d{2}):(\d{2})\s+GMT([+-]\d{4})?",
        text,
    )
    if match:
        month = _MONTHS.get(match.group(1), 0)
        if month:
            try:
                parsed = datetime(
                    int(match.group(3)),
                    month,
                    int(match.group(2)),
                    int(match.group(4)),
                    int(match.group(5)),
                    int(match.group(6)),
                    tzinfo=timezone.utc,
                )
                return iso(parsed)
            except ValueError:
                pass
    parsed = parse_iso(text)
    return iso(parsed) if parsed else ""


def _strip_html(value: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text)


def _apple_notes(html_text: str) -> dict[str, list[str]]:
    """从 App Store 版本历史弹层解析每个版本的更新说明。"""
    modal = _APPLE_MODAL_RE.search(html_text)
    if not modal:
        return {}
    notes: dict[str, list[str]] = {}
    for item_html in _APPLE_LI_RE.findall(modal.group(1)):
        version_match = _APPLE_VERSION_RE.search(item_html)
        if not version_match:
            continue
        version = version_match.group(1)
        note_match = _HTML_NOTE_RE.search(item_html)
        if not note_match:
            continue
        text = _strip_html(note_match.group(1))
        lines = [line.strip().lstrip("-*• ").strip() for line in text.splitlines()]
        cleaned = [line for line in lines if line]
        if cleaned:
            notes[version] = cleaned[:MAX_NOTES]
    return notes


def parse_ios_app(html_text: str) -> list[dict]:
    """解析 App Store 页面；返回按版本出现顺序排列的版本列表。"""
    versions: dict[str, dict] = {}
    for match in _APPLE_PAIR_RE.finditer(html_text):
        version = match.group(1).strip()
        released_at = _parse_apple_time(match.group(2))
        if not version or not released_at:
            continue
        versions.setdefault(
            version,
            {
                "key": "apple",
                "label": "App Store",
                "version": version,
                "released_at": released_at,
                "notes": [],
                "url": config.APP_IOS_URL,
            },
        )
    notes = _apple_notes(html_text)
    for version, item in versions.items():
        item["notes"] = notes.get(version, [])
    return list(versions.values())


def _tag_title(text: str, label: str) -> str:
    patterns = (
        rf'{re.escape(label)}</p><p[^>]*title="([^"]+)"',
        rf"{re.escape(label)}</p><p[^>]*>([^<]+)</p>",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return html.unescape(match.group(1)).strip()
    return ""


def parse_tencent_app(html_text: str) -> dict:
    version = _tag_title(html_text, "版本号")
    updated = _tag_title(html_text, "更新时间")
    return {
        "key": "tencent",
        "label": "应用宝",
        "version": version,
        "released_at": _normalize_date(updated),
        "url": config.APP_TENCENT_URL,
    }


def parse_xiaomi_app(html_text: str) -> dict:
    version_match = re.search(
        r"版本号\s*</div>\s*<div[^>]*>\s*([0-9]+(?:\.[0-9]+)+)\s*</div>", html_text
    )
    date_match = re.search(
        r"更新时间\s*</div>\s*<div[^>]*>\s*([0-9]{4}-[0-9]{2}-[0-9]{2})\s*</div>",
        html_text,
    )
    return {
        "key": "xiaomi",
        "label": "小米应用商店",
        "version": version_match.group(1) if version_match else "",
        "released_at": _normalize_date(date_match.group(1) if date_match else ""),
        "url": config.APP_XIAOMI_URL,
    }


def _normalize_date(value: object) -> str:
    """把 2026.11.25 / 2026-11-26 统一成 2026-11-25 形式；空值返回空串。"""
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", text)
    if not match:
        return text
    return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"


def _parse_apk_info(headers: dict[str, str]) -> dict:
    modified = str(headers.get("last-modified") or "").strip()
    released_at = ""
    if modified:
        try:
            parsed = parsedate_to_datetime(modified)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            released_at = iso(parsed)
        except (TypeError, ValueError, OverflowError):
            released_at = ""
    return {
        "etag": str(headers.get("etag") or "").strip(),
        "last_modified": released_at,
        "url": config.APP_APK_URL,
    }


def _fetch_ios_app() -> list[dict]:
    response = fetch(config.APP_IOS_URL, allowed_hosts=config.APP_ALLOWED_HOSTS)
    return parse_ios_app(response.text)


def _fetch_tencent_app() -> dict:
    response = fetch(config.APP_TENCENT_URL, allowed_hosts=config.APP_ALLOWED_HOSTS)
    return parse_tencent_app(response.text)


def _fetch_xiaomi_app() -> dict:
    response = fetch(config.APP_XIAOMI_URL, allowed_hosts=config.APP_ALLOWED_HOSTS)
    return parse_xiaomi_app(response.text)


def _fetch_apk_info() -> dict:
    response = head(config.APP_APK_URL, allowed_hosts=config.APP_ALLOWED_HOSTS)
    return _parse_apk_info(response.headers)


def _date_bucket(value: object) -> str:
    """返回北京时间日期键，用于比较“最早日期”。"""
    text = str(value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    parsed = parse_iso(text)
    if parsed is None:
        return ""
    return parsed.astimezone(BEIJING).date().isoformat()


def _earliest_time(sources: list[dict], now: datetime) -> str:
    """同一版本取所有来源里最早的一天；同一天优先用带精确时分秒的官方时间。"""
    buckets = [(source, _date_bucket(source.get("released_at"))) for source in sources]
    buckets = [(source, bucket) for source, bucket in buckets if bucket]
    if not buckets:
        return iso(now)
    earliest = min(bucket for _, bucket in buckets)
    same_day = [source for source, bucket in buckets if bucket == earliest]
    for source in same_day:
        value = str(source.get("released_at") or "")
        if len(value) > 10:
            parsed = parse_iso(value)
            if parsed:
                return iso(parsed)
    return f"{earliest}T00:00:00+08:00"


def _source_rows(sources: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for source in sources[:MAX_APP_SOURCES]:
        rows.append(
            {
                "key": str(source.get("key") or ""),
                "label": str(source.get("label") or ""),
                "version": str(source.get("version") or ""),
                "released_at": str(source.get("released_at") or ""),
                "url": str(source.get("url") or ""),
            }
        )
    return rows


def _app_event(
    version: str,
    platform: str,
    sources: list[dict],
    notes: list[str],
    *,
    level: int,
    backfill: bool,
    now: datetime,
) -> dict:
    platform_label = "iOS" if platform == "ios" else "Android"
    changed_at = _earliest_time(sources, now)
    parts = []
    for source in sources:
        date = _date_bucket(source.get("released_at"))
        if date:
            parts.append(f"{source.get('label') or ''} {date}".strip())
    summary = "；".join(parts)[:300]
    if notes:
        summary = (summary + f"。更新说明：{notes[0]}")[:300]
    title = f"DeepSeek App {platform_label} v{version} {'发布' if backfill else '更新'}"
    page_url = next(
        (str(source.get("url") or "") for source in sources if source.get("url")),
        config.APP_IOS_URL if platform == "ios" else config.APP_TENCENT_URL,
    )
    payload = {
        "platform": platform,
        "version": version,
        "released_at": changed_at,
        "sources": _source_rows(sources),
        "notes": notes[:MAX_NOTES],
        "backfill": bool(backfill),
        "what_changed": "；".join(parts)[:4000],
    }
    return build_event(
        event_id=f"app:{platform}:{version}",
        slug=f"app-{platform}-release-{version}",
        source="app",
        kind="app_release",
        level=level,
        title=title,
        summary=summary,
        changed_at=changed_at,
        page_url=page_url,
        impact=(
            f"DeepSeek 官方手机 App（{platform_label}）发布了 v{version}，"
            "可能包含新功能、体验优化和问题修复。"
        ),
        action=(
            "历史版本补录，仅用于回看。"
            if backfill
            else "打开应用商店查看更新说明；需要在手机上更新时按商店提示操作。"
        ),
        signal_count=max(1, len(sources)),
        evidence=[
            f"{source.get('label') or ''} {source.get('version') or ''} "
            f"{source.get('released_at') or ''} {source.get('url') or ''}".strip()[:1000]
            for source in sources[:20]
        ],
        payload=payload,
    )


def _android_sources(
    tencent: dict | None,
    xiaomi: dict | None,
    apk: dict | None,
    *,
    include_apk: bool,
) -> tuple[str, list[dict]]:
    """返回 (最新版本号, 该版本对应的来源列表)。"""
    store_rows = [
        item
        for item in (tencent, xiaomi)
        if isinstance(item, dict) and str(item.get("version") or "").strip()
    ]
    if not store_rows:
        return "", []
    latest = max((str(item.get("version")) for item in store_rows), key=_version_key)
    sources = [item for item in store_rows if str(item.get("version")) == latest]
    if include_apk and isinstance(apk, dict) and apk.get("last_modified"):
        sources.append(
            {
                "key": "apk",
                "label": "官方 APK",
                "version": "",
                "released_at": str(apk.get("last_modified") or ""),
                "url": config.APP_APK_URL,
            }
        )
    return latest, sources


def _backfill(state: dict, now: datetime) -> tuple[list[dict], bool, str]:
    errors: list[str] = []
    try:
        ios_versions = _fetch_ios_app()
    except Exception as exc:  # noqa: BLE001
        return [], False, f"App Store：{type(exc).__name__}: {redact(exc)}"
    if not ios_versions:
        return [], False, "App Store 没有解析到任何版本，拒绝建立空基线"
    try:
        tencent = _fetch_tencent_app()
    except Exception as exc:  # noqa: BLE001
        tencent = None
        errors.append(f"应用宝：{type(exc).__name__}: {redact(exc)}")
    try:
        xiaomi = _fetch_xiaomi_app()
    except Exception as exc:  # noqa: BLE001
        xiaomi = None
        errors.append(f"小米应用商店：{type(exc).__name__}: {redact(exc)}")
    try:
        apk = _fetch_apk_info()
    except Exception as exc:  # noqa: BLE001
        apk = None
        errors.append(f"官方 APK：{type(exc).__name__}: {redact(exc)}")

    events: list[dict] = []
    for item in ios_versions:
        events.append(
            _app_event(
                item["version"],
                "ios",
                [item],
                list(item.get("notes") or []),
                level=1,
                backfill=True,
                now=now,
            )
        )
    android_version, android_sources = _android_sources(
        tencent, xiaomi, apk, include_apk=True
    )
    if android_version:
        events.append(
            _app_event(
                android_version,
                "android",
                android_sources,
                [],
                level=1,
                backfill=True,
                now=now,
            )
        )
    section = _app_state(state)
    section.update(
        {
            "initialized": True,
            "backfilled_at": iso(now),
            "ios_versions": _text_list([item["version"] for item in ios_versions]),
            "android_versions": _text_list([android_version] if android_version else []),
            "reported_ios": _text_list([item["version"] for item in ios_versions]),
            "reported_android": _text_list([android_version] if android_version else []),
            "apk": apk or {},
            "last_full_scan": iso(now),
            "updated_at": iso(now),
        }
    )
    return events, not errors, "；".join(errors)


def _poll(
    state: dict,
    now: datetime,
) -> tuple[list[dict], bool, str]:
    errors: list[str] = []
    section = _app_state(state)
    ios_seen = set(_text_list(section.get("ios_versions")))
    android_seen = set(_text_list(section.get("android_versions")))
    reported_ios = set(_text_list(section.get("reported_ios")))
    reported_android = set(_text_list(section.get("reported_android")))

    ios_versions: list[dict] = []
    try:
        ios_versions = _fetch_ios_app()
    except Exception as exc:  # noqa: BLE001
        errors.append(f"App Store：{type(exc).__name__}: {redact(exc)}")
    try:
        tencent = _fetch_tencent_app()
    except Exception as exc:  # noqa: BLE001
        tencent = None
        errors.append(f"应用宝：{type(exc).__name__}: {redact(exc)}")
    try:
        xiaomi = _fetch_xiaomi_app()
    except Exception as exc:  # noqa: BLE001
        xiaomi = None
        errors.append(f"小米应用商店：{type(exc).__name__}: {redact(exc)}")
    try:
        apk = _fetch_apk_info()
    except Exception as exc:  # noqa: BLE001
        apk = None
        errors.append(f"官方 APK：{type(exc).__name__}: {redact(exc)}")

    stored_apk = section.get("apk") if isinstance(section.get("apk"), dict) else {}
    apk_changed = bool(
        apk
        and (
            str(apk.get("etag") or "") != str(stored_apk.get("etag") or "")
            or str(apk.get("last_modified") or "")
            != str(stored_apk.get("last_modified") or "")
        )
    )

    events: list[dict] = []
    for item in ios_versions:
        version = item["version"]
        if version in reported_ios:
            continue
        events.append(
            _app_event(
                version,
                "ios",
                [item],
                list(item.get("notes") or []),
                level=1,
                backfill=False,
                now=now,
            )
        )
        reported_ios.add(version)

    android_version, android_sources = _android_sources(
        tencent, xiaomi, apk, include_apk=apk_changed
    )
    if android_version and android_version not in reported_android:
        events.append(
            _app_event(
                android_version,
                "android",
                android_sources,
                [],
                level=1,
                backfill=False,
                now=now,
            )
        )
        reported_android.add(android_version)

    section.update(
        {
            "ios_versions": _text_list(
                sorted(ios_seen | {item["version"] for item in ios_versions}, key=_version_key)
            ),
            "android_versions": _text_list(
                sorted(android_seen | ({android_version} if android_version else set()), key=_version_key)
            ),
            "reported_ios": _text_list(sorted(reported_ios, key=_version_key)),
            "reported_android": _text_list(sorted(reported_android, key=_version_key)),
            "apk": apk or stored_apk,
            "last_full_scan": iso(now),
            "updated_at": iso(now),
        }
    )
    return events, not errors, "；".join(errors)


def check_app_updates(
    state: dict, now: datetime
) -> tuple[list[dict], bool, str]:
    """检查手机 App 更新；返回 (事件列表, 是否成功, 错误文本)。"""
    try:
        section = state.get("app") if isinstance(state.get("app"), dict) else {}
        if not section.get("initialized"):
            return _backfill(state, now)
        return _poll(state, now)
    except Exception as exc:  # noqa: BLE001 - 单个外部源失败不能拖垮整轮巡检
        return [], False, f"{type(exc).__name__}: {redact(exc)}"
