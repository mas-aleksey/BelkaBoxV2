#!/bin/bash
# Образ agent-base: Ubuntu 24.04 и только то, без чего коробка не запустит агента, — claude, python3 с yaml
# для preflight, node и playwright-mcp для браузера, git, curl, ripgrep. Программы проекта ставит setup.sh воркспейса.
# Запуск: docker compose exec incus ./base/build.sh. Пересборка — он же: alias переезжает на новый образ,
# старый удаляется, заготовки воркспейсов коробка пересоберёт сама.
set -euo pipefail
CLAUDE=2.1.347
NODE=22.24.0
MCP=0.0.83
image=${1:-agent-base}   # другое имя — собрать рядом и сравнить
: "${INCUS_PROJECT:?}"
b=build-$image
incus delete -f "$b" 2>/dev/null || true
incus launch images:ubuntu/24.04 "$b" -c limits.memory=2GiB
until incus exec "$b" -- getent hosts archive.ubuntu.com >/dev/null; do sleep 2; done

incus exec -T "$b" --env CLAUDE="$CLAUDE" --env NODE="$NODE" --env MCP="$MCP" -- bash -s <<'SH'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq --no-install-recommends python3 python3-yaml git curl ripgrep ca-certificates tzdata
curl -fsSL https://claude.ai/install.sh | bash -s "$CLAUDE"
cp -L /root/.local/bin/claude /usr/local/bin/claude
curl -fsSL "https://nodejs.org/dist/v$NODE/node-v$NODE-linux-x64.tar.gz" | tar xz -C /tmp
cp "/tmp/node-v$NODE-linux-x64/bin/node" /usr/local/bin/
node "/tmp/node-v$NODE-linux-x64/lib/node_modules/npm/bin/npm-cli.js" install -g --prefix /usr/local --ignore-scripts "@playwright/mcp@$MCP"
apt-get clean
rm -rf /var/lib/apt/lists/* /tmp/node-* /root/.local /root/.claude* /root/.npm /root/.cache
SH

incus stop "$b"
old=$(incus image list "$image" -f csv -c f | head -1)
incus publish "$b" --alias "$image" --reuse description="Ubuntu 24.04, claude $CLAUDE, node $NODE, playwright-mcp $MCP"
[ -z "$old" ] || incus image delete "$old" 2>/dev/null || true
incus delete "$b"
echo "готово: образ $image"
