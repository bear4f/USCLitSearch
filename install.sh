#!/usr/bin/env bash
# USCLitSearch 一键安装 / 更新（Debian / Ubuntu / CentOS 等常见 Linux VPS）
#   curl -fsSL https://raw.githubusercontent.com/bear4f/USCLitSearch/main/install.sh | sudo bash
#
# 可选环境变量：
#   INSTALL_DIR=/opt/usclitsearch   安装目录
#   DOCKER_MIRROR=Aliyun            国内 VPS 安装 Docker 用镜像（Aliyun / AzureChinaCloud）
#   REPO_URL=...  BRANCH=main       自定义仓库地址 / 分支（国内可换成 GitHub 镜像地址）
#   无人值守安装：NONINTERACTIVE=1 DOMAIN=lit.example.com ACME_EMAIL=you@example.com \
#                 HTTPS_MODE=cloudflare CF_API_TOKEN=xxx  bash install.sh
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/bear4f/USCLitSearch.git}"
BRANCH="${BRANCH:-main}"
DIR="${INSTALL_DIR:-/opt/usclitsearch}"

say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请用 root 运行：sudo bash install.sh"

# ---------- 1. 依赖 ----------
pkg_install() {
  if command -v apt-get >/dev/null; then apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@"
  elif command -v dnf >/dev/null; then dnf install -y -q "$@"
  elif command -v yum >/dev/null; then yum install -y -q "$@"
  else die "无法自动安装 $*，请先手动安装"; fi; }
for bin in git curl openssl; do command -v "$bin" >/dev/null || { say "安装 $bin"; pkg_install "$bin"; }; done

if ! command -v docker >/dev/null; then
  say "安装 Docker"
  if [ -n "${DOCKER_MIRROR:-}" ]; then curl -fsSL https://get.docker.com | sh -s -- --mirror "$DOCKER_MIRROR"
  else curl -fsSL https://get.docker.com | sh; fi
  systemctl enable --now docker 2>/dev/null || service docker start || true
fi
docker compose version >/dev/null 2>&1 || die "缺少 docker compose 插件，请安装 docker-compose-plugin 后重试"

# ---------- 2. 代码 ----------
if [ -d "$DIR/.git" ]; then
  say "已安装，拉取最新代码：$DIR"; git -C "$DIR" pull --ff-only
  FIRST=0
else
  say "下载代码到 $DIR"; git clone --depth 1 -b "$BRANCH" "$REPO_URL" "$DIR"
  FIRST=1
fi
cd "$DIR"
chmod +x scripts/litsearch.sh
ln -sf "$DIR/scripts/litsearch.sh" /usr/local/bin/litsearch

# ---------- 3. 配置向导（首次）+ 启动 ----------
# 首次安装，或上次向导没走完（.env 里没有 SETUP_DONE=1）时运行向导
if [ "$FIRST" = 1 ] || ! grep -q "^SETUP_DONE=1" .env 2>/dev/null; then scripts/litsearch.sh setup; fi
say "构建并启动（首次需要几分钟）"
scripts/litsearch.sh up
