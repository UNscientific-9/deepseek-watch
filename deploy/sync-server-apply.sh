#!/usr/bin/env bash
# 服务器端部署脚本：只接收 sync_server.py 生成的源码包，不接触 env/密钥/运行数据。
# 安装位置：/usr/local/sbin/deepseek-sync-apply
#
# 失败即恢复：先记录八个 timer（旧链三个 + 流水线五个）的 enabled / active
# 状态，停掉后任何一步失败，都会从 /opt/deepseek-sync-backups 的上一份备份恢复
# 代码和 systemd 单元，并按快照恢复 timer；备份保留最近 3 份。
# 恢复不假定哪条链在线：切换前旧 timer active，切换后 pipeline timer active，
# runtime 同步都只还原部署前的实际状态，不会把已停用的链路重新拉起。
# pipeline/ 是后加的代码目录（/opt/deepseek-pipeline/pipeline）：旧归档里没有它时
# 必须保持原有行为、不能报错；流水线单元只安装，是否启用由部署前的快照决定。
# 复核子系统已删除（口径 D6）：旧的 recheck 单元部署成功后停用并删除，回滚仍能从备份恢复。
set -euo pipefail

ARCHIVE="${1:?usage: deepseek-sync-apply <archive> <sha256> <hash> <runtime-hash> [runtime|support]}"
HASH="${2:?usage: deepseek-sync-apply <archive> <sha256> <hash> <runtime-hash> [runtime|support]}"
CONTENT_HASH="${3:?usage: deepseek-sync-apply <archive> <sha256> <hash> <runtime-hash> [runtime|support]}"
RUNTIME_HASH="${4:?usage: deepseek-sync-apply <archive> <sha256> <hash> <runtime-hash> [runtime|support]}"
MODE="${5:-runtime}"

# 三个 sha256 参数做同一套字符集 + 长度校验；报错保留各自的参数名。
require_sha256() {
  local label="$1"
  local value="$2"
  case "$value" in
    *[!0-9a-f]*|'') echo "invalid $label" >&2; exit 2 ;;
  esac
  if [ "${#value}" -ne 64 ]; then
    echo "invalid $label length" >&2
    exit 2
  fi
}

require_sha256 "archive sha256" "$HASH"
require_sha256 "content hash" "$CONTENT_HASH"
require_sha256 "runtime hash" "$RUNTIME_HASH"
case "$MODE" in
  runtime|support) ;;
  *) echo "invalid mode: $MODE" >&2; exit 2 ;;
esac

# 只处理 sync_server.py 用 mktemp 生成的随机归档，避免误删/误读其它 root 文件。
case "$ARCHIVE" in
  /tmp/deepseek-sync.*) ;;
  *) echo "refuse archive outside /tmp/deepseek-sync.*: $ARCHIVE" >&2; exit 3 ;;
esac

# P2-31：这些依赖在部署和回滚里都要用；必须在停 timer 之前全部检查完。
require_commands() {
  local missing=()
  local tool
  for tool in rsync tar python3 systemctl sha256sum stat mktemp install find awk setfacl; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      missing+=("$tool")
    fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "ERROR: 缺少部署依赖：${missing[*]}（请在停 timer 前安装）" >&2
    return 1
  fi
}

check_disk_space() {
  local min_kb=$((200 * 1024))
  local dir avail
  for dir in /opt /tmp; do
    avail="$(df -Pk "$dir" 2>/dev/null | awk 'NR==2 {print $4}')"
    if [ -z "$avail" ] || [ "$avail" -lt "$min_kb" ]; then
      echo "ERROR: $dir 可用空间不足（${avail:-无法读取} KB，至少 ${min_kb} KB）" >&2
      return 1
    fi
  done
}

[ -e "$ARCHIVE" ] || { echo "archive not found: $ARCHIVE" >&2; exit 2; }
require_commands
check_disk_space

# P1-04：scp 后必须是 root 所有的普通文件；stat 默认不跟随符号链接，
# symlink 会返回 "symbolic link"、FIFO 返回 "fifo"，都会被拒绝。
stat_line="$(stat -c '%F %U' "$ARCHIVE" 2>/dev/null)" || {
  echo "archive not found: $ARCHIVE" >&2
  exit 2
}
FILE_OWNER="${stat_line##* }"
FILE_TYPE="${stat_line% *}"
case "$FILE_TYPE" in
  regular*) ;;
  *) echo "refuse unsafe archive type: $FILE_TYPE ($ARCHIVE)" >&2; exit 3 ;;
esac
[ "$FILE_OWNER" = "root" ] || {
  echo "refuse unsafe archive owner: $FILE_OWNER ($ARCHIVE)" >&2
  exit 3
}

# P1-04：校验 scp 后的归档字节确实是本地算出的 sha256，防止被替换/截断。
if ! printf '%s  %s\n' "$HASH" "$ARCHIVE" | sha256sum -c - >/dev/null 2>&1; then
  echo "archive sha256 mismatch: $ARCHIVE" >&2
  exit 3
fi

STAGE="$(mktemp -d /tmp/deepseek-sync.XXXXXX)"
BACKUP=""
TIMERS_STOPPED=0
TIMERS_RESTORE_ATTEMPTED=0
SUCCESS=0

WATCH_USER="${DEEPSEEK_WATCH_USER:-deepseek-watch}"
LEGACY_TIMERS=(
  deepseek-watch-push.timer
  deepseek-webwatch.timer
  docwatch-v2.timer
)
PIPELINE_TIMERS=(
  deepseek-pipeline.timer
  deepseek-pipeline-full.timer
  deepseek-pipeline-daily.timer
  # 2026-12-10 判读从流水线拆出来，独立成一套 unit。它必须和轻量轮一起装：
  # 轻量轮已经带 --no-judge，判读服务若没装，事件会一直堆在待判读队列里不上站。
  deepseek-judge.timer
  # 回放清理单元可选：只安装不启用，已启用时按部署前状态暂停/恢复。
  deepseek-replay-retention.timer
)
# 同步只按部署前的实际状态恢复，绝不固定拉起某一条链：
# 切换前旧链 active、pipeline inactive；切换后反过来。任何一次 runtime 同步
# 都不能把已经停用的旧 timer 重新 enable / start。
MANAGED_TIMERS=("${LEGACY_TIMERS[@]}" "${PIPELINE_TIMERS[@]}")
TIMER_STATES=()
TIMER_STATE_CAPTURED=0
# 已退役的复核单元（口径 D6）：不再随包安装，部署成功后从服务器删除；
# 但备份 / 回滚仍按 UNIT_NAMES 处理它们，回滚到旧备份时能原样恢复。
RETIRED_UNITS=(
  deepseek-recheck.service
  deepseek-recheck.timer
)
UNIT_NAMES=(
  deepseek-watch-push.service
  deepseek-watch-push.timer
  deepseek-webwatch.service
  deepseek-webwatch.timer
  docwatch-v2.service
  docwatch-v2.timer
  deepseek-pipeline-full.service
  deepseek-pipeline-full.timer
  deepseek-pipeline.service
  deepseek-pipeline.timer
  deepseek-pipeline-daily.service
  deepseek-pipeline-daily.timer
  deepseek-judge.service
  deepseek-judge.timer
  deepseek-replay-retention.service
  deepseek-replay-retention.timer
  # 退役单元也要备份：回滚到旧备份时能把它们恢复。
  deepseek-recheck.service
  deepseek-recheck.timer
)
# 后来新增的单元：回滚到更早的备份时备份里没有它们，必须移除，
# 避免留下引用已回滚代码的 timer / OnSuccess 目标。
NEW_UNITS=(
  deepseek-recheck.service
  deepseek-recheck.timer
  deepseek-pipeline-full.service
  deepseek-pipeline-full.timer
  deepseek-pipeline.service
  deepseek-pipeline.timer
  deepseek-pipeline-daily.service
  deepseek-pipeline-daily.timer
  deepseek-judge.service
  deepseek-judge.timer
  deepseek-replay-retention.service
  deepseek-replay-retention.timer
)

# 停 timer 前先记录每个 timer 的 enabled / active 状态；恢复时照原样还原。
# 这是正式切换能反复同步的前提：固定 enable 旧三个 timer 会在切换后把旧链拉回来。
capture_timer_states() {
  local timer enabled active
  TIMER_STATES=()
  for timer in "${MANAGED_TIMERS[@]}"; do
    enabled="$(systemctl is-enabled "$timer" 2>/dev/null || true)"
    active="$(systemctl is-active "$timer" 2>/dev/null || true)"
    TIMER_STATES+=("$timer|$enabled|$active")
  done
  TIMER_STATE_CAPTURED=1
}

# 按部署前快照恢复 timer：只 enable 原来 enabled 的，只 start 原来 active 的。
# 新链接管后旧 timer 快照是 disabled/inactive，因此不会被重新拉起；
# 切换前 pipeline timer 快照是 disabled/inactive，因此同步不会提前启用它。
restore_timers() {
  local failed=0
  local entry timer enabled active
  # 部署期间曾 mask 推送服务，防止 OnSuccess 在 rsync / 回滚途中被巡检触发。
  if ! systemctl unmask deepseek-watch-push.service >/dev/null 2>&1; then
    echo "WARN: systemctl unmask deepseek-watch-push.service 失败（可能仍为 masked）" >&2
    failed=1
  fi
  systemctl unmask deepseek-recheck.service >/dev/null 2>&1 || true
  if [ "$TIMER_STATE_CAPTURED" -ne 1 ]; then
    echo "ERROR: 没有部署前 timer 状态快照，拒绝猜测恢复；所有 timer 保持停止" >&2
    return 1
  fi
  for entry in "${TIMER_STATES[@]}"; do
    IFS='|' read -r timer enabled active <<< "$entry"
    [ -f "/etc/systemd/system/$timer" ] || continue
    case "$enabled" in
      enabled|enabled-runtime)
        systemctl enable "$timer" >/dev/null 2>&1 || failed=1
        ;;
    esac
    # 原来 active 的才 start；原来 inactive 的保持停止，避免 Persistent=true
    # 在同步结束时补跑一轮。
    if [ "$active" = "active" ] || [ "$active" = "activating" ]; then
      systemctl start "$timer" >/dev/null 2>&1 || failed=1
    fi
  done
  # 首次引入 deepseek-judge.timer 时，部署前快照是 not-found；若轻量轮已经
  # 处于 active，就必须把判读 timer 一起启用，否则 --no-judge 的轻量轮只采集
  # 不判读，事件会一直堆在待判读队列。
  # 只认「部署前不存在」这一种情况：运维主动 disable 的要保持 disabled，
  # masked 时更不能尝试 enable（enable 失败会置 failed=1，set -e 下整次部署回滚）。
  judge_state=""
  for entry in "${TIMER_STATES[@]}"; do
    case "$entry" in
      deepseek-judge.timer\|*) judge_state="${entry#*|}"; judge_state="${judge_state%%|*}" ;;
    esac
  done
  if [ -f /etc/systemd/system/deepseek-judge.timer ] && [ "$judge_state" = "not-found" ]; then
    case "$(systemctl is-active deepseek-pipeline.timer 2>/dev/null || true)" in
      active|activating)
        systemctl enable --now deepseek-judge.timer >/dev/null 2>&1 || failed=1
        ;;
    esac
  fi
  if [ "$failed" -ne 0 ]; then
    echo "WARN: 有 timer 未能按部署前状态恢复，请手动核对：${MANAGED_TIMERS[*]}" >&2
  else
    echo "timers restored to pre-deploy state: ${MANAGED_TIMERS[*]}" >&2
  fi
  return "$failed"
}

is_newer_unit() {
  local name="$1" candidate
  for candidate in "${NEW_UNITS[@]}"; do
    if [ "$name" = "$candidate" ]; then
      return 0
    fi
  done
  return 1
}

restore_units_from_backup() {
  [ -n "$BACKUP" ] && [ -d "$BACKUP/units" ] || return 0
  local name
  for name in "${UNIT_NAMES[@]}"; do
    if [ -f "$BACKUP/units/$name" ]; then
      install -m 0644 "$BACKUP/units/$name" "/etc/systemd/system/$name" || return 1
    elif is_newer_unit "$name"; then
      # 本次部署新引入的单元（复核 / 流水线轻量 / 流水线全量）：回滚时旧版本没有它们，
      # 必须移除，避免留下引用旧代码的 timer / OnSuccess 目标。
      systemctl disable "$name" >/dev/null 2>&1 || true
      rm -f "/etc/systemd/system/$name" || return 1
    fi
  done
  systemctl daemon-reload || return 1
}

# pipeline 是后加的代码目录：旧备份里没有它时保持 /opt/deepseek-pipeline 不变，
# 不报错、也不做 --delete（否则会把新代码删空却没有任何回滚收益）。
restore_pipeline_code() {
  local rb="$1"
  if [ ! -d "$rb/deepseek-pipeline/pipeline" ]; then
    return 0
  fi
  # 函数会被 ! / || 调用；必须显式报错，不能依赖 set -e。
  local name
  for name in pipeline tools; do
    [ -d "$rb/deepseek-pipeline/$name" ] || continue
    rsync -a --delete --chown=root:root --chmod=D755,F644 \
      "$rb/deepseek-pipeline/$name/" "/opt/deepseek-pipeline/$name/" || return 1
  done
}

rollback_code() {
  [ -n "$BACKUP" ] && [ -f "$BACKUP/code.tar.gz" ] || return 0
  echo "rollback: restoring code from $BACKUP" >&2
  local rb
  rb="$(mktemp -d /tmp/deepseek-rollback.XXXXXX)" || return 1
  if ! tar -xzf "$BACKUP/code.tar.gz" -C "$rb"; then
    rm -rf "$rb"
    echo "ERROR: 代码回滚解包失败，备份仍在 $BACKUP" >&2
    return 1
  fi
  # 用 --delete 反向同步：失败版本新增、旧备份没有的文件也必须消失，
  # 否则会留下混合版本（例如新模块被旧 import 优先加载）。
  if ! rsync -a --delete --chown=root:root --chmod=D755,F644 \
      "$rb/deepseek-watch/watchsite/" /opt/deepseek-watch/watchsite/ \
    || ! rsync -a --delete --chown=root:root --chmod=D755,F644 \
      "$rb/deepseek-webwatch/webwatch/" /opt/deepseek-webwatch/webwatch/ \
    || ! rsync -a --delete --chown=root:root --chmod=D755,F644 \
      "$rb/docwatch-v2/docwatch/" /opt/docwatch-v2/docwatch/ \
    || ! restore_pipeline_code "$rb"; then
    rm -rf "$rb"
    echo "ERROR: 代码回滚失败，备份仍在 $BACKUP" >&2
    return 1
  fi
  rm -rf "$rb"
  if ! restore_units_from_backup; then
    echo "ERROR: systemd 单元回滚失败，备份仍在 $BACKUP" >&2
    return 1
  fi
  return 0
}

# 恢复 timer 本身也可能部分成功。回滚先停掉已安装的 timer，再停它们触发的服务。
stop_present_units() {
  local unit
  local -a present=()
  for unit in "$@"; do
    [ ! -f "/etc/systemd/system/$unit" ] || present+=("$unit")
  done
  [ "${#present[@]}" -eq 0 ] || systemctl stop "${present[@]}"
}

# 先停旧采集服务，再停它们的 OnSuccess 推送目标。同批 stop 时，
# 推送可能先停完，又被刚结束的采集服务重新拉起。
reisolate_resumed_units() {
  local timer
  local -a producers=()
  for timer in "${MANAGED_TIMERS[@]}"; do
    [ "$timer" = deepseek-watch-push.timer ] || producers+=("${timer%.timer}.service")
  done
  stop_present_units "${MANAGED_TIMERS[@]}" || return 1
  stop_present_units "${producers[@]}" || return 1
  stop_present_units deepseek-watch-push.service || return 1
}

on_exit() {
  local status=$?
  # 先摘掉所有 trap，避免 exit 再次触发 on_exit。
  trap - EXIT HUP INT TERM
  if [ "$status" -ne 0 ] && [ "$TIMERS_STOPPED" -eq 1 ] && [ "$SUCCESS" -ne 1 ]; then
    echo "deploy failed (exit $status); 正尝试自动回滚" >&2
    if [ "$TIMERS_RESTORE_ATTEMPTED" -eq 1 ] && ! reisolate_resumed_units; then
      echo "ERROR: 无法确认单元已停止；不覆盖代码或再次启动，备份仍在 $BACKUP" >&2
    elif rollback_code; then
      restore_timers || true
    else
      # 回滚失败时绝不能恢复 timer：半新半旧的代码继续跑比停着更危险。
      echo "ERROR: 自动回滚失败；所有 timer 保持停止，请人工恢复：" >&2
      echo "  systemctl unmask deepseek-watch-push.service" >&2
      echo "  systemctl start <部署前处于 active 的 timer>" >&2
    fi
  fi
  rm -rf "$STAGE" || true
  rm -f "$ARCHIVE" || true
  exit "$status"
}
trap on_exit EXIT
# SSH 断开 / Ctrl-C / systemd 停止都会发这些信号；只捕获 EXIT 会让脚本停在
# 「push 已 mask、timer 已停止」的中间状态。
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# 安全检查：拒绝包内绝对路径、父目录跳转和符号链接。
if tar -tzf "$ARCHIVE" | awk '/(^\/|(^|\/)\.\.($|\/))/ {bad=1} END {exit bad ? 0 : 1}'; then
  echo "unsafe archive path" >&2
  exit 3
fi
tar -xzf "$ARCHIVE" -C "$STAGE"
if find "$STAGE" -type l -print -quit | grep -q .; then
  echo "archive contains symlink" >&2
  exit 3
fi

# 先做语法检查，避免把坏代码换上去。support 模式只有 docs/tests，跳过。
# 逐个判断目录是否存在：旧本地脚本生成的归档里没有 pipeline/ 或 tools/，直接写死
# 目录名会让 compileall 以「目录不存在」失败、把整次部署判成失败。
if [ "$MODE" = "runtime" ]; then
  compile_dirs=()
  for name in watchsite webwatch docwatch pipeline tools; do
    if [ -d "$STAGE/$name" ]; then
      compile_dirs+=("$STAGE/$name")
    fi
  done
  if [ "${#compile_dirs[@]}" -gt 0 ]; then
    python3 -m compileall -q "${compile_dirs[@]}"
  fi
fi

# 确保目标目录存在。
install -d -m 0755 /opt/deepseek-watch /opt/deepseek-webwatch /opt/docwatch-v2
for d in /opt/deepseek-watch/watchsite /opt/deepseek-webwatch/webwatch /opt/docwatch-v2/docwatch; do
  install -d -m 0755 "$d"
done

# 备份代码和当前 systemd 单元，供失败自动回滚 / 人工回滚使用。
# support 模式（只有 docs/tests 变化）不停 timer，也就不需要回滚点。
if [ "$MODE" = "runtime" ]; then
  BACKUP_ROOT=/opt/deepseek-sync-backups
  install -d -m 0700 "$BACKUP_ROOT"
  BACKUP="$BACKUP_ROOT/$(date +%Y%m%d-%H%M%S)"
  [ ! -e "$BACKUP" ] || BACKUP="$BACKUP-$$"
  install -d -m 0700 "$BACKUP"
  install -d -m 0700 "$BACKUP/units"
  # pipeline 是后加的代码目录：首次部署时 /opt/deepseek-pipeline 可能还不存在，
  # 直接写进 tar 会让备份失败并触发回滚，这里按存在性拼参数。
  # 旧链路退役预留：旧代码目录删掉后不能直接写进 tar（缺路径会让备份失败并回滚）。
  backup_code_paths=()
  for path in deepseek-watch/watchsite deepseek-webwatch/webwatch docwatch-v2/docwatch \
              deepseek-pipeline/pipeline deepseek-pipeline/tools; do
    if [ -d "/opt/$path" ]; then
      backup_code_paths+=("$path")
    fi
  done
  if [ "${#backup_code_paths[@]}" -gt 0 ]; then
    tar -C /opt -czf "$BACKUP/code.tar.gz" "${backup_code_paths[@]}"
  fi
  for name in "${UNIT_NAMES[@]}"; do
    if [ -f "/etc/systemd/system/$name" ]; then
      cp -p "/etc/systemd/system/$name" "$BACKUP/units/$name"
    fi
  done

  # 保留最近 3 份备份（用户 2026-11-30 规则：同类备份最多 3 份）。
  find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' \
    | sort | head -n -3 \
    | while IFS= read -r old; do rm -rf "$BACKUP_ROOT/$old"; done
fi

# DynamicUser 的链接相对 /var/lib 解析。仅重建旧 helper 留下的已知悬空链接，
# 不覆盖其它链接或真实目录；后续 ACL 必须能找到状态目录。
ensure_webwatch_state_link() {
  local link="$1" target=private/deepseek-webwatch
  if [ ! -e "$link" ]; then
    local flags=(-sT)
    if [ -L "$link" ]; then
      [ "$(readlink "$link")" = "../$target" ] || return 0
      flags+=(-f)
    fi
    # 只修链接时不改已有状态目录的属主、权限或 ACL mask。
    if [ ! -d "${link%/*}/$target" ]; then
      # install -d 只给末级目录应用 mode，缺失的 private 父目录须单独创建。
      [ -d "${link%/*}/private" ] || install -d -m 0700 "${link%/*}/private" || return 1
      install -d -m 0700 "${link%/*}/$target" || return 1
    fi
    ln "${flags[@]}" "$target" "$link"
  elif [ -d "$link" ] && [ ! -L "$link" ]; then
    echo "ERROR: $link 是真实目录，不是指向状态目录的符号链接。" >&2
    echo "       请先确认并迁移原有 webwatch 数据，不要覆盖真实目录。" >&2
    return 1
  fi
}

# 推送服务的专用用户与只读权限。必须在停 timer 之前做完；失败时线上保持原状。
prepare_permissions() {
  if ! getent group "$WATCH_USER" >/dev/null 2>&1; then
    groupadd --system "$WATCH_USER"
  fi
  if ! id -u "$WATCH_USER" >/dev/null 2>&1; then
    useradd --system --gid "$WATCH_USER" --home-dir /nonexistent --no-create-home \
      --shell /usr/sbin/nologin "$WATCH_USER"
  fi

  if ! command -v setfacl >/dev/null 2>&1; then
    echo "ERROR: 未找到 setfacl（acl 包）。推送用户需要只读 ACL；请先安装 acl 再执行同步。" >&2
    return 1
  fi

  if [ -d /var/lib/deepseek-watch-push ]; then
    chown -R "$WATCH_USER:$WATCH_USER" /var/lib/deepseek-watch-push
    chmod 0750 /var/lib/deepseek-watch-push
  else
    install -d -m 0750 -o "$WATCH_USER" -g "$WATCH_USER" /var/lib/deepseek-watch-push
  fi
  ensure_webwatch_state_link /var/lib/deepseek-webwatch
  [ -d /opt/docwatch-v2/data ] || install -d -m 0755 /opt/docwatch-v2/data
  # 推送服务通过只读 bind 读取 webwatch 数据；这个挂载点必须提前存在。
  install -d -m 0755 /var/lib/deepseek-webwatch-ro

  grant_webwatch_acl
  grant_read_acl /opt/docwatch-v2/data
  # 推送服务要 import docwatch（分组、规则定级、从证据包抽行级 diff），
  # 所以代码目录也要只读 ACL；默认的 --x 只能穿过、不能读，导入会失败。
  # Python 的 import 还会在 path entry 上 listdir，故父目录本身要有读+搜索：
  # 只加这一层不递归，避免把 env（含密钥）也开放给推送用户。
  setfacl -m "u:${WATCH_USER}:r-x" /opt/docwatch-v2
  grant_read_acl /opt/docwatch-v2/docwatch
}

# P2-32：find 枚举之后文件可能被运行中的 docwatch/webwatch 删除；
# 单文件已消失（ENOENT）视为成功，其它 setfacl 失败仍然报错。
setfacl_tolerant() {
  local spec="$1"
  local path="$2"
  if setfacl -m "$spec" "$path" 2>/dev/null; then
    return 0
  fi
  if [ ! -e "$path" ]; then
    return 0
  fi
  echo "ERROR: setfacl 失败：$path（$spec）" >&2
  return 1
}

# 树形只读 ACL 的公共实现：目录只 find 一遍，同时打访问 ACL 与默认 ACL；
# 文件只 find 一遍，逐个打文件 ACL。file_spec 区分普通目录与 webwatch 的 mask 抬高。
grant_tree_acl() {
  local user="$1"
  local target="$2"
  local file_spec="$3"
  local failed=0
  local path
  setfacl -m "u:${user}:rX" "$target"
  while IFS= read -r -d '' path; do
    setfacl_tolerant "u:${user}:rx" "$path" || failed=1
    # 默认 ACL 保证以后新生成的文件 / 目录也可读。
    setfacl_tolerant "d:u:${user}:rx" "$path" || failed=1
  done < <(find "$target" -type d -print0)
  while IFS= read -r -d '' path; do
    setfacl_tolerant "u:${user}:${file_spec}" "$path" || failed=1
  done < <(find "$target" -type f -print0)
  return "$failed"
}

grant_read_acl() {
  grant_tree_acl "$WATCH_USER" "$1" "r"
}

grant_webwatch_acl_user() {
  # 真实路径在 /var/lib/private 下；只加目标目录 ACL，不改 private 父目录（systemd 要求 0700）。
  # 文件规格带 m::r 抬高 ACL mask；否则 0600 的旧 state.json 会把读取权限压成无效。
  grant_tree_acl "$1" "$2" "r,m::r"
}

grant_webwatch_acl() {
  local target
  target="$(realpath /var/lib/deepseek-webwatch)"
  # 推送用户（deepseek-watch）需要只读访问；复核 agent 的 judge_agent 用户已随复核子系统删除。
  if ! getent passwd "$WATCH_USER" >/dev/null 2>&1; then
    echo "WARN: 跳过 webwatch ACL：用户不存在 $WATCH_USER" >&2
    return 1
  fi
  grant_webwatch_acl_user "$WATCH_USER" "$target"
}

# 部署期间先等正在跑的轮次自己结束，最多等 DEPLOY_WAIT_ROUND 秒（默认 90）。
# 2026-12-11 09:39 部署直接 SIGTERM 了正在跑的轻量轮，留下一条「已开始、无结果」
# 的空记录（cycle_reports.complete=0、没有明细），事后看着像抓取失败，其实是自己
# 杀的。轻量轮正常 30~90 秒跑完，等一下比留半截记录划算。
wait_round_finish() {
  # 每个服务各有一份等待预算：共用 waited 时，轻量轮先把 90 秒耗光，
  # 同时 active 的全量轮会零等待被 SIGTERM（23:00 全量窗口必与轻量轮重叠）。
  # 三个服务都是 Type=oneshot：运行中的 ActiveState 是 activating，跑完才是
  # inactive，永远不会是 active——只认 active 等于一次都不等（R17 曾因此失效）。
  # 判读一次可能跑几十分钟，等不满预算就 SIGTERM：已判完的落库，剩下的下一分钟重试。
  local limit="${DEPLOY_WAIT_ROUND:-90}" waited=0 total=0 svc state
  for svc in deepseek-pipeline.service deepseek-pipeline-full.service \
    deepseek-judge.service; do
    waited=0
    while [ "$waited" -lt "$limit" ]; do
      state=$(systemctl is-active "$svc" 2>/dev/null || true)
      case "$state" in
        active|activating|reloading) ;;
        *) break ;;
      esac
      sleep 2
      waited=$((waited + 2))
    done
    total=$((total + waited))
  done
  if [ "$total" -gt 0 ]; then
    echo "部署：已等 ${total}s 让正在跑的轮次自己结束" >&2
  fi
  return 0
}

if [ "$MODE" = "runtime" ]; then
  prepare_permissions

  # 部署期间暂停定时器；当前正在跑的单次服务不强行杀，避免截断 docwatch 的判读。
  # 但要先停掉并 mask 推送服务：webwatch / docwatch 的 OnSuccess 可能在 rsync 途中
  # 被正在结束的巡检触发，跑在半新半旧的代码上。
  # 先置恢复标记：即使 stop 命令异常退出，EXIT trap 也会按快照恢复。
  TIMERS_STOPPED=1
  capture_timer_states
  if ! systemctl mask --now deepseek-watch-push.service 2>/dev/null; then
    echo "WARN: systemctl mask deepseek-watch-push.service 失败，OnSuccess 仍可能在部署途中触发" >&2
  fi
  # 复核子系统已删除：旧 timer 若还在跑，会调用已删除的模块；先停掉再部署。
  systemctl mask --now deepseek-recheck.service >/dev/null 2>&1 || true
  systemctl disable --now deepseek-recheck.timer >/dev/null 2>&1 || true
  systemctl stop "${MANAGED_TIMERS[@]}" 2>/dev/null || true
  # timer 停止不会中断已经触发的 oneshot 服务。pipeline 正在判读 / 发布时
  # 替换代码会混入新旧模块，因此显式停掉；旧链仍沿用原行为，不打断 docwatch。
  # 停之前先等这一轮跑完：杀在半截会留下「已开始、无结果」的空记录（R17）。
  wait_round_finish
  systemctl stop deepseek-pipeline.service deepseek-pipeline-full.service \
    deepseek-judge.service >/dev/null 2>&1 || true
fi

for pair in \
  "watchsite:/opt/deepseek-watch/watchsite" \
  "webwatch:/opt/deepseek-webwatch/webwatch" \
  "docwatch:/opt/docwatch-v2/docwatch" \
  "pipeline:/opt/deepseek-pipeline/pipeline"
do
  src="${pair%%:*}"
  dst="${pair#*:}"
  # 归档里没有这个目录（旧本地脚本的归档，或 support 模式只含部分目录）就整段跳过：
  # 兼容「只同步三个老目录」的旧调用，也不会先凭空建出一个空代码目录。
  [ -d "$STAGE/$src" ] || continue
  install -d -m 0755 "$dst"
  if [ "$MODE" = "runtime" ]; then
    rsync -a --delete --chown=root:root --chmod=D755,F644 \
      --exclude='__pycache__/' --exclude='*.pyc' --exclude='.pytest_cache/' \
      --exclude='data/' --exclude='render/out/' \
      "$STAGE/$src/" "$dst/"
  else
    # support 模式：只覆盖 docs/tests，不 --delete，绝不碰 runtime 文件。
    rsync -a --chown=root:root --chmod=D755,F644 \
      --exclude='__pycache__/' --exclude='*.pyc' --exclude='.pytest_cache/' \
      --exclude='data/' --exclude='render/out/' \
      "$STAGE/$src/" "$dst/"
  fi
done

# 基线体检（D50 的部署闸门）：新代码 + 生产基线必须匹配。
# 页面任务基线里还留着旧 handler 的 models / versions 键，或 compare_mode 不一致，
# 说明这次部署没有做基线迁移；直接启动会在首轮产 gone_page 假事件。这里只读扫描，
# 通过才继续安装 unit / 启动 timer；不通过 exit 4，EXIT trap 会回滚代码。
if [ "$MODE" = "runtime" ] && [ -d "$STAGE/pipeline" ]; then
  if ! PYTHONPATH="$STAGE" PIPELINE_DATA_DIR=/var/lib/deepseek-pipeline \
      python3 -m pipeline.baseline_audit --data-dir /var/lib/deepseek-pipeline; then
    echo "ERROR: 基线体检未通过，拒绝启动新代码（详见上方报告）" >&2
    exit 4
  fi
fi

# 同步部署单元；env 文件都在 /opt/*/env，不在这些目录里，绝不会被覆盖。
# support 模式只更新 docs/tests，unit 与 runtime 哈希都没变，不需要重装 / 重启。
if [ "$MODE" = "runtime" ]; then
  # 旧链路退役预留：六个旧 unit 在正式下线后会从包里消失。缺了就跳过，
  # 不能让整次部署失败（set -e 下 install 找不到文件会直接中断并触发回滚）。
  # 流水线 unit 是后加的，旧本地脚本的归档里同样没有它们；这里只安装、不 enable，
  # 正式切换另行授权。统一用 src:name 列表，安装循环只写一份。
  for pair in \
    "deploy:deepseek-watch-push.service" \
    "deploy:deepseek-watch-push.timer" \
    "deploy:deepseek-webwatch.service" \
    "deploy:deepseek-webwatch.timer" \
    "docwatch/deploy:docwatch-v2.service" \
    "docwatch/deploy:docwatch-v2.timer" \
    "deploy:deepseek-pipeline.service" \
    "deploy:deepseek-pipeline.timer" \
    "deploy:deepseek-pipeline-full.service" \
    "deploy:deepseek-pipeline-full.timer" \
    "deploy:deepseek-pipeline-daily.service" \
    "deploy:deepseek-pipeline-daily.timer" \
    "deploy:deepseek-judge.service" \
    "deploy:deepseek-judge.timer" \
    "deploy:deepseek-replay-retention.service" \
    "deploy:deepseek-replay-retention.timer"
  do
    unit_src="${pair%%:*}"
    unit_name="${pair#*:}"
    if [ -f "$STAGE/$unit_src/$unit_name" ]; then
      install -m 0644 "$STAGE/$unit_src/$unit_name" "/etc/systemd/system/$unit_name"
    fi
  done

  # 判读 agent 的工作区要从这里复制 tools/q.py（pipeline/judge_agent._QUERY_SRC 按
  # /opt/deepseek-pipeline/tools/judge_query.py 找）。缺了它会静默跳过复制，
  # 而 导航.md 强制要求模型跑 q.py 自检，每条判读都会失败。
  # 历史回放（tools/replay_agent.py、tools/replay_batch.py）同样只装到服务器，
  # 不参与生产链路：它们只读证据、只往 /srv/deepseek-watch/work 里写回放结果。
  if [ -f "$STAGE/tools/judge_query.py" ]; then
    install -d -m 0755 /opt/deepseek-pipeline/tools
    for name in judge_query.py replay_agent.py replay_batch.py; do
      if [ -f "$STAGE/tools/$name" ]; then
        install -m 0644 "$STAGE/tools/$name" "/opt/deepseek-pipeline/tools/$name"
      fi
    done
  fi

  # 复核单元已退役：不再随包安装；服务器上旧版本留下的要停用并删除，
  # 否则 timer 会继续调用已删除的 watchsite.recheck。回滚时
  # restore_units_from_backup 会按 UNIT_NAMES 从备份把单元文件恢复回来。
  for name in "${RETIRED_UNITS[@]}"; do
    systemctl disable --now "$name" >/dev/null 2>&1 || true
    rm -f "/etc/systemd/system/$name"
  done
  systemctl unmask deepseek-recheck.service >/dev/null 2>&1 || true

  systemctl daemon-reload
  # S-A7：unmask 失败不能静默吞掉；后续 enable 若因 masked 失败会触发回滚。
  if ! systemctl unmask deepseek-watch-push.service >/dev/null 2>&1; then
    echo "WARN: systemctl unmask deepseek-watch-push.service 失败（可能仍为 masked）" >&2
  fi
  TIMERS_RESTORE_ATTEMPTED=1
  restore_timers
  TIMERS_STOPPED=0
fi

install -d -m 0755 /var/lib/deepseek-sync
# S-A6：第一列是包含 docs/tests 的总哈希，第二列是 runtime 哈希；
# sync_server --check 只比第一列，部署时用第二列判断是否需要停/启 timer。
printf '%s %s\n' "$CONTENT_HASH" "$RUNTIME_HASH" > /var/lib/deepseek-sync/last-hash
SUCCESS=1

echo "deployed ${CONTENT_HASH:0:12} mode=$MODE ($(date -Is))"
