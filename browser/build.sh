#!/bin/bash
# Образ agent-browser: agent-base + экран TigerVNC и Chromium с окном на нём. Контейнер browser-<агент>
# поднимает и усыпляет src/browser.py; снаружи портов нет: VNC :5901 и CDP :2001 — только на 127.0.0.1.
# Профиль — диск /profile. Домены агента, язык и часовой пояс — /etc/browser.env: без файла chromium не стартует.
# Ревизию Chromium не понижать: профиль, открытый более новой, старая не прочтёт.
# Запуск: docker compose exec incus ./browser/build.sh. Пересборка — он же, браузеры возьмут новый образ сами.
set -euo pipefail
PLAYWRIGHT=1.64.1
: "${INCUS_PROJECT:?}"
b=build-agent-browser
incus delete -f "$b" 2>/dev/null || true
incus launch agent-base "$b"
until incus exec "$b" -- getent hosts archive.ubuntu.com >/dev/null; do sleep 2; done

incus exec -T "$b" --env PLAYWRIGHT="$PLAYWRIGHT" -- bash -s <<'SH'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq --no-install-recommends tigervnc-standalone-server socat curl fonts-liberation fonts-noto-color-emoji
mkdir /tmp/pw
curl -fsSL "https://registry.npmjs.org/playwright-core/-/playwright-core-$PLAYWRIGHT.tgz" | tar xz -C /tmp/pw
PLAYWRIGHT_BROWSERS_PATH=/opt/browser node /tmp/pw/package/cli.js install --with-deps --no-shell chromium
ln -s /opt/browser/chromium-*/chrome-linux64/chrome /opt/browser/chrome
useradd -u 2001 -d /profile -M -s /usr/sbin/nologin browser

cat > /usr/local/bin/chromium <<'BIN'
#!/bin/bash
rm -f /profile/Singleton*  # замок помнит hostname прошлого контейнера
v=$(/opt/browser/chrome --version | grep -oE '[0-9]+' | head -1)
exec /opt/browser/chrome --no-sandbox --disable-dev-shm-usage --test-type --no-first-run \
  --disable-blink-features=AutomationControlled --password-store=basic --lang="$BROWSER_LANG" \
  --user-agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/$v.0.0.0 Safari/537.36" \
  --window-size=1920,1080 --window-position=0,0 --restore-last-session \
  --remote-debugging-port=2001 --user-data-dir=/profile ${RULES:+--host-resolver-rules="$RULES"}
BIN
chmod 755 /usr/local/bin/chromium

cat > /etc/systemd/system/screen.service <<'UNIT'
[Service]
User=browser
ExecStart=/usr/bin/Xtigervnc :1 -geometry 1920x1080 -depth 24 -rfbport 5901 -localhost=1 -SecurityTypes None -AlwaysShared -AcceptSetDesktopSize=0
ExecStartPost=/bin/sh -c 'until [ -S /tmp/.X11-unix/X1 ]; do sleep 0.1; done'
Restart=always
UNIT
cat > /etc/systemd/system/chromium.service <<'UNIT'
# systemctl start возвращается, когда CDP отвечает; stop — SIGTERM, Chromium дописывает профиль.
[Unit]
Requires=screen.service
After=screen.service
StartLimitIntervalSec=0
[Service]
User=browser
EnvironmentFile=/etc/browser.env
Environment=DISPLAY=:1 HOME=/profile
ExecStart=/usr/local/bin/chromium
ExecStartPost=/bin/sh -c 'until curl -sf -o /dev/null http://127.0.0.1:2001/json/version; do sleep 0.1; done'
Restart=always
KillMode=mixed
TimeoutStartSec=30
TimeoutStopSec=10
UNIT
apt-get clean && rm -rf /var/lib/apt/lists/* /tmp/pw
SH

incus stop "$b"
old=$(incus image list agent-browser -f csv -c f | head -1)
incus publish "$b" --alias agent-browser --reuse description="agent-base + TigerVNC, Chromium (playwright $PLAYWRIGHT)"
[ -z "$old" ] || incus image delete "$old" 2>/dev/null || true
incus delete "$b"
echo "готово: образ agent-browser"
