#!/usr/bin/env bash
# 只读探测：评估这台服务器是否适合自建 Postfix 发信。
# 不安装、不修改任何配置，只打印当前状态。
set -u

line() { printf '\n===== %s =====\n' "$1"; }

# 只解析一次 FQDN：基本信息与文末的邮件相关配置共用，避免两次 hostname -f。
HOST_FQDN="$(hostname -f 2>/dev/null || true)"

line "基本信息"
printf '主机名: '; if [ -n "$HOST_FQDN" ]; then echo "$HOST_FQDN"; else hostname; fi
printf '系统: '; (grep -E '^(PRETTY_NAME|VERSION)=' /etc/os-release 2>/dev/null | tr '\n' ' ') || echo "未知"
printf '内核: '; uname -r
printf '当前用户: '; id -un

line "公网 IP"
IP="$(curl -fsS --max-time 10 https://ifconfig.me 2>/dev/null || true)"
if [ -z "$IP" ]; then
  IP="$(curl -fsS --max-time 10 https://api.ipify.org 2>/dev/null || true)"
fi
if [ -n "$IP" ]; then
  echo "$IP"
else
  echo "无法获取（可能是出站 HTTPS 被限制，或 curl 未安装）"
fi

line "华为云区域（元数据服务）"
REGION="$(curl -fsS --max-time 3 http://169.254.169.254/latest/meta-data/placement/region 2>/dev/null || true)"
if [ -n "$REGION" ]; then
  echo "$REGION"
else
  echo "无法读取（不影响后面的 25 端口测试）"
fi

line "25 端口出方向测试"
check_port() {
  local host="$1" port="$2"
  if timeout 5 bash -c "</dev/tcp/${host}/${port}" 2>/dev/null; then
    echo "${host}:${port} 可连接"
  else
    echo "${host}:${port} 不可连接/超时"
  fi
}
check_port "gmail-smtp-in.l.google.com" 25
check_port "smtp.qq.com" 25

line "反向解析 PTR"
if [ -n "$IP" ]; then
  if command -v dig >/dev/null 2>&1; then
    echo "PTR: $(dig -x "$IP" +short 2>/dev/null | tr '\n' ' ')"
  elif command -v host >/dev/null 2>&1; then
    host "$IP" 2>/dev/null || true
  else
    echo "没有 dig/host，尝试 getent："
    getent hosts "$IP" 2>/dev/null || echo "无法查询"
  fi
else
  echo "跳过：没有拿到公网 IP"
fi

line "邮件软件状态"
for cmd in postfix opendkim opendkim-genkey; do
  if command -v "$cmd" >/dev/null 2>&1; then
    echo "$cmd: 已安装（$(command -v "$cmd")）"
  else
    echo "$cmd: 未安装"
  fi
done
if systemctl list-unit-files 2>/dev/null | grep -q '^postfix\.service'; then
  echo "postfix.service: $(systemctl is-active postfix 2>/dev/null || true)"
else
  echo "postfix.service: 不存在"
fi

line "25 端口监听状态（是否能收入站退信）"
if command -v ss >/dev/null 2>&1; then
  ss -lnt 2>/dev/null | grep -E '(:25[[:space:]]|:25$)' || echo "没有进程监听 25 端口"
else
  netstat -lnt 2>/dev/null | grep -E '(:25[[:space:]]|:25$)' || echo "没有进程监听 25 端口（或没有 ss/netstat）"
fi

line "本机域名/邮件相关配置"
printf 'hostname -f: '; if [ -n "$HOST_FQDN" ]; then echo "$HOST_FQDN"; else echo "无"; fi
printf 'resolv.conf: '; grep -E '^nameserver' /etc/resolv.conf 2>/dev/null | tr '\n' ' '; echo
if [ -f /etc/postfix/main.cf ]; then
  echo "已存在 /etc/postfix/main.cf"
else
  echo "没有 /etc/postfix/main.cf"
fi

line "结论提示"
echo "如果上面 25 端口两项都是“可连接”，且你有可管理 DNS 的域名，才具备自建 Postfix 的基础条件。"
echo "如果 25 端口不可连接，需要先确认华为云区域并申请解封；没有域名则不建议继续。"
