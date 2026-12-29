#!/bin/bash
# Свой VPN воркспейса: docker compose exec -e VPN_DIR=<папка> incus ./vpn/build.sh <ws> <N>.
# VPN_DIR — папка туннелей, внутри HOST_DATA_ROOT.
#
# Мост incusbr-p<N> — провод без адреса хоста. В нём агенты воркспейса и шлюз vpn-<ws>: роутер
# сети 10.210.N.0/24 со второй картой в общем мосту агентов. Наружу шлюз выходит как обычный агент,
# поэтому файрвол хоста для нового воркспейса не трогается. Устройство шлюза — setup.sh.
#
# Туннель — файлы в $VPN_DIR/<ws>/, они уходят в /etc/vpn шлюза:
#   tunnel     исполняемый, держит туннель (служба vpn перезапускает его при выходе)
#   packages   пакеты для него одной строкой, например: openfortivpn oathtool ppp
#   dns        строки dnsmasq для имён заказчика: server=/corp.example/10.0.0.10
#   прочее     конфиги и ключи, на которые ссылается tunnel
# Дальше — `network: incusbr-p<N>` в workspace.yaml воркспейса.
# Пересборка: incus delete -f vpn-<ws>, затем снова build.sh; мост и проект не меняются.
set -euo pipefail
: "${INCUS_PROJECT:?}" "${INCUS_NETWORK:?}" "${INCUS_GATEWAY:?}" "${VPN_DIR:?}"
box=$INCUS_PROJECT; export INCUS_PROJECT=default  # шлюз — вне проекта коробки, агентам он недоступен
ws=$1 n=$2 br=incusbr-p$2 gw=vpn-$1
src=$VPN_DIR/$ws
[ -x "$src/tunnel" ] || { echo "нет исполняемого $src/tunnel" >&2; exit 1; }

incus network show "$br" >/dev/null 2>&1 || incus network create "$br" ipv4.address=none ipv6.address=none
# Агенты коробки берут мост только из разрешённых проекту. project set — это PUT полного конфига.
nets=$(incus project get "$box" restricted.networks.access)
[[ ",$nets," == *",$br,"* ]] || incus project set "$box" restricted.networks.access "$nets,$br"

# Карты по очереди: Incus 6.0 сверяет новую карту со старой eth0 из профиля и отвергает пару.
incus init images:debian/12 "$gw" --network "$INCUS_NETWORK" \
  --storage "$(incus profile device get default root pool --project "$box")" \
  -c boot.autostart=true -c limits.memory=256MiB -c limits.cpu=1
incus config device add "$gw" eth1 nic network="$br" name=eth1
incus config device add "$gw" tun unix-char source=/dev/net/tun path=/dev/net/tun
incus config device add "$gw" ppp unix-char source=/dev/ppp path=/dev/ppp
incus start "$gw"
until incus exec "$gw" -- getent hosts deb.debian.org >/dev/null; do sleep 2; done

tar -C "$src" -c . | incus exec "$gw" -- sh -c 'mkdir -p /etc/vpn && tar -C /etc/vpn -x && chmod -R go= /etc/vpn'
incus exec -T "$gw" --env N="$n" --env GW="$INCUS_GATEWAY" -- bash -s < "$(dirname "$0")/setup.sh"
incus restart "$gw"  # чистый подъём с нуля: так же, как после рестарта хоста
echo "готово: $gw, сеть 10.210.$n.0/24 на $br"
