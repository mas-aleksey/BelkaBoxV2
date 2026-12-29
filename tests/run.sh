#!/bin/sh
# Тесты в образе коробки с одноразовым Postgres: tests/run.sh [образ] [тест…]
# SYS_ADMIN — монтировать диски «контейнеров» агентов, см. tests/box.py.
cd "$(dirname "$0")/.." || exit 1
image=${1:-belkaboxv2:latest}
[ $# -gt 0 ] && shift
net=box-tests-$$
trap 'docker rm -f $net >/dev/null 2>&1; docker network rm $net >/dev/null' EXIT
docker network create --internal $net >/dev/null
docker run -d --rm --name $net --network $net --network-alias pg -e POSTGRES_PASSWORD=pg --tmpfs /var/lib/postgresql/data postgres:17-alpine >/dev/null
until docker exec $net pg_isready -q -h 127.0.0.1 -U postgres; do sleep 0.3; done
rc=0
for t in ${@:-tests/test_*.py}; do
  if out=$(docker run --rm --network $net --cap-add SYS_ADMIN --security-opt apparmor=unconfined -v "$PWD:/t:ro" -w /t \
      -e PYTHONPATH=src -e PYTHONDONTWRITEBYTECODE=1 -e DATABASE_URL=postgresql://postgres:pg@pg/postgres \
      --entrypoint python3 "$image" "$t" 2>&1); then echo "ok   $t"; else echo "FAIL $t"; echo "$out" | tail -40; rc=1; fi
done
exit $rc
