#!/usr/bin/env bash
# MuseHub 一鍵部署（Docker）。在專案目錄執行：bash deploy.sh
set -euo pipefail

cd "$(dirname "$0")"

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m錯誤:\033[0m %s\n' "$*" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || die "找不到 docker，請先安裝 Docker Engine。"
if docker compose version >/dev/null 2>&1; then
  DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  DC="docker-compose"
else
  die "找不到 docker compose。"
fi

if [ ! -f .env ]; then
  say "建立 .env"
  cp .env.example .env
  SECRET="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  sed -i "s|^HUB_SECRET=.*|HUB_SECRET=${SECRET}|" .env
  if [ -z "${HUB_PASSWORD:-}" ]; then
    read -r -s -p "設定登入密碼（HUB_PASSWORD）: " HUB_PASSWORD
    echo
    [ -n "$HUB_PASSWORD" ] || die "密碼不能是空的。"
  fi
  python3 - "$HUB_PASSWORD" <<'PY'
import sys, re
pw = sys.argv[1]
text = open('.env', encoding='utf-8').read()
text = re.sub(r'^HUB_PASSWORD=.*$', 'HUB_PASSWORD=' + pw.replace('|', ''), text, flags=re.M)
open('.env', 'w', encoding='utf-8').write(text)
PY
  chmod 600 .env
  say "已寫入 .env（可用 nano .env 再調整）"
else
  say "沿用現有 .env"
fi

# v1.4.8: the old .env.example pinned MUSE_QUIET_SECONDS=6, and a reply that
# paused longer than 6 s mid-generation was cut in half. An existing .env keeps
# that line, so the new default would never apply — move only the old default;
# any other value is left alone.
if grep -qE '^MUSE_QUIET_SECONDS=[[:space:]]*6(\.0*)?[[:space:]]*$' .env; then
  sed -i 's|^MUSE_QUIET_SECONDS=.*|MUSE_QUIET_SECONDS=30|' .env
  say "已把 .env 的 MUSE_QUIET_SECONDS 從 6 改成 30（舊值會把長回覆截斷）"
fi

mkdir -p data
# Let the container write ./data as the current user.
if ! grep -q '^HUB_UID=' .env; then
  printf '\nHUB_UID=%s\nHUB_GID=%s\n' "$(id -u)" "$(id -g)" >> .env
else
  sed -i "s|^HUB_UID=.*|HUB_UID=$(id -u)|; s|^HUB_GID=.*|HUB_GID=$(id -g)|" .env
fi
say "建置並啟動（ARM64 會原生建置，第一次約 2～5 分鐘）"
$DC up -d --build

say "等待服務就緒…"
for i in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:${HUB_PORT_HOST:-8080}/healthz" >/dev/null 2>&1; then
    ok=1; break
  fi
  sleep 2
done

if [ "${ok:-0}" != "1" ]; then
  echo
  $DC logs --tail=60 || true
  die "服務沒有在 80 秒內就緒，請看上面的日誌。"
fi

PORT="${HUB_PORT_HOST:-8080}"
say "完成！"
echo "  本機： http://127.0.0.1:${PORT}"
echo "  對外： 由 Nginx Proxy Manager 指到 127.0.0.1:${PORT}（或改 HUB_BIND=0.0.0.0）"
echo "  日誌： ${DC} logs -f --tail=100"
