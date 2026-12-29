#!/bin/bash
# Запуск Incus, а в первый раз — ещё хранилище, мост, проект, сертификат коробки и образ агента.
# Сбой настройки завершает контейнер, Docker поднимет его заново: повтор безопасен.
set -euo pipefail
incus() { command incus --project default "$@"; }
net=$INCUS_NETWORK root=$HOST_DATA_ROOT crt=$HOST_DATA_ROOT/data/incus

# cgroup v2 отдаёт контроллеры, только когда в корне нет процессов; init.scope — имя, которое знает LXC.
mkdir -p /sys/fs/cgroup/init.scope
for p in $(cat /sys/fs/cgroup/cgroup.procs); do echo "$p" > /sys/fs/cgroup/init.scope/cgroup.procs 2>/dev/null || true; done
sed 's/[^ ]*/+&/g' /sys/fs/cgroup/cgroup.controllers > /sys/fs/cgroup/cgroup.subtree_control
mount -t securityfs none /sys/kernel/security  # профили AppArmor для контейнеров агентов
lxcfs /var/lib/lxcfs &                         # агент видит свои память и ядра, а не всей машины

# Инструменты коробки (MCP) агенты берут на шлюзе своего моста.
socat TCP-LISTEN:8446,fork,reuseaddr TCP:orchestrator:8446 &
# Там же — свой шлюз к модели, если агентам он не виден (POOL_RELAY оркестратора).
[ -z "${RELAY:-}" ] || socat TCP-LISTEN:8445,fork,reuseaddr "TCP:$RELAY" &

mkdir -p /var/log/incus
( set -a; . /etc/default/incus; exec /usr/libexec/incus/incusd --group incus-admin ) &
daemon=$!
trap 'incus admin shutdown --force; wait $daemon' TERM  # без --force ждал бы конца разговоров
incus admin waitready
incus config set core.https_address :8443

# btrfs: копия контейнера на каждый прогон — мгновенная
incus storage show belkabox >/dev/null 2>&1 || incus storage create belkabox btrfs size=30GiB
incus network show "$net" >/dev/null 2>&1 || incus network create "$net" ipv4.address="$INCUS_GATEWAY/24" ipv4.nat=true \
  ipv6.address=none raw.dnsmasq=$'port=0\ndhcp-option=6,1.1.1.1,8.8.8.8'

mkdir -p "$root"/{workspaces,personal} "$crt"
if ! incus project show "$INCUS_PROJECT" >/dev/null 2>&1; then
  incus project create "$INCUS_PROJECT" -c features.images=false -c features.storage.volumes=false \
    -c limits.containers=14 -c limits.virtual-machines=0 -c restricted=true \
    -c restricted.containers.privilege=unprivileged -c restricted.devices.disk=allow \
    -c restricted.devices.disk.paths="$root/personal,$root/workspaces" -c restricted.networks.access="$net"
  command incus profile edit default <<P
config: {limits.cpu: "1", limits.memory: 512MiB}
devices:
  eth0: {type: nic, name: eth0, network: $net}
  root: {type: disk, path: /, pool: belkabox}
P
fi

# Сертификат коробки: доступ только к своему проекту.
if [ ! -f "$crt/client.crt" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 -subj "/CN=$INCUS_PROJECT" \
    -keyout "$crt/client.key" -out "$crt/client.crt" 2>/dev/null
  incus config trust add-certificate "$crt/client.crt" --name "$INCUS_PROJECT" --restricted --projects "$INCUS_PROJECT"
fi
cp /var/lib/incus/server.crt "$crt/"

incus image show agent-base >/dev/null 2>&1 || ./base/build.sh
wait $daemon
