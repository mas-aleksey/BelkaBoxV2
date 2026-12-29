#!/bin/bash
# Внутри шлюза, запускает build.sh: N — номер сети 10.210.N.0/24, GW — адрес пула и MCP коробки, туннель — в /etc/vpn.
# eth0 — общий мост агентов, eth1 — мост воркспейса, туннель — любой другой интерфейс.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq --no-install-recommends dnsmasq nftables iproute2 ca-certificates $(cat /etc/vpn/packages 2>/dev/null)

cat > /etc/systemd/network/eth0.network <<EOF
# Наружу — как обычный агент: адрес по DHCP общего моста, правила хоста для агентов.
[Match]
Name=eth0

[Network]
DHCP=ipv4
DNS=1.1.1.1
DNS=8.8.8.8
IPForward=ipv4

[DHCPv4]
UseDNS=no

# VPN часто присылает весь 10.0.0.0/8; пул и MCP коробки ($GW) — мимо туннеля.
[Route]
Destination=$GW/32
Gateway=_dhcp4
EOF

cat > /etc/systemd/network/eth1.network <<EOF
# Роутер сети воркспейса.
[Match]
Name=eth1

[Network]
Address=10.210.$N.1/24
IPForward=ipv4
EOF

cat > /etc/dnsmasq.d/vpn.conf <<EOF
# Агентам воркспейса: адрес, роутер и DNS — этот шлюз. Имена заказчика — из /etc/vpn/dns.
interface=eth1
bind-dynamic
dhcp-authoritative
no-ping
dhcp-range=10.210.$N.100,10.210.$N.250,1h
no-resolv
no-hosts
server=1.1.1.1
server=8.8.8.8
cache-size=1000
conf-file=/etc/vpn/dns
EOF
touch /etc/vpn/dns

cat > /etc/nftables.conf <<EOF
#!/usr/sbin/nft -f
# Через шлюз ходит только eth1. Соседи с eth0 и сеть заказчика не видят ни шлюз, ни агентов.
flush ruleset
table inet gw {
  chain input {
    type filter hook input priority filter; policy drop;
    iifname { "lo", "eth1" } accept
    ct state established,related accept
    iifname "eth0" udp dport 68 accept
  }
  chain forward {
    type filter hook forward priority filter; policy drop;
    ct state established,related accept
    # Частные адреса в eth0 — только пул и MCP. Остальное — заказчик при упавшем туннеле или
    # соседи по общему мосту; ни то ни другое не должно уходить мимо туннеля.
    iifname "eth1" oifname "eth0" ip daddr != $GW ip daddr { 10.0.0.0/8, 100.64.0.0/10, 172.16.0.0/12, 192.168.0.0/16 } counter drop
    iifname "eth1" oifname != "eth1" accept
  }
}
table ip nat {
  chain postrouting {
    type nat hook postrouting priority srcnat;
    iifname "eth1" oifname != "eth1" masquerade  # только агенты: NAT на lo ломает резолвер шлюза
  }
}
EOF

cat > /etc/systemd/system/vpn.service <<'EOF'
[Unit]
Description=Туннель воркспейса (/etc/vpn/tunnel)
Wants=network-online.target
After=network-online.target nftables.service
# Повторы без предела: туннель падает и ждёт сеть сколько угодно.
StartLimitIntervalSec=0

[Service]
ExecStart=/etc/vpn/tunnel
Restart=always
# Больше 30 с: новое окно TOTP, иначе повторный код шлюз отбивает.
RestartSec=31

[Install]
WantedBy=multi-user.target
EOF

systemctl enable -q nftables dnsmasq vpn  # запустит перезагрузка в build.sh
