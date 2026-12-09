#!/usr/bin/env bash
# USCLitSearch 运维命令（安装后可直接用 litsearch <命令>）
set -euo pipefail
DIR="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$DIR"

getenv() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }
setenv() { local k="$1" v="$2"
  if grep -qE "^${k}=" .env; then sed -i "s|^${k}=.*|${k}=${v//|/\\|}|" .env; else echo "${k}=${v}" >> .env; fi; }
dc() { if [ -n "$(getenv DOMAIN)" ]; then docker compose --profile https "$@"; else docker compose "$@"; fi; }
port() { local p; p="$(getenv PORT)"; echo "${p:-8000}"; }

case "${1:-help}" in
  update)
    old="$(git rev-parse --short HEAD)"
    git pull --ff-only
    dc up -d --build --remove-orphans
    docker image prune -f >/dev/null
    echo "已更新：${old} → $(git log -1 --format='%h %s')" ;;
  start)    dc up -d ;;
  stop)     dc down ;;
  restart)  dc up -d --force-recreate ;;
  logs)     dc logs -f --tail=200 litsearch ;;
  status)
    dc ps
    if curl -fsS "http://127.0.0.1:$(port)/healthz" >/dev/null 2>&1; then echo "健康检查：正常"; else echo "健康检查：失败"; fi
    echo "版本：$(git log -1 --format='%h %ad %s' --date=short)"
    echo "PDF 缓存：$(du -sh data/downloads 2>/dev/null | cut -f1)" ;;
  config)
    "${EDITOR:-$(command -v nano || command -v vi)}" .env
    dc up -d --force-recreate
    echo "配置已生效" ;;
  passwd)
    pw="${2:-$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-16)}"
    setenv APP_PASSWORD "$pw"
    dc up -d --force-recreate litsearch
    echo "新密码：$pw（用户名 $(getenv APP_USER)）" ;;
  backup)
    f="$HOME/usclitsearch-backup-$(date +%Y%m%d-%H%M).tar.gz"
    tar czf "$f" .env data/downloads
    echo "已备份到 $f" ;;
  clean-cache)
    find data/downloads -name '*.pdf' -delete
    echo "已清空 PDF 缓存" ;;
  uninstall)
    read -r -p "停止并删除容器和镜像（代码和数据保留）？[y/N] " a
    [ "$a" = y ] || exit 0
    dc down --rmi local
    rm -f /usr/local/bin/litsearch
    echo "已卸载。代码和数据仍在 $DIR，如需彻底删除：rm -rf $DIR" ;;
  *)
    cat <<USAGE
用法：litsearch <命令>
  update       拉取 GitHub 最新代码并重建（日常更新用这个）
  status       查看运行状态、版本、缓存大小
  logs         查看实时日志
  config       编辑 .env 配置并重启生效
  passwd [新密码]  重置访问密码（不填则随机生成）
  restart | start | stop
  backup       备份 .env 和 PDF 缓存到 ~/
  clean-cache  清空已下载的 PDF 缓存
  uninstall    删除容器（保留代码和数据）
USAGE
    ;;
esac
