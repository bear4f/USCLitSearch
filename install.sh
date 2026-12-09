#!/usr/bin/env bash
# USCLitSearch 一键安装 / 重装（Debian / Ubuntu / CentOS 等常见 Linux VPS）
#   curl -fsSL https://raw.githubusercontent.com/bear4f/USCLitSearch/main/install.sh | sudo bash
# 可选环境变量：
#   INSTALL_DIR=/opt/usclitsearch   安装目录
#   DOCKER_MIRROR=Aliyun            国内 VPS 安装 Docker 用镜像（Aliyun / AzureChinaCloud）
#   REPO_URL=...  BRANCH=main       自定义仓库地址 / 分支（国内可换成 GitHub 镜像地址）
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/bear4f/USCLitSearch.git}"
BRANCH="${BRANCH:-main}"
DIR="${INSTALL_DIR:-/opt/usclitsearch}"

say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }
ask()  { # ask 变量名 提示 —— 通过 curl | bash 运行时从终端读输入；无终端则跳过
  local __v; if [ -r /dev/tty ]; then read -r -p "$2" __v </dev/tty || true; else __v=""; fi
  printf -v "$1" '%s' "$__v"; }
setenv() { # setenv KEY VALUE  写入 .env
  local k="$1" v="$2"
  if grep -qE "^${k}=" .env; then sed -i "s|^${k}=.*|${k}=${v//|/\\|}|" .env; else echo "${k}=${v}" >> .env; fi; }
getenv() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }

[ "$(id -u)" -eq 0 ] || die "请用 root 运行：sudo bash install.sh"

# ---------- 1. 依赖 ----------
pkg_install() {
  if command -v apt-get >/dev/null; then apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@"
  elif command -v dnf >/dev/null; then dnf install -y -q "$@"
  elif command -v yum >/dev/null; then yum install -y -q "$@"
  else die "无法自动安装 $*，请先手动安装"; fi; }
command -v git  >/dev/null || { say "安装 git";  pkg_install git; }
command -v curl >/dev/null || { say "安装 curl"; pkg_install curl; }

if ! command -v docker >/dev/null; then
  say "安装 Docker"
  if [ -n "${DOCKER_MIRROR:-}" ]; then curl -fsSL https://get.docker.com | sh -s -- --mirror "$DOCKER_MIRROR"
  else curl -fsSL https://get.docker.com | sh; fi
  systemctl enable --now docker 2>/dev/null || service docker start || true
fi
docker compose version >/dev/null 2>&1 || die "缺少 docker compose 插件，请安装 docker-compose-plugin 后重试"

# ---------- 2. 代码 ----------
if [ -d "$DIR/.git" ]; then
  say "更新代码：$DIR"; git -C "$DIR" pull --ff-only
else
  say "下载代码到 $DIR"; git clone --depth 1 -b "$BRANCH" "$REPO_URL" "$DIR"
fi
cd "$DIR"

# ---------- 3. 配置 ----------
FIRST=0
if [ ! -f .env ]; then
  FIRST=1
  cp .env.example .env && chmod 600 .env
  setenv APP_PASSWORD "$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-16)"
  say "首次安装，下面几项可直接回车跳过，之后可用 litsearch config 修改"
  ask DOMAIN_IN "绑定域名（已解析到本机，用于自动 HTTPS；没有就回车）: "
  ask CORE_IN   "CORE_API_KEY（https://core.ac.uk/services/api 免费申请）: "
  ask S2_IN     "S2_API_KEY（Semantic Scholar，可空）: "
  ask MAIL_IN   "联系邮箱 CONTACT_EMAIL（启用 Unpaywall，可空）: "
  [ -n "$DOMAIN_IN" ] && { setenv DOMAIN "$DOMAIN_IN"; setenv BIND_ADDR 127.0.0.1; }
  [ -n "$CORE_IN" ] && setenv CORE_API_KEY "$CORE_IN"
  [ -n "$S2_IN" ]   && setenv S2_API_KEY "$S2_IN"
  [ -n "$MAIL_IN" ] && setenv CONTACT_EMAIL "$MAIL_IN"
fi
mkdir -p data/downloads data/caddy
chown -R 10001:10001 data/downloads

# ---------- 4. 启动 ----------
PROFILE=(); [ -n "$(getenv DOMAIN)" ] && PROFILE=(--profile https)
say "构建并启动容器（首次需要几分钟）"
docker compose "${PROFILE[@]}" up -d --build --remove-orphans

chmod +x scripts/litsearch.sh
ln -sf "$DIR/scripts/litsearch.sh" /usr/local/bin/litsearch

# ---------- 5. 自检 ----------
PORT="$(getenv PORT)"; PORT="${PORT:-8000}"
for i in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1 && break; sleep 2
done
curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1 || warn "服务未通过健康检查，请运行 litsearch logs 查看日志"

IP="$(curl -fsS -4 --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')"
DOMAIN="$(getenv DOMAIN)"
echo
say "安装完成"
if [ -n "$DOMAIN" ]; then echo "  访问地址：https://${DOMAIN}"; else echo "  访问地址：http://${IP}:${PORT}"; fi
echo "  用户名：  $(getenv APP_USER)"
if [ "$FIRST" = 1 ]; then echo "  密码：    $(getenv APP_PASSWORD)    （保存在 $DIR/.env）"; else echo "  密码：    沿用原有配置（litsearch passwd 可重置）"; fi
echo
echo "  常用命令：litsearch update | logs | status | config | passwd | backup | help"
[ -z "$DOMAIN" ] && warn "请在云服务器安全组 / 防火墙放行 TCP ${PORT} 端口"
exit 0
