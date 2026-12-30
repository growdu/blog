#!/usr/bin/env bash
# Two disposable PG18 clusters. No external database connection is accepted.
set -euo pipefail
unset PGHOSTADDR PGOPTIONS PGDATA PGSERVICE
for tool in postgres pg_ctl psql initdb pg_basebackup; do
  [[ $("$tool" --version) == *" 18."* ]] || { echo "Need PG18 $tool"; exit 1; }
done
PGHOST=$(mktemp -d /tmp/lr-ha.XXXXXXXX)
export PGHOST PGUSER=lr_admin PGDATABASE=postgres PGCONNECT_TIMEOUT=5
cd "$PGHOST"
echo "Private clusters: $PGHOST"
finish_lab() {
  for node in report standby primary; do
    if [[ -f $node/postmaster.pid ]]; then pg_ctl -D "$node" -m fast stop || true; fi
  done
}
trap finish_lab EXIT
start_node() {
  pg_ctl -D "$1" -l "$1.log" -o "-c listen_addresses= -k $PGHOST -p $2 -c wal_level=logical -c wal_receiver_status_interval=1s" start
}
query_node() { psql -XAtq -h "$PGHOST" -p "$1" -v ON_ERROR_STOP=1 -c "$2"; }
await_true() {
  for i in {1..300}; do
    if [[ $(query_node "$1" "$2") == t ]]; then return; fi
    sleep 0.2
  done
  echo "Timeout on $1: $2" >&2
  tail -12 ./*.log >&2
  exit 1
}
a=55481 b=55482
for node in primary report; do
  initdb -U lr_admin --auth-local=trust --auth-host=reject --no-locale -E UTF8 -D "$node" >/dev/null
done
start_node primary "$a"
start_node report "$b"
for port in "$a" "$b"; do
  query_node "$port" 'CREATE TABLE stock(site text, item int, qty int, PRIMARY KEY(site,item)); CREATE PUBLICATION stock_pub FOR TABLE stock'
done
subscribe() {
  query_node "$1" "CREATE SUBSCRIPTION from_$2 CONNECTION 'host=$PGHOST port=$2 user=lr_admin dbname=postgres' PUBLICATION stock_pub WITH (origin=none, copy_data=false)"
}
subscribe "$a" "$b"
subscribe "$b" "$a"
query_node "$a" "INSERT INTO stock VALUES('A',1,7)"
query_node "$b" "INSERT INTO stock VALUES('B',1,9)"
for port in "$a" "$b"; do
  await_true "$port" "SELECT count(*)=2 AND sum(qty)=16 FROM stock"
done
query_node "$a" "UPDATE stock SET qty=8 WHERE site='A'"
query_node "$b" "UPDATE stock SET qty=10 WHERE site='B'"
for port in "$a" "$b"; do
  await_true "$port" "SELECT count(*)=2 AND sum(qty)=18 FROM stock"
  query_node "$port" "SELECT * FROM stock ORDER BY site"
  await_true "$port" "SELECT apply_error_count=0 FROM pg_stat_subscription_stats"
done
query_node "$a" "DROP SUBSCRIPTION from_$b"
query_node "$b" "DROP SUBSCRIPTION from_$a"
