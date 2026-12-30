#!/usr/bin/env bash
# PG14 and PG18 clusters. No external database connection is accepted.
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
    bin=""; if [[ $node == primary ]]; then bin="$PG14BIN/"; fi
    if [[ -f $node/postmaster.pid ]]; then "${bin:-}"pg_ctl -D "$node" -m fast stop || true; fi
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
[[ $("$PG14BIN/postgres" --version) == *" 14."* ]]
a=55481 b=55482
"$PG14BIN/initdb" -U lr_admin --auth-local=trust --auth-host=reject --no-locale -E UTF8 -D primary >/dev/null
initdb -U lr_admin --auth-local=trust --auth-host=reject --no-locale -E UTF8 -D report >/dev/null
PATH="$PG14BIN:$PATH" start_node primary "$a"
start_node report "$b"
ddl='CREATE TABLE bill(id serial PRIMARY KEY, amount int)'
query_node "$a" "$ddl; INSERT INTO bill(amount) VALUES(100); CREATE PUBLICATION bill_pub FOR TABLE bill"
query_node "$b" "$ddl"
query_node "$b" "CREATE SUBSCRIPTION bill_sub CONNECTION 'host=$PGHOST port=$a user=lr_admin dbname=postgres' PUBLICATION bill_pub WITH (streaming=off,binary=false)"
await_true "$b" "SELECT srsubstate='r' FROM pg_subscription_rel WHERE srrelid='bill'::regclass"
query_node "$a" 'INSERT INTO bill(amount) VALUES(120)'
await_true "$b" 'SELECT count(*)=2 AND sum(amount)=220 FROM bill'
query_node "$b" 'ALTER SUBSCRIPTION bill_sub DISABLE'
query_node "$b" 'SELECT last_value,is_called FROM bill_id_seq'
query_node "$b" "SELECT setval('bill_id_seq',2,true)"
query_node "$b" 'INSERT INTO bill(amount) VALUES(130) RETURNING id'
await_true "$b" 'SELECT array_agg(id ORDER BY id)=ARRAY[1,2,3] FROM bill'
query_node "$b" 'DROP SUBSCRIPTION bill_sub'
