"""每周备份：Cloudflare D1 导出 + 服务器运行数据打包。

用法（在仓库根执行）：

    python tools/backup_weekly.py              # D1 + 服务器都做
    python tools/backup_weekly.py --dry-run    # 只打印计划，不落任何文件
    python tools/backup_weekly.py --keep 8     # 每种保留最近 8 份（默认 8）

产物（不入库，.gitignore 已排除）：

    .backups/d1/d1-YYYYMMDD-HHMM.sql
    .backups/server/server-YYYYMMDD-HHMM.tar.gz

说明：

- D1 是站点 / RSS / 状态的在线数据，Cloudflare 自带 7 天（免费版）时间点
  恢复，但超过窗口的误删 / 污染无法回滚；这份导出是那之外的兜底。
- 服务器目录是重建 D1 的唯一来源，丢了 Cloudflare 兜不住，所以两边都备。
- 凭据只从 .secrets/cf-api-token.txt 读进环境变量，不打印、不写进产物。
- 服务器打包走 ssh，只读；在服务器 /tmp 不留文件。
"""

from __future__ import annotations

import argparse
import gzip
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import zlib
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import sshconfig  # noqa: E402

DEFAULT_BACKUP_DIR = ROOT / ".backups"
SECRETS_FILE = ROOT / ".secrets" / "cf-api-token.txt"
WRANGLER_DIR = ROOT / "watchcloud"
SSH_CONFIG = sshconfig.config_path()
SSH_HOST = sshconfig.host()

# 运行数据目录：服务器上不存在会自动跳过，不报错。
# webwatch 用 systemd StateDirectory：/var/lib/deepseek-webwatch 只是指向
# private/deepseek-webwatch 的符号链接，tar 默认不跟随；两个都列入，
# 恢复时链接和真实数据一起还原。复核子系统已退役（D6），不再备份。
SERVER_DIRS = (
    "/var/lib/deepseek-webwatch",
    "/var/lib/private/deepseek-webwatch",
    "/var/lib/deepseek-watch-push",
    "/opt/docwatch-v2/data",
    "/var/lib/deepseek-pipeline",
    "/var/lib/deepseek-pipeline-shadow",
)

# 主数据目录必须进包：它不可见（挂载 / 权限异常）时，只备份到旧目录也会「成功」，
# 随后轮转删掉上一份完整备份。其它旧目录允许退役。
REQUIRED_SERVER_DIRS = ("/var/lib/deepseek-pipeline",)

DEFAULT_KEEP = 8


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# SSH 总操作时限：WireGuard 半开连接时不能把备份无限挂住；ServerAlive 负责
# 更快发现链路已经断了。探测目录只需要很短时间，单独用更小的预算。
SSH_TIMEOUT_SECONDS = _env_positive_float("DEEPSEEK_BACKUP_SSH_TIMEOUT", 1800.0)
SSH_PROBE_TIMEOUT_SECONDS = _env_positive_float(
    "DEEPSEEK_BACKUP_SSH_PROBE_TIMEOUT", 120.0)
SSH_SERVER_ALIVE_INTERVAL = 30
SSH_SERVER_ALIVE_COUNT_MAX = 6


def stamp(now: datetime | None = None) -> str:
    """备份文件名里的时间戳：可排序，按名字就能判断新旧。"""
    return (now or datetime.now()).strftime("%Y%m%d-%H%M")


def read_database_name(wrangler_toml: Path) -> str:
    """从 wrangler.toml 读 D1 的 database_name，避免把库名写死两份。"""
    text = wrangler_toml.read_text(encoding="utf-8")
    match = re.search(r'^\s*database_name\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit("wrangler.toml 里找不到 database_name，无法导出 D1")
    return match.group(1)


def prune(directory: Path, keep: int, *, prefix: str | None = None,
          dry_run: bool = False) -> list[Path]:
    """按文件名排序保留最近 keep 份；只处理 prefix 开头的本脚本产物。"""
    if keep <= 0:
        raise ValueError("keep 必须大于 0")
    if not directory.is_dir():
        return []
    files = sorted(path for path in directory.iterdir()
                   if path.is_file() and (prefix is None or path.name.startswith(prefix)))
    doomed = files[:-keep] if len(files) > keep else []
    if not dry_run:
        for path in doomed:
            path.unlink()
    return doomed


def find_node() -> str | None:
    """找 node：DEEPSEEK_NODE 覆盖 > PATH > 常见安装目录。

    正常机器 node 都在 PATH；DEEPSEEK_NODE 只是多版本（nvm）或受限环境下的覆盖。
    注意 Windows 上 npx 只有 npx.cmd，Python 直接调 subprocess 会找不到（WinError 2），
    所以不要依赖 npx，直接 node + 本地 wrangler.js。
    """
    override = os.environ.get("DEEPSEEK_NODE", "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("node")
    if found:
        return found
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    local_app = Path(os.environ.get("LOCALAPPDATA") or "")
    for candidate in (program_files / "nodejs" / "node.exe",
                      local_app / "Programs" / "nodejs" / "node.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def wrangler_prefix() -> list[str] | None:
    """只认 node + 本地 wrangler 入口；找不到返回 None。

    Windows 上 npx 只有 npx.cmd，Python 直接调 subprocess 会 WinError 2，
    所以不走 npx 兜底（deploy/README.md 也写明不要用）。
    """
    entry = WRANGLER_DIR / "node_modules" / "wrangler" / "bin" / "wrangler.js"
    node = find_node()
    if entry.is_file() and node:
        return [node, str(entry)]
    return None


def _run(cmd: list[str], *, cwd: Path | None = None,
         stdout=None, timeout: float = SSH_TIMEOUT_SECONDS) -> subprocess.CompletedProcess:
    # 不传 stdout 时要捕获（探测目录需要读结果）；传文件句柄时直接写文件（二进制安全）。
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                          stdout=stdout if stdout is not None else subprocess.PIPE,
                          stderr=subprocess.PIPE, check=False, timeout=timeout)


def _atomic_produce(target: Path, produce, *, empty_message: str,
                    rename_error: str | None = None, validate=None) -> bool:
    """先用 .part 产出，确认非空（可选再 validate）后原子改名为 target。

    produce(part) 负责把内容写到 part，失败原因由它自己打印，返回 False 即放弃。
    正式文件名只在产出成功、非空并通过校验后才出现；失败一律保留旧备份。
    rename_error 给定时，改名失败打印该前缀并返回 False；不给则照旧抛 OSError。
    """
    part = target.with_name(target.name + ".part")
    try:
        part.unlink(missing_ok=True)  # 上一次中断留下的半成品不能当本次结果
        if not produce(part):
            return False
        try:
            size = part.stat().st_size
        except OSError:
            size = 0
        if size == 0:
            print(empty_message)
            return False
        if validate is not None and not validate(part):
            return False
        try:
            os.replace(part, target)
        except OSError as exc:
            if rename_error is None:
                raise
            print(rename_error + str(exc) + "；旧备份保持不变")
            return False
        print("  完成：" + target.name + "，" + _human(size))
        return True
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass


def export_d1(target: Path, *, dry_run: bool = False) -> bool:
    token_file = SECRETS_FILE
    if not token_file.is_file():
        print("  !! 跳过 D1：找不到凭据文件 " + str(token_file))
        return False
    token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        print("  !! 跳过 D1：凭据文件是空的")
        return False
    database = read_database_name(WRANGLER_DIR / "wrangler.toml")
    env = dict(os.environ)
    env["CLOUDFLARE_API_TOKEN"] = token
    env["CI"] = "true"
    prefix = wrangler_prefix()
    if prefix is None:
        print("  !! 跳过 D1：找不到本地 wrangler；先在 watchcloud/ 执行 npm ci，"
              "或设置 DEEPSEEK_NODE 指向 node.exe")
        return False
    if dry_run:
        print("  [dry-run] 导出 D1：" + database + " → " + str(target))
        return True
    print("  导出 D1：" + database + " → " + target.name)
    target.parent.mkdir(parents=True, exist_ok=True)

    # 先写 .part，确认完整后再原子改名为正式文件：导出失败 / 超时都不会碰旧备份。
    # （2026-12-08 审查：以前直接写正式文件，失败还会 target.unlink() 删掉同名旧份。）
    def produce(part: Path) -> bool:
        cmd = prefix + ["d1", "export", database, "--remote", "--output", str(part)]
        try:
            result = subprocess.run(cmd, cwd=str(WRANGLER_DIR), env=env,
                                    stderr=subprocess.PIPE, stdout=subprocess.PIPE,
                                    timeout=600)
        except FileNotFoundError:
            print("  !! D1 导出失败：找不到 node 可执行文件")
            return False
        except subprocess.TimeoutExpired:
            print("  !! D1 导出超时（600 秒），已放弃；旧备份保持不变")
            return False
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").strip()[-500:]
            print("  !! D1 导出失败（退出码 " + str(result.returncode) + "）：" + detail)
            return False
        return True

    return _atomic_produce(
        target, produce,
        empty_message="  !! D1 导出结果为空，已删除临时文件；旧备份保持不变",
        rename_error="  !! D1 导出结果改名失败：")


def _ssh(script: str, *, stdout=None,
         timeout: float = SSH_TIMEOUT_SECONDS) -> subprocess.CompletedProcess:
    try:
        return _run(["ssh", "-F", str(SSH_CONFIG), "-o", "BatchMode=yes",
                     "-o", "ConnectTimeout=20",
                     "-o", "ServerAliveInterval=%d" % SSH_SERVER_ALIVE_INTERVAL,
                     "-o", "ServerAliveCountMax=%d" % SSH_SERVER_ALIVE_COUNT_MAX,
                     SSH_HOST, script], stdout=stdout, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # 超时必须按失败返回，不能留下半截包或继续轮转旧备份。
        raise RuntimeError("ssh 操作超时（>%g 秒），已放弃" % timeout) from exc
    except OSError as exc:
        # 本机没有 ssh / 配置路径不可读：转成 RuntimeError，由 main 打印成失败项，
        # 不能抛裸 traceback，更不能在失败后继续轮转旧备份。
        raise RuntimeError("ssh 启动失败：" + str(exc)) from exc


def probe_server_dirs(dirs: tuple[str, ...] = SERVER_DIRS) -> list[str]:
    """只返回服务器上真实存在的目录，不存在的静默跳过。"""
    listing = " ".join(dirs)
    # 末尾必须有 true：for 循环的退出码取最后一次 [ -d ] 的结果，
    # 末项目录已退役 / 不存在时会返回 1，把整次备份误判成 ssh 失败。
    script = 'for d in ' + listing + '; do [ -d "$d" ] && echo "$d"; done; true'
    result = _ssh(script, timeout=SSH_PROBE_TIMEOUT_SECONDS)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError("ssh 探测失败：" + detail)
    return [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines()
            if line.strip()]


def verify_archive(target: Path) -> bool:
    """完整读一遍归档正文，确认 gzip/tar 没被截断，并校验 SQLite 快照可用。

    只列成员名不够：tarfile 不读最后一个成员的正文时发现不了包尾被截断。只检查
    文件大小或 ssh 退出码也不够：传输中途断开时两者都可能看起来正常。
    """
    sqlite_member = "var/lib/deepseek-pipeline/pipeline.sqlite3"
    webwatch = ("var/lib/deepseek-webwatch/", "var/lib/private/deepseek-webwatch/")
    count = 0
    has_snapshot = has_webwatch = has_state = False
    try:
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".verify-") as tmp:
            snapshot = Path(tmp) / "pipeline.sqlite3"
            with gzip.open(target, "rb") as compressed, tarfile.open(
                    fileobj=compressed, mode="r:") as archive:
                for member in archive:
                    count += 1
                    name = member.name.lstrip("/")
                    if name.startswith(webwatch):
                        has_webwatch = True
                        if member.isfile() and name in {root + "state.json" for root in webwatch}:
                            has_state = True
                    if name != sqlite_member:
                        continue
                    if has_snapshot or not member.isfile():
                        raise tarfile.TarError("流水线快照重复或不是普通文件")
                    with archive.extractfile(member) as stream, snapshot.open("wb") as dest:
                        shutil.copyfileobj(stream, dest, length=1024 * 1024)
                    has_snapshot = True
                # tar 遇到结束块就停，读到 gzip 流末尾才会验证 CRC 和长度。
                while compressed.read(1024 * 1024):
                    pass
            if not has_snapshot:
                print("  !! 备份校验失败：归档里没有流水线的 SQLite（主数据没备份）")
                return False
            if has_webwatch and not has_state:
                print("  !! 备份校验失败：归档里没有 webwatch 的 state.json")
                return False
            conn = sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                conn.execute("SELECT id FROM events LIMIT 0")
                check = conn.execute("PRAGMA quick_check").fetchall()
            finally:
                conn.close()
            if check != [("ok",)]:
                print("  !! 备份校验失败：归档里的 SQLite 快照未通过完整性检查")
                return False
    except (tarfile.TarError, OSError, EOFError, zlib.error, sqlite3.DatabaseError) as exc:
        print("  !! 备份校验失败：" + str(exc))
        return False
    print("  校验通过：" + str(count) + " 个成员")
    return True


_SQLITE_SNAPSHOT_PY = """\
import sqlite3
import sys
from pathlib import Path

source_path, target_path = sys.argv[1], sys.argv[2]
source = sqlite3.connect(Path(source_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
try:
    source.execute("SELECT id FROM events LIMIT 0")
    live = source.execute("PRAGMA quick_check").fetchall()
    if live != [("ok",)]:
        raise SystemExit("live sqlite quick_check: %r" % (live,))
    target = sqlite3.connect(target_path)
    try:
        source.backup(target)
        snapshot = target.execute("PRAGMA quick_check").fetchall()
        if snapshot != [("ok",)]:
            raise SystemExit("snapshot sqlite quick_check: %r" % (snapshot,))
    finally:
        target.close()
finally:
    source.close()
"""


def _archive_script(dirs: list[str]) -> str:
    """服务器端打包脚本：先用 sqlite3 backup 做一致快照，再用快照替换 live 库。

    不能只做 wal_checkpoint 再排除 -wal：检查点失败（写锁 / 未装 sqlite3）时包
    里只剩旧主库会悄悄丢已提交数据；直接 tar 正在写的库则可能拿到撕裂页。
    tar 不传 --ignore-failed-read：文件不可读 / 打包途中消失必须返回 2 被外层
    判成失败，不能静默漏掉证据文件后还当成功。
    """
    live = "/var/lib/deepseek-pipeline/pipeline.sqlite3"
    staged = "var/lib/deepseek-pipeline/pipeline.sqlite3"
    quoted_dirs = " ".join(shlex.quote(name) for name in dirs)
    lines = [
        'stage="$(mktemp -d /tmp/deepseek-backup.XXXXXX)" || exit 42',
        "trap 'rm -rf \"$stage\" || true' EXIT",
        'mkdir -p "$stage/var/lib/deepseek-pipeline" || exit 42',
        'python3 - ' + shlex.quote(live) + ' "$stage/' + staged + '" <<\'PY\' || exit 42',
        _SQLITE_SNAPSHOT_PY.rstrip("\n"),
        "PY",
        "tar -Pczf - --warning=no-file-changed "
        "--exclude=" + live + " "
        "--exclude=" + live + "-wal "
        "--exclude=" + live + "-shm "
        "--exclude=" + live + "-journal "
        "--exclude='*.sqlite3-wal' --exclude='*.sqlite3-shm' --exclude='*.sqlite3-journal' "
        + quoted_dirs + ' -C "$stage" ' + staged,
    ]
    return "\n".join(lines) + "\n"


def archive_server(target: Path, *, dry_run: bool = False) -> bool:
    if dry_run:
        # dry-run 不连服务器：只把计划用的目录列出来。
        print("  [dry-run] 打包服务器目录：" + "、".join(SERVER_DIRS))
        print("  [dry-run] tar -Pczf - … → " + str(target))
        return True
    dirs = probe_server_dirs()
    if not dirs:
        print("  !! 服务器上没有可备份的目录（跳过）")
        return False
    missing = [path for path in REQUIRED_SERVER_DIRS if path not in dirs]
    if missing:
        print("  !! 备份失败：必需的数据目录不存在或不可见：" + "、".join(missing))
        return False
    print("  打包服务器目录：" + "、".join(dirs))
    target.parent.mkdir(parents=True, exist_ok=True)
    # 先写 .part，校验通过后再改名：中途被杀不会留下一个看起来正常的坏包。
    # 运行数据目录里的 SQLite 每 5 分钟都在写：先在服务器上用 sqlite3 backup
    # 生成一致快照并替换 live 库再打包（见 _archive_script）。证据等目录仍在
    # 写入，tar 可能报「file changed as we read it」返回 1（只是警告，靠完整
    # 校验判定）；返回 2 及以上是致命错误（快照失败固定返回 42），直接判失败。
    script = _archive_script(dirs)

    def produce(part: Path) -> bool:
        with open(part, "wb") as handle:
            result = _ssh(script, stdout=handle)
        if result.returncode not in (0, 1):
            detail = result.stderr.decode("utf-8", "replace").strip()[-300:]
            print("  !! 服务器打包失败（退出码 " + str(result.returncode) + "）：" + detail)
            return False
        if result.returncode:
            note = result.stderr.decode("utf-8", "replace").strip()[-200:]
            print("  .. tar 返回 " + str(result.returncode)
                  + "（数据目录在写），靠下面的完整校验判定：" + note)
        return True

    return _atomic_produce(
        target, produce,
        empty_message="  !! 服务器打包结果为空，已删除",
        validate=verify_archive)


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return ("%.1f " % value) + unit
        value /= 1024
    return str(size) + " B"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="每周备份 D1 与服务器运行数据")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不落盘")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP,
                        help="每种备份保留最近几份（默认 8）")
    parser.add_argument("--output-dir", default=str(DEFAULT_BACKUP_DIR),
                        help="备份根目录（默认仓库根 .backups）")
    parser.add_argument("--skip-d1", action="store_true", help="不导出 D1")
    parser.add_argument("--skip-server", action="store_true", help="不打包服务器")
    args = parser.parse_args(argv)

    root = Path(args.output_dir)
    now = stamp()
    d1_dir = root / "d1"
    server_dir = root / "server"
    print("备份开始 " + now + "，输出 " + str(root))
    ok = True

    if not args.skip_d1:
        if not args.dry_run:
            d1_dir.mkdir(parents=True, exist_ok=True)
        ok = export_d1(d1_dir / ("d1-" + now + ".sql"), dry_run=args.dry_run) and ok

    if not args.skip_server:
        if not args.dry_run:
            server_dir.mkdir(parents=True, exist_ok=True)
        try:
            ok = archive_server(server_dir / ("server-" + now + ".tar.gz"),
                                dry_run=args.dry_run) and ok
        except RuntimeError as exc:
            print("  !! " + str(exc))
            ok = False

    if not ok:
        # 本轮有失败项：绝不轮转。否则「主数据没备成」时会把上一份完整备份删掉，
        # 备份链直接断掉。
        print("  有失败项，本轮不清理旧备份（保留上一份完整备份）")
    else:
        for directory, prefix in ((d1_dir, "d1-"), (server_dir, "server-")):
            doomed = prune(directory, args.keep, prefix=prefix, dry_run=args.dry_run)
            for path in doomed:
                print("  清理旧备份：" + path.name)
            if directory.is_dir():
                files = sorted(p.name for p in directory.iterdir()
                               if p.is_file() and p.name.startswith(prefix))
                print("  " + directory.name + " 现有 " + str(len(files)) + " 份")

    print("备份结束：" + ("成功" if ok else "有失败项，看上面的提示"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
