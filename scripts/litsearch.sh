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
hport() { local p; p="$(getenv HTTP_PORT)"; echo "${p:-80}"; }
sport() { local p; p="$(getenv HTTPS_PORT)"; echo "${p:-443}"; }
# 对外访问地址（非 443 端口时带上端口号）
https_url() { local s; s="$(sport)"; if [ "$s" = 443 ]; then echo "https://$(getenv DOMAIN)"; else echo "https://$(getenv DOMAIN):${s}"; fi; }

# ---------------------------------------------------------------- 端口占用检测
# Cloudflare 代理只转发这些端口，备选端口都从里面挑
CF_HTTP_PORTS="80 8080 8880 2052 2082 2086 2095"
CF_HTTPS_PORTS="443 8443 2053 2083 2087 2096"
port_holders() { # 列出占用某端口的容器 / 进程
  docker ps --filter "publish=$1" --format '{{.Names}}' 2>/dev/null | sed 's/^/容器 /' || true
  ss -ltnpH "( sport = :$1 )" 2>/dev/null | grep -o 'users:(("[^"]*"' | cut -d'"' -f2 | grep -v '^docker-proxy$' | sed 's/^/进程 /' || true
  return 0
}
port_busy() { [ -n "$(port_holders "$1")" ] || ss -ltnH "( sport = :$1 )" 2>/dev/null | grep -q .; }
first_free() { local p; for p in "$@"; do port_busy "$p" || { echo "$p"; return; }; done; }
show_holders() { local h; h="$(port_holders "$1" | sort -u | paste -sd' ' -)"; echo "  端口 $1 已被占用：${h:-未知程序}"; }

# 本服务自己的端口（默认 8000）被占用时自动换一个
check_app_port() {
  docker ps -q -f name='^usclitsearch$' | grep -q . && return 0   # 已在运行，端口就是它自己
  local p; p="$(port)"; port_busy "$p" || return 0
  show_holders "$p"
  local n; n="$(first_free $(seq 8001 8099))"; [ -n "$n" ] || die "8001-8099 都被占用，请用 litsearch config 手动设置 PORT"
  setenv PORT "$n"; say "本服务端口自动改为 ${n}"
}

# 80/443 被其他程序占用时自动换到 Cloudflare 支持的备用端口
check_proxy_ports() {
  local hp sp nh ns
  hp="$(hport)"; sp="$(sport)"
  if ! port_busy "$hp" && ! port_busy "$sp"; then return 0; fi
  echo
  warn "反代端口被其他程序占用："
  port_busy "$hp" && show_holders "$hp"
  port_busy "$sp" && show_holders "$sp"
  if port_busy "$hp"; then nh="$(first_free $CF_HTTP_PORTS)"; else nh="$hp"; fi
  if port_busy "$sp"; then ns="$(first_free $CF_HTTPS_PORTS)"; else ns="$sp"; fi
  [ -n "$nh" ] && [ -n "$ns" ] || die "Cloudflare 支持的备用端口都被占用了，请先停掉占用 80/443 的程序"
  setenv HTTP_PORT "$nh"; setenv HTTPS_PORT "$ns"
  say "自动改用端口：HTTP ${nh}，HTTPS ${ns}"
}

# 选择 Caddy 配置：80 端口归本服务 → 标准 Let's Encrypt；高位端口 → 优先 Let's Encrypt，拿不到用自签证书
#（访客看到的是 Cloudflare 的证书；已手动配置 HTTPS_MODE=cloudflare + CF_API_TOKEN 的保持 DNS 验证）
select_caddyfile() {
  if [ "$(getenv HTTPS_MODE)" = http ] && [ "$(hport)" != 80 ]; then setenv CADDYFILE Caddyfile.highport
  else setenv CADDYFILE Caddyfile; fi
}
highport() { [ "$(getenv CADDYFILE)" = Caddyfile.highport ]; }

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
  local ce; ce="$(getenv ACME_EMAIL)"
  ask e "申请证书的邮箱${ce:+（回车 = ${ce}）}: " "$ce"
  [ -n "$e" ] || die "需要一个邮箱来申请证书"
  # 默认 HTTP 验证；已手动配置成 Cloudflare DNS 验证（HTTPS_MODE=cloudflare + CF_API_TOKEN）的保持不变
  if [ "$(getenv HTTPS_MODE)" != cloudflare ] || [ -z "$(getenv CF_API_TOKEN)" ]; then setenv HTTPS_MODE http; fi
  setenv DOMAIN "$d"; setenv ACME_EMAIL "$e"; setenv BIND_ADDR 127.0.0.1

  echo
  say "证书由 Let's Encrypt 签发，有效期 90 天，到期前约 30 天自动续期。请确认 Cloudflare 上："
  echo "  • A 记录 ${d} → $(public_ip)"
  echo "  • SSL/TLS 加密模式：完全（严格）Full (strict)"
  echo "  • 边缘证书 →「始终使用 HTTPS」保持关闭（续期要用 80 端口；HTTP 跳 HTTPS 由本机自动完成）"
  echo "  • VPS 防火墙放行 80、443（若被占用会自动换成高位端口，见最后的提示）"
}

# 用了高位端口时的提示
port_tips() {
  [ "$(getenv HTTPS_MODE)" != off ] && [ "$(sport)" != 443 ] || return 0
  echo
  say "80/443 被占用，已改用高位端口 HTTP $(hport) / HTTPS $(sport)。Cloudflare 上这样设置（不需要 API 令牌）："
  echo "  • DNS 记录保持橙色云朵「已代理」"
  if highport; then
  echo "  • SSL/TLS 加密模式改为「完全 Full」（不要选「严格」：本机用的是自签证书，访客看到的是 Cloudflare 自动续期的证书）"
  fi
  echo "  • 规则 → Origin Rules → 创建规则：主机名 等于 $(getenv DOMAIN) → 目标端口 改写为 $(sport)"
  echo "  • SSL/TLS → 边缘证书 → 打开「始终使用 HTTPS」"
  echo "  设好后直接访问 https://$(getenv DOMAIN)（不加 Origin Rule 时访问 $(https_url)）"
  echo "  VPS 防火墙需放行 $(hport)、$(sport)。"
}

wait_https() {
  local d; d="$(getenv DOMAIN)"; [ -n "$d" ] || return 0
  say "等待证书申请（最多约 2 分钟）…"
  for _ in $(seq 1 "${HTTPS_WAIT:-40}"); do
    if curl -kfsS --max-time 5 --resolve "${d}:$(sport):127.0.0.1" "$(https_url)/healthz" >/dev/null 2>&1; then
      say "HTTPS 已就绪：$(https_url)"; return 0; fi
    sleep 3
  done
  warn "HTTPS 暂未就绪。运行 litsearch logs caddy 查看原因（常见：DNS 未生效、端口未放行、Cloudflare 设置不对）"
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
  check_app_port
  if [ "$(getenv HTTPS_MODE)" != off ] && [ -n "$(getenv DOMAIN)" ]; then check_proxy_ports; fi
  select_caddyfile
  dc up -d --build --remove-orphans
  wait_health || true
  wait_https
}

summary() {
  local d; d="$(getenv DOMAIN)"
  echo
  say "访问信息"
  if [ -n "$d" ] && [ "$(getenv HTTPS_MODE)" != off ]; then echo "  地址：  $(https_url)"; else echo "  地址：  http://$(public_ip):$(port)"; fi
  if [ -n "$(getenv APP_PASSWORD)" ]; then
    echo "  用户名：$(getenv APP_USER)"
    echo "  密码：  $(getenv APP_PASSWORD)"
    echo "  （保存在 ${DIR}/.env；litsearch passwd off 可关闭密码）"
  else
    echo "  访问密码：未开启，打开网址即可使用（litsearch passwd 可开启）"
  fi
  echo
  echo "  常用命令：litsearch update | status | logs | domain | port | config | passwd | cert | help"
  port_tips
}

# ---------------------------------------------------------------- 命令
case "${1:-help}" in
  setup)      # 首次安装向导（install.sh 调用）
    ensure_env
    if [ -n "${DOMAIN:-}" ]; then   # 非交互：用环境变量直接配置
      setenv DOMAIN "$DOMAIN"; setenv ACME_EMAIL "${ACME_EMAIL:-}"; setenv HTTPS_MODE "${HTTPS_MODE:-http}"
      setenv CF_API_TOKEN "${CF_API_TOKEN:-}"; setenv BIND_ADDR 127.0.0.1
    else
      domain_wizard
    fi
    setenv SETUP_DONE 1 ;;
  up)         up; summary ;;
  port)       # litsearch port [HTTPS端口] [HTTP端口]；不带参数 = 自动检测并换到空闲端口
    ensure_env
    [ -n "$(getenv DOMAIN)" ] || die "还没配置域名，先运行 litsearch domain"
    docker compose --profile https --profile https-cf rm -sf caddy caddy-cf >/dev/null 2>&1 || true
    if [ -n "${2:-}" ]; then
      setenv HTTPS_PORT "$2"; setenv HTTP_PORT "${3:-$(hport)}"
      for p in "$(sport)" "$(hport)"; do port_busy "$p" && { show_holders "$p"; die "端口 $p 被占用，换一个"; }; done
    else
      setenv HTTP_PORT 80; setenv HTTPS_PORT 443
    fi
    up; summary ;;
  domain)     ensure_env; domain_wizard; up; summary ;;
  update)
    old="$(git rev-parse --short HEAD)"
    git pull --ff-only
    # 用拉下来的新脚本继续执行（否则 bash 仍在跑内存里的旧版本）
    exec "$DIR/scripts/litsearch.sh" post-update "$old" ;;
  post-update)
    up
    docker image prune -f >/dev/null
    say "已更新：${2:-?} → $(git log -1 --format='%h %s')"
    summary ;;
  start)      dc up -d ;;
  stop)       docker compose --profile https --profile https-cf down ;;
  restart)    dc up -d --force-recreate ;;
  logs)
    svc="${2:-litsearch}"; [ "$svc" = caddy ] && [ "$(getenv HTTPS_MODE)" = cloudflare ] && svc=caddy-cf
    dc logs -f --tail=200 "$svc" ;;
  status)
    dc ps
    if curl -fsS "http://127.0.0.1:$(port)/healthz" >/dev/null 2>&1; then echo "健康检查：正常"; else echo "健康检查：失败"; fi
    echo "HTTPS：$(getenv HTTPS_MODE) $(https_url)（HTTP $(hport) / HTTPS $(sport)）"
    echo "版本：  $(git log -1 --format='%h %ad %s' --date=short)"
    echo "PDF 缓存：$(du -sh data/downloads 2>/dev/null | cut -f1)" ;;
  cert)
    d="$(getenv DOMAIN)"; [ -n "$d" ] || die "未配置域名"
    echo | openssl s_client -connect "127.0.0.1:$(sport)" -servername "$d" 2>/dev/null | openssl x509 -noout -subject -issuer -dates \
      || die "读取证书失败，运行 litsearch logs caddy 查看"
    echo "（Caddy 会在到期前约 30 天自动续期）" ;;
  config)
    ensure_env
    "${EDITOR:-$(command -v nano || command -v vi)}" .env
    up ;;
  passwd)
    ensure_env
    if [ "${2:-}" = off ]; then
      setenv APP_PASSWORD ""
      dc up -d --force-recreate litsearch
      echo "已关闭访问密码，打开网址即可使用" ;
    else
      pw="${2:-$(randpw)}"
      setenv APP_PASSWORD "$pw"
      dc up -d --force-recreate litsearch
      echo "已开启访问密码：用户名 $(getenv APP_USER)，密码 $pw"
    fi ;;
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
  port [HTTPS] [HTTP]  更换反代端口；不带参数 = 优先 80/443，被占用时自动换空闲端口
  cert          查看证书有效期
  config        编辑 .env 配置并重启生效
  passwd [新密码|off]  开启 / 重置访问密码（不填随机生成；off = 关闭密码）
  restart | start | stop
  backup        备份配置、证书和 PDF 缓存到 ~/
  clean-cache   清空已下载的 PDF 缓存
  uninstall     删除容器（保留代码和数据）
USAGE
    ;;
esac
