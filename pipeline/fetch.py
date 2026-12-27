"""新流水线唯一的安全抓取（付费 API 见 api.py）。

（旧的 webwatch / docwatch 仍在线运行、各自还有一份抓取实现，切换上线后才会删掉；
在那之前「唯一」指的是 pipeline/ 内部唯一。）

安全边界（改这里之前先想清楚，这是整条流水线唯一的网络出口）：
- 只允许 https；域名必须由调用方显式传入白名单（allowed_hosts，来自 config 的任务定义），
  **没有「默认全放开」的写法**；
- 拒绝 URL 里的账号密码、非 443 端口、IP 字面量；
- DNS 解析后拒绝任何非公网 IP（私网 / 回环 / 链路本地 / 保留 / 组播 / NAT64 转换前缀），防 SSRF；
- 把连接钉在已校验的 IP 上，同时用原域名做 SNI 和证书校验，防 DNS rebinding；
- 最多 5 跳重定向，**每一跳都重新校验白名单**；
- 响应体最多 4 MB（压缩前）/ 16 MB（解压后），防超大响应和解压炸弹；
- **收完必须核对 Content-Length**：少一个字节都不算抓成功（D25 截断不是免责）；
- 不发送 Cookie / Authorization 等任何凭据；
- 200 响应也可能是验证码 / 维护页 / JSON 错误页 / 登录壳，命中按「没抓到」处理（D15），
  不能当正文写进基线（判定见 looks_like_challenge 与 _check_page_structure）。

并发（fetch_many）：
- 一轮要抓 71 个页面 + 几十个前端文件，顺序抓时时间几乎全花在等网络上；fetch_many
  用标准库 ThreadPoolExecutor 并发抓一批 URL，**只改「等」，不改「抓」**——每个请求
  走的还是 fetch() 本身，上面每一条安全校验都照旧走一遍；
- 结果按输入顺序返回（下游 diff 依赖顺序），单个 URL 失败只影响它自己那一项；
- 并发数默认 16（PIPELINE_FETCH_WORKERS 可改，上限 MAX_FETCH_WORKERS）：对方是官方
  站点，无上限并发等于自己把对方打挂。

失败语义（这是本项目最容易出错的地方）：
- 抓取失败一律抛 FetchError 子类，调用方只处理这一种异常即可；
- 「没抓到」= 抛异常，绝不返回空内容 / 半截内容冒充成功；
- 预算耗尽抛 FetchBudgetExceeded（kind=budget），它和真失败是两件事（D24/D25）。
"""

from __future__ import annotations

import concurrent.futures
import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import threading
import time
import urllib.parse
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Sequence

from . import config, net, retry

MAX_COMPRESSED_BYTES = 4 * 1024 * 1024
MAX_BODY_BYTES = config.FETCH_MAX_BYTES
MAX_REDIRECTS = config.FETCH_MAX_REDIRECTS
TIMEOUT = config.FETCH_TIMEOUT
USER_AGENT = config.USER_AGENT
ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
ACCEPT_ANY = "*/*"
ACCEPT_JSON = "application/json, text/plain, */*"

# 值得重试的状态码；4xx（除 408/425/429）重试也没用。
# 521/522/524 是 Cloudflare 的「回源失败 / 超时」：瞬时故障，下一轮多半就好了，
# 不重试等于白丢一轮（D0：宁可多抓一遍）。
RETRYABLE_STATUS = (408, 425, 429, 500, 502, 503, 504, 521, 522, 524)


def _etag_token(value: str) -> str:
    """ETag 比较用的归一化值：去掉弱校验前缀 W/ 和引号。"""
    text = str(value or "").strip()
    if text.upper().startswith("W/"):
        text = text[2:].strip()
    return text.strip('"')


def _not_modified_since(requested: str, returned: str) -> bool:
    """If-Modified-Since 的 304 能否证明「没变」：返回时间不晚于请求时间才行。

    服务端正常会原样回 Last-Modified；返回比请求值还新，说明这段时间里改过，
    不能拿这个 304 当「没变化」。
    """
    try:
        asked = parsedate_to_datetime(str(requested or "").strip())
        got = parsedate_to_datetime(str(returned or "").strip())
        if asked is None or got is None:
            return False
        return got.timestamp() <= asked.timestamp() + 1
    except (TypeError, ValueError, IndexError, OverflowError, OSError):
        return False


def _retry_after_seconds(value: object) -> float:
    """秒数或 HTTP 日期；无效/已过期时只走原有退避。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        # 保留既有有限小数兼容；全数字太大也按长等待处理，不回退到提前重试。
        return max(0.0, seconds) if math.isfinite(seconds) or text.isascii() and text.isdecimal() else 0.0
    try:
        stamp = parsedate_to_datetime(text)
        if stamp.tzinfo is None:
            # HTTP 的旧 asctime 形式没有时区字样，仍按 UTC 解释。
            stamp = stamp.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if re.match(r"^[A-Za-z]+, [0-9]{2}-[A-Za-z]{3}-[0-9]{2} ", text):
            # RFC 9110：两位年份用不超过未来 50 年的最近一个世纪。
            limit = now.year + 50
            year = limit - (limit - stamp.year) % 100
            if (year, stamp.month, stamp.day, stamp.time()) > (limit, now.month, now.day, now.time()):
                year -= 100
            stamp = stamp.replace(year=year)
        return max(0.0, (stamp - now).total_seconds())
    except (ValueError, OverflowError):
        return 0.0

# 验证码 / 维护页 / 登录壳 / JSON 错误页：200 不等于「抓到了」，命中一律按「没抓到」
# 处理（D15），绝不写进基线——基线被假页面顶替之后，真变化就再也看不见了（D0-1）。
# 误杀同样等于漏报，所以三层判定逐层加证据，不拿「页面小」当罪证：
#   1. 特征词：<title> 命中（页面多大都算）；正文命中（正文很短，或页面是几乎没正文的薄壳）；
#   2. 结构：页面类请求必须拿到 HTML/XML，HTML 前 20000 字里必须有 <html / <!doctype html；
#   3. 登录壳：薄壳 + 静态密码框（真实页面的登录框由前端脚本渲染）。
CHALLENGE_SCAN_CHARS = 20000   # main 扫前 20000 字：实测有 14k 字符的拦截页
CHALLENGE_SHORT_BODY = 3000    # 正文这么短时整段都算可疑区，不必再看薄厚
# 薄壳 = 可见正文少 **且** 站内链接少（拦截页 / 登录页 / 空壳页）。两个条件都要满足：
# 文档站页面有导航和侧边栏，正文多、链接也多，不能因为页面大就被当成拦截页。
CHALLENGE_THIN_TEXT = 2000
CHALLENGE_THIN_LINKS = 10
CHALLENGE_MARKERS_ZH = (
    "人机验证", "安全验证", "访问验证", "请完成验证", "访问过于频繁",
    "请稍后重试", "正在验证您的浏览器",
)

# 建一次就够：Windows 上每次 create_default_context() 约 75ms，
# 70 页一轮光建 context 就要 5 秒，白吃整轮时间预算。
_SSL_CONTEXT = ssl.create_default_context()
_SSL_CONTEXT.minimum_version = ssl.TLSVersion.TLSv1_2
_PINNED_PORT = 443


def _deadline_timeout(deadline: float, timeout: float | None) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("request deadline exceeded")
    if timeout is None or timeout <= 0 or left < timeout:
        return max(left, 0.001)
    return timeout


class _DeadlineSSLSocket(ssl.SSLSocket):
    _deadline = 0.0
    _request_timeout = 0.0

    def _arm_deadline(self) -> None:
        if self._deadline > 0:
            self.settimeout(_deadline_timeout(self._deadline, self._request_timeout))

    def recv_into(self, buffer, nbytes=None, flags=0):
        self._arm_deadline()
        return super().recv_into(buffer, nbytes, flags)


_SSL_CONTEXT.sslsocket_class = _DeadlineSSLSocket

_DNS_CACHE: dict[str, tuple[float, list[str]]] = {}
_DNS_TTL = 300.0
# 并发抓取时多个线程会同时查同一张缓存表：只锁「读缓存 / 写缓存」这一瞬间，
# getaddrinfo 留在锁外——把 DNS 放进锁里等于把并发又变回串行。
_DNS_LOCK = threading.Lock()
_ROUND_DEADLINE = 0.0
# 任务级截止时间：整轮预算之外再给每个任务一份自己的份额，用完只影响自己。
# 2026-12-10 14:09 那轮 docs 用掉 117 秒、platform 108 秒，把整轮 240 秒预算吃光，
# 同轮后面的 4 个 harness 任务 2 毫秒就「预算用完」——一个慢任务不该饿死其它任务。
_TASK_DEADLINE = 0.0
# 「预算用完」写进 ObjectResult.detail 的前缀（FetchBudgetExceeded.__str__ 的开头）。
# 报告与 detail_json 靠它把「预算用完」和「抓失败」分开数。
BUDGET_DETAIL_PREFIX = "budget: "

# 路径里允许原样发出去的字符；其余（中文、空格等）按 %XX 编码，
# 否则 http.client 会用 ascii 编码请求行并抛 UnicodeEncodeError。
_SAFE_PATH = "/?=&:+,;@!$'()*~%"

# 只允许这两类请求头从调用方传进来（条件请求）。凭据一律走 api.py。
_ALLOWED_EXTRA_HEADERS = frozenset({"if-none-match", "if-modified-since"})

# 拒绝这些 IPv6 转换前缀：它们的 is_global 为 True，但能映射到内网 IPv4。
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _deadline_in(seconds: float) -> float:
    """把「预算秒数」换算成 monotonic 截止时间；0 / 空表示不限制。"""
    budget = float(seconds or 0)
    return time.monotonic() + budget if budget > 0 else 0.0


def _remaining(deadline: float) -> float | None:
    """距截止时间还剩多少秒；未设截止时间返回 None。"""
    return deadline - time.monotonic() if deadline else None


def set_round_deadline(seconds: float) -> None:
    global _ROUND_DEADLINE
    # 上一轮的空闲连接可能已经被服务端关掉；新一轮从干净连接池开始。
    reset_pool()
    _ROUND_DEADLINE = _deadline_in(seconds)


def clear_round_deadline() -> None:
    """一轮跑完必须清掉，否则下一轮每个请求都会立刻说「预算耗尽」。"""
    global _ROUND_DEADLINE, _TASK_DEADLINE
    _ROUND_DEADLINE = 0.0
    _TASK_DEADLINE = 0.0
    reset_pool()


def set_task_deadline(seconds: float) -> None:
    """给当前任务一份自己的时间份额（0 = 不单独限制，只看整轮）。

    用完只影响这个任务：它记「预算用完」并按游标留到下一轮，同轮后面的任务
    照常跑。整轮截止时间仍是硬上限，两者取更早的那个。
    """
    global _TASK_DEADLINE
    _TASK_DEADLINE = _deadline_in(seconds)


def clear_task_deadline() -> None:
    global _TASK_DEADLINE
    _TASK_DEADLINE = 0.0


def round_remaining() -> float | None:
    """整轮还剩多少秒（未设整轮预算时 None）。"""
    return _remaining(_ROUND_DEADLINE)


def task_remaining() -> float | None:
    """当前任务还剩多少秒（未设任务份额时 None）。"""
    return _remaining(_TASK_DEADLINE)


def is_budget_detail(detail: object) -> bool:
    """这个结果是不是「预算用完」留下的（而不是真的抓取失败）。"""
    return str(detail or "").startswith(BUDGET_DETAIL_PREFIX)


def _bounded_timeout(url: str, timeout: float) -> float:
    limit = float(timeout)
    left = budget_remaining(url, slop=0.0)
    return limit if left is None else min(limit, max(1.0, left))


def budget_remaining(url: str, *, slop: float) -> float | None:
    round_left = round_remaining()
    if round_left is not None and round_left <= slop:
        raise FetchBudgetExceeded(url, "本轮巡检已到抓取时间预算，停止继续抓取")
    task_left = task_remaining()
    if task_left is not None and task_left <= slop:
        raise FetchBudgetExceeded(url, "本任务已到抓取时间预算，先留到下一轮")
    limits = [left for left in (round_left, task_left) if left is not None]
    return min(limits) if limits else None


_USERINFO_RE = re.compile(r"(?<=//)[^/@\s]{0,300}@")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SECRET_QUERY_RE = re.compile(
    r"(?i)([?&](?:key|api_key|apikey|token|access_token|secret|password)=)[^&\s#]+"
)


def sanitize_text(value: object, limit: int = 800) -> str:
    """去掉 user:token@、URL 里的密钥参数、所有 C0/DEL 控制字符。

    错误消息会写进来源状态、日志、状态页，所以错误文本本身必须先脱敏。
    """
    text = _CONTROL_RE.sub("", str(value or ""))
    text = _USERINFO_RE.sub("***@", text)
    text = _SECRET_QUERY_RE.sub(r"\1***", text)
    return text[:limit]


class FetchError(Exception):
    """抓取失败的基类。message 里不包含任何密钥。"""

    kind = "error"

    def __init__(self, url: str, reason: str, status: int = 0,
                 retry_after: float = 0.0) -> None:
        self.url = sanitize_text(url, 500)
        self.reason = sanitize_text(reason)
        self.status = status
        # 429/503 常带 Retry-After：按服务端要求等，别用 1s/2s 线性退避白撞。
        self.retry_after = max(0.0, float(retry_after or 0.0))
        super().__init__(f"{self.kind}: {self.url} — {self.reason}")


class UnsafeURL(FetchError):
    kind = "unsafe_url"


class HTTPStatusError(FetchError):
    kind = "http"


class TooLarge(FetchError):
    kind = "too_large"


class ParseError(FetchError):
    kind = "parse"


class ContentError(FetchError):
    """拿到的内容不能用（验证码页、空正文、解压失败）。"""
    kind = "content"


class FetchBudgetExceeded(FetchError):
    """本轮时间预算用完：这是「没比完」，不是「对方挂了」（D25）。"""
    kind = "budget"


@dataclass
class Response:
    url: str
    final_url: str
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    elapsed_ms: int = 0
    redirects: int = 0
    # 正文解码结果缓存：验证码扫描与调用方各要一次，没必要解两遍。
    _text_cache: str | None = field(default=None, repr=False)

    @property
    def text(self) -> str:
        if self._text_cache is None:
            self._text_cache = self.body.decode("utf-8", "replace")
        return self._text_cache

    @property
    def content_type(self) -> str:
        for key, value in self.headers.items():
            if str(key).lower() == "content-type":
                return str(value).split(";")[0].strip().lower()
        return ""

    def validators(self) -> dict[str, str]:
        """判断「有没有变」能用上的响应头。空 dict = 无法判断，必须当成没抓到。"""
        out: dict[str, str] = {}
        for name in ("etag", "last-modified", "content-length"):
            value = self.headers.get(name)
            if value:
                out[name] = value
        return out


# ---------------------------------------------------------------- URL 校验

def _host_allowed(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    # 必须是同域或子域：不能写成 endswith('deepseek.com')，
    # 否则 evil-deepseek.com 也会被放过。归一化与匹配统一走 net。
    return net.host_matches(host, allowed_hosts)


def validate_url(url: str, *, allowed_hosts: tuple[str, ...]) -> urllib.parse.SplitResult:
    """校验协议 / 域名 / 端口 / 凭据；不通过直接抛 UnsafeURL。"""
    if not allowed_hosts:
        raise UnsafeURL(url, "调用方没有提供域名白名单")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise UnsafeURL(url, f"URL 解析失败：{exc}") from exc
    if parts.scheme.lower() != "https":
        raise UnsafeURL(url, "只允许 https")
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise UnsafeURL(url, "URL 含控制字符")
    if parts.username or parts.password:
        raise UnsafeURL(url, "URL 不允许包含账号密码")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not _host_allowed(host, allowed_hosts):
        raise UnsafeURL(url, f"域名不在允许列表：{host or '(空)'}")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeURL(url, f"端口不合法：{exc}") from exc
    if port is not None and port != 443:
        raise UnsafeURL(url, f"只允许 443 端口，收到 {port}")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise UnsafeURL(url, "不允许使用 IP 字面量")
    return parts


def _check_ip(raw_ip: str, host: str) -> None:
    """一个解析结果必须同时是「公网」且不是 IPv4 映射 / 转换地址。"""
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        raise UnsafeURL(host, f"域名解析到无法识别的地址：{raw_ip}") from None
    if isinstance(ip, ipaddress.IPv6Address):
        # ::ffff:127.0.0.1 这类映射地址 is_global 也可能为 True。
        mapped = ip.ipv4_mapped or ip.sixtofour
        if mapped is not None:
            raise UnsafeURL(host, f"域名解析到 IPv4 映射地址：{raw_ip}")
        for network in _NAT64_NETWORKS:
            if ip in network:
                raise UnsafeURL(host, f"域名解析到 NAT64 转换地址：{raw_ip}")
    if not ip.is_global:
        raise UnsafeURL(host, f"域名解析到非公网地址：{raw_ip}")


def _resolve_public(host: str) -> list[str]:
    """解析域名并只返回公网 IP；任何可疑地址都会让整次解析失败。"""
    now = time.monotonic()
    with _DNS_LOCK:
        cached = _DNS_CACHE.get(host)
    if cached and now - cached[0] < _DNS_TTL:
        return list(cached[1])
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise FetchError(host, f"DNS 解析失败：{exc}") from exc
    ips: list[str] = []
    for _family, _socktype, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0])
        _check_ip(raw_ip, host)
        if raw_ip not in ips:
            ips.append(raw_ip)
    if not ips:
        raise FetchError(host, "DNS 没有返回可用地址")
    # 并发时两个线程可能同时解析同一个域：后写的赢，只是多解析了一次，
    # 结论一样。宁可偶尔重复解析，也不让解析排进锁里串行。
    with _DNS_LOCK:
        _DNS_CACHE[host] = (now, ips)
    return ips


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """把 TCP 连接钉在已校验的 IP 上，但 SNI/证书仍按原域名校验。"""

    def __init__(self, host: str, ip: str, timeout: float, context: ssl.SSLContext,
                 deadline: float = 0.0) -> None:
        super().__init__(host, _PINNED_PORT, timeout=timeout, context=context)
        self._pinned_ip = ip
        self._deadline = deadline

    def connect(self) -> None:  # noqa: D401 - 标准库接口
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        if self._deadline > 0:
            self.sock.settimeout(_deadline_timeout(self._deadline, self.timeout))
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
        if self._deadline > 0:
            self.sock._deadline = self._deadline
            self.sock._request_timeout = self.timeout
            self.sock._arm_deadline()


# 空闲连接复用（旧 docwatch 的连接池思路）：71 个文档页、几十个前端文件如果
# 每个都重新握手 TLS，一轮要多花好几秒。只复用 GET / HEAD 的 keep-alive 连接；
# 带凭据的 POST（api.py 自己带 Connection: close）永远新建，避免重放请求。
# 一个 (host, ip) 只留一条空闲连接；池满时淘汰最旧的。
#
# **并发之后这个池是多线程共享的**：取 / 还 / 清都必须拿 _POOL_LOCK。
# 不锁的后果不是「慢一点」——两个线程同时改 OrderedDict 会把池改坏（同一条连接
# 被塞两次、popitem 撞空 KeyError），更糟的是同一条 socket 落到两个线程手里，
# 正文会串号，那比抓不到危险得多。
# 用全局锁而不是 thread-local：池按 (host, ip) 存，8 个 worker 抓同一个域时才
# 能复用同一批连接；锁只圈住「从池里拿出来 / 放回池里」这一瞬间，
# 网络往返、读正文、解压全在锁外。
_POOL_MAX_IDLE = 16
_POOL: "OrderedDict[tuple[str, str], _PinnedHTTPSConnection]" = OrderedDict()
_POOL_LOCK = threading.Lock()


def _close_quietly(conn: object) -> None:
    try:
        conn.close()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


def reset_pool() -> None:
    """关闭并清空空闲连接池（轮次开始 / 测试收尾用）。

    池是全局的（不是每线程一份），所以这里一次清掉所有线程留下的空闲连接。
    先摘空再关：close() 可能阻塞，不能让别的线程等在锁上。
    """
    stale: list[object] = []
    with _POOL_LOCK:
        while _POOL:
            _, conn = _POOL.popitem(last=False)
            stale.append(conn)
    for conn in stale:
        _close_quietly(conn)


def _take_conn(host: str, ip: str, timeout: float) -> tuple[_PinnedHTTPSConnection, bool]:
    """取一条可复用连接；没有空闲连接就新建。第二个值表示是不是复用的。

    拿到的连接归当前线程独占（已经从池里摘走），用完必须 _pool_conn 还回去，
    或者 close 掉；超时按本次请求重设，免得沿用上一个请求的旧超时。
    """
    with _POOL_LOCK:
        conn = _POOL.pop((host, ip), None)
    if conn is not None:
        try:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            return conn, True
        except (OSError, AttributeError):
            _close_quietly(conn)
    return _PinnedHTTPSConnection(host, ip, timeout, _SSL_CONTEXT), False


def _pool_conn(host: str, ip: str, conn: _PinnedHTTPSConnection) -> None:
    """把连接放回池；同一个 (host, ip) 只留一条，超出上限淘汰最旧的。

    被淘汰的旧连接先攒起来，出锁之后再关：close() 放在锁里会让所有 worker
    陪着一个正在关的 socket 排队。
    """
    stale: list[object] = []
    with _POOL_LOCK:
        old = _POOL.pop((host, ip), None)
        if old is not None:
            stale.append(old)
        while _POOL and len(_POOL) >= _POOL_MAX_IDLE:
            _, oldest = _POOL.popitem(last=False)
            stale.append(oldest)
        _POOL[(host, ip)] = conn
    for item in stale:
        _close_quietly(item)


def release_connection(conn, response, *, reuse: bool) -> None:
    """正文已读完且允许复用时回池；否则关闭响应与连接。"""
    if (reuse and conn is not None
            and not getattr(response, "will_close", True)
            and getattr(response, "isclosed", lambda: False)()):
        _pool_conn(conn.host, conn._pinned_ip, conn)
        return
    # Connection: close 时 socket 已交给响应，必须两边都关闭。
    _close_quietly(response)
    if conn is not None:
        _close_quietly(conn)


# ---------------------------------------------------------------- 本轮开销
# 以前只知道「这一轮比了几项」，不知道「这一轮花了多久、发了多少请求、多少是
# 304」。计数器按轮清零：run.py 在每个任务开始时取一次快照（reset=True），
# 任务结束时再取一次，差值就是这个任务的开销。
# 抓取已经是并发的（见 fetch_many），多线程会同时改这里，所以必须用锁；
# 锁里只有几个整数加法，相对网络往返可以忽略。
_STATS_LOCK = threading.Lock()
_STATS: dict[str, int] = {
    "requests": 0,      # 真正发出的 HTTP 请求数（含重定向 / 重试）
    "ok": 0,            # 200
    "not_modified": 0,  # 304：没变，服务端只回一个回执
    "failed": 0,        # 最终失败的抓取（重试用尽）
    "bytes": 0,         # 下载的正文总字节
    "elapsed_ms": 0,    # 单次请求耗时之和（并发后仍可加）
}


def _bump(**delta: int) -> None:
    with _STATS_LOCK:
        for key, value in delta.items():
            _STATS[key] = _STATS.get(key, 0) + int(value)


def _finish(response: "Response") -> "Response":
    """记一次成功的 HTTP 往返，然后把响应原样返回。"""
    _bump(requests=1, ok=int(response.status == 200),
          not_modified=int(response.status == 304),
          bytes=len(response.body or b""), elapsed_ms=response.elapsed_ms)
    return response


def stats_snapshot(*, reset: bool = False) -> dict[str, int]:
    """本轮到目前为止的开销快照；reset=True 时顺手清零（任务开始时用）。"""
    with _STATS_LOCK:
        snapshot = dict(_STATS)
        if reset:
            for key in _STATS:
                _STATS[key] = 0
    return snapshot


def pinned_request(host: str, ips: list[str], method: str, path: str, *,
                   headers: dict[str, str], body: bytes | None = None,
                   timeout: float | Callable[[], float],
                   deadline: float = 0.0,
                   ) -> tuple[http.client.HTTPResponse | None, Exception | None,
                              _PinnedHTTPSConnection | None]:
    """在已校验的公网 IP 上逐个尝试连接并发请求；返回 (响应, 最后错误, 连接)。

    fetch 与 api（带凭据）共用这一段：钉 IP、失败换下一个 IP 的行为必须只有
    一份。超时允许传函数，fetch 每换一个 IP 都要按本轮预算重算。
    第三个值交给调用方在读完正文后归还连接池；不归还就必须自己 close。
    """
    last_error: Exception | None = None
    reuse = (not deadline and method in ("GET", "HEAD")
             and str(headers.get("Connection") or "").lower() != "close")
    for ip in ips:
        attempt_timeout = timeout() if callable(timeout) else timeout
        attempt_deadline = min(deadline, time.monotonic() + attempt_timeout) if deadline else 0.0
        for attempt in range(2 if reuse else 1):
            if reuse:
                conn, was_pooled = _take_conn(host, ip, attempt_timeout)
            else:
                conn, was_pooled = (
                    _PinnedHTTPSConnection(host, ip, attempt_timeout, _SSL_CONTEXT,
                                           deadline=attempt_deadline),
                    False)
            try:
                if body is None:
                    conn.request(method, path, headers=headers)
                else:
                    conn.request(method, path, body=body, headers=headers)
                return conn.getresponse(), None, conn
            except (OSError, http.client.HTTPException, UnicodeError) as exc:
                last_error = exc
                _close_quietly(conn)
                if (deadline and isinstance(exc, TimeoutError)
                        and attempt_deadline >= deadline):
                    raise FetchBudgetExceeded(
                        path, "抓取时间预算已耗尽，停止继续请求") from exc
                # 复用的空闲连接可能已被服务端关掉：换一条新连接重试一次。
                # 只对 GET / HEAD 这样做，POST 不重放。
                if was_pooled and attempt == 0:
                    continue
                break
    return None, last_error, None


# ---------------------------------------------------------------- 解压 / 读正文

def _inflate(raw: bytes, wbits: int, url: str) -> bytes:
    """按指定窗口解码一段（可能多成员的 gzip）压缩流，总输出受上限约束。

    截断的压缩流不能静默当成完整正文：那会让哈希基于半截内容，制造假的
    「页面变化」并污染基线。因此必须校验 eof。
    """
    total = bytearray()
    pending = raw
    while pending:
        obj = zlib.decompressobj(wbits)
        remaining = MAX_BODY_BYTES + 1 - len(total)
        out = obj.decompress(pending, max(1, remaining))
        if obj.unconsumed_tail:
            raise TooLarge(url, f"解压后正文超过 {MAX_BODY_BYTES} 字节")
        total.extend(out)
        total.extend(obj.flush(max(1, MAX_BODY_BYTES + 1 - len(total))))
        if len(total) > MAX_BODY_BYTES:
            raise TooLarge(url, f"解压后正文超过 {MAX_BODY_BYTES} 字节")
        if not obj.eof:
            raise ParseError(url, "压缩流不完整")
        pending = obj.unused_data
        if pending and wbits < 16:
            raise ParseError(url, "压缩流包含多余数据")
    return bytes(total)


def _decompress_limited(raw: bytes, encoding: str, url: str) -> bytes:
    if not encoding or encoding.lower() == "identity":
        if len(raw) > MAX_BODY_BYTES:
            raise TooLarge(url, f"正文超过 {MAX_BODY_BYTES} 字节")
        return raw
    encoding = encoding.lower()
    try:
        if "gzip" in encoding:
            out = _inflate(raw, 16 + zlib.MAX_WBITS, url)
        elif "deflate" in encoding:
            try:
                out = _inflate(raw, zlib.MAX_WBITS, url)
            except zlib.error:
                out = _inflate(raw, -zlib.MAX_WBITS, url)
        else:
            # 不认识的编码不能当 identity 用：压缩字节会被当成正文写进基线。
            raise ParseError(url, f"不支持的 Content-Encoding：{encoding}")
    except TooLarge:
        raise
    except zlib.error as exc:
        raise ParseError(url, f"解压失败（{encoding}）：{exc}") from exc
    if len(out) > MAX_BODY_BYTES:
        raise TooLarge(url, f"解压后正文超过 {MAX_BODY_BYTES} 字节")
    return out


def _read_body(resp: http.client.HTTPResponse, url: str) -> bytes:
    """读正文；**收完必须和 Content-Length 对得上**，否则算抓取失败。

    http.client 的 read(amt) 在连接提前断开时只会短读、不抛 IncompleteRead，
    所以不核对长度的话，半截页面会被当成完整正文写进基线（D0-2 假变化 / 后续漏报）。
    """
    declared_raw = resp.getheader("Content-Length")
    declared = 0
    if declared_raw:
        try:
            declared = int(declared_raw)
        except ValueError:
            declared = 0
        if declared > MAX_COMPRESSED_BYTES:
            raise TooLarge(url, f"Content-Length 超过 {MAX_COMPRESSED_BYTES} 字节")
    chunks = bytearray()
    while True:
        if any(left is not None and left <= 0 for left in (round_remaining(), task_remaining())):
            raise FetchBudgetExceeded(url, "本轮或当前任务抓取预算耗尽，停止继续读取")
        chunk = resp.read(64 * 1024)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > MAX_COMPRESSED_BYTES:
            raise TooLarge(url, f"响应超过 {MAX_COMPRESSED_BYTES} 字节")
    if declared and len(chunks) != declared:
        raise ParseError(
            url, f"正文不完整：声明 {declared} 字节，实收 {len(chunks)} 字节"
        )
    return _decompress_limited(bytes(chunks), resp.getheader("Content-Encoding") or "", url)


# ---------------------------------------------------------------- 200 假页面 / 挑战页

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]*>")
# 脚本 / 样式里的文字用户看不见，算「正文」会让拦截页看起来内容很丰富。
_INLINE_CODE_RE = re.compile(r"<(script|style|noscript|template)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_SPACE_RE = re.compile(r"\s+")
_HTML_ROOT_RE = re.compile(r"<html\b|<!doctype\s+html", re.I)
_LINK_RE = re.compile(r"<a\b[^>]*\bhref\s*=", re.I)
# 静态 HTML 里的密码框：真实页面的登录框由前端脚本渲染，静态就有密码框的是被顶替成登录页。
_PASSWORD_INPUT_RE = re.compile(r"""<input\b[^>]*\btype\s*=\s*["']?password""", re.I)

_ALL_MARKERS = tuple(config.CHALLENGE_MARKERS) + CHALLENGE_MARKERS_ZH

# 页面类请求能接受的 Content-Type；XML 是 sitemap，不是假页面。
_PAGE_CONTENT_TYPES = ("html", "xml")


def _title_text(head: str) -> str:
    """取 <title> 的文字（去掉标签和多余空白）；没有标题返回空串。"""
    match = _TITLE_RE.search(head)
    if not match:
        return ""
    return _SPACE_RE.sub(" ", _TAG_RE.sub(" ", match.group(1))).strip()


def _visible_chars(head: str) -> int:
    """估算用户看得见的正文字数（去掉脚本、样式、标签、空白）。

    拦截页 / 空壳页几乎全是脚本和样式，可见正文只剩几行提示；文档站正相反。
    口径不追求和 extract.page_text 完全一致，只用来区分「薄壳」与「正文页」。
    """
    without_code = _INLINE_CODE_RE.sub(" ", head)
    return len(_SPACE_RE.sub("", _TAG_RE.sub(" ", without_code)))


def _looks_thin(head: str) -> bool:
    """薄壳页面：几乎没正文，也没有站内链接（导航 / 侧边栏）。

    拦截页、登录页、空壳页都长这样；文档站页面正文多、链接多，两个条件都不满足。
    用两个条件而不是只看字数，是为了不误杀「正文还没铺满前 20000 字」的正常大页面。
    """
    return (_visible_chars(head) < CHALLENGE_THIN_TEXT
            and len(_LINK_RE.findall(head)) < CHALLENGE_THIN_LINKS)


def looks_like_challenge(text: str, *, content_type: str = "",
                         thin: bool | None = None) -> str:
    """200 也可能是验证码 / WAF / 维护页。命中返回命中的特征，否则空串。

    按三种情形判定，避免误杀正常页面（误杀 = 漏报）：
    1. <title> 命中拦截特征（Cloudflare 的 "Just a moment..." / "Attention Required"
       都在标题）——标题命中就是拦截，页面多大都算；
    2. 正文很短（≤3000 字）时整段扫特征；
    3. 正文很长时只扫前 20000 字，且必须同时是「薄壳」（没正文、没链接）：
       错误码文档里正当地写着 access denied、正文和导航都很多，不会命中；
       大体积 WAF 页几乎全是脚本，特征词在第 3000 字之后也照样认出来。
    Content-Type / HTML 结构 / 登录壳这些结构校验在 _check_page_structure 里。
    """
    kind = (content_type or "").lower()
    if kind and not any(token in kind for token in ("html", "xml", "text/plain")):
        return ""
    body = text or ""
    head = body[:CHALLENGE_SCAN_CHARS]
    title = _title_text(head).lower()
    if title:
        for marker in _ALL_MARKERS:
            if marker in title:
                return marker
    lowered = head.lower()
    if len(body) <= CHALLENGE_SHORT_BODY:
        for marker in _ALL_MARKERS:
            if marker in lowered:
                return marker
        return ""
    if thin is None:
        thin = _looks_thin(head)
    if not thin:
        return ""
    for marker in _ALL_MARKERS:
        if marker in lowered:
            return marker
    return ""


def _wants_html(accept: str) -> bool:
    """调用方要的是页面：fetch / fetch_with_retry 的默认 Accept 就是 HTML。"""
    return "text/html" in (accept or "").lower()


def _check_page_structure(text: str, *, content_type: str, url: str, accept: str,
                          must_contain: tuple[str, ...] = (),
                          thin: bool | None = None) -> None:
    """页面类请求的 200 必须是真页面，否则抛 ContentError（按「没抓到」处理，D15）。

    - Content-Type 必须是 HTML/XML：200 的 JSON / 纯文本错误页不是页面，
      写进基线会让之后真变化全都看不见；
    - HTML 前 20000 字里必须有 <html / <!doctype html：整段 JSON 冒充 text/html 也拦下；
    - 薄壳 + 静态密码框 = 登录壳：被顶替成登录页时正文只剩几行提示；
    - 调用方给的品牌标识必须出现：WAF / 错误页换成通用壳时，靠品牌字样兜底。
    没有 Content-Type 时不加断言：类型都判断不了，宁可放过也不误杀。
    """
    if not _wants_html(accept):
        return
    kind = (content_type or "").strip().lower()
    if not kind:
        return
    if not any(token in kind for token in _PAGE_CONTENT_TYPES):
        raise ContentError(url, f"期望 HTML 页面，收到 Content-Type：{kind}")
    if "html" not in kind:
        return  # sitemap.xml：结构由 XML 解析负责，这里不重复判
    head = text[:CHALLENGE_SCAN_CHARS]
    if not _HTML_ROOT_RE.search(head):
        raise ContentError(url, "响应不是 HTML 页面结构（前 20000 字里没有 <html / <!doctype html）")
    if thin is None:
        thin = _looks_thin(head)
    if thin and _PASSWORD_INPUT_RE.search(head):
        raise ContentError(url, "页面是登录壳（薄壳 + 静态密码输入框），不是被监控的页面")
    for marker in must_contain:
        if marker and marker.lower() not in head.lower():
            raise ContentError(
                url, f"页面缺少已知品牌标识：{marker}（疑似 WAF / 错误页 / 假页面）")


# ---------------------------------------------------------------- 请求

def _discard_body(response: http.client.HTTPResponse, limit: int) -> bool:
    """尽量读掉正文；读取失败返回 False，由释放路径关闭。"""
    try:
        response.read(limit)
        return True
    except Exception:  # noqa: BLE001
        return False


def _confirmed_304(response: http.client.HTTPResponse, headers: dict[str, str], url: str) -> bool:
    """ETag 优先、Last-Modified 回退；两者都无法证明本轮未变时返回 False。"""
    requested_etag = str(headers.get("If-None-Match") or "").strip()
    returned_etag = str(response.getheader("ETag") or "").strip()
    if requested_etag and returned_etag:
        if _etag_token(requested_etag) != _etag_token(returned_etag):
            raise FetchError(url, "304 返回的 ETag 与本轮条件值不一致，不能判定内容未变")
        return True
    requested_since = str(headers.get("If-Modified-Since") or "").strip()
    returned_since = str(response.getheader("Last-Modified") or "").strip()
    if not requested_since or not returned_since:
        return False
    return _not_modified_since(requested_since, returned_since)


def _request(
    url: str,
    *,
    method: str,
    allowed_hosts: tuple[str, ...],
    accept: str,
    referer: str,
    timeout: float,
    extra_headers: dict[str, str] | None = None,
    must_contain: tuple[str, ...] = (),
    allow_empty: bool = False,
) -> Response:
    started = time.monotonic()
    current = url
    redirects = 0
    # 304 无法用条件头证明「和本轮手里的一致」时，丢掉条件头重抓一次全文。
    # 只允许降级一次：重抓仍然回 304 就按抓取失败处理，绝不默认「没变化」。
    drop_validators = False

    while True:
        timeout = _bounded_timeout(current, timeout)
        parts = validate_url(current, allowed_hosts=allowed_hosts)
        host = (parts.hostname or "").lower()
        ips = _resolve_public(host)
        timeout = _bounded_timeout(current, timeout)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        # 非 ASCII 路径在这里编码掉，否则 http.client 会用 ascii 编码请求行报错。
        path = urllib.parse.quote(path, safe=_SAFE_PATH)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Encoding": "gzip, deflate" if method == "GET" else "identity",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
            # GET / HEAD 复用连接；api.py 自己带 Connection: close，不受影响。
            "Connection": "keep-alive",
        }
        if extra_headers and not drop_validators:
            # 只允许条件请求头；Authorization 之类一律不许从这里进（凭据走 api.py）。
            for name, value in extra_headers.items():
                if name.lower() in _ALLOWED_EXTRA_HEADERS and value:
                    headers[name] = value
        if referer:
            try:
                validate_url(referer, allowed_hosts=allowed_hosts)
                headers["Referer"] = referer
            except FetchError:
                pass

        response, last_error, conn = pinned_request(
            host, ips, method, path, headers=headers,
            timeout=lambda: _bounded_timeout(current, timeout))
        if response is None:
            raise FetchError(current, f"连接失败：{type(last_error).__name__}: {last_error}")
        reuse = False
        try:
            timeout = _bounded_timeout(current, timeout)
            status = response.status
            if status in (301, 302, 303, 307, 308):
                location = response.getheader("Location") or ""
                reuse = _discard_body(response, 2048)
                if not location:
                    raise FetchError(current, f"HTTP {status} 没有 Location")
                if redirects >= MAX_REDIRECTS:
                    raise FetchError(current, f"重定向超过 {MAX_REDIRECTS} 跳")
                redirects += 1
                # 新地址回到 while 顶部，重新校验白名单 / 重新 DNS / 重新钉 IP。
                current = urllib.parse.urljoin(current, location)
                continue

            body = b""
            text_cache: str | None = None
            if status == 304:
                # 先读完再校验：校验失败或重抓时，finally 仍能按响应状态归还连接。
                reuse = _discard_body(response, 1)
                if not _confirmed_304(response, headers, current):
                    if extra_headers and not drop_validators:
                        drop_validators = True
                        continue
                    raise FetchError(current, "304 没有可用于校验的 ETag / Last-Modified，不能判定内容未变")
            elif status != 200:
                # 不读错误响应的正文：可能是压缩过的二进制，写进状态页只会是乱码。
                raise HTTPStatusError(
                    current, f"HTTP {status} {response.reason or ''}".strip(),
                    status=status,
                    retry_after=_retry_after_seconds(response.getheader("Retry-After")))

            elif method == "HEAD":
                reuse = _discard_body(response, 1)
            else:
                thin: bool | None = None
                try:
                    body = _read_body(response, current)
                except (OSError, http.client.HTTPException, UnicodeError) as exc:
                    # 读正文时断网 / 停滞，必须和「连不上」一样算抓取失败（否则不重试、
                    # 还会击穿到调用方把整轮打断）。
                    raise FetchError(current, f"读取正文失败：{type(exc).__name__}: {exc}") from exc
                if not body:
                    if not allow_empty:
                        raise ContentError(current, "HTTP 200 但正文为空")
                    text_cache = ""
                else:
                    content_type = response.getheader("Content-Type") or ""
                    kind = content_type.lower()
                    # 只有文本类响应需要解码做挑战页扫描；JS / CSS / 字体等资产再解一遍
                    # 只会白烧 CPU（调用方真要正文时走 Response.text，那里会解一次并缓存）。
                    if not kind or any(token in kind for token in ("html", "xml", "text/plain")):
                        text_cache = body.decode("utf-8", "replace")
                        thin = _looks_thin(text_cache[:CHALLENGE_SCAN_CHARS])
                        hit = looks_like_challenge(
                            text_cache, content_type=content_type, thin=thin)
                        if hit:
                            raise ContentError(current, f"疑似验证码 / 维护页（命中特征：{hit}）")
                    # 挑战页之外还有假页面（JSON 错误页 / 登录壳），同样按「没抓到」处理（D15）。
                    # 非文本类型的页面请求也要按 Content-Type 拦截，所以这里不能跳过。
                    _check_page_structure(text_cache or "", content_type=content_type,
                                          url=current, accept=accept,
                                          must_contain=must_contain, thin=thin)

                reuse = True
            return _finish(Response(
                url=url, final_url=current, status=status, body=body,
                headers={k.lower(): v for k, v in response.getheaders()},
                elapsed_ms=int((time.monotonic() - started) * 1000),
                redirects=redirects, _text_cache=text_cache,
            ))
        finally:
            release_connection(conn, response, reuse=reuse)


def fetch(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    accept: str = ACCEPT_HTML,
    referer: str = "",
    timeout: float = TIMEOUT,
    extra_headers: dict[str, str] | None = None,
    must_contain: tuple[str, ...] = (),
    allow_empty: bool = False,
) -> Response:
    """抓一个 URL；自动跟随最多 5 跳重定向，每一跳重新校验白名单。

    must_contain 是页面必须出现的品牌标识（如 deepseek）：WAF / 错误页换成通用壳时，
    结构校验看不出来，但品牌字样会缺。只对调用方明确要求的页面生效，避免误杀。
    返回 304 表示「服务端说和你手里那份一样」，这是「没变化」的合法证据。
    """
    return _request(url, method="GET", allowed_hosts=allowed_hosts, accept=accept,
                    referer=referer, timeout=timeout, extra_headers=extra_headers,
                    must_contain=must_contain, allow_empty=allow_empty)


def head(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    timeout: float = TIMEOUT,
) -> Response:
    """只发 HEAD，拿状态码和响应头（不读正文）。

    用于官方 APK 这类大文件。**没有可用的校验头就抛 ContentError**：
    拿不到 ETag / Last-Modified / Content-Length 时根本无法判断「有没有变」，
    必须按「没抓到」处理，绝不能默认成「没变化」（D15 / D24）。
    """
    response = _request(url, method="HEAD", allowed_hosts=allowed_hosts, accept=ACCEPT_ANY,
                        referer="", timeout=timeout)
    if not response.validators():
        raise ContentError(url, "HEAD 没有返回 ETag / Last-Modified / Content-Length，无法判断是否变化")
    return response


# ---------------------------------------------------------------- 重试

def is_retryable(exc: BaseException) -> bool:
    """这次失败值不值得重试。不安全的 URL、预算耗尽、内容问题重试也没用。"""
    if isinstance(exc, (UnsafeURL, FetchBudgetExceeded, TooLarge, ParseError, ContentError)):
        return False
    if isinstance(exc, HTTPStatusError):
        return exc.status in RETRYABLE_STATUS
    return isinstance(exc, FetchError)


def _with_retry(call, *, retries: int, backoff: float):
    attempt = 0
    while True:
        try:
            return call()
        except FetchError as exc:
            attempt += 1
            if attempt > retries or not is_retryable(exc):
                # 预算用完不是「抓失败」：那只是这一轮没轮到，别把账算到来源头上。
                if not isinstance(exc, FetchBudgetExceeded):
                    _bump(failed=1)
                raise
            retry_after = exc.retry_after if isinstance(exc, HTTPStatusError) else 0.0
            wait = max(retry.linear(attempt, backoff), retry_after)
            limits = [left for left in (round_remaining(), task_remaining()) if left is not None]
            # 30s 是本次允许同步等待的上限，不是改短服务端冷却的上限。
            if retry_after > 30.0 or (limits and wait + 1.0 > min(limits)):
                # 不假报抓取失败；此处仅处理本次重试，不持久化跨轮冷却。
                raise FetchBudgetExceeded(
                    exc.url, "没有足够预算完成退避重试；上次响应：" + exc.reason,
                    status=exc.status) from exc
            if wait > 0:
                time.sleep(wait)


def fetch_with_retry(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    accept: str = ACCEPT_HTML,
    referer: str = "",
    timeout: float = TIMEOUT,
    retries: int = config.FETCH_RETRIES,
    backoff: float = 1.0,
    extra_headers: dict[str, str] | None = None,
    must_contain: tuple[str, ...] = (),
    allow_empty: bool = False,
) -> Response:
    """抓取失败按需重试（D0：宁可多抓一遍，也不能漏）。

    allow_empty=True 时，HTTP 200 空正文先立刻重抓一次；仍为空才返回空响应，
    交给页面比对按「空页照常发布」处理（P1-7 / D17）。
    """
    headers = dict(extra_headers or {})

    def call() -> Response:
        empty_retried = False
        response = fetch(url, allowed_hosts=allowed_hosts, accept=accept,
                         referer=referer, timeout=timeout, extra_headers=headers,
                         must_contain=must_contain, allow_empty=allow_empty)
        if allow_empty and response.status == 200 and not response.body and not empty_retried:
            empty_retried = True
            response = fetch(url, allowed_hosts=allowed_hosts, accept=accept,
                             referer=referer, timeout=timeout, extra_headers=headers,
                             must_contain=must_contain, allow_empty=allow_empty)
        return response

    return _with_retry(call, retries=retries, backoff=backoff)


def head_with_retry(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    timeout: float = TIMEOUT,
    retries: int = config.FETCH_RETRIES,
    backoff: float = 1.0,
) -> Response:
    return _with_retry(
        lambda: head(url, allowed_hosts=allowed_hosts, timeout=timeout),
        retries=retries, backoff=backoff,
    )


# ---------------------------------------------------------------- 批量并发抓取
#
# 一轮要抓 71 个页面 + 几十个前端文件，顺序抓时时间几乎全花在等网络上
# （实测 200 个 URL 顺序 10.25 秒）。并发只省「等」，不省「抓」：每个请求走的
# 还是 fetch() 本身，所以白名单 / 逐跳校验 / Content-Length 核对 / 拦截页识别 /
# 钉 IP 一条都没被绕过去，安全语义和顺序版完全一致。
#
# 并发数默认 16：2026-12-11 实测（服务器抓 60 个文档页）8 并发 0.59s、16 并发
# 0.38s，吞吐约 1.5~2 倍且零失败；抓的是同一批官方站点，再高要先评估对方压力，
# 所以上限仍是 MAX_FETCH_WORKERS。要更快就调 PIPELINE_FETCH_WORKERS。
# （读环境变量复用 config._env_int：空值 / 空白按「没配置」用默认值，
# 免得 env 里写成 PIPELINE_FETCH_WORKERS= 让 import 期抛错、六个来源全停。）
FETCH_WORKERS = config._env_int("PIPELINE_FETCH_WORKERS", 16)
MAX_FETCH_WORKERS = 32


@dataclass(frozen=True)
class FetchJob:
    """批量抓取里的一个请求：URL 和「这一次请求自己的选项」捆在一起。

    不写成平行列表（urls + headers 各一份）是因为并发回来的结果必须和输入
    一一对应：选项跟着 URL 走，调用方按同一个列表的索引取结果就不会错位。
    默认值就是页面请求，裸 URL 走 _as_job 也按页面抓。
    """

    url: str
    method: str = "GET"
    accept: str = ACCEPT_HTML
    referer: str = ""
    timeout: float = TIMEOUT
    extra_headers: dict[str, str] | None = None
    must_contain: tuple[str, ...] = ()
    retries: int = config.FETCH_RETRIES
    backoff: float = 1.0
    allow_empty: bool = False


def _as_job(item: "FetchJob | str") -> FetchJob:
    """裸 URL 按「默认页面请求」处理，省得每个调用点自己包一层。"""
    if isinstance(item, FetchJob):
        return item
    if isinstance(item, str):
        return FetchJob(url=item)
    raise TypeError(f"批量抓取只接受 FetchJob 或 URL 字符串，收到 {type(item).__name__}")


def _worker_count(workers: int | None) -> int:
    """实际并发数：None 取配置默认值，其余夹在 1..MAX_FETCH_WORKERS 之间。

    下限留 1 是为了「关掉并发」还能走同一条代码路径（workers=1 就是原来的顺序抓，
    也是测试里对照的基准）；上限防手滑，不能无限并发。
    """
    count = FETCH_WORKERS if workers is None else int(workers)
    return max(1, min(MAX_FETCH_WORKERS, count))


def _run_job(job: FetchJob, allowed_hosts: tuple[str, ...]) -> Response:
    """跑一个 job：走的就是顺序版那两个入口，重试 / 预算语义都不变。"""
    method = (job.method or "GET").upper()
    if method == "HEAD":
        return head_with_retry(job.url, allowed_hosts=allowed_hosts,
                               timeout=job.timeout, retries=job.retries,
                               backoff=job.backoff)
    if method != "GET":
        # 只有 GET / HEAD 在这条出口上有安全语义；别的动词不在这里开新口子
        # （要带凭据的请求走 api.py）。
        raise ValueError(f"批量抓取只支持 GET / HEAD，收到 {job.method}")
    return fetch_with_retry(
        job.url, allowed_hosts=allowed_hosts, accept=job.accept,
        referer=job.referer, timeout=job.timeout, retries=job.retries,
        backoff=job.backoff, extra_headers=job.extra_headers,
        must_contain=job.must_contain, allow_empty=job.allow_empty)


def _settle_job(job: FetchJob, allowed_hosts: tuple[str, ...]) -> "Response | FetchError":
    """把「抓失败」变成返回值：一个 URL 的失败不能带走整批。"""
    try:
        return _run_job(job, allowed_hosts)
    except FetchError as exc:
        return exc


def fetch_many(
    jobs: Sequence["FetchJob | str"],
    *,
    allowed_hosts: tuple[str, ...],
    workers: int | None = None,
) -> list["Response | FetchError"]:
    """并发抓一批 URL，结果**严格按输入顺序**返回，单个失败只影响它自己。

    返回列表与输入一一对应：成功是 Response，失败是那个 FetchError 实例
    （不是抛出来）。下游 diff 依赖顺序，所以这里按提交顺序取结果，绝不按
    「谁先回来」排——否则同一批 URL 两轮之间的顺序会自己变。

    为什么失败是返回值不是异常：顺序版本来就是一个 URL 失败只影响它自己那一项，
    并发版必须一模一样；一个 404 不该让整轮 71 页白抓。非 FetchError 的异常
    属于代码 bug（比如传了 POST），照旧往上抛——吞掉就等于把 bug 变成静默失败。

    重试在各自线程里做（和顺序版同一个 _with_retry），所以 429 的等待不会拖住
    别的 URL；代价是重试期间占着一个 worker，不必为它再做一层调度。
    """
    queue = [_as_job(item) for item in jobs]
    if not queue:
        return []
    count = _worker_count(workers)
    # 只有一个请求、或显式要 1 个线程：不开线程池。省一次建池开销，也让
    # 「并发版 == 顺序版」在测试里有一条最直接的对照路径。
    if len(queue) <= 1 or count == 1:
        return [_settle_job(job, allowed_hosts) for job in queue]
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(count, len(queue)), thread_name_prefix="fetch") as pool:
        futures = [pool.submit(_settle_job, job, allowed_hosts) for job in queue]
        # 按提交顺序取结果（不是 as_completed）：顺序就是契约。
        return [future.result() for future in futures]


def parse_json_response(
    response: Response,
    *,
    expect: type | tuple[type, ...] = dict,
) -> dict | list:
    """把一个已抓到的响应按 fetch_json 的口径校验并解析（条件请求复用同一套判定）。"""
    url = response.url
    content_type = response.content_type
    if content_type and "json" not in content_type and "text/plain" not in content_type:
        raise ParseError(url, f"Content-Type 不是 JSON：{content_type}")
    try:
        data = json.loads(response.text)
    except ValueError as exc:
        raise ParseError(url, f"JSON 解析失败：{exc}") from exc
    if not isinstance(data, expect):
        expected = "对象" if expect is dict else "数组" if expect is list else str(expect)
        raise ParseError(url, f"JSON 顶层不是{expected}")
    return data


def fetch_json(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    referer: str = "",
    expect: type | tuple[type, ...] = dict,
    retries: int = config.FETCH_RETRIES,
    extra_headers: dict[str, str] | None = None,
) -> dict | list:
    """抓 JSON；默认要求顶层是对象，需要数组时显式传 expect=list。

    走带重试的入口：GitHub / npm 这类接口一次瞬时 429/503 不该让整项失败。
    extra_headers 用于条件请求（B-01）：调用方要自己判断 304 时，改用
    fetch_with_retry + parse_json_response，别走这个入口。
    """
    response = fetch_with_retry(url, allowed_hosts=allowed_hosts, accept=ACCEPT_JSON,
                                referer=referer, retries=retries,
                                extra_headers=extra_headers)
    return parse_json_response(response, expect=expect)
