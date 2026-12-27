#!/usr/bin/env python3
"""把本地仓库的服务器侧代码同步到 watch-server。

只同步白名单内的源码：
  watchsite/  webwatch/  docwatch/  pipeline/  以及十六个 systemd 单元文件
密钥排除采用「扩展名白名单 + 敏感文件名黑名单」双层策略：
源码目录里只收集 .py/.md/.html/.service/.timer/.mjs，并额外拒绝 .dev.vars*、auth.json、
token.json、api_key*、service-account.json、creds.json 等凭据名。

脚本会先算本地内容哈希，与服务器 /var/lib/deepseek-sync/last-hash 比较；
哈希同时包含 deploy/sync-server-apply.sh（服务器 helper），只改 helper 也会触发部署。
一致时不做任何事。部署由服务器端 /usr/local/sbin/deepseek-sync-apply 完成，
它会做语法检查、备份、按部署前状态暂停/恢复 timer（旧链三个 + 流水线五个），
并保留最近 3 份代码备份。

用法：
  python deploy/sync_server.py            # 有变化才部署
  python deploy/sync_server.py --force    # 忽略上次哈希，强制部署
  python deploy/sync_server.py --dry-run  # 只列出将要同步的文件
  python deploy/sync_server.py --check    # 只比较本地与服务器是否同步（不部署）
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import sshconfig  # noqa: E402

SSH_CONFIG = sshconfig.config_path()
SSH_HOST = sshconfig.host()
LOG_PATH = ROOT / ".tmp" / "sync-server.log"
REMOTE_HELPER = "/usr/local/sbin/deepseek-sync-apply"
REMOTE_MARKER = "/var/lib/deepseek-sync/last-hash"

# pipeline/ 是重构后的统一流水线，只有 .py（含 tests/），没有 data/ 目录；
# 唯一例外是 pipeline/monitoring/ 下的 .json 监控清单（见 MANIFEST_DIRS）；
# 运行数据固定在 /var/lib/deepseek-pipeline，证据快照不会出现在仓库里，
# 扩展名白名单（.py/.md/.html/.service/.timer/.mjs）挡住 SQLite / 其他 JSON / 证据文件。
# 旧链路仍同步，但允许缺失。新增现役目录或单元只放入下面的必需清单。
RETIRING_ROOTS = ("watchsite", "webwatch", "docwatch")
RETIRING_UNITS = (
    "deploy/deepseek-watch-push.service",
    "deploy/deepseek-watch-push.timer",
    "deploy/deepseek-webwatch.service",
    "deploy/deepseek-webwatch.timer",
    "docwatch/deploy/docwatch-v2.service",
    "docwatch/deploy/docwatch-v2.timer",
)
ALLOWED_ROOTS = (*RETIRING_ROOTS, "pipeline")
UNIT_FILES = (
    *RETIRING_UNITS,
    # 统一流水线的轻量轮（5 分钟）与每日全量对账单元：按部署前 timer 快照恢复启用状态。
    "deploy/deepseek-pipeline.service",
    "deploy/deepseek-pipeline.timer",
    "deploy/deepseek-pipeline-full.service",
    "deploy/deepseek-pipeline-full.timer",
    # 每日日报邮件（07:00）：只读库 + 发一封邮件，按部署前 timer 快照恢复启用状态。
    "deploy/deepseek-pipeline-daily.service",
    "deploy/deepseek-pipeline-daily.timer",
    # 判读独立服务（2026-12-10 从流水线拆出来）：每 1 分钟消费待判读队列。
    # 它和轻量轮一起才构成完整链路，缺一个都会让事件停在「待判读」不上站。
    "deploy/deepseek-judge.service",
    "deploy/deepseek-judge.timer",
    # 回放临时材料每小时清理：只安装、不启用；已启用时由部署脚本按原状态暂停/恢复。
    "deploy/deepseek-replay-retention.service",
    "deploy/deepseek-replay-retention.timer",
)
# 判读 agent 的工作区要从服务器上复制一份 q.py（pipeline/judge_agent._QUERY_SRC 按
# /opt/deepseek-pipeline/tools/judge_query.py 找）。tools/ 是本地开发工具目录，不整包
# 上服务器，只把这一份按必需文件同步；缺了它每条 agent 判读都会失败（导航手册强制
# 要求模型跑 q.py 自检），所以缺失必须直接报错，不能静默跳过。
EXTRA_FILES = (
    "tools/judge_query.py",
    # 历史回放：在服务器上用真实证据跑判读，量时间 / 轮次 / 用量 / 卡点。
    # replay_batch 依赖 replay_agent，两份必须一起上，缺一个都跑不起来。
    "tools/replay_agent.py",
    "tools/replay_batch.py",
)

# 服务器端 helper 单独纳入哈希（不进归档）；这样只改 helper 也会触发部署。
HELPER_FILE = "deploy/sync-server-apply.sh"

# 源码目录只允许这些扩展名；其余（.json/.txt/.vars/.pem...）一律不收集。
# .mjs 是 prettier 常驻进程的脚本（pipeline/prettier_daemon.mjs）：不同步过去，
# 服务器上就会一直回退成「每个文件起一次 Node」，不报错但白丢提速。
ALLOWED_SOURCE_SUFFIXES = {".py", ".md", ".html", ".service", ".timer", ".mjs"}

# 监控清单是运行时会读的数据文件，但只允许出现在这个目录里；不要全局放开
# .json/.toml，否则凭据、缓存、证据 JSON 都会重新进入同步清单。
MANIFEST_DIRS = {"pipeline/monitoring": {".json"}}

# 只跳过这些目录/文件名/后缀；源码目录只收集扩展名白名单内的文件。
EXCLUDED_DIR_NAMES = {"__pycache__", ".pytest_cache", "data", "backups", "out", ".tmp"}
EXCLUDED_FILE_NAMES = {
    "env", ".env", ".env.local", ".env.production", ".env.development",
    ".dev.vars", ".dev.vars.local", ".dev.vars.production",
    "auth.json", "token.json", "creds.json", "credentials.json",
    "secrets.json", "service-account.json", "service_account.json",
    "api_key", "api-key", "apikey", "api_key.txt",
    "secrets", "credentials", "id_rsa", "id_ed25519",
}
# 敏感文件名判定（P2-33）：按“词”匹配，不做任意子串匹配。
# 原先 "token"/"secret" 等子串黑名单会把 watchsite/tokenizer.py、
# webwatch/apikey_usage.py 这类合法源码静默排除。现在只把明确的凭据类
# 文件名视为敏感；命中时 collect_files() 显式告警，--check 返回非零。
SENSITIVE_STEM_SEGMENTS = {
    "secret", "secrets", "credential", "credentials",
    "password", "passwords", "passwd", "token", "tokens",
}
SENSITIVE_EXACT_STEMS = {
    "apikey", "api_key", "api-key", "privatekey", "private_key", "private-key",
    "serviceaccount", "service_account", "service-account",
}
# 运行时真正会读取的 .md（docwatch 提示词）；其余 .md 属于 docs。
RUNTIME_DOC_FILES = {
    "docwatch/AGENT.md",
}
# 最近一次 collect_files() 里因敏感文件名被排除的路径（供 main 告警/拒绝）。
LAST_SENSITIVE_SKIPPED: list[str] = []
QUIET = False


def _log(message: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(f"{stamp} {message}\n")


def _say(message: str) -> None:
    if not QUIET:
        print(message)
    _log(message)


def _is_sensitive_source_name(name: str) -> bool:
    """判断白名单扩展名内的文件名是否像凭据文件。

    只按分隔后的“词”匹配，避免 tokenizer.py / apikey_usage.py 被误伤；
    apikey、api_key 等组合名仅在整名等于这些词时才算敏感。
    """
    stem = Path(name).stem.lower()
    if stem in SENSITIVE_EXACT_STEMS:
        return True
    segments = [part for part in re.split(r"[._\-]+", stem) if part]
    return any(segment in SENSITIVE_STEM_SEGMENTS for segment in segments)


def _exclusion_reason(rel: str, name: str) -> str:
    """返回排除原因；空串表示参与同步。"""
    parts = rel.split("/")
    if any(part in EXCLUDED_DIR_NAMES for part in parts):
        return "directory"
    lower = name.lower()
    if lower in EXCLUDED_FILE_NAMES or lower.startswith(".env") or lower.startswith(".dev.vars"):
        return "filename"
    suffix = Path(name).suffix.lower()
    # 白名单优先：未知扩展名一律不收集（凭据文件通常落在 .json/.txt/.vars/.db/.pem 等）。
    allowed_suffixes = set(ALLOWED_SOURCE_SUFFIXES)
    for directory, extra_suffixes in MANIFEST_DIRS.items():
        if rel == directory or rel.startswith(directory + "/"):
            allowed_suffixes |= extra_suffixes
            break
    if suffix not in allowed_suffixes:
        return "extension"
    if _is_sensitive_source_name(name):
        return "sensitive-name"
    return ""


def _is_excluded(rel: str, name: str) -> bool:
    return bool(_exclusion_reason(rel, name))


def _append_fixed(
    files: list[tuple[Path, str]],
    seen: set[str],
    rels: tuple[str, ...],
    missing_label: str,
    retiring: tuple[str, ...] = (),
) -> None:
    """把固定清单里的文件加入 files；缺失时按清单语义报错或跳过退役项。"""
    for rel in rels:
        path = ROOT / rel
        if not path.is_file():
            if rel in retiring:
                # 旧 unit 已删：正式切换后这些 unit 本来就要从白名单里移除。
                print(f"warning: 旧链路 unit 已不存在，跳过：{rel}", file=sys.stderr)
                _log(f"WARN retiring unit missing: {rel}")
                continue
            raise RuntimeError(f"missing {missing_label}: {rel}")
        if rel in seen:
            continue
        seen.add(rel)
        files.append((path, rel))


def _source_candidates(root: Path) -> Iterator[Path]:
    """不进已排除的目录；调用方仍按原顺序和规则筛选文件。"""
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if name not in EXCLUDED_DIR_NAMES]
        current_path = Path(current)
        yield from (current_path / name for name in names)


def collect_files() -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    seen: set[str] = set()
    sensitive_skipped: list[str] = []
    LAST_SENSITIVE_SKIPPED.clear()
    for root_name in ALLOWED_ROOTS:
        root = ROOT / root_name
        if not root.is_dir():
            if root_name in RETIRING_ROOTS:
                # 旧链路目录已删：跳过而不是报错，否则删代码当天连 --check 都跑不了。
                print(f"warning: 旧链路目录已不存在，跳过：{root_name}", file=sys.stderr)
                _log(f"WARN retiring root missing: {root_name}")
                continue
            raise RuntimeError(f"missing source directory: {root}")
        for path in sorted(_source_candidates(root)):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel in seen:
                continue
            reason = _exclusion_reason(rel, path.name)
            if reason == "sensitive-name":
                # 不静默丢文件：明确告警，由 main 决定让 --check 非零 / 拒绝部署。
                sensitive_skipped.append(rel)
                print(f"warning: 敏感文件名未参与同步（需人工确认）：{rel}", file=sys.stderr)
                _log(f"WARN sensitive-name skipped: {rel}")
            if reason:
                continue
            seen.add(rel)
            files.append((path, rel))
    _append_fixed(files, seen, EXTRA_FILES, "required file")
    _append_fixed(files, seen, UNIT_FILES, "unit file", RETIRING_UNITS)
    for directory, suffixes in MANIFEST_DIRS.items():
        base = ROOT / directory
        if not base.is_dir():
            raise RuntimeError(f"missing manifest directory: {directory}")
        found = [path for path in base.rglob("*")
                 if path.is_file() and not path.is_symlink()
                 and path.suffix.lower() in suffixes]
        if not found:
            raise RuntimeError(f"missing manifest file: {directory}")
    files.sort(key=lambda item: item[1])
    LAST_SENSITIVE_SKIPPED[:] = sensitive_skipped
    return files


def digest_files(files: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    """返回参与内容哈希的文件列表：待部署文件 + 服务器 helper。"""
    helper = ROOT / HELPER_FILE
    if not helper.is_file():
        raise RuntimeError(f"missing helper: {helper}")
    combined = list(files) + [(helper, HELPER_FILE)]
    combined.sort(key=lambda item: item[1])
    return combined


def is_runtime_file(rel: str) -> bool:
    """S-A6：区分 runtime 与 docs/tests。

    runtime = 线上进程会 import/读取的代码、模板、unit 和 helper；
    docs/tests = .md（docwatch/AGENT.md 除外，它是运行时提示词）与 tests/ 目录。
    只有 runtime 变化才需要暂停/恢复线上 timer；具体恢复哪些按服务器部署前的
    enabled / active 快照决定，切换前 pipeline timer 不会被提前启用。
    """
    parts = rel.split("/")
    if "tests" in parts:
        return False
    if rel.lower().endswith(".md"):
        return rel in RUNTIME_DOC_FILES
    return True


def split_manifests(
    files: list[tuple[Path, str]],
) -> tuple[list[tuple[Path, str]], list[tuple[Path, str]]]:
    runtime: list[tuple[Path, str]] = []
    support: list[tuple[Path, str]] = []
    for item in files:
        (runtime if is_runtime_file(item[1]) else support).append(item)
    return runtime, support


def combined_digest(runtime_digest: str, support_digest: str) -> str:
    """把两个 manifest 摘要合成 last-hash 里记录的版本号。"""
    digest = hashlib.sha256()
    digest.update(runtime_digest.encode("ascii"))
    digest.update(b"\0")
    digest.update(support_digest.encode("ascii"))
    return digest.hexdigest()


def sha256_file(path: Path) -> str:
    """归档字节的 sha256；helper 用它校验 scp 后的文件没有被替换。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalized_bytes(path: Path) -> bytes:
    """统一 LF 再算哈希/打包，避免 Windows 检出的 CRLF 改变哈希或弄坏 shell/unit。"""
    return path.read_bytes().replace(b"\r\n", b"\n")


def content_hash(files: list[tuple[Path, str]]) -> str:
    digest = hashlib.sha256()
    for path, rel in files:
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_normalized_bytes(path))
        digest.update(b"\0")
    return digest.hexdigest()


def build_archive(files: list[tuple[Path, str]], target: Path) -> None:
    with tarfile.open(target, "w:gz") as archive:
        for path, rel in files:
            data = _normalized_bytes(path)
            info = archive.gettarinfo(str(path), arcname=rel)
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mode = 0o644
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def _env_float(name: str, default: float) -> float:
    """读浮点环境变量：空值 / 空格 / 写错一律回落默认值，不能让 import 期崩掉。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


SSH_TIMEOUT_SECONDS = _env_float("DEEPSEEK_SYNC_SSH_TIMEOUT", 120.0)
SCP_TIMEOUT_SECONDS = _env_float("DEEPSEEK_SYNC_SCP_TIMEOUT", 300.0)
# 远端 apply 最多等三个正在跑的服务各 90 秒（270 秒），还要做基线体检与
# 启停；默认 120 秒会在服务端还没回包时把 ssh 杀掉，留足 15 分钟。
APPLY_TIMEOUT_SECONDS = _env_float("DEEPSEEK_SYNC_APPLY_TIMEOUT", 900.0)


def run_command(
    args: list[str], timeout: float = SSH_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """ssh/scp 必须带超时：WireGuard 半开连接时不能把 --check / 部署无限挂住。"""
    try:
        return subprocess.run(
            args,
            text=True,
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        detail = f"命令超时（>{timeout:.0f}s）：{args[0]}"
        print(f"error: {detail}", file=sys.stderr)
        _log(f"FAIL timeout: {detail}")
        # 124 与 coreutils timeout 的约定一致，调用方按非零失败处理。
        return subprocess.CompletedProcess(args, 124, "", detail)
    except OSError as exc:
        detail = f"命令无法执行：{args[0]}: {exc}"
        print(f"error: {detail}", file=sys.stderr)
        _log(f"FAIL exec: {detail}")
        # 127 与 shell 的 command-not-found 约定一致。
        return subprocess.CompletedProcess(args, 127, "", detail)


def ssh_run(
    args: list[str], *, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    limit = SSH_TIMEOUT_SECONDS if timeout is None else timeout
    return run_command(
        ["ssh", "-F", str(SSH_CONFIG), "-o", "BatchMode=yes", SSH_HOST] + args,
        timeout=limit,
    )


def _is_sha256(value: str) -> bool:
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def parse_marker(raw: str) -> tuple[str, str | None] | None:
    """解析 last-hash：新格式「combined runtime」；兼容旧的单 hash。"""
    parts = raw.split()
    if len(parts) == 2 and all(_is_sha256(part) for part in parts):
        return parts[0], parts[1]
    if len(parts) == 1 and _is_sha256(parts[0]):
        return parts[0], None
    return None


def read_remote_marker() -> tuple[str, str]:
    """读取服务器 last-hash。

    返回 (state, raw)：
      - ("ok", "...")      读取成功；
      - ("missing", "")    文件不存在（正常的首次部署 / 未同步）；
      - ("error", detail)  SSH 失败、超时、权限错误等读不到（P2-30：不能当成漂移）。
    """
    # 先用 test -e 判断存在性，不解析 cat 的本地化报错：服务器 locale 不是英文时
    # "No such file or directory" 会变成中文，原来的字符串判断会把「首次部署」
    # 误判成 ssh 错误（E8）。test 的退出码与语言无关。
    probe = ssh_run(["test", "-e", REMOTE_MARKER])
    if probe.returncode == 1:
        return "missing", ""
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        return "error", detail or f"ssh exit {probe.returncode}"
    result = ssh_run(["cat", REMOTE_MARKER])
    if result.returncode == 0:
        return "ok", result.stdout.strip()
    detail = (result.stderr or result.stdout or "").strip()
    return "error", detail or f"ssh exit {result.returncode}"


def _remote_mktemp(template: str, expected_prefix: str, expected_suffix: str = "") -> str:
    """远端 mktemp 生成随机路径，并校验返回路径的固定前缀/后缀与随机段。"""
    result = ssh_run(["mktemp", template])
    lines = result.stdout.strip().splitlines()
    path = lines[0].strip() if len(lines) == 1 else ""
    random_part = ""
    if path.startswith(expected_prefix) and (not expected_suffix or path.endswith(expected_suffix)):
        end = len(path) - len(expected_suffix) if expected_suffix else len(path)
        random_part = path[len(expected_prefix):end]
    if (
        result.returncode != 0
        or not path
        or not path.startswith(expected_prefix)
        or (expected_suffix and not path.endswith(expected_suffix))
        or not re.fullmatch(r"[A-Za-z0-9]{6,}", random_part or "")
    ):
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"mktemp failed ({template}): {detail}")
    return path


def _assert_root_regular(remote_temp: str, phase: str = "") -> None:
    # Windows 的 ssh 会把多个 argv 直接拼成远程命令行、不保留每个参数的引号；
    # 这里必须把 stat 的格式串和路径作为一个完整命令传过去，否则 %U 会被当成文件。
    stat = ssh_run([f"stat -c '%F %U' {shlex.quote(remote_temp)}"])
    # %F 对空文件会返回 "regular empty file"；只判断前缀是 regular，
    # 再校验最后一个字段（%U）是 root，空文件和非空文件都能通过。
    # GNU stat 默认不跟随符号链接：symlink 返回 "symbolic link"、FIFO 返回 "fifo"。
    file_type, _, owner = stat.stdout.strip().rpartition(" ")
    if stat.returncode != 0 or not file_type.startswith("regular") or owner != "root":
        raise RuntimeError(f"refuse unsafe temp file{phase}: {stat.stdout.strip()}")


def install_remote_helper() -> None:
    helper = ROOT / HELPER_FILE
    if not helper.is_file():
        raise RuntimeError(f"missing helper: {helper}")
    # 不能用固定 /tmp 路径：服务器上任何非特权进程都能预创建同名文件/FIFO，
    # 等 root 的 scp 写入后再改写，形成 root 代码执行链。mktemp 随机路径 + 属主校验。
    remote_temp = _remote_mktemp(
        "/tmp/deepseek-sync-apply.XXXXXX", "/tmp/deepseek-sync-apply."
    )
    try:
        _assert_root_regular(remote_temp)
        scp = run_command(
            ["scp", "-q", "-F", str(SSH_CONFIG), "-o", "BatchMode=yes", str(helper), f"{SSH_HOST}:{remote_temp}"],
            timeout=SCP_TIMEOUT_SECONDS,
        )
        if scp.returncode != 0:
            raise RuntimeError(f"scp helper failed: {scp.stderr.strip()}")
        # scp 只截断普通文件、不改属主；安装前再确认一次类型和属主没被替换。
        _assert_root_regular(remote_temp, " after scp")
        result = ssh_run(["install", "-m", "0755", remote_temp, REMOTE_HELPER])
        if result.returncode != 0:
            raise RuntimeError(f"install helper failed: {result.stderr.strip()}")
    finally:
        ssh_run(["rm", "-f", remote_temp])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="ignore remote marker")
    parser.add_argument("--dry-run", action="store_true", help="only list files and hash")
    parser.add_argument("--check", action="store_true", help="compare local hash with server marker; exit 1 on drift, 3 on ssh error")
    parser.add_argument("--quiet", action="store_true", help="only write the log file")
    args = parser.parse_args(argv)

    global QUIET
    QUIET = args.quiet

    try:
        files = collect_files()
        runtime_files, support_files = split_manifests(files)
        runtime_digest = content_hash(digest_files(runtime_files))
        support_digest = content_hash(support_files)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        _log(f"FAIL collect: {exc}")
        return 2

    digest = combined_digest(runtime_digest, support_digest)
    sensitive_skipped = list(LAST_SENSITIVE_SKIPPED)
    if sensitive_skipped:
        print(
            f"warning: {len(sensitive_skipped)} 个敏感文件名未参与同步："
            f"{', '.join(sensitive_skipped[:5])}",
            file=sys.stderr,
        )
        if args.check:
            # P2-33：不能静默漏文件；--check 用非 0（区别于 ssh-error 的 3）提示需要人工处理。
            return 4
        if not args.dry_run:
            print("error: 存在敏感文件名，拒绝部署（请先改名或确认规则）", file=sys.stderr)
            return 2

    if args.check:
        state, raw = read_remote_marker()
        if state == "error":
            print(f"ssh-error {raw[:200]}")
            _log(f"FAIL check ssh-error: {raw}")
            return 3
        if state == "missing":
            print(f"not-synced local={digest[:12]} server=missing files={len(files)}")
            return 1
        remote = parse_marker(raw)
        if remote and remote[0] == digest:
            print(f"synced {digest[:12]} files={len(files)}")
            return 0
        server = remote[0][:12] if remote else "invalid"
        print(f"not-synced local={digest[:12]} server={server} files={len(files)}")
        return 1

    if args.dry_run:
        print(f"files={len(files)} hash={digest} (digest includes {HELPER_FILE})")
        print(
            f"runtime={runtime_digest} support={support_digest} "
            f"runtime_files={len(runtime_files)} support_files={len(support_files)}"
        )
        for _, rel in files:
            print(rel)
        print(f"[digest-only] {HELPER_FILE}")
        return 0

    remote: tuple[str, str | None] | None = None
    if not args.force:
        state, raw = read_remote_marker()
        if state == "error":
            print(f"error: 读取服务器 last-hash 失败（ssh-error）：{raw[:200]}", file=sys.stderr)
            _log(f"FAIL marker: {raw}")
            return 2
        if state == "ok":
            remote = parse_marker(raw)
            if remote and remote[0] == digest:
                _say(f"up-to-date {digest[:12]} files={len(files)}")
                return 0

    # S-A6：runtime 未变、只有 docs/tests 变化时走 support 模式，不暂停/恢复 timer。
    mode = "runtime"
    if remote and remote[1] == runtime_digest and support_files:
        mode = "support"

    _say(f"deploying {digest[:12]} files={len(files)} mode={mode}")
    try:
        install_remote_helper()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        _log(f"FAIL helper: {exc}")
        return 2

    work_root = ROOT / ".tmp" / "sync-work"
    work_root.mkdir(parents=True, exist_ok=True)
    archive = work_root / f"deepseek-sync-{digest[:16]}.tar.gz"
    remote_archive = ""
    # S-A6：support 模式只打包 docs/tests，不触碰线上 runtime 文件。
    archive_files = support_files if mode == "support" else files
    try:
        build_archive(archive_files, archive)
        archive_sha = sha256_file(archive)
        # P1-04：远端归档不能用可预测的固定路径；mktemp 后校验返回路径前缀/后缀。
        remote_archive = _remote_mktemp(
            "/tmp/deepseek-sync.XXXXXX.tar.gz", "/tmp/deepseek-sync.", ".tar.gz"
        )
        # scp 前确认 mktemp 建的是 root 普通文件（不是 symlink/FIFO）。
        _assert_root_regular(remote_archive)
        scp = run_command(
            ["scp", "-q", "-F", str(SSH_CONFIG), "-o", "BatchMode=yes", str(archive), f"{SSH_HOST}:{remote_archive}"],
            timeout=SCP_TIMEOUT_SECONDS,
        )
        if scp.returncode != 0:
            print(f"error: scp archive failed: {scp.stderr.strip()}", file=sys.stderr)
            _log(f"FAIL scp: {scp.stderr.strip()}")
            return 2
        # scp 后再次校验类型/属主；helper 端还会用 sha256sum -c 校验内容。
        _assert_root_regular(remote_archive, " after scp")
        result = ssh_run(
            [REMOTE_HELPER, remote_archive, archive_sha, digest, runtime_digest, mode],
            timeout=APPLY_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            print(f"error: remote apply failed: {result.stderr.strip() or result.stdout.strip()}", file=sys.stderr)
            _log(f"FAIL apply: {result.stderr.strip() or result.stdout.strip()}")
            return 2
        _say(result.stdout.strip() or f"deployed {digest[:12]}")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        _log(f"FAIL deploy: {exc}")
        return 2
    finally:
        try:
            archive.unlink()
        except FileNotFoundError:
            pass
        if remote_archive:
            # helper 正常退出时会自己 rm；scp / 校验失败时这里兜底清理远端随机文件。
            try:
                ssh_run(["rm", "-f", remote_archive])
            except Exception:  # noqa: BLE001 - 清理失败不能覆盖主错误
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
