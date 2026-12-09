#!/usr/bin/env bash
# USCLitSearch 运维命令（安装后直接用：litsearch <命令>）
set -euo pipefail
DIR="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$DIR"

# ---------------------------------------------------------------- 工具函数
say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }
has_tty() { [ -z "${NONINTERACTIVE:-}" ] && { : </dev/tty; } 2>/dev/null; }
ask() { # ask 变量名 提示 [默认值]：有终端时交互读取，否则用默认值
  local __v=""
  if has_tty; then read -r -p "$2" __v </dev/tty || true; fi
  printf -v "$1" '%s' "${__v:-${3:-}}"; }
getenv() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }
setenv() {
  local k="$1" v="$2"
  v="${v//\\/\\\\}"; v="${v//&/\\&}"; v="${v//|/\\|}"
  if grep -qE "^${k}=" .env; then sed -i "s|^${k}=.*|${k}=${v}|" .env; else printf '%s=%s\n' "$k" "$2" >> .env; fi; }
randpw() { head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-16; }
port() { local p; p="$(getenv PORT)"; echo "${p:-8000}"; }

# 根据 HTTPS_MODE 选择启用哪个 Caddy
profiles() {
  case "$(getenv HTTPS_MODE)" in
    http) echo "--profile https" ;;
    cloudflare) echo "--profile https-cf" ;;
    *) echo "" ;;
  esac; }
# shellcheck disable=SC2046
dc() { docker compose $(profiles) "$@"; }

# 新版本在 .env.example 里加的配置项，补进已有的 .env（不覆盖已有值）
ensure_env() {
  [ -f .env ] || { cp .env.example .env; chmod 600 .env; }
  while IFS= read -r line; do
    case "$line" in ''|\#*) continue ;; esac
    k="${line%%=*}"
    grep -qE "^${k}=" .env || echo "$line" >> .env
  done < .env.example
  [ -n "$(getenv APP_PASSWORD)" ] || setenv APP_PASSWORD "$(randpw)"
  mkdir -p data/downloads data/caddy/data data/caddy/config
  chown -R 10001:10001 data/downloads 2>/dev/null || true
}

public_ip() { curl -fsS -4 --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}'; }

# ---------------------------------------------------------------- 域名向导
domain_wizard() {
  echo
  say "域名与 HTTPS 设置"
  local cur; cur="$(getenv DOMAIN)"
  ask d "绑定的域名（例如 lit.example.com，回车 = ${cur:-不使用域名}）: " "$cur"
  if [ -z "$d" ]; then
    setenv HTTPS_MODE off; setenv DOMAIN ""; setenv BIND_ADDR 0.0.0.0
    say "不使用域名，将通过 http://IP:$(port) 访问"; return
  fi
  d="${d#http://}"; d="${d#https://}"; d="${d%%/*}"
  ask e "申请证书的邮箱（Let's Encrypt 到期提醒，回车 = $(getenv ACME_EMAIL)）: " "$(getenv ACME_EMAIL)"
  [ -n "$e" ] || die "需要一个邮箱来申请证书"
  echo
  echo "  这个域名在 Cloudflare 的 DNS 记录是哪种？"
  echo "    1) 灰色云朵「仅 DNS」——直接用 HTTP 验证申请证书"
  echo "    2) 橙色云朵「已代理」——用 Cloudflare API Token 做 DNS 验证（推荐，最稳）"
  local def=1; [ "$(getenv HTTPS_MODE)" = cloudflare ] && def=2
  ask m "  选择 [1/2，默认 ${def}]: " "$def"
  if [ "$m" = 2 ]; then
    echo
    echo "  在 Cloudflare 控制台 → 我的个人资料 → API 令牌 → 创建令牌 →「编辑区域 DNS」模板，"
    echo "  区域资源选这个域名所在的区域，创建后复制令牌。"
    ask t "  CF_API_TOKEN（回车 = 沿用已有）: " "$(getenv CF_API_TOKEN)"
    [ -n "$t" ] || die "DNS 验证需要 Cloudflare API Token"
    setenv CF_API_TOKEN "$t"; setenv HTTPS_MODE cloudflare
  else
    setenv HTTPS_MODE http
  fi
  setenv DOMAIN "$d"; setenv ACME_EMAIL "$e"; setenv BIND_ADDR 127.0.0.1

  echo
  say "请确认 Cloudflare 上的设置："
  echo "  • DNS 记录：A 记录 ${d} → $(public_ip)"
  echo "  • SSL/TLS → 概述 → 加密模式选「完全（严格）Full (strict)」，不要用「灵活 Flexible」（会无限重定向）"
  [ "$(getenv HTTPS_MODE)" = http ] && echo "  • 若开了橙色云朵，请关闭 SSL/TLS → 边缘证书 →「始终使用 HTTPS」，否则 HTTP 验证会失败（或改用选项 2）"
  echo "  • 服务器防火墙 / 安全组放行 TCP 80 和 443"
  echo "  证书有效期 90 天，Caddy 会在到期前约 30 天自动续期，无需任何操作。"
}

wait_https() {
  local d; d="$(getenv DOMAIN)"; [ -n "$d" ] || return 0
  say "等待证书申请（最多约 2 分钟）…"
  for _ in $(seq 1 40); do
    if curl -fsS --max-time 5 --resolve "${d}:443:127.0.0.1" "https://${d}/healthz" >/dev/null 2>&1; then
      say "HTTPS 已就绪：https://${d}"; return 0; fi
    sleep 3
  done
  warn "暂未拿到证书。运行 litsearch logs caddy 查看原因（常见：DNS 未生效、80 端口未放行、Cloudflare 设置不对）"
}

wait_health() {
  for _ in $(seq 1 30); do
    curl -fsS "http://127.0.0.1:$(port)/healthz" >/dev/null 2>&1 && return 0; sleep 2
  done
  warn "服务未通过健康检查，请运行 litsearch logs 查看日志"; return 1
}

up() {
  ensure_env
  # 切换 HTTPS 模式时先停掉另一个 Caddy，避免占用 80/443
  docker compose --profile https --profile https-cf rm -sf caddy caddy-cf >/dev/null 2>&1 || true
  dc up -d --build --remove-orphans
  wait_health || true
  wait_https
}

summary() {
  local d; d="$(getenv DOMAIN)"
  echo
  say "访问信息"
  if [ -n "$d" ] && [ "$(getenv HTTPS_MODE)" != off ]; then echo "  地址：  https://${d}"; else echo "  地址：  http://$(public_ip):$(port)"; fi
  echo "  用户名：$(getenv APP_USER)"
  echo "  密码：  $(getenv APP_PASSWORD)"
  echo "  （保存在 ${DIR}/.env；litsearch passwd 可重置）"
  echo
  echo "  常用命令：litsearch update | status | logs | domain | config | passwd | cert | help"
}

# ---------------------------------------------------------------- 命令
case "${1:-help}" in
  setup)      # 首次安装向导（install.sh 调用）
    ensure_env
    say "可选配置，直接回车跳过，之后可用 litsearch config 修改"
    ask x "CORE_API_KEY（https://core.ac.uk/services/api 免费申请）: " "$(getenv CORE_API_KEY)"; setenv CORE_API_KEY "$x"
    ask x "S2_API_KEY（Semantic Scholar，可空）: " "$(getenv S2_API_KEY)"; setenv S2_API_KEY "$x"
    ask x "CONTACT_EMAIL（你的邮箱，启用 Unpaywall，可空）: " "$(getenv CONTACT_EMAIL)"; setenv CONTACT_EMAIL "$x"
    if [ -n "${DOMAIN:-}" ]; then   # 非交互：用环境变量直接配置
      setenv DOMAIN "$DOMAIN"; setenv ACME_EMAIL "${ACME_EMAIL:-}"; setenv HTTPS_MODE "${HTTPS_MODE:-http}"
      setenv CF_API_TOKEN "${CF_API_TOKEN:-}"; setenv BIND_ADDR 127.0.0.1
    else
      domain_wizard
    fi ;;
  up)         up; summary ;;
  domain)     ensure_env; domain_wizard; up; summary ;;
  update)
    old="$(git rev-parse --short HEAD)"
    git pull --ff-only
    up
    docker image prune -f >/dev/null
    say "已更新：${old} → $(git log -1 --format='%h %s')" ;;
  start)      dc up -d ;;
  stop)       docker compose --profile https --profile https-cf down ;;
  restart)    dc up -d --force-recreate ;;
  logs)
    svc="${2:-litsearch}"; [ "$svc" = caddy ] && [ "$(getenv HTTPS_MODE)" = cloudflare ] && svc=caddy-cf
    dc logs -f --tail=200 "$svc" ;;
  status)
    dc ps
    if curl -fsS "http://127.0.0.1:$(port)/healthz" >/dev/null 2>&1; then echo "健康检查：正常"; else echo "健康检查：失败"; fi
    echo "HTTPS：$(getenv HTTPS_MODE) $(getenv DOMAIN)"
    echo "版本：  $(git log -1 --format='%h %ad %s' --date=short)"
    echo "PDF 缓存：$(du -sh data/downloads 2>/dev/null | cut -f1)" ;;
  cert)
    d="$(getenv DOMAIN)"; [ -n "$d" ] || die "未配置域名"
    echo | openssl s_client -connect 127.0.0.1:443 -servername "$d" 2>/dev/null | openssl x509 -noout -subject -issuer -dates \
      || die "读取证书失败，运行 litsearch logs caddy 查看"
    echo "（Caddy 会在到期前约 30 天自动续期）" ;;
  config)
    ensure_env
    "${EDITOR:-$(command -v nano || command -v vi)}" .env
    up ;;
  passwd)
    ensure_env
    pw="${2:-$(randpw)}"
    setenv APP_PASSWORD "$pw"
    dc up -d --force-recreate litsearch
    echo "新密码：$pw（用户名 $(getenv APP_USER)）" ;;
  backup)
    f="$HOME/usclitsearch-backup-$(date +%Y%m%d-%H%M).tar.gz"
    tar czf "$f" .env data
    echo "已备份到 $f（含配置、证书和 PDF 缓存）" ;;
  clean-cache)
    find data/downloads -name '*.pdf' -delete
    echo "已清空 PDF 缓存" ;;
  info)       summary ;;
  uninstall)
    ask a "停止并删除容器和镜像（代码和数据保留）？[y/N] " n
    [ "$a" = y ] || exit 0
    docker compose --profile https --profile https-cf down --rmi local
    rm -f /usr/local/bin/litsearch
    echo "已卸载。代码和数据仍在 $DIR，如需彻底删除：rm -rf $DIR" ;;
  *)
    cat <<USAGE
用法：litsearch <命令>
  update        拉取 GitHub 最新代码并重建（日常更新只用这个）
  status        运行状态、版本、缓存大小
  info          显示访问地址、用户名和密码
  logs [caddy]  实时日志（加 caddy 看证书 / 反代日志）
  domain        设置或修改域名、HTTPS 证书（交互式向导）
  cert          查看证书有效期
  config        编辑 .env 配置并重启生效
  passwd [新密码]  重置访问密码（不填则随机生成）
  restart | start | stop
  backup        备份配置、证书和 PDF 缓存到 ~/
  clean-cache   清空已下载的 PDF 缓存
  uninstall     删除容器（保留代码和数据）
USAGE
    ;;
esac
