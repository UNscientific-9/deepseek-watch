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
- 200 响应也可能是验证码 / 维护页，命中特征按「没抓到」处理（D15），不能当正文写进基线。

失败语义（这是本项目最容易出错的地方）：
- 抓取失败一律抛 FetchError 子类，调用方只处理这一种异常即可；
- 「没抓到」= 抛异常，绝不返回空内容 / 半截内容冒充成功；
- 预算耗尽抛 FetchBudgetExceeded（kind=budget），它和真失败是两件事（D24/D25）。
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field

from . import config

MAX_COMPRESSED_BYTES = 4 * 1024 * 1024
MAX_BODY_BYTES = config.FETCH_MAX_BYTES
MAX_REDIRECTS = config.FETCH_MAX_REDIRECTS
TIMEOUT = config.FETCH_TIMEOUT
USER_AGENT = config.USER_AGENT
ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
ACCEPT_ANY = "*/*"
ACCEPT_JSON = "application/json, text/plain, */*"

# 值得重试的状态码；4xx（除 408/425/429）重试也没用。
RETRYABLE_STATUS = (408, 425, 429, 500, 502, 503, 504)

# 验证码 / 维护页：只在 <title> 或极短正文里认，避免误杀正常文档页。
CHALLENGE_SCAN_CHARS = 3000
CHALLENGE_SHORT_BODY = 3000
CHALLENGE_MARKERS_ZH = (
    "人机验证", "安全验证", "访问验证", "请完成验证", "访问过于频繁",
    "请稍后重试", "正在验证您的浏览器",
)

# 建一次就够：Windows 上每次 create_default_context() 约 75ms，
# 70 页一轮光建 context 就要 5 秒，白吃整轮时间预算。
_SSL_CONTEXT = ssl.create_default_context()
_SSL_CONTEXT.minimum_version = ssl.TLSVersion.TLSv1_2

_DNS_CACHE: dict[str, tuple[float, list[str]]] = {}
_DNS_TTL = 300.0
_ROUND_DEADLINE = 0.0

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


def set_round_deadline(seconds: float) -> None:
    global _ROUND_DEADLINE
    budget = float(seconds or 0)
    _ROUND_DEADLINE = time.monotonic() + budget if budget > 0 else 0.0


def clear_round_deadline() -> None:
    """一轮跑完必须清掉，否则下一轮每个请求都会立刻说「预算耗尽」。"""
    global _ROUND_DEADLINE
    _ROUND_DEADLINE = 0.0


def round_remaining() -> float | None:
    if not _ROUND_DEADLINE:
        return None
    return _ROUND_DEADLINE - time.monotonic()


def _bounded_timeout(url: str, timeout: float) -> float:
    remaining = round_remaining()
    if remaining is None:
        return timeout
    if remaining <= 0:
        raise FetchBudgetExceeded(url, "本轮巡检已到抓取时间预算，停止继续抓取")
    return min(timeout, max(1.0, remaining))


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

    def __init__(self, url: str, reason: str, status: int = 0) -> None:
        self.url = sanitize_text(url, 500)
        self.reason = sanitize_text(reason)
        self.status = status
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
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return False
    for allowed in allowed_hosts:
        candidate = allowed.lower().rstrip(".")
        # 必须是同域或子域：不能写成 endswith('deepseek.com')，
        # 否则 evil-deepseek.com 也会被放过。
        if host == candidate or host.endswith("." + candidate):
            return True
    return False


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
    _DNS_CACHE[host] = (now, ips)
    return ips


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """把 TCP 连接钉在已校验的 IP 上，但 SNI/证书仍按原域名校验。"""

    def __init__(self, host: str, ip: str, timeout: float, context: ssl.SSLContext) -> None:
        super().__init__(host, 443, timeout=timeout, context=context)
        self._pinned_ip = ip

    def connect(self) -> None:  # noqa: D401 - 标准库接口
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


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
        remaining = round_remaining()
        if remaining is not None and remaining <= 0:
            raise FetchBudgetExceeded(url, "本轮巡检已到抓取时间预算，停止继续读取")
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


# ---------------------------------------------------------------- 验证码 / 维护页

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


_ALL_MARKERS = tuple(config.CHALLENGE_MARKERS) + CHALLENGE_MARKERS_ZH


def looks_like_challenge(text: str, *, content_type: str = "") -> str:
    """200 也可能是验证码 / WAF / 维护页。命中返回命中的特征，否则空串。

    判定只看两处，避免误杀正常页面（误杀 = 漏报）：
    1. <title> 里出现拦截特征（Cloudflare 的 "Just a moment..." / "Attention Required" 都在标题）；
    2. 正文短于 3000 字符且前 3000 字符里出现特征。
    错误码文档里正当地出现 access denied 这类词，标题正常、正文几万字，不会命中。
    """
    if content_type and not any(k in content_type for k in ("html", "xml", "text/plain")):
        return ""
    body = text or ""
    markers = _ALL_MARKERS
    head = body[:CHALLENGE_SCAN_CHARS]
    match = _TITLE_RE.search(head)
    title = (match.group(1) if match else "").lower()
    if title:
        for marker in markers:
            if marker in title:
                return marker
    if len(body) <= CHALLENGE_SHORT_BODY:
        lowered = head.lower()
        for marker in markers:
            if marker in lowered:
                return marker
    return ""


# ---------------------------------------------------------------- 请求

def _request(
    url: str,
    *,
    method: str,
    allowed_hosts: tuple[str, ...],
    accept: str,
    referer: str,
    timeout: float,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    started = time.monotonic()
    current = url
    redirects = 0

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
            "Connection": "close",
        }
        if extra_headers:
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

        last_error: Exception | None = None
        response: http.client.HTTPResponse | None = None
        for ip in ips:
            attempt_timeout = _bounded_timeout(current, timeout)
            conn = _PinnedHTTPSConnection(host, ip, attempt_timeout, _SSL_CONTEXT)
            try:
                conn.request(method, path, headers=headers)
                response = conn.getresponse()
                break
            except (OSError, http.client.HTTPException, UnicodeError) as exc:
                last_error = exc
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        if response is None:
            raise FetchError(current, f"连接失败：{type(last_error).__name__}: {last_error}")
        timeout = _bounded_timeout(current, timeout)

        status = response.status
        if status in (301, 302, 303, 307, 308):
            location = response.getheader("Location") or ""
            try:
                response.read(2048)
            except Exception:  # noqa: BLE001
                pass
            if not location:
                raise FetchError(current, f"HTTP {status} 没有 Location")
            if redirects >= MAX_REDIRECTS:
                raise FetchError(current, f"重定向超过 {MAX_REDIRECTS} 跳")
            redirects += 1
            # 新地址回到 while 顶部，重新校验白名单 / 重新 DNS / 重新钉 IP。
            current = urllib.parse.urljoin(current, location)
            continue

        if status == 304:
            # 304 = 服务端确认「和你手里那份一样」，是「没变化」的合法证据。
            try:
                response.read(1)
            except Exception:  # noqa: BLE001
                pass
            return Response(url=url, final_url=current, status=304, body=b"",
                            headers={k.lower(): v for k, v in response.getheaders()},
                            elapsed_ms=int((time.monotonic() - started) * 1000),
                            redirects=redirects)

        if status != 200:
            # 不读错误响应的正文：可能是压缩过的二进制，写进状态页只会是乱码。
            raise HTTPStatusError(current, f"HTTP {status} {response.reason or ''}".strip(),
                                  status=status)

        if method == "HEAD":
            try:
                response.read(1)
            except Exception:  # noqa: BLE001
                pass
            body = b""
        else:
            try:
                body = _read_body(response, current)
            except (OSError, http.client.HTTPException, UnicodeError) as exc:
                # 读正文时断网 / 停滞，必须和「连不上」一样算抓取失败（否则不重试、
                # 还会击穿到调用方把整轮打断）。
                raise FetchError(current, f"读取正文失败：{type(exc).__name__}: {exc}") from exc
            if not body:
                raise ContentError(current, "HTTP 200 但正文为空")
            hit = looks_like_challenge(body.decode("utf-8", "replace"),
                                       content_type=response.getheader("Content-Type") or "")
            if hit:
                raise ContentError(current, f"疑似验证码 / 维护页（命中特征：{hit}）")

        return Response(
            url=url,
            final_url=current,
            status=status,
            body=body,
            headers={k.lower(): v for k, v in response.getheaders()},
            elapsed_ms=int((time.monotonic() - started) * 1000),
            redirects=redirects,
        )


def fetch(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    accept: str = ACCEPT_HTML,
    referer: str = "",
    timeout: float = TIMEOUT,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    """抓一个 URL；自动跟随最多 5 跳重定向，每一跳重新校验白名单。

    返回 304 表示「服务端说和你手里那份一样」，这是「没变化」的合法证据。
    """
    return _request(url, method="GET", allowed_hosts=allowed_hosts, accept=accept,
                    referer=referer, timeout=timeout, extra_headers=extra_headers)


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
                raise
            wait = backoff * attempt
            remaining = round_remaining()
            if remaining is not None:
                if remaining <= 1.0:
                    raise
                wait = min(wait, max(0.0, remaining - 1.0))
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
) -> Response:
    """抓取失败按需重试（D0：宁可多抓一遍，也不能漏）。"""
    headers = dict(extra_headers or {})
    return _with_retry(
        lambda: fetch(url, allowed_hosts=allowed_hosts, accept=accept,
                      referer=referer, timeout=timeout, extra_headers=headers),
        retries=retries, backoff=backoff,
    )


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


def fetch_json(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    referer: str = "",
    expect: type | tuple[type, ...] = dict,
    retries: int = config.FETCH_RETRIES,
) -> dict | list:
    """抓 JSON；默认要求顶层是对象，需要数组时显式传 expect=list。

    走带重试的入口：GitHub / npm 这类接口一次瞬时 429/503 不该让整项失败。
    """
    response = fetch_with_retry(url, allowed_hosts=allowed_hosts, accept=ACCEPT_JSON,
                                referer=referer, retries=retries)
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
