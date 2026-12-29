# Incus в контейнере: в нём живут контейнеры агентов. Сборка — из корня репозитория.
FROM ubuntu:24.04
RUN apt-get update -q && apt-get install -yq --no-install-recommends \
    incus lxcfs btrfs-progs dnsmasq-base nftables iproute2 apparmor openssl ca-certificates socat \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /belkabox
COPY incus/entrypoint.sh .
COPY base base
COPY browser browser
COPY vpn vpn
CMD ["./entrypoint.sh"]
